"""Idempotent Round-8 hierarchy and answer-semantics migration."""
from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .db import Base, Setting

log = logging.getLogger(__name__)

MIGRATION_KEY = "migration_r8_complete"

ALTER_COLUMNS = {
    "stages": (
        ("show_categories", "BOOLEAN NOT NULL DEFAULT 0"),
        ("show_groups", "BOOLEAN NOT NULL DEFAULT 0"),
    ),
    "questions": (
        ("category_id", "INTEGER REFERENCES question_categories(id)"),
        ("group_id", "INTEGER REFERENCES question_groups(id)"),
        ("allow_na", "BOOLEAN NOT NULL DEFAULT 0"),
        ("change_labels", "JSON"),
        ("unit_key", "VARCHAR(40)"),
        ("unit_labels", "JSON"),
        ("decimals", "INTEGER"),
    ),
}

NEW_TABLES = (
    "question_categories", "question_groups", "stage_categories", "stage_groups",
)


def add_columns(engine: Engine) -> list[str]:
    """Check before every ALTER and create all new Round-8 tables."""
    added: list[str] = []
    # Partially upgraded databases may not yet have the referenced tables.
    Base.metadata.create_all(engine, tables=[Base.metadata.tables[name] for name in NEW_TABLES],
                             checkfirst=True)
    with engine.begin() as conn:
        for table, columns in ALTER_COLUMNS.items():
            have = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            if not have:
                continue
            for name, ddl in columns:
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
                    added.append(f"{table}.{name}")
    if added:
        log.info("round-8 migration: added columns %s", ", ".join(added))
    return added


def migrate(db: Session) -> dict[str, int]:
    """Backfill compatibility defaults and write the completion marker atomically.

    Existing questions deliberately remain at questionnaire level.  SQL column
    defaults already encode the flat display and ``allow_na=False`` behavior;
    the explicit updates also repair rows from a partially applied migration.
    """
    stats = {"stages": 0, "questions": 0, "marker": 0}
    marker = db.get(Setting, MIGRATION_KEY)
    if marker is not None and marker.value == "1":
        return stats
    stages = db.execute(text(
        "UPDATE stages SET show_categories = 0, show_groups = 0 "
        "WHERE show_categories IS NULL OR show_groups IS NULL"
    ))
    questions = db.execute(text(
        "UPDATE questions SET allow_na = 0 WHERE allow_na IS NULL"
    ))
    stats["stages"] = stages.rowcount or 0
    stats["questions"] = questions.rowcount or 0
    if marker is None:
        db.add(Setting(key=MIGRATION_KEY, value="1"))
    else:
        marker.value = "1"
    stats["marker"] = 1
    db.flush()
    return stats
