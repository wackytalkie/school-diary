"""Idempotent Round-13 questionnaire lifecycle data migration."""
from __future__ import annotations

import logging

from sqlalchemy import exists, or_, select
from sqlalchemy.orm import Session

from . import campaigns as C
from .db import Campaign, Entry, SentMail, Setting, Stage

log = logging.getLogger(__name__)

MIGRATION_KEY = "migration_r13_lifecycle_complete"


def migrate(db: Session) -> dict[str, int]:
    """Launch legacy drafts that production had already put into use.

    Only non-archived questionnaires in scheduled/running/finished projects
    qualify, and only when an answer or invitation marker proves that the
    questionnaire was live. Draft projects and unused later additions remain
    untouched. The setting marker makes subsequent startups a no-op.
    """
    stats = {"launched": 0, "marker": 0}
    marker = db.get(Setting, MIGRATION_KEY)
    if marker is not None and marker.value == "1":
        return stats

    rows = list(db.scalars(
        select(Stage).join(Campaign, Stage.campaign_id == Campaign.id).where(
            Campaign.status.in_((C.SCHEDULED, C.RUNNING, C.FINISHED)),
            Stage.archived_at.is_(None),
            Stage.setup_state != "ready",
            or_(
                exists(select(Entry.id).where(Entry.stage_id == Stage.id)),
                exists(select(SentMail.id).where(
                    SentMail.stage_id == Stage.id,
                    SentMail.kind == "invite",
                    SentMail.ok.is_(True),          # an attempt that never reached anyone proves nothing
                )),
            ),
        ).order_by(Stage.id)
    ).all())
    for stage in rows:
        stage.setup_state = "ready"
    stats["launched"] = len(rows)

    if marker is None:
        db.add(Setting(key=MIGRATION_KEY, value="1"))
    else:
        marker.value = "1"
    stats["marker"] = 1
    db.flush()
    log.info("round-13 lifecycle migration: launched %d questionnaire(s)", len(rows))
    return stats
