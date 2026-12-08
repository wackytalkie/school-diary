"""Idempotent Round-12 weekly-questionnaire schema migration."""
from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Engine

log = logging.getLogger(__name__)

STAGE_COLUMNS = (
    ("due_weekday", "INTEGER"),
    ("period_mode", "VARCHAR(8) NOT NULL DEFAULT 'choice'"),
    ("max_days_back", "INTEGER NOT NULL DEFAULT 14"),
)


def migrate(engine: Engine) -> list[str]:
    """Add and backfill the three stage-owned settings, safely on every startup.

    Backfill is tied to adding each column so a later startup never overwrites
    an administrator's value.  SQLite applies the declared defaults to old
    rows for ``period_mode`` and ``max_days_back``; the latter is then replaced
    by the first date question's old setting when that setting exists.
    """
    added: list[str] = []
    with engine.begin() as conn:
        have = {row[1] for row in conn.execute(text("PRAGMA table_info(stages)"))}
        if not have:
            return added
        for name, ddl in STAGE_COLUMNS:
            if name not in have:
                conn.execute(text(f"ALTER TABLE stages ADD COLUMN {name} {ddl}"))
                added.append(f"stages.{name}")
        if "stages.due_weekday" in added:
            # strftime('%w'): Sunday=0 ... Saturday=6; convert to Monday=0.
            conn.execute(text(
                "UPDATE stages SET due_weekday = CASE "
                "WHEN periodicity = 'weekly' AND start_date IS NOT NULL "
                "THEN (CAST(strftime('%w', start_date) AS INTEGER) + 6) % 7 "
                "ELSE 4 END"
            ))
        if "stages.max_days_back" in added:
            conn.execute(text(
                "UPDATE stages SET max_days_back = COALESCE(("
                "SELECT q.max_days_back FROM questions q "
                "WHERE q.stage_id = stages.id AND q.type = 'date' "
                "ORDER BY q.position, q.id LIMIT 1), 14)"
            ))
    if added:
        log.info("round-12 migration: added/backfilled %s", ", ".join(added))
    return added
