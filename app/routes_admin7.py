"""Round-7b multi-project administration screens.

This module deliberately contains only the new project-scoped/owner-scoped
surface.  The mature questionnaire, fill, chart and entry implementations stay
in :mod:`routes_admin5`; registering this module first lets the handful of
replaced paths use the multi-project contract without forking those screens.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
import csv
import io
from typing import Any

from baltcore_auth import Account
from fastapi import Depends, FastAPI, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import access, campaigns as C, charts7 as D, holidays as H, invites5, lists as L, mailer, roles as R
from .anonymity import ADMIN_VIEW, author_display
from . import ownership, project_mails, projects, users
from .db import (Absence, Campaign, CampaignReader, NotifyLog, ProjectMember,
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


def _parse_date(raw: str) -> date | None:
    try:
        return date.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def _labels(form: dict) -> dict[str, str]:
    return {lang: _first(form, f"name_{lang}") for lang in ("fr", "lt", "en")}


def _fmt(day: date | None) -> str:
    return day.strftime("%d.%m.%Y") if day else ""


def register(app: FastAPI, ctx: RouteContext) -> None:
    settings, auth_service = ctx.settings, ctx.auth
    get_db, require_user = ctx.get_db, ctx.require_user

    # Keep one-off Jinja compilation out of the first Dynamics request.  The
    # page is intentionally SVG-heavy, so compiling its layout and imported
    # macros lazily otherwise dominates an otherwise sub-300 ms first load.
    for template_name in ("base.html", "admin5/_layout.html", "admin5/charts.html",
                          "user5/reader_charts.html", "dyn/_panel.html", "dyn/_charts.html"):
        app.state.templates.env.get_template(template_name)

    def render(request: Request, template: str, data: dict | None = None, status: int = 200):
        from . import nav
        lang = request_lang(request)
        user = getattr(request.state, "user", None)
        base: dict[str, Any] = {"r5_css": HEAD, "fmt": _fmt,
                                "r7key": lambda suffix: "r7b." + suffix,
                                "r7dkey": lambda suffix: "r7d." + suffix}
        if user is not None:
            respondent = user.as_respondent()
            with request.app.state.sessionmaker() as nav_db:
                pid = request.path_params.get("cid")
                project_id = int(pid) if isinstance(pid, (str, int)) and str(pid).isdigit() else None
                dynamics_page = getattr(request.scope.get("route"), "name", "") == "project_dynamics"
                model = nav.nav_context(
                    nav_db, account=user, email=user.email, role=respondent.role,
                    is_admin=user.is_admin, is_reader=user.role in ("reader", "parent"),
                    today=ctx.today(), tz=settings.tz, project_id=project_id)
                if dynamics_page:
                    tr = ctx.t_for(request)
                    for item in model.get("projects", []):
                        item["name"] = C.campaign_name(item["project"], lang)
                        item["role_label"] = tr(f"r7b.role.{item['role']}")
                        if access.can_manage_project(nav_db, item["id"], user.email):
                            item["url"] = f"/admin/campaigns/{item['id']}"
                        elif access.can_read_project(nav_db, item["id"], user.email):
                            item["url"] = f"/reader/entries?project={item['id']}"
                        else:
                            item["url"] = f"/fill?project={item['id']}"
                    model["multi_project"] = any(
                        not item["project"].is_legacy for item in model.get("projects", []))
                    model["manages_any"] = bool(access.managed_project_ids(nav_db, user.email))
                    # A context callable overrides the global helper.  Base
                    # and main-nav blocks therefore reuse this one model.
                    base["r7_nav_context"] = lambda _request, _user: model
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

    def dynamics_query(request: Request, db: Session, project: Campaign, email: str):
        """Apply a selected/default saved view only when no settings override it."""
        views = D.visible_views(db, project.id, email)
        query, selected, modified = D.query_from_saved_view(
            request.query_params, project, views, D.default_view(db, project.id))
        return query, views, selected, modified

    def dynamics_vm(request: Request, db: Session, project: Campaign, user, *, admin: bool):
        lang, t = request_lang(request), ctx.t_for(request)
        query, views, selected, modified = dynamics_query(request, db, project, user.email)
        owner_emails = {view.owner_email for view in views}
        owner_accounts = {a.email: a for a in db.scalars(select(Account).where(
            Account.email.in_(owner_emails))).all()} if owner_emails else {}
        for view in views:
            account = owner_accounts.get(view.owner_email)
            view.owner_label = (ctx.t_for(request)("r7e.you") if view.owner_email == user.email else
                                (account.name if account is not None and account.name else view.owner_email))
        member = access.membership(db, project.id, user.email)
        viewer_role = "admin" if admin else (member.role if member else user.role)
        if viewer_role == "teacher" and query.view_as == "gap":
            query = replace(query, view_as="over_time",
                            chart_types=tuple(item for item in query.chart_types if item[1] != "gap"))
        if request.query_params.get("manage"):
            return {"dyn": {"charts": []}, "dq": query, "filter_options": {},
                    "saved_views": views, "selected_view": selected, "chart_admin": admin,
                    "view_modified": modified, "viewer_role": viewer_role}
        # Options are based on the visible data before the user's narrowing filters.
        broad = replace(query, subjects=(), roles=(), questionnaires=(), authors=(), moments=(), weekdays=())
        broad_records = D.answer_records(db, project, broad, settings.tz, lang, t,
                                         viewer_email=user.email, viewer_role=viewer_role,
                                         viewer_is_admin=admin)
        records = D._filter_records(broad_records, query)
        model = D.build_charts(db, project, query, records, ctx.today(), settings.tz, lang, t,
                               allow_gap=viewer_role != "teacher")
        options = D.filter_options(broad_records, project, lang, t)
        options["before_after"] = D.before_after_options(db, project, lang, t)
        return {"dyn": model, "dq": query, "filter_options": options,
                "saved_views": views, "selected_view": selected, "chart_admin": admin,
                "view_modified": modified, "viewer_role": viewer_role}

    @app.get("/admin/campaigns/{cid}/charts")
    def project_dynamics(request: Request, cid: int, user=Depends(require_user),
                         db: Session = Depends(get_db)):
        project = db.get(Campaign, cid)
        if project is None:
            raise ctx.NotFound()
        access.require_manage(db, cid, user.email)
        if access.is_unmigrated_legacy(db, cid):
            # Keep the pre-migration page contract until migrate7b has
            # materialised project membership/student rows.
            legacy = next((route.endpoint for route in request.app.routes
                           if getattr(route, "path", None) == "/admin/campaigns/{cid}/charts"
                           and getattr(route.endpoint, "__name__", "") == "campaign_charts"), None)
            if legacy is None:
                raise ctx.NotFound()
            return legacy(request=request, cid=cid, user=user, db=db)
        from .routes_admin5 import camp_vm
        lang, t = request_lang(request), ctx.t_for(request)
        return render(request, "admin5/charts.html", {
            "project": project, "cv": camp_vm(db, project, ctx.today(), t, lang, settings.tz),
            **dynamics_vm(request, db, project, user, admin=True)})

    @app.get("/projects/{cid}/dynamics.csv")
    def dynamics_csv(request: Request, cid: int, user=Depends(require_user),
                     db: Session = Depends(get_db)):
        project = db.get(Campaign, cid)
        if project is None:
            raise ctx.NotFound()
        if not D.has_chart_access(db, cid, user.email):
            raise access.AccessError("charts_required")
        admin = access.can_manage_project(db, cid, user.email)
        model = dynamics_vm(request, db, project, user, admin=admin)["dyn"]
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerows(D.csv_rows(model))
        return Response(stream.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="dynamics-{cid}.csv"'})

    @app.post("/projects/{cid}/dynamics/views")
    def dynamics_view_save(request: Request, cid: int, user=Depends(require_user),
                           form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        project = db.get(Campaign, cid)
        if project is None or not D.has_chart_access(db, cid, user.email):
            raise access.AccessError("charts_required")
        query = D.parse_query(request.query_params, project)
        admin = access.can_manage_project(db, cid, user.email)
        target = f"/admin/campaigns/{cid}/charts" if admin else f"/reader/charts?project={cid}"
        try:
            row = D.save_view(db, cid, user.email, _first(form, "name"), query.params(),
                              shared=_first(form, "scope") == "shared",
                              is_default=_checked(form, "is_default"), admin=admin)
            db.commit()
        except (ValueError, PermissionError) as exc:
            db.rollback()
            sep = "&" if "?" in target else "?"
            return ctx.redirect(f"{target}{sep}view_error={str(exc)}")
        sep = "&" if "?" in target else "?"
        return ctx.redirect(f"{target}{sep}view={row.id}")

    def editable_view(db: Session, cid: int, vid: int) -> D.SavedChartView:
        row = db.get(D.SavedChartView, vid)
        if row is None or row.project_id != cid:
            raise ctx.NotFound()
        return row

    @app.post("/projects/{cid}/dynamics/views/{vid}/overwrite")
    def dynamics_view_overwrite(request: Request, cid: int, vid: int, user=Depends(require_user),
                                form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        project = db.get(Campaign, cid)
        if project is None or not D.has_chart_access(db, cid, user.email):
            raise access.AccessError("charts_required")
        row = editable_view(db, cid, vid)
        admin = access.can_manage_project(db, cid, user.email)
        target = f"/admin/campaigns/{cid}/charts" if admin else f"/reader/charts?project={cid}"
        try:
            D.overwrite_view(db, row, user.email,
                             D.parse_query(request.query_params, project).params(), admin=admin)
            db.commit()
        except PermissionError as exc:
            db.rollback()
            sep = "&" if "?" in target else "?"
            return ctx.redirect(f"{target}{sep}view_error={str(exc)}")
        sep = "&" if "?" in target else "?"
        return ctx.redirect(f"{target}{sep}view={vid}")

    @app.post("/projects/{cid}/dynamics/views/{vid}/rename")
    def dynamics_view_rename(request: Request, cid: int, vid: int, user=Depends(require_user),
                             form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        row = editable_view(db, cid, vid)
        admin = access.can_manage_project(db, cid, user.email)
        target = f"/admin/campaigns/{cid}/charts?manage=1" if admin else \
            f"/reader/charts?project={cid}&manage=1"
        try:
            D.rename_view(db, row, user.email, _first(form, "name"), admin=admin)
            db.commit()
        except (ValueError, PermissionError) as exc:
            db.rollback()
            return ctx.redirect(f"{target}&view_error={str(exc)}")
        return ctx.redirect(target)

    @app.post("/projects/{cid}/dynamics/views/{vid}/delete")
    def dynamics_view_delete(request: Request, cid: int, vid: int, user=Depends(require_user),
                             form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        row = editable_view(db, cid, vid)
        admin = access.can_manage_project(db, cid, user.email)
        target = f"/admin/campaigns/{cid}/charts" if admin else f"/reader/charts?project={cid}"
        try:
            D.delete_view(db, row, user.email, admin=admin)
            db.commit()
        except (ValueError, PermissionError) as exc:
            db.rollback()
            sep = "&" if "?" in target else "?"
            return ctx.redirect(f"{target}{sep}view_error={str(exc)}")
        return ctx.redirect(target)

    @app.post("/projects/{cid}/dynamics/views/{vid}/default")
    def dynamics_view_default(request: Request, cid: int, vid: int, user=Depends(require_user),
                              form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        access.require_manage(db, cid, user.email)
        D.set_default_view(db, editable_view(db, cid, vid), admin=True)
        db.commit()
        return ctx.redirect(f"/admin/campaigns/{cid}/charts")

    def account_for(db: Session, email: str) -> Account:
        row = db.scalar(select(Account).where(Account.email == access.norm(email)))
        if row is None:
            raise ctx.NotFound()
        return row

    def student_choices(db: Session, user, request: Request | None = None) -> list[Student]:
        q = select(Student).order_by(Student.name, Student.id)
        if not access.is_owner(db, user.email):
            ids = access.visible_student_ids(db, user.email)
            q = q.where(Student.id.in_(ids))
        rows = list(db.scalars(q).all())
        pending = request.session.get("r7b_pending_student") if request is not None else None
        if not access.is_owner(db, user.email) and isinstance(pending, int):
            card = db.get(Student, pending)
            if card is not None and card not in rows and not access.student_project_ids(db, card.id):
                rows.append(card)
        return rows

    def modern_ui(db: Session) -> bool:
        """Production migration gives every existing project a membership.

        A campaign without one is therefore an old test/API shape; keep the
        old form contract until all projects have crossed the boundary.
        """
        ids = list(db.scalars(select(Campaign.id)).all())
        if not ids:
            return True
        if not any(not access.project_has_members(db, pid) for pid in ids):
            return True
        owner = __import__("app.migrate7b", fromlist=["owner_email"]).owner_email(db)
        return db.scalar(select(ProjectMember.project_id).where(ProjectMember.email != owner).limit(1)) is not None

    # ---------------------------------------------------------------- projects
    @app.get("/admin/campaigns")
    def project_list(request: Request, user=Depends(require_user), db: Session = Depends(get_db)):
        require_any_project_admin(user, db)
        # The owner has the cross-project management table.  Project admins
        # use the participant-style project cards so there is no second,
        # competing "Projects" management surface.
        if not access.is_owner(db, user.email):
            return ctx.redirect("/projects")
        from .routes_admin5 import campaigns_vm
        lang, t = request_lang(request), ctx.t_for(request)
        allowed = access.managed_project_ids(db, user.email)
        rows = [r for r in campaigns_vm(db, ctx.today(), t, lang) if r["campaign"].id in allowed]
        for row in rows:
            project = row["campaign"]
            row["student"] = db.get(Student, project.student_id) if project.student_id else None
            member_counts = dict(db.execute(select(ProjectMember.role, func.count()).where(
                ProjectMember.project_id == project.id).group_by(ProjectMember.role)).all())
            if not member_counts:
                respondent_emails = set(db.scalars(select(StageRespondent.email).join(
                    Stage, Stage.id == StageRespondent.stage_id).where(
                    Stage.campaign_id == project.id)).all())
                for email in respondent_emails:
                    role = R.get_role(db, email, settings)
                    member_counts[role] = member_counts.get(role, 0) + 1
                member_counts["reader"] = len(set(db.scalars(select(CampaignReader.email).where(
                    CampaignReader.campaign_id == project.id)).all()))
            row["sub"] = t("r7c.admin.projects_members",
                           teachers=member_counts.get("teacher", 0),
                           parents=member_counts.get("parent", 0),
                           students=member_counts.get("student", 0),
                           readers=member_counts.get("reader", 0))
            admins = list(db.scalars(select(ProjectMember.email).where(
                ProjectMember.project_id == project.id, ProjectMember.is_admin.is_(True))).all())
            accounts = {a.email: a for a in db.scalars(select(Account).where(Account.email.in_(admins))).all()} \
                if admins else {}
            row["admin_names"] = [accounts[e].name or e for e in admins if e in accounts]
        return render(request, "admin5/campaigns.html", {
            "camps": rows, "owner_view": access.is_owner(db, user.email)})

    def project_form(request: Request, db: Session, user, values: dict, errors: dict,
                     status: int = 200, modern: bool = True):
        return render(request, "admin5/campaign_form.html", {
            "mode": "new", "values": values, "errors": errors, "c": None,
            "started": False, "series": H.list_series(db), "cname": "",
            "students": student_choices(db, user, request), "r7b_project_form": modern,
            "owner_view": access.is_owner(db, user.email),
        }, status)

    @app.get("/admin/campaigns/new")
    def project_new(request: Request, user=Depends(require_user), db: Session = Depends(get_db)):
        require_any_project_admin(user, db)
        series = H.default_series(db)
        choices = student_choices(db, user, request)
        requested = request.query_params.get("student_id")
        selected = requested if requested and any(str(x.id) == requested for x in choices) else \
            (str(choices[0].id) if choices else "")
        modern = modern_ui(db)
        return project_form(request, db, user, {
            "name_fr": "", "name_lt": "", "name_en": "",
            "student_id": selected,
            "start_date": ctx.today().isoformat() if modern else "", "public_holidays": H.LT,
            "holiday_series": str(series.id) if series else "",
        }, {}, modern=modern)

    @app.post("/admin/campaigns")
    def project_create(request: Request, user=Depends(require_user), form: dict = Depends(ctx.csrf_form),
                       db: Session = Depends(get_db)):
        require_any_project_admin(user, db)
        # Compatibility for the pre-membership fixtures and old deployments:
        # use the established campaign validator until a project membership
        # exists.  Production migration creates memberships atomically.
        if not modern_ui(db):
            values, errors, data = C.validate_campaign_form(form, None, ctx.today(), db)
            if errors:
                return project_form(request, db, user, values, errors, 422, modern=False)
            project = C.create_campaign(db, data)
            student = db.scalars(select(Student).order_by(Student.id)).first()
            project.student_id = student.id if student else None
            db.add(ProjectMember(project_id=project.id, email=access.norm(user.email), role="reader",
                                 is_admin=True, read_access=True, added_by=access.norm(user.email)))
            db.commit()
            return ctx.redirect(f"/admin/campaigns/{project.id}")
        names, errors = _labels(form), {}
        if not names["fr"]:
            errors["name_fr"] = "error.required"
        start = _parse_date(_first(form, "start_date")) or ctx.today()
        raw_student = _first(form, "student_id")
        student = db.get(Student, int(raw_student)) if raw_student.isdigit() else None
        pending = request.session.get("r7b_pending_student")
        pending_ok = bool(student is not None and student.id == pending and
                          not access.student_project_ids(db, student.id))
        if student is None or (not access.is_owner(db, user.email) and
                student.id not in access.visible_student_ids(db, user.email) and not pending_ok):
            errors["student_id"] = "r7b.error.student_not_found"
        ph = _first(form, "public_holidays", H.LT)
        if ph not in H.PUBLIC_CODES:
            errors["public_holidays"] = "error.invalid"
        raw_series = _first(form, "holiday_series")
        series_id = int(raw_series) if raw_series.isdigit() else None
        if series_id is not None and db.get(__import__("app.db", fromlist=["HolidaySeries"]).HolidaySeries,
                                            series_id) is None:
            errors["holiday_series"] = "error.invalid"
        values = {**{f"name_{k}": v for k, v in names.items()}, "student_id": raw_student,
                  "start_date": _first(form, "start_date"), "public_holidays": ph,
                  "holiday_series": raw_series}
        if errors:
            return project_form(request, db, user, values, errors, 422)
        project = projects.create_project(db, names=names, student_id=student.id,
                                          by_email=user.email, start_date=start,
                                          public_holidays=ph, holiday_series_id=series_id)
        db.commit()
        if request.session.get("r7b_pending_student") == student.id:
            request.session.pop("r7b_pending_student", None)
        return ctx.redirect(f"/admin/campaigns/{project.id}")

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
                          "dates": f"{project.start_date.strftime('%d.%m.%Y')}–"
                                   f"{(C.schedule(project)[-1].end.strftime('%d.%m.%Y') if C.schedule(project) and C.schedule(project)[-1].end else '…')}"}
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
            return ctx.redirect(f"/admin/campaigns/new?student_id={card.id}")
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

    @app.get("/admin/campaigns/{cid}/members")
    def members(request: Request, cid: int, user=Depends(require_user), db: Session = Depends(get_db)):
        project = require_project_admin(cid, user, db)
        return members_page(request, db, project)

    @app.post("/admin/campaigns/{cid}/members/invite")
    def members_invite(request: Request, cid: int, user=Depends(require_user),
                       form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        project = require_project_admin(cid, user, db)
        raw, role, lang = _first(form, "list"), _first(form, "role"), _first(form, "lang", "fr")
        values = {"list": raw, "role": role, "lang": lang,
                  "is_admin": _checked(form, "is_admin"), "read_access": _checked(form, "read_access")}
        if role not in ROLES or lang not in ("fr", "lt", "en"):
            return members_page(request, db, project, errors={"form": "invalid_role"},
                                form=values, status=422)
        checked = access.validate_invite_lines(db, cid, raw, role)
        good, bad = [x for x in checked if not x.error], [x for x in checked if x.error]
        before = {x.email for x in db.scalars(select(Account).where(
            Account.email.in_([x.email for x in good]))).all()} if good else set()
        invited = []
        if good:
            # Domain policy was checked above; authentication itself accepts an
            # invited address from any domain in round 7b.
            translator = ctx.translations.translator(lang)
            student = db.get(Student, project.student_id) if project.student_id else None
            inviter = account_for(db, user.email)
            invite_kwargs = invites5.invite_mail_kwargs(role)
            invite_kwargs.update({
                "mail_subject_key": "r7b.invite.subject",
                "mail_context": {
                    "project": C.campaign_name(project, lang),
                    "project_name": C.campaign_name(project, lang),
                    "role": translator(f"r7b.admin.role.{role}"),
                    "role_label": translator(f"r7b.admin.role.{role}"),
                    "student_label": student.label if student else "",
                    "subjects": [],
                    "inviter": inviter.name or inviter.email,
                    "project_dates": f"{_fmt(project.start_date)} → {_fmt(C.campaign_end(project))}",
                },
                "allow_any_domain": True,
            })
            auth_service.import_invites(db, "\n".join(x.email for x in good), lang, **invite_kwargs)
            for item in good:
                acc = db.scalar(select(Account).where(Account.email == item.email))
                if acc is None:
                    continue
                member = access.add_member(db, cid, item.email, role, user.email,
                                           is_admin=values["is_admin"],
                                           read_access=values["read_access"])
                invited.append(item.email)
                if item.email in before:
                    labels = [L.label(x, lang) for x in access.teacher_subjects(db, cid, item.email)]
                    msg = project_mails.project_member(
                        settings, ctx.translations.translator(acc.lang or lang), to=acc.email,
                        name=acc.name or acc.email, project=C.campaign_name(project, acc.lang or lang),
                        role=ctx.translations.translator(acc.lang or lang)(f"r7b.admin.role.{member.role}"),
                        student=(db.get(Student, project.student_id).label if project.student_id else ""),
                        dates=f"{_fmt(project.start_date)} – {_fmt(C.campaign_end(project))}",
                        actor=(account_for(db, user.email).name or user.email),
                        url=f"{settings.base_url}/projects", subjects=labels, lang=acc.lang or lang)
                    try:
                        ctx.send_mail(settings, msg)
                    except Exception:
                        pass
            db.commit()
        result = {"invited": invited, "bad": bad, "role": role}
        return members_page(request, db, project, result=result,
                            form={**values, "list": "\n".join(x.email for x in bad)},
                            status=422 if bad and not invited else 200)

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

    @app.get("/admin/campaigns/{cid}/members/{email}/role")
    def member_role_page(request: Request, cid: int, email: str, user=Depends(require_user),
                         db: Session = Depends(get_db)):
        project = require_project_admin(cid, user, db)
        member = access.membership(db, cid, email)
        if member is None:
            raise ctx.NotFound()
        return role_change_page(request, db, project, member)

    @app.post("/admin/campaigns/{cid}/members/{email}/role")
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
        return ctx.redirect(f"/admin/campaigns/{cid}/members")

    @app.post("/admin/campaigns/{cid}/members/access")
    def member_access(request: Request, cid: int, user=Depends(require_user),
                      form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        project = require_project_admin(cid, user, db)
        emails = form.get("member_email", []) or form.get("email", [])
        admin_values = set(form.get("is_admin", []) + form.get("admin", []))
        read_values = set(form.get("read_access", []) + form.get("read", []))
        try:
            for email in emails:
                member = access.membership(db, cid, email)
                if member is not None:
                    access.set_member_access(db, member, user.email,
                                             is_admin=email in admin_values,
                                             read_access=email in read_values)
        except ValueError as exc:
            db.rollback()
            return members_page(request, db, project, errors={"access": str(exc)}, status=422)
        db.commit()
        return ctx.redirect(f"/admin/campaigns/{cid}/members")

    @app.post("/admin/campaigns/{cid}/members/{email}/subjects")
    def member_subjects(request: Request, cid: int, email: str, user=Depends(require_user),
                        form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        require_project_admin(cid, user, db)
        try:
            ids = [int(x) for x in form.get("subject_ids", [])]
            access.set_teacher_subjects(db, cid, email, ids, user.email)
        except (ValueError, TypeError):
            db.rollback()
            return ctx.redirect(f"/admin/campaigns/{cid}/members?subjects={email}")
        db.commit()
        return ctx.redirect(f"/admin/campaigns/{cid}/members")

    @app.post("/admin/campaigns/{cid}/members/{email}/resend")
    def member_resend(request: Request, cid: int, email: str, user=Depends(require_user),
                      form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        require_project_admin(cid, user, db)
        if access.membership(db, cid, email) is None:
            raise ctx.NotFound()
        users.resend_access(db, auth_service, account_for(db, email), user.email)
        db.commit()
        return ctx.redirect(f"/admin/campaigns/{cid}/members?resent=1")

    @app.post("/admin/campaigns/{cid}/members/{email}/remove")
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
        return ctx.redirect(f"/admin/campaigns/{cid}/members")

    @app.post("/admin/campaigns/{cid}/members/recipients")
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
        return ctx.redirect(f"/admin/campaigns/{cid}/members#recipients")

    @app.post("/admin/campaigns/{cid}/members/recipients/{rid}/delete")
    def recipient_delete(request: Request, cid: int, rid: int, user=Depends(require_user),
                         form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        require_project_admin(cid, user, db)
        row = db.get(ProjectNotifyRecipient, rid)
        if row is None or row.project_id != cid:
            raise ctx.NotFound()
        db.delete(row); db.commit()
        return ctx.redirect(f"/admin/campaigns/{cid}/members#recipients")

    # ---------------------------------------------------------- absences/settings
    def absence_page(request, db, project, values=None, errors=None, status=200):
        lang, t = request_lang(request), ctx.t_for(request)
        absences = H.list_absences(db, project.student_id)
        accounts = {a.email: a for a in db.scalars(select(Account).where(
            Account.email.in_([a.created_by for a in absences]))).all()} if absences else {}
        rows = []
        for absence in absences:
            creator = accounts.get(absence.created_by)
            creator_role = absence.created_by_role
            creator_member = access.membership(db, project.id, absence.created_by)
            if creator_member is not None:
                creator_role = creator_member.role
            display = (author_display(db, creator, ADMIN_VIEW, role=creator_role,
                                      t=t, lang=lang).label if creator is not None
                       else absence.created_by)
            rows.append({
                "absence": absence,
                "school_days": H.school_days(
                    absence.start, absence.end,
                    H.public_holidays(project.public_holidays or H.LT,
                                      absence.start, absence.end)),
                "creator_name": display,
                "created_local": to_local(absence.created_at, settings.tz),
            })
        return render(request, "admin7/absences.html", {
            "project": project, "student": db.get(Student, project.student_id), "rows": rows,
            "project_count": db.scalar(select(func.count(Campaign.id)).where(
                Campaign.student_id == project.student_id)) or 0,
            "values": values or {"start": "", "end": "", "category": "maladie"},
            "errors": errors or {}, "cats": H.ABS_CATEGORIES,
        }, status)

    @app.get("/admin/campaigns/{cid}/absences")
    def project_absences(request: Request, cid: int, user=Depends(require_user),
                         db: Session = Depends(get_db)):
        return absence_page(request, db, require_project_admin(cid, user, db))

    @app.post("/admin/campaigns/{cid}/absences")
    def project_absence_add(request: Request, cid: int, user=Depends(require_user),
                            form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        project = require_project_admin(cid, user, db)
        values, errors, data = H.validate_absence_form(form, "admin", ctx.today())
        if errors:
            return absence_page(request, db, project, values, errors, 422)
        H.add_absence(db, data, user.email, "admin", now=ctx.now(), student_id=project.student_id)
        db.commit()
        return ctx.redirect(f"/admin/campaigns/{cid}/absences")

    @app.post("/admin/campaigns/{cid}/absences/{aid}/delete")
    def project_absence_delete(request: Request, cid: int, aid: int, user=Depends(require_user),
                               form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        project = require_project_admin(cid, user, db)
        row = db.get(Absence, aid)
        if row is None or row.student_id != project.student_id:
            raise ctx.NotFound()
        H.delete_absence(db, row); db.commit()
        return ctx.redirect(f"/admin/campaigns/{cid}/absences")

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

    @app.get("/admin/campaigns/{cid}/settings")
    def project_settings(request: Request, cid: int, user=Depends(require_user),
                         db: Session = Depends(get_db)):
        return settings_page(request, db, require_project_admin(cid, user, db))

    @app.post("/admin/campaigns/{cid}/settings")
    def project_settings_save(request: Request, cid: int, user=Depends(require_user),
                              form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        project = require_project_admin(cid, user, db)
        section, errors = _first(form, "section"), {}
        try:
            if section == "name":
                names = _labels(form)
                if not names["fr"]:
                    raise ValueError("name_required")
                project.name = names
            elif section == "student":
                if project.status != C.DRAFT:
                    raise ValueError("student_locked")
                raw = _first(form, "student_id")
                student = db.get(Student, int(raw)) if raw.isdigit() else None
                if student is None or student.id not in access.visible_student_ids(db, user.email):
                    raise ValueError("student_not_found")
                project.student_id = student.id
            elif section == "calendar":
                ph = _first(form, "public_holidays")
                if ph not in H.PUBLIC_CODES:
                    raise ValueError("invalid")
                raw = _first(form, "holiday_series_id")
                if raw and (not raw.isdigit() or db.get(
                        __import__("app.db", fromlist=["HolidaySeries"]).HolidaySeries, int(raw)) is None):
                    raise ValueError("invalid")
                project.public_holidays = ph
                project.holiday_series_id = int(raw) if raw.isdigit() else None
            elif section == "domains":
                for role in ROLES:
                    access.set_project_domains(db, cid, role, _first(form, f"domains_{role}"), user.email)
            elif section == "charts":
                D.set_chart_policy(db, cid, readers=_checked(form, "charts_reader"),
                                   teachers=_checked(form, "charts_teacher"),
                                   parents=_checked(form, "charts_parent"),
                                   student=_checked(form, "charts_student"))
            else:
                raise ValueError("invalid")
            db.commit()
        except ValueError as exc:
            db.rollback()
            errors[section or "form"] = str(exc)
            return settings_page(request, db, project, errors, status=422)
        return ctx.redirect(f"/admin/campaigns/{cid}/settings")

    @app.post("/admin/campaigns/{cid}/settings/test-mail")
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

    @app.get("/admin/campaigns/{cid}/copy")
    def project_copy(request: Request, cid: int, user=Depends(require_user), db: Session = Depends(get_db)):
        return copy_page(request, db, require_project_admin(cid, user, db))

    @app.post("/admin/campaigns/{cid}/copy")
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
            db.commit()
        except (ownership.OwnerTransferError, ValueError) as exc:
            db.rollback()
            return transfer_page(request, db, values=values, errors={"form": str(exc)}, status=422)
        return transfer_page(request, db, eligible=[], result=result)
