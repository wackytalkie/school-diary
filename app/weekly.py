"""Round-12 weekly-questionnaire engine.

One expected unit is an ISO week, but a respondent may store one day entry per
calendar day plus one whole-week summary.  All grouping, due/catch-up rules and
completion accounting live here so routes, reminders and reports use the same
definition.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import event, select
from sqlalchemy.orm import Session
from .db import Entry, Stage, User
from .views import to_local

SCOPE_DAY, SCOPE_WEEK = "day", "week"
MODE_CHOICE, MODE_DAY, MODE_WEEK = "choice", "day", "week"

_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_WEEK_RE = re.compile(r"(\d{4})-W(\d{2})\Z")
_VILNIUS = ZoneInfo("Europe/Vilnius")
_CATCHUP_WEEKS_BACK = 6          # how far back an open catch-up is looked for


def _bounds(stage) -> tuple[date | None, date | None]:
    """Effective bounds, including the legacy sequential-start fallback."""
    start = getattr(stage, "start_date", None)
    end = getattr(stage, "end_date", None)
    if start is None and getattr(stage, "campaign", None) is not None:
        from .campaigns import stage_dates
        try:
            scheduled = stage_dates(stage)
        except (StopIteration, ValueError):
            pass
        else:
            start, end = scheduled.start, scheduled.end
    return start, end


def is_weekly(stage) -> bool:
    return getattr(stage, "periodicity", None) == "weekly"


def monday_of(day: date) -> date:
    return day - timedelta(days=day.weekday())


def day_key(day: date) -> str:
    return day.isoformat()


def week_key(monday: date) -> str:
    monday = monday_of(monday)
    year, week, _weekday = monday.isocalendar()
    return f"{year}-W{week:02d}"


def parse_key(key: str) -> tuple[str, date, date] | None:
    """Parse an R12 day or ISO-week key, rejecting non-canonical lookalikes."""
    if not isinstance(key, str):
        return None
    if _DAY_RE.fullmatch(key):
        try:
            day = date.fromisoformat(key)
        except ValueError:
            return None
        return SCOPE_DAY, day, day
    match = _WEEK_RE.fullmatch(key)
    if match:
        try:
            monday = date.fromisocalendar(int(match.group(1)), int(match.group(2)), 1)
        except ValueError:
            return None
        if week_key(monday) != key:
            return None
        return SCOPE_WEEK, monday, monday + timedelta(days=6)
    return None


def due_date(stage, monday: date) -> date:
    raw = getattr(stage, "due_weekday", None)
    weekday = raw if isinstance(raw, int) and 0 <= raw <= 6 else 4
    return monday_of(monday) + timedelta(days=weekday)


_CAL_KEY = "r12_weekly_calendars"


def _calendar(db, stage):
    """The project's school calendar, loaded once per DB session until the next flush.

    Weekly pages walk many weeks and entries; without this every week reloaded the same holidays and
    absences.  Any flush (a new absence, a changed holiday series) drops the memo, so writes are always seen."""
    from .offdays import calendar_for
    memo = db.info.setdefault(_CAL_KEY, {})
    key = stage.campaign_id
    if key not in memo:
        memo[key] = calendar_for(db, stage.campaign)
    return memo[key]


def _forget_calendars(session, *_args):
    session.info.pop(_CAL_KEY, None)


# A new transaction, a flush or a rollback drops the memo: it never outlives what the session can see.
for _name in ("after_begin", "after_flush", "after_soft_rollback"):
    event.listen(Session, _name, _forget_calendars)


def _week_span(stage, monday: date) -> tuple[date, date]:
    """The days of this ISO week that belong to the questionnaire."""
    monday = monday_of(monday)
    start, end = _bounds(stage)
    first = max(monday, start) if start is not None else monday
    last = min(monday + timedelta(days=6), end) if end is not None else monday + timedelta(days=6)
    return first, last


def off_kind(db, stage, monday: date, cal=None) -> str | None:
    """'vac' | 'ferie' | 'absent' when the week has no school day at all (holidays, breaks or the
    student's absence): such a week is optional — no reminder, not expected in completion."""
    from .offdays import period_optional
    first, last = _week_span(stage, monday)
    if first > last:
        return None
    if stage.school_days_only and all((first + timedelta(days=i)).weekday() >= 5
                                      for i in range((last - first).days + 1)):
        return "weekend"          # a partial first/last week made only of Saturday/Sunday
    return period_optional(cal or _calendar(db, stage), stage, first, last)


def effective_due(db, stage, monday: date, email: str | None = None, cal=None) -> date:
    """The due day, moved to the nearest school day of the week when it falls on a day off:
    the first school day after it, else the last one before it (unchanged in an off week)."""
    from .schedules import participant_school_day
    cal = cal or _calendar(db, stage)
    due = due_date(stage, monday)
    first, last = _week_span(stage, monday)
    if first <= last:
        # Partial first/last week: the due day never falls before the start or after the end.
        due = min(max(due, first), last)
    if participant_school_day(db, cal, stage, email or "", None, due):
        return due
    day = due + timedelta(days=1)
    while day <= last:
        if participant_school_day(db, cal, stage, email or "", None, day):
            return day
        day += timedelta(days=1)
    day = due - timedelta(days=1)
    while day >= first:
        if participant_school_day(db, cal, stage, email or "", None, day):
            return day
        day -= timedelta(days=1)
    return due


def catchup_end(db, stage, monday: date, email: str | None = None, cal=None) -> date:
    """Due day plus ``late_days`` participant school days.

    Weekly questionnaires are not subject-specific, so this deliberately uses
    the custom-schedule school-day engine with ``subject_id=None``.  That keeps
    weekends, public/school holidays and the student's absences identical.
    """
    from .schedules import add_participant_school_days

    cal = cal or _calendar(db, stage)
    due = effective_due(db, stage, monday, email, cal)
    return add_participant_school_days(
        db, cal, stage, email or "", None,
        due, max(0, int(getattr(stage, "late_days", 0) or 0)),
    )


@dataclass(frozen=True)
class Choice:
    scope: str
    start: date
    end: date
    key: str
    taken: bool
    today: bool
    this_week: bool


def choices(db, stage, user_id: int, today: date) -> dict[str, list[Choice]]:
    out: dict[str, list[Choice]] = {SCOPE_DAY: [], SCOPE_WEEK: []}
    stage_start, configured_end = _bounds(stage)
    if not is_weekly(stage) or stage_start is None:
        return out
    mode = getattr(stage, "period_mode", MODE_CHOICE)
    if mode not in (MODE_CHOICE, MODE_DAY, MODE_WEEK):
        mode = MODE_CHOICE
    back = max(0, int(getattr(stage, "max_days_back", 14) or 0))
    floor = today - timedelta(days=back)
    stage_end = configured_end or today
    taken = set(db.scalars(select(Entry.period_key).where(
        Entry.stage_id == stage.id, Entry.user_id == user_id)).all()) if user_id is not None else set()
    current_monday = monday_of(today)

    if mode in (MODE_CHOICE, MODE_DAY):
        first, last = max(stage_start, floor), min(today, stage_end)
        if first <= last:
            day = last
            while day >= first:
                key = day_key(day)
                out[SCOPE_DAY].append(Choice(
                    SCOPE_DAY, day, day, key, key in taken, day == today,
                    monday_of(day) == current_monday,
                ))
                day -= timedelta(days=1)

    if mode in (MODE_CHOICE, MODE_WEEK):
        monday = current_monday
        while monday == current_monday or monday >= floor:   # the current week is always offered
            sunday = monday + timedelta(days=6)
            if monday <= stage_end and sunday >= stage_start:
                key = week_key(monday)
                out[SCOPE_WEEK].append(Choice(
                    SCOPE_WEEK, monday, sunday, key, key in taken, False,
                    monday == current_monday,
                ))
            monday -= timedelta(days=7)
    return out


def user_entries(db, stage, user_id: int | None) -> list[Entry]:
    """Every questionnaire of one respondent for ``stage``, oldest first (load once, pass as ``rows``)."""
    if user_id is None:
        return []
    return list(db.scalars(select(Entry).where(
        Entry.stage_id == stage.id, Entry.user_id == user_id
    ).order_by(Entry.created_at, Entry.id)).all())


def week_entries(db, stage, user_id: int | None, monday: date, rows: list[Entry] | None = None) -> list[Entry]:
    target = monday_of(monday)
    if user_id is None:
        return []
    if rows is None:
        rows = user_entries(db, stage, user_id)
    return [entry for entry in rows
            if (parsed := parse_key(entry.period_key or "")) is not None
            and monday_of(parsed[1]) == target]


@dataclass(frozen=True)
class WeekState:
    monday: date
    sunday: date
    due: date
    until: date
    state: str
    entries: list[Entry]
    sent_today: Entry | None
    on_time: bool
    off: str | None = None      # the whole week is off (holidays/absence): optional, never expected


def sent_day(entry: Entry) -> date:
    """The Vilnius day a questionnaire was sent."""
    return _sent_day(entry)


def _sent_day(entry: Entry) -> date:
    return to_local(entry.created_at, _VILNIUS).date()


def week_state(db, stage, user_id: int | None, monday: date, today: date, *,
               rows: list[Entry] | None = None, cal=None) -> WeekState:
    """``rows`` (all of this respondent's entries for the stage) and ``cal`` may be passed by callers that
    walk many weeks, so each week does not reload them."""
    monday = monday_of(monday)
    sunday = monday + timedelta(days=6)
    entries = week_entries(db, stage, user_id, monday, rows)
    user = db.get(User, user_id) if user_id is not None else None
    email = user.email if user is not None else None
    cal = cal or _calendar(db, stage)
    off = off_kind(db, stage, monday, cal)
    due = effective_due(db, stage, monday, email, cal)
    until = catchup_end(db, stage, monday, email, cal)
    sent_today = next((entry for entry in reversed(entries) if _sent_day(entry) == today), None)
    on_time = any(_sent_day(entry) <= until for entry in entries)
    if entries:
        state = "done"
    elif off:
        state = "off"
    elif today < due:
        state = "upcoming"
    elif today == due:
        state = "due"
    elif today <= until:
        state = "overdue"
    else:
        state = "missed"
    return WeekState(monday, sunday, due, until, state, entries, sent_today, on_time, off)


def _overlaps_stage(stage, monday: date) -> bool:
    stage_start, stage_end = _bounds(stage)
    if stage_start is None:
        return False
    return monday <= (stage_end or date.max) and monday + timedelta(days=6) >= stage_start


def today_states(db, stage, user_id: int, today: date) -> list[WeekState]:
    stage_start, _stage_end = _bounds(stage)
    if not is_weekly(stage) or stage_start is None:
        return []
    current = monday_of(today)
    out: list[WeekState] = []
    rows, cal = user_entries(db, stage, user_id), _calendar(db, stage)
    # Earlier weeks whose catch-up is still open (a break can stretch it over several weeks).
    for back in range(_CATCHUP_WEEKS_BACK, 0, -1):
        previous = current - timedelta(days=7 * back)
        if not _overlaps_stage(stage, previous):
            continue
        prior = week_state(db, stage, user_id, previous, today, rows=rows, cal=cal)
        if (not prior.entries and not prior.off and today <= prior.until) or prior.sent_today is not None:
            out.append(prior)         # still to send, or just sent today: "Sent today" + View until the day ends
    if _overlaps_stage(stage, current):
        out.append(week_state(db, stage, user_id, current, today, rows=rows, cal=cal))
    return out


def is_late(db, entry) -> bool:
    parsed = parse_key(entry.period_key or "")
    stage = entry.stage or db.get(Stage, entry.stage_id)
    if parsed is None or stage is None or not is_weekly(stage):
        return False
    if off_kind(db, stage, monday_of(parsed[1])):
        return False                  # an optional (off) week has no deadline
    email = entry.user.email if entry.user is not None else None
    return _sent_day(entry) > catchup_end(db, stage, monday_of(parsed[1]), email)


def edit_deadline(db, entry) -> date:
    parsed = parse_key(entry.period_key or "")
    if parsed is None:
        raise ValueError("entry does not have a weekly key")
    scope, start, _end = parsed
    sent = _sent_day(entry)
    if scope == SCOPE_DAY:
        return max(start, sent)
    stage = entry.stage or db.get(Stage, entry.stage_id)
    if stage is None:
        return sent
    email = entry.user.email if entry.user is not None else None
    return max(catchup_end(db, stage, start, email), sent)


def completion(db, stage, user_id: int | None, today: date) -> tuple[int, int]:
    done = expected = 0
    rows, cal = user_entries(db, stage, user_id), _calendar(db, stage)
    for monday in expected_weeks(stage, today):
        state = week_state(db, stage, user_id, monday, today, rows=rows, cal=cal)
        if state.off:
            continue                  # an off week is optional: never expected, never counted
        # A voluntarily early questionnaire makes the week part of completion;
        # otherwise it becomes expected on its configured due day.
        if state.entries or state.due <= today:
            expected += 1
            done += int(state.on_time)
    return done, expected


def expected_weeks(stage, until: date | None = None) -> list[date]:
    stage_start, stage_end = _bounds(stage)
    if not is_weekly(stage) or stage_start is None:
        return []
    last = stage_end if until is None else min(stage_end or until, until)
    if last is None or last < stage_start:
        return []
    monday = monday_of(stage_start)
    out: list[date] = []
    while monday <= last:
        if monday + timedelta(days=6) >= stage_start:
            out.append(monday)
        monday += timedelta(days=7)
    return out
