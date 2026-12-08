"""Round-5 startup migration (R5.2). Idempotent, never drops or rewrites existing data.

1. :func:`add_columns` (run right after ``create_all``, before any ORM query): SQLite ``ALTER TABLE ADD COLUMN``
   for the new columns of existing tables (``entries``, ``questions``, ``notify_log``) + their indexes, incl. the
   partial unique index "one entry per (stage, user, period)" (free entries excluded). New tables are created by
   ``create_all``.
2. :func:`migrate` (after the questionnaire seed and the account migration):
   * school lists (Matières, Moments de la journée) pre-filled once;
   * the legacy campaign "Journal de suivi" (running, start = local day of the first entry or today, one free
     open-ended stage) is created once; its stage id is stored in setting ``legacy_stage_id``;
   * every question without a stage moves to that stage; every entry without a stage moves to it with
     ``period_key = "free"`` and ``observed_on`` = local day of ``created_at``;
   * respondents of that stage = all current teacher accounts (when the campaign is created).
"""
from __future__ import annotations

import logging

from sqlalchemy import func, select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from baltcore_auth import Account

from . import lists, qstore
from . import admins
from .campaigns import LEGACY_STAGE_KEY, RUNNING
from .db import Campaign, Entry, Question, Stage, StageRespondent, utcnow
from .periods import FREE, local_today
from .roles import TEACHER, roles_map
from .views import to_local

log = logging.getLogger(__name__)

NEW_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "entries": [("stage_id", "INTEGER REFERENCES stages(id)"), ("period_key", "VARCHAR(16)"),
                ("observed_on", "DATE"), ("anonymous", "BOOLEAN NOT NULL DEFAULT 0"), ("subject_id", "INTEGER"),
                ("author_role", "VARCHAR(16)")],
    "questions": [("stage_id", "INTEGER REFERENCES stages(id)"), ("indicator_id", "INTEGER"),
                  ("max_days_back", "INTEGER")],
    "notify_log": [("kind", "VARCHAR(16)")],
    # round 6 (R6.2, R6.5, R6.6)
    "campaigns": [("public_holidays", "VARCHAR(2) NOT NULL DEFAULT 'lt'"),
                  ("holiday_series_id", "INTEGER REFERENCES holiday_series(id)"),
                  ("cancelled_at", "DATETIME"), ("cancel_message", "JSON")],
}
NEW_COLUMNS["questions"].append(("roles", "JSON"))
INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_entries_stage_id ON entries (stage_id)",
    "CREATE INDEX IF NOT EXISTS ix_questions_stage_id ON questions (stage_id)",
    "CREATE INDEX IF NOT EXISTS ix_questions_indicator_id ON questions (indicator_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_entries_period ON entries (stage_id, user_id, period_key) "
    "WHERE stage_id IS NOT NULL AND period_key IS NOT NULL AND period_key <> 'free'",
]

LEGACY_NAME = {"fr": "Journal de suivi", "lt": "Stebėjimo dienoraštis", "en": "Follow-up diary"}
LEGACY_INSTRUCTION = {
    "fr": "Notez un événement marquant dès qu'il se produit, en classe ou pendant la récréation.",
    "lt": "Užrašykite svarbų įvykį iškart, kai jis nutinka – per pamoką ar per pertrauką.",
    "en": "Note a significant event as soon as it happens, in class or during the break.",
}


def add_columns(engine: Engine) -> list[str]:
    """Add missing round-5 columns / indexes. Returns the added "table.column" names."""
    added = []
    with engine.begin() as conn:
        for table, cols in NEW_COLUMNS.items():
            have = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            if not have:
                continue  # table does not exist (create_all makes it with every column)
            for name, ddl in cols:
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
                    added.append(f"{table}.{name}")
        for ddl in INDEXES:
            conn.execute(text(ddl))
    if added:
        log.info("round-5 migration: added columns %s", ", ".join(added))
    return added


def migrate(db: Session, settings, now_utc=None) -> dict[str, int]:
    """Data part of the migration. Returns counters (for logs/tests). Commits."""
    tz = settings.tz
    now = now_utc or utcnow()
    lists.seed(db)
    stats = {"campaign_created": 0, "questions_moved": 0, "entries_moved": 0, "respondents": 0, "roles_filled": 0}
    raw = qstore.get_setting(db, LEGACY_STAGE_KEY, "")
    stage = db.get(Stage, int(raw)) if raw.isdigit() else None
    # Created once, on a database that never had it.  A legacy journal the owner deleted stays deleted: the setting
    # still names its (gone) stage, so no new "Follow-up diary" project is made at the next start.
    if stage is None and not raw:
        first = db.scalar(select(func.min(Entry.created_at)))
        start = to_local(first, tz).date() if first is not None else local_today(now, tz)
        camp = Campaign(name=dict(LEGACY_NAME), start_date=start, status=RUNNING, final_thanks={},
                        is_legacy=True, created_at=now)
        db.add(camp)
        db.flush()
        stage = Stage(campaign_id=camp.id, position=1, name=dict(LEGACY_NAME), end_date=None, periodicity=FREE,
                      school_days_only=False, reminders_on=False, instruction=dict(LEGACY_INSTRUCTION), thanks={},
                      created_at=now)
        db.add(stage)
        db.flush()
        qstore.set_setting(db, LEGACY_STAGE_KEY, str(stage.id))
        rmap = roles_map(db)
        for acc in db.scalars(select(Account).order_by(Account.email)).all():
            email = acc.email.strip().lower()
            if settings.is_admin_email(email) or rmap.get(email, TEACHER) != TEACHER:
                continue
            db.add(StageRespondent(stage_id=stage.id, email=email, added_at=now))
            stats["respondents"] += 1
        stats["campaign_created"] = 1
    if stage is not None:
        res = db.execute(update(Question).where(Question.stage_id.is_(None)).values(stage_id=stage.id))
        stats["questions_moved"] = res.rowcount or 0
        for e in db.scalars(select(Entry).where(Entry.stage_id.is_(None))).all():
            e.stage_id = stage.id
            e.period_key = "free"
            e.observed_on = e.observed_on or to_local(e.created_at, tz).date()
            stats["entries_moved"] += 1
    stats["roles_filled"] = backfill_author_roles(db, settings)
    stats["question_roles"] = backfill_question_roles(db, settings)
    from . import migrate7
    stats.update(migrate7.migrate(db))
    from . import migrate7b
    stats.update({f"r7b_{k}": v for k, v in migrate7b.migrate(db, settings).items()})
    from . import migrate8
    stats.update({f"r8_{k}": v for k, v in migrate8.migrate(db).items()})
    db.commit()
    if stats["campaign_created"] or stats["questions_moved"] or stats["entries_moved"]:
        log.info("round-5 migration: %s", stats)
    return stats


def backfill_author_roles(db: Session, settings) -> int:
    """Entries without ``author_role`` get the author's CURRENT role (the only information there is for them).
    Idempotent: only NULL rows are touched. Caller commits."""
    from .db import User
    from .roles import STUDENT, get_role
    n = 0
    cache: dict[str, str] = {}
    rows = db.execute(select(Entry, User.email).join(User, Entry.user_id == User.id)
                      .where(Entry.author_role.is_(None))).all()
    for e, email in rows:
        email = (email or "").strip().lower()
        if email not in cache:
            cache[email] = STUDENT if get_role(db, email, settings) == STUDENT else TEACHER
        e.author_role = cache[email]
        n += 1
    db.flush()
    return n


def backfill_question_roles(db: Session, settings) -> int:
    """R6.2: questions without "Qui répond" get their stage's current respondents' roles (teacher when none, or
    for questions without a stage). Idempotent (only NULL rows). Caller commits."""
    from .roles import ANSWER_ROLES
    rmap = roles_map(db)
    n = 0
    for q in db.scalars(select(Question)).all():
        if q.roles:
            continue
        roles: list[str] = []
        if q.stage_id is not None:
            st = db.get(Stage, q.stage_id)
            have = {rmap.get(r.email, TEACHER) for r in (st.respondents if st else [])}
            roles = [r for r in ANSWER_ROLES if r in have]
        q.roles = roles or [TEACHER]
        n += 1
    db.flush()
    return n


def add_to_legacy_stage(db: Session, email: str, settings) -> bool:
    """A teacher signing in for the first time joins the legacy journal's respondents (keeps requirement 1:
    every teacher can write diary entries). Admin can remove him afterwards. Caller commits."""
    email = (email or "").strip().lower()
    raw = qstore.get_setting(db, LEGACY_STAGE_KEY, "")
    if not raw.isdigit() or admins.is_admin(db, email, settings):
        return False
    if roles_map(db).get(email, TEACHER) != TEACHER:
        return False
    sid = int(raw)
    if db.get(Stage, sid) is None or db.get(StageRespondent, (sid, email)) is not None:
        return False
    db.add(StageRespondent(stage_id=sid, email=email, added_at=utcnow()))
    db.flush()
    return True
