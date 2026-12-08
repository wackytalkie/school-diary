"""Round-5 compatibility pieces still served or called: the teacher's "Nouvelle entrée" form
(GET /entries/new → the legacy journal stage form, posted to /fill/{id} which routes_user9 serves), the reader
calendar model (routes_admin9.reader_completion calls ``reader_calendar`` by name), Mon compte preferences and
the shared nav/template globals. Every other user page is served by routes_user9 / routes_trends9."""
from __future__ import annotations

from dataclasses import replace
from datetime import date
import re
from typing import Any

from fastapi import Depends, FastAPI, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import access
from . import campaigns as C
from . import charts as CH
from . import fill as F
from . import lists, nav as NAV, qstore, schedules as S
from . import periods as P
from .anonymity import anon_label, is_anonymous, opaque_key
from .db import Campaign, Entry, Stage, Student
from .i18n import request_lang
from .questions import localize
from .roles import (PARENT, READER, STUDENT, TEACHER, get_prefs, is_respondent,
                    read_campaign_ids, set_prefs)
from .views import to_local
from .webctx import RouteContext

STATUS_RANK = {C.RUNNING: 0, C.SCHEDULED: 1, C.FINISHED: 2, C.CANCELLED: 3, C.DRAFT: 4}
TRUE_VALUES = ("1", "on", "true", "yes")


# --------------------------------------------------------------------------- formatting helpers

def dm(d: date) -> str:
    return d.strftime("%d.%m")


def dmy(d: date) -> str:
    return d.strftime("%d.%m.%Y")


def weekday(t, lang: str, d: date) -> str:
    name = t(f"weekday.{d.weekday()}")
    return name if lang == "en" else name.lower()


def day_dm(t, lang: str, d: date) -> str:
    """"dimanche 17.01" """
    return f"{weekday(t, lang, d)} {dm(d)}"


def day_dmy(t, lang: str, d: date) -> str:
    """"jeudi 14.01.2027" """
    return f"{weekday(t, lang, d)} {dmy(d)}"


def cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def paragraphs(text: str) -> list[str]:
    return [" ".join(p.split()) for p in (text or "").replace("\r\n", "\n").split("\n\n") if p.strip()]


def first(form: dict, name: str) -> str:
    v = (form.get(name) or [""])[0]
    return v if isinstance(v, str) else ""


def parse_int(raw: Any, max_id: int) -> int | None:
    try:
        v = int(str(raw))
    except (TypeError, ValueError):
        return None
    return v if 0 < v <= max_id else None


def parse_day(raw: Any) -> date | None:
    try:
        return date.fromisoformat(str(raw)) if raw else None
    except ValueError:
        return None


# --------------------------------------------------------------------------- stage views (cards / form header)

def page_sub(st: Stage, t, lang: str) -> str:
    """"Suivi 2e trimestre · étape 2 sur 3" (form header)."""
    n = len(st.campaign.stages)
    name = C.campaign_name(st.campaign, lang)
    return t("c5u.kicker_stage", campaign=name, n=st.position, total=n) if n > 1 else name


def period_text(st: Stage, p: P.Period | None, t, lang: str) -> str:
    """"Semaine du lundi 11.01 au dimanche 17.01.2027" / "Jeudi 14.01.2027" / "Du … au …"."""
    if p is None:
        return ""
    if st.periodicity == P.WEEKLY:
        return t("c5u.period_week", start=day_dm(t, lang, p.start), end=day_dmy(t, lang, p.end))
    if st.periodicity == P.DAILY:
        return cap(day_dmy(t, lang, p.start))
    return t("c5u.period_once", start=day_dm(t, lang, p.start), end=day_dmy(t, lang, p.end))


def due_pill(st: Stage, t) -> str:
    return {P.WEEKLY: t("c5u.pill_due_week"), P.DAILY: t("c5u.pill_due_day")}.get(st.periodicity,
                                                                                 t("c5u.pill_due_once"))


# --------------------------------------------------------------------------- register

def register(app: FastAPI, ctx: RouteContext) -> None:
    """Register the teacher / student / reader round-5 routes on ``app``."""
    settings = ctx.settings
    tz = settings.tz
    NotFound, Denied = ctx.NotFound, ctx.Denied

    def lang_t(request: Request):
        return request_lang(request), ctx.t_for(request)

    def render(request: Request, name: str, context: dict | None = None, status: int = 200):
        payload = dict(context or {})
        user = getattr(request.state, "user", None)
        if user is not None and request.url.path == "/reader/charts" and "dyn" in payload:
            model = nav_context(request, user)
            payload["nav7"] = model
            payload["r7_nav_context"] = lambda _request, _user: model
        return ctx.render(request, name, payload, status)

    def nav_context(request: Request, user) -> dict[str, Any]:
        """Shared base/admin navigation model; all counting stays in ``app.nav``."""
        if user is None:
            return {"show_fill": False, "fill_count": None, "zone_split": False,
                    "management_tabs": [], "is_admin": False, "is_reader": False}
        cached = getattr(request.state, "r7_nav_context", None)
        if cached is not None:
            return cached
        with app.state.sessionmaker() as nav_db:
            answer_role = user.answer_role
            reading = user.role == READER or (answer_role == PARENT and bool(read_campaign_ids(nav_db, user.email)))
            raw_project = request.query_params.get("project")
            raw_project = raw_project or request.query_params.get("campaign")
            if not raw_project:
                match = re.match(r"^/admin/projects/(\d+)(?:/|$)", request.url.path)
                raw_project = match.group(1) if match else None
            sid_match = re.search(r"/(?:admin/)?stages/(\d+)(?:/|$)", request.url.path)
            qid_match = re.search(r"/admin/questions/(\d+)(?:/|$)", request.url.path)
            model = NAV.nav_context(nav_db, account=user, role=answer_role, is_admin=user.is_admin,
                                    is_reader=reading,
                                    today=ctx.today(), tz=tz,
                                    project_id=parse_int(raw_project, ctx.max_db_id) if raw_project else None,
                                    sid=parse_int(sid_match.group(1), ctx.max_db_id) if sid_match else None,
                                    qid=parse_int(qid_match.group(1), ctx.max_db_id) if qid_match else None)
            lang = request_lang(request)
            tr = ctx.translations.translator(lang)
            for item in model.get("projects", []):
                item["name"] = C.campaign_name(item["project"], lang)
                role = item.get("role")
                item["role_label"] = tr(f"r7b.role.{role}") if role and role != "owner" else ""
                item["owner_label"] = tr("r7b.role.owner") if item.get("owner") else ""
                if access.can_manage_project(nav_db, item["id"], user.email):
                    item["url"] = f"/admin/projects/{item['id']}"
                elif access.can_read_project(nav_db, item["id"], user.email):
                    item["url"] = f"/reader/entries?project={item['id']}"
                else:
                    item["url"] = f"/fill?project={item['id']}"
            model["multi_project"] = any(not item["project"].is_legacy for item in model.get("projects", []))
            model["manages_any"] = bool(access.managed_project_ids(nav_db, user.email))
            model["can_create"] = bool(model.get("owner") or model["manages_any"])
            request.state.r7_nav_context = model
            return model

    app.state.templates.env.globals["r7_nav_context"] = nav_context

    # Round 7b routes are kept in their own module, while registration remains
    # anchored here so app.main does not need another phase-specific import.
    from . import routes_user7
    routes_user7.register(app, ctx)

    # ---------------------------------------------------------------- helpers: stages / entries

    def own_entries(db: Session, stage_id: int, user_id: int) -> list[Entry]:
        return list(db.scalars(select(Entry).where(Entry.stage_id == stage_id, Entry.user_id == user_id)
                               .order_by(Entry.created_at.desc(), Entry.id.desc())).all())

    def home_url(user) -> str:
        return {STUDENT: "/student", PARENT: "/parent"}.get(user.role, "/entries")

    def stage_answers(db: Session, entries: list[Entry], lang: str, t) -> list[dict]:
        qs = qstore.load_all(db)
        from .questions import answers_display
        out = []
        for e in entries:
            created = to_local(e.created_at, tz)
            out.append({"entry": e, "when": f"{cap(day_dm(t, lang, created.date()))} · {created.strftime('%H:%M')}",
                        "editable": F.can_edit(db, e, e.user_id, e.user.email, get_role_of(db, e), ctx.today()),
                        "answers": answers_display(qs, e.answers or {}, lang, t)})
        return out

    def get_role_of(db: Session, e: Entry) -> str:
        from .roles import respondent_role
        return respondent_role(db, e.user.email, settings)   # a parent-admin edits as parent (sheet 33)

    def profile_anon_label(db: Session, user, lang: str, t) -> str | None:
        """Generic profile label; an entry's own subject supplies the subject-specific label."""
        if not is_anonymous(db, user.email, user.role):
            return None
        return anon_label(t, None, lang)

    def date_bounds(questions: list[dict], today: date) -> dict[str, dict]:
        from datetime import timedelta
        out = {}
        for q in questions:
            if q["type"] == "date":
                n = q.get("max_days_back")
                n = 14 if n is None else n
                out[q["id"]] = {"min": today - timedelta(days=n), "max": today, "n": n}
        return out

    def form_context(request: Request, db: Session, user, st: Stage, sd: C.StageDates, mode: str,
                     values: dict, errors: dict, entry: Entry | None = None,
                     ps: F.PeriodState | None = None) -> dict[str, Any]:
        lang, t = lang_t(request)
        today = ctx.today()
        raw_qs = F.form_questions(db, st.id, entry.answers if entry is not None else None, role=user.role)
        qs = localize(raw_qs, lang)
        is_free = st.periodicity == P.FREE
        p = None
        if entry is not None:
            p = F.entry_period(entry)[1]
        elif ps is not None:
            p = ps.period
        return {
            "stage": st, "sd": sd, "mode": mode, "questions": qs, "values": values, "errors": errors,
            "entry": entry, "entry_id": entry.id if entry is not None else None,
            "title": C.tr(st.name, lang), "sub": page_sub(st, t, lang), "is_free": is_free,
            "campaign_name": C.campaign_name(st.campaign, lang),
            "instruction": paragraphs(C.tr(st.instruction, lang)),
            "period_text": period_text(st, p, t, lang),
            "pill": (due_pill(st, t) if mode == "new" else t("c5u.pill_filled")),
            "pill_cls": "due" if mode == "new" else "done",
            "profile_anon": profile_anon_label(db, user, lang, t),
            "date_bounds": date_bounds(raw_qs, today),
            "subject_prefilled": False,
            "action": f"/entries/{entry.id}" if entry is not None else f"/fill/{st.id}",
            "cancel": home_url(user) if mode == "edit" else "/fill",
            "nav_active": "fill" if mode != "edit" else "entries",
            "student": user.role == STUDENT, "parent_view": user.role == PARENT,
        }



    @app.get("/entries/new")
    def teacher_new(request: Request, user=Depends(ctx.require_teacher), db: Session = Depends(ctx.get_db)):
        """Tab "Nouvelle entrée" (assumption 16): the Journal de suivi form (posts to /fill/{legacy id})."""
        st = C.legacy_stage(db)
        if st is None:
            raise NotFound()
        return fill_view(request, db, user, st)


    def parent_reads(user) -> bool:
        """base.html: a parent sees the reader tabs only when campaigns are granted to her (R6.3)."""
        if user is None or getattr(user, "role", None) != PARENT:
            return False
        with app.state.sessionmaker() as db:
            return bool(read_campaign_ids(db, user.email))

    app.state.templates.env.globals["c6u_parent_reads"] = parent_reads


    # ---------------------------------------------------------------- stage form (/fill/{sid})

    def fill_view(request: Request, db: Session, user, st: Stage):
        member = access.membership(db, st.campaign_id, user.email)
        if member is None and not access.current_stage_respondent(db, st, user.email):
            raise NotFound()
        if member is not None and member.role != user.role:
            user = replace(user, role=member.role)
        lang, t = lang_t(request)
        today = ctx.today()
        respondent = is_respondent(db, st.id, user.email)
        mine = own_entries(db, st.id, user.id)
        if not respondent and not mine:
            raise NotFound()
        sd = C.stage_dates(st)
        if st.periodicity == S.CUSTOM:
            observed_on = parse_day(request.query_params.get("day"))
            subject_id = parse_int(request.query_params.get("subject_id"), ctx.max_db_id) \
                if request.query_params.get("subject_id") else None
            return custom_fill_view(request, db, user, st, sd, observed_on, subject_id)
        ps = F.period_state(db, sd, user.id, today, tz)
        state = ps.state if respondent else F.CLOSED
        if state in (F.DUE, F.FREE_STATE) and F.can_fill(db, sd, user.email, user.role, today):
            values = F.new_form_values(db, st.id, user.email, user.role, today)
            return render(request, "user5/fill.html",
                          form_context(request, db, user, st, sd, "new", values, {}, ps=ps))
        base = form_context(request, db, user, st, sd, "view", {}, {}, ps=ps)
        base["view_state"] = state
        student = user.role == STUDENT
        if state == F.FILLED:
            e = ps.entry
            created = to_local(e.created_at, tz)
            when = t("c5u.when", day=day_dm(t, lang, created.date()), time=created.strftime("%H:%M"))
            if student:
                parts = [t("c5u.st_filled", when=when),
                         t("c5u.st_filled_edit_today") if ps.edit_until == today
                         else t("c5u.st_filled_edit", date=day_dm(t, lang, ps.edit_until))]
                if ps.next_start:
                    parts.append(t("c5u.st_filled_next", date=day_dm(t, lang, ps.next_start)))
            else:
                key = {P.WEEKLY: "c5u.filled_week", P.DAILY: "c5u.filled_day"}.get(st.periodicity, "c5u.filled_once")
                parts = [t(key, when=when), t("c5u.filled_edit", date=day_dm(t, lang, ps.edit_until))]
                if ps.next_start:
                    nk = "c5u.filled_next_week" if st.periodicity == P.WEEKLY else "c5u.filled_next_day"
                    parts.append(t(nk, date=day_dm(t, lang, ps.next_start)))
            base.update({"alert_title": parts[0], "alert_rest": " ".join(parts[1:]),
                         "answers": stage_answers(db, [e], lang, t), "editable": True,
                         "pill": t("c5u.pill_filled"), "pill_cls": "done"})
        elif state == F.WAIT:
            base.update({"note": (t("c5u.st_wait_text") if student else t("c5u.wait_text")).format(
                date=day_dm(t, lang, ps.next_start)) if ps.next_start else "",
                "pill": t("c5u.st_pill_wait") if student else t("c5u.pill_wait"), "pill_cls": "free",
                "period_text": ""})
        elif state == F.UPCOMING:
            base.update({"note": (t("c5u.st_upcoming_text") if student else t("c5u.upcoming_text")).format(
                date=dmy(sd.start)), "pill": t("c5u.pill_upcoming", date=dmy(sd.start)), "pill_cls": "free",
                "period_text": ""})
        else:  # closed (or no longer a respondent)
            base.update({"note": (t("c5u.st_closed_text") if student else t("c5u.closed_text")) if mine
                         else (t("c5u.st_closed_none") if student else t("c5u.closed_none")),
                         "answers": stage_answers(db, mine, lang, t), "editable": False,
                         "pill": t("c5u.pill_closed"), "pill_cls": "free",
                         "period_text": (f"{dmy(sd.start)} → {dmy(sd.end)}" if sd.end else "")})
            if st.campaign.status == C.CANCELLED:     # R6.5: no filling, answers kept
                cday = C.cancelled_on(st.campaign, tz)
                base.update({"note": t("c6u.st_cancelled_text" if student else "c6u.cancelled_text",
                                       date=dmy(cday) if cday else ""),
                             "pill": t("c6u.pill_cancelled")})
        return render(request, "user5/fill.html", base)

    def custom_expected(db: Session, user, st: Stage, observed_on: date | None,
                        subject_id: int | None):
        if observed_on is None or (user.role == TEACHER and subject_id is None):
            return None
        if user.role != TEACHER:
            subject_id = None
        return next((x for x in S.open_days(db, st, user.email, ctx.today(), subject_id)
                     if x.day == observed_on), None)

    def custom_fill_view(request: Request, db: Session, user, st: Stage, sd: C.StageDates,
                         observed_on: date | None, subject_id: int | None,
                         values: dict | None = None, errors: dict | None = None, status: int = 200):
        expected = custom_expected(db, user, st, observed_on, subject_id)
        if expected is None:
            if observed_on is None:
                return ctx.redirect("/fill")
            raise Denied("forbidden")
        lang, t = lang_t(request)
        qs = F.form_questions(db, st.id, role=user.role)
        vals = F.new_form_values(db, st.id, user.email, user.role, ctx.today()) if values is None else values
        for q in qs:
            if q["type"] == "date" and values is None:
                vals[q["id"]] = expected.day.isoformat()
            elif q["type"] == "subject" and values is None and expected.subject_id is not None:
                vals[q["id"]] = expected.subject_id
        c = form_context(request, db, user, st, sd, "new", vals, errors or {})
        subject = lists.valid_item(db, lists.SUBJECT, expected.subject_id, allow_hidden=True) \
            if expected.subject_id else None
        ordered = C.ordered_stages(st.campaign)
        position = next((i for i, stage in enumerate(ordered, 1) if stage.id == st.id), st.position)
        late = expected.day < ctx.today()
        if late:
            custom_pill = t("r7.fill.state_late")
            custom_period = t("r7c.user.catch_up_until", date=day_dm(t, lang, expected.possible_until))
        elif expected.version.time_mode == "exact":
            custom_pill = t("r7.fill.state_today")
            custom_period = t("r7.fill.from_time", time=S.sending_time(expected.version).strftime("%H:%M"))
        else:
            custom_pill = t("r7.fill.state_today")
            custom_period = t(f"r7.fill.time_{expected.version.time_mode}")
        c.update({"custom": True, "custom_day": expected.day, "custom_day_text": cap(day_dm(t, lang, expected.day)),
                  "custom_sub": t("r7c.user.form_sub", project=C.campaign_name(st.campaign, lang),
                                  position=position, total=len(ordered)),
                  "custom_subject_id": expected.subject_id,
                  "custom_subject": lists.label(subject, lang) if subject is not None else "",
                  "pill": custom_pill, "pill_cls": "warn" if late else "due",
                  "period_text": custom_period, "cancel": "/fill", "nav_active": "fill"})
        return render(request, "user5/fill.html", c, status=status)


    # ---------------------------------------------------------------- edit own entry (screen 37)


    # ---------------------------------------------------------------- Mon compte: Préférences (screen 61)
    def account_prefs(user, lang: str) -> dict[str, Any] | None:
        """Data of the Préférences card (``auth/_account_extra.html``); teachers only."""
        if user is None or getattr(user, "role", None) != TEACHER:
            return None
        t = ctx.translations.translator(lang)
        with request_free_session() as db:
            prefs = get_prefs(db, user.email)
            subjects = [lists.label(it, lang) for it in S.teacher_subjects(db, user.email)]
            return {"subjects": subjects, "anonymous": bool(prefs.anonymous_default),
                    "label": anon_label(t, None, lang)}

    def request_free_session():
        return app.state.sessionmaker()

    app.state.templates.env.globals["c5u_account_prefs"] = account_prefs

    @app.post("/account/preferences")
    def account_prefs_save(request: Request, user=Depends(ctx.require_teacher), form: dict = Depends(ctx.csrf_form),
                           db: Session = Depends(ctx.get_db)):
        set_prefs(db, user.email, None, first(form, "anonymous_default") in TRUE_VALUES)
        db.commit()
        return ctx.redirect("/auth/account?prefs=saved")

    # ---------------------------------------------------------------- reader (screens 40–47, 64, 82–85)
    def reader_campaigns(db: Session, user) -> list[Campaign]:
        ids = read_campaign_ids(db, user.email)        # readers and parents: granted, not draft (R6.3)
        if not ids and user.role == PARENT:
            raise Denied("forbidden")                   # a parent has reader tabs only for granted campaigns
        cs = list(db.scalars(select(Campaign).where(Campaign.id.in_(ids))).all()) if ids else []
        cs.sort(key=lambda c: (STATUS_RANK.get(c.status, 9), bool(c.is_legacy), c.start_date or date.max, c.id))
        return cs

    def has_project_reader_scope(db: Session, campaigns: list[Campaign]) -> bool:
        """Whether these are R7b projects rather than legacy campaigns."""
        return any(access.project_has_members(db, campaign.id) for campaign in campaigns)

    def pick_campaign(db: Session, user, raw) -> tuple[Campaign | None, list[Campaign]]:
        cs = reader_campaigns(db, user)
        if raw not in (None, ""):
            cid = parse_int(raw, ctx.max_db_id)
            c = next((c for c in cs if c.id == cid), None)
            if c is None:
                if cid and db.get(Campaign, cid) is not None and access.project_has_members(db, cid):
                    raise Denied("forbidden")
                raise NotFound()
            return c, [c] if access.project_has_members(db, c.id) else cs
        return (cs[0] if cs else None), cs

    def camp_meta(c: Campaign, t, lang: str) -> dict[str, Any]:
        end = C.campaign_end(c)
        dates = (t("c5u.r_since", date=dmy(c.start_date)) if end is None or c.is_legacy
                 else f"{dmy(c.start_date)} → {dmy(end)}")
        return {"id": c.id, "name": C.campaign_name(c, lang), "status": c.status, "dates": dates,
                "nstages": t("r7c.user.questionnaires", n=len(c.stages))}

    def reader_ctx(request: Request, cs: list[Campaign], c: Campaign | None, lang: str, tab: str) -> dict:
        out = {"campaigns": [(x.id, C.campaign_name(x, lang)) for x in cs], "nav_active": tab,
               "reader_campaign": c.id if c is not None else None, "parent_meta": "",
               "scoped_project": bool(c is not None and request.query_params.get("project"))}
        user = getattr(request.state, "user", None)
        if user is not None and user.role == PARENT and cs and not out["scoped_project"]:
            t = ctx.t_for(request)
            names = ", ".join(C.campaign_name(x, lang) for x in cs)
            out["parent_meta"] = t("c6u.r_parent_meta_one" if len(cs) == 1 else "c6u.r_parent_meta_many",
                                   names=names)
        return out



    def default_stage(db: Session, c: Campaign, today: date) -> C.StageDates | None:
        sch = C.live_schedule(db, c)
        if not sch:
            return None
        cur = next((sd for sd in sch if sd.state(today) == C.CURRENT), None)
        if cur is not None:
            return cur
        started = [sd for sd in sch if sd.start <= today]
        return started[-1] if started else sch[0]

    def add_timeline_subjects(db: Session, c: Campaign, timeline: dict, t, lang: str) -> None:
        """Use a project teacher's sole subject in anonymous reader rows."""
        anonymous = []
        seen = set()
        for stage in C.ordered_stages(c):
            for respondent in stage.respondents:
                email = respondent.email
                if email in seen or access.role_for(db, c.id, email) != TEACHER or not is_anonymous(db, email, TEACHER):
                    continue
                seen.add(email)
                subjects = access.teacher_subjects(db, c.id, email)
                label = anon_label(t, subjects[0], lang) if len(subjects) == 1 else anon_label(t, None, lang)
                anonymous.append((opaque_key(email), label))
        labels = iter(label for _, label in sorted(anonymous))
        student = db.get(Student, c.student_id) if c.student_id else None
        for row in timeline.get("rows", []):
            if row.get("kind") == "anon":
                row["name"] = next(labels, row["name"])
            elif row.get("kind") == "student" and student is not None:
                row["name"] = student.label

    @app.get("/reader/calendar")
    def reader_calendar(request: Request, user=Depends(ctx.require_reading), db: Session = Depends(ctx.get_db)):
        lang, t = lang_t(request)
        today = ctx.today()
        if not (request.query_params.get("project") or request.query_params.get("campaign")):
            campaigns = reader_campaigns(db, user)
            if has_project_reader_scope(db, campaigns):
                return ctx.redirect("/projects")
        c, cs = pick_campaign(db, user, request.query_params.get("project") or
                              request.query_params.get("campaign"))
        out = reader_ctx(request, cs, c, lang, "calendar")
        if c is None:
            return render(request, "user5/reader_calendar.html", {**out, "c": None})
        tl = CH.campaign_timeline(db, c, today, tz, user.role, t, lang)
        add_timeline_subjects(db, c, tl, t, lang)
        if any(len(r["name"]) > 22 for r in tl.get("rows", [])):  # long anonymous labels (mockup 64: wider label column)
            tl = CH.campaign_timeline(db, c, today, tz, user.role, t, lang, label_w=206)
            add_timeline_subjects(db, c, tl, t, lang)
        # mobile: long anonymous labels ("Enseignant(e) · Mathématiques") get the wide label column too
        tl_m = CH.campaign_timeline(db, c, today, tz, user.role, t, lang, width=760,
                                    label_w=206 if any(len(r["name"]) > 16 for r in tl.get("rows", [])) else 128)
        add_timeline_subjects(db, c, tl_m, t, lang)
        sch = C.live_schedule(db, c)
        raw = request.query_params.get("stage")
        sd = None
        if raw:
            sidv = parse_int(raw, ctx.max_db_id)
            sd = next((x for x in sch if x.stage.id == sidv), None)
            if sd is None:
                raise NotFound()
        sd = sd or default_stage(db, c, today)
        window_start = parse_day(request.query_params.get("window"))
        ft = F.fill_grid(db, sd, today, tz, user.role, t, lang, settings,
                         window_start=window_start) if sd is not None else None
        student = db.get(Student, c.student_id) if c.student_id else None
        if ft and student is not None:
            for row in ft["rows"]:
                if row.get("kind") == "student":
                    row["name"] = student.label
        if ft and ft.get("custom"):
            for row in ft["rows"]:
                row["subject_label"] = lists.label(row["subject"], lang) if row.get("subject") else ""
            for window in ft["windows"]:
                window["label"] = f"{dm(window['start'])}–{dm(window['end'])}"
        for item in tl.get("mobile_stages", []):
            item["dates"] = f"{dm(item['start'])}–{dm(item['end']) if item['end'] else '…'}"
            stage = db.get(Stage, item["id"])
            item["periodicity"] = stage.periodicity if stage is not None else P.ONCE
        for item in tl.get("mobile_offdays", []):
            item["dates"] = f"{dm(item['start'])}–{dm(item['end'])}"
        choices = [(x.stage.id, f"{C.stage_title(x.stage, lang)} · {t('per.' + x.stage.periodicity).lower()}")
                   for x in sch]
        return render(request, "user5/reader_calendar.html", {
            **out, "c": c, "cm": camp_meta(c, t, lang), "tl": tl, "tl_m": tl_m, "ft": ft, "stage_choices": choices,
            "stage_title": C.stage_title(sd.stage, lang) if sd else ""})
