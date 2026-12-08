"""Schema additions for the Matrix and Duration question types."""
from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Engine

log = logging.getLogger(__name__)


def add_columns(engine: Engine) -> list[str]:
    added: list[str] = []
    with engine.begin() as conn:
        have = {row[1] for row in conn.execute(text("PRAGMA table_info(questions)"))}
        if not have:
            return added
        for name in ("matrix_rows", "matrix_columns", "scale_labels"):
            if name not in have:
                conn.execute(text(f"ALTER TABLE questions ADD COLUMN {name} JSON"))
                added.append(f"questions.{name}")
    if added:
        log.info("question-types migration: added columns %s", ", ".join(added))
    return added
