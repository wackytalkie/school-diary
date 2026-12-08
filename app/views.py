"""Local-time helpers and the legacy entry view model (entry delete confirmation page)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from .db import Entry
from .questions import answers_display


def to_local(dt: datetime | None, tz: ZoneInfo) -> datetime | None:
    """Stored naive-UTC (or aware) datetime -> aware local datetime."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz)


@dataclass
class EntryView:
    id: int
    created_local: datetime
    updated_local: datetime | None
    answers_display: list[tuple[str, str]]
    day: date
    answers: dict = field(default_factory=dict)


def entry_view(entry: Entry, questions: list[dict], lang: str, t, tz: ZoneInfo) -> EntryView:
    created = to_local(entry.created_at, tz)
    updated = None
    if entry.updated_at is not None and entry.updated_at != entry.created_at:
        updated = to_local(entry.updated_at, tz)
    return EntryView(
        id=entry.id,
        created_local=created,
        updated_local=updated,
        answers_display=answers_display(questions, entry.answers or {}, lang, t),
        day=created.date(),
        answers=dict(entry.answers or {}),
    )
