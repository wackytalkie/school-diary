"""Round-7b multi-project administration screens.

This module deliberately contains only the new project-scoped/owner-scoped
surface.  The mature questionnaire, fill, chart and entry implementations stay
in :mod:`routes_admin5`; registering this module first lets the handful of
replaced paths use the multi-project contract without forking those screens.
"""
from __future__ import annotations


from datetime import date
from typing import Any

from baltcore_auth import Account
from fastapi import BackgroundTasks, Depends, FastAPI, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import flash
from . import access, audit, campaigns as C, charts7 as D, holidays as H, lists as L, mailer
from . import member_mails, ownership, project_mails, projects, users
from .db import (Absence, Campaign, NotifyLog, ProjectMember,
                 ProjectNotifyRecipient, Stage, StageRespondent, Student)
from .i18n import request_lang
from .views import to_local
from .webctx import RouteContext

HEAD = ("/static/r5-common.css", "/static/r5-admin.css")
ROLES = ("teacher", "parent", "student", "reader")


def _first(form: dict, key: str, default: str = "") -> str:
    value = (form.get(key) or [default])[0]
    return value.strip() if isinstance(value, str) else default


def _checked(form: dict, key: str) -> bool:
    return _first(form, key).lower() in ("1", "on", "true", "yes")



def _labels(form: dict) -> dict[str, str]:
    return {lang: _first(form, f"name_{lang}") for lang in ("fr", "lt", "en")}


def _fmt(day: date | None) -> str:
    return day.strftime("%d.%m.%Y") if day else ""


def register(app: FastAPI, ctx: RouteContext) -> None:
    settings, auth_service = ctx.settings, ctx.auth
    get_db, require_user = ctx.get_db, ctx.require_user

    # Keep one-off Jinja compilation out of the first trends request (routes_trends9 renders the
    # SVG-heavy dyn/_charts.html macros), so lazy compilation does not dominate the first load.
    for template_name in ("base.html", "admin5/_layout.html", "dyn/_charts.html"):
        app.state.templates.env.get_template(template_name)

    def render(request: Request, template: str, data: dict | None = None, status: int = 200):
        from . import nav
        user = getattr(request.state, "user", None)
        base: dict[str, Any] = {"r5_css": HEAD, "fmt": _fmt,
                                "r7key": lambda suffix: "r7b." + suffix,
                                "r7dkey": lambda suffix: "r7d." + suffix}
        if user is not None:
            respondent = user.as_respondent()
            with request.app.state.sessionmaker() as nav_db:
                pid = request.path_params.get("cid")
                project_id = int(pid) if isinstance(pid, (str, int)) and str(pid).isdigit() else None
                model = nav.nav_context(
                    nav_db, account=user, email=user.email, role=respondent.role,
                    is_admin=user.is_admin, is_reader=user.role in ("reader", "parent"),
                    today=ctx.today(), tz=settings.tz, project_id=project_id)
                base["nav7"] = model
                acc = nav_db.get(Account, user.account_id)
                base["owner_password_missing"] = bool(
                    access.is_owner(nav_db, user.email) and acc is not None and
                    not auth_service.has_password(nav_db, acc))
        base.update(data or {})
        return ctx.render(request, template, base, status)

    def require_project_admin(cid: int, user, db: Session) -> Campaign:
        project = db.get(Campaign, cid)
        if project is None:
            raise ctx.NotFound()
        access.require_manage(db, cid, user.email)
        return project

    def require_any_project_admin(user, db: Session) -> None:
        if not (access.is_owner(db, user.email) or access.managed_project_ids(db, user.email)):
            raise access.AccessError("project_admin_required")

    def account_for(db: Session, email: str) -> Account:
        row = db.scalar(select(Account).where(Account.email == access.norm(email)))
        if row is None:
            raise ctx.NotFound()
        return row

    # ---------------------------------------------------------------- students
    @app.get("/admin/students")
    def students_list(request: Request, user=Depends(require_user), db: Session = Depends(get_db)):
        require_any_project_admin(user, db)
        ids = access.managed_student_ids(db, user.email)
        projects_by_student = access.managed_student_projects(db, user.email)
        cards = list(db.scalars(select(Student).where(Student.id.in_(ids)).order_by(Student.name)).all()) if ids else []
        rows = []
        for card in cards:
            projs = projects_by_student.get(card.id, [])
            n_abs = db.scalar(select(func.count(Absence.id)).where(Absence.student_id == card.id)) or 0
            rows.append({"student": card, "projects": projs, "absence_count": n_abs,
                         "editable": access.can_edit_student(db, card.id, user.email)})
        return render(request, "admin7/students.html", {
            "rows": rows, "owner_view": access.is_owner(db, user.email)})

    def student_form(request, db, user, student=None, values=None, errors=None, status=200):
        first_name, _, last_name = (student.name if student else "").partition(" ")
        project_rows = access.managed_student_projects(db, user.email).get(student.id, []) \
            if student is not None else []
        project_views = [{"project": project,
                          "dates": (f"{project.start_date.strftime('%d.%m.%Y')}–"
                                    f"{(C.schedule(project)[-1].end.strftime('%d.%m.%Y') if C.schedule(project) and C.schedule(project)[-1].end else '…')}"
                                    if project.start_date else "—")}
                         for project in project_rows]
        return render(request, "admin7/student_form.html", {
            "student": student, "values": values or {
                "first_name": first_name, "last_name": last_name,
                "class_label": student.class_label if student else ""},
            "errors": errors or {}, "projects": project_views,
        }, status)

    @app.get("/admin/students/new")
    def student_new(request: Request, user=Depends(require_user), db: Session = Depends(get_db)):
        require_any_project_admin(user, db)
        return student_form(request, db, user)

    @app.post("/admin/students/new")
    def student_create(request: Request, user=Depends(require_user), form: dict = Depends(ctx.csrf_form),
                       db: Session = Depends(get_db)):
        require_any_project_admin(user, db)
        legacy_name = _first(form, "name")
        legacy_first, _, legacy_last = legacy_name.partition(" ")
        values = {"first_name": _first(form, "first_name") or legacy_first,
                  "last_name": _first(form, "last_name") or legacy_last,
                  "class_label": _first(form, "class_label")}
        missing = {field: "required" for field in ("first_name", "last_name", "class_label")
                   if not values[field]}
        if missing:
            return student_form(request, db, user, values=values, errors=missing, status=422)
        name = " ".join(x for x in (values["first_name"], values["last_name"]) if x)
        try:
            card = access.create_student(db, name, values["class_label"], user.email)
        except ValueError as exc:
            return student_form(request, db, user, values=values,
                                errors={"first_name": str(exc)}, status=422)
        db.commit()
        if not access.is_owner(db, user.email):
            request.session["r7b_pending_student"] = card.id
            return ctx.redirect(f"/admin/projects/new?student_id={card.id}")
        return ctx.redirect(f"/admin/students/{card.id}")

    @app.get("/admin/students/{student_id}")
    def student_edit(request: Request, student_id: int, user=Depends(require_user),
                     db: Session = Depends(get_db)):
        card = db.get(Student, student_id)
        if card is None:
            raise ctx.NotFound()
        if not access.can_edit_student(db, student_id, user.email) and \
                request.session.get("r7b_pending_student") != student_id:
            raise access.AccessError("student_owner_required")
        return student_form(request, db, user, card)

    @app.post("/admin/students/{student_id}")
    def student_save(request: Request, student_id: int, user=Depends(require_user),
                     form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        card = db.get(Student, student_id)
        if card is None:
            raise ctx.NotFound()
        # Same gate as the GET page, before anything is validated or re-rendered (a 422 page shows the card).
        if not access.can_edit_student(db, student_id, user.email) and \
                request.session.get("r7b_pending_student") != student_id:
            raise access.AccessError("student_owner_required")
        legacy_name = _first(form, "name")
        legacy_first, _, legacy_last = legacy_name.partition(" ")
        values = {"first_name": _first(form, "first_name") or legacy_first,
                  "last_name": _first(form, "last_name") or legacy_last,
                  "class_label": _first(form, "class_label")}
        missing = {field: "required" for field in ("first_name", "last_name", "class_label")
                   if not values[field]}
        if missing:
            return student_form(request, db, user, card, values, missing, 422)
        name = " ".join(x for x in (values["first_name"], values["last_name"]) if x)
        try:
            access.update_student(db, card, name, values["class_label"], user.email)
        except ValueError as exc:
            return student_form(request, db, user, card, values,
                                {"first_name": str(exc)}, 422)
        db.commit()
        return ctx.redirect("/admin/students")

    # ---------------------------------------------------------------- members
    def members_page(request: Request, db: Session, project: Campaign, *, result=None,
                     errors=None, form=None, status=200):
        lang = request_lang(request)
        rows = []
        members = list(db.scalars(select(ProjectMember).where(
            ProjectMember.project_id == project.id).order_by(ProjectMember.role, ProjectMember.email)).all())
        members = [member for member in members if not access.is_owner(db, member.email)]
        accounts = {a.email: a for a in db.scalars(select(Account).where(
            Account.email.in_([m.email for m in members]))).all()} if members else {}
        for member in members:
            account = accounts.get(member.email)
            status_view = auth_service.status(account) if account is not None else None
            rows.append({"member": member, "account": account,
                         "subjects": access.teacher_subjects(db, project.id, member.email),
                         "outside": access.member_outside_domains(db, member),
                         "status_view": status_view,
                         "last_local": to_local(account.last_login_at, settings.tz)
                         if account is not None and account.last_login_at else None,
                         "can_resend": bool(status_view and status_view.status in
                                            ("invited", "invite_expired"))})
        recipients = list(db.scalars(select(ProjectNotifyRecipient).where(
            ProjectNotifyRecipient.project_id == project.id).order_by(ProjectNotifyRecipient.email)).all())
        return render(request, "admin7/members.html", {
            "project": project, "project_name": C.campaign_name(project, lang), "rows": rows,
            "roles": ROLES, "subjects": L.items(db, L.SUBJECT, include_hidden=False),
            "recipients": recipients, "result": result, "errors": errors or {}, "form": form or {},
            "student_taken": any(m.role == "student" for m in members),
            "current_email": request.state.user.email,
            "allowed_domain": settings.allowed_domain,
        }, status)

    def role_change_page(request, db, project, member, *, value=None, errors=None,
                         confirming=False, status=200):
        lang = request_lang(request)
        account = account_for(db, member.email)
        roles = [role for role in ROLES if role != member.role]
        selected = value if value in roles else (roles[0] if roles else member.role)
        stages = list(db.scalars(select(Stage).join(
            StageRespondent, StageRespondent.stage_id == Stage.id).where(
                Stage.campaign_id == project.id,
                StageRespondent.email == member.email,
                (Stage.end_date.is_(None) | (Stage.end_date >= ctx.today()))
            ).order_by(Stage.position)).all())
        domains = list(dict.fromkeys(access.global_domains(db, selected) +
                                     access.project_domains(db, project.id, selected)))
        return render(request, "admin7/member_role.html", {
            "project": project, "project_name": C.campaign_name(project, lang),
            "member": member, "account": account, "roles": roles,
            "errors": errors or {}, "value": selected, "confirming": confirming,
            "subjects": access.teacher_subjects(db, project.id, member.email),
            "affected_stages": stages, "allowed_domains": domains,
            "domain_allowed": not access.domain_error(db, project.id, member.email, selected),
            "student_taken": any(x.role == "student" and x.email != member.email for x in
                db.scalars(select(ProjectMember).where(ProjectMember.project_id == project.id)).all()),
        }, status)

    @app.get("/admin/projects/{cid}/members/{email}/role")
    def member_role_page(request: Request, cid: int, email: str, user=Depends(require_user),
                         db: Session = Depends(get_db)):
        project = require_project_admin(cid, user, db)
        member = access.membership(db, cid, email)
        if member is None:
            raise ctx.NotFound()
        return role_change_page(request, db, project, member)

    @app.post("/admin/projects/{cid}/members/{email}/role")
    def member_role_save(request: Request, cid: int, email: str, user=Depends(require_user),
                         form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        project = require_project_admin(cid, user, db)
        member = access.membership(db, cid, email)
        if member is None:
            raise ctx.NotFound()
        role = _first(form, "role")
        if _first(form, "phase") != "apply":
            if role not in ROLES or role == member.role:
                return role_change_page(request, db, project, member, value=role,
                                        errors={"role": "invalid_role"}, status=422)
            if role == "student" and any(x.role == "student" and x.email != member.email for x in
                    db.scalars(select(ProjectMember).where(ProjectMember.project_id == cid)).all()):
                return role_change_page(request, db, project, member, value=role,
                                        errors={"role": "student_exists"}, status=422)
            return role_change_page(request, db, project, member, value=role, confirming=True)
        try:
            access.change_member_role(db, member, role, user.email)
        except ValueError as exc:
            return role_change_page(request, db, project, member, value=role,
                                    errors={"role": str(exc)}, confirming=True, status=422)
        db.commit()
        return ctx.redirect(f"/admin/projects/{cid}/members")

    @app.post("/admin/projects/{cid}/members/access")
    def member_access(request: Request, cid: int, background: BackgroundTasks, user=Depends(require_user),
                      form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        project = require_project_admin(cid, user, db)
        emails = form.get("member_email", []) or form.get("email", [])
        admin_values = set(form.get("is_admin", []) + form.get("admin", []))
        read_values = set(form.get("read_access", []) + form.get("read", []))
        granted = []
        try:
            for email in emails:
                member = access.membership(db, cid, email)
                if member is not None:
                    if email in admin_values and not member.is_admin:
                        granted.append(member.email)
                    access.set_member_access(db, member, user.email,
                                             is_admin=email in admin_values,
                                             read_access=email in read_values)
        except ValueError as exc:
            db.rollback()
            return members_page(request, db, project, errors={"access": str(exc)}, status=422)
        db.commit()
        for email in granted:
            member_mails.notify(request.app, background, db, project, email,
                                kind=member_mails.ADMIN, actor_email=user.email)
        flash.saved(request)  # Round 13: "Saved at HH:MM" on the next page
        return ctx.redirect(f"/admin/projects/{cid}/members")

    @app.post("/admin/projects/{cid}/members/{email}/subjects")
    def member_subjects(request: Request, cid: int, email: str, user=Depends(require_user),
                        form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        project = require_project_admin(cid, user, db)
        if access.membership(db, cid, email) is None:   # someone outside this project: not found, as elsewhere
            raise ctx.NotFound()
        try:
            ids = [int(x) for x in form.get("subject_ids", [])]
            access.set_teacher_subjects(db, cid, email, ids, user.email)
        except (ValueError, TypeError):
            db.rollback()       # Round 13: nothing saved -> the page comes back (422) with the red "Not saved"
            return members_page(request, db, project, status=422)
        db.commit()
        flash.saved(request)  # Round 13: "Saved at HH:MM" on the next page
        return ctx.redirect(f"/admin/projects/{cid}/members")

    @app.post("/admin/projects/{cid}/members/{email}/resend")
    def member_resend(request: Request, cid: int, email: str, user=Depends(require_user),
                      form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        require_project_admin(cid, user, db)
        if access.membership(db, cid, email) is None:
            raise ctx.NotFound()
        users.resend_access(db, auth_service, account_for(db, email), user.email)
        db.commit()
        return ctx.redirect(f"/admin/projects/{cid}/members?resent=1")

    @app.post("/admin/projects/{cid}/members/{email}/remove")
    def member_remove(request: Request, cid: int, email: str, user=Depends(require_user),
                      form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        project = require_project_admin(cid, user, db)
        member = access.membership(db, cid, email)
        if member is None:
            raise ctx.NotFound()
        try:
            access.remove_member(db, member, user.email)
        except ValueError as exc:
            db.rollback()
            return members_page(request, db, project, errors={"access": str(exc)}, status=422)
        db.commit()
        return ctx.redirect(f"/admin/projects/{cid}/members")

    @app.post("/admin/projects/{cid}/members/recipients")
    def recipient_add(request: Request, cid: int, user=Depends(require_user),
                      form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        require_project_admin(cid, user, db)
        email, lang = access.norm(_first(form, "email")), _first(form, "lang", "fr")
        if "@" not in email or lang not in ("fr", "lt", "en"):
            raise ctx.Denied("forbidden", status=422)
        exists = db.scalar(select(ProjectNotifyRecipient).where(
            ProjectNotifyRecipient.project_id == cid, ProjectNotifyRecipient.email == email))
        if exists is None:
            db.add(ProjectNotifyRecipient(project_id=cid, email=email, lang=lang))
            db.commit()
        return ctx.redirect(f"/admin/projects/{cid}/members#recipients")

    @app.post("/admin/projects/{cid}/members/recipients/{rid}/delete")
    def recipient_delete(request: Request, cid: int, rid: int, user=Depends(require_user),
                         form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        require_project_admin(cid, user, db)
        row = db.get(ProjectNotifyRecipient, rid)
        if row is None or row.project_id != cid:
            raise ctx.NotFound()
        db.delete(row); db.commit()
        return ctx.redirect(f"/admin/projects/{cid}/members#recipients")

    # ---------------------------------------------------------- absences/settings

    def settings_page(request, db, project, errors=None, values=None, test_result=None, status=200):
        lang, t = request_lang(request), ctx.t_for(request)
        recipients = list(db.scalars(select(ProjectNotifyRecipient).where(
            ProjectNotifyRecipient.project_id == project.id)).all())
        logs = list(db.scalars(select(NotifyLog).where(NotifyLog.project_id == project.id)
                               .order_by(NotifyLog.at.desc()).limit(20)).all())
        chart_members = list(db.scalars(select(ProjectMember).where(
            ProjectMember.project_id == project.id).order_by(ProjectMember.role, ProjectMember.email)).all())
        chart_emails = {row.email for row in chart_members}
        chart_accounts = {row.email: row for row in db.scalars(
            select(Account).where(Account.email.in_(chart_emails))).all()} if chart_emails else {}

        def member_names(rows):
            return [chart_accounts[row.email].name or row.email
                    if row.email in chart_accounts else row.email for row in rows]

        chart_member_names = {
            "admins": member_names([row for row in chart_members if row.is_admin]),
            **{role: member_names([row for row in chart_members if row.role == role])
               for role in ("reader", "teacher", "parent", "student")},
            "read_access": member_names([row for row in chart_members
                                         if row.read_access and row.role != "reader" and not row.is_admin]),
        }
        chart_policy = D.chart_policy(db, project.id)
        enabled_roles = [t("r7d.access.admins")] + [
            t("r7e.admin.role_pl_reader") if role == "reader" else t(f"c6a.role_pl_{role}")
            for role in ("reader", "teacher", "parent", "student") if chart_policy[role]
        ]
        return render(request, "admin7/project_settings.html", {
            "project": project, "project_name": C.campaign_name(project, lang),
            "student": db.get(Student, project.student_id), "series": H.list_series(db),
            "students": list(db.scalars(select(Student).where(
                Student.id.in_(access.visible_student_ids(db, request.state.user.email)))
                .order_by(Student.name)).all()),
            "roles": ("teacher", "student", "parent", "reader"),
            "global_domains": {r: access.global_domains(db, r) for r in ROLES},
            "project_domains": {r: access.project_domains(db, project.id, r) for r in ROLES},
            "recipients": recipients, "logs": logs, "errors": errors or {}, "values": values or {},
            "test_result": test_result, "smtp_configured": settings.smtp_configured,
            "chart_policy": chart_policy,
            "chart_policy_summary": t("r7e.admin.chart_access_summary", roles=" · ".join(enabled_roles)),
            "chart_member_names": chart_member_names,
        }, status)

    @app.post("/admin/projects/{cid}/settings/test-mail")
    def project_test_mail(request: Request, cid: int, user=Depends(require_user),
                          form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        project = require_project_admin(cid, user, db)
        recipient = access.norm(_first(form, "email") or user.email)
        t = ctx.translations.translator(request_lang(request))
        msg = mailer.build_test_message(request_lang(request), t, settings, recipient)
        try:
            ctx.send_mail(settings, msg)
            ok, error = True, ""
        except Exception as exc:
            ok, error = False, str(exc)
        db.add(NotifyLog(recipient=recipient, entry_id=None, project_id=cid, ok=ok,
                         error=error, kind="test"))
        db.commit()
        return settings_page(request, db, project, test_result={"ok": ok, "message": error})

    # --------------------------------------------------------------------- copy
    def copy_page(request, db, source, values=None, errors=None, copied=None, status=200):
        user = request.state.user
        student_ids = access.managed_student_ids(db, user.email)
        return render(request, "admin7/project_copy.html", {
            "source": source, "students": list(db.scalars(select(Student).where(
                Student.id.in_(student_ids)).order_by(Student.name)).all()) if student_ids else [],
            "values": values or {**{f"name_{l}": (source.name or {}).get(l, "") for l in ("fr", "lt", "en")},
                                  "student_id": str(source.student_id or "")},
            "errors": errors or {}, "copied": copied,
        }, status)

    @app.get("/admin/projects/{cid}/copy")
    def project_copy(request: Request, cid: int, user=Depends(require_user), db: Session = Depends(get_db)):
        return copy_page(request, db, require_project_admin(cid, user, db))

    @app.post("/admin/projects/{cid}/copy")
    def project_copy_save(request: Request, cid: int, user=Depends(require_user),
                          form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        source = require_project_admin(cid, user, db)
        names, raw_student, start = _labels(form), _first(form, "student_id"), ctx.today()
        errors = {}
        student = db.get(Student, int(raw_student)) if raw_student.isdigit() else None
        if student is not None and student.id not in access.managed_student_ids(db, user.email):
            student = None
        if not names["fr"]: errors["name_fr"] = "error.required"
        if student is None: errors["student_id"] = "r7b.error.student_not_found"
        values = {**{f"name_{k}": v for k, v in names.items()}, "student_id": raw_student}
        if errors:
            return copy_page(request, db, source, values, errors, status=422)
        target = projects.copy_project(db, source, names=names, student_id=student.id,
                                       by_email=user.email, start_date=start)
        db.commit()
        return copy_page(request, db, source, copied=target)

    # --------------------------------------------------------------- owner users
    def directory_page(request, db, user, *, edit_id=None, errors=None, result=None, status=200):
        rows = users.directory(db, user.email)
        by_id = {p.id: p for p in db.scalars(select(Campaign)).all()}
        for row in rows:
            acc = row["account"]
            row["project_rows"] = [{**p, "role": None if p.get("owner") else p.get("role"),
                                    "project": by_id.get(p["project_id"])}
                                   for p in row["projects"] if by_id.get(p["project_id"])]
            row["has_password"] = auth_service.has_password(db, acc)
            row["status_view"] = auth_service.status(acc)
            row["last_local"] = to_local(acc.last_login_at, settings.tz) if acc.last_login_at else None
        return render(request, "admin7/users.html", {"rows": rows, "edit_id": edit_id,
                                                       "errors": errors or {}, "result": result}, status)

    @app.get("/admin/users")
    def owner_users(request: Request, user=Depends(ctx.require_owner), db: Session = Depends(get_db)):
        edit = request.query_params.get("edit")
        return directory_page(request, db, user, edit_id=int(edit) if edit and edit.isdigit() else None)

    @app.post("/admin/users/{account_id}")
    def owner_user_edit(request: Request, account_id: int, user=Depends(ctx.require_owner),
                        form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        acc = db.get(Account, account_id)
        if acc is None: raise ctx.NotFound()
        try:
            users.edit_account(db, acc, name=_first(form, "name"), email=_first(form, "email"),
                               by_email=user.email)
            db.commit()
        except ValueError as exc:
            db.rollback()
            return directory_page(request, db, user, edit_id=account_id,
                                  errors={"account": str(exc)}, status=422)
        flash.saved(request)  # Round 13: "Saved at HH:MM" on the next page
        return ctx.redirect("/admin/users")

    @app.post("/admin/users/{account_id}/block")
    def owner_user_block(request: Request, account_id: int, user=Depends(ctx.require_owner),
                         form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        acc = db.get(Account, account_id)
        if acc is None: raise ctx.NotFound()
        users.block(db, auth_service, acc, user.email); db.commit()
        return ctx.redirect("/admin/users")

    @app.post("/admin/users/{account_id}/unblock")
    def owner_user_unblock(request: Request, account_id: int, user=Depends(ctx.require_owner),
                           form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        acc = db.get(Account, account_id)
        if acc is None: raise ctx.NotFound()
        users.unblock(db, auth_service, acc, user.email); db.commit()
        return ctx.redirect("/admin/users")

    @app.post("/admin/users/{account_id}/resend")
    def owner_user_resend(request: Request, account_id: int, user=Depends(ctx.require_owner),
                          form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        acc = db.get(Account, account_id)
        if acc is None: raise ctx.NotFound()
        result = users.resend_access(db, auth_service, acc, user.email); db.commit()
        response = directory_page(request, db, user, result={"account": acc, **result})
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/admin/settings/domains")
    def global_domains_save(request: Request, user=Depends(ctx.require_owner),
                            form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        try:
            for role in ROLES:
                access.set_global_domains(db, role, _first(form, f"domains_{role}"), user.email)
            db.commit()
        except ValueError:
            db.rollback()
            return ctx.redirect("/admin/settings?domain_error=1#domains")
        flash.saved(request)  # Round 13: "Saved at HH:MM" on the next page
        return ctx.redirect("/admin/settings#domains")

    # -------------------------------------------------------------- owner transfer
    def transfer_page(request, db, eligible=None, values=None, errors=None, result=None,
                      confirm=False, selected=None, status=200):
        if eligible is None:
            current_email = access.norm(request.state.user.email)
            eligible = [account for account in ownership.eligible_new_owners(db, auth_service)
                        if access.norm(account.email) != current_email]
        return render(request, "admin7/owner_transfer.html", {
            "eligible": eligible,
            "values": values or {"new_email": "", "confirmation": "", "keep_admin": True},
            "errors": errors or {}, "result": result, "confirm": confirm, "selected": selected,
        }, status)

    @app.get("/admin/owner/transfer")
    def owner_transfer_page(request: Request, user=Depends(ctx.require_owner), db: Session = Depends(get_db)):
        return transfer_page(request, db)

    @app.post("/admin/owner/transfer")
    def owner_transfer_save(request: Request, user=Depends(ctx.require_owner),
                            form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        values = {"new_email": _first(form, "new_email"),
                  "confirmation": _first(form, "confirmation"), "keep_admin": _checked(form, "keep_admin")}
        phase = _first(form, "phase") or "confirm"
        if phase == "confirm":
            eligible = ownership.eligible_new_owners(db, auth_service)
            selected = next((account for account in eligible if account.email == values["new_email"]), None)
            if selected is None:
                return transfer_page(request, db, eligible=eligible, values=values,
                                     errors={"form": "active_account_required"}, status=422)
            if values["confirmation"].strip().lower() != values["new_email"].strip().lower():
                return transfer_page(request, db, eligible=eligible, values=values,
                                     errors={"form": "confirmation_mismatch"}, status=422)
            return transfer_page(request, db, eligible=eligible, values=values,
                                 confirm=True, selected=selected)
        try:
            result = ownership.transfer_owner(db, auth_service, current_email=user.email,
                                              new_email=values["new_email"],
                                              confirmation=values["confirmation"],
                                              keep_admin=values["keep_admin"])
            old_acc, new_acc = account_for(db, result["old_owner"]), account_for(db, result["new_owner"])
            for acc, is_new in ((new_acc, True), (old_acc, False)):
                tr = ctx.translations.translator(acc.lang or "fr")
                msg = project_mails.owner_transfer(
                    settings, tr, to=acc.email, name=acc.name or acc.email,
                    other_name=((f"{old_acc.name} ({old_acc.email})" if old_acc.name else old_acc.email)
                                if is_new else
                                (f"{new_acc.name} ({new_acc.email})" if new_acc.name else new_acc.email)),
                    new_owner=is_new, kept_admin=result["kept_admin"], actor=old_acc.name or old_acc.email,
                    at=to_local(ctx.now(), settings.tz).strftime("%d.%m.%Y %H:%M"),
                    url=(f"{settings.base_url}/admin/settings" if is_new else f"{settings.base_url}/projects"),
                    lang=acc.lang or "fr", project_count=len(result["project_ids"]))
                try: ctx.send_mail(settings, msg)
                except Exception: pass
            audit.record(db, "access.owner_transferred", actor_email=user.email, object_type="account",
                         object_id=result["new_owner"], object_label=result["new_owner"],
                         changes={"owner": [result["old_owner"], result["new_owner"]]},
                         meta={"kept_admin": result["kept_admin"]})
            db.commit()
        except (ownership.OwnerTransferError, ValueError) as exc:
            db.rollback()
            return transfer_page(request, db, values=values, errors={"form": str(exc)}, status=422)
        return transfer_page(request, db, eligible=[], result=result)
