"""Database-backed service ownership and recovery operations."""
from __future__ import annotations

from baltcore_auth import Account
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import access
from .db import Campaign, ProjectMember, SavedChartView, utcnow
from .migrate7b import owner_email, set_owner_email


class OwnerTransferError(ValueError):
    pass


def transfer_owner(db: Session, auth_service, *, current_email: str, new_email: str,
                   confirmation: str, keep_admin: bool = True) -> dict:
    """Transfer immediately to an active, unblocked account with a password."""
    current_email, new_email = access.norm(current_email), access.norm(new_email)
    if current_email != owner_email(db):
        raise access.AccessError("owner_required")
    if confirmation.strip().lower() != new_email:
        raise OwnerTransferError("confirmation_mismatch")
    account = db.scalar(select(Account).where(Account.email == new_email))
    if account is None or account.status != "active" or account.blocked:
        raise OwnerTransferError("active_account_required")
    if not auth_service.has_password(db, account):
        raise OwnerTransferError("password_required")
    project_ids = list(db.scalars(select(Campaign.id)).all())
    if keep_admin:
        for pid in project_ids:
            row = access.membership(db, pid, current_email)
            if row is None:
                db.add(ProjectMember(project_id=pid, email=current_email, role="reader",
                                     is_admin=True, read_access=True, added_by=new_email,
                                     added_at=utcnow()))
            else:
                row.is_admin = True
    else:
        # Preserve ordinary roles and explicit reader rights; remove only the
        # ownership-derived project-admin right.
        for row in access.memberships(db, current_email):
            row.is_admin = False
        # The owner can have personal views without membership rows.  Losing
        # ownership must run the same cleanup as ordinary membership loss;
        # shared project views deliberately remain.
        db.execute(delete(SavedChartView).where(
            SavedChartView.owner_email == current_email,
            SavedChartView.shared.is_(False)))
    set_owner_email(db, new_email)
    db.flush()
    return {"old_owner": current_email, "new_owner": new_email,
            "kept_admin": bool(keep_admin), "project_ids": project_ids}


def eligible_new_owners(db: Session, auth_service) -> list[Account]:
    current = owner_email(db)
    rows = list(db.scalars(select(Account).where(Account.status == "active",
                                                  Account.blocked.is_(False),
                                                  Account.email != current)
                           .order_by(Account.name, Account.email)).all())
    return [a for a in rows if auth_service.has_password(db, a)]


def ensure_owner_account(db: Session, auth_service, settings) -> tuple[Account | None, str | None]:
    """Materialise the database owner as an invited auth account.

    The ownership migration runs before this helper.  A freshly bootstrapped
    installation therefore gets both the owner setting and a login-capable
    account.  The one-time invitation URL is returned for the server log.
    Existing accounts are never modified and do not get a new link on every
    restart.
    """
    email = owner_email(db)
    if not email:
        return None, None
    account = db.scalar(select(Account).where(Account.email == email))
    if account is not None:
        return account, None
    domain = email.rpartition("@")[2]
    allowed = (getattr(settings, "allowed_domain", "") or "").strip().lower()
    account = Account(email=email, name="", lang=settings.default_language,
                      status="invited", domain_exempt=bool(allowed and domain != allowed),
                      created_at=utcnow())
    db.add(account)
    db.flush()
    link = auth_service.new_link(db, account.id)
    return account, link
