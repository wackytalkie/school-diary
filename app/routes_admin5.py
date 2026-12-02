"""Round-5 admin pages (UI agent B): campaigns, stage editor, question types, Remplissage, Dynamique,
Paramètres lists, Entrées anonymity badge / stage filter, Enseignants role column.

Wiring: ``register(app, ctx)`` is called once by ``app.main.create_app`` BEFORE the core routes; ``ctx`` is an
``app.webctx.RouteContext``. Routes declared here with the same method + path as a core route replace it.
Route plan and service API: docs/round5/CORE_API.md. Templates: app/templates/admin5/*, shared macros
_camp5.html / _viz.html, CSS static/r5-common.css + static/r5-admin.css.
"""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Request
from fastapi.responses import PlainTextResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from baltcore_auth import Account, AccountNotFound, AccountStatus, NotEligible
from baltcore_auth.mail import plural_form, ttl_text

from . import auth as diary_auth
from . import access
from . import campaigns as C
from . import charts as CH
from . import fill as F
from . import lists as L
from . import admins as A
from . import invites5, mailer, ownership, qstore
from . import periods as P
from . import roles as R
from . import schedules as S
from . import nav as N
from . import holidays as H
from .anonymity import ADMIN_VIEW, author_display
from .db import (Absence, Campaign, Entry, HolidayPeriod, HolidaySeries, NotifyRecipient,
                 ProjectMember, Question, Stage, User)
from .entryviews import EntryFilters, group_by_author, list_entries
from .export import build_csv, build_xlsx
from .i18n import LANG_CODES, request_lang
from .questions import CHART_TYPES, LIST_TYPES, NEW_TYPES, OPTION_TYPES, TYPES, localize, validate_answers
from .security import CSP
from .views import to_local
from .webctx import RouteContext

INVITE_LIST_MAX = 100_000
EMAIL_RE = re.compile(r"^[^@\s<>,;\"]+@[^@\s<>,;\"]+\.[^@\s<>,;\"]+$")
STATUS_RANK = {"admin": 0, "active": 1, "invited": 2, "invite_expired": 3, "pending": 3, "blocked": 4}
PREVIEW_VIEWS = ("desktop", "mobile")
PREVIEW_CSP = CSP.replace("frame-ancestors 'none'", "frame-ancestors 'self'")
HEAD = ("/static/r5-common.css", "/static/r5-admin.css")
settings_holder: dict[str, Any] = {}   # set by register(): settings for module-level view models


# --------------------------------------------------------------------------- small helpers

def fmt(d: date | None) -> str:
    return d.strftime("%d.%m.%Y") if d else ""


def fmt_s(d: date | None) -> str:
    return d.strftime("%d.%m") if d else ""


def pl(t, lang: str, key: str, n: int, **kw) -> str:
    """Plural-aware translation: ``key`` + ``_one|_few|_many``."""
    return t(f"{key}_{plural_form(lang, n)}", n=n, **kw)


def first(form: dict, name: str) -> str:
    v = (form.get(name) or [""])[0]
    return v.strip() if isinstance(v, str) else ""


def as_id(raw: Any, max_id: int) -> int | None:
    raw = (raw or "").strip() if isinstance(raw, str) else ""
    return int(raw) if raw.isdigit() and 0 < int(raw) <= max_id else None


def parse_date(raw: str | None) -> date | None:
    try:
        return date.fromisoformat((raw or "").strip())
    except ValueError:
        return None


def per_label(t, per: str) -> str:
    return t(f"per.{per}")


def respondent_split(db: Session, emails: set[str]) -> dict[str, int]:
    """{teacher, parent, student} counts among respondent e-mails (campaign meta, assumption 65)."""
    return C.respondent_role_counts(db, emails)


def who_text(t, lang: str, counts: dict[str, int]) -> str:
    """"5 enseignants · 1 parent" / "1 répondant (l'élève)" (R6, assumption 65)."""
    te, pa, st = counts.get(R.TEACHER, 0), counts.get(R.PARENT, 0), counts.get(R.STUDENT, 0)
    if st and not te and not pa:
        return pl(t, lang, "c5a.n_student", st)
    parts = []
    if te or (not pa and not st):
        parts.append(pl(t, lang, "c5a.n_teacher", te))
    if pa:
        parts.append(pl(t, lang, "c6a.n_parent", pa))
    if st:
        parts.append(pl(t, lang, "c6a.n_pupil", st))
    return " · ".join(parts)


def campaign_dates(t, c: Campaign, end: date | None, open_ended: bool, sep: str = " · ") -> str:
    if open_ended:
        return t("c5a.since", date=fmt(c.start_date)) + sep + t("c5a.no_end")
    return f"{fmt(c.start_date)} → {fmt(end) if end else '…'}"


def rule_line(t, row_per: str, reminders: bool) -> str:
    if row_per == P.FREE:
        return t("c5a.rule_free")
    if not reminders:
        return t("c5a.rule_off")
    return t(f"c5a.rule_{row_per}")


def stage_length(t, lang: str, sd_start: date, end: date | None, per: str, n_periods: int | None) -> str:
    if end is None:
        return t("c5a.no_end")
    if per == P.WEEKLY and n_periods:
        return pl(t, lang, "unit.week", n_periods)
    return pl(t, lang, "unit.day", (end - sd_start).days + 1)


# --------------------------------------------------------------------------- view models

def next_planned_mail(c: Campaign, today: date, now_local: datetime, t) -> str | None:
    """Cancel page (mockup 110): the next mail the scheduler would send — the current period's reminder
    (16:00) or the next stage's invitation. None when nothing is planned."""
    cands: list[tuple[datetime, str]] = []
    sch = C.schedule(c)
    for i, sd in enumerate(sch):
        st = sd.stage
        if sd.end is not None and sd.end < today:
            continue
        if sd.start > today:
            cands.append((datetime.combine(sd.start, datetime.min.time()), t("c6a.next_invite", n=st.position)))
            break
        if st.reminders_on and st.periodicity != P.FREE:
            for p in C.stage_periods(sd)[:400]:
                if p.end < today:
                    continue
                rd = P.reminder_day(p, st.periodicity)
                if rd is None:
                    continue
                at = datetime.combine(rd, P.REMINDER_TIME)
                if at > now_local.replace(tzinfo=None):
                    cands.append((at, t("c6a.next_reminder")))
                    break
    if not cands:
        return None
    at, what = min(cands)
    wd = t(f"weekday.{at.weekday()}").lower()
    return t("c6a.next_mail", day=wd, date=at.strftime("%d.%m"), time=at.strftime("%H:%M"), what=what)



def camp_vm(db: Session, c: Campaign, today: date, t, lang: str, tz=None) -> dict[str, Any]:
    """Campaign header (title, status, dates, counts, current stage; R6: holiday series, public holidays,
    cancellation)."""
    sch = C.schedule(c)
    emails = {r.email for sd in sch for r in sd.stage.respondents}
    counts = respondent_split(db, emails)
    end = C.campaign_end(c)
    open_ended = bool(sch) and sch[-1].end is None
    currents = C.current_stages(c, today) if c.status == C.RUNNING else []
    cur = currents[0] if currents else None
    from .db import Student
    return {"id": c.id, "c": c, "name": C.campaign_name(c, lang), "status": c.status,
            "dates": campaign_dates(t, c, end, open_ended), "start": fmt(c.start_date),
            "nstages": pl(t, lang, "r7.admin.n_questionnaire", len(sch)), "who": who_text(t, lang, counts),
            "current": C.stage_title(cur.stage, lang) if cur else None,
            "currents": [C.stage_title(x.stage, lang) for x in currents], "is_legacy": bool(c.is_legacy),
            "student_only": bool(counts.get(R.STUDENT)) and not counts.get(R.TEACHER) and not counts.get(R.PARENT),
            "counts": counts, "n_resp": len(emails),
            "series": db.get(HolidaySeries, c.holiday_series_id) if c.holiday_series_id else None,
            "public_holidays": c.public_holidays or H.LT,
            "editable": C.editable(c), "cancellable": c.status in C.CANCELLABLE,
            "cancelled_on": C.cancelled_on(c, tz) if (tz is not None and c.status == C.CANCELLED) else None,
            "student": db.get(Student, c.student_id) if c.student_id else None,
            "is_modern": __import__("app.access", fromlist=["project_has_members"]).project_has_members(db, c.id)}


def campaigns_vm(db: Session, today: date, t, lang: str) -> list[dict]:
    out = []
    for s in C.campaign_summaries(db, today, lang):
        c = s["campaign"]
        emails = {r.email for st in c.stages for r in st.respondents}
        counts = respondent_split(db, emails)
        who = who_text(t, lang, counts)
        sub = (t("c5a.legacy_sub") if s["is_legacy"]
               else pl(t, lang, "r7.admin.n_questionnaire", s["n_stages"])) + " · " + who
        currents = s.get("currents") or ([s["current"]] if s.get("current") else [])
        cur = currents[0] if currents else None
        cur_sub = None
        if cur is not None:
            per = cur.stage.periodicity
            cur_sub = per_label(t, per) + " · " + (t("c5a.until", date=fmt(cur.end)) if cur.end
                                                    else t("c5a.no_limit"))
        rate = rate_txt = rate_title = None
        if c.status == C.CANCELLED:
            rate_txt = "—"  # mock 109: a cancelled campaign shows no fill rate
        elif s["rate"] is not None:
            done, due = s["rate"]
            rate = round(100 * done / due) if due else 0
            measured = s.get("currents") or (C.schedule(c) if c.status in (C.FINISHED, C.CANCELLED) else [])
            measured_periodicities = {x.stage.periodicity for x in measured if x.stage.periodicity != P.FREE}
            rate_is_days = measured_periodicities == {S.CUSTOM}
            rate_txt = pl(t, lang, "r7.admin.rate_days", due, done=done) if rate_is_days \
                else pl(t, lang, "c5a.rate", due, done=done)
            rate_title = t("r7.admin.rate_days_title", done=done, due=due) if rate_is_days \
                else t("c5a.rate_title", done=done, due=due)
            if s.get("optional_filled"):
                rate_title += " · " + t("c6a.rate_opt", n=s["optional_filled"])
        elif s["entries"] is not None:
            rate_txt = per_label(t, P.FREE) + " · " + pl(t, lang, "unit.entry", s["entries"])
        else:
            rate_txt = "—"
        out.append({**s, "sub": sub, "dates_main": t("c5a.since", date=fmt(s["start"])) if s["open_ended"]
                    else f"{fmt(s['start'])} → {fmt(s['end']) if s['end'] else '…'}",
                    "current_titles": [C.stage_title(x.stage, lang) for x in currents],
                    "cur_sub": cur_sub, "pct": rate, "rate_txt": rate_txt, "rate_title": rate_title})
    return out


def stages_vm(db: Session, c: Campaign, today: date, t, lang: str) -> list[dict]:
    rows = []
    for r in C.stage_rows(db, c, today):
        per = r["periodicity"]
        rows.append({**r, "name": C.tr(r["stage"].name, lang), "start_s": fmt(r["start"]),
                     "end_s": fmt(r["end"]) if r["end"] else None,
                     "length": stage_length(t, lang, r["start"], r["end"], per, r["n_periods"]),
                     "per_label": per_label(t, per), "school": r["school_days_only"] and per in (P.WEEKLY, P.DAILY),
                     "rule": rule_line(t, per, r["reminders_on"]),
                     "nq": pl(t, lang, "c5a.n_question", r["n_questions"]),
                     "overlap_text": t("r7.admin.overlap", n=r["overlap_position"])
                     if r.get("overlap_position") else None})
    return rows


def readers_vm(db: Session, c: Campaign, tz) -> list[dict]:
    rows = C.readers(db, c)
    accs = {a.email: a for a in db.scalars(select(Account).where(Account.email.in_([r.email for r in rows])))} \
        if rows else {}
    out = []
    for r in rows:
        a = accs.get(r.email)
        last = to_local(a.last_login_at, tz) if a is not None and a.last_login_at else None
        out.append({"email": r.email, "name": (a.name if a is not None else "") or r.email,
                    "since": to_local(r.granted_at, tz), "last": last,
                    "role": R.get_role(db, r.email, settings_holder["s"]) if settings_holder else R.READER})
    return out


def stage_choices(c: Campaign, t, lang: str) -> list[tuple[int, str]]:
    return [(sd.stage.id, f"{C.stage_title(sd.stage, lang)} · {per_label(t, sd.stage.periodicity).lower()}")
            for sd in C.schedule(c)]


def rule_box(t, lang: str, values: dict, start: date, who_word: str) -> dict:
    """Text of the "Calendrier et périodicité" rule box (screen 27) for the form values."""
    per = values.get("periodicity")
    end = parse_date(values.get("end_date"))
    school = bool(values.get("school_days_only"))
    if per == S.CUSTOM:
        return {"strong": t("per.custom"), "text": t("r7.admin.custom_rule")}
    if end is None or end < start:
        if per == P.FREE and end is None and values.get("open_ended"):
            return {"strong": "", "text": t("c5a.rule_box_free_open", start=fmt(start))}
        return {"strong": "", "text": t("c5a.rule_box_invalid")}
    if per == P.FREE:
        return {"strong": "", "text": t("c5a.rule_box_free", start=fmt(start), end=fmt(end))}
    if per not in (P.ONCE, P.DAILY, P.WEEKLY):
        return {"strong": "", "text": t("c5a.rule_box_invalid")}
    n = len(P.stage_periods(start, end, per, school))
    key = f"c5a.rule_box_{per}" + ("_school" if per == P.DAILY and school else "")
    return {"strong": pl(t, lang, "c5a.n_period", n), "text": t(key, start=fmt(start), end=fmt(end), who=who_word)}


def question_rows(db: Session, sid: int, c: Campaign, t, lang: str) -> list[dict]:
    counts = qstore.answer_counts(db)
    out = []
    for q in qstore.ordered(db, sid):
        link = None
        if q.indicator_id is not None:
            others = [o for o in C.indicator_members(db, q) if o.id != q.id]
            if others:
                o = others[0]
                ost = o.stage
                where = (t("c5a.stage_n_lc", n=ost.position) if ost.campaign_id == c.id
                         else C.campaign_name(ost.campaign, lang))
                link = f"{where} · {C.tr(o.labels, lang)}"
                if len(others) > 1:
                    link += f" (+{len(others) - 1})"
        label = C.tr(q.labels, lang)
        out.append({"q": q, "id": q.id, "key": q.key, "type": q.type, "label": label,
                    "label_fr": (q.labels or {}).get("fr", ""), "required": bool(q.required),
                    "hidden": bool(q.hidden), "answers": counts.get(q.key, 0), "link": link,
                    "chartable": q.type in CHART_TYPES, "roles": list(C.question_roles(q)),
                    "type_label": type_label(t, q)})
    return out


def type_label(t, q: Question) -> str:
    if q.type == "scale" and q.min is not None and q.max is not None:
        return t("viz.scale_type", min=q.min, max=q.max)
    return t(f"qtype.{q.type}")


def copy_sources(db: Session, st: Stage, t, lang: str) -> list[tuple[int, str]]:
    counts = dict(db.execute(select(Question.stage_id, func.count(Question.id)).group_by(Question.stage_id)).all())
    out = []
    for c in C.all_campaigns(db):
        for sd in C.schedule(c):
            o = sd.stage
            n = counts.get(o.id, 0)
            if o.id == st.id or not n:
                continue
            title = C.stage_title(o, lang)
            if o.campaign_id != st.campaign_id:
                title = f"{C.campaign_name(c, lang)} · {title}"
            out.append((o.id, f"{title} ({pl(t, lang, 'c5a.n_question', n)})"))
    return out


# --------------------------------------------------------------------------- registration

def register(app: FastAPI, ctx: RouteContext) -> None:
    settings = ctx.settings
    settings_holder["s"] = settings
    tz = settings.tz
    MAX = ctx.max_db_id
    require_admin = ctx.require_admin
    get_db = ctx.get_db
    auth_service = ctx.auth

    def render(request: Request, name: str, context: dict | None = None, status: int = 200):
        lang = request_lang(request)
        t = ctx.t_for(request)
        base = {"pl": lambda key, n, **kw: pl(t, lang, key, n, **kw), "r5_css": HEAD, "fmt": fmt, "fmt_s": fmt_s,
                "r7key": lambda suffix: "r7b." + suffix}
        user = getattr(request.state, "user", None)
        if user is not None:
            respondent = user.as_respondent()
            with request.app.state.sessionmaker() as nav_db:
                base["nav7"] = N.nav_context(
                    nav_db, account=user, email=user.email, role=respondent.role,
                    is_admin=user.is_admin, is_reader=user.role in R.READ_ROLES,
                    today=ctx.today(), tz=tz,
                    project_id=as_id(request.path_params.get("cid"), MAX),
                    sid=as_id(request.path_params.get("sid"), MAX),
                    qid=as_id(request.path_params.get("qid"), MAX),
                )
                acc = nav_db.get(Account, user.account_id)
                from . import access
                base["owner_password_missing"] = bool(
                    access.is_owner(nav_db, user.email) and acc is not None and
                    not auth_service.has_password(nav_db, acc))
        base.update(context or {})
        return ctx.render(request, name, base, status)

    def lang_t(request: Request):
        return request_lang(request), ctx.t_for(request)

    # ---- lookups
    def get_campaign(db: Session, cid: int) -> Campaign:
        c = db.get(Campaign, cid) if 0 < cid <= MAX else None
        if c is None:
            raise ctx.NotFound()
        return c

    def get_stage(db: Session, sid: int) -> Stage:
        st = db.get(Stage, sid) if 0 < sid <= MAX else None
        if st is None:
            raise ctx.NotFound()
        return st

    def get_question(db: Session, qid: int) -> Question:
        q = db.get(Question, qid) if 0 < qid <= MAX else None
        if q is None or q.stage_id is None:
            raise ctx.NotFound()
        return q

    def schedule_values(row: dict, today: date) -> dict:
        version = row.get("version")
        return {**row,
                "weekdays": list(version.weekdays) if version is not None else list(S.WEEKDAYS),
                "time_mode": version.time_mode if version is not None else "morning",
                "exact_time": version.exact_time if version is not None else "",
                "reminder_delay": version.reminder_delay if version is not None else 1,
                "effective_from": (version.effective_from if version is not None else today).isoformat()}

    def new_schedule_rows(db: Session, respondents: list[dict], selected: set[str], today: date,
                          project_id: int | None = None) -> list[dict]:
        rows = []
        for person in respondents:
            if person["email"] not in selected:
                continue
            subjects = S.teacher_subjects(db, person["email"], project_id=project_id) \
                if person["role"] == R.TEACHER else [None]
            if person["role"] == R.TEACHER and not subjects:
                rows.append(schedule_values({**person, "subject": None, "subject_id": None,
                                             "row_key": "no-subject", "enabled": False,
                                             "disabled": True, "version": None}, today))
                continue
            for subject in subjects:
                rows.append(schedule_values({**person, "subject": subject,
                                             "subject_id": subject.id if subject is not None else None,
                                             "row_key": S.schedule_row_key(subject.id if subject is not None else None),
                                             "enabled": True, "disabled": False, "version": None}, today))
        rank = {R.TEACHER: 0, R.STUDENT: 1, R.PARENT: 2}
        rows.sort(key=lambda r: (rank.get(r["role"], 9), r["name"].lower(), r["subject_id"] or 0))
        return rows

    def posted_schedule(form: dict, prefix: str = "") -> dict:
        return {"weekdays": form.get(prefix + "weekdays", []),
                "time_mode": first(form, prefix + "time_mode"),
                "exact_time": first(form, prefix + "exact_time"),
                "reminder_delay": first(form, prefix + "reminder_delay"),
                "effective_from": first(form, prefix + "effective_from")}

    def custom_respondents(form: dict) -> None:
        """Use the custom schedule table itself as the respondent picker."""
        try:
            count = int(first(form, "schedule_count") or 0)
        except ValueError:
            count = 0
        # Older API/tests post the established ``respondents`` list and have
        # no row-level toggles. Keep accepting that wire format.
        if not any(f"schedule_{i}_active" in form for i in range(max(0, min(count, 1000)))):
            return
        emails = []
        for i in range(max(0, min(count, 1000))):
            prefix = f"schedule_{i}_"
            if first(form, prefix + "active") == "1":
                email = first(form, prefix + "email")
                if email and email not in emails:
                    emails.append(email)
        form["respondents"] = emails

    def schedule_row_active(form: dict, prefix: str) -> bool:
        if prefix + "active" in form:
            return first(form, prefix + "active") == "1"
        return first(form, prefix + "email") in form.get("respondents", [])

    def ensure_editable(c: Campaign) -> None:
        """R6.5 / assumption 49: nothing of a cancelled campaign is editable."""
        if not C.editable(c):
            raise ctx.Denied("forbidden")

    def legacy_stage(db: Session) -> Stage:
        st = C.legacy_stage(db)
        if st is None:  # pragma: no cover - created by the startup migration
            raise ctx.NotFound()
        return st

    # =================================================================== campaigns list / new / edit
    @app.get("/admin/campaigns")
    def campaigns_list(request: Request, user=Depends(require_admin), db: Session = Depends(get_db)):
        lang, t = lang_t(request)
        from . import access
        allowed = access.managed_project_ids(db, user.email)
        rows = [r for r in campaigns_vm(db, ctx.today(), t, lang) if r["campaign"].id in allowed]
        return render(request, "admin5/campaigns.html", {"camps": rows})

    def campaign_form_page(request, mode: str, values: dict, errors: dict, c: Campaign | None = None,
                           status: int = 200, db: Session | None = None):
        lang, t = lang_t(request)
        started = c is not None and c.status in (C.RUNNING, C.FINISHED)
        return render(request, "admin5/campaign_form.html", {
            "mode": mode, "values": values, "errors": errors, "c": c, "started": started,
            "series": H.list_series(db) if db is not None else [],
            "cname": C.campaign_name(c, lang) if c else ""}, status=status)

    @app.get("/admin/campaigns/new")
    def campaign_new(request: Request, user=Depends(require_admin), db: Session = Depends(get_db)):
        first_series = H.default_series(db)
        return campaign_form_page(request, "new", {
            "name_fr": "", "name_lt": "", "name_en": "", "start_date": "", "public_holidays": H.LT,
            "holiday_series": str(first_series.id) if first_series else ""}, {}, db=db)

    @app.post("/admin/campaigns")
    def campaign_create(request: Request, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                        db: Session = Depends(get_db)):
        values, errors, data = C.validate_campaign_form(form, None, ctx.today(), db)
        if errors:
            return campaign_form_page(request, "new", values, errors, status=422, db=db)
        c = C.create_campaign(db, data)
        from . import access
        from .db import ProjectMember, Student
        if c.student_id is None:
            students = select(Student).order_by(Student.id)
            if not access.is_owner(db, user.email):
                students = students.where(Student.id.in_(access.visible_student_ids(db, user.email)))
            student = db.scalars(students).first()
            if student is None:
                raise ctx.Denied("student_forbidden")
            c.student_id = student.id if student else None
        db.add(ProjectMember(project_id=c.id, email=access.norm(user.email), role="reader",
                             is_admin=True, read_access=True, added_by=access.norm(user.email)))
        db.commit()
        return ctx.redirect(f"/admin/campaigns/{c.id}")

    @app.get("/admin/campaigns/{cid}/edit")
    def campaign_edit(request: Request, cid: int, user=Depends(require_admin), db: Session = Depends(get_db)):
        c = get_campaign(db, cid)
        if not C.editable(c):
            raise ctx.Denied("forbidden")
        values = {f"name_{l}": (c.name or {}).get(l, "") or "" for l in ("fr", "lt", "en")}
        values["start_date"] = c.start_date.isoformat()
        values["public_holidays"] = c.public_holidays or H.LT
        values["holiday_series"] = str(c.holiday_series_id) if c.holiday_series_id else ""
        return campaign_form_page(request, "edit", values, {}, c, db=db)

    @app.post("/admin/campaigns/{cid}")
    def campaign_update(request: Request, cid: int, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                        db: Session = Depends(get_db)):
        c = get_campaign(db, cid)
        if not C.editable(c):
            raise ctx.Denied("forbidden")
        values, errors, data = C.validate_campaign_form(form, c, ctx.today(), db)
        if errors:
            return campaign_form_page(request, "edit", values, errors, c, status=422, db=db)
        C.update_campaign(db, c, data)
        db.commit()
        return ctx.redirect(f"/admin/campaigns/{c.id}")

    # =================================================================== cancel (R6.5, mockups 108–112)
    def cancel_page(request: Request, db: Session, c: Campaign, values: dict | None = None,
                    errors: dict | None = None, status: int = 200):
        lang, t = lang_t(request)
        today = ctx.today()
        n_entries = db.scalar(select(func.count(Entry.id)).join(Stage, Entry.stage_id == Stage.id)
                              .where(Stage.campaign_id == c.id)) or 0
        return render(request, "admin5/cancel.html", {
            "cv": camp_vm(db, c, today, t, lang, tz), "values": values or {"message_fr": "", "message_lt": "",
                                                                          "message_en": ""},
            "errors": errors or {}, "n_entries": n_entries,
            "next_mail": next_planned_mail(c, today, P.local_now(ctx.now(), tz), t)}, status=status)

    @app.get("/admin/campaigns/{cid}/cancel")
    def campaign_cancel_form(request: Request, cid: int, user=Depends(require_admin), db: Session = Depends(get_db)):
        c = get_campaign(db, cid)
        if c.status not in C.CANCELLABLE:
            return ctx.redirect(f"/admin/campaigns/{c.id}")
        return cancel_page(request, db, c)

    @app.post("/admin/campaigns/{cid}/cancel")
    def campaign_cancel(request: Request, cid: int, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                        db: Session = Depends(get_db)):
        c = get_campaign(db, cid)
        ack = first(form, "ack") == "1"
        errors = C.cancel_campaign(db, c, form, ack, ctx.now())
        if errors.get("form"):
            db.rollback()
            raise ctx.Denied("forbidden")
        if errors:
            db.rollback()
            values = {f"message_{l}": first(form, f"message_{l}") for l in ("fr", "lt", "en")}
            return cancel_page(request, db, c, values, errors, status=422)
        db.commit()
        return ctx.redirect(f"/admin/campaigns/{c.id}")

    # =================================================================== campaign page (overview)
    def campaign_page(request: Request, db: Session, c: Campaign, problems: list | None = None,
                      final_errors: dict | None = None, final_values: dict | None = None,
                      status: int = 200):
        lang, t = lang_t(request)
        today = ctx.today()
        tl = CH.campaign_timeline(db, c, today, tz, "admin", t, lang) if c.stages else None
        probs = []
        for p in problems or []:
            st = db.get(Stage, p["stage_id"]) if p.get("stage_id") else None
            if p["code"] == "no_questions_role":
                probs.append(t("c6a.problem_no_questions_role", stage=C.stage_title(st, lang) if st else "",
                               role=t(f"c6a.role_pl_{p.get('role')}")))
            else:
                probs.append(t(f"c5a.problem_{p['code']}", stage=C.stage_title(st, lang) if st else ""))
        fv = final_values or {f"final_{l}": (c.final_thanks or {}).get(l, "") or "" for l in ("fr", "lt", "en")}
        return render(request, "admin5/campaign.html", {
            "cv": camp_vm(db, c, today, t, lang, tz), "view": "overview", "tl": tl,
            "stages": stages_vm(db, c, today, t, lang), "problems": probs,
            "final_values": fv, "final_errors": final_errors or {}}, status=status)

    @app.get("/admin/campaigns/{cid}")
    def campaign_view(request: Request, cid: int, user=Depends(require_admin), db: Session = Depends(get_db)):
        return campaign_page(request, db, get_campaign(db, cid))

    @app.post("/admin/campaigns/{cid}/schedule")
    def campaign_schedule(request: Request, cid: int, user=Depends(require_admin),
                          form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        c = get_campaign(db, cid)
        probs = C.schedule_campaign(db, c, ctx.today())
        if probs:
            db.rollback()
            return campaign_page(request, db, c, problems=probs, status=422)
        db.commit()
        return ctx.redirect(f"/admin/campaigns/{c.id}")

    @app.post("/admin/campaigns/{cid}/final-thanks")
    def campaign_final(request: Request, cid: int, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                       db: Session = Depends(get_db)):
        c = get_campaign(db, cid)
        if not C.editable(c):
            raise ctx.Denied("forbidden")
        errors = C.set_final_thanks(db, c, form)
        if errors:
            values = {f"final_{l}": first(form, f"final_{l}") for l in ("fr", "lt", "en")}
            return campaign_page(request, db, c, final_errors=errors, final_values=values, status=422)
        db.commit()
        return ctx.redirect(f"/admin/campaigns/{c.id}#fin-h")

    # =================================================================== Remplissage / Dynamique
    def pick_stage(c: Campaign, raw: str | None) -> C.StageDates | None:
        sch = C.schedule(c)
        sid = as_id(raw, MAX)
        sd = next((x for x in sch if x.stage.id == sid), None)
        if sd is None:
            sd = C.current_stage(c, ctx.today()) or (sch[0] if sch else None)
        return sd

    @app.get("/admin/campaigns/{cid}/fill")
    def campaign_fill(request: Request, cid: int, user=Depends(require_admin), db: Session = Depends(get_db)):
        lang, t = lang_t(request)
        c = get_campaign(db, cid)
        sd = pick_stage(c, request.query_params.get("stage"))
        window_start = parse_date(request.query_params.get("window_start"))
        ft = F.fill_grid(db, sd, ctx.today(), tz, "admin", t, lang, settings,
                         window_start=window_start) if sd else None
        return render(request, "admin5/fill.html", {
            "cv": camp_vm(db, c, ctx.today(), t, lang, tz), "view": "fill", "ft": ft,
            "stage_choices": stage_choices(c, t, lang),
            "stage_title": C.stage_title(sd.stage, lang) if sd else ""})

    @app.get("/admin/campaigns/{cid}/charts")
    def campaign_charts(request: Request, cid: int, user=Depends(require_admin), db: Session = Depends(get_db)):
        lang, t = lang_t(request)
        c = get_campaign(db, cid)
        chart_key_map = {
            "viz.meta_same": "r7c.admin.chart_same",
            "viz.meta_only": "r7c.admin.chart_only",
            "viz.meta_qstage_one": "r7c.admin.chart_questionnaire_one",
            "viz.meta_qstage_other": "r7c.admin.chart_questionnaire_many",
            "viz.meta_ind_stages_one": "r7c.admin.chart_n_questionnaire_one",
            "viz.meta_ind_stages_few": "r7c.admin.chart_n_questionnaire_many",
            "viz.meta_ind_stages_many": "r7c.admin.chart_n_questionnaire_many",
            "viz.meta_ind_self": "r7c.admin.chart_student_project",
            "viz.stage_short": "r7c.admin.questionnaire_n",
        }
        def chart_t(key, **values):
            return t(chart_key_map.get(key, key), **values)
        qp = request.query_params
        other = as_id(qp.get("campaign"), MAX)
        if other is not None and other != c.id:
            get_campaign(db, other)
            rest = [(k, v) for k, v in qp.multi_items() if k not in ("campaign", "stage", "who")]
            return ctx.redirect(f"/admin/campaigns/{other}/charts" + (f"?{urlencode(rest)}" if rest else ""))
        today = ctx.today()
        filt = CH.chart_filters(db, c, "admin", chart_t, lang)
        all_ids = [s["id"] for s in filt["stages"]]
        # validated filters (core): bad stage / who / gran / dates are dropped, never an error page
        q = CH.parse_chart_query(qp, c, "admin", chart_t, lang)
        stage_ids = q["stage_ids"] or set(all_ids)
        who, gran, d_from, d_to = q["who"], q["gran"], q["date_from"], q["date_to"]
        # R6.4 "Afficher : Enseignants · Parents · Élève" (+ Appliquer); none / invalid → every role
        roles = {r for r in qp.getlist("roles") if r in R.ANSWER_ROLES} or None
        if d_from and d_to and d_from > d_to:
            d_from, d_to = d_to, d_from
        free_only = bool(filt["stages"]) and all(s["periodicity"] == P.FREE for s in filt["stages"])
        sch = C.schedule(c)
        if free_only and sch:
            # free (journal) stages: default period = the last 7 weeks up to today (mockup 70), shown clamped to
            # [stage start, stage end or today] like the charts themselves
            lo, hi = sch[0].start, min(sch[-1].end or today, today)
            d_from = min(max(d_from or max(lo, P.monday_of(today) - timedelta(weeks=6)), lo), hi)
            d_to = max(min(d_to or hi, hi), d_from)
        charts = CH.indicator_charts(db, c, today, tz, chart_t, lang, viewer_role="admin", viewer_email=user.email,
                                     stage_ids=stage_ids, who=who, gran=gran,
                                     date_from=d_from, date_to=d_to, roles=roles) if all_ids else []
        d_from_v, d_to_v = d_from, d_to
        cv = camp_vm(db, c, today, t, lang, tz)
        if free_only:
            note, note_display = t("c5a.note_free"), t("r7c.admin.chart_note_free")
        elif gran == CH.DAY:
            note, note_display = t("c5a.note_day"), t("r7c.admin.chart_note_day")
        elif who is not None:
            note, note_display = t("c5a.note_one"), t("r7c.admin.chart_note_one")
        elif any(ch["c"].get("s2") for ch in charts):
            note, note_display = t("c5a.note_self"), t("r7c.admin.chart_note_self")
        else:
            note, note_display = t("c5a.note_default"), t("r7c.admin.chart_note_default")
        return render(request, "admin5/charts.html", {
            "cv": cv, "view": "charts", "charts": charts, "filt": filt, "stage_ids": stage_ids, "who": who,
            "gran": gran, "free_only": free_only, "roles": roles or set(R.ANSWER_ROLES), "answer_roles": R.ANSWER_ROLES, "d_from": d_from_v, "d_to": d_to_v, "note": note, "note_display": note_display,
            "campaigns": [(x.id, C.campaign_name(x, lang)) for x in C.all_campaigns(db)]})

    # =================================================================== stage editor
    def stage_page(request: Request, db: Session, c: Campaign, sd: C.StageDates | None, values: dict,
                   errors: dict, status: int = 200, notice: str | None = None):
        lang, t = lang_t(request)
        today = ctx.today()
        form_vm = C.stage_form_vm(db, c, sd, today, settings)
        elig = form_vm["respondents"]
        listed = {a.email for a, _r in elig}
        resp = [{"email": a.email, "name": a.name or a.email, "role": role} for a, role in elig]
        # current respondents that are no longer eligible (blocked...) stay visible so they can be removed
        rmap = R.roles_map(db)
        for e in values.get("respondents", []):
            if e not in listed:
                acc = db.scalar(select(Account).where(Account.email == e))
                resp.append({"email": e, "name": (acc.name if acc else "") or e, "role": rmap.get(e, R.TEACHER)})
        students = sum(1 for r in resp if r["role"] == R.STUDENT)
        sch = C.schedule(c)
        start = values["start"]
        if sd is not None:
            idx = next(i for i, x in enumerate(sch) if x.stage.id == sd.stage.id)
            editable = form_vm["editable"]
            state = sd.state(today) if c.status != C.DRAFT else C.UPCOMING
            pos = sd.stage.position
        else:
            idx = len(sch)
            editable = form_vm["editable"]
            state = C.UPCOMING
            pos = len(sch) + 1
        prev = sch[idx - 1] if idx > 0 else None
        nxt = sch[idx + 1] if sd is not None and idx + 1 < len(sch) else None
        picked_roles = {rmap.get(e, R.TEACHER) for e in values.get("respondents", [])}
        who_word = t("c5a.who_respondent") if R.STUDENT in picked_roles else t("c5a.who_teacher")
        open_ended = sd is not None and sd.end is None and c.is_legacy
        rb = rule_box(t, lang, {**values, "open_ended": open_ended}, start, who_word)
        end = parse_date(values.get("end_date"))
        ctxd = {
            "cv": camp_vm(db, c, today, t, lang, tz), "c": c, "sd": sd, "values": values, "errors": errors,
            "editable": editable, "state": state, "pos": pos, "respondents": resp, "students": students,
            "admin_emails": A.admin_emails(db, settings),
            "prev": prev, "next": nxt, "rule_box": rb, "end": end, "open_ended": open_ended,
            "notice": notice, "start": start,
            "next_start": (end + timedelta(days=1)) if end else None,
        }
        selected = set(values.get("respondents", []))
        if values.get("periodicity") == S.CUSTOM:
            base_rows = new_schedule_rows(db, resp, {r["email"] for r in resp}, today, c.id)
            if sd is not None:
                current = {(r["email"], r.get("subject_id")): r
                           for r in S.schedule_rows(db, sd.stage, settings)}
                raw_rows = [current.get((r["email"], r.get("subject_id")), r) for r in base_rows]
            else:
                raw_rows = base_rows
            ctxd["schedule_rows"] = [dict(schedule_values(row, today),
                                                  active=(values.get("schedule_bulk") == "all" or
                                                          (values.get("schedule_bulk") != "none" and
                                                           (row.get("version") is not None
                                                            if sd is not None else
                                                            row["email"] in selected))))
                                      for row in raw_rows]
        else:
            ctxd["schedule_rows"] = []
        if sd is not None:
            st = sd.stage
            qrows = question_rows(db, st.id, c, t, lang)
            n_periods = len(C.stage_periods(sd)) if sd.end else None
            ctxd.update({
                "stage_title": C.stage_title(st, lang), "questions": qrows,
                "copy_from": copy_sources(db, st, t, lang),
                "meta_len": stage_length(t, lang, sd.start, sd.end, st.periodicity, n_periods),
                "n_resp": pl(t, lang, "c5a.n_resp", len(st.respondents)),
                "n_q": pl(t, lang, "c5a.n_question", sum(1 for q in qrows if not q["hidden"])),
                "dates": f"{fmt(sd.start)} → {fmt(sd.end)}" if sd.end else
                t("c5a.since", date=fmt(sd.start)) + " · " + t("c5a.no_end"),
            })
        return render(request, "admin5/stage.html", ctxd, status=status)

    def handle_bulk(db: Session, form: dict, c: Campaign, sd: C.StageDates | None) -> dict | None:
        bulk = first(form, "bulk")
        if bulk not in ("all", "none"):
            return None
        values, _e, _d = C.validate_stage_form(db, form, c, sd, ctx.today(), settings)
        if bulk == "all":
            eligible = R.eligible_respondents(db, settings, c.id)
            values["respondents"] = sorted(a.email for a, _r in eligible)
        else:
            values["respondents"] = []
        values["schedule_bulk"] = bulk
        return values

    @app.get("/admin/campaigns/{cid}/stages/new")
    def stage_new(request: Request, cid: int, user=Depends(require_admin), db: Session = Depends(get_db)):
        c = get_campaign(db, cid)
        if c.status in (C.FINISHED, C.CANCELLED):
            raise ctx.Denied("forbidden")
        return stage_page(request, db, c, None, C.new_stage_values(c), {})

    @app.post("/admin/campaigns/{cid}/stages")
    def stage_create(request: Request, cid: int, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                     db: Session = Depends(get_db)):
        c = get_campaign(db, cid)
        if c.status in (C.FINISHED, C.CANCELLED):
            raise ctx.Denied("forbidden")
        if first(form, "periodicity") == S.CUSTOM:
            custom_respondents(form)
        bulk = handle_bulk(db, form, c, None)
        if bulk is not None:
            return stage_page(request, db, c, None, bulk, {})
        values, errors, data = C.validate_stage_form(db, form, c, None, ctx.today(), settings)
        if access.project_has_members(db, c.id):
            project_respondents = {m.email for m in db.scalars(select(ProjectMember).where(
                ProjectMember.project_id == c.id,
                ProjectMember.role.in_(R.RESPONDENT_ROLES))).all()}
            if any(email not in project_respondents for email in data.get("respondents", [])):
                errors["respondents"] = "error.invalid"
        if errors:
            return stage_page(request, db, c, None, values, errors, status=422)
        st = C.create_stage(db, c, data)
        if st.periodicity == S.CUSTOM:
            n_rows = int(first(form, "schedule_count") or 0)
            for i in range(n_rows):
                prefix = f"schedule_{i}_"
                if not schedule_row_active(form, prefix):
                    continue
                email = first(form, prefix + "email")
                sid_raw = first(form, prefix + "subject_id")
                sid_value = int(sid_raw) if sid_raw.isdigit() else None
                _version, schedule_errors = S.save_schedule(
                    db, st, email, sid_value, posted_schedule(form, prefix), ctx.today(),
                    existing_stage=False, role=R.respondent_role(db, email, settings), settings=settings)
                if schedule_errors:
                    db.rollback()
                    errors["schedule"] = next(iter(schedule_errors.values()))
                    return stage_page(request, db, c, None, values, errors, status=422)
        db.commit()
        return ctx.redirect(f"/admin/stages/{st.id}")

    @app.get("/admin/stages/{sid}")
    def stage_view(request: Request, sid: int, user=Depends(require_admin), db: Session = Depends(get_db)):
        st = get_stage(db, sid)
        sd = C.stage_dates(st)
        return stage_page(request, db, st.campaign, sd, C.stage_values(sd), {})

    @app.post("/admin/stages/{sid}")
    def stage_update(request: Request, sid: int, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                     db: Session = Depends(get_db)):
        st = get_stage(db, sid)
        ensure_editable(st.campaign)
        sd = C.stage_dates(st)
        if first(form, "periodicity") == S.CUSTOM or st.periodicity == S.CUSTOM:
            custom_respondents(form)
        bulk = handle_bulk(db, form, st.campaign, sd)
        if bulk is not None:
            return stage_page(request, db, st.campaign, sd, bulk, {})
        values, errors, data = C.validate_stage_form(db, form, st.campaign, sd, ctx.today(), settings)
        if access.project_has_members(db, st.campaign_id):
            project_respondents = {m.email for m in db.scalars(select(ProjectMember).where(
                ProjectMember.project_id == st.campaign_id,
                ProjectMember.role.in_(R.RESPONDENT_ROLES))).all()}
            if any(email not in project_respondents for email in data.get("respondents", [])):
                errors["respondents"] = "error.invalid"
        if errors:
            return stage_page(request, db, st.campaign, sd, values, errors, status=422)
        C.apply_stage(db, st, data)
        if st.periodicity == S.CUSTOM:
            n_rows = int(first(form, "schedule_count") or 0)
            for i in range(n_rows):
                prefix = f"schedule_{i}_"
                if not schedule_row_active(form, prefix):
                    continue
                email = first(form, prefix + "email")
                raw_subject = first(form, prefix + "subject_id")
                subject_id = int(raw_subject) if raw_subject.isdigit() else None
                _version, schedule_errors = S.save_schedule(
                    db, st, email, subject_id, posted_schedule(form, prefix), ctx.today(),
                    role=R.respondent_role(db, email, settings), settings=settings)
                if schedule_errors:
                    db.rollback()
                    values["schedule_error_email"] = email
                    return stage_page(request, db, st.campaign, sd, values,
                                      {"schedule": next(iter(schedule_errors.values()))}, status=422)
        db.commit()
        return ctx.redirect(f"/admin/campaigns/{st.campaign_id}")

    @app.post("/admin/stages/{sid}/schedule")
    def stage_schedule(request: Request, sid: int, user=Depends(require_admin),
                       form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        st = get_stage(db, sid)
        ensure_editable(st.campaign)
        if st.periodicity != S.CUSTOM:
            raise ctx.NotFound()
        email = first(form, "email")
        raw_subject = first(form, "subject_id")
        subject_id = int(raw_subject) if raw_subject.isdigit() else None
        role = R.respondent_role(db, email, settings)
        _version, errors = S.save_schedule(db, st, email, subject_id, posted_schedule(form), ctx.today(),
                                            role=role, settings=settings)
        if errors:
            db.rollback()
            sd = C.stage_dates(st)
            values = C.stage_values(sd)
            values["schedule_error_email"] = email
            values["schedule_error_subject"] = raw_subject
            return stage_page(request, db, st.campaign, sd, values,
                              {"schedule": next(iter(errors.values()))}, status=422)
        db.commit()
        return ctx.redirect(f"/admin/stages/{st.id}#schedule")

    @app.post("/admin/stages/{sid}/delete")
    def stage_delete(request: Request, sid: int, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                     db: Session = Depends(get_db)):
        st = get_stage(db, sid)
        ensure_editable(st.campaign)
        c = st.campaign
        err = C.delete_stage(db, st, ctx.today())
        if err:
            db.rollback()
            sd = C.stage_dates(st)
            return stage_page(request, db, c, sd, C.stage_values(sd), {}, status=422, notice=err)
        db.commit()
        return ctx.redirect(f"/admin/campaigns/{c.id}")

    @app.post("/admin/stages/{sid}/move")
    def stage_move(request: Request, sid: int, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                   db: Session = Depends(get_db)):
        st = get_stage(db, sid)
        ensure_editable(st.campaign)
        direction = first(form, "direction")
        if direction not in ("up", "down"):
            return PlainTextResponse("Bad direction", status_code=400)
        if not C.move_stage(db, st, direction, ctx.today()):
            raise ctx.Denied("forbidden")
        db.commit()
        return ctx.redirect(f"/admin/campaigns/{st.campaign_id}")

    @app.post("/admin/stages/{sid}/copy-questions")
    def stage_copy(request: Request, sid: int, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                   db: Session = Depends(get_db)):
        st = get_stage(db, sid)
        ensure_editable(st.campaign)
        src_id = as_id(first(form, "from_stage"), MAX)
        src = db.get(Stage, src_id) if src_id else None
        if src is None or src.id == st.id:
            raise ctx.NotFound()
        C.copy_questions(db, src, st)
        db.commit()
        return ctx.redirect(f"/admin/stages/{st.id}#s-q")

    # =================================================================== questions of a stage
    def qtypes_page(request: Request, db: Session, st: Stage, error: str | None = None, status: int = 200):
        lang, t = lang_t(request)
        has_date = C.has_date_question(db, st.id)
        types = [{"k": k, "name": t(f"qtype.{k}"), "desc": t(f"qtype_desc.{k}"), "new": k in NEW_TYPES,
                  "disabled": k == "date" and has_date} for k in TYPES]
        return render(request, "admin5/qtypes.html", {
            "st": st, "c": st.campaign, "types": types, "error": error,
            "cname": C.campaign_name(st.campaign, lang), "stage_title": C.stage_title(st, lang)},
            status=status)

    def qform_page(request: Request, db: Session, st: Stage, mode: str, qtype: str, values: dict, options: list,
                   errors: dict, q: Question | None = None, status: int = 200):
        lang, t = lang_t(request)
        list_items = []
        if qtype in LIST_TYPES:
            list_items = [L.label(i, lang) for i in L.items(db, qtype, include_hidden=False)]
        if mode == "new" and "roles" not in values:
            values = {**values, "roles": C.default_roles(db, st)}
        shape_editable = q is None or qstore.shape_editable(db, q)
        if qtype in CHART_TYPES:
            if q is not None:
                indicator_groups = C.indicator_candidates(db, q, lang)
            else:
                try:
                    min_value, max_value = int(values.get("min", "")), int(values.get("max", ""))
                except (TypeError, ValueError):
                    min_value = max_value = None
                indicator_groups = C.indicator_candidates_for(
                    db, st, qtype, lang, min_value=min_value, max_value=max_value)
        else:
            indicator_groups = []
        linked_question = None
        if q is not None and q.indicator_id is not None:
            linked_question = next((other for other in C.indicator_members(db, q) if other.id != q.id), None)
        return render(request, "admin5/qform.html", {
            "stage_roles": C.stage_respondent_roles(db, st), "answer_roles": R.ANSWER_ROLES,
            "st": st, "c": st.campaign, "mode": mode, "qtype": qtype, "values": values, "options": options,
            "errors": errors, "q": q, "question_id": q.id if q else None, "list_items": list_items,
            "action": f"/admin/questions/{q.id}" if q else f"/admin/stages/{st.id}/questions",
            "cname": C.campaign_name(st.campaign, lang), "indicator_groups": indicator_groups,
            "linked_question": linked_question, "shape_editable": shape_editable}, status=status)

    @app.get("/admin/stages/{sid}/questions/new")
    def question_new(request: Request, sid: int, user=Depends(require_admin), db: Session = Depends(get_db)):
        st = get_stage(db, sid)
        ensure_editable(st.campaign)
        qtype = qstore.valid_type(request.query_params.get("type"))
        if qtype is None:
            return qtypes_page(request, db, st)
        err = C.can_add_type(db, st.id, qtype)
        if err:
            return qtypes_page(request, db, st, error=err, status=422)
        options = qstore.blank_option_rows(3) if qtype in OPTION_TYPES else []
        return qform_page(request, db, st, "new", qtype, qstore.empty_values(qtype), options, {})

    @app.post("/admin/stages/{sid}/questions")
    def question_create(request: Request, sid: int, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                        db: Session = Depends(get_db)):
        st = get_stage(db, sid)
        ensure_editable(st.campaign)
        qtype = qstore.valid_type(first(form, "type"))
        if qtype is None:
            return qtypes_page(request, db, st, error="error.invalid", status=422)
        err = C.can_add_type(db, st.id, qtype)
        if err:
            return qtypes_page(request, db, st, error=err, status=422)
        taken = set(db.scalars(select(Question.key)).all())
        values, options, errors, data = qstore.parse_question_form(form, qtype, None, taken)
        target_raw = first(form, "indicator_id")
        target_id = as_id(target_raw, MAX) if target_raw else None
        unlink = first(form, "unlink") == "1"
        values["indicator_id"] = target_raw
        probe = Question(type=qtype, stage_id=st.id, stage=st, min=data.get("min"), max=data.get("max"),
                         options=data.get("options"), labels=data.get("labels") or {}, key=data.get("key") or "",
                         position=0, required=False, hidden=False)
        if not errors:
            errors.update(C.validate_indicator_save(db, probe, data, target_id, unlink=unlink))
        if errors:
            if qtype in OPTION_TYPES:
                options = options + qstore.blank_option_rows(max(0, 3 - len(options)))
            return qform_page(request, db, st, "new", qtype, values, options, errors, status=422)
        q = C.create_question(db, st, qtype, data)
        if target_id is not None and not unlink:
            target = db.get(Question, target_id)
            if target is None or C.link_indicator(db, q, target):
                db.rollback()
                errors["indicator_id"] = "invalid"
                return qform_page(request, db, st, "new", qtype, values, options, errors, status=422)
        db.commit()
        return ctx.redirect(f"/admin/stages/{st.id}#s-q")

    @app.get("/admin/questions/{qid}/edit")
    def question_edit(request: Request, qid: int, user=Depends(require_admin), db: Session = Depends(get_db)):
        q = get_question(db, qid)
        ensure_editable(q.stage.campaign)
        options = qstore.option_rows(q.options) + qstore.blank_option_rows(2) if q.type in OPTION_TYPES else []
        return qform_page(request, db, q.stage, "edit", q.type, qstore.question_values(q), options, {}, q)

    @app.post("/admin/questions/{qid}")
    def question_update(request: Request, qid: int, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                        db: Session = Depends(get_db)):
        q = get_question(db, qid)
        ensure_editable(q.stage.campaign)
        editable = qstore.shape_editable(db, q)
        values, options, errors, data = qstore.parse_question_form(form, q.type, q, set(),
                                                                   shape_editable=editable)
        target_raw = first(form, "indicator_id")
        target_id = as_id(target_raw, MAX) if target_raw else None
        unlink = first(form, "unlink") == "1"
        values["indicator_id"] = target_raw
        if not errors:
            errors.update(C.validate_indicator_save(db, q, data, target_id, unlink=unlink))
        if errors:
            if q.type in OPTION_TYPES:
                options = options + qstore.blank_option_rows(2)
            return qform_page(request, db, q.stage, "edit", q.type, values, options, errors, q, status=422)
        qstore.apply(q, data)
        if unlink:
            C.unlink_indicator(db, q)
        elif target_id is not None:
            target = db.get(Question, target_id)
            if target is None or C.link_indicator(db, q, target):
                db.rollback()
                errors["indicator_id"] = "invalid"
                return qform_page(request, db, q.stage, "edit", q.type, values, options, errors, q, status=422)
        db.commit()
        return ctx.redirect(f"/admin/stages/{q.stage_id}#s-q")

    @app.post("/admin/questions/{qid}/move")
    def question_move(request: Request, qid: int, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                      db: Session = Depends(get_db)):
        q = get_question(db, qid)
        ensure_editable(q.stage.campaign)
        direction = first(form, "direction")
        if direction not in ("up", "down"):
            return PlainTextResponse("Bad direction", status_code=400)
        qstore.move(db, q, direction)
        db.commit()
        return ctx.redirect(f"/admin/stages/{q.stage_id}#s-q")

    @app.post("/admin/questions/{qid}/visibility")
    def question_visibility(request: Request, qid: int, user=Depends(require_admin),
                            form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        q = get_question(db, qid)
        ensure_editable(q.stage.campaign)
        q.hidden = not q.hidden
        db.commit()
        return ctx.redirect(f"/admin/stages/{q.stage_id}#s-q")

    # ---- Aperçu of a stage (existing preview frame mechanism)
    def stage_preview_frame(request: Request, db: Session, st: Stage, values: dict, errors: dict,
                            status: int = 200, valid: bool = False):
        lang, t = lang_t(request)
        raw = F.form_questions(db, st.id)
        today = ctx.today()
        bounds = {}
        for q in raw:
            if q["type"] == "date":
                n = q.get("max_days_back")
                n = 14 if n is None else n
                bounds[q["id"]] = {"min": today - timedelta(days=n), "max": today, "n": n}
        instruction = [p.strip() for p in C.tr(st.instruction, lang).split("\n\n") if p.strip()]
        resp = render(request, "admin5/preview_frame.html", {
            "preview_frame": True, "preview_valid": valid, "action": f"/admin/stages/{st.id}/preview/frame",
            "questions": localize(raw, lang), "values": values, "errors": errors, "date_bounds": bounds,
            "is_free": st.periodicity == P.FREE, "title": C.tr(st.name, lang), "instruction": instruction,
            "subject_prefilled": False, "project_name": C.campaign_name(st.campaign, lang),
            "student": db.get(__import__("app.db", fromlist=["Student"]).Student, st.campaign.student_id)
            if st.campaign.student_id else None,
        }, status=status)
        # Only this page may be framed, and only by our own pages (the preview screen).
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        resp.headers["Content-Security-Policy"] = PREVIEW_CSP
        return resp

    @app.get("/admin/stages/{sid}/preview")
    def stage_preview(request: Request, sid: int, user=Depends(require_admin), db: Session = Depends(get_db)):
        lang, t = lang_t(request)
        st = get_stage(db, sid)
        view = request.query_params.get("view", "desktop")
        if view not in PREVIEW_VIEWS:
            view = "desktop"
        return render(request, "admin5/preview.html", {
            "view": view, "st": st, "c": st.campaign, "cname": C.campaign_name(st.campaign, lang),
            "stage_title": C.stage_title(st, lang)})

    @app.get("/admin/stages/{sid}/preview/frame")
    def stage_preview_frame_get(request: Request, sid: int, user=Depends(require_admin),
                                db: Session = Depends(get_db)):
        st = get_stage(db, sid)
        return stage_preview_frame(request, db, st, F.new_form_values(db, st.id, user.email, "teacher",
                                                                        ctx.today()), {})

    @app.post("/admin/stages/{sid}/preview/frame")
    def stage_preview_frame_post(request: Request, sid: int, user=Depends(require_admin),
                                 form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        st = get_stage(db, sid)
        form.pop("anonymous", None)
        _answers, errors = validate_answers(F.form_questions(db, st.id), form, today=ctx.today())
        values = {k: (v if len(v) > 1 else v[0]) for k, v in form.items() if v and all(isinstance(x, str) for x in v)}
        return stage_preview_frame(request, db, st, values, errors, status=422 if errors else 200, valid=not errors)

    # ---- round-2 questionnaire URLs → the Journal de suivi stage editor (assumption 20)
    @app.get("/admin/questions")
    def legacy_questions(request: Request, user=Depends(require_admin), db: Session = Depends(get_db)):
        return ctx.redirect(f"/admin/stages/{legacy_stage(db).id}")

    @app.get("/admin/questions/new")
    def legacy_question_new(request: Request, user=Depends(require_admin), db: Session = Depends(get_db)):
        qtype = qstore.valid_type(request.query_params.get("type"))
        url = f"/admin/stages/{legacy_stage(db).id}/questions/new"
        return ctx.redirect(url + (f"?type={qtype}" if qtype else ""))

    @app.get("/admin/questions/preview")
    def legacy_preview(request: Request, user=Depends(require_admin), db: Session = Depends(get_db)):
        view = request.query_params.get("view")
        url = f"/admin/stages/{legacy_stage(db).id}/preview"
        return ctx.redirect(url + (f"?view={view}" if view in PREVIEW_VIEWS else ""))

    # =================================================================== Entrées (admin, screen 63)
    def entry_filters(request: Request, db: Session) -> tuple[EntryFilters, dict, int | None]:
        qp = request.query_params
        tid = as_id(qp.get("teacher_id"), MAX)
        sid = as_id(qp.get("stage"), MAX)
        d_from, d_to = parse_date(qp.get("date_from")), parse_date(qp.get("date_to"))
        anon = (qp.get("anonymous") or "") == "1"
        f = EntryFilters(stage_id=sid, author=f"u{tid}" if tid else None, date_from=d_from, date_to=d_to,
                         anonymous_only=anon)
        strings = {"teacher_id": str(tid) if tid else "", "stage": str(sid) if sid else "",
                   "date_from": d_from.isoformat() if d_from else "", "date_to": d_to.isoformat() if d_to else "",
                   "anonymous": "1" if anon else ""}
        return f, strings, tid

    @app.get("/admin")
    def admin_entries(request: Request, user=Depends(require_admin), db: Session = Depends(get_db)):
        lang, t = lang_t(request)
        f, fs, _tid = entry_filters(request, db)
        from . import access
        allowed = access.managed_project_ids(db, user.email)
        if f.stage_id is not None:
            requested = db.get(Stage, f.stage_id)
            if requested is not None and requested.campaign_id not in allowed:
                raise ctx.Denied("forbidden")
        raw_project = as_id(request.query_params.get("project"), MAX)
        if request.query_params.get("project") and raw_project not in allowed:
            raise ctx.Denied("forbidden")
        if raw_project is not None:
            f.campaign_id = raw_project
        views = [v for v in list_entries(db, replace(user, role=R.ADMIN), f, lang, t, tz, settings)
                 if (v.entry.stage is not None and v.entry.stage.campaign_id in allowed)
                 or (v.entry.stage is None and access.is_owner(db, user.email))]
        author_ids = {v.entry.user_id for v in views}
        authors = db.scalars(select(User).where(User.id.in_(author_ids)).order_by(User.email)).all() \
            if author_ids else []
        stages = []
        for c in C.all_campaigns(db):
            if c.id not in allowed:
                continue
            if raw_project is not None and c.id != raw_project:
                continue
            for sd in C.schedule(c):
                stages.append((sd.stage.id, f"{C.campaign_name(c, lang)} · {C.stage_title(sd.stage, lang)}"))
        date_keys = set(db.scalars(select(Question.key).where(Question.type == "date")))
        time_keys = set(db.scalars(select(Question.key).where(Question.type == "time")))
        obs = {}
        for v in views:   # mockup 63: time of the observation ("Heure" answer) and "observé le …"
            tval = next((v.answers[k] for k in time_keys if isinstance(v.answers.get(k), str) and v.answers[k]), None)
            dated = any(v.answers.get(k) for k in date_keys)
            obs[v.id] = {"time": tval, "dated": dated}
        return render(request, "admin5/entries.html", {
            "obs": obs,
            "teachers": [(u.id, u.email, u.name) for u in authors], "stages": stages, "filters": fs,
            "groups": group_by_author(views), "total": len(views),
            "current_project_id": raw_project,
            "export_query": urlencode({**{k: v for k, v in fs.items() if v},
                                         **({"project": raw_project} if raw_project else {})}),
            "clear_anon_query": urlencode({k: v for k, v in fs.items() if v and k != "anonymous"})})

    def export_rows(request: Request, db: Session, user) -> list[Entry]:
        lang, t = lang_t(request)
        f, _fs, _tid = entry_filters(request, db)
        from . import access
        allowed = access.managed_project_ids(db, user.email)
        raw_project = as_id(request.query_params.get("project"), MAX)
        if request.query_params.get("project") and raw_project not in allowed:
            raise ctx.Denied("forbidden")
        if raw_project is not None:
            f.campaign_id = raw_project
        if f.stage_id is not None:
            requested = db.get(Stage, f.stage_id)
            if requested is not None and requested.campaign_id not in allowed:
                raise ctx.Denied("forbidden")
        views = [v for v in list_entries(db, replace(user, role=R.ADMIN), f, lang, t, tz, settings)
                 if (v.entry.stage is not None and v.entry.stage.campaign_id in allowed)
                 or (v.entry.stage is None and access.is_owner(db, user.email))]
        rows = [v.entry for v in views]
        rows.sort(key=lambda e: (e.created_at, e.id))
        return rows

    def export_name(ext: str) -> str:
        return f"student-support-diary-{datetime.now(tz).strftime('%Y%m%d-%H%M')}.{ext}"

    @app.get("/admin/export.csv")
    def export_csv(request: Request, user=Depends(require_admin), db: Session = Depends(get_db)):
        rows = export_rows(request, db, user)
        return Response(build_csv(rows, qstore.load_all(db), tz), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{export_name("csv")}"'})

    @app.get("/admin/export.xlsx")
    def export_xlsx(request: Request, user=Depends(require_admin), db: Session = Depends(get_db)):
        rows = export_rows(request, db, user)
        data = build_xlsx(rows, qstore.load_all(db), tz, ctx.translations.translator("fr"))
        return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{export_name("xlsx")}"'})

    # =================================================================== Enseignants (screens 30, 71)
    def teacher_rows(db: Session, lang: str, t) -> list[dict]:
        counts = dict(db.execute(select(Entry.user_id, func.count(Entry.id)).group_by(Entry.user_id)).all())
        users = {u.email.lower(): u for u in db.scalars(select(User)).all()}
        rmap = R.roles_map(db)
        rows = []
        for acc in auth_service.list_accounts(db):
            st = auth_service.status(acc)
            ainfo = A.info(db, acc.email, settings)     # owner or added administrator (sheet 33)
            is_admin = ainfo is not None
            u = users.get(acc.email)
            last = u.last_seen if u is not None else acc.last_login_at
            if st.status in (AccountStatus.INVITED, AccountStatus.INVITE_EXPIRED, AccountStatus.PENDING):
                last = acc.last_login_at
            role = R.ADMIN if is_admin else rmap.get(R.norm(acc.email), R.TEACHER)
            subjects = S.teacher_subjects(db, acc.email) if role == R.TEACHER else []
            acc_short = acc_long = None
            if role in R.READ_ROLES:      # readers and parents: campaigns granted in the Lecteurs cards (R6)
                cids = R.reader_campaign_ids(db, acc.email)
                names = [C.campaign_name(c, lang) for c in db.scalars(select(Campaign).where(Campaign.id.in_(cids)))] \
                    if cids else []
                acc_short = pl(t, lang, "c5a.n_campaign", len(names))
                acc_long = t("c5a.access", names=", ".join(sorted(names))) if names else t("c5a.access_none")
            elif role == R.STUDENT:
                sids = R.respondent_stage_ids(db, acc.email)
                cids = set(db.scalars(select(Stage.campaign_id).where(Stage.id.in_(sids)))) if sids else set()
                acc_short = pl(t, lang, "c5a.n_campaign", len(cids))
            rows.append({
                "id": acc.id, "email": acc.email, "name": acc.name or (u.name if u is not None else ""),
                "methods": st.methods, "last_seen": to_local(last, tz),
                "password_only": bool(getattr(acc, "domain_exempt", False)),
                "entry_count": counts.get(u.id, 0) if u is not None else 0,
                "status": "admin" if (is_admin and ainfo.owner) else str(st.status),
                "invite_expires": to_local(st.invite_expires_at, tz), "is_admin": is_admin,
                "owner": bool(ainfo and ainfo.owner), "added_admin": bool(ainfo and not ainfo.owner),
                "also_parent": bool(ainfo and ainfo.also_parent),
                "role": role, "acc_short": acc_short, "acc_long": acc_long,
                "subjects": [{"id": item.id, "label": L.label(item, lang)} for item in subjects],
            })
        rows.sort(key=lambda r: (STATUS_RANK.get(r["status"], 9),
                                 -(r["last_seen"].timestamp() if r["last_seen"] else 0), r["email"]))
        return rows

    def teachers_page(request: Request, db: Session, result: dict | None = None, link: dict | None = None,
                      notice: dict | None = None, form: dict | None = None, errors: dict | None = None,
                      status: int = 200):
        lang, t = lang_t(request)
        user = getattr(request.state, "user", None)
        owner_view = bool(user is not None and user.is_admin and user.is_owner)
        edit_subjects = as_id(request.query_params.get("subjects"), MAX)
        subject_options = [{"id": item.id, "label": L.label(item, lang)}
                           for item in L.items(db, L.SUBJECT, include_hidden=False)]
        return render(request, "admin_teachers.html", {
            "teachers": teacher_rows(db, lang, t), "result": result, "link": link, "notice": notice,
            "form": form or {"list": "", "lang": lang, "role": R.TEACHER}, "errors": errors or {},
            "invite_ttl": ttl_text(auth_service.config.invite_ttl, lang, t),
            "allowed_domain": settings.allowed_domain, "roles": R.ROLES, "owner_view": owner_view,
            "edit_subjects": edit_subjects, "subject_options": subject_options},
            status=status)

    def target_account(db: Session, account_id: int) -> Account:
        acc = db.get(Account, account_id) if 0 < account_id <= MAX else None
        if acc is None:
            raise ctx.NotFound()
        if A.is_admin(db, acc.email, settings):   # owner and added admins (sheet 33: remove admin first)
            raise ctx.Denied("forbidden")
        return acc

    @app.get("/admin/teachers")
    def teachers(request: Request, user=Depends(require_admin), db: Session = Depends(get_db)):
        if db.scalar(select(ProjectMember.project_id).limit(1)) is not None:
            return ctx.redirect("/admin/users")
        return teachers_page(request, db)

    @app.post("/admin/teachers/{email}/subjects")
    def teacher_subjects_save(request: Request, email: str, user=Depends(require_admin),
                              form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        account = db.scalar(select(Account).where(func.lower(Account.email) == R.norm(email)))
        if account is None or A.is_admin(db, account.email, settings) \
                or R.get_role(db, account.email, settings) != R.TEACHER:
            raise ctx.NotFound()
        raw_ids = form.get("subject_ids", [])
        try:
            S.set_teacher_subjects(db, account.email, raw_ids, admin=True)
        except ValueError:
            db.rollback()
            return teachers_page(request, db, errors={"subjects": "error.invalid"}, status=422)
        db.commit()
        return ctx.redirect("/admin/teachers")

    @app.post("/admin/teachers/invite")
    def teachers_invite(request: Request, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                        db: Session = Depends(get_db)):
        lang_ui, t = lang_t(request)
        raw = (form.get("list") or [""])[0]
        raw = raw if isinstance(raw, str) else ""
        lang = first(form, "lang").lower()
        role = first(form, "role") or R.TEACHER
        errors = {}
        if lang not in LANG_CODES:
            errors["lang"] = "error.invalid"
        if role not in R.ROLES and not (role == R.ADMIN and user.is_owner):
            errors["role"] = "error.invalid"      # "Administrateur": owner only (sheet 33)
        if not raw.strip():
            errors["list"] = "error.required"
        elif len(raw) > INVITE_LIST_MAX:
            errors["list"] = "error.too_long"
        if errors:
            return teachers_page(request, db, form={"list": raw, "lang": lang, "role": role}, errors=errors,
                                 status=422)
        if role == R.ADMIN:      # created accounts become added administrators (invites5); never set_role
            res = invites5.import_invites(auth_service, db, raw, lang, R.ADMIN, by_email=user.email,
                                          settings=settings)
        else:
            res = invite(db, raw, lang, role)
            for acc in list(res.sent) + list(res.mail_failed):
                R.set_role(db, acc.email, role, settings)
        db.commit()
        result = {
            "sent": [a.email for a in res.sent], "existing": list(res.existing),
            "rejected": [{"line": n, "value": _first_field(line), "reason": reason}
                         for n, line, reason in res.rejected],
            "mail_failed": [a.email for a in res.mail_failed],
            "title_key": "teachers.result_none" if not res.sent
            else "teachers.result_" + plural_form(lang_ui, len(res.sent)),
        }
        return teachers_page(request, db, result=result, form={"list": "", "lang": lang, "role": role})

    def invite(db: Session, raw: str, lang: str, role: str):
        """auth.import_invites with the role-specific invitation mail (app/invites5.py, baltcore-auth v0.2.0: readers and parents may use any domain)."""
        return auth_service.import_invites(db, raw, lang, **invites5.import_kwargs(role))

    def role_page(request: Request, db: Session, acc: Account, new_role: str | None, error: str | None = None,
                  status: int = 200, also_parent: bool | None = None):
        """Rôle change (R5.1, assumption 42): step 1 pick the role (GET ?role=), step 2 review what the change
        removes (roles.role_change_impact) and confirm (POST confirm=1). The owner also gets "Administrateur"
        (sheet 33, owner decision): step 2 then shows "Aussi parent" (pre-ticked for a parent) and what changes."""
        lang, t = lang_t(request)
        user = request.state.user
        owner = bool(user.is_admin and user.is_owner)
        roles = R.ROLES + ((R.ADMIN,) if owner else ())
        current = R.get_role(db, acc.email, settings)
        impact = None
        if new_role == R.ADMIN and not owner:
            new_role = None
        if new_role in R.ROLES and new_role != current and error is None:
            error = R.role_domain_error(acc.email, new_role, settings)
            if error:
                new_role, status = None, 422
        if new_role in R.ROLES and new_role != current:
            raw = R.role_change_impact(db, acc.email, new_role, settings)
            impact = {"stages": [f"{C.campaign_name(st.campaign, lang)} · {C.stage_title(st, lang)}"
                                 for st in raw["stages"]],
                      "campaigns": [C.campaign_name(c, lang) for c in raw["campaigns"]]}
        promote = None
        if new_role == R.ADMIN:
            cids = R.reader_campaign_ids(db, acc.email)
            grants = sorted(C.campaign_name(c, lang) for c in db.scalars(select(Campaign).where(Campaign.id.in_(cids)))) \
                if cids else []
            sids = R.respondent_stage_ids(db, acc.email)
            places = [f"{C.campaign_name(st.campaign, lang)} · {C.stage_title(st, lang)}"
                      for st in db.scalars(select(Stage).where(Stage.id.in_(sids)).order_by(Stage.campaign_id,
                                                                                         Stage.position))] \
                if sids else []
            promote = {"grants": grants, "places": places, "was_parent": current == R.PARENT,
                       "also_parent": (current == R.PARENT) if also_parent is None else also_parent}
        return render(request, "admin5/role.html", {
            "acc": acc, "role": current, "new_role": new_role if new_role in roles else None,
            "roles": roles, "error": error, "impact": impact, "promote": promote}, status=status)

    @app.get("/admin/teachers/{account_id}/role")
    def teacher_role_form(request: Request, account_id: int, user=Depends(require_admin),
                          db: Session = Depends(get_db)):
        acc = target_account(db, account_id)
        return role_page(request, db, acc, request.query_params.get("role"))

    @app.post("/admin/teachers/{account_id}/role")
    def teacher_role(request: Request, account_id: int, user=Depends(require_admin),
                     form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        acc = target_account(db, account_id)
        role = first(form, "role")
        if role == R.ADMIN:      # promote an existing account: owner only, "Aussi parent" + confirm (sheet 33)
            if not user.is_owner:
                raise ctx.Denied("forbidden")
            ap = first(form, "also_parent") == "1"
            if first(form, "confirm") != "1":
                return role_page(request, db, acc, R.ADMIN, status=422, also_parent=ap)
            try:
                A.add_admin(db, acc.email, user.email, settings, also_parent_flag=ap)
            except A.AdminError as e:
                db.rollback()
                return role_page(request, db, acc, None, error=e.code, status=422)
            if settings.allowed_domain and not acc.email.lower().endswith("@" + settings.allowed_domain) \
                    and not getattr(acc, "domain_exempt", False):
                auth_service.set_domain_exempt(db, acc.id, True)
            db.commit()
            return ctx.redirect("/admin/teachers")
        if role not in R.ROLES:
            return role_page(request, db, acc, None, error="error.invalid", status=422)
        if role == R.get_role(db, acc.email, settings):
            return ctx.redirect("/admin/teachers")
        derr = R.role_domain_error(acc.email, role, settings)
        if derr:      # R6.1: teachers and the student stay inside ALLOWED_DOMAIN
            return role_page(request, db, acc, None, error=derr, status=422)
        if first(form, "confirm") != "1":       # never change without the warning step
            return role_page(request, db, acc, role, status=422)
        R.set_role(db, acc.email, role, settings)
        db.commit()
        return ctx.redirect("/admin/teachers")

    # =================================================================== administrators (sheet 33, owner only)
    def admin_target(db: Session, account_id: int) -> Account:
        acc = db.get(Account, account_id) if 0 < account_id <= MAX else None
        if acc is None or not A.is_admin(db, acc.email, settings):
            raise ctx.NotFound()
        return acc

    def admin_page(request: Request, db: Session, acc: Account, error: str | None = None, status: int = 200):
        user = request.state.user
        inf = A.info(db, acc.email, settings)
        return render(request, "admin5/admin_role.html", {
            "acc": acc, "info": inf, "own": R.norm(acc.email) == R.norm(user.email), "parent_on": inf.also_parent,
            "error": error}, status=status)

    @app.get("/admin/teachers/{account_id}/admin")
    def teacher_admin(request: Request, account_id: int, user=Depends(ctx.require_owner),
                      db: Session = Depends(get_db)):
        if db.scalar(select(ProjectMember.project_id).limit(1)) is not None:
            raise ctx.NotFound()
        return admin_page(request, db, admin_target(db, account_id))

    @app.post("/admin/teachers/{account_id}/admin")
    def teacher_admin_save(request: Request, account_id: int, user=Depends(ctx.require_owner),
                           form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        if db.scalar(select(ProjectMember.project_id).limit(1)) is not None:
            raise ctx.NotFound()
        acc = admin_target(db, account_id)
        try:
            A.set_also_parent(db, acc.email, first(form, "also_parent") == "1", user.email, settings)
        except A.AdminError as e:
            db.rollback()
            return admin_page(request, db, acc, error=e.code, status=422)
        db.commit()
        return ctx.redirect("/admin/teachers")

    def removal_target(db: Session, account_id: int) -> tuple[Account, dict]:
        acc = admin_target(db, account_id)
        try:
            return acc, A.removal_preview(db, acc.email, settings)
        except A.AdminError:            # the owner can never be removed
            raise ctx.Denied("forbidden")

    @app.get("/admin/teachers/{account_id}/admin/remove")
    def teacher_admin_remove_form(request: Request, account_id: int, user=Depends(ctx.require_owner),
                                  db: Session = Depends(get_db)):
        if db.scalar(select(ProjectMember.project_id).limit(1)) is not None:
            raise ctx.NotFound()
        acc, prev = removal_target(db, account_id)
        return render(request, "admin5/admin_remove.html", {"acc": acc, "prev": prev})

    @app.post("/admin/teachers/{account_id}/admin/remove")
    def teacher_admin_remove(request: Request, account_id: int, user=Depends(ctx.require_owner),
                             form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        if db.scalar(select(ProjectMember.project_id).limit(1)) is not None:
            raise ctx.NotFound()
        acc, _prev = removal_target(db, account_id)
        A.remove_admin(db, acc.email, user.email, settings)
        db.commit()
        return ctx.redirect("/admin/teachers")

    @app.post("/admin/teachers/{account_id}/resend")
    def teachers_resend(request: Request, account_id: int, user=Depends(require_admin),
                        form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        acc = target_account(db, account_id)
        if acc.blocked or acc.status != "invited":
            raise ctx.Denied("forbidden")
        if auth_service.resend_invite(db, acc.id):
            return ctx.redirect("/admin/teachers")
        return teachers_page(request, db, notice={"kind": "mail_failed", "email": acc.email})

    @app.post("/admin/teachers/{account_id}/link")
    def teachers_link(request: Request, account_id: int, user=Depends(require_admin),
                      form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        acc = target_account(db, account_id)
        try:
            url = auth_service.new_link(db, acc.id)
        except (NotEligible, AccountNotFound):
            raise ctx.Denied("forbidden")
        resp = teachers_page(request, db, link={"name": acc.name or acc.email, "url": url})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # =================================================================== Paramètres (+ lists, screen 62)
    def settings_page(request: Request, db: Session, errors: dict | None = None, form: dict | None = None,
                      test_result: dict | None = None, list_errors: dict | None = None,
                      list_values: dict | None = None, status: int = 200, hol: dict | None = None):
        lang, t = lang_t(request)
        recipients = db.scalars(select(NotifyRecipient).order_by(NotifyRecipient.email)).all()
        lists_vm = {}
        for kind in L.KINDS:
            usage = L.usage_counts(db, kind)
            posted = (list_values or {}).get(kind, {})
            rows = []
            for it in L.items(db, kind):
                labels = posted.get(str(it.id)) or {l: (it.labels or {}).get(l, "") or "" for l in L.LANGS}
                rows.append({"id": it.id, "labels": labels, "hidden": bool(it.hidden), "uses": usage.get(it.id, 0)})
            lists_vm[kind] = {"rows": rows, "new": posted.get("new") or {l: "" for l in L.LANGS},
                              "errors": (list_errors or {}).get(kind, {})}
        from . import access
        from .db import ProjectMember
        current_user = getattr(request.state, "user", None)
        owner_account = db.get(Account, current_user.account_id) if current_user is not None else None
        owner_candidates = ownership.eligible_new_owners(db, auth_service)
        candidate_emails = set(db.scalars(select(ProjectMember.email).where(
            (ProjectMember.is_admin.is_(True)) | (ProjectMember.role == "teacher"))).all())
        return render(request, "admin_settings.html", {
            "student_label": qstore.get_setting(db, qstore.STUDENT_LABEL_KEY, settings.student_label),
            "recipients": [{"id": r.id, "email": r.email, "lang": r.lang} for r in recipients],
            "log": mailer.log_rows(db, tz), "smtp_configured": settings.smtp_configured,
            "google_enabled": diary_auth.google_login_enabled(db), "allowed_domain": settings.allowed_domain,
            "mail_sender": settings.mail_from,
            "test_result": test_result, "errors": errors or {}, "form": form or {}, "lists": lists_vm,
            "hol": holidays_vm(request, db, hol or {}),
            "modern_settings": db.scalar(select(ProjectMember.project_id).limit(1)) is not None,
            "domain_roles": ("teacher", "student", "parent", "reader"),
            "global_domains": {role: access.global_domains(db, role) for role in access.ROLES},
            "owner_account": owner_account,
            "owner_candidates": [a for a in owner_candidates if a.email in candidate_emails],
        }, status=status)

    def holidays_vm(request: Request, db: Session, hol: dict) -> dict:
        """Paramètres → Vacances scolaires (series + periods, mockups 114–116, 147–148) and Jours fériés (149).
        ``?serie=`` opens a series (default: first), ``?rename=`` / ``?edit=`` switch a row to its inline form."""
        lang, t = lang_t(request)
        qp = request.query_params
        today = ctx.today()
        series = H.list_series(db)
        ids = {x.id: x for x in series}
        sid = hol.get("serie") or as_id(qp.get("serie"), MAX)
        cur = ids.get(sid) or (series[0] if series else None)
        ph = {code: H.public_holidays(code, *H.school_year(today)) for code in H.PUBLIC_CODES}
        rows = []
        for x in series:
            rows.append({"s": x, "id": x.id, "name": x.name, "n_periods": len(x.periods),
                         "used": H.series_usage(db, x.id)})
        periods = []
        if cur is not None:
            for p in sorted(cur.periods, key=lambda p: (p.start, p.id)):
                periods.append({"p": p, "id": p.id, "name": C.tr(p.name, lang), "names": p.name or {},
                                "start": p.start, "end": p.end,
                                "school_days": H.school_days(p.start, p.end, ph.get(H.LT))})
        lists = [H.public_holiday_list(db, code, today, lang) for code in H.PUBLIC_CODES]
        y0, y1 = H.school_year(today)
        return {"series": rows, "cur": cur, "cur_used": H.series_usage(db, cur.id) if cur else 0,
                "periods": periods, "rename": hol.get("rename", as_id(qp.get("rename"), MAX)),
                "edit": hol.get("edit", as_id(qp.get("edit"), MAX)), "errors": hol.get("errors", {}),
                "values": hol.get("values", {}), "form": hol.get("form"), "ph_lists": lists,
                "year": f"{y0.year}–{y1.year}"}

    @app.get("/admin/settings")
    def settings_view(request: Request, user=Depends(require_admin), db: Session = Depends(get_db)):
        return settings_page(request, db)

    # ---- Vacances scolaires: holiday series and their periods (R6.6, core app/holidays.py)
    def get_series(db: Session, sid: int) -> HolidaySeries:
        x = db.get(HolidaySeries, sid) if 0 < sid <= MAX else None
        if x is None:
            raise ctx.NotFound()
        return x

    def get_period(db: Session, x: HolidaySeries, pid: int) -> HolidayPeriod:
        p = db.get(HolidayPeriod, pid) if 0 < pid <= MAX else None
        if p is None or p.series_id != x.id:
            raise ctx.NotFound()
        return p

    def to_series(sid: int | None, anchor: str = "vac-serie"):
        return ctx.redirect(f"/admin/settings?serie={sid}#{anchor}" if sid else "/admin/settings#vacances")

    @app.post("/admin/settings/holidays")
    def holidays_create(request: Request, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                        db: Session = Depends(get_db)):
        x, errors = H.create_series(db, first(form, "name"))
        if errors:
            db.rollback()
            return settings_page(request, db, status=422, hol={
                "form": "new", "errors": errors, "values": {"name": first(form, "name")}})
        db.commit()
        return to_series(x.id)

    @app.post("/admin/settings/holidays/{sid}/rename")
    def holidays_rename(request: Request, sid: int, user=Depends(require_admin),
                        form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        x = get_series(db, sid)
        errors = H.rename_series(db, x, first(form, "name"))
        if errors:
            db.rollback()
            return settings_page(request, db, status=422, hol={
                "rename": x.id, "form": "rename", "errors": errors, "values": {"name": first(form, "name")}})
        db.commit()
        return to_series(as_id(first(form, "serie"), MAX) or x.id, "vacances")

    @app.post("/admin/settings/holidays/{sid}/delete")
    def holidays_delete(request: Request, sid: int, user=Depends(require_admin),
                        form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        x = get_series(db, sid)
        err = H.delete_series(db, x)
        if err:
            db.rollback()
            return settings_page(request, db, status=422, hol={"form": "delete", "errors": {"series": err}})
        db.commit()
        return ctx.redirect("/admin/settings#vacances")

    @app.post("/admin/settings/holidays/{sid}/periods")
    def holidays_period_add(request: Request, sid: int, user=Depends(require_admin),
                            form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        x = get_series(db, sid)
        values, errors, data = H.validate_period_form(form)
        if errors:
            return settings_page(request, db, status=422, hol={
                "serie": x.id, "form": "add", "errors": errors, "values": values})
        H.add_period(db, x, data)
        db.commit()
        return to_series(x.id)

    @app.post("/admin/settings/holidays/{sid}/periods/{pid}")
    def holidays_period_edit(request: Request, sid: int, pid: int, user=Depends(require_admin),
                             form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        x = get_series(db, sid)
        p = get_period(db, x, pid)
        values, errors, data = H.validate_period_form(form)
        if errors:
            return settings_page(request, db, status=422, hol={
                "serie": x.id, "edit": p.id, "form": "edit", "errors": errors, "values": values})
        H.update_period(db, p, data)
        db.commit()
        return to_series(x.id)

    @app.post("/admin/settings/holidays/{sid}/periods/{pid}/delete")
    def holidays_period_delete(request: Request, sid: int, pid: int, user=Depends(require_admin),
                               form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        x = get_series(db, sid)
        H.delete_period(db, get_period(db, x, pid))
        db.commit()
        return to_series(x.id)

    # =================================================================== Absences (admin tab, R6.6, mockup 155)
    def absences_page(request: Request, db: Session, values: dict | None = None, errors: dict | None = None,
                      status: int = 200):
        lang, t = lang_t(request)
        today = ctx.today()
        from . import access
        pid = as_id(request.query_params.get("project"), MAX)
        project = db.get(Campaign, pid) if pid else None
        user = getattr(request.state, "user", None)
        if project is not None:
            access.require_manage(db, project.id, user.email if user else None)
        rows = []
        accs = {a.email: a for a in db.scalars(select(Account)).all()}
        if project is not None or user is None or access.is_owner(db, user.email):
            absence_rows = H.list_absences(db, project.student_id if project else None)
        else:
            managed = access.managed_project_ids(db, user.email)
            student_ids = set(db.scalars(select(Campaign.student_id).where(
                Campaign.id.in_(managed), Campaign.student_id.is_not(None))).all()) if managed else set()
            absence_rows = list(db.scalars(select(Absence).where(
                Absence.student_id.in_(student_ids)).order_by(Absence.start)).all()) if student_ids else []
        for a in absence_rows:
            ph = H.public_holidays(H.LT, a.start, a.end)
            acc = accs.get(a.created_by)
            by = (author_display(db, acc, ADMIN_VIEW, role=a.created_by_role,
                                 t=t, lang=lang).label if acc is not None
                  else a.created_by)
            rows.append({"a": a, "id": a.id, "start": a.start, "end": a.end, "n": H.school_days(a.start, a.end, ph),
                         "cat": a.category, "by": by,
                         "by_role": a.created_by_role, "at": to_local(a.created_at, tz),
                         "can_delete": H.can_delete_absence(a, "admin")})
        return render(request, "admin5/absences.html", {
            "rows": rows, "values": values or {"start": "", "end": "", "category": H.ABS_CATEGORIES[0]},
            "errors": errors or {}, "cats": H.ABS_CATEGORIES, "project": project,
            "project_id": project.id if project else None}, status=status)

    @app.get("/admin/absences")
    def absences(request: Request, user=Depends(require_admin), db: Session = Depends(get_db)):
        if db.scalar(select(ProjectMember.project_id).limit(1)) is not None:
            pid = as_id(request.query_params.get("project"), MAX)
            if request.query_params.get("project"):
                if pid is None:
                    raise ctx.NotFound()
                from . import access
                access.require_manage(db, pid, user.email)
                return ctx.redirect(f"/admin/campaigns/{pid}/absences")
            return ctx.redirect("/admin/students")
        return absences_page(request, db)

    @app.post("/admin/absences")
    def absences_add(request: Request, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                     db: Session = Depends(get_db)):
        values, errors, data = H.validate_absence_form(form, "admin", ctx.today())
        if errors:
            return absences_page(request, db, values, errors, status=422)
        from . import access
        pid = as_id(request.query_params.get("project"), MAX)
        project = db.get(Campaign, pid) if pid else None
        if project is not None:
            access.require_manage(db, project.id, user.email)
            student_id = project.student_id
        elif not access.is_owner(db, user.email):
            managed = access.managed_project_ids(db, user.email)
            student_ids = {x for x in db.scalars(select(Campaign.student_id).where(
                Campaign.id.in_(managed), Campaign.student_id.is_not(None))).all() if x is not None} \
                if managed else set()
            if len(student_ids) != 1:
                raise ctx.Denied("project_required")
            student_id = next(iter(student_ids))
        elif db.scalar(select(ProjectMember.project_id).limit(1)) is not None:
            # A migrated database is always student-scoped.  In particular,
            # even the owner may not use this legacy endpoint to manufacture
            # an absence with ``student_id = NULL`` via a crafted request.
            raise ctx.Denied("project_required")
        else:
            student_id = None
        H.add_absence(db, data, user.email, "admin", now=ctx.now(),
                      student_id=student_id)
        db.commit()
        return ctx.redirect("/admin/absences")

    @app.post("/admin/absences/{aid}/delete")
    def absences_delete(request: Request, aid: int, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                        db: Session = Depends(get_db)):
        a = db.get(Absence, aid) if 0 < aid <= MAX else None
        from . import access
        if a is None:
            raise ctx.NotFound()
        if a.student_id is not None:
            projects = access.student_project_ids(db, a.student_id)
            if not access.is_owner(db, user.email) and not (projects & access.managed_project_ids(db, user.email)):
                raise ctx.Denied("forbidden")
        H.delete_absence(db, a)
        db.commit()
        return ctx.redirect("/admin/absences")

    @app.post("/admin/settings/label")
    def settings_label(request: Request, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                       db: Session = Depends(get_db)):
        label = " ".join(first(form, "student_label").split())
        if not label:
            err = "error.required"
        elif len(label) > qstore.STUDENT_LABEL_MAX:
            err = "error.too_long"
        else:
            qstore.set_setting(db, qstore.STUDENT_LABEL_KEY, label)
            db.commit()
            return ctx.redirect("/admin/settings")
        return settings_page(request, db, errors={"student_label": err}, form={"student_label": label}, status=422)

    @app.post("/admin/settings/recipients")
    def settings_recipient_add(request: Request, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                               db: Session = Depends(get_db)):
        email, lang = first(form, "email").lower(), first(form, "lang").lower()
        errors: dict[str, str] = {}
        if not email:
            errors["email"] = "error.required"
        elif len(email) > 254 or not EMAIL_RE.match(email):
            errors["email"] = "error.invalid"
        elif db.scalar(select(NotifyRecipient).where(NotifyRecipient.email == email)) is not None:
            errors["email"] = "error.duplicate"
        if lang not in LANG_CODES:
            errors["lang"] = "error.invalid"
        if errors:
            return settings_page(request, db, errors=errors, form={"email": email, "lang": lang}, status=422)
        db.add(NotifyRecipient(email=email, lang=lang))
        db.commit()
        return ctx.redirect("/admin/settings")

    @app.post("/admin/settings/test-mail")
    def settings_test_mail(request: Request, user=Depends(require_admin), form: dict = Depends(ctx.csrf_form),
                           db: Session = Depends(get_db)):
        raw = first(form, "recipient_id")
        rid = as_id(raw, MAX)
        r = db.get(NotifyRecipient, rid) if rid else None
        if r is None:
            return settings_page(request, db, errors={"recipient_id": "error.invalid"}, form={"recipient_id": raw},
                                 status=422)
        email, lang = r.email, r.lang
        ok, err = mailer.deliver(
            db, settings, ctx.send_mail, email, None,
            lambda: mailer.build_test_message(lang, ctx.translations.translator(lang), settings, to=email))
        return settings_page(request, db, form={"recipient_id": raw},
                             test_result={"ok": ok, "message": email if ok else err})

    def list_kind(kind: str) -> str:
        if kind not in L.KINDS:
            raise ctx.NotFound()
        return kind

    def save_posted_list(db: Session, kind: str, form: dict) -> tuple[dict, dict]:
        """Apply the posted list form (renames + new row). Returns (errors, posted values for re-render)."""
        ids = form.get("item_id", [])
        cols = {l: form.get(l, []) for l in L.LANGS}
        rows, posted = [], {}
        for i, iid in enumerate(ids):
            labels = {l: (cols[l][i] if i < len(cols[l]) and isinstance(cols[l][i], str) else "") for l in L.LANGS}
            rows.append({"id": iid, **labels})
            posted[str(iid)] = labels
        new = {l: first(form, f"new_{l}") for l in L.LANGS}
        posted["new"] = new
        return L.save_list(db, kind, rows, new), posted

    @app.post("/admin/settings/lists/{kind}")
    def settings_list_save(request: Request, kind: str, user=Depends(require_admin),
                           form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        kind = list_kind(kind)
        errors, posted = save_posted_list(db, kind, form)
        if errors:
            db.rollback()
            return settings_page(request, db, list_errors={kind: errors}, list_values={kind: posted}, status=422)
        db.commit()
        return ctx.redirect(f"/admin/settings#{kind}-h")

    def list_item(db: Session, kind: str, item_id: int):
        it = L.valid_item(db, kind, item_id, allow_hidden=True)
        if it is None:
            raise ctx.NotFound()
        return it

    @app.post("/admin/settings/lists/{kind}/{item_id}/move")
    def settings_list_move(request: Request, kind: str, item_id: int, user=Depends(require_admin),
                           form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        kind = list_kind(kind)
        it = list_item(db, kind, item_id)
        direction = first(form, "direction")
        if direction not in ("up", "down"):
            return PlainTextResponse("Bad direction", status_code=400)
        if "item_id" in form:   # the button sits in the list form: keep the renames typed meanwhile
            errors, posted = save_posted_list(db, kind, form)
            if errors:
                db.rollback()
                return settings_page(request, db, list_errors={kind: errors}, list_values={kind: posted},
                                     status=422)
        L.move(db, it, direction)
        db.commit()
        return ctx.redirect(f"/admin/settings#{kind}-h")

    @app.post("/admin/settings/lists/{kind}/{item_id}/visibility")
    def settings_list_visibility(request: Request, kind: str, item_id: int, user=Depends(require_admin),
                                 form: dict = Depends(ctx.csrf_form), db: Session = Depends(get_db)):
        kind = list_kind(kind)
        it = list_item(db, kind, item_id)
        if "item_id" in form:
            errors, posted = save_posted_list(db, kind, form)
            if errors:
                db.rollback()
                return settings_page(request, db, list_errors={kind: errors}, list_values={kind: posted},
                                     status=422)
        L.set_hidden(db, it, not it.hidden)
        db.commit()
        return ctx.redirect(f"/admin/settings#{kind}-h")


def _first_field(line: str) -> str:
    return re.split(r"[;,\t]", line.strip(), maxsplit=1)[0].strip()
