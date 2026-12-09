"""Filling stages (R5.4): current period and state per respondent, home cards, entry save/edit rules, the
Remplissage grid (screens 28–29) and fill totals.

Rules:
* Only respondents of a *current* stage of a *running* campaign see / fill it.
* once / daily / weekly: one entry per (stage, user, period_key) — enforced here and by a partial unique index.
  free: unlimited (period_key "free"). r16: after a frequency change daily <-> once, entries keep their key and are
  matched to the new frequency's periods at lookup (``matched_key``; never re-keyed).
* An entry can be edited (and deleted) until its period ends (23:59 Vilnius of the period's last day); afterwards
  the period is closed ("Semaine close", assumption 6). Free-stage entries stay editable while the stage is
  current (the open-ended legacy journal: always — the pre-round-5 behaviour).
* Weekly stages accept answers any day until Sunday 23:59, "jours d'école uniquement" or not (assumption 5 as
  changed by the owner); the flag only removes weekend days of daily stages.
* ``observed_on`` = the "Date d'observation" answer when the stage has one (assumption 24), else the local day
  of the first save; it is the entry's day in lists, fill and charts. The period itself is the one open when the
  entry is first saved.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session

from . import audit, campaigns as C
from . import lists
from . import periods as P
from . import qstore
from .db import Campaign, Entry, Stage, StageRespondent, User
from .questions import date_question
from .offdays import CalendarCache, OffCalendar, calendar_for, period_optional
from .roles import PARENT, READ_ROLES, RESPONDENT_ROLES, STUDENT, TEACHER, norm
from .views import to_local

log = logging.getLogger(__name__)

# Period / card states
FREE_STATE = "free"            # free stage: unlimited entries
DUE = "due"                    # current period open and not filled
FILLED = "filled"              # current period filled (editable until edit_until)
WAIT = "wait"                  # no open period today (weekend of a school-days DAILY stage) — next_start says when
UPCOMING = "upcoming"          # stage not started
CLOSED = "closed"              # stage over (or campaign cancelled)

# Grid cell states (screen 28; same names as the mockup CSS)
CELL_FILLED, CELL_MISSED, CELL_OPEN, CELL_UPCOMING, CELL_NC = "filled", "missed", "open", "upcoming", "nc"
# Round 6: optional periods (holiday / public holiday / absence) and periods after a cancellation
CELL_CANCEL = "cancel"


class FillError(Exception):
    """code: not_respondent | not_running | closed | already_filled | not_editable | invalid"""

    def __init__(self, code: str, entry_id: int | None = None):
        super().__init__(code)
        self.code = code
        self.entry_id = entry_id


@dataclass
class PeriodState:
    stage: Stage
    dates: C.StageDates
    state: str
    period: P.Period | None = None
    entry: Entry | None = None              # entry of the current period (once/daily/weekly)
    deadline: date | None = None            # last day for a NEW answer (until 23:59)
    edit_until: date | None = None          # last day the current entry can be edited
    next_start: date | None = None          # first day of the next period (or of the stage when upcoming)
    last_entry_day: date | None = None      # free stages: day of the latest own entry
    entries_count: int = 0                  # free stages: own entries
    optional: str | None = None             # R6: current period entirely off → "vac" | "ferie" | "absent"
    # Round 12: weekly stages can expose the previous overdue week and the
    # current optional week at once.  Existing callers keep using the fields
    # above; new Today/navigation callers use these additive fields.
    week_state: Any | None = None
    weekly_states: list[Any] | None = None


def _answering():
    from . import answering
    return answering


def entry_day(entry: Entry, tz: ZoneInfo) -> date:
    return entry.observed_on or to_local(entry.created_at, tz).date()


def user_for_email(db: Session, email: str) -> User | None:
    return db.scalars(select(User).where(func.lower(User.email) == norm(email)).order_by(User.id)).first()


def _daily_key_day(key: str | None) -> date | None:
    """The day of a daily period key ``YYYY-MM-DD``; None for once / weekly / free / custom keys."""
    if not key or len(key) != 10:
        return None
    try:
        return date.fromisoformat(key)
    except ValueError:
        return None


def matched_key(st: Stage, entry: Entry, sd: "C.StageDates | None" = None) -> str | None:
    """r16 (frequency changed after answers, owner decision 09.12): the period key of the stage's *current* frequency that
    an entry stored under the other frequency answers; None when the entry's own key already fits or nothing
    matches. Entries are never re-keyed: the match is made where periods are looked up, so changing the frequency
    back restores the original reading and the stored rows (key, content) stay untouched.

    * daily -> once: a daily entry whose day lies inside the once window (stage start..end) answers the once
      period (``period_entry`` picks the latest such entry);
    * once -> daily: the once entry answers the daily period of its own day (``observed_on``)."""
    if st.periodicity == P.ONCE:
        day = _daily_key_day(entry.period_key)
        if day is None:
            return None
        sd = sd or C.stage_dates(st)
        if sd.start <= day and (sd.end is None or day <= sd.end):
            return P.ONCE_KEY
        return None
    if st.periodicity == P.DAILY and entry.period_key == P.ONCE_KEY and entry.observed_on is not None:
        return entry.observed_on.isoformat()
    return None


def period_entry(db: Session, stage_id: int, user_id: int, key: str) -> Entry | None:
    exact = db.scalar(select(Entry).where(Entry.stage_id == stage_id, Entry.user_id == user_id,
                                          Entry.period_key == key))
    if exact is not None:
        return exact
    st = db.get(Stage, stage_id)
    if st is None or st.periodicity not in (P.ONCE, P.DAILY):
        return None
    if st.periodicity == P.ONCE and key != P.ONCE_KEY or st.periodicity == P.DAILY and _daily_key_day(key) is None:
        return None
    other = (Entry.period_key != P.ONCE_KEY) if st.periodicity == P.ONCE else (Entry.period_key == P.ONCE_KEY)
    candidates = db.scalars(select(Entry).where(Entry.stage_id == stage_id, Entry.user_id == user_id, other)
                            .order_by(Entry.created_at.desc(), Entry.id.desc())).all()
    sd = C.stage_dates(st)
    found = next((entry for entry in candidates if matched_key(st, entry, sd) == key), None)
    if found is not None:
        log.info("r16 frequency match: stage %s (%s) period %s answered by entry %s stored as %s",
                 stage_id, st.periodicity, key, found.id, found.period_key)
    return found


def _next_period_start(sd: C.StageDates, after: date) -> date | None:
    d = after + timedelta(days=1)
    for _ in range(14):
        if sd.end is not None and d > sd.end:
            return None
        if C.period_at(sd, d) is not None:
            return d
        d += timedelta(days=1)
    return None


def period_state(db: Session, sd: C.StageDates, user_id: int | None, today: date, tz: ZoneInfo,
                 cal: "OffCalendar | None" = None) -> PeriodState:
    """State of a stage for one respondent on local ``today`` (home cards 34–39, form header). ``optional`` = the
    off kind when the current period is entirely off (R6.6: "remplissage facultatif", form still open)."""
    st = sd.stage
    state = sd.state(today)
    if st.campaign.status == C.CANCELLED:
        return PeriodState(st, sd, CLOSED)
    if st.campaign.status in (C.DRAFT, C.SCHEDULED) or state == C.UPCOMING:
        return PeriodState(st, sd, UPCOMING, next_start=sd.start)
    if st.periodicity == P.WEEKLY and st.due_weekday is not None:
        from . import weekly
        # an invited respondent may have no diary user row yet: no entries, the week is still expected
        states = weekly.today_states(db, st, user_id, today)
        if not states:
            return PeriodState(st, sd, CLOSED if state == C.DONE else WAIT, weekly_states=[])
        chosen = next((item for item in states if item.state in ("due", "overdue")), states[-1])
        period = P.Period(weekly.week_key(chosen.monday), chosen.monday, chosen.sunday)
        entry = chosen.sent_today or (chosen.entries[-1] if chosen.entries else None)
        card_state = FILLED if chosen.state == "done" else DUE
        return PeriodState(
            st, sd, card_state, period=period, entry=entry,
            deadline=chosen.until, edit_until=weekly.edit_deadline(db, entry) if entry else chosen.until,
            next_start=chosen.monday + timedelta(days=7), week_state=chosen, weekly_states=states,
            optional=chosen.off,
        )
    if st.periodicity == P.CUSTOM:
        from . import schedules as S
        user = db.get(User, user_id) if user_id is not None else None
        email = user.email if user is not None else ""
        rows = [(e, sid) for e, sid in S.participant_rows(db, st) if e == norm(email)]
        opened = [x for e, sid in rows for x in S.open_days(db, st, e, today, sid)]
        if opened:
            return PeriodState(st, sd, DUE, deadline=max(x.possible_until for x in opened))
        if state == C.DONE or st.campaign.status == C.FINISHED:
            return PeriodState(st, sd, CLOSED)
        return PeriodState(st, sd, WAIT)
    if state == C.DONE or st.campaign.status == C.FINISHED:
        return PeriodState(st, sd, CLOSED)
    if st.periodicity == P.FREE:
        own = [] if user_id is None else list(db.scalars(select(Entry).where(
            Entry.stage_id == st.id, Entry.user_id == user_id)).all())
        last = max((entry_day(e, tz) for e in own), default=None)
        return PeriodState(st, sd, FREE_STATE, last_entry_day=last, entries_count=len(own))
    p = C.period_at(sd, today)
    if p is None:
        return PeriodState(st, sd, WAIT, next_start=_next_period_start(sd, today))
    entry = period_entry(db, st.id, user_id, p.key) if user_id is not None else None
    nxt = _next_period_start(sd, p.end)
    cal = cal or calendar_for(db, st.campaign)
    off = period_optional(cal, st, p.start, p.end)
    if entry is not None:
        return PeriodState(st, sd, FILLED, period=p, entry=entry, edit_until=p.end, next_start=nxt, optional=off)
    return PeriodState(st, sd, DUE, period=p, deadline=p.end, edit_until=p.end, next_start=nxt, optional=off)


def off_title(db: Session, ps: PeriodState, t, lang: str, show_category: bool) -> str:
    """Label of an optional current period ("Vacances de Noël", "Férié — Noël", "Élève absent[ — Maladie]")."""
    if not ps.optional or ps.period is None:
        return ""
    cal = calendar_for(db, ps.stage.campaign)
    return cal.period_title(ps.period.start, ps.period.end, t, lang, show_category, bool(ps.stage.school_days_only))


def can_fill(db: Session, sd: C.StageDates, email: str, role: str, today: date) -> bool:
    """Respondent (teacher / student / parent) of a current stage of a running campaign."""
    # A person may have a different role in every project.  The caller's
    # session-wide compatibility role must never decide project permissions.
    from . import access
    member = access.membership(db, sd.stage.campaign_id, email)
    if member is not None:
        role = member.role
    if role not in RESPONDENT_ROLES:
        return False
    st = sd.stage
    return (getattr(st, "setup_state", "ready") == "ready" and st.archived_at is None and
            st.campaign.status == C.RUNNING and sd.state(today) == C.CURRENT
            and db.get(StageRespondent, (st.id, norm(email))) is not None
            and _answering().answers(db, st, norm(email)))          # v9.16.1: the stage asks this role something


# --------------------------------------------------------------------------- home (teacher / student)

def home(db: Session, email: str, user_id: int | None, role: str, today: date, tz: ZoneInfo) -> dict[str, Any]:
    """Home data for respondents (screens 34–39 teacher, 71–76 student):

    ``active``: [PeriodState] of current stages of running campaigns he answers, periodic first (due before
    filled), then free stages; ``past``: [{stage, dates, filled, total, last_day}] stages already over where he
    was a respondent (newest first); ``finished``: [{campaign, end}] finished campaigns he answered (final
    thanks are shown on the home page); ``week``: Mon–Fri strip of the current week for the first daily stage
    (student home, screen 72): [{day, state: done|today|todo|missed|up|none|off|off-today|abs|abs-today, off}]
    (round 6: optional days, assumption 71). Cancelled campaigns are left out entirely.
    """
    sids = [r.stage_id for r in db.scalars(select(StageRespondent).where(StageRespondent.email == norm(email))).all()]
    stages = list(db.scalars(select(Stage).where(Stage.id.in_(sids))).all()) if sids else []
    places = _answering().answering_pairs(db, stages)                 # v9.16.1: places that ask him something
    stages = [stage for stage in stages if (stage.id, norm(email)) in places]
    active, past, finished = [], [], {}
    cals = CalendarCache(db)
    for st in stages:
        c = st.campaign
        if (getattr(st, "setup_state", "ready") != "ready" or st.archived_at is not None or
                c.status in (C.DRAFT, C.CANCELLED)):
            continue
        sd = C.stage_dates(st)
        ps = period_state(db, sd, user_id, today, tz, cals.get(c))
        if ps.state in (DUE, FILLED, WAIT, FREE_STATE) and (c.status == C.RUNNING or st.periodicity == P.CUSTOM):
            active.append(ps)
        elif ps.state == CLOSED:
            filled, total = respondent_totals(db, sd, user_id, today)
            own = [] if user_id is None else list(db.scalars(select(Entry).where(
                Entry.stage_id == st.id, Entry.user_id == user_id)).all())
            past.append({"stage": st, "dates": sd, "filled": filled, "total": total,
                         "last_day": max((entry_day(e, tz) for e in own), default=None),
                         "first_saved": min((to_local(e.created_at, tz) for e in own), default=None)})
        if c.status == C.FINISHED:
            finished[c.id] = {"campaign": c, "end": C.campaign_end(c)}
    rank = {DUE: 0, WAIT: 1, FILLED: 2, FREE_STATE: 3}
    active.sort(key=lambda ps: (rank[ps.state], ps.dates.start, ps.stage.id))
    past.sort(key=lambda r: (r["dates"].end or date.min), reverse=True)
    week = []
    daily = next((ps for ps in active if ps.stage.periodicity == P.DAILY), None)
    if daily is not None:
        mon = P.monday_of(today)
        for i in range(5):
            d = mon + timedelta(days=i)
            p = C.period_at(daily.dates, d)
            if p is None:
                week.append({"day": d, "state": "none"})
                continue
            e = period_entry(db, daily.stage.id, user_id, p.key) if user_id is not None else None
            if e is not None:
                stt = "done"
            elif d == today:
                stt = "today"
            elif d < today:
                stt = "missed"
            else:
                stt = "up"
            off = period_optional(cals.get(daily.stage.campaign), daily.stage, d, d)
            if off and stt != "done":     # R6 (assumption 71): optional days hatched / dotted, not counted
                pre = "abs" if off == "absent" else "off"
                stt = pre + "-today" if stt == "today" else pre
            week.append({"day": d, "state": stt, "off": off})
    return {"active": active, "past": past, "finished": list(finished.values()), "week": week,
            "week_stage": daily.stage if daily else None}


def fill_overview(db: Session, email: str, role: str, today: date, tz: ZoneInfo) -> dict[str, Any]:
    """View-model for round-7 ``Remplir`` (mockup 38).

    ``cards`` contain ordinary questionnaire actions and custom cards whose ``rows`` are open or still-undoable
    no-lesson days. ``open_count`` excludes no-lesson rows and free questionnaires.
    """
    from . import schedules as S
    email = norm(email)
    user = user_for_email(db, email)
    base = home(db, email, user.id if user else None, role, today, tz)
    cards: list[dict[str, Any]] = []
    open_count = 0
    for ps in base["active"]:
        st = ps.stage
        if st.campaign.archived_at is not None:      # Round 10: archived projects leave the respondents' home
            continue
        from . import access
        from .db import Student
        member = access.membership(db, st.campaign_id, email)
        project_role = member.role if member is not None else role
        if member is None and not access.is_unmigrated_legacy(
                db, st.campaign_id) and not access.is_owner(db, email):
            continue
        student = db.get(Student, st.campaign.student_id) if st.campaign.student_id else None
        common = {"project": st.campaign, "student": student,
                  "student_label": student.label if student else "", "role": project_role}
        if st.periodicity == P.WEEKLY and st.due_weekday is not None:
            from . import weekly
            weekly_states = ps.weekly_states if ps.weekly_states is not None else (
                weekly.today_states(db, st, user.id if user is not None else None, today))
            for item in weekly_states:
                period = P.Period(weekly.week_key(item.monday), item.monday, item.sunday)
                entry = item.sent_today or (item.entries[-1] if item.entries else None)
                card_state = PeriodState(
                    st, ps.dates, FILLED if item.state == "done" else DUE,
                    period=period, entry=entry, deadline=item.until,
                    edit_until=weekly.edit_deadline(db, entry) if entry else item.until,
                    next_start=item.monday + timedelta(days=7), week_state=item,
                    weekly_states=weekly_states, optional=item.off,
                )
                counted = item.state in ("due", "overdue")
                open_count += int(counted)
                cards.append({**common, "kind": P.WEEKLY, "stage": st, "dates": ps.dates, "rows": [],
                              "state": card_state, "week_state": item, "weekly_states": weekly_states,
                              "action": "fill", "open_count": int(counted)})
            continue
        if st.periodicity == S.CUSTOM:
            rows: list[dict[str, Any]] = []
            for row_email, subject_id in S.participant_rows(db, st):
                if row_email != email:
                    continue
                # only days whose catch-up window is open can produce a row below
                expected = S.open_window_days(db, st, email, today, subject_id)
                for item in expected:
                    filled = S.entry_for(db, item)
                    marked = S.no_lesson_for(db, item)
                    if filled is not None or (marked is None and today > item.possible_until):
                        continue
                    if marked is not None and today > item.possible_until:
                        continue
                    subject = lists.valid_item(db, lists.SUBJECT, subject_id, allow_hidden=True) if subject_id else None
                    if marked is not None:
                        state = "no_lesson"
                    elif item.day == today:
                        state = "today"
                        open_count += 1
                    else:
                        state = "late"
                        open_count += 1
                    rows.append({"date": item.day, "subject": subject, "subject_id": subject_id,
                                 "state": state, "possible_until": item.possible_until,
                                 "time_mode": item.version.time_mode,
                                 "send_time": S.sending_time(item.version),
                                 "period_key": item.key, "entry_id": filled.id if filled else None,
                                 "mark_no_lesson": project_role == TEACHER and marked is None,
                                 "undo_no_lesson": project_role == TEACHER and marked is not None})
            rows.sort(key=lambda r: (r["date"], r["subject_id"] or 0), reverse=True)
            cards.append({**common, "kind": S.CUSTOM, "stage": st, "dates": ps.dates, "rows": rows,
                          "action": None, "open_count": sum(r["state"] != "no_lesson" for r in rows)})
            continue
        action = "new_entry" if st.periodicity == P.FREE else "fill"
        # r16: "Today (N)" counts what Today shows as due; an optional period (holidays / absence) is not due.
        due = ps.state == DUE and not ps.optional
        open_count += int(due)
        cards.append({**common, "kind": st.periodicity, "stage": st, "dates": ps.dates, "rows": [],
                      "state": ps, "action": action, "open_count": int(due)})
    # Actionable custom days precede ordinary questionnaires; a free journal
    # is always last.  Dates remain the stable order inside each kind.
    kind_rank = {S.CUSTOM: 0, P.FREE: 2}
    cards.sort(key=lambda c: (kind_rank.get(c["kind"], 1), c["dates"].start,
                              c["stage"].position, c["stage"].id))
    groups = []
    for card in cards:
        group = next((g for g in groups if g["project"].id == card["project"].id), None)
        if group is None:
            group = {"project": card["project"], "student": card["student"],
                     "student_label": card["student_label"], "role": card["role"], "cards": [], "open_count": 0}
            groups.append(group)
        group["cards"].append(card)
        group["open_count"] += card["open_count"]
    return {"cards": cards, "groups": groups, "show_project_headers": len(groups) > 1,
            "open_count": open_count, "today": today, "past": base["past"],
            "finished": base["finished"], "week": base["week"], "week_stage": base["week_stage"]}


# --------------------------------------------------------------------------- form

def form_questions(db: Session, stage_id: int, stored: dict | None = None, role: str | None = None) -> list[dict]:
    """Visible questions/options of a stage (+ hidden options stored in the edited entry). ``role`` (R6.2): only
    the questions whose "Qui répond" includes that role (teacher / parent / student); None = all (admin preview).
    Validating a submission against this list rejects answers to other roles' questions (unknown keys)."""
    qs = qstore.visible(qstore.load_all(db, stage_id), keep_options=stored)
    if role is not None:
        qs = [q for q in qs if role in q.get("roles", ["teacher"])]
    # R8 headings are render-only records.  Keeping them in the same ordered
    # stream lets the existing route localizer and templates render all four
    # display combinations without duplicating hierarchy ordering in a route.
    # They are non-required and have no form control, so answer validation
    # ignores them.  ``len`` deliberately remains the number of questions for
    # the existing fill-time estimate.
    from .hierarchy import questionnaire_tree

    class FormItems(list):
        def __len__(self):
            return sum(item.get("type") not in ("r8_category", "r8_group") for item in self)

    by_db_id = {q["db_id"]: q for q in qs}
    tree = questionnaire_tree(db, stage_id, include_hidden=False)
    out: FormItems = FormItems()
    pending: list[dict] = []

    def heading(kind: str, row) -> dict:
        labels = dict(row.labels or {})
        descriptions = dict(getattr(row, "description", None) or {})
        fr = str(labels.get("fr") or "")
        resolved = {lang: str(labels.get(lang) or fr) for lang in ("fr", "lt", "en")}
        description = {lang: str(descriptions.get(lang) or descriptions.get("fr") or "")
                       for lang in ("fr", "lt", "en")}
        if row.code:
            resolved = {lang: f"{row.code} · {label}" for lang, label in resolved.items()}
        return {
            "id": f"__r8f_{kind}_{row.id}", "db_id": -row.id,
            "type": f"r8_{kind}", "required": False, "hidden": False,
            "label": resolved, "min": None, "max": None,
            "min_label": None, "max_label": None, "max_length": None,
            "scale_labels": {},
            "max_days_back": None, "options": [], "roles": [], "description": description,
        }

    for item in tree["items"]:
        if item["kind"] == "category":
            pending = [heading("category", item["category"])]
        elif item["kind"] == "group":
            pending = ([record for record in pending if record["type"] == "r8_category"]
                       + [heading("group", item["group"])])
        else:
            question = by_db_id.get(item["question_id"])
            if question is None:
                continue
            out.extend(pending)
            pending = []
            out.append(question)
    return out


def new_form_values(db: Session, stage_id: int, email: str, role: str, today: date) -> dict[str, Any]:
    """Pre-filled values of a new answer: date question = today, subject question = default subject (when still
    visible). Anonymity is a profile setting (app/anonymity.py), not a form value."""
    values: dict[str, Any] = {}
    for q in form_questions(db, stage_id, role=role if role in RESPONDENT_ROLES else None):
        if q["type"] == "date":
            values[q["id"]] = today.isoformat()
    return values


def _observed_on(questions: list[dict], answers: dict, fallback: date) -> date:
    dq = date_question(questions)
    if dq is not None and answers.get(dq["id"]):
        try:
            return date.fromisoformat(answers[dq["id"]])
        except ValueError:
            pass
    return fallback


def check_can_create(db: Session, sd: C.StageDates, user_id: int | None, email: str, role: str,
                     today: date) -> P.Period | None:
    """Raises FillError when a new answer is not allowed now; returns the period (None for free stages)."""
    if not can_fill(db, sd, email, role, today):
        if role in (TEACHER, STUDENT) and db.get(StageRespondent, (sd.stage.id, norm(email))) is not None:
            raise FillError("not_running")
        raise FillError("not_respondent")
    st = sd.stage
    if st.periodicity == P.FREE:
        return None
    p = C.period_at(sd, today)
    if p is None:
        raise FillError("closed")
    if user_id is not None:
        existing = period_entry(db, st.id, user_id, p.key)
        if existing is not None:
            raise FillError("already_filled", existing.id)
    return p


def create_entry(db: Session, sd: C.StageDates, user_id: int, email: str, role: str, answers: dict,
                 now_utc: datetime, tz: ZoneInfo, questions: list[dict]) -> Entry:
    """Save a NEW answer (validated ``answers``). Raises FillError. Commits. Answers to questions that are not of
    the respondent's role (R6.2) raise FillError("invalid") — routes validate with
    ``form_questions(db, sid, role=user.role)`` first."""
    today = P.local_today(now_utc, tz)
    p = check_can_create(db, sd, user_id, email, role, today)
    allowed = {q["id"] for q in form_questions(db, sd.stage.id, role=role)}
    if any(k not in allowed for k in answers):
        raise FillError("invalid")
    now = now_utc.replace(tzinfo=None) if now_utc.tzinfo else now_utc
    entry = Entry(user_id=user_id, created_at=now, updated_at=now, answers=answers, stage_id=sd.stage.id,
                  period_key=P.FREE_KEY if p is None else p.key,
                  observed_on=_observed_on(questions, answers, today),
                  author_role=role if role in (STUDENT, PARENT) else TEACHER)
    db.add(entry)
    try:
        db.flush()
        audit.record(db, "answer.submitted", actor_email=email, object_type="answer", object_id=entry.id,
                     object_label=C.tr(sd.stage.name, "en"), project_id=sd.stage.campaign_id,
                     meta={"questionnaire_id": sd.stage.id, "period_key": entry.period_key})
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = period_entry(db, sd.stage.id, user_id, p.key) if p is not None else None
        raise FillError("already_filled", existing.id if existing else None)
    return entry


def create_custom_entry(db: Session, sd: C.StageDates, user_id: int, email: str, role: str, answers: dict,
                        observed_on: date, subject_id: int | None, now_utc: datetime, tz: ZoneInfo,
                        questions: list[dict]) -> Entry:
    """Save one selected open custom day. The UI posts ``observed_on`` and ``subject_id`` from fill_overview."""
    from . import schedules as S
    today = P.local_today(now_utc, tz)
    if sd.stage.periodicity != S.CUSTOM or role not in RESPONDENT_ROLES \
            or sd.stage.campaign.status not in (C.RUNNING, C.FINISHED) \
            or db.get(StageRespondent, (sd.stage.id, norm(email))) is None:
        raise FillError("not_respondent")
    if role == TEACHER and subject_id is None:
        raise FillError("invalid")
    if role != TEACHER:
        subject_id = None
    match = [x for x in S.open_days(db, sd.stage, email, today, subject_id) if x.day == observed_on]
    if not match:
        day, _ = S.parse_period_key(S.period_key(observed_on, subject_id))
        existing = period_entry(db, sd.stage.id, user_id, S.period_key(observed_on, subject_id))
        if existing is not None:
            raise FillError("already_filled", existing.id)
        raise FillError("closed" if day else "invalid")
    allowed = {q["id"] for q in form_questions(db, sd.stage.id, role=role)}
    if any(k not in allowed for k in answers):
        raise FillError("invalid")
    now = now_utc.replace(tzinfo=None) if now_utc.tzinfo else now_utc
    expected = match[0]
    entry = Entry(user_id=user_id, created_at=now, updated_at=now, answers=answers, stage_id=sd.stage.id,
                  period_key=expected.key, observed_on=expected.day, subject_id=subject_id,
                  author_role=role if role in (STUDENT, PARENT) else TEACHER)
    db.add(entry)
    try:
        db.flush()
        audit.record(db, "answer.submitted", actor_email=email, object_type="answer", object_id=entry.id,
                     object_label=C.tr(sd.stage.name, "en"), project_id=sd.stage.campaign_id,
                     meta={"questionnaire_id": sd.stage.id, "period_key": entry.period_key})
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = period_entry(db, sd.stage.id, user_id, expected.key)
        raise FillError("already_filled", existing.id if existing else None)
    return entry


def create_weekly_entry(db: Session, sd: C.StageDates, user_id: int, email: str, role: str, answers: dict,
                        selected_key: str, now_utc: datetime, tz: ZoneInfo,
                        questions: list[dict]) -> Entry:
    """Save one R12 weekly day or whole-week choice.

    ``selected_key`` is the storage key (``YYYY-MM-DD`` or ``YYYY-Www``), not
    the week draft's ``W:``-prefixed slot key.  Exact-key uniqueness permits
    several different days plus one summary while refusing a duplicate day or
    duplicate summary.
    """
    from . import weekly

    today = P.local_today(now_utc, tz)
    st = sd.stage
    if (st.periodicity != P.WEEKLY or st.due_weekday is None
            or role not in RESPONDENT_ROLES
            or st.campaign.status not in (C.RUNNING, C.FINISHED)
            or db.get(StageRespondent, (st.id, norm(email))) is None):
        raise FillError("not_respondent")
    selected = next((choice for choices_ in weekly.choices(db, st, user_id, today).values()
                     for choice in choices_ if choice.key == selected_key), None)
    if selected is None:
        existing = period_entry(db, st.id, user_id, selected_key)
        if existing is not None:
            raise FillError("already_filled", existing.id)
        raise FillError("closed" if weekly.parse_key(selected_key) is not None else "invalid")
    if selected.taken:
        existing = period_entry(db, st.id, user_id, selected.key)
        raise FillError("already_filled", existing.id if existing else None)
    allowed = {q["id"] for q in form_questions(db, st.id, role=role)}
    if any(key not in allowed for key in answers):
        raise FillError("invalid")
    answers = dict(answers)
    dq = date_question(questions)
    if dq is not None:
        answers[dq["id"]] = selected.start.isoformat()
    now = now_utc.replace(tzinfo=None) if now_utc.tzinfo else now_utc
    entry = Entry(user_id=user_id, created_at=now, updated_at=now, answers=answers,
                  stage_id=st.id, period_key=selected.key, observed_on=selected.start,
                  author_role=role if role in (STUDENT, PARENT) else TEACHER)
    db.add(entry)
    try:
        db.flush()
        audit.record(db, "answer.submitted", actor_email=email, object_type="answer", object_id=entry.id,
                     object_label=C.tr(st.name, "en"), project_id=st.campaign_id,
                     meta={"questionnaire_id": st.id, "period_key": entry.period_key})
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = period_entry(db, st.id, user_id, selected.key)
        raise FillError("already_filled", existing.id if existing else None)
    return entry


def entry_period(entry: Entry) -> tuple[C.StageDates | None, P.Period | None]:
    if entry.stage_id is None or entry.period_key in (None, P.FREE_KEY):
        return (C.stage_dates(_stage(entry)) if entry.stage_id else None), None
    sd = C.stage_dates(_stage(entry))
    if sd.stage.periodicity == "custom":
        return sd, None
    if sd.stage.periodicity == P.WEEKLY and sd.stage.due_weekday is not None:
        from . import weekly
        parsed = weekly.parse_key(entry.period_key)
        if parsed is None:
            return sd, None
        _scope, start, end = parsed
        return sd, P.Period(entry.period_key, start, end)
    key = matched_key(sd.stage, entry, sd) or entry.period_key      # r16: answered before a frequency change
    return sd, P.period_by_key(sd.start, sd.end, sd.stage.periodicity, sd.stage.school_days_only, key)


def _stage(entry: Entry) -> Stage:
    from sqlalchemy.orm import object_session
    return object_session(entry).get(Stage, entry.stage_id)


def edit_until(entry: Entry) -> date | None:
    """Last local day the entry can be edited; None = no limit (legacy free journal)."""
    sd, p = entry_period(entry)
    if sd is None:
        return None
    if sd.stage.periodicity == "custom":
        from . import schedules as S
        day, subject_id = S.parse_period_key(entry.period_key)
        if day is None:
            return None
        rows = S.expected_days(object_session(entry), sd.stage,
                               entry.user.email, day, day, subject_id)
        return rows[0].possible_until if rows else day
    if sd.stage.periodicity == P.WEEKLY and sd.stage.due_weekday is not None:
        from . import weekly
        return weekly.edit_deadline(object_session(entry), entry)
    if p is not None:
        return p.end
    return sd.end


def can_edit(db: Session, entry: Entry, user_id: int, email: str, role: str, today: date) -> bool:
    """Owner only; period still open (free: stage not over); respondent of a running campaign (entries of
    the legacy journal without stage stay editable — pre-round-5 behaviour)."""
    if entry.user_id != user_id or role not in RESPONDENT_ROLES:
        return False
    if entry.stage_id is None:
        return role == TEACHER
    sd, p = entry_period(entry)
    st = sd.stage
    if not st.campaign.is_legacy and db.get(StageRespondent, (st.id, norm(email))) is None:
        return False
    if not st.campaign.is_legacy and not _answering().answers(db, st, norm(email)):
        return False                                    # v9.15.1: the questionnaire no longer asks this role
    if st.periodicity == "custom":
        limit = edit_until(entry)
        return st.campaign.status in (C.RUNNING, C.FINISHED) and limit is not None and today <= limit
    if st.periodicity == P.WEEKLY and st.due_weekday is not None:
        limit = edit_until(entry)
        return st.campaign.status in (C.RUNNING, C.FINISHED) and limit is not None and today <= limit
    if st.campaign.status != C.RUNNING:
        return False
    if p is not None:
        return p.start <= today <= p.end
    return sd.state(today) == C.CURRENT


def update_entry(db: Session, entry: Entry, answers: dict, now_utc: datetime, tz: ZoneInfo,
                 questions: list[dict]) -> None:
    """Apply validated answers of an edit (answers to hidden / removed questions are kept). Commits."""
    current_ids = {q["id"] for q in questions}
    kept = {k: v for k, v in (entry.answers or {}).items() if k not in current_ids}
    entry.answers = {**kept, **answers}
    entry.updated_at = now_utc.replace(tzinfo=None) if now_utc.tzinfo else now_utc
    r12_weekly = (entry.stage is not None and entry.stage.periodicity == P.WEEKLY
                  and entry.stage.due_weekday is not None)
    if date_question(questions) is not None and (
            entry.stage is None or (entry.stage.periodicity != P.CUSTOM and not r12_weekly)):
        entry.observed_on = _observed_on(questions, entry.answers, entry.observed_on
                                         or to_local(entry.created_at, tz).date())
    audit.record(db, "answer.edited", actor_email=entry.user.email, object_type="answer", object_id=entry.id,
                 object_label=C.tr(entry.stage.name, "en") if entry.stage else None,
                 project_id=entry.stage.campaign_id if entry.stage else None,
                 meta={"questionnaire_id": entry.stage_id, "period_key": entry.period_key})
    db.commit()


# --------------------------------------------------------------------------- grid / totals

def period_flags(db: Session, sd: C.StageDates, today: date, tz: ZoneInfo, cal: OffCalendar | None = None,
                 until: date | None = None) -> list[tuple[P.Period, str | None, bool]]:
    """[(period, off kind | None, after_cancel)] of a periodic stage: ``off`` = optional period (R6.6),
    ``after_cancel`` = the campaign was cancelled on or before the period's end (R6.5: never missed)."""
    st = sd.stage
    cal = cal or calendar_for(db, st.campaign)
    cday = C.cancelled_on(st.campaign, tz)
    out = []
    for p in C.stage_periods(sd, until or today):
        out.append((p, period_optional(cal, st, p.start, p.end), cday is not None and p.end >= cday))
    return out


def respondent_totals(db: Session, sd: C.StageDates, user_id: int | None, today: date,
                      tz: ZoneInfo | None = None, cal: OffCalendar | None = None, with_optional: bool = False):
    """(filled, due) for one respondent: due = closed periods + the current one once filled. Round 6: optional
    periods (holidays / absences) and periods after a cancellation are excluded (assumption 47); with
    ``with_optional`` returns (filled, due, optional_filled) — answers given anyway in optional periods."""
    if sd.stage.archived_at is not None:
        return (0, 0, 0) if with_optional else (0, 0)
    tz = tz or ZoneInfo("Europe/Vilnius")
    if sd.stage.periodicity == "custom":
        from . import schedules as S
        user = db.get(User, user_id) if user_id is not None else None
        totals = [S.completion(db, sd.stage, email, today, sid) for email, sid in S.participant_rows(db, sd.stage)
                  if user is not None and email == norm(user.email)]
        done, due = sum(x[0] for x in totals), sum(x[1] for x in totals)
        return (done, due, 0) if with_optional else (done, due)
    if sd.stage.periodicity == P.WEEKLY and sd.stage.due_weekday is not None:
        from . import weekly
        user = db.get(User, user_id) if user_id is not None else None
        # An invited respondent without a diary user yet is still expected every week (decision 18).
        done, due = weekly.completion(db, sd.stage, user.id if user is not None else None, today)
        if not with_optional:
            return done, due
        rows = weekly.user_entries(db, sd.stage, user.id) if user is not None else []
        opt = sum(1 for monday in weekly.expected_weeks(sd.stage, today)
                  if rows and weekly.off_kind(db, sd.stage, monday)
                  and weekly.week_entries(db, sd.stage, user.id, monday, rows))
        return done, due, opt
    if sd.stage.periodicity == P.FREE:
        return (0, 0, 0) if with_optional else (0, 0)
    filled = due = opt = 0
    by_period = stage_entries_by_period(db, sd.stage.id) if user_id is not None else {}
    for p, off, cancelled in period_flags(db, sd, today, tz, cal):
        if p.start > today:
            continue
        has = user_id is not None and (user_id, p.key) in by_period
        if off or (cancelled and not has):
            opt += 1 if (has and off) else 0
            continue
        state = cell_state(has, p, today)
        if has:
            filled += 1
        if state != CELL_OPEN:
            due += 1
    return (filled, due, opt) if with_optional else (filled, due)


def stage_fill_totals(db: Session, sd: C.StageDates, today: date, tz: ZoneInfo | None = None,
                      with_optional: bool = False):
    """(done, due[, optional_filled]) of a stage over its respondents (optional periods excluded)."""
    if sd.stage.archived_at is not None:
        return (0, 0, 0) if with_optional else (0, 0)
    if sd.stage.periodicity == "custom":
        from .schedules import stage_completion
        done, due = stage_completion(db, sd.stage, today)
        return (done, due, 0) if with_optional else (done, due)
    emails = _answering().answering_emails(db, sd.stage)
    users = respondent_users(db, emails)
    cal = calendar_for(db, sd.stage.campaign)
    done = due = opt = 0
    for e in emails:
        u = users[e]
        d, n, o = respondent_totals(db, sd, u.id if u else None, today, tz, cal, with_optional=True)
        done, due, opt = done + d, due + n, opt + o
    return (done, due, opt) if with_optional else (done, due)


def respondent_users(db: Session, emails: list[str]) -> dict[str, User | None]:
    users = {norm(u.email): u for u in db.scalars(select(User).where(func.lower(User.email).in_(
        [norm(e) for e in emails]))).all()} if emails else {}
    return {norm(e): users.get(norm(e)) for e in emails}


def cell_state(filled: bool, p: P.Period, today: date) -> str:
    if filled:
        return CELL_FILLED
    if p.end < today:
        return CELL_MISSED
    if p.start <= today <= p.end:
        return CELL_OPEN
    return CELL_UPCOMING


def stage_entries_by_period(db: Session, stage_id: int) -> dict[tuple[int, str], Entry]:
    out = {}
    entries = db.scalars(select(Entry).where(Entry.stage_id == stage_id).order_by(Entry.created_at, Entry.id)).all()
    for e in entries:
        out.setdefault((e.user_id, e.period_key), e)
    st = db.get(Stage, stage_id)
    if st is not None and st.periodicity in (P.ONCE, P.DAILY):
        # r16: entries stored under the frequency before a change answer the matching period (see matched_key);
        # an exact entry wins, then the latest matching one (same rule as period_entry).
        sd = C.stage_dates(st)
        for e in reversed(entries):
            key = matched_key(st, e, sd)
            if key is not None:
                out.setdefault((e.user_id, key), e)
    return out


def fill_grid(db: Session, sd: C.StageDates, today: date, tz: ZoneInfo, viewer_role: str, t, lang: str,
              settings, window_start: date | None = None) -> dict[str, Any]:
    """Remplissage table (screens 28–29; reader calendar 40–47; round 6: 88–161).

    Periodic stages: ``periods`` = [{key, start, end, current, future, done, n, off, off_title, n_opt}],
    ``rows`` = [{email, user_id, name, kind, role, cells: [{state, when, when_text, entry_id, off_title}], done,
    due, opt}], ``done``, ``due``, ``opt``. Cell states: filled | missed | open | upcoming | vac | ferie | absent
    (optional period, not filled) | cancel (after a cancellation, not filled). Optional periods and periods after a
    cancellation are excluded from due/done totals; ``opt`` counts answers given anyway in optional periods
    ("· +1 en vacances"). The absence category appears in ``off_title`` only for the admin and parents.
    Reader view (readers and parents with a grant): ``email``/``user_id``/``entry_id``/``when`` are None and
    ``when_text`` is the date only; rows are ordered by label with an opaque tie-break.
    Free stages (``free`` True): one column per ISO week from the stage start to today; cells
    {state: "count", count}; done/due are None. Rows of the reader view follow the anonymity rules."""
    from .anonymity import AnonCache, opaque_key, respondent_label
    from .roles import ADMIN, roles_map
    st = sd.stage
    reader = viewer_role in READ_ROLES
    show_cat = viewer_role in (ADMIN, PARENT)
    cache = AnonCache(db)

    def reader_subject_id(email: str, role: str) -> int | None:
        if not reader or role != TEACHER:
            return None
        from . import access
        subjects = access.teacher_subjects(db, st.campaign_id, email)
        return subjects[0].id if len(subjects) == 1 else None

    def row_key(r):  # readers: no name-based tie-break that could reveal who is behind a label
        return (r["name"].lower(), r.pop("_key"))
    rmap = roles_map(db)
    emails = _answering().answering_emails(db, st)
    users = respondent_users(db, emails)
    from baltcore_auth import Account
    names = {a.email: a.name for a in db.scalars(select(Account).where(Account.email.in_(emails))).all()} if emails else {}
    rows = []
    if st.periodicity == P.FREE:
        weeks, d = [], P.monday_of(sd.start)
        last = min(sd.end or today, today)
        while d <= last:
            weeks.append({"key": P.iso_week_key(d), "start": max(d, sd.start), "end": d + timedelta(days=6),
                          "current": d <= today <= d + timedelta(days=6), "future": False, "done": 0, "n": 0})
            d += timedelta(days=7)
        counts: dict[tuple[int, str], int] = {}
        for e in db.scalars(select(Entry).where(Entry.stage_id == st.id)).all():
            k = (e.user_id, P.iso_week_key(entry_day(e, tz)))
            counts[k] = counts.get(k, 0) + 1
        for email in emails:
            u = users[email]
            role = rmap.get(email, TEACHER)
            name = (u.name if u and u.name else names.get(email)) or email
            label, kind = respondent_label(db, name, email, role, viewer_role, t, lang, cache,
                                           reader_subject_id(email, role))
            cells = []
            for w in weeks:
                n = counts.get((u.id, w["key"]), 0) if u else 0
                w["done"] += n
                cells.append({"state": "count", "count": n})
            rows.append({"email": None if reader else email, "user_id": None if reader else (u.id if u else None),
                         "name": label, "kind": kind, "role": role, "cells": cells,
                         "done": sum(c["count"] for c in cells), "due": None, "opt": 0,
                         "_key": opaque_key(email) if reader else email})
        rows.sort(key=row_key)
        return {"stage": st, "dates": sd, "free": True, "periods": weeks, "rows": rows, "done": None, "due": None,
                "opt": 0}
    if st.periodicity == P.CUSTOM:
        from . import schedules as S
        # A selectable two-school-week window. The default contains the current
        # school week and the preceding one, as in catalog frame 274.
        default_start = P.monday_of(today) - timedelta(days=7)
        start = P.monday_of(window_start or default_start)
        end = start + timedelta(days=11)  # second Friday
        days = [start + timedelta(days=i) for i in range(12)
                if (start + timedelta(days=i)).weekday() < 5]
        cal = calendar_for(db, st.campaign)
        windows = []
        for offset in (-14, -7, 0, 7, 14):
            ws = default_start + timedelta(days=offset)
            we = ws + timedelta(days=11)
            windows.append({"key": ws.isoformat(), "start": ws, "end": we,
                            "current": ws <= today <= we})
        periods = []
        for day in days:
            off = cal.day_kind(day, school_days_only=True)
            off = off if off in ("ferie", "vac", "absent") else None
            periods.append({"key": day.isoformat(), "start": day, "end": day,
                            "weekday": day.weekday(), "current": day == today,
                            "future": day > today, "done": 0, "n": 0, "off": off,
                            "cancelled": False,
                            "off_title": cal.period_title(day, day, t, lang, show_cat, True) if off else "",
                            "n_opt": False})
        total_done = total_due = 0
        for email, subject_id in S.participant_rows(db, st):
            if email not in emails:
                continue
            u = users[email]
            from . import access
            member = access.membership(db, st.campaign_id, email)
            role = member.role if member is not None else rmap.get(email, TEACHER)
            name = (u.name if u and u.name else names.get(email)) or email
            label, kind = respondent_label(db, name, email, role, viewer_role, t, lang, cache,
                                           subject_id)
            cells, row_done, row_due = [], 0, 0
            subject = lists.valid_item(db, lists.SUBJECT, subject_id, allow_hidden=True) if subject_id else None
            schedule_versions = S.versions(db, st.id, email, subject_id)
            for period in periods:
                day = period["start"]
                version = next((v for v in reversed(schedule_versions) if v.effective_from <= day), None)
                planned = bool(version and day.weekday() in version.weekdays and
                               sd.start <= day <= (sd.end or day))
                done = n = 0
                when = None
                when_text = ""
                entry_id = None
                off_title = period["off_title"]
                if not planned:
                    state = "none"
                else:
                    possible_until = S.add_participant_school_days(
                        db, cal, st, email, subject_id, day, st.late_days)
                    expected = S.ExpectedDay(st, email, day, subject_id, version,
                                             possible_until, S.period_key(day, subject_id))
                    entry = S.entry_for(db, expected)
                    no_lesson = S.no_lesson_for(db, expected)
                    if period["off"]:
                        state = period["off"]
                    elif no_lesson is not None:
                        state = "no_lesson"
                    elif entry is not None:
                        state = CELL_FILLED
                        done = 1
                        when = to_local(entry.created_at, tz)
                        when_text = when.strftime("%d.%m.%Y" if reader else "%d.%m.%Y %H:%M")
                        entry_id = None if reader else entry.id
                    elif day > today:
                        state = CELL_UPCOMING
                    elif day == today:
                        state = CELL_OPEN
                    elif today <= possible_until:
                        state = "late"
                    else:
                        state = CELL_MISSED
                    if day <= today and not period["off"] and no_lesson is None:
                        n = 1
                        row_done += done
                        row_due += 1
                        period["done"] += done
                        period["n"] += 1
                cells.append({"state": state, "done": done, "n": n,
                              "when": None if reader else when, "when_text": when_text,
                              "entry_id": entry_id, "off_title": off_title})
            rows.append({"email": None if reader else email, "user_id": None if reader else (u.id if u else None),
                         "name": label, "kind": kind, "role": role, "subject": subject,
                         "subject_id": subject_id, "cells": cells,
                         "done": row_done, "due": row_due, "opt": 0,
                         "_key": (opaque_key(email) if reader else email, subject_id or 0)})
            total_done += row_done
            total_due += row_due
        rows.sort(key=row_key)
        return {"stage": st, "dates": sd, "free": False, "custom": True, "periods": periods, "rows": rows,
                "done": total_done, "due": total_due, "opt": 0,
                "window": {"key": start.isoformat(), "start": start, "end": end},
                "windows": windows, "footer_label_key": "r7c.fill.per_day",
                "total_unit_key": "r7c.fill.days"}
    cal = calendar_for(db, st.campaign)
    r12_weekly = st.periodicity == P.WEEKLY and st.due_weekday is not None
    periods = []
    for p, off, cancelled in period_flags(db, sd, today, tz, cal):
        periods.append({"key": p.key, "start": p.start, "end": p.end, "current": p.start <= today <= p.end,
                        "future": p.start > today, "done": 0, "n": 0, "off": off, "cancelled": cancelled,
                        "off_title": cal.period_title(p.start, p.end, t, lang, show_cat, bool(st.school_days_only))
                        if off else "", "n_opt": bool(off) and p.start <= today})
    by_period = stage_entries_by_period(db, st.id)
    if r12_weekly:
        from . import weekly
        by_period = {}
        for entry in db.scalars(select(Entry).where(Entry.stage_id == st.id)
                                .order_by(Entry.created_at, Entry.id)).all():
            parsed = weekly.parse_key(entry.period_key or "")
            if parsed is not None:
                by_period.setdefault((entry.user_id, weekly.week_key(weekly.monday_of(parsed[1]))), entry)
    tot_done = tot_due = tot_opt = 0
    week_rows: dict[str, list] = {}
    week_cal = cal
    for email in emails:
        u = users[email]
        role = rmap.get(email, TEACHER)
        name = (u.name if u and u.name else names.get(email)) or email
        label, kind = respondent_label(db, name, email, role, viewer_role, t, lang, cache,
                                       reader_subject_id(email, role))
        cells, done, due, opt = [], 0, 0, 0
        for p in periods:
            week_state = None
            if r12_weekly:
                if email not in week_rows:
                    week_rows[email] = weekly.user_entries(db, st, u.id if u else None)
                week_state = weekly.week_state(db, st, u.id if u else None, weekly.monday_of(p["start"]), today,
                                               rows=week_rows[email], cal=week_cal)
                e = week_state.entries[0] if week_state.entries else None
                state = {"done": CELL_FILLED, "due": CELL_OPEN, "overdue": CELL_OPEN,
                         "missed": CELL_MISSED, "upcoming": CELL_UPCOMING,
                         "off": CELL_UPCOMING}[week_state.state]
            else:
                e = by_period.get((u.id, p["key"])) if u else None
                state = cell_state(e is not None, P.Period(p["key"], p["start"], p["end"]), today)
            if e is None and p["off"]:
                state = p["off"]
            elif e is None and p["cancelled"]:
                state = CELL_CANCEL
            when = to_local(e.created_at, tz) if e else None
            # readers: date only, no exact time, no entry id (R5.7 review)
            cells.append({"state": state, "when": None if reader else when,
                          "when_text": "" if when is None else when.strftime("%d.%m.%Y" if reader else "%d.%m.%Y %H:%M"),
                          "entry_id": None if reader else (e.id if e else None), "off_title": p["off_title"],
                          "week_state": week_state,
                          "on_time": week_state.on_time if week_state is not None else None})
            if p["off"] or (week_state is not None and week_state.off) or (p["cancelled"] and e is None):
                if e is not None:
                    opt += 1
                continue
            counts_done = state == CELL_FILLED and (week_state is None or week_state.on_time)
            if counts_done:
                done += 1
                p["done"] += 1
            if r12_weekly and week_state is not None:
                counts_due = bool(week_state.entries) or week_state.due <= today
            else:
                counts_due = not p["future"] and state != CELL_OPEN
            if counts_due:
                due += 1
            if (counts_due if r12_weekly else not p["future"]):
                p["n"] += 1
        for p in periods:
            if p["off"] and u is not None and (u.id, p["key"]) in by_period:
                p["done"] += 1     # optional period: "N · facult." in the footer
        rows.append({"email": None if reader else email, "user_id": None if reader else (u.id if u else None),
                     "name": label, "kind": kind, "role": role, "cells": cells, "done": done, "due": due, "opt": opt,
                     "_key": opaque_key(email) if reader else email})
        tot_done += done
        tot_due += due
        tot_opt += opt
    rows.sort(key=row_key)
    return {"stage": st, "dates": sd, "free": False, "periods": periods, "rows": rows, "done": tot_done,
            "due": tot_due, "opt": tot_opt}


def campaign_fills(db: Session, campaign: Campaign, tz: ZoneInfo) -> dict[tuple[str, int, str], datetime]:
    """{(respondent e-mail, stage_id, period_key): first-save local datetime} for the timeline."""
    out = {}
    sids = [s.id for s in campaign.stages]
    if not sids:
        return out
    rows = db.execute(select(Entry, User.email).join(User, Entry.user_id == User.id)
                      .where(Entry.stage_id.in_(sids)).order_by(Entry.created_at)).all()
    for e, email in rows:
        out.setdefault((norm(email), e.stage_id, matched_key(e.stage, e) or e.period_key), to_local(e.created_at, tz))
    return out
