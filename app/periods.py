"""Periods of a stage (R5.4): pure date arithmetic in Europe/Vilnius, no DB access.

All period boundaries are *local calendar dates* (inclusive). A period ends at 23:59:59.999 local time on its
last day; :func:`end_utc` / :func:`start_utc` turn that into naive UTC instants with the real offset of that day
(DST safe: the zone database decides whether the day has 23, 24 or 25 hours).

Period keys (stored in ``entries.period_key``):

* ``once``          — one period = the whole stage;
* ``YYYY-MM-DD``    — daily (only Mon–Fri when ``school_days_only``);
* ``YYYY-Www``      — weekly, ISO week (Monday–Sunday) clipped to the stage, ISO *year* (2027-01-01 → 2026-W53);
* ``free``          — no period (unlimited entries).

Answers are accepted on any day of an open period and stay editable until its last day 23:59 (assumption 5,
changed by the owner: "Jours d'école uniquement" only removes Saturday/Sunday periods of DAILY stages; weekly
stages accept answers until Sunday 23:59 and are reminded on Friday 16:00).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

ONCE, DAILY, WEEKLY, FREE, CUSTOM = "once", "daily", "weekly", "free", "custom"
PERIODICITIES = (ONCE, DAILY, WEEKLY, FREE, CUSTOM)
FREE_KEY = "free"
ONCE_KEY = "once"

REMINDER_TIME = time(16, 0)      # R5.5: reminders at 16:00 local
DIGEST_TIME = time(8, 0)         # admin digest: Monday 08:00 local
ONCE_REMINDER_DAYS_BEFORE = 2


def effective_reminder_time(questionnaire) -> time:
    """Questionnaire-local reminder time, falling back to the product default."""
    raw = getattr(questionnaire, "reminder_time", None)
    if raw is None:
        return REMINDER_TIME
    try:
        parsed = time.fromisoformat(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_reminder_time") from exc
    if raw != parsed.strftime("%H:%M"):
        raise ValueError("invalid_reminder_time")
    return parsed


@dataclass(frozen=True)
class Period:
    key: str
    start: date   # first local day (inclusive)
    end: date     # last local day (inclusive)

    def contains(self, day: date) -> bool:
        return self.start <= day <= self.end


# --------------------------------------------------------------------------- time helpers

def local_now(now_utc: datetime, tz: ZoneInfo) -> datetime:
    """Naive-UTC (or aware) instant -> aware local datetime."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(tz)


def local_today(now_utc: datetime, tz: ZoneInfo) -> date:
    return local_now(now_utc, tz).date()


def at_local(day: date, t: time, tz: ZoneInfo) -> datetime:
    """Local wall-clock time on ``day`` -> naive UTC. Non-existent times (DST gap) are shifted forward by the
    zone rules (fold=0), which is what we want for 16:00 / 08:00 anyway (never in the gap in Vilnius)."""
    return datetime.combine(day, t, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)


def start_utc(day: date, tz: ZoneInfo) -> datetime:
    """Local midnight starting ``day`` as naive UTC."""
    return at_local(day, time(0), tz)


def end_utc(day: date, tz: ZoneInfo) -> datetime:
    """Exclusive end of local ``day`` (= next local midnight) as naive UTC."""
    return at_local(day + timedelta(days=1), time(0), tz)


def is_school_day(day: date) -> bool:
    return day.weekday() < 5


def iso_week_key(day: date) -> str:
    y, w, _ = day.isocalendar()
    return f"{y}-W{w:02d}"


def monday_of(day: date) -> date:
    return day - timedelta(days=day.weekday())


def parse_week_key(key: str) -> date:
    """'2026-W53' -> Monday of that ISO week."""
    y, w = key.split("-W")
    return date.fromisocalendar(int(y), int(w), 1)


# --------------------------------------------------------------------------- stage periods

def stage_periods(start: date, end: date | None, periodicity: str, school_days_only: bool = False,
                  until: date | None = None) -> list[Period]:
    """All periods of a stage in order. ``free`` → []. Open-ended stages (end None) need ``until``
    (periods are generated up to that day) — only meaningful for daily/weekly; once requires an end."""
    if periodicity in (FREE, CUSTOM):
        return []
    last = end if end is not None else until
    if last is None or last < start:
        return []
    if periodicity == ONCE:
        return [Period(ONCE_KEY, start, last)]
    out: list[Period] = []
    if periodicity == WEEKLY:
        d = monday_of(start)
        while d <= last:
            week_end = d + timedelta(days=6)
            out.append(Period(iso_week_key(d), max(d, start), min(week_end, end) if end is not None else week_end))
            d += timedelta(days=7)
        return out
    if periodicity == DAILY:
        d = start
        while d <= last:
            if not (school_days_only and not is_school_day(d)):
                out.append(Period(d.isoformat(), d, d))
            d += timedelta(days=1)
        return out
    raise ValueError(f"unknown periodicity {periodicity!r}")


def period_at(start: date, end: date | None, periodicity: str, school_days_only: bool, day: date) -> Period | None:
    """The period containing local ``day`` (None outside the stage, on a weekend of a school-days daily stage,
    or for free stages)."""
    if periodicity in (FREE, CUSTOM) or day < start or (end is not None and day > end):
        return None
    if periodicity == ONCE:
        return Period(ONCE_KEY, start, end) if end is not None else None
    if periodicity == WEEKLY:
        mon = monday_of(day)
        last = mon + timedelta(days=6)
        return Period(iso_week_key(day), max(mon, start), min(last, end) if end is not None else last)
    if periodicity == DAILY:
        if school_days_only and not is_school_day(day):
            return None
        return Period(day.isoformat(), day, day)
    raise ValueError(f"unknown periodicity {periodicity!r}")


def period_by_key(start: date, end: date | None, periodicity: str, school_days_only: bool, key: str) -> Period | None:
    try:
        if periodicity == ONCE and key == ONCE_KEY:
            return period_at(start, end, periodicity, school_days_only, start)
        if periodicity == WEEKLY:
            mon = parse_week_key(key)
            return period_at(start, end, periodicity, school_days_only, max(mon, start)) \
                if mon <= (end or mon) and mon + timedelta(days=6) >= start else None
        if periodicity == DAILY:
            return period_at(start, end, periodicity, school_days_only, date.fromisoformat(key))
    except (ValueError, IndexError):
        return None
    return None


def reminder_day(period: Period, periodicity: str) -> date | None:
    """R5.5: daily → the day itself; weekly → Friday of the week (or the period's last day if the stage ends
    earlier in that week; Friday clipped to the period start if the period starts on the weekend);
    once → 2 days before the end (never before the start)."""
    if periodicity == DAILY:
        return period.start
    if periodicity == WEEKLY:
        friday = monday_of(period.start) + timedelta(days=4)
        return min(max(friday, period.start), period.end)
    if periodicity == ONCE:
        return max(period.end - timedelta(days=ONCE_REMINDER_DAYS_BEFORE), period.start)
    return None
