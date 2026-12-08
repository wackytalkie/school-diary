"""Idempotent Round-14 pending-join token-identity migration."""
from __future__ import annotations

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine


def migrate(engine: Engine) -> list[str]:
    """Keep every verify token issued by one pending join.

    Existing rows deliberately start with an empty set: their historical
    single ``verify_token_id`` says which token was last issued, not that it
    was the token the address owner consumed, so treating it as proof would
    weaken the anti-hijack boundary.
    """
    if not inspect(engine).has_table("pending_joins"):
        return []
    columns = {row["name"] for row in inspect(engine).get_columns("pending_joins")}
    if "verify_token_ids" in columns:
        return []
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE pending_joins ADD COLUMN verify_token_ids JSON NOT NULL DEFAULT '[]'"
        ))
    return ["pending_joins.verify_token_ids"]
