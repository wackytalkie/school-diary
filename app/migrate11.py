"""Round-11 invitation-link startup migration (idempotent)."""
from __future__ import annotations

from sqlalchemy import inspect, text

from .db import Base


def migrate(engine) -> None:
    Base.metadata.create_all(
        engine,
        tables=[Base.metadata.tables["invitation_links"], Base.metadata.tables["pending_joins"]],
        checkfirst=True,
    )
    columns = {row["name"] for row in inspect(engine).get_columns("project_members")}
    pending_columns = {row["name"] for row in inspect(engine).get_columns("pending_joins")}
    with engine.begin() as conn:
        if "joined_link_id" not in columns:
            conn.execute(text("ALTER TABLE project_members ADD COLUMN joined_link_id INTEGER NULL "
                              "REFERENCES invitation_links(id) ON DELETE SET NULL"))
        if "joined_at" not in columns:
            conn.execute(text("ALTER TABLE project_members ADD COLUMN joined_at DATETIME NULL"))
        if "apply_on_login" not in pending_columns:
            conn.execute(text("ALTER TABLE pending_joins ADD COLUMN apply_on_login BOOLEAN NOT NULL DEFAULT 0"))
        if "verify_token_id" not in pending_columns:
            conn.execute(text("ALTER TABLE pending_joins ADD COLUMN verify_token_id INTEGER NULL"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_project_members_joined_link_id "
                          "ON project_members (joined_link_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_pending_joins_verify_token_id "
                          "ON pending_joins (verify_token_id)"))
