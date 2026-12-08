"""Idempotent Round-9 core schema migration."""
from __future__ import annotations

import logging
import re

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from .db import Base, Setting

log = logging.getLogger(__name__)

MIGRATION_KEY = "migration_r9_complete"
MIGRATION_B_KEY = "migration_r9b_complete"

ALTER_COLUMNS = {
    "campaigns": (("end_date", "DATE"), ("archived_at", "DATETIME"), ("archived_by", "VARCHAR(320)")),
    "absences": (("note", "TEXT CHECK (note IS NULL OR length(note) <= 300)"),),
    "stages": (
        ("setup_state", "VARCHAR(16) NOT NULL DEFAULT 'ready'"),
        ("wizard_step", "INTEGER NOT NULL DEFAULT 1"),
        ("reminder_time", "VARCHAR(5) CHECK (reminder_time IS NULL OR "
         "(length(reminder_time) = 5 AND reminder_time GLOB '[0-2][0-9]:[0-5][0-9]' "
         "AND CAST(substr(reminder_time, 1, 2) AS INTEGER) BETWEEN 0 AND 23))"),
    ),
    "questions": (
        ("link_key", "VARCHAR(64)"),
        ("chart_direction", "VARCHAR(8) CHECK (chart_direction IS NULL OR "
         "chart_direction IN ('higher','lower','none'))"),
        ("yes_no_labels", "JSON"),
        ("prompt_hint", "JSON"),
    ),
    "question_categories": (("description", "JSON"),),
    "question_groups": (("description", "JSON"),),
    "project_members": (("trends_access", "BOOLEAN"),),
    "fill_drafts": (("review_requested_at", "DATETIME"),),
}


def _columns(conn, table: str) -> dict[str, tuple]:
    return {row[1]: tuple(row) for row in conn.exec_driver_sql(f'PRAGMA table_xinfo("{table}")')}


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _split_table_definition(sql: str) -> tuple[str, list[str], str]:
    """Split CREATE TABLE into its prefix, top-level terms and suffix."""
    start = sql.find("(")
    if start < 0:
        raise RuntimeError("cannot safely migrate campaigns: CREATE TABLE has no column list")
    terms: list[str] = []
    term_start = start + 1
    depth = 1
    quote: str | None = None
    bracket = False
    index = start + 1
    end = -1
    while index < len(sql):
        char = sql[index]
        if bracket:
            if char == "]":
                bracket = False
        elif quote:
            if char == quote:
                if index + 1 < len(sql) and sql[index + 1] == quote:
                    index += 1
                else:
                    quote = None
        elif char in "'\"`":
            quote = char
        elif char == "[":
            bracket = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                terms.append(sql[term_start:index])
                end = index
                break
        elif char == "," and depth == 1:
            terms.append(sql[term_start:index])
            term_start = index + 1
        index += 1
    if end < 0 or quote or bracket or depth:
        raise RuntimeError("cannot safely migrate campaigns: malformed CREATE TABLE definition")
    return sql[:start], terms, sql[end + 1:]


def _identifier(term: str) -> str | None:
    match = re.match(r'^\s*(?:"((?:""|[^"])*)"|`((?:``|[^`])*)`|\[((?:]]|[^]])*)]|([^\s]+))', term)
    if not match:
        return None
    value = next((part for part in match.groups() if part is not None), None)
    if value is None:
        return None
    return value.replace('""', '"').replace('``', '`').replace(']]', ']')


def _nullable_start_term(term: str) -> str:
    """Remove exactly one unquoted NOT NULL constraint from start_date."""
    matches: list[tuple[int, int]] = []
    quote: str | None = None
    bracket = False
    index = 0
    while index < len(term):
        char = term[index]
        if bracket:
            if char == "]":
                bracket = False
        elif quote:
            if char == quote:
                if index + 1 < len(term) and term[index + 1] == quote:
                    index += 1
                else:
                    quote = None
        elif char in "'\"`":
            quote = char
        elif char == "[":
            bracket = True
        elif char.lower() == "n" and (index == 0 or not (term[index - 1].isalnum() or term[index - 1] == "_")):
            match = re.match(r"(?i)not\s+null\b", term[index:])
            if match:
                matches.append((index, index + match.end()))
                index += match.end() - 1
        index += 1
    if len(matches) != 1:
        raise RuntimeError(
            "cannot safely migrate campaigns.start_date: expected exactly one NOT NULL constraint"
        )
    start, end = matches[0]
    return term[:start] + term[end:]


def _campaign_rebuild_sql(sql: str) -> str:
    prefix, terms, suffix = _split_table_definition(sql)
    prefix_match = re.fullmatch(
        r'(?is)(\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)'
        r'(?:(?:"campaigns")|(?:`campaigns`)|(?:\[campaigns])|campaigns)(\s*)',
        prefix,
    )
    if not prefix_match:
        raise RuntimeError("cannot safely migrate campaigns: unsupported table declaration")
    found = [index for index, term in enumerate(terms) if (_identifier(term) or "").lower() == "start_date"]
    if len(found) != 1:
        raise RuntimeError("cannot safely migrate campaigns: start_date column is ambiguous or missing")
    terms[found[0]] = _nullable_start_term(terms[found[0]])
    new_prefix = f'{prefix_match.group(1)}"campaigns_r9"{prefix_match.group(2)}'
    return new_prefix + "(" + ",".join(terms) + ")" + suffix


def table_row_counts(bind: Engine | Connection | Session) -> dict[str, int]:
    """Return row counts for every ordinary table, for backup migration checks."""
    if isinstance(bind, Session):
        conn = bind.connection()
        close = False
    elif isinstance(bind, Engine):
        conn = bind.connect()
        close = True
    else:
        conn = bind
        close = False
    try:
        names = conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).scalars()
        return {name: int(conn.exec_driver_sql(f"SELECT COUNT(*) FROM {_quoted(name)}").scalar_one())
                for name in names}
    finally:
        if close:
            conn.close()


# Concise alias for migration-check scripts.
row_counts = table_row_counts


def _make_campaign_start_nullable(engine: Engine) -> bool:
    """Rebuild ``campaigns`` without losing rows, indexes or inbound FKs.

    SQLite cannot alter a NOT NULL constraint. Foreign-key enforcement is
    disabled only for the rebuild transaction and is checked before returning.
    """
    with engine.connect() as conn:
        cols = _columns(conn, "campaigns")
        if not cols or not cols.get("start_date", (None, None, None, 0))[3]:
            return False
        table_sql = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='campaigns'"
        ).scalar_one_or_none()
        if not table_sql:
            raise RuntimeError("cannot safely migrate campaigns: sqlite_master definition is missing")
        rebuild_sql = _campaign_rebuild_sql(table_sql)
        indexes = [row[0] for row in conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='campaigns' "
            "AND sql IS NOT NULL ORDER BY name"
        )]
        if conn.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE name='campaigns_r9'"
        ).first() is not None:
            raise RuntimeError("cannot safely migrate campaigns: campaigns_r9 already exists")
        old_count = int(conn.exec_driver_sql("SELECT COUNT(*) FROM campaigns").scalar_one())
        conn.commit()  # end SQLAlchemy's implicit introspection transaction
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.commit()
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            conn.exec_driver_sql(rebuild_sql)
            rebuilt_cols = _columns(conn, "campaigns_r9")
            expected_cols = {
                name: tuple(0 if name == "start_date" and index == 3 else value
                            for index, value in enumerate(column))
                for name, column in cols.items()
            }
            if rebuilt_cols != expected_cols:
                raise RuntimeError("cannot safely migrate campaigns: transformed schema failed validation")
            writable = [name for name, column in cols.items() if len(column) < 7 or column[6] == 0]
            joined = ", ".join(_quoted(name) for name in writable)
            conn.exec_driver_sql(
                f'INSERT INTO "campaigns_r9" ({joined}) SELECT {joined} FROM "campaigns"'
            )
            if int(conn.exec_driver_sql("SELECT COUNT(*) FROM campaigns_r9").scalar_one()) != old_count:
                raise RuntimeError("cannot safely migrate campaigns: row count changed during copy")
            conn.exec_driver_sql("DROP TABLE campaigns")
            conn.exec_driver_sql("ALTER TABLE campaigns_r9 RENAME TO campaigns")
            for index_sql in indexes:
                conn.exec_driver_sql(index_sql)
            violations = list(conn.exec_driver_sql("PRAGMA foreign_key_check"))
            if violations:
                raise RuntimeError(f"round-9 campaign rebuild broke foreign keys: {violations[:3]}")
            conn.exec_driver_sql("COMMIT")
        except Exception:
            conn.exec_driver_sql("ROLLBACK")
            raise
        finally:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
    log.info("round-9 migration: campaigns.start_date is now nullable")
    return True


def add_columns(engine: Engine) -> list[str]:
    """Apply schema changes before any Round-9 ORM query."""
    changed: list[str] = []
    Base.metadata.create_all(engine, tables=[Base.metadata.tables["fill_drafts"]], checkfirst=True)
    if _make_campaign_start_nullable(engine):
        changed.append("campaigns.start_date")
    with engine.begin() as conn:
        for table, definitions in ALTER_COLUMNS.items():
            have = _columns(conn, table)
            if not have:
                continue
            for name, ddl in definitions:
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
                    changed.append(f"{table}.{name}")
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_questions_link_key ON questions (link_key)"
        ))
    if changed:
        log.info("round-9 migration: changed %s", ", ".join(changed))
    return changed


def migrate(db: Session) -> dict[str, int]:
    """Run the original and 9b data steps, each guarded by its own marker."""
    stats = {"stages": 0, "marker": 0}
    marker = db.get(Setting, MIGRATION_KEY)
    marker_b = db.get(Setting, MIGRATION_B_KEY)
    if marker is None or marker.value != "1":
        result = db.execute(text(
            "UPDATE stages SET setup_state = 'ready', wizard_step = COALESCE(wizard_step, 1) "
            "WHERE setup_state IS NULL OR setup_state != 'ready'"
        ))
        stats["stages"] = result.rowcount or 0
        if marker is None:
            db.add(Setting(key=MIGRATION_KEY, value="1"))
        else:
            marker.value = "1"
        stats["marker"] = 1
    if marker_b is None or marker_b.value != "1":
        if marker_b is None:
            db.add(Setting(key=MIGRATION_B_KEY, value="1"))
        else:
            marker_b.value = "1"
        stats["marker"] = 1
    if stats["marker"]:
        db.flush()
    return stats
