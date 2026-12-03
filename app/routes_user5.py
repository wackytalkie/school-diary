"""Round-5 teacher / student / reader pages (UI agent C): home with stage cards, stage form (/fill/{stage_id}),
student home, reader Entrées / Calendrier / Dynamique, Mon compte preferences, privacy additions.

Wiring: ``register(app, ctx)`` is called once by ``app.main.create_app`` BEFORE the core routes (a route with the
same method + path replaces the core one); ``ctx`` is an ``app.webctx.RouteContext``. Route plan and service API:
docs/round5/CORE_API.md. Templates: ``app/templates/user5/*``; strings: i18n keys ``c5u.*``.

Access rules (app/roles.py matrix): teachers and the student see only stages they answer and only their own
entries; readers see only granted, non-draft campaigns (404 otherwise) and never real names of anonymous
entries; nobody but the admin reaches /admin (core dependencies).
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
import re
from typing import Any

from fastapi import BackgroundTasks, Depends, FastAPI, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import access
from . import campaigns as C
from . import charts as CH
from . import charts7 as D
from . import fill as F
from . import lists, mailer, nav as NAV, qstore, scheduler, schedules as S
from . import periods as P
from .anonymity import anon_label, is_anonymous, opaque_key
from .db import Campaign, Entry, Stage, StageRespondent, Student
from .entryviews import EntryFilters, author_options, group_by_author, group_by_day, list_entries
from .i18n import request_lang
from .questions import answers_to_form_values, localize, validate_answers
from .roles import (PARENT, READER, RESPONDENT_ROLES, STUDENT, TEACHER, get_prefs, is_respondent, norm,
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


def first_paragraph(text: str) -> str:
    for part in (text or "").replace("\r\n", "\n").split("\n\n"):
        if part.strip():
            return " ".join(part.split())
    return ""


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

def kicker(st: Stage, sd: C.StageDates, t, lang: str) -> str:
    if sd.end is None:
        return t("c5u.kicker_open")
    n = len(st.campaign.stages)
    name = C.campaign_name(st.campaign, lang)
    return t("c5u.kicker_stage", campaign=name, n=st.position, total=n) if n > 1 else name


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


SECONDS_PER_QUESTION = 20
THANKS_DAYS = 30            # final thanks stay on the home page this many days after the campaign end


def fill_minutes(n_questions: int) -> int:
    """Estimated filling time shown on the student's button: ceil(n × 20 s / 60), at least 1 minute."""
    return max(1, -(-n_questions * SECONDS_PER_QUESTION // 60))


def card_view(ps: F.PeriodState, role: str, t, lang: str, today: date, any_due: bool,
              n_questions: int = 0, opt_title: str = "") -> dict[str, Any]:
    """One home card (screens 34–39 teacher, 72 student)."""
    st, sd = ps.stage, ps.dates
    student = role == STUDENT
    lang_ins = C.tr(st.instruction, lang)
    v: dict[str, Any] = {"id": st.id, "kicker": kicker(st, sd, t, lang) if not student else C.campaign_name(st.campaign, lang),
                         "title": C.tr(st.name, lang), "excerpt": first_paragraph(lang_ins), "state": ps.state,
                         "is_due": ps.state == F.DUE, "href": f"/fill/{st.id}", "pill_icon": None, "week": None}
    if ps.state == F.DUE:
        p = ps.period
        v["pill_cls"], v["pill"], v["pill_icon"] = "due", due_pill(st, t), "alert"
        if st.periodicity == S.CUSTOM:
            v["due"] = t("r7c.user.custom_due")
        elif st.periodicity == P.WEEKLY:
            v["due"] = t("c5u.due_week", start=dm(p.start), end=dm(p.end), deadline=day_dm(t, lang, p.end))
        elif st.periodicity == P.DAILY:
            v["due"] = t("c5u.due_day", day=day_dm(t, lang, p.start))
        else:
            v["due"] = t("c5u.due_once", deadline=day_dmy(t, lang, p.end))
        v["btn"] = {"label": t("c5u.st_fill", n=fill_minutes(n_questions)) if student else t("c5u.fill"), "cls": "primary", "icon": "edit"}
        if ps.optional:  # R6.6: holiday / public holiday / absence → optional, "Remplir quand même"
            kind = ps.optional
            v["is_due"] = False
            v["pill_cls"] = "off absent" if kind == "absent" else "off"
            v["pill"], v["pill_icon"] = t("c6u.opt_pill", title=opt_title), None
            why = t(("c6u.st_opt_" if student else "c6u.opt_") + {"vac": "vac", "ferie": "ferie"}.get(kind, "absent"))
            v["due"] = f"{why} {v['due']}"
            v["btn"] = {"label": t("c6u.fill_anyway"), "cls": "secondary", "icon": "edit"}
    elif ps.state == F.FILLED:
        v["pill_cls"] = "done"
        v["pill"] = (t("c5u.pill_filled_next", date=day_dm(t, lang, ps.next_start)) if ps.next_start
                     else t("c5u.pill_filled"))
        if student:
            v["due"] = (t("c5u.st_editable_today") if ps.edit_until == today
                        else t("c5u.st_editable_until", date=day_dm(t, lang, ps.edit_until)))
        else:
            v["due"] = t("c5u.editable_until", date=day_dm(t, lang, ps.edit_until))
        v["btn"] = {"label": t("c5u.see_answers"), "cls": "secondary", "icon": "eye"}
    elif ps.state == F.WAIT:
        v["pill_cls"] = "free"
        v["pill"] = t("c5u.st_pill_wait") if student else t("c5u.pill_wait")
        v["due"] = ((t("c5u.st_next_from") if student else t("c5u.next_from")).format(
            date=day_dm(t, lang, ps.next_start)) if ps.next_start else "")
        v["btn"] = None
    else:  # free
        v["pill_cls"], v["pill"] = "free", t("c5u.pill_free")
        v["due"] = (t("c5u.last_entry", date=dmy(ps.last_entry_day)) if ps.last_entry_day
                    else t("c5u.no_entry_yet"))
        v["btn"] = {"label": t("entries.new"), "cls": "secondary" if any_due else "primary", "icon": "plus"}
    return v


def closed_label(st: Stage | None, t) -> str:
    if st is not None and st.campaign is not None and st.campaign.status == C.CANCELLED:
        return t("c6u.closed_cancelled")
    if st is not None and st.periodicity == P.WEEKLY:
        return t("c5u.closed_week")
    if st is not None and st.periodicity == P.DAILY:
        return t("c5u.closed_day")
    return t("c5u.closed_stage")


def plural_unit(t, lang: str, unit: str, n: int) -> str:
    from baltcore_auth.mail import plural_form
    form = plural_form(lang, n)
    if lang != "lt" and form == "few":  # pragma: no cover - only lt has "few"
        form = "many"
    return t(f"unit.{unit}_{form}", n=n)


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
                match = re.match(r"^/admin/campaigns/(\d+)(?:/|$)", request.url.path)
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
                    item["url"] = f"/admin/campaigns/{item['id']}"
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
    def get_stage(db: Session, sid: int) -> Stage:
        st = db.get(Stage, sid) if 0 < sid <= ctx.max_db_id else None
        if st is None or st.campaign is None or st.campaign.status == C.DRAFT:
            raise NotFound()
        return st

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

    def submitted(questions: list[dict], form: dict[str, list]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        types = {q["id"]: q["type"] for q in questions}
        for k, v in form.items():
            if types.get(k) == "checks":
                out[k] = [x for x in v if isinstance(x, str)]
            elif v and isinstance(v[0], str):
                out[k] = v[0]
        return out

    def daily_badge(v, lang: str) -> None:
        """Daily stages: the day is already the day header — badge = stage name only (mockup 82)."""
        st = v.entry.stage
        if st is not None and st.periodicity == P.DAILY:
            v.badge = C.tr(st.name, lang)

    # ---------------------------------------------------------------- teacher home (screens 34–39)
    @app.get("/entries")
    def teacher_home(request: Request, user=Depends(ctx.require_respondent), db: Session = Depends(ctx.get_db)):
        # The legacy student/parent dashboards stay separate.  R7b project
        # respondents, however, all share the cross-project entry history.
        memberships = access.memberships(db, user.email)
        has_legacy_stage = db.scalar(select(StageRespondent.stage_id).where(
            StageRespondent.email == user.email).limit(1)) is not None
        if user.role != TEACHER and not memberships:
            raise Denied("forbidden")
        if not memberships and not has_legacy_stage:
            return ctx.redirect("/projects")
        c = home_context(request, db, user)
        c.update({"history_only": True, "nav_active": "entries"})
        return render(request, "user5/home.html", c)

    def home_context(request: Request, db: Session, user) -> dict[str, Any]:
        lang, t = lang_t(request)
        today = ctx.today()
        raw_project = request.query_params.get("project")
        project_id = parse_int(raw_project, ctx.max_db_id) if raw_project else None
        if project_id is not None and not access.can_see_project(db, project_id, user.email):
            raise Denied("forbidden")
        h = F.home(db, user.email, user.id, user.role, today, tz)
        any_due = any(ps.state == F.DUE and not ps.optional for ps in h["active"])
        cards = [card_view(ps, user.role, t, lang, today, any_due,
                           len(F.form_questions(db, ps.stage.id, role=user.role)), opt_title(db, ps, user, t, lang))
                 for ps in h["active"]]
        thanks = []
        for f in sorted(h["finished"], key=lambda f: f["end"] or date.min, reverse=True):
            end = f["end"]
            text = paragraphs(C.tr(f["campaign"].final_thanks, lang))
            if end is None or not text or (today - end).days > THANKS_DAYS:
                continue
            thanks.append({"name": C.campaign_name(f["campaign"], lang), "end": dmy(end), "text": text})
        if h["week_stage"] is not None:
            for cv in cards:
                if cv["id"] == h["week_stage"].id:
                    cv["week"] = week_strip(h["week"], t, lang)
        past = []
        for r in h["past"]:
            st = r["stage"]
            cname = C.campaign_name(st.campaign, lang)
            n_own = len(own_entries(db, st.id, user.id))
            if st.periodicity == P.ONCE:
                sub = (t("c5u.past_filled_on", campaign=cname, date=dmy(r["first_saved"].date()))
                       if r["first_saved"] else t("c5u.past_not_filled", campaign=cname))
                ok = r["first_saved"] is not None
            elif st.periodicity == P.FREE:
                sub = t("c5u.past_entries", campaign=cname, entries=plural_unit(t, lang, "entry", n_own))
                ok = n_own > 0
            else:
                sub = t("c5u.past_count", campaign=cname, done=r["filled"], total=r["total"])
                ok = r["total"] > 0 and r["filled"] == r["total"]
            past.append({"id": st.id, "title": C.stage_title(st, lang), "sub": sub, "ok": ok, "viewable": n_own > 0})
        views = list_entries(db, user, EntryFilters(campaign_id=project_id), lang, t, tz, settings, today=today)
        for v in views:
            daily_badge(v, lang)
        days = group_by_day(views)
        project_options = []
        for member in access.memberships(db, user.email):
            project = db.get(Campaign, member.project_id)
            if project is not None:
                project_options.append((project.id, C.campaign_name(project, lang)))
        return {"cards": cards, "past": past, "thanks": thanks, "days": days, "today_text": day_dmy(t, lang, today),
                "closed_label": lambda v: closed_label(v.entry.stage, t), "nav_active": "home",
                "home": h, "week_note": week_note(h["week"], t) if h["week_stage"] is not None else None,
                "project_options": project_options, "selected_project": project_id}

    def opt_title(db: Session, ps: F.PeriodState, user, t, lang: str) -> str:
        """Card label of an optional period; the absence category is never shown on cards (mockups 87, 158, 160)."""
        if not ps.optional or ps.state != F.DUE:
            return ""
        if ps.optional == "absent":
            return t("off.absent_short") if user.role == STUDENT else t("off.absent")
        return F.off_title(db, ps, t, lang, False)

    def week_strip(week: list[dict], t, lang: str) -> list[dict]:
        key = {"done": "c5u.st_ws_done", "today": "c5u.st_ws_today", "missed": "c5u.st_ws_missed",
               "up": "c5u.st_ws_up", "none": "c5u.st_ws_none", "todo": "c5u.st_ws_today",
               "off": "c6u.ws_off", "off-today": "c6u.ws_off", "abs": "c6u.ws_abs", "abs-today": "c6u.ws_abs"}
        out = []
        for d in week:
            label = t(f"weekday.{d['day'].weekday()}")[:1].upper()
            out.append({"d": label, "st": d["state"], "t": t(key.get(d["state"], "c5u.st_ws_none"),
                                                             day=day_dm(t, lang, d["day"]))})
        return out

    def week_note(week: list[dict], t) -> str:
        counted = [d for d in week if d["state"] in ("done", "missed") or (d["state"] == "today")]
        done = sum(1 for d in week if d["state"] == "done")
        n = len(counted)
        if not n:
            return ""
        key = "c5u.st_week_note_one" if done <= 1 else "c5u.st_week_note_many"
        text = t(key, done=done, n=n)
        if any(d["state"] in ("today",) or (d["state"] == "done" and d["day"] == ctx.today()) for d in week):
            text += " " + t("c5u.st_week_edit")
        return text

    @app.get("/entries/new")
    def teacher_new(request: Request, user=Depends(ctx.require_teacher), db: Session = Depends(ctx.get_db)):
        """Tab "Nouvelle entrée" (assumption 16): the Journal de suivi form (posts to /fill/{legacy id})."""
        st = C.legacy_stage(db)
        if st is None:
            raise NotFound()
        return fill_view(request, db, user, st)

    # ---------------------------------------------------------------- student home (screens 71–76)
    @app.get("/student")
    def student_home(request: Request, user=Depends(ctx.require_student), db: Session = Depends(ctx.get_db)):
        lang, t = lang_t(request)
        c = home_context(request, db, user)
        first_name = (user.name or "").split()[0] if (user.name or "").strip() else ""
        n = len(c["cards"])
        intro = t("c5u.st_intro_none") if n == 0 else t("c5u.st_intro_one") if n == 1 else t("c5u.st_intro_many")
        c.update({"hello": t("c5u.st_hello", name=first_name) if first_name else t("c5u.st_hello_noname"),
                  "intro": intro, "nav_active": "student"})
        return render(request, "user5/student_home.html", c)

    # ---------------------------------------------------------------- parent (R6.3, mockups 87–91, 95–96)
    def student_first(db: Session, t) -> str:
        """First word of the student label ("Alex Martin · 4ème" → "Alex"), for texts shown after login."""
        label = qstore.get_setting(db, qstore.STUDENT_LABEL_KEY, settings.student_label) or ""
        word = label.split()[0].rstrip(",.·") if label.strip() else ""
        return word or t("c6u.the_student")

    def granted_names(db: Session, user, lang: str) -> list[str]:
        ids = read_campaign_ids(db, user.email)
        cs = list(db.scalars(select(Campaign).where(Campaign.id.in_(ids))).all()) if ids else []
        cs.sort(key=lambda c: (STATUS_RANK.get(c.status, 9), bool(c.is_legacy), c.start_date or date.max, c.id))
        return [C.campaign_name(c, lang) for c in cs]

    @app.get("/parent")
    def parent_home(request: Request, user=Depends(ctx.require_parent), db: Session = Depends(ctx.get_db)):
        lang, t = lang_t(request)
        c = home_context(request, db, user)
        first_name = (user.name or "").split()[0] if (user.name or "").strip() else ""
        if user.is_admin:   # sheet 33 (169): administrator "Aussi parent", inside the admin layout
            intro = t("c6u.p_intro_admin", name=user.name or user.email, student=student_first(db, t))
            names = []
        else:
            intro = t("c6u.p_intro", student=student_first(db, t))
            names = granted_names(db, user, lang)
        if names:
            intro += " " + t("c6u.p_granted_one" if len(names) == 1 else "c6u.p_granted_many",
                             names=quoted(t, names))
        c.update({"hello": t("c6u.p_hello", name=first_name) if first_name else t("c6u.p_hello_noname"),
                  "intro": intro, "nav_active": "parent"})
        c["parent"] = True
        return render(request, "user5/home.html", c)

    def absences_context(request: Request, db: Session, user, values=None, errors=None,
                         project_id: int | None = None) -> dict[str, Any]:
        from baltcore_auth import Account
        from . import holidays as H
        lang, t = lang_t(request)
        today = ctx.today()
        from .db import Campaign
        raw_pid = request.query_params.get("project") or project_id
        if raw_pid:
            pid = parse_int(raw_pid, ctx.max_db_id)
            if pid is None:
                raise NotFound()
        else:
            pid = next(iter(sorted(access.current_answer_project_ids(db, user.email))), None)
        project = db.get(Campaign, pid) if pid else None
        if project is None:
            raise NotFound()
        member = access.membership(db, project.id, user.email)
        legacy_parent = member is None and user.role == PARENT and \
            project.id in access.current_answer_project_ids(db, user.email)
        if member is None and not legacy_parent:
            raise NotFound()
        if member is not None and member.role != PARENT:
            raise Denied("forbidden")
        rows = []
        if project.student_id is None:
            raise NotFound()
        absences = H.list_absences(db, project.student_id)
        emails = {a.created_by for a in absences}
        accounts = {a.email: a for a in db.scalars(select(Account).where(Account.email.in_(emails))).all()} \
            if emails else {}
        for a in absences:
            creator = accounts.get(a.created_by)
            creator_role = a.created_by_role
            creator_member = access.membership(db, project.id, a.created_by)
            if creator_member is not None:
                creator_role = creator_member.role
            if creator is None:
                name = a.created_by
            else:
                from .anonymity import READER_VIEW, author_display
                name = author_display(db, creator, READER_VIEW, role=creator_role,
                                      t=t, lang=lang).label
            rows.append({"id": a.id, "from_txt": day_dmy(t, lang, a.start), "to_txt": day_dmy(t, lang, a.end),
                         "n": H.school_days(a.start, a.end), "cat": a.category, "cat_label": t(f"abs.cat.{a.category}"),
                         "by": name if creator_role == "parent"
                         else t("c6u.abs_by_admin", name=name),
                         "at": to_local(a.created_at, tz), "can_delete": H.can_delete_absence(a, user.role)})
        limit = H.absence_window_start(today)
        frm = values or {"start": "", "end": "", "category": H.ABS_CATEGORIES[0]}
        start = H.parse_date(frm.get("start"))
        return {"rows": rows, "limit": limit, "limit_txt": dmy(limit), "nav_active": "absences",
                "project": project, "project_id": project.id if project else None,
                "abs_max_days": H.PARENT_MAX_DAYS,
                "cats": [(k, t(f"abs.cat.{k}")) for k in H.ABS_CATEGORIES],
                "frm": frm, "start_txt": dmy(start) if start else "", "errors": errors or {},
                "intro": t("c6u.abs_intro", student=student_first(db, t))}

    @app.get("/absences")
    def absences_page(request: Request, user=Depends(ctx.require_user), db: Session = Depends(ctx.get_db)):
        parent_projects = [m.project_id for m in access.memberships(db, user.email) if m.role == PARENT]
        if user.answer_role == PARENT and not parent_projects:
            parent_projects = sorted(set(parent_projects) | access.current_answer_project_ids(db, user.email))
        if user.is_admin and not parent_projects:
            return ctx.redirect("/admin/absences")
        if parent_projects and not request.query_params.get("project") and access.memberships(db, user.email):
            return ctx.redirect(f"/absences?project={parent_projects[0]}")
        user = user.as_respondent() if user.answer_role == PARENT else ctx.require_parent(user)
        return render(request, "user5/absences.html", absences_context(request, db, user))

    @app.post("/absences")
    def absences_add(request: Request, background: BackgroundTasks, user=Depends(ctx.require_parent),
                     form: dict = Depends(ctx.csrf_form), db: Session = Depends(ctx.get_db)):
        from . import holidays as H
        if user.is_admin:  # legacy global admin without a real parent project membership
            raise Denied("forbidden")
        raw_pid = first(form, "project") or request.query_params.get("project")
        pid = (parse_int(raw_pid, ctx.max_db_id) if raw_pid else
               next(iter(sorted(access.current_answer_project_ids(db, user.email))), None))
        values, errors, data = H.validate_absence_form(form, user.role, ctx.today())
        if errors:
            return render(request, "user5/absences.html",
                          absences_context(request, db, user, values, errors, project_id=pid), status=422)
        from .db import Campaign
        project = db.get(Campaign, pid) if pid else None
        if project is None or project.student_id is None:
            raise NotFound()
        member = access.membership(db, project.id, user.email)
        legacy_parent = member is None and user.role == PARENT and \
            project.id in access.current_answer_project_ids(db, user.email)
        if member is None and not legacy_parent:
            raise NotFound()
        if member is not None and member.role != PARENT:
            raise Denied("forbidden")
        a = H.add_absence(db, data, user.email, user.role, ctx.now(),
                          student_id=project.student_id)
        db.commit()
        st_ = request.app.state     # review decision: every new parent absence → short mail to all admins
        background.add_task(scheduler.notify_parent_absence, st_.sessionmaker, settings, st_.translations,
                            lambda s_, msg: st_.mail_sender(s_, msg), st_.student_label, a.id)
        return ctx.redirect(f"/absences?project={project.id}" if project is not None else "/absences")

    @app.post("/absences/{aid}/delete")
    def absences_delete(request: Request, aid: int, user=Depends(ctx.require_parent),
                        form: dict = Depends(ctx.csrf_form), db: Session = Depends(ctx.get_db)):
        from . import holidays as H
        from .db import Absence
        if user.is_admin:
            raise Denied("forbidden")
        a = db.get(Absence, aid) if 0 < aid <= ctx.max_db_id else None
        if a is None or a.student_id is None or a.student_id not in access.visible_student_ids(db, user.email):
            raise NotFound()
        if not H.can_delete_absence(a, user.role):
            raise Denied("forbidden")
        H.delete_absence(db, a)
        db.commit()
        raw_pid = first(form, "project")
        return ctx.redirect(f"/absences?project={raw_pid}" if raw_pid else "/absences")

    def parent_reads(user) -> bool:
        """base.html: a parent sees the reader tabs only when campaigns are granted to her (R6.3)."""
        if user is None or getattr(user, "role", None) != PARENT:
            return False
        with app.state.sessionmaker() as db:
            return bool(read_campaign_ids(db, user.email))

    app.state.templates.env.globals["c6u_parent_reads"] = parent_reads

    # ---------------------------------------------------------------- round-7 respondent overview (/fill)
    def overview_card(raw: dict[str, Any], db: Session, user, t, lang: str, today: date,
                      any_due: bool) -> dict[str, Any]:
        st, sd = raw["stage"], raw["dates"]
        common = {"project": raw.get("project"), "student_label": raw.get("student_label", ""),
                  "role": raw.get("role", user.role), "stage": st}
        if raw["kind"] != S.CUSTOM:
            ordinary = card_view(
                raw["state"], user.role, t, lang, today, any_due,
                len(F.form_questions(db, st.id, role=user.role)), opt_title(db, raw["state"], user, t, lang))
            if st.periodicity == P.WEEKLY and raw["state"].state == F.DUE:
                ordinary.update({"kicker": t("r7c.user.every_week"), "pill": t("r7c.user.to_fill"),
                                 "due": t("r7c.user.before_sunday")})
            return {**common, "kind": raw["kind"], "ordinary": ordinary}
        rows = []
        for item in raw["rows"]:
            subject = lists.label(item["subject"], lang) if item["subject"] is not None else ""
            if item["state"] == "today":
                if item["time_mode"] == "exact":
                    state_text = t("r7.fill.from_time", time=item["send_time"].strftime("%H:%M"))
                else:
                    state_text = t(f"r7.fill.time_{item['time_mode']}")
            elif item["state"] == "late":
                state_text = t("r7.fill.possible_until", date=day_dm(t, lang, item["possible_until"]))
            else:
                state_text = t("r7.fill.undo_until", date=day_dm(t, lang, item["possible_until"]))
            rows.append({**item, "date_text": cap(day_dm(t, lang, item["date"])),
                         "today": item["date"] == today, "subject_label": subject,
                         "state_text": state_text})
        ordered = C.ordered_stages(st.campaign)
        position = next((i for i, stage in enumerate(ordered, 1) if stage.id == st.id), st.position)
        return {**common, "kind": S.CUSTOM,
                "kicker": t("r7c.user.custom_kicker", project=C.campaign_name(st.campaign, lang),
                            position=position, total=len(ordered)),
                "title": re.sub(r"^\s*\d+\.\s*", "", C.stage_title(st, lang)), "rows": rows}

    def fill_overview_context(request: Request, db: Session, user) -> dict[str, Any]:
        lang, t = lang_t(request)
        today = ctx.today()
        overview = F.fill_overview(db, user.email, user.role, today, tz)
        raw_cards = [raw for raw in overview["cards"] if raw.get("role", user.role) in RESPONDENT_ROLES]
        any_due = any(raw.get("open_count") for raw in raw_cards)
        cards = [overview_card(raw, db, user, t, lang, today, any_due) for raw in raw_cards
                 if raw["kind"] != S.CUSTOM or raw["rows"]]
        requested_project = parse_int(request.query_params.get("project"), ctx.max_db_id) \
            if request.query_params.get("project") else None
        if requested_project is not None:
            if not access.can_see_project(db, requested_project, user.email):
                raise Denied("forbidden")
            cards = [card for card in cards if card["project"] and card["project"].id == requested_project]
        groups = []
        for raw_group in overview["groups"]:
            if requested_project is not None and raw_group["project"].id != requested_project:
                continue
            grouped_cards = [card for card in cards if card["project"] and
                             card["project"].id == raw_group["project"].id]
            if grouped_cards:
                groups.append({**raw_group, "name": C.campaign_name(raw_group["project"], lang),
                               "role_label": t(f"r7b.role.{raw_group['role']}"), "cards": grouped_cards})
        shown_projects = {g["project"].id for g in groups}
        reader_notes = []
        for member in access.memberships(db, user.email):
            if member.role != READER or member.project_id in shown_projects:
                continue
            if requested_project is not None and member.project_id != requested_project:
                continue
            project = db.get(Campaign, member.project_id)
            if project is not None:
                reader_notes.append(t("r7c.user.reader_nothing", project=C.campaign_name(project, lang)))
        if overview["week_stage"] is not None:
            for card in cards:
                ordinary = card.get("ordinary")
                if ordinary and ordinary["id"] == overview["week_stage"].id:
                    ordinary["week"] = week_strip(overview["week"], t, lang)
        first_name = (user.name or "").split()[0] if (user.name or "").strip() else ""
        notice = None
        if request.query_params.get("no_lesson") == "marked":
            sid = parse_int(request.query_params.get("stage"), ctx.max_db_id)
            day = parse_day(request.query_params.get("day"))
            subject_id = parse_int(request.query_params.get("subject_id"), ctx.max_db_id)
            for card in cards:
                if card["kind"] != S.CUSTOM or card["stage"].id != sid:
                    continue
                row = next((r for r in card["rows"] if r["date"] == day and r["subject_id"] == subject_id
                            and r["state"] == "no_lesson"), None)
                if row is not None:
                    notice = {"stage_id": sid, **row}
                    break
        history: dict[str, Any] = {}
        if user.role == PARENT:
            past = []
            for item in overview["past"]:
                st = item["stage"]
                cname = C.campaign_name(st.campaign, lang)
                n_own = len(own_entries(db, st.id, user.id))
                if st.periodicity == P.ONCE:
                    sub = (t("c5u.past_filled_on", campaign=cname, date=dmy(item["first_saved"].date()))
                           if item["first_saved"] else t("c5u.past_not_filled", campaign=cname))
                    ok = item["first_saved"] is not None
                elif st.periodicity == P.FREE:
                    sub = t("c5u.past_entries", campaign=cname, entries=plural_unit(t, lang, "entry", n_own))
                    ok = n_own > 0
                else:
                    sub = t("c5u.past_count", campaign=cname, done=item["filled"], total=item["total"])
                    ok = item["total"] > 0 and item["filled"] == item["total"]
                past.append({"id": st.id, "title": C.stage_title(st, lang), "sub": sub,
                             "ok": ok, "viewable": n_own > 0})
            views = list_entries(db, user, EntryFilters(), lang, t, tz, settings, today=today)
            for view in views:
                daily_badge(view, lang)
            history = {"past": past, "days": group_by_day(views),
                       "closed_label": lambda view: closed_label(view.entry.stage, t)}
        displayed_open_count = sum(g["open_count"] for g in groups)
        has_week_card = any(card.get("ordinary", {}).get("week") for card in cards)
        student = user.role == STUDENT
        student_intro = (t("c5u.st_intro_none") if not cards else
                         t("c5u.st_intro_one") if len(cards) == 1 else t("c5u.st_intro_many"))
        return {"cards": cards, "groups": groups, "show_group_titles": False,
                "reader_notes": reader_notes,
                "open_count": displayed_open_count,
                "today_text": day_dmy(t, lang, today), "notice": notice,
                "parent": user.role == PARENT,
                "hello": (t("c6u.p_hello", name=first_name) if first_name else t("c6u.p_hello_noname")),
                "intro": t("r7.fill.parent_intro"), "nav_active": "fill",
                "student": student,
                "student_hello": (t("c5u.st_hello", name=first_name) if first_name else t("c5u.st_hello_noname")),
                "student_intro": student_intro,
                "week_note": week_note(overview["week"], t) if has_week_card else None,
                "past": history.get("past", []), "days": history.get("days", []),
                "closed_label": history.get("closed_label")}

    @app.get("/fill")
    def fill_overview_page(request: Request, user=Depends(ctx.require_respondent),
                           db: Session = Depends(ctx.get_db)):
        return render(request, "user5/fill_overview.html", fill_overview_context(request, db, user))

    def no_lesson_values(form: dict[str, list]) -> tuple[date | None, int | None]:
        return parse_day(first(form, "day")), parse_int(first(form, "subject_id"), ctx.max_db_id)

    @app.post("/fill/{sid}/no-lesson")
    def no_lesson_add(request: Request, sid: int, user=Depends(ctx.require_respondent),
                      form: dict = Depends(ctx.csrf_form), db: Session = Depends(ctx.get_db)):
        st = get_stage(db, sid)
        day, subject_id = no_lesson_values(form)
        if day is None or subject_id is None or not is_respondent(db, st.id, user.email):
            raise Denied("forbidden")
        _row, error = S.mark_no_lesson(db, st, user.email, day, subject_id, ctx.today(), role=user.role)
        if error:
            raise Denied("forbidden")
        db.commit()
        return ctx.redirect(f"/fill?no_lesson=marked&stage={st.id}&day={day.isoformat()}&subject_id={subject_id}")

    @app.post("/fill/{sid}/no-lesson/undo")
    def no_lesson_undo(request: Request, sid: int, user=Depends(ctx.require_respondent),
                       form: dict = Depends(ctx.csrf_form), db: Session = Depends(ctx.get_db)):
        st = get_stage(db, sid)
        day, subject_id = no_lesson_values(form)
        if day is None or subject_id is None or not is_respondent(db, st.id, user.email):
            raise Denied("forbidden")
        error = S.unmark_no_lesson(db, st, user.email, day, subject_id, ctx.today(), role=user.role)
        if error:
            raise Denied("forbidden")
        db.commit()
        return ctx.redirect("/fill")

    # ---------------------------------------------------------------- stage form (/fill/{sid})
    @app.get("/fill/{sid}")
    def fill_page(request: Request, sid: int, user=Depends(ctx.require_respondent),
                  db: Session = Depends(ctx.get_db)):
        return fill_view(request, db, user, get_stage(db, sid))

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

    @app.post("/fill/{sid}")
    async def fill_submit(request: Request, sid: int, background: BackgroundTasks,
                          user=Depends(ctx.require_respondent), db: Session = Depends(ctx.get_db)):
        form = await ctx.read_form(request)
        st = get_stage(db, sid)
        member = access.membership(db, st.campaign_id, user.email)
        if member is not None and member.role != user.role:
            user = replace(user, role=member.role)
        if not is_respondent(db, st.id, user.email):
            raise NotFound()
        form.pop("anonymous", None)           # stale fields of an old form: anonymity is a profile setting
        form.pop("anonymous_shown", None)
        today = ctx.today()
        sd = C.stage_dates(st)
        if st.periodicity == S.CUSTOM:
            observed_on = parse_day(first(form, "observed_on"))
            subject_id = parse_int(first(form, "subject_id"), ctx.max_db_id) if first(form, "subject_id") else None
            form.pop("observed_on", None)
            form.pop("subject_id", None)
            expected = custom_expected(db, user, st, observed_on, subject_id)
            if expected is None:
                raise Denied("forbidden")
            qs = F.form_questions(db, st.id, role=user.role)
            for q in qs:
                if q["type"] == "date":
                    form[q["id"]] = [observed_on.isoformat()]
                elif q["type"] == "subject" and expected.subject_id is not None:
                    form[q["id"]] = [str(expected.subject_id)]
            answers, errors = validate_answers(qs, form, today=observed_on)
            if errors:
                return custom_fill_view(request, db, user, st, sd, observed_on, subject_id,
                                        submitted(qs, form), errors, 422)
            try:
                entry = F.create_custom_entry(db, sd, user.id, user.email, user.role, answers,
                                              observed_on, subject_id, ctx.now(), tz, qs)
            except F.FillError as exc:
                if exc.code == "already_filled" and exc.entry_id:
                    return ctx.redirect(f"/entries/{exc.entry_id}/edit")
                raise Denied("forbidden")
            st_ = request.app.state
            background.add_task(mailer.notify_new_entry, st_.sessionmaker, settings, st_.translations,
                                st_.mail_sender, qstore.load_all, entry.id)
            return ctx.redirect("/fill")
        try:  # closed / not running / already filled: no form re-render
            F.check_can_create(db, sd, user.id, user.email, user.role, today)
        except F.FillError as exc:
            if exc.code == "already_filled" and exc.entry_id:
                return ctx.redirect(f"/entries/{exc.entry_id}/edit")
            raise Denied("forbidden")
        qs = F.form_questions(db, st.id, role=user.role)
        answers, errors = validate_answers(qs, form, today=today)
        if errors:
            values = submitted(qs, form)
            ps = F.period_state(db, sd, user.id, today, tz)
            c = form_context(request, db, user, st, sd, "new", values, errors, ps=ps)
            return render(request, "user5/fill.html", c, status=422)
        try:
            entry = F.create_entry(db, sd, user.id, user.email, user.role, answers, ctx.now(), tz, qs)
        except F.FillError as exc:
            if exc.code == "already_filled" and exc.entry_id:
                return ctx.redirect(f"/entries/{exc.entry_id}/edit")
            raise Denied("forbidden")
        st_ = request.app.state
        background.add_task(mailer.notify_new_entry, st_.sessionmaker, settings, st_.translations,
                            st_.mail_sender, qstore.load_all, entry.id)
        if st.periodicity == P.FREE:
            return ctx.redirect("/fill")
        return ctx.redirect(f"/fill/{st.id}")

    # ---------------------------------------------------------------- edit own entry (screen 37)
    def editable_entry(db: Session, entry_id: int, user) -> Entry:
        entry = db.get(Entry, entry_id) if 0 < entry_id <= ctx.max_db_id else None
        if entry is None or entry.user_id != user.id:
            raise NotFound()
        st = db.get(Stage, entry.stage_id) if entry.stage_id else C.legacy_stage(db)
        if st is None or not access.current_stage_respondent(db, st, user.email):
            raise NotFound()
        if not F.can_edit(db, entry, user.id, user.email, user.role, ctx.today()):
            raise Denied("forbidden")
        return entry

    def entry_stage(db: Session, entry: Entry) -> Stage:
        st = db.get(Stage, entry.stage_id) if entry.stage_id else C.legacy_stage(db)
        if st is None:  # pragma: no cover - migration creates the legacy stage
            raise NotFound()
        return st

    @app.get("/entries/{entry_id}/edit")
    def entry_edit(request: Request, entry_id: int, user=Depends(ctx.require_respondent),
                   db: Session = Depends(ctx.get_db)):
        entry = editable_entry(db, entry_id, user)
        st = entry_stage(db, entry)
        values = answers_to_form_values(entry.answers)
        return render(request, "user5/fill.html",
                      form_context(request, db, user, st, C.stage_dates(st), "edit", values, {}, entry=entry))

    @app.post("/entries/{entry_id}")
    async def entry_update(request: Request, entry_id: int, user=Depends(ctx.require_respondent),
                           db: Session = Depends(ctx.get_db)):
        form = await ctx.read_form(request)
        entry = editable_entry(db, entry_id, user)
        st = entry_stage(db, entry)
        form.pop("anonymous_shown", None)
        form.pop("anonymous", None)
        qs = F.form_questions(db, st.id, entry.answers, role=user.role)
        answers, errors = validate_answers(qs, form, today=ctx.today())
        if errors:
            values = submitted(qs, form)
            return render(request, "user5/fill.html",
                          form_context(request, db, user, st, C.stage_dates(st), "edit", values, errors, entry=entry),
                          status=422)
        F.update_entry(db, entry, answers, ctx.now(), tz, qs)
        if st.periodicity == P.FREE:
            return ctx.redirect(home_url(user))
        return ctx.redirect(f"/fill/{st.id}")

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

    def quoted(t, names: list[str]) -> str:
        return ", ".join(t("c6u.quote", name=n) for n in names)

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

    @app.get("/reader")
    def reader_index(user=Depends(ctx.require_reading), db: Session = Depends(ctx.get_db)):
        if user.role == PARENT and not read_campaign_ids(db, user.email):
            return ctx.redirect("/parent")       # review nit: a parent without granted campaign goes home
        if has_project_reader_scope(db, reader_campaigns(db, user)):
            return ctx.redirect("/projects")
        return ctx.redirect("/reader/entries")

    @app.get("/reader/entries")
    def reader_entries(request: Request, user=Depends(ctx.require_reading), db: Session = Depends(ctx.get_db)):
        lang, t = lang_t(request)
        qp = request.query_params
        cs = reader_campaigns(db, user)
        cids = {c.id for c in cs}
        raw_project = qp.get("project") or qp.get("campaign")
        if not raw_project and has_project_reader_scope(db, cs):
            return ctx.redirect("/projects")
        cid = parse_int(raw_project, ctx.max_db_id) if raw_project else None
        if raw_project and cid not in cids:
            if cid and db.get(Campaign, cid) is not None and access.project_has_members(db, cid):
                raise Denied("forbidden")
            raise NotFound()
        scoped = bool(cid and access.project_has_members(db, cid))
        if scoped:
            cs = [c for c in cs if c.id == cid]
        stages = [st for c in cs for st in C.ordered_stages(c) if cid is None or c.id == cid]
        sid = parse_int(qp.get("stage"), ctx.max_db_id) if qp.get("stage") else None
        if qp.get("stage") and sid not in {s.id for s in stages}:
            raise NotFound()
        d_from, d_to = parse_day(qp.get("from")), parse_day(qp.get("to"))
        author = (qp.get("author") or "").strip() or None
        base_f = EntryFilters(campaign_id=cid, stage_id=sid, date_from=d_from, date_to=d_to)
        views = list_entries(db, user, base_f, lang, t, tz, settings, as_reader=True) if cs else []
        for view in views:
            if view.author.kind != "anon" or " · " in view.author.name or view.entry.stage is None:
                continue
            subjects = access.teacher_subjects(db, view.entry.stage.campaign_id, view.entry.user.email)
            if len(subjects) == 1:
                label = anon_label(t, subjects[0], lang)
                view.author = replace(view.author, name=label, shown_as=label, group_key=f"anon:{label}")
        authors = author_options(views)
        if author is not None and author not in dict(authors):
            author = None
        if author:
            views = [v for v in views if v.author.group_key == author]
        groups = group_by_author(views)
        rank = {"anon": 0, "student": 1}       # mockup 82: anonymous labels, the self-assessment, then people
        groups.sort(key=lambda g: (rank.get(g["author"].kind, 2), g["author"].name.lower()))
        qmap = {q["id"]: q["type"] for q in qstore.load_all(db)}
        for g in groups:
            kind = g["author"].kind
            if kind == "anon":
                g["sub"] = t("c5u.r_anon_sub")
            elif kind == "student":
                names = []
                for _, items in g["days"]:
                    for v in items:
                        if v.campaign_name not in names:
                            names.append(v.campaign_name)
                g["sub"] = " · ".join(names)
            else:
                g["sub"] = ""
            for _, items in g["days"]:
                for v in items:
                    daily_badge(v, lang)      # no saving time for readers (assumption 41)
                    has_date = any(qmap.get(k) == "date" and val for k, val in (v.answers or {}).items())
                    v.meta = t("c5u.r_observed", date=dm(v.day)) if has_date else ""
        multi = len(cs) > 1 or cid is None
        stage_opts = [(s.id, f"{C.campaign_name(s.campaign, lang)} · {C.stage_title(s, lang)}" if multi
                       else C.stage_title(s, lang)) for s in stages]
        c = next((x for x in cs if x.id == cid), None)
        return render(request, "user5/reader_entries.html", {
            **reader_ctx(request, cs, c, lang, "entries"), "groups": groups, "authors": authors,
            "stage_opts": stage_opts, "total": len(views), "scoped_project": scoped,
            "f": {"campaign": cid, "stage": sid, "author": author or "", "from": d_from.isoformat() if d_from else "",
                  "to": d_to.isoformat() if d_to else ""}})

    def default_stage(c: Campaign, today: date) -> C.StageDates | None:
        sch = C.schedule(c)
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
        if any(len(r["name"]) > 22 for r in tl["rows"]):  # long anonymous labels (mockup 64: wider label column)
            tl = CH.campaign_timeline(db, c, today, tz, user.role, t, lang, label_w=206)
            add_timeline_subjects(db, c, tl, t, lang)
        # mobile: long anonymous labels ("Enseignant(e) · Mathématiques") get the wide label column too
        tl_m = CH.campaign_timeline(db, c, today, tz, user.role, t, lang, width=760,
                                    label_w=206 if any(len(r["name"]) > 16 for r in tl["rows"]) else 128)
        add_timeline_subjects(db, c, tl_m, t, lang)
        sch = C.schedule(c)
        raw = request.query_params.get("stage")
        sd = None
        if raw:
            sidv = parse_int(raw, ctx.max_db_id)
            sd = next((x for x in sch if x.stage.id == sidv), None)
            if sd is None:
                raise NotFound()
        sd = sd or default_stage(c, today)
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

    @app.get("/reader/charts")
    def reader_charts(request: Request, user=Depends(ctx.require_user), db: Session = Depends(ctx.get_db)):
        lang, t = lang_t(request)
        today = ctx.today()
        qp = request.query_params
        raw_project = qp.get("project") or qp.get("campaign")
        cid = parse_int(raw_project, ctx.max_db_id) if raw_project else None
        candidate = db.get(Campaign, cid) if cid else None
        modern = candidate if candidate is not None and not access.is_unmigrated_legacy(db, candidate.id) else None
        if modern is not None:
            if not D.has_chart_access(db, modern.id, user.email):
                raise Denied("charts_required")
            member = access.membership(db, modern.id, user.email)
            viewer_role = member.role if member is not None else user.role
            views = D.visible_views(db, modern.id, user.email)
            if qp.get("manage"):
                from baltcore_auth import Account
                owner_emails = {view.owner_email for view in views}
                owner_accounts = {account.email: account for account in db.scalars(select(Account).where(
                    Account.email.in_(owner_emails))).all()} if owner_emails else {}
                for view in views:
                    account = owner_accounts.get(view.owner_email)
                    view.owner_label = (t("r7e.you") if view.owner_email == user.email else
                                        (account.name if account is not None and account.name else view.owner_email))
            query, picked_view, view_modified = D.query_from_saved_view(
                qp, modern, views, D.default_view(db, modern.id))
            if viewer_role == TEACHER and query.view_as == "gap":
                query = replace(query, view_as="over_time",
                                chart_types=tuple(item for item in query.chart_types if item[1] != "gap"))
            if qp.get("manage"):
                return render(request, "user5/reader_charts.html", {
                    "c": modern, "project": modern, "cm": camp_meta(modern, t, lang),
                    "dyn": {"charts": []}, "dq": query, "filter_options": {},
                    "saved_views": views, "selected_view": picked_view,
                    "view_modified": view_modified, "chart_admin": False, "viewer_role": viewer_role,
                    "scoped_project": True, "reader_campaign": modern.id,
                    "campaigns": [(modern.id, C.campaign_name(modern, lang))],
                    "r7dkey": lambda suffix: "r7d." + suffix})
            broad = replace(query, subjects=(), roles=(), questionnaires=(), authors=(), moments=(), weekdays=())
            broad_records = D.answer_records(db, modern, broad, tz, lang, t, viewer_email=user.email,
                                             viewer_role=viewer_role, viewer_is_admin=False)
            records = D._filter_records(broad_records, query)
            dyn = D.build_charts(db, modern, query, records, today, tz, lang, t,
                                 allow_gap=viewer_role != TEACHER)
            filter_options = D.filter_options(broad_records, modern, lang, t)
            filter_options["before_after"] = D.before_after_options(db, modern, lang, t)
            return render(request, "user5/reader_charts.html", {
                "c": modern, "project": modern, "cm": camp_meta(modern, t, lang), "dyn": dyn, "dq": query,
                "filter_options": filter_options, "saved_views": views,
                "selected_view": picked_view, "view_modified": view_modified,
                "chart_admin": False, "viewer_role": viewer_role,
                "scoped_project": True, "reader_campaign": modern.id,
                "campaigns": [(modern.id, C.campaign_name(modern, lang))],
                "r7dkey": lambda suffix: "r7d." + suffix})
        if user.role not in (READER, PARENT) and not access.readable_project_ids(db, user.email):
            raise Denied("forbidden")
        if not (qp.get("project") or qp.get("campaign")):
            campaigns = reader_campaigns(db, user)
            if has_project_reader_scope(db, campaigns):
                return ctx.redirect("/projects")
        c, cs = pick_campaign(db, user, qp.get("project") or qp.get("campaign"))
        out = reader_ctx(request, cs, c, lang, "charts")
        if c is None:
            return render(request, "user5/reader_charts.html", {**out, "c": None})
        fl = CH.chart_filters(db, c, user.role, t, lang)
        all_ids = [s["id"] for s in fl["stages"]]
        picked = [parse_int(v, ctx.max_db_id) for v in qp.getlist("stage")]
        stage_ids = [s for s in all_ids if s in picked] or all_ids
        who_ids = {w["user_id"] for w in fl["who"]}
        who = parse_int(qp.get("who"), ctx.max_db_id) if qp.get("who") else None
        if who is not None and who not in who_ids:
            raise NotFound()  # anonymous teachers / other people cannot be singled out
        gran = "day" if qp.get("gran") == "day" else "week"
        d_from, d_to = parse_day(qp.get("from")), parse_day(qp.get("to"))
        free_only = bool(fl["stages"]) and all(s["periodicity"] == P.FREE for s in fl["stages"])
        student_only = bool(fl["who"]) and all(w["kind"] == "student" for w in fl["who"])
        kw = dict(stage_ids=set(stage_ids), who=who, gran=gran, date_from=d_from, date_to=d_to,
                  viewer_role=user.role, viewer_email=user.email)
        # R6.4 "Afficher : Enseignants · Parents · Élève": the roles drawn without a filter are the choices
        charts = CH.indicator_charts(db, c, today, tz, t, lang, width=1024, **kw)
        avail = [r for r in CH.ROLE_ORDER if any(r in (ch.get("roles") or []) for ch in charts)]
        picked_roles = [r for r in qp.getlist("roles") if r in avail]
        roles = set(picked_roles) if picked_roles and set(picked_roles) != set(avail) else None
        if roles is not None:
            charts = CH.indicator_charts(db, c, today, tz, t, lang, width=1024, roles=roles, **kw)
        charts_m = CH.indicator_charts(db, c, today, tz, t, lang, width=640, roles=roles, **kw)
        for ch in charts_m:
            ch["id"] = "m-" + str(ch["id"])
        if who is not None:
            note = t("c5u.r_note_one")
        elif gran == "day":
            note = t("c5u.r_note_day")
        elif free_only:
            note = t("c5u.r_note_free")
        else:
            note = t("c5u.r_note")
            sch = [sd for sd in C.schedule(c) if sd.stage.id in stage_ids]
            if any(sd.state(today) == C.CURRENT and sd.stage.periodicity in (P.WEEKLY, P.DAILY, P.FREE) for sd in sch):
                note += " " + t("c5u.r_note_current", week=t("viz.week_short", n=today.isocalendar()[1]))
        if not free_only and avail:
            shown = [r for r in avail if roles is None or r in roles]
            note += " " + t("c6u.r_series", list=", ".join(t(f"c6u.r_ser_{r}") for r in shown))
        return render(request, "user5/reader_charts.html", {
            **out, "c": c, "cm": camp_meta(c, t, lang), "fl": fl, "charts": charts, "charts_m": charts_m,
            "note": note, "free_only": free_only, "student_only": student_only,
            "role_choices": [(r, t({TEACHER: "viz.series_teachers", PARENT: "viz.series_parents",
                                    STUDENT: "viz.series_student"}[r]), CH.SERIES_CLS[r]) for r in avail],
            "roles_on": set(avail) if roles is None else roles,
            "pl": lambda key, n, **_kw: plural_unit(t, lang, key.removeprefix("unit."), n),
            "f": {"stages": stage_ids, "who": who, "gran": gran, "from": d_from.isoformat() if d_from else "",
                  "to": d_to.isoformat() if d_to else ""}})
