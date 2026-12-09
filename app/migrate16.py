"""Idempotent Round-16 activity-log schema migration.

``db.make_sessionmaker`` runs ``Base.metadata.create_all`` first, so on a normal start the table and its indexes
already exist and this only reports ``[]``. It repairs two cases: a database whose ``audit_events`` table is missing
(created from the ORM definition, the single source of the schema) and a partly built table (missing columns are
added). r16 w6 (review 17): every NOT NULL column added by ALTER carries a default, because SQLite refuses
``ADD COLUMN ... NOT NULL`` without one; rows that existed before keep that default.
"""
from __future__ import annotations

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from .db import AuditEvent


_COLUMNS = {
    "occurred_at": "DATETIME NOT NULL DEFAULT '1970-01-01 00:00:00'",
    "actor_email": "VARCHAR(320)",
    "actor_kind": "VARCHAR(8) NOT NULL DEFAULT 'user'",
    "action": "VARCHAR(96) NOT NULL DEFAULT 'system.legacy'",
    "object_type": "VARCHAR(48)",
    "object_id": "VARCHAR(96)",
    "object_label": "VARCHAR(300)",
    "project_id": "INTEGER",
    "result": "VARCHAR(8) NOT NULL DEFAULT 'ok'",
    "ip": "VARCHAR(45)",
    "changes": "JSON",
    "meta": "JSON",
}

_INDEXES = {
    "ix_audit_occurred_id": "occurred_at, id",
    "ix_audit_project_occurred": "project_id, occurred_at",
    "ix_audit_action_occurred": "action, occurred_at",
    "ix_audit_actor_occurred": "actor_email, occurred_at",
    "ix_audit_result_occurred": "result, occurred_at",
}


def migrate(engine: Engine) -> list[str]:
    """Create/repair the additive audit schema; safe on every startup."""
    applied: list[str] = []
    if not inspect(engine).has_table("audit_events"):
        AuditEvent.__table__.create(engine)          # columns, checks and indexes exactly as the ORM declares them
        applied.append("audit_events")
    else:
        columns = {row["name"] for row in inspect(engine).get_columns("audit_events")}
        with engine.begin() as conn:
            for name, declaration in _COLUMNS.items():
                if name not in columns:
                    conn.execute(text(f"ALTER TABLE audit_events ADD COLUMN {name} {declaration}"))
                    applied.append(f"audit_events.{name}")

    existing = {row["name"] for row in inspect(engine).get_indexes("audit_events")}
    with engine.begin() as conn:
        for name, columns in _INDEXES.items():
            if name not in existing:
                conn.execute(text(f"CREATE INDEX {name} ON audit_events ({columns})"))
                applied.append(name)
    return applied
