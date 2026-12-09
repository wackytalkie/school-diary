"""Round-9 project administration routes."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Iterator
from urllib.parse import urlencode

from baltcore_auth import Account
from baltcore_auth.mail import plural_form
from fastapi import APIRouter, BackgroundTasks, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import flash
from . import access, audit, auth, campaigns, member_mails, charts7, datefmt, lifecycle10, fill as fill_service, holidays, invites5, join_links, lifecycle13, lists, projects, qstore, roles
from .core9 import (member_capabilities, project_dates, project_launch_readiness,
                    validate_project_dates)
from .db import (Absence, Campaign, CampaignReader, Entry, HolidaySeries, InvitationLink, ListItem,
                 NoLesson, PendingJoin, ProjectMember, ProjectNotifyRecipient, Question, Stage, StageRespondent, Student, User)
from .i18n import request_lang
from .security import get_csrf_token
from .views import to_local

router = APIRouter()
ROLES = ("teacher", "parent", "student", "reader")


def get_db(request: Request) -> Iterator[Session]:
    db = request.app.state.sessionmaker()
    try:
        yield db
    finally:
        db.close()


def require_user(request: Request, db: Session = Depends(get_db)):
    user = auth.current_user(request, db, request.app.state.auth, request.app.state.settings)
    request.state.user = user
    if user is None:
        raise request.app.state.ctx.LoginRequired()
    get_csrf_token(request.session)
    return user


def require_reading(request: Request, user=Depends(require_user), db: Session = Depends(get_db)):
    if user.role not in ("reader", "parent") and not access.readable_project_ids(db, user.email):
        raise request.app.state.ctx.Denied("forbidden")
    return user


async def csrf_form(request: Request) -> dict[str, list]:
    return await request.app.state.ctx.read_form(request)


def first(form: dict, key: str, default: str = "") -> str:
    value = (form.get(key) or [default])[0]
    return value.strip() if isinstance(value, str) else default


def checked(form: dict, key: str) -> bool:
    return first(form, key).lower() in ("1", "on", "true", "yes")


def parse_date(raw: str) -> date | None:
    try:
        return date.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def plural(t, lang: str, key: str, n: int, **kw) -> str:
    return t(f"{key}_{plural_form(lang, n)}", n=n, **kw)


def render(request: Request, template: str, data: dict | None = None, status: int = 200):
    datefmt.install(request.app.state.templates.env)
    t, lang = request.app.state.ctx.t_for(request), request_lang(request)
    payload = {"r5_css": ("/static/r5-common.css", "/static/r5-admin.css", "/static/admin9.css"),
               "pl": lambda key, n, **kw: plural(t, lang, key, n, **kw)}
    payload.update(data or {})
    project = payload.get("project")
    payload.setdefault("archived_project", bool(getattr(project, "archived_at", None)))
    return request.app.state.ctx.render(request, template, payload, status)


def legacy_endpoint(request: Request, name: str):
    """Find a later registered compatibility endpoint by function name."""
    for route in request.app.routes:
        endpoint = getattr(route, "endpoint", None)
        if getattr(endpoint, "__name__", "") == name:
            return endpoint
    raise request.app.state.ctx.NotFound()


def require_project(request: Request, db: Session, cid: int, user) -> Campaign:
    project = db.get(Campaign, cid)
    if project is None:
        raise request.app.state.ctx.NotFound()
    access.require_manage(db, cid, user.email)
    return project


def require_editable_questionnaire(request: Request, db: Session, user, *,
                                   sid: int | None = None,
                                   qid: int | None = None) -> Stage:
    """Apply the project lifecycle guard before delegating to the R9 editor."""
    stage = db.get(Stage, sid) if sid is not None else None
    if qid is not None:
        question = db.get(Question, qid)
        stage = db.get(Stage, question.stage_id) if question is not None else None
    if stage is None:
        raise request.app.state.ctx.NotFound()
    project = require_project(request, db, stage.campaign_id, user)
    if project.status in (campaigns.FINISHED, campaigns.CANCELLED):
        raise request.app.state.ctx.Denied("forbidden")
    return stage


# The Round-9 question editor owns the forms.  These earlier-registered
# integration routes preserve the established lifecycle rule, then hand the
# request to that editor unchanged.
@router.get("/admin/stages/{sid}/questions/new")
def guarded_question_new(request: Request, sid: int, user=Depends(require_user),
                         db: Session = Depends(get_db)):
    require_editable_questionnaire(request, db, user, sid=sid)
    from . import routes_q9
    return routes_q9.question_new(request=request, sid=sid, _user=user, db=db)


@router.post("/admin/stages/{sid}/questions")
def guarded_question_create(request: Request, sid: int, user=Depends(require_user),
                            form: dict = Depends(csrf_form),
                            db: Session = Depends(get_db)):
    require_editable_questionnaire(request, db, user, sid=sid)
    from . import routes_q9
    return routes_q9.question_create(request=request, sid=sid, _user=user,
                                     form=form, db=db)


@router.get("/admin/questions/{qid}/edit")
def guarded_question_edit(request: Request, qid: int, user=Depends(require_user),
                          db: Session = Depends(get_db)):
    require_editable_questionnaire(request, db, user, qid=qid)
    from . import routes_q9
    return routes_q9.question_edit(request=request, qid=qid, _user=user, db=db)


@router.post("/admin/questions/{qid}")
def guarded_question_update(request: Request, qid: int, user=Depends(require_user),
                            form: dict = Depends(csrf_form),
                            db: Session = Depends(get_db)):
    require_editable_questionnaire(request, db, user, qid=qid)
    from . import routes_q9
    return routes_q9.question_update(request=request, qid=qid, _user=user,
                                     form=form, db=db)


def pname(project: Campaign, request: Request) -> str:
    return campaigns.campaign_name(project, request_lang(request))


def date_text(day: date, t, *, year: bool = True) -> str:
    return datefmt.day(day, t, year=year)


def month_text(day: date, t, *, year: bool = False) -> str:
    return datefmt.month(day, t, year=year)


def date_range_text(start: date | None, end: date | None, t) -> str:
    return datefmt.range_(start, end, t)


def period(project: Campaign, t) -> str:
    start, end, source = project_dates(project)
    if start is not None and end is None and source == "questionnaires" \
            and any(stage.start_date is not None and stage.end_date is None for stage in project.stages):
        return f"{date_text(start, t)} · {t('r9q.schedule.open_ended')}"
    return date_range_text(start, end, t)


def accounts(db: Session, emails) -> dict[str, Account]:
    emails = set(emails)
    return {row.email: row for row in db.scalars(select(Account).where(
        Account.email.in_(emails))).all()} if emails else {}


def student_choices(db: Session, user) -> list[Student]:
    if access.is_owner(db, user.email):
        return list(db.scalars(select(Student).order_by(Student.name, Student.id)).all())
    ids = access.visible_student_ids(db, user.email)
    return list(db.scalars(select(Student).where(Student.id.in_(ids)).order_by(Student.name)).all())


@router.get("/reader/calendar")
def reader_completion(request: Request, user=Depends(require_reading), db: Session = Depends(get_db)):
    response = legacy_endpoint(request, "reader_calendar")(request=request, user=user, db=db)
    context = dict(getattr(response, "context", {}) or {})
    if not context:
        return response
    return render(request, "admin9/reader_completion.html", live_completion_context(context, request))


def live_completion_context(context: dict, request: Request) -> dict:
    """A2: completion pages list live questionnaires only (drafts are still being written) and use the
    shared short date family in the subtitle."""
    project = context.get("c") or (context.get("cv") or {}).get("c")
    if project is None:
        return context
    t = request.app.state.ctx.t_for(request)
    from sqlalchemy.orm import object_session
    live = live_stage_ids(object_session(project), project.stages)
    context["stage_choices"] = [(sid, label) for sid, label in context.get("stage_choices", []) if sid in live]
    start, end, _source = project_dates(project)
    context["completion_meta"] = {"dates": datefmt.range_(start, end, t),
                                  "count": plural(t, request_lang(request), "r9a.count.questionnaire", len(live))}
    return context


@router.get("/admin/projects/{cid}/fill")
def admin_completion(request: Request, cid: int, user=Depends(require_user), db: Session = Depends(get_db)):
    """Admin Completion (round-5 grid) with live questionnaires only; the grid itself stays the legacy one."""
    require_project(request, db, cid, user)
    response = legacy_endpoint(request, "campaign_fill")(request=request, cid=cid, user=user, db=db)
    context = dict(getattr(response, "context", {}) or {})
    if not context:
        return response
    return render(request, "admin5/fill.html", live_completion_context(context, request))


@router.get("/admin/projects")
def project_list(request: Request, user=Depends(require_user), db: Session = Depends(get_db)):
    managed = access.managed_project_ids(db, user.email)
    if not managed:
        raise request.app.state.ctx.Denied("forbidden")
    if not access.is_owner(db, user.email):
        return request.app.state.ctx.redirect("/projects")
    rows = []
    for project in campaigns.all_campaigns(db):
        if project.id not in managed:
            continue
        ready = project_launch_readiness(project)
        stage_rows = list(db.scalars(select(Stage).where(Stage.campaign_id == project.id)
                                     .order_by(Stage.position, Stage.id)).all())
        rows.append({
            "project": project, "name": pname(project, request),
            "student": db.get(Student, project.student_id) if project.student_id else None,
            "period": period(project, request.app.state.ctx.t_for(request)), "readiness": ready,
            "done": sum(step["done"] for step in ready["steps"]),
            "members": db.scalar(select(func.count()).select_from(ProjectMember).where(
                ProjectMember.project_id == project.id)) or 0,
            # Sheet 09: the card counts every questionnaire of the project, drafts included ("4 questionnaires").
            "questionnaires": len(stage_rows), "stages": stage_rows,
            "submissions": db.scalar(select(func.count()).select_from(Entry).join(
                Stage, Entry.stage_id == Stage.id).where(Stage.campaign_id == project.id)) or 0,
        })
    # Projects that still need setup come first (mockup admin-01): they are where work is waiting.
    rows.sort(key=lambda row: (row["project"].status != "draft", campaigns.name_sort_key(row["name"]), row["project"].id))
    # Round 10 (sheets 07/09): archived projects have their own tab, newest archive first.
    t0 = request.app.state.ctx.t_for(request)
    tz = request.app.state.settings.tz
    archived_rows = [row for row in rows if row["project"].archived_at is not None]
    rows = [row for row in rows if row["project"].archived_at is None]
    for row in archived_rows:
        project = row["project"]
        archived_day = to_local(project.archived_at, tz).date()
        _s, end, _src = project_dates(project)
        cancelled = campaigns.cancelled_on(project, tz)
        closed = (t0("r9a.arch.cancelled_on", date=datefmt.day(cancelled, t0, year=True)) if cancelled
                  else t0("r9a.arch.finished_on", date=datefmt.day(end, t0, year=True)) if end else "")
        row["archive_meta"] = " · ".join(x for x in (closed, t0("r9a.arch.archived_on",
                                         date=datefmt.day(archived_day, t0, year=True))) if x)
    archived_rows.sort(key=lambda row: row["project"].archived_at, reverse=True)
    tab = "archived" if request.query_params.get("tab") == "archived" and archived_rows else "active"
    notice = request.session.pop("r10_notice", None)
    # Keep mature view-model keys in the response context for integrations
    # which inspect templates rather than HTML.
    from .routes_admin5 import campaigns_vm
    t, lang = request.app.state.ctx.t_for(request), request_lang(request)
    camps = [row for row in campaigns_vm(db, request.app.state.ctx.today(), t, lang)
             if row["campaign"].id in managed]
    for row in camps:
        project = row["campaign"]
        counts = dict(db.execute(select(ProjectMember.role, func.count()).where(
            ProjectMember.project_id == project.id).group_by(ProjectMember.role)).all())
        if not counts:
            respondent_emails = set(db.scalars(select(StageRespondent.email).join(
                Stage, StageRespondent.stage_id == Stage.id).where(
                    Stage.campaign_id == project.id)).all())
            for email in respondent_emails:
                role = __import__("app.roles", fromlist=["get_role"]).get_role(
                    db, email, request.app.state.settings)
                counts[role] = counts.get(role, 0) + 1
        readers = db.scalar(select(func.count()).select_from(CampaignReader).where(
            CampaignReader.campaign_id == project.id)) or 0
        row["sub"] = t("r7c.admin.projects_members", teachers=counts.get("teacher", 0),
                       parents=counts.get("parent", 0), students=counts.get("student", 0),
                       readers=counts.get("reader", 0) + readers)
    respondent = user.as_respondent()
    from .nav import nav_context
    nav7 = nav_context(db, account=user, email=user.email, role=respondent.role,
                       is_admin=user.is_admin, is_reader=user.role in ("reader", "parent"),
                       today=request.app.state.ctx.today(), tz=request.app.state.settings.tz)
    return render(request, "admin9/projects.html", {"rows": rows, "archived_rows": archived_rows, "tab": tab,
                                                    "notice": notice, "camps": camps, "nav7": nav7})


@router.get("/admin/projects/new")
def project_new(request: Request, user=Depends(require_user), db: Session = Depends(get_db)):
    if not projects.can_create_project(db, user.email):
        raise access.AccessError("project_admin_required")
    choices = student_choices(db, user)
    requested = request.query_params.get("student_id", "")
    pending = request.session.get("r7b_pending_student")
    if requested.isdigit() and int(requested) == pending:
        card = db.get(Student, int(requested))
        if card is not None and card not in choices:
            choices.append(card)
    selected = requested if any(str(row.id) == requested for row in choices) else \
        (str(choices[0].id) if choices else "")
    default_series = holidays.default_series(db)
    return render(request, "admin9/project_create.html", {"students": choices, "errors": {},
        "series": holidays.list_series(db),
        "values": {"name": "", "student_id": selected,
                   "date_mode": "now", "start_date": "", "end_date": "",
                   "public_holidays": holidays.LT,
                   "holiday_series": str(default_series.id) if default_series else ""}})


@router.post("/admin/projects")
def project_create(request: Request, user=Depends(require_user), form: dict = Depends(csrf_form),
                   db: Session = Depends(get_db)):
    if not projects.can_create_project(db, user.email):
        raise access.AccessError("project_admin_required")
    # The legacy three-language wire format remains accepted for bookmarks,
    # tests and no-JS clients during the transition.
    legacy_wire = "name" not in form and any(f"name_{code}" in form for code in ("fr", "lt", "en"))
    name = first(form, "name") or first(form, "name_fr") or first(form, f"name_{request_lang(request)}")
    raw_student = first(form, "student_id")
    mode, raw_start = first(form, "date_mode", "now"), first(form, "start_date")
    raw_end = first(form, "end_date")
    start = parse_date(raw_start) if mode == "now" else None
    end = parse_date(raw_end) if mode == "now" else None
    choices = student_choices(db, user)
    student = db.get(Student, int(raw_student)) if raw_student.isdigit() else \
        (choices[0] if legacy_wire and choices else None)
    errors = {}
    if not name:
        errors["name_fr" if legacy_wire else "name"] = "error.required" if legacy_wire else "r9a.error.required"
    pending_ok = bool(student is not None and request.session.get("r7b_pending_student") == student.id)
    if student is None or (student not in choices and not pending_ok): errors["student_id"] = "r9a.error.student"
    if mode not in ("now", "later"): errors["date_mode"] = "r9a.error.invalid"
    if mode == "now" and start is None: errors["start_date"] = "r9a.error.date"
    if mode == "now" and end is None and not legacy_wire: errors["end_date"] = "r9a.error.date"
    if start is not None and end is not None and not validate_project_dates(start, end):
        errors["end_date"] = "r9a.error.end_before_start"
    if legacy_wire and start is not None and start < request.app.state.ctx.today():
        errors["start_date"] = "error.past"
    raw_series = first(form, "holiday_series")
    series_id = int(raw_series) if raw_series.isdigit() else None
    public_holidays = first(form, "public_holidays", holidays.LT)
    if public_holidays not in holidays.PUBLIC_CODES: errors["public_holidays"] = "error.invalid"
    if series_id is not None and all(item.id != series_id for item in holidays.list_series(db)):
        errors["holiday_series"] = "error.invalid"
    values = {"name": name, "student_id": str(student.id) if student else raw_student, "date_mode": mode,
              "start_date": raw_start, "end_date": raw_end, "public_holidays": public_holidays,
              "holiday_series": raw_series,
              **{f"name_{code}": first(form, f"name_{code}") for code in ("fr", "lt", "en")}}
    if errors:
        return render(request, "admin9/project_create.html", {"students": choices,
                      "series": holidays.list_series(db), "values": values, "errors": errors}, 422)
    lang = request_lang(request)
    labels = {code: first(form, f"name_{code}") for code in ("fr", "lt", "en")}
    if not any(labels.values()):
        labels[lang] = name
    project = projects.create_project(db, names=labels, student_id=student.id,
                                      by_email=user.email, start_date=start, end_date=end,
                                      public_holidays=public_holidays,
                                      holiday_series_id=series_id)
    db.commit()
    if request.session.get("r7b_pending_student") == student.id:
        request.session.pop("r7b_pending_student", None)
    return request.app.state.ctx.redirect(f"/admin/projects/{project.id}")


@router.get("/admin/projects/{cid}")
def project_page(request: Request, cid: int, user=Depends(require_user), db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user)
    if request.query_params.get("view") == "library":
        return legacy_endpoint(request, "campaign_view")(
            request=request, cid=cid, user=user, db=db)
    readiness = project_launch_readiness(project)
    stages = list(db.scalars(select(Stage).where(Stage.campaign_id == cid)
                             .order_by(Stage.position, Stage.id)).all())
    members = list(db.scalars(select(ProjectMember).where(ProjectMember.project_id == cid)).all())
    amap = accounts(db, [m.email for m in members])
    compatibility_response = legacy_endpoint(request, "campaign_view")(
        request=request, cid=cid, user=user, db=db)
    compatibility = dict(getattr(compatibility_response, "context", {}) or {})
    stage_views = compatibility.get("stages", [])
    live_ids = live_stage_ids(db, stages)
    live_stages = [stage for stage in stages if stage.id in live_ids]
    draft_count = len(stages) - len(live_stages)
    done = due = 0
    for scheduled in campaigns.schedule(project):
        if scheduled.stage.id not in live_ids:
            continue
        stage_done, stage_due = fill_service.stage_fill_totals(
            db, scheduled, request.app.state.ctx.today(), request.app.state.settings.tz)
        if stage_done is not None:
            done += stage_done
        if stage_due is not None:
            due += stage_due
    completion_percent = max(0, min(100, round(100 * done / due))) if due else 0
    t = request.app.state.ctx.t_for(request)
    questionnaire_summaries = [questionnaire_mix(live_stages, t)]
    return render(request, "admin9/project.html", {**compatibility,
        "project": project, "project_name": pname(project, request),
        "student": db.get(Student, project.student_id) if project.student_id else None,
        "period": period(project, request.app.state.ctx.t_for(request)), "readiness": readiness,
        "schedule_card": schedule_card(db, project, request_lang(request), t),
        "stage_models": stages, "stage_views": stage_views, "members": members,
        "questionnaire_summaries": questionnaire_summaries,
        "cancelled_on": campaigns.cancelled_on(project, request.app.state.settings.tz),
        "member_names": [amap[m.email].name or m.email for m in members if m.email in amap],
        # A1: one definition — submitted = expected submissions already in, expected = still missing,
        # so "N submitted · M expected" and the percentage describe the same periods.
        "entry_count": done, "expected_count": max(due - done, 0),
        "live_stages": live_stages, "draft_count": draft_count,
        "completion_percent": completion_percent, **hub_r10(request, db, project)})


def questionnaire_summary(request: Request, counts: dict) -> str:
    """"3 in progress · 1 draft" — hub card, projects list card and the questionnaire list use the same words,
    in the list's order: In progress · Scheduled · Draft · Finished."""
    t, lang = request.app.state.ctx.t_for(request), request_lang(request)
    parts = [plural(t, lang, f"r9a.project.qcount_{key}", counts[key])
             for key in ("running", "scheduled", "draft", "finished") if counts[key]]
    return " · ".join(parts) or t("r9a.project.qcount_none")


def hub_r10(request: Request, db: Session, project: Campaign) -> dict:
    """Sheets 02/07b: questionnaire counts by status (the list's chip words), closed-project status line."""
    t, lang = request.app.state.ctx.t_for(request), request_lang(request)
    counts = lifecycle10.questionnaire_counts(db, project, request.app.state.ctx.today())
    qsummary = questionnaire_summary(request, counts)
    tz = request.app.state.settings.tz
    closed_title = ""
    if project.status == campaigns.CANCELLED:
        day = campaigns.cancelled_on(project, tz)
        closed_title = t("r9a.project.cancelled_on", date=datefmt.day(day, t, year=True)) if day else ""
    elif project.status == campaigns.FINISHED:
        _s, end, _src = project_dates(project)
        closed_title = t("r9a.project.finished_on", date=datefmt.day(end, t, year=True)) if end else ""
    return {"qsummary": qsummary, "qcounts": counts,
            "closed": project.status in (campaigns.FINISHED, campaigns.CANCELLED),
            "closed_title": closed_title, "archived_project": project.archived_at is not None}


def live_stage_ids(db: Session, stages) -> set[int]:
    return campaigns.live_stage_ids(db, stages)


def questionnaire_mix(stages, t) -> str:
    """"Daily and weekly" — the distinct schedules of a project's questionnaires, shortest period first."""
    known = ("daily", "weekly", "custom", "once", "free")
    kinds = sorted({stage.periodicity for stage in stages},
                   key=lambda kind: known.index(kind) if kind in known else len(known))
    words = [t(f"r9a.project.per_{kind}") for kind in kinds]
    if not words:
        return ""
    text = words[0] if len(words) == 1 else t(
        "r9a.common.list_and", items=", ".join(words[:-1]), last=words[-1])
    if any(stage.end_date is None for stage in stages):
        text = f"{text} · {t('r9q.schedule.open_ended')}"
    return text[:1].upper() + text[1:]


def schedule_card(db: Session, project: Campaign, lang: str, t) -> dict:
    """Project setup "Schedule" card: short end date plus the school breaks it skips."""
    start, end, _source = project_dates(project)
    if start is None:
        return {"value": t("r9a.common.dates_later"), "caption": ""}
    if end is None:
        return {"value": period(project, t), "caption": ""}
    breaks = []
    series = db.get(HolidaySeries, project.holiday_series_id) if project.holiday_series_id else None
    if series is not None:
        breaks = [campaigns.tr(row.name, lang) for row in sorted(series.periods, key=lambda r: r.start)
                  if row.start <= end and row.end >= start]
    caption = (t("r9a.project.breaks_excluded", names=", ".join(breaks)) if breaks
               else date_range_text(start, end, t))
    return {"value": t("r9a.project.until", date=datefmt.day(end, t)), "caption": caption}


def member_rows(request, db: Session, project: Campaign):
    members = list(db.scalars(select(ProjectMember).where(ProjectMember.project_id == project.id)
                              .order_by(ProjectMember.role, ProjectMember.email)).all())
    amap, rows = accounts(db, [m.email for m in members]), []
    policy = charts7.chart_policy(db, project.id)
    for member in members:
        account = amap.get(member.email)
        assigned = db.scalar(select(func.count()).select_from(StageRespondent).join(
            Stage, StageRespondent.stage_id == Stage.id).where(
                Stage.campaign_id == project.id, StageRespondent.email == member.email)) or 0
        state = request.app.state.auth.status(account).status if account else "invited"
        display = account.name if account and account.name else member.email
        initials = "".join(x[0].upper() for x in display.replace(".", " ").split()[:2])
        reads = member.role == "reader" or bool(member.read_access)
        role_default = bool(policy["reader"] if reads else policy.get(member.role, False))
        trends_override = (member.trends_access is not None and not member.is_admin
                           and bool(member.trends_access) != role_default)
        rows.append({"member": member, "account": account, "name": display, "initials": initials,
                     "status": state, "assigned": assigned, "reads": reads,
                     "trends_override": trends_override,
                     "caps": member_capabilities(project, member.email, db),
                     "subjects": access.teacher_subjects(db, project.id, member.email)})
    order = {role: index for index, role in enumerate(ROLES)}
    return sorted(rows, key=lambda row: (order.get(row["member"].role, len(order)), row["name"].casefold()))


@router.get("/admin/projects/{cid}/members")
def members_page(request: Request, cid: int, user=Depends(require_user), db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user)
    all_rows = member_rows(request, db, project)
    role, query = request.query_params.get("role", ""), request.query_params.get("q", "").strip().casefold()
    rows = [r for r in all_rows if (role not in ROLES or r["member"].role == role) and
            (not query or query in (r["name"] + " " + r["member"].email).casefold())]
    invitation_links = list(db.scalars(select(InvitationLink).where(
        InvitationLink.project_id == cid).order_by(InvitationLink.created_at.desc())).all())
    joined_by_link = {link.id: list(db.scalars(select(ProjectMember).where(
        ProjectMember.joined_link_id == link.id).order_by(ProjectMember.joined_at)).all())
        for link in invitation_links}
    joined_accounts = accounts(db, [member.email for members in joined_by_link.values() for member in members])
    today = request.app.state.ctx.today()
    link_rows = []
    for link in invitation_links:
        members = joined_by_link[link.id]
        link_rows.append({
            "link": link, "status": join_links.state(link), "joined": len(members),
            "joined_names": [joined_accounts.get(member.email).name
                             if joined_accounts.get(member.email) and joined_accounts[member.email].name
                             else member.email for member in members],
            "days_left": max(0, (link.valid_until.date() - today).days),
            "valid_days": max(1, (link.valid_until.date() - link.created_at.date()).days),
        })
    return render(request, "admin9/members.html", {"project": project,
        "project_name": pname(project, request), "rows": rows, "role_filter": role,
        "query": request.query_params.get("q", ""), "total": len(all_rows),
        "subjects": lists.items(db, lists.SUBJECT, include_hidden=False),
        "active": sum(r["status"] == "active" for r in all_rows),
        "pending": sum(r["status"] != "active" for r in all_rows),
        "invitation_links": invitation_links, "link_rows": link_rows,
        "link_url": lambda link: join_links.link_url(request.app.state.settings, link)})


@router.get("/admin/projects/{cid}/members/invite")
def invite_page(request: Request, cid: int, user=Depends(require_user), db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user)
    if project.archived_at is not None:     # Round 10: archived projects are read-only
        return request.app.state.ctx.redirect(f"/admin/projects/{cid}/members")
    mode = request.query_params.get("mode", "one")
    values = {"mode": mode if mode in ("one", "list", "link") else "one", "email": "", "name": "",
              "list": "", "role": "teacher", "lang": request_lang(request),
              "valid_mode": "seven", "valid_date": "", "read_access": False,
              "trends": False, "is_admin": False,
              "default_valid_date": (request.app.state.ctx.today() + timedelta(days=7)).isoformat(),
              "default_valid_day": request.app.state.ctx.today() + timedelta(days=7)}
    domains = access.effective_domains(db, cid, values["role"])
    return render(request, "admin9/invite11.html", {"project": project,
                  "project_name": pname(project, request), "values": values, "errors": {},
                  "link_domains": domains, "allowed_domain": domains[0] if domains else ""})


@router.post("/admin/projects/{cid}/members/invite")
def invite_save(request: Request, cid: int, background: BackgroundTasks, user=Depends(require_user),
                form: dict = Depends(csrf_form), db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user)
    mode, role, lang = first(form, "mode", "one"), first(form, "role"), first(form, "lang")
    if mode == "link":
        values = {"mode": "link", "email": "", "name": "", "list": "", "role": role,
                  "lang": lang, "valid_mode": first(form, "valid_mode", "seven"),
                  "valid_date": first(form, "valid_date"),
                  "read_access": checked(form, "read_access"), "trends": checked(form, "trends"),
                  "is_admin": False,
                  "default_valid_date": (request.app.state.ctx.today() + timedelta(days=7)).isoformat(),
                  "default_valid_day": request.app.state.ctx.today() + timedelta(days=7)}
        valid_until = None
        if values["valid_mode"] == "date":
            day = parse_date(values["valid_date"])
            valid_until = datetime.combine(day, time.max) if day else None
        if role not in ROLES or (values["valid_mode"] == "date" and valid_until is None):
            return render(request, "admin9/invite11.html", {"project": project,
                "project_name": pname(project, request), "values": values,
                "errors": {"valid_date": "r9a.error.date"},
                "link_domains": access.effective_domains(db, cid, role)}, 422)
        try:
            link = join_links.create_link(db, project_id=cid, role=role, created_by=user.email,
                                          valid_until=valid_until,
                                          read_access=values["read_access"],
                                          trends_access=values["trends"])
        except ValueError:
            return render(request, "admin9/invite11.html", {"project": project,
                "project_name": pname(project, request), "values": values,
                "errors": {"valid_date": "r9a.error.date"},
                "link_domains": access.effective_domains(db, cid, role)}, 422)
        db.commit()
        domains = access.effective_domains(db, cid, role)
        return render(request, "admin9/invite11.html", {"project": project,
            "project_name": pname(project, request), "values": values, "errors": {},
            "link_result": link, "link_value": join_links.link_url(request.app.state.settings, link),
            "link_domains": domains, "allowed_domain": domains[0] if domains else ""}, 200)
    if "mode" not in form and first(form, "list") and not first(form, "email"):
        mode = "list"
    raw = first(form, "email") if mode == "one" else first(form, "list")
    values = {"mode": mode, "email": first(form, "email"), "name": first(form, "name"),
              "list": first(form, "list"), "role": role, "lang": lang,
              "read_access": checked(form, "read_access"), "trends": checked(form, "trends"),
              "is_admin": checked(form, "is_admin")}
    valid = role in ROLES and lang in ("fr", "lt", "en") and mode in ("one", "list")
    checked_lines = access.validate_invite_lines(db, cid, raw, role) if valid else []
    good, bad = [x for x in checked_lines if not x.error], [x for x in checked_lines if x.error]
    if not good:
        return render(request, "admin9/invite11.html", {"project": project,
            "project_name": pname(project, request), "values": values,
            "errors": {"email": "r9a.error.email"}}, 422)
    translator = request.app.state.ctx.translations.translator(lang)
    student = db.get(Student, project.student_id) if project.student_id else None
    inviter = db.scalar(select(Account).where(Account.email == access.norm(user.email)))
    project_start, project_end, _date_source = project_dates(project)
    project_date_span = date_range_text(project_start, project_end, translator)
    kwargs = invites5.invite_mail_kwargs(role)
    kwargs.update({"mail_subject_key": "r7b.invite.subject", "allow_any_domain": True,
        "mail_context": {"project": campaigns.campaign_name(project, lang),
            "project_name": campaigns.campaign_name(project, lang),
            "role": translator(f"r7b.admin.role.{role}"),
            "role_label": translator(f"r7b.admin.role.{role}"),
            "student_label": student.label if student else "", "subjects": [],
            "inviter": (inviter.name or inviter.email) if inviter else user.email,
            "project_dates": project_date_span}})
    invited = request.app.state.auth.import_invites(db, "\n".join(x.email for x in good), lang, **kwargs)
    existing_accounts = {access.norm(email) for email in invited.existing}
    mails = []
    for item in good:
        before = access.membership(db, cid, item.email)
        was_admin = bool(before and before.is_admin)
        member = access.add_member(db, cid, item.email, role, user.email,
                                   is_admin=values["is_admin"], read_access=values["read_access"])
        member.trends_access = values["trends"]
        account = db.scalar(select(Account).where(Account.email == item.email))
        if mode == "one" and account and values["name"]: account.name = values["name"]
        # New accounts got the invitation above; existing ones learn about the project here.
        if access.norm(item.email) in existing_accounts:
            if before is None:
                mails.append((item.email, member_mails.ADDED))
            elif member.is_admin and not was_admin:
                mails.append((item.email, member_mails.ADMIN))
    db.commit()
    for email, kind in mails:
        member_mails.notify(request.app, background, db, project, email, kind=kind,
                            actor_email=user.email)
    return render(request, "admin9/invite11.html", {"project": project,
        "project_name": pname(project, request), "values": values, "errors": {},
        "result": {"emails": [x.email for x in good], "name": values["name"],
                   "role": role, "lang": lang, "bad": bad}}, 200)


@router.post("/admin/projects/{cid}/invitation-links/{link_id}/revoke")
def invitation_link_revoke(request: Request, cid: int, link_id: int, user=Depends(require_user),
                           form: dict = Depends(csrf_form), db: Session = Depends(get_db)):
    require_project(request, db, cid, user)
    link = db.get(InvitationLink, link_id)
    if link is None or link.project_id != cid:
        raise request.app.state.ctx.NotFound()
    join_links.revoke_link(db, link, user.email)
    db.commit()
    return request.app.state.ctx.redirect(f"/admin/projects/{cid}/members")


from . import answering as _answering, schedules as _schedules  # noqa: E402  (member questionnaires)


class QuestionnaireChoiceError(ValueError):
    """The "Questionnaires" block of Manage access cannot be saved (text: r14a.error.<code>)."""


def _schedule_text(stage: Stage, t) -> str:
    """"Daily · school days · 8 Dec 2026–31 Jan 2027", in the words of the questionnaire list."""
    from . import routes_q9
    if stage.start_date is None:
        return t("r9q.r10.not_set")
    weekday = routes_q9._due_weekday(stage)
    if weekday is not None:
        frequency = t("r9q.r10.freq.weekly_on", day=t(f"r9q.r10.weekdays.{weekday}"))
    elif stage.periodicity == "daily":
        frequency = t("r9q.r10.freq.daily_school" if stage.school_days_only else "r9q.r10.freq.daily_all")
    else:
        frequency = t(f"r9q.frequency.{stage.periodicity}")
    dates = (date_range_text(stage.start_date, stage.end_date, t) if stage.end_date is not None
             else f"{date_text(stage.start_date, t)} – {t('r9q.schedule.open_ended')}")
    return f"{frequency} · {dates}"


def member_questionnaires(request: Request, db: Session, project: Campaign, member: ProjectMember) -> list[Stage]:
    """Questionnaires offered on Manage access: active, scheduled and draft ones with a visible question for the
    member's role, in project order. None in a cancelled project: its questionnaires are read-only."""
    if not campaigns.editable(project):
        return []
    today = request.app.state.ctx.today()
    asked = {question.stage_id for question in db.scalars(select(Question).join(
        Stage, Question.stage_id == Stage.id).where(Stage.campaign_id == project.id, Question.hidden.is_(False))).all()
        if member.role in campaigns.question_roles(question)}
    stages = db.scalars(select(Stage).where(Stage.campaign_id == project.id).order_by(Stage.position, Stage.id)).all()
    # v9.16.1: a place in a questionnaire that asks this role nothing is listed too (with a note), to untick it.
    placed = set(db.scalars(select(StageRespondent.stage_id).join(Stage, Stage.id == StageRespondent.stage_id).where(
        Stage.campaign_id == project.id, StageRespondent.email == member.email)).all())
    silent = {stage.id for stage in stages if stage.id in placed and not _answering.role_asked(db, stage, member.role)}
    return [stage for stage in stages if (stage.id in asked or stage.id in silent) and lifecycle13.status(stage, today)
            in (lifecycle13.ACTIVE, lifecycle13.SCHEDULED, lifecycle13.DRAFT)]


def save_member_questionnaires(request: Request, db: Session, project: Campaign, member: ProjectMember,
                               form: dict) -> None:
    """Make the member a respondent of the ticked questionnaires and of no other one the form showed.

    ``questionnaires_shown`` lists the rows of the form, so a questionnaire that was not on the page is never
    touched. Same rules as the editor's Respondents section: only eligible people are added; personal schedules
    (custom frequency) and answers stay as they are. Raises QuestionnaireChoiceError; the caller commits."""
    shown, ticked = set(form.get("questionnaires_shown", [])), set(form.get("questionnaires", []))
    if not shown and not ticked:
        return
    offered = {str(stage.id): stage for stage in member_questionnaires(request, db, project, member)}
    if not shown <= set(offered) or not ticked <= shown:
        raise QuestionnaireChoiceError("list")
    changes = [(offered[sid], sid in ticked) for sid in sorted(shown, key=int)
               if roles.is_respondent(db, offered[sid].id, member.email) != (sid in ticked)]
    if any(add for _stage, add in changes) and member.email not in {
            access.norm(account.email) for account, _role in roles.eligible_respondents(
                db, request.app.state.settings, project.id)}:
        raise QuestionnaireChoiceError("not_eligible")
    answering = {row.email for row in access.memberships_for_project(db, project.id)
                 if row.role in access.RESPONDENT_ROLES}
    for stage, add in changes:
        others = {row.email for row in stage.respondents if row.email in answering} - {member.email}
        campaigns.set_respondents(db, stage, sorted(others | ({member.email} if add else set())))


def member_access_view(request: Request, db: Session, project: Campaign, member: ProjectMember, *,
                       form: dict | None = None, errors: dict | None = None, status: int = 200):
    """Manage access. A refused POST passes its ``form``, so the choices stay on the page."""
    from . import routes_q9
    t, lang = request.app.state.ctx.t_for(request), request_lang(request)
    account = accounts(db, [member.email]).get(member.email)
    values = {"read_access": bool(member.read_access), "is_admin": bool(member.is_admin),
              "trends": "inherit" if member.trends_access is None else "allow" if member.trends_access else "deny"}
    if form is not None:
        values = {"read_access": checked(form, "read_access"), "is_admin": checked(form, "is_admin"),
                  "trends": first(form, "trends_access")}
    shown, ticked = set((form or {}).get("questionnaires_shown", [])), set((form or {}).get("questionnaires", []))
    rows = []
    for stage in member_questionnaires(request, db, project, member):
        state = routes_q9._status_view(request, stage)
        rows.append({
            "id": stage.id, "name": routes_q9._text(stage.name, lang), "schedule": _schedule_text(stage, t),
            "status": state["label"], "badge": state["badge"],
            "checked": str(stage.id) in ticked if str(stage.id) in shown
            else roles.is_respondent(db, stage.id, member.email),
            # Round 14: ticked in a custom-schedule questionnaire without a schedule of their own -> nothing is
            # expected from them yet; say so and link to that questionnaire's schedule.
            "silent": not _answering.role_asked(db, stage, member.role),
            "needs_schedule": (stage.periodicity == "custom" and roles.is_respondent(db, stage.id, member.email)
                               and not any(row["email"] == member.email and row["version"] is not None
                                           for row in _schedules.schedule_rows(db, stage)))})
    return render(request, "admin9/member_access.html", {
        "project": project, "project_name": pname(project, request), "member": member, "account": account,
        "member_name": account.name if account and account.name else member.email,
        "effective_trends": charts7.has_chart_access(db, project.id, member.email), "values": values,
        "questionnaires": rows, "questionnaires_editable": campaigns.editable(project),
        "errors": errors or {}}, status)


@router.get("/admin/projects/{cid}/members/{email}/access")
def member_access_page(request: Request, cid: int, email: str, user=Depends(require_user),
                       db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user)
    if project.archived_at is not None:     # Round 10: archived projects are read-only
        return request.app.state.ctx.redirect(f"/admin/projects/{cid}/members")
    member = access.membership(db, cid, email)
    if member is None:
        raise request.app.state.ctx.NotFound()
    return member_access_view(request, db, project, member)


@router.post("/admin/projects/{cid}/members/{email}/access")
def member_access_save(request: Request, cid: int, email: str, background: BackgroundTasks,
                       user=Depends(require_user), form: dict = Depends(csrf_form),
                       db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user)
    member = access.membership(db, cid, email)
    if member is None:
        raise request.app.state.ctx.NotFound()
    was_admin = bool(member.is_admin)
    try:
        access.set_member_access(db, member, user.email, is_admin=checked(form, "is_admin"),
                                 read_access=checked(form, "read_access"))
        trends_access = first(form, "trends_access")
        if trends_access in ("inherit", ""):
            member.trends_access = None
        elif trends_access in ("allow", "1", "on", "true", "yes"):
            member.trends_access = True
        elif trends_access in ("deny", "0", "false", "no"):
            member.trends_access = False
        else:
            raise ValueError("invalid_trends_access")
        save_member_questionnaires(request, db, project, member, form)
        db.commit()                     # Round 14: access and questionnaires together, or nothing
    except ValueError as exc:
        db.rollback()
        field = "questionnaires" if isinstance(exc, QuestionnaireChoiceError) else "access"
        return member_access_view(request, db, project, member, form=form, errors={field: str(exc)}, status=422)
    if member.is_admin and not was_admin:
        member_mails.notify(request.app, background, db, project, member.email,
                            kind=member_mails.ADMIN, actor_email=user.email)
    flash.saved(request)  # Round 13: "Saved at HH:MM" on the next page
    return request.app.state.ctx.redirect(f"/admin/projects/{cid}/members")


def absence_rows(request, db, project):
    t, lang, today = (request.app.state.ctx.t_for(request), request_lang(request),
                      request.app.state.ctx.today())
    absences = holidays.list_absences(db, project.student_id)
    no_lessons = list(db.scalars(select(NoLesson).join(Stage, NoLesson.stage_id == Stage.id).where(
        Stage.campaign_id == project.id).order_by(NoLesson.day.desc(), NoLesson.id.desc())).all())
    actor_emails = [row.created_by for row in absences] + [row.email for row in no_lessons]
    amap = accounts(db, actor_emails)
    subjects = {row.id: row for row in db.scalars(select(ListItem).where(
        ListItem.id.in_([item.subject_id for item in no_lessons]))).all()} if no_lessons else {}
    rows = []
    for row in absences:
        actor = (amap[row.created_by].name or row.created_by) if row.created_by in amap else row.created_by
        created = to_local(row.created_at, request.app.state.settings.tz)
        rows.append({"kind": "absence", "record": row, "start": row.start, "end": row.end,
            "day": f"{row.start.day:02d}" + (f"–{row.end.day:02d}" if row.end != row.start else ""),
            "month": month_text(row.start, t, year=row.start.year != today.year), "title": t("r9a.absences.absent"),
            "summary": t("r9a.absences.summary", reason=t(f"abs.cat.{row.category}"),
                         days=plural(t, lang, "r9a.count.school_day", holidays.school_days(
                             row.start, row.end, holidays.public_holidays(
                                 project.public_holidays or holidays.LT, row.start, row.end)))),
            "note": row.note or "", "meta": t("r9a.absences.audit", actor=actor,
                         time=datefmt.moment(created, t)),
            "status": "upcoming" if row.end >= today else "past"})
    series = db.get(HolidaySeries, project.holiday_series_id) if project.holiday_series_id else None
    if series is not None:
        for row in series.periods:
            rows.append({"kind": "holiday", "record": row, "start": row.start, "end": row.end,
                "day": f"{row.start.day:02d}" + (f"–{row.end.day:02d}" if row.end != row.start else ""),
                "month": month_text(row.start, t, year=row.start.year != today.year), "title": t("r9a.absences.holiday"),
                "summary": t("r9a.absences.holiday_summary",
                             name=campaigns.tr(row.name, lang)), "note": "",
                "meta": t("r9a.absences.holiday_meta"),
                "status": "upcoming" if row.end >= today else "past"})
    for row in no_lessons:
        actor = (amap[row.email].name or row.email) if row.email in amap else row.email
        subject = subjects.get(row.subject_id)
        subject_name = campaigns.tr(subject.labels, lang) if subject is not None else "—"
        rows.append({"kind": "no_lesson", "record": row, "start": row.day, "end": row.day,
            "day": f"{row.day.day:02d}", "month": month_text(row.day, t, year=row.day.year != today.year),
            "title": t("r9a.absences.no_lesson"),
            "summary": t("r9a.absences.no_lesson_summary", subject=subject_name), "note": "",
            "meta": t("r9a.absences.no_lesson_meta", actor=actor),
            "status": "upcoming" if row.day >= today else "past"})
    return sorted(rows, key=lambda item: (item["start"], item["kind"]), reverse=True)


@router.get("/admin/projects/{cid}/absences")
def absences_page(request: Request, cid: int, user=Depends(require_user), db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user)
    edit = request.query_params.get("edit"); row = db.get(Absence, int(edit)) if edit and edit.isdigit() else None
    if row and row.student_id != project.student_id: row = None
    return render(request, "admin9/absences.html", {"project": project,
        "project_name": pname(project, request), "student": db.get(Student, project.student_id),
        "rows": absence_rows(request, db, project), "edit_row": row,
        "show_form": request.query_params.get("new") == "1" or row is not None,
        "values": None, "errors": {}})


@router.post("/admin/projects/{cid}/absences")
def absence_add(request: Request, cid: int, user=Depends(require_user),
                form: dict = Depends(csrf_form), db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user)
    values, errors, data = holidays.validate_absence_form(form, "admin", request.app.state.ctx.today())
    if errors:
        return render(request, "admin9/absences.html", {"project": project,
            "project_name": pname(project, request), "student": db.get(Student, project.student_id),
            "rows": absence_rows(request, db, project), "edit_row": None, "show_form": True,
            "values": values, "errors": errors}, 422)
    holidays.add_absence(db, data, user.email, "admin", now=request.app.state.ctx.now(),
                         student_id=project.student_id)
    db.commit()
    flash.saved(request)
    return request.app.state.ctx.redirect(f"/admin/projects/{cid}/absences")


@router.post("/admin/projects/{cid}/absences/{aid}/edit")
def absence_edit(request: Request, cid: int, aid: int, user=Depends(require_user),
                 form: dict = Depends(csrf_form), db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user); row = db.get(Absence, aid)
    if row is None or row.student_id != project.student_id: raise request.app.state.ctx.NotFound()
    values, errors, data = holidays.validate_absence_form(form, "admin", request.app.state.ctx.today())
    if errors:
        return render(request, "admin9/absences.html", {"project": project,
            "project_name": pname(project, request), "student": db.get(Student, project.student_id),
            "rows": absence_rows(request, db, project), "edit_row": row, "show_form": True,
            "values": values, "errors": errors}, 422)
    row.start, row.end, row.category, row.note = (data["start"], data["end"],
                                                  data["category"], data.get("note"))
    db.commit(); flash.saved(request)
    return request.app.state.ctx.redirect(f"/admin/projects/{cid}/absences")


@router.post("/admin/projects/{cid}/absences/{aid}/delete")
def absence_delete(request: Request, cid: int, aid: int, user=Depends(require_user),
                   form: dict = Depends(csrf_form), db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user)
    row = db.get(Absence, aid)
    if row is None or row.student_id != project.student_id:
        raise request.app.state.ctx.NotFound()
    holidays.delete_absence(db, row)
    db.commit()
    return request.app.state.ctx.redirect(f"/admin/projects/{cid}/absences")


def settings_data(request, db, project, errors=None, opened=""):
    t = request.app.state.ctx.t_for(request)
    members = list(db.scalars(select(ProjectMember).where(ProjectMember.project_id == project.id)
                              .order_by(ProjectMember.role, ProjectMember.email)).all())
    start, end, _source = project_dates(project)
    series = holidays.list_series(db)
    chosen_series = next((item for item in series if item.id == project.holiday_series_id), None)
    domains = {r: ", ".join(access.project_domains(db, project.id, r)) for r in ROLES}
    # A4: the summary states the rule that really applies (project rule, else the global one).
    domain_names = sorted({domain for r in ROLES for domain in access.effective_domains(db, project.id, r)})
    return {"project": project, "project_name": pname(project, request),
        "student": db.get(Student, project.student_id) if project.student_id else None, "series": series,
        "members": members, "accounts": accounts(db, [m.email for m in members]),
        "domains": domains, "date_summary": date_range_text(start, end, t),
        "calendar_summary": t("r9a.settings.calendar_value",
            calendar=chosen_series.name if chosen_series else t("r9a.settings.no_calendar"),
            holidays=t("r9a.settings.lithuania") if project.public_holidays == holidays.LT
                     else t("r9a.settings.france")),
        "domain_summary": (t("r9a.settings.domains_value", domains=", ".join(f"@{name}" for name in domain_names))
                           if domain_names else t("r9a.settings.domains_any")),
        "breaks": [{"name": campaigns.tr(row.name, request_lang(request)),
                    "dates": date_range_text(row.start, row.end, t),
                    "days": holidays.school_days(row.start, row.end, holidays.public_holidays(
                        project.public_holidays or holidays.LT, row.start, row.end))}
                   for row in sorted(chosen_series.periods if chosen_series else [], key=lambda r: r.start)
                   if start is None or end is None or (row.start <= end and row.end >= start)],
        "chart_policy": charts7.chart_policy(db, project.id),
        "recipients": list(db.scalars(select(ProjectNotifyRecipient).where(
            ProjectNotifyRecipient.project_id == project.id)).all()), "errors": errors or {},
        "open_section": opened or request.query_params.get("open", "")}


def lifecycle_view(request: Request, db: Session, project: Campaign) -> dict:
    """Sheets 04/06/06b: the lifecycle card — one sentence about the project and its rows."""
    t, lang = request.app.state.ctx.t_for(request), request_lang(request)
    n = lifecycle10.submission_count(db, project.id)
    start, end, _source = project_dates(project)
    end_text = datefmt.day(end, t, year=True) if end else ""
    if project.archived_at is not None:
        local = to_local(project.archived_at, request.app.state.settings.tz)
        text = t("r9a.life.text_archived", date=datefmt.day(local.date(), t, year=True))
    elif project.status == campaigns.DRAFT:
        text = plural(t, lang, "r9a.life.text_draft_data", n) if n else t("r9a.life.text_draft")
    elif project.status == campaigns.SCHEDULED and start is not None:
        text = t("r9a.life.text_scheduled", date=datefmt.day(start, t, year=True))
    elif project.status == campaigns.FINISHED:
        text = plural(t, lang, "r9a.life.text_finished", n, date=end_text)
    elif project.status == campaigns.CANCELLED:
        cancelled = campaigns.cancelled_on(project, request.app.state.settings.tz)
        text = plural(t, lang, "r9a.life.text_cancelled", n,
                      date=datefmt.day(cancelled, t, year=True) if cancelled else end_text)
    elif end is not None:
        text = plural(t, lang, "r9a.life.text_running", n, date=end_text)
    else:
        text = plural(t, lang, "r9a.life.text_running_open", n)
    return {"text": text, "can_delete": lifecycle10.can_delete(db, project),
            "can_cancel": project.archived_at is None and project.status in (campaigns.SCHEDULED, campaigns.RUNNING),
            "can_archive": lifecycle10.can_archive(project), "archived": project.archived_at is not None,
            "archive_later": (t("r9a.life.archive_later", date=end_text) if end_text
                              else t("r9a.life.archive_later_open"))}


@router.get("/admin/projects/{cid}/settings")
def settings_page(request: Request, cid: int, user=Depends(require_user), db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user)
    data = settings_data(request, db, project)
    data["life"] = lifecycle_view(request, db, project)
    data["delete_error"] = request.query_params.get("delete_error") == "1"
    data["archive_error"] = request.query_params.get("archive_error") == "1"
    return render(request, "admin9/settings.html", data)


@router.post("/admin/projects/{cid}/settings")
def settings_save(request: Request, cid: int, user=Depends(require_user), form: dict = Depends(csrf_form),
                  db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user); section = first(form, "section")
    if section == "charts":
        section = "results"

    def save_details():
        label = first(form, "name")
        if not label:
            raise ValueError("required")
        mode = first(form, "date_mode", "now")
        start = parse_date(first(form, "start_date")) if mode == "now" else None
        end = parse_date(first(form, "end_date")) if mode == "now" else None
        if mode not in ("now", "later") or (mode == "now" and (start is None or end is None)):
            raise ValueError("date")
        if not validate_project_dates(start, end):
            raise ValueError("end_before_start")
        project.name = {**(project.name or {}), request_lang(request): label}
        project.start_date, project.end_date = start, end

    def save_calendar():
        code = first(form, "public_holidays")
        if code not in holidays.PUBLIC_CODES:
            raise ValueError("invalid")
        raw = first(form, "holiday_series_id")
        series_id = int(raw) if raw.isdigit() else None
        if series_id is not None and all(item.id != series_id for item in holidays.list_series(db)):
            raise ValueError("invalid")
        project.public_holidays, project.holiday_series_id = code, series_id

    def save_languages():
        labels = {lang: first(form, f"name_{lang}") for lang in ("fr", "lt", "en")}
        if not any(labels.values()):
            raise ValueError("required")
        project.name = labels

    def save_domains():
        for role in ROLES:
            access.set_project_domains(db, cid, role, first(form, f"domains_{role}"), user.email)

    def save_results():
        charts7.set_chart_policy(db, cid, readers=checked(form, "charts_reader"),
            teachers=checked(form, "charts_teacher"), parents=checked(form, "charts_parent"),
            student=checked(form, "charts_student"))

    savers = {"details": save_details, "calendar": save_calendar, "languages": save_languages,
              "domains": save_domains, "results": save_results}
    try:
        if section == "all":
            for save in savers.values():
                save()
        elif section in savers:
            savers[section]()
        else:
            raise ValueError("invalid")
        db.commit()
    except ValueError as exc:
        db.rollback()
        opened = "details" if section == "all" else section
        data = settings_data(request, db, project, {opened: str(exc)}, opened)
        data["life"] = lifecycle_view(request, db, project)
        return render(request, "admin9/settings.html", data, 422)
    suffix = "" if section == "all" else f"?open={section}#section-{section}"
    flash.saved(request)  # Round 13: "Saved at HH:MM" on the next page
    return request.app.state.ctx.redirect(f"/admin/projects/{cid}/settings{suffix}")


def _delete_context(request: Request, db: Session, project: Campaign, *, typed: str = "", error: str = ""):
    t, lang = request.app.state.ctx.t_for(request), request_lang(request)
    summary = lifecycle10.delete_summary(db, project, request.app.state.auth)
    student = db.get(Student, project.student_id) if project.student_id else None
    drafts = []
    for stage in summary["stages"]:
        name = campaigns.stage_title(stage, lang)
        n = summary["question_counts"][stage.id]
        drafts.append(plural(t, lang, "r9a.del.draft_questions", n, name=name) if n
                      else t("r9a.del.draft_empty", name=name))
    amap = accounts(db, [m.email for m in summary["members"]])
    member_names = [(amap[m.email].name if m.email in amap and amap[m.email].name else m.email)
                    for m in summary["members"]]
    start, end, _source = project_dates(project)
    return {"project": project, "project_name": pname(project, request), "student": student,
            "drafts": drafts, "member_names": member_names,
            "pending_names": [p["name"] for p in summary["pending"]],
            "dates": datefmt.range_(start, end, t) if start else "", "typed": typed, "error": error}


def _name_matches(project: Campaign, request: Request, typed: str) -> bool:
    wanted = {(value or "").strip().casefold() for value in (project.name or {}).values() if value}
    wanted.add(pname(project, request).strip().casefold())
    return bool(typed.strip()) and typed.strip().casefold() in wanted


@router.get("/admin/projects/{cid}/delete")
def project_delete_page(request: Request, cid: int, user=Depends(require_user), db: Session = Depends(get_db)):
    """Sheet 05: separate confirmation page listing exactly what is deleted and what stays."""
    project = require_project(request, db, cid, user)
    if not lifecycle10.can_delete(db, project):
        return request.app.state.ctx.redirect(f"/admin/projects/{cid}/settings?delete_error=1#section-lifecycle")
    return render(request, "admin9/delete.html", _delete_context(request, db, project))


@router.post("/admin/projects/{cid}/delete")
def project_delete(request: Request, cid: int, user=Depends(require_user), form: dict = Depends(csrf_form),
                   db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user)
    if not lifecycle10.can_delete(db, project):          # re-checked: a submission may have arrived meanwhile
        return request.app.state.ctx.redirect(f"/admin/projects/{cid}/settings?delete_error=1#section-lifecycle")
    typed = first(form, "confirm")
    if not _name_matches(project, request, typed):
        return render(request, "admin9/delete.html",
                      _delete_context(request, db, project, typed=typed, error="r9a.del.confirm_error"), 422)
    name = pname(project, request)
    lifecycle10.delete_draft_project(db, project, request.app.state.auth)
    audit.record(db, "project.deleted", actor_email=user.email, object_type="project",
                 object_id=cid, object_label=name, project_id=cid)
    db.commit()
    request.session["r10_notice"] = {"kind": "deleted", "name": name}
    return request.app.state.ctx.redirect("/admin/projects")


@router.post("/admin/projects/{cid}/archive")
def project_archive(request: Request, cid: int, user=Depends(require_user), form: dict = Depends(csrf_form),
                    db: Session = Depends(get_db)):
    """Sheet 06b → 09: finished or cancelled projects only; no confirmation page, Undo in the notice."""
    project = require_project(request, db, cid, user)
    if project.archived_at is None:
        if not lifecycle10.can_archive(project):
            return request.app.state.ctx.redirect(
                f"/admin/projects/{cid}/settings?archive_error=1#section-lifecycle")
        lifecycle10.archive(db, project, user.email)
        audit.record(db, "project.archived", actor_email=user.email, object_type="project",
                     object_id=project.id, object_label=pname(project, request), project_id=project.id)
        db.commit()
    request.session["r10_notice"] = {"kind": "archived", "name": pname(project, request), "id": project.id}
    return request.app.state.ctx.redirect("/admin/projects")


@router.post("/admin/projects/{cid}/restore")
def project_restore(request: Request, cid: int, user=Depends(require_user), form: dict = Depends(csrf_form),
                    db: Session = Depends(get_db)):
    project = require_project(request, db, cid, user)
    lifecycle10.restore(db, project)
    audit.record(db, "project.restored", actor_email=user.email, object_type="project",
                 object_id=project.id, object_label=pname(project, request), project_id=project.id)
    db.commit()
    nxt = first(form, "next")
    if nxt == "undo":                     # Undo in the "moved to Archived" notice: back to the list, no new notice
        return request.app.state.ctx.redirect("/admin/projects")
    if nxt == "settings":                 # the page itself now shows the project as active
        return request.app.state.ctx.redirect(f"/admin/projects/{cid}/settings#section-lifecycle")
    if nxt == "project":
        return request.app.state.ctx.redirect(f"/admin/projects/{cid}")
    request.session["r10_notice"] = {"kind": "restored", "name": pname(project, request), "id": project.id}
    return request.app.state.ctx.redirect("/admin/projects")


@router.get("/admin")
def submissions_page(request: Request, user=Depends(require_user), db: Session = Depends(get_db)):
    managed = access.managed_project_ids(db, user.email)
    if not managed:
        raise request.app.state.ctx.Denied("forbidden")
    if not request.query_params.get("project"):
        return legacy_endpoint(request, "admin_entries")(request=request, user=user, db=db)
    raw_project = request.query_params.get("project", "")
    pid = int(raw_project) if raw_project.isdigit() else None
    if pid and pid not in managed: raise access.AccessError("project_admin_required")
    project = db.get(Campaign, pid) if pid else None
    base = select(Entry).join(Stage, Entry.stage_id == Stage.id).where(Stage.campaign_id.in_(managed))
    if pid:
        base = base.where(Stage.campaign_id == pid)
    sid = request.query_params.get("stage", "")
    query = base
    if sid.isdigit():
        query = query.where(Entry.stage_id == int(sid))
    respondent = request.query_params.get("respondent", "")
    if respondent.isdigit():
        query = query.where(Entry.user_id == int(respondent))
    range_name = request.query_params.get("range", "")
    if not range_name:
        range_name = "custom" if request.query_params.get("date_from") or request.query_params.get("date_to") else "last30"
    today = request.app.state.ctx.today()
    start = end = None
    if range_name == "last7":
        start, end = today - timedelta(days=6), today
    elif range_name == "last30":
        start, end = today - timedelta(days=29), today
    elif range_name == "term" and project is not None:
        start, end, _source = project_dates(project)
    elif range_name == "custom":
        start = parse_date(request.query_params.get("date_from", ""))
        end = parse_date(request.query_params.get("date_to", ""))
    elif range_name != "term":
        range_name = "last30"
        start, end = today - timedelta(days=29), today
    if start:
        query = query.where(Entry.created_at >= start)
    if end:
        query = query.where(Entry.created_at < end + timedelta(days=1))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    raw_load = request.query_params.get("load", "20")
    load = min(500, max(20, int(raw_load))) if raw_load.isdigit() else 20
    entries = list(db.scalars(query.order_by(Entry.created_at.desc(), Entry.id.desc()).limit(load)).all())
    users = {u.id: u for u in db.scalars(select(User).where(User.id.in_([e.user_id for e in entries]))).all()} if entries else {}
    stage_scope = [pid] if pid else list(managed)
    stages = list(db.scalars(select(Stage).where(Stage.campaign_id.in_(stage_scope)).order_by(
        Stage.campaign_id, Stage.position, Stage.id)).all())
    respondent_ids = list(db.scalars(select(Entry.user_id).join(Stage, Entry.stage_id == Stage.id).where(
        Stage.campaign_id == pid).distinct()).all()) if pid else []
    respondents = list(db.scalars(select(User).where(User.id.in_(respondent_ids)).order_by(
        User.name, User.email)).all()) if respondent_ids else []
    from . import weekly
    from .entryviews import _answer_items, answer_sections, weekly_period
    all_questions = qstore.load_all(db)
    t, lang = request.app.state.ctx.t_for(request), request_lang(request)
    tree_cache = {}
    rows = []
    for entry in entries:
        created = to_local(entry.created_at, request.app.state.settings.tz)
        tree = None
        if entry.stage_id is not None:
            if entry.stage_id not in tree_cache:
                from .hierarchy import questionnaire_tree
                tree_cache[entry.stage_id] = questionnaire_tree(db, entry.stage_id, include_hidden=True)
            tree = tree_cache[entry.stage_id]
        rows.append({"entry": entry, "stage": entry.stage, "author": users.get(entry.user_id),
            "created": created, "date_day": f"{created.day:02d}",
            "date_month": month_text(created.date(), t), "submitted_time": datefmt.moment(created, t),
            "answers": len(entry.answers or {}),
            "period": weekly_period(entry.stage, entry.period_key, t),
            "late": t("wk.label.late") if weekly.is_late(db, entry) else "",
            "answer_sections": answer_sections(_answer_items(db, entry, all_questions, lang, t, tree))})
    scope = query.subquery()
    meta = " · ".join((
        plural(t, lang, "r9a.count.questionnaire",
               db.scalar(select(func.count(func.distinct(scope.c.stage_id)))) or 0),
        plural(t, lang, "r9a.count.respondent",
               db.scalar(select(func.count(func.distinct(scope.c.user_id)))) or 0),
        date_range_text(start, end, t) if start or end else t("r9a.submissions.all_dates")))
    query_items = [(key, value) for key, value in request.query_params.multi_items() if key != "load"]
    query_items.append(("load", str(min(500, load + 20))))
    load_more_url = "/admin?" + urlencode(query_items)
    return render(request, "admin9/submissions.html", {"project": project,
        "project_name": pname(project, request) if project else None, "rows": rows,
        "stages": stages, "respondents": respondents, "selected_stage": sid,
        "selected_respondent": respondent, "selected_range": range_name,
        "selected_status": request.query_params.get("status", "submitted"),
        "date_from": request.query_params.get("date_from", ""),
        "date_to": request.query_params.get("date_to", ""), "total": total,
        "loaded": len(entries), "has_more": load < total, "load_more_url": load_more_url,
        "next_count": max(0, min(20, total - len(entries))),
        "project_id": pid, "filter_meta": meta})
