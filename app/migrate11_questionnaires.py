"""Idempotent Round-11 questionnaire archive schema migration."""
from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Engine

log = logging.getLogger(__name__)

STAGE_COLUMNS = (
    ("archived_at", "DATETIME"),
    ("archived_by", "VARCHAR(320)"),
)


def add_columns(engine: Engine) -> list[str]:
    """Add nullable archive metadata before any Stage ORM query; safe on every startup."""
    added: list[str] = []
    with engine.begin() as conn:
        have = {row[1] for row in conn.execute(text("PRAGMA table_info(stages)"))}
        if have:
            for name, ddl in STAGE_COLUMNS:
                if name not in have:
                    conn.execute(text(f"ALTER TABLE stages ADD COLUMN {name} {ddl}"))
                    added.append(f"stages.{name}")
    if added:
        log.info("round-11 questionnaire migration: added %s", ", ".join(added))
    return added
