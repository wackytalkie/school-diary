"""View models for templates: EntryView, TeacherView, day grouping in local time."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from itertools import groupby
from zoneinfo import ZoneInfo

from .db import Entry, User
from .questions import answers_display


def to_local(dt: datetime | None, tz: ZoneInfo) -> datetime | None:
    """Stored naive-UTC (or aware) datetime -> aware local datetime."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz)


def local_day(dt: datetime, tz: ZoneInfo) -> date:
    return to_local(dt, tz).date()


def day_bounds_utc(day_from: date | None, day_to: date | None, tz: ZoneInfo) -> tuple[datetime | None, datetime | None]:
    """Inclusive local-date range -> naive UTC [start, end) bounds."""
    start = end = None
    if day_from is not None:
        start = datetime.combine(day_from, time(0), tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
    if day_to is not None:
        nxt = day_to + timedelta(days=1)
        end = datetime.combine(nxt, time(0), tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
    return start, end


@dataclass
class TeacherView:
    id: int
    email: str
    name: str


@dataclass
class EntryView:
    id: int
    created_local: datetime
    updated_local: datetime | None
    answers_display: list[tuple[str, str]]
    day: date
    teacher: TeacherView | None = None
    answers: dict = field(default_factory=dict)


def entry_view(entry: Entry, questions: list[dict], lang: str, t, tz: ZoneInfo, with_teacher: bool = False) -> EntryView:
    created = to_local(entry.created_at, tz)
    updated = None
    if entry.updated_at is not None and entry.updated_at != entry.created_at:
        updated = to_local(entry.updated_at, tz)
    teacher = None
    if with_teacher and entry.user is not None:
        teacher = TeacherView(entry.user.id, entry.user.email, entry.user.name)
    return EntryView(
        id=entry.id,
        created_local=created,
        updated_local=updated,
        answers_display=answers_display(questions, entry.answers or {}, lang, t),
        day=created.date(),
        teacher=teacher,
        answers=dict(entry.answers or {}),
    )


def group_by_day(views: list[EntryView]) -> list[tuple[date, list[EntryView]]]:
    """Newest day first; within a day newest entry first."""
    ordered = sorted(views, key=lambda v: (v.created_local, v.id), reverse=True)
    return [(day, list(items)) for day, items in groupby(ordered, key=lambda v: v.day)]


def group_by_teacher_day(views: list[EntryView]) -> list[tuple[TeacherView, list[tuple[date, list[EntryView]]]]]:
    """Teachers ordered by email; each with their entries grouped by day."""
    by_teacher: dict[int, list[EntryView]] = {}
    teachers: dict[int, TeacherView] = {}
    for v in views:
        assert v.teacher is not None
        by_teacher.setdefault(v.teacher.id, []).append(v)
        teachers[v.teacher.id] = v.teacher
    order = sorted(teachers.values(), key=lambda tv: tv.email)
    return [(tv, group_by_day(by_teacher[tv.id])) for tv in order]


def teacher_view(user: User) -> TeacherView:
    return TeacherView(user.id, user.email, user.name)
