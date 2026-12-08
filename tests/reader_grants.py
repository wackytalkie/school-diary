"""Test-only reader grants (formerly ``app.campaigns.grant_reader`` / ``revoke_reader`` / ``readers``).

The app grants read access through project members (``app.access`` / Members page); fixtures that build
legacy-style worlds still need the old one-call grant, which writes the same rows: a ``ProjectMember`` with
``read_access`` on a modern project and the ``CampaignReader`` row the pre-R7 migration reads.
"""
from __future__ import annotations

from sqlalchemy import select

from app.db import Campaign, CampaignReader, ProjectMember, utcnow
from app.roles import READ_ROLES, get_role, norm


def readers(db, c: Campaign) -> list[CampaignReader]:
    return list(db.scalars(select(CampaignReader).where(CampaignReader.campaign_id == c.id)
                           .order_by(CampaignReader.granted_at, CampaignReader.email)).all())


def grant_reader(db, c: Campaign, email: str, settings) -> str | None:
    """Grant a reader or parent account read access to ``c``. Returns an error key or None. Caller commits."""
    from baltcore_auth import Account
    email = norm(email)
    acc = db.scalar(select(Account).where(Account.email == email))
    if acc is None or get_role(db, email, settings) not in READ_ROLES:
        return "error.invalid"
    modern = db.scalar(select(ProjectMember.project_id).where(
        ProjectMember.project_id == c.id).limit(1)) is not None
    member = db.get(ProjectMember, (c.id, email))
    legacy = db.get(CampaignReader, (c.id, email))
    if (not modern or member is not None and member.read_access) and legacy is not None:
        return "error.duplicate"
    if modern and member is None:
        owner = settings.admin_emails[0] if settings.admin_emails else email
        db.add(ProjectMember(project_id=c.id, email=email, role=get_role(db, email, settings),
                             read_access=True, added_by=owner, added_at=utcnow()))
    elif member is not None:
        member.read_access = True
    if legacy is None:
        db.add(CampaignReader(campaign_id=c.id, email=email, granted_at=utcnow()))
    db.flush()
    return None


def revoke_reader(db, c: Campaign, email: str) -> bool:
    email = norm(email)
    legacy = db.get(CampaignReader, (c.id, email))
    row = db.get(ProjectMember, (c.id, email))
    if row is None and legacy is None:
        return False
    if row is not None:
        if row.role == "reader" and not row.is_admin:
            db.delete(row)
        else:
            row.read_access = False
    if legacy is not None:
        db.delete(legacy)
    db.flush()
    return True
