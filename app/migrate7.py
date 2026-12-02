"""Idempotent round-7 schema/data migration.

Existing stage starts are materialised using the old sequential rule before round-7 date logic is used.
The legacy single default subject becomes the first item of the teacher's administrator-managed subject list.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .db import AccountPref, AccountSubject, Campaign, Stage

log = logging.getLogger(__name__)

STAGE_COLUMNS = (
    ("start_date", "DATE"),
    ("late_days", "INTEGER NOT NULL DEFAULT 3"),
    ("max_reminders", "INTEGER NOT NULL DEFAULT 2"),
)


def add_columns(engine: Engine) -> list[str]:
    """Add columns to the pre-round-7 ``stages`` table; new tables come from ``create_all``."""
    added: list[str] = []
    with engine.begin() as conn:
        have = {row[1] for row in conn.execute(text("PRAGMA table_info(stages)"))}
        if have:
            for name, ddl in STAGE_COLUMNS:
                if name not in have:
                    conn.execute(text(f"ALTER TABLE stages ADD COLUMN {name} {ddl}"))
                    added.append(f"stages.{name}")
    if added:
        log.info("round-7 migration: added columns %s", ", ".join(added))
    return added


def migrate(db: Session) -> dict[str, int]:
    """Materialise starts and migrate default subjects. Safe to run repeatedly; caller may have a transaction."""
    stats = {"starts_materialised": 0, "subjects_migrated": 0}
    for campaign in db.scalars(select(Campaign).order_by(Campaign.id)).all():
        cursor = campaign.start_date
        # This is deliberately the pre-R7 order/rule. Never use campaigns.schedule here.
        for stage in sorted(campaign.stages, key=lambda s: (s.position, s.id)):
            if stage.start_date is None:
                stage.start_date = cursor
                stats["starts_materialised"] += 1
            cursor = (stage.end_date or cursor)
            cursor += timedelta(days=1)
    for pref in db.scalars(select(AccountPref).where(AccountPref.default_subject_id.is_not(None))).all():
        email = pref.email.strip().lower()
        if db.get(AccountSubject, (email, pref.default_subject_id)) is None:
            # Preserve any already assigned list and make the old default the first item.
            rows = list(db.scalars(select(AccountSubject).where(AccountSubject.email == email)
                                   .order_by(AccountSubject.position, AccountSubject.subject_id)).all())
            for row in reversed(rows):
                row.position += 1
            db.flush()
            db.add(AccountSubject(email=email, subject_id=pref.default_subject_id, position=1))
            stats["subjects_migrated"] += 1
    db.flush()
    return stats
