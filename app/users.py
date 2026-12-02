"""Owner-only account actions and the global directory view-model."""
from __future__ import annotations

from baltcore_auth import Account, AccountStatus
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import access
from .db import (Absence, AccountPref, AccountSubject, Administrator, Campaign, CampaignReader,
                 NoLesson, ProjectMember, ProjectTeacherSubject, Role, SavedChartView,
                 ScheduleVersion, SentMail, StageRespondent, User)
from .migrate7b import owner_email, set_owner_email


def directory(db: Session, by_email: str) -> list[dict]:
    if not access.is_owner(db, by_email):
        raise access.AccessError("owner_required")
    out = []
    all_project_ids = list(db.scalars(select(Campaign.id).order_by(Campaign.id)).all())
    for account in db.scalars(select(Account).order_by(Account.name, Account.email)).all():
        ms = access.memberships(db, account.email)
        owner = access.is_owner(db, account.email)
        by_project = {m.project_id: m for m in ms}
        ids = all_project_ids if owner else [m.project_id for m in ms]
        projects = []
        for project_id in ids:
            member = by_project.get(project_id)
            projects.append({"project_id": project_id, "owner": owner,
                             "role": member.role if member else None,
                             "is_admin": owner or bool(member and member.is_admin),
                             "read_access": owner or bool(member and member.read_access)})
        out.append({"account": account, "memberships": ms, "projects": projects,
                    "owner": owner, "no_projects": not projects})
    return out


def block(db: Session, auth_service, account: Account, by_email: str) -> None:
    if not access.is_owner(db, by_email):
        raise access.AccessError("owner_required")
    auth_service.block(db, account.id)


def unblock(db: Session, auth_service, account: Account, by_email: str) -> None:
    if not access.is_owner(db, by_email):
        raise access.AccessError("owner_required")
    auth_service.unblock(db, account.id)


def resend_access(db: Session, auth_service, account: Account, by_email: str):
    if not (access.is_owner(db, by_email) or any(m.is_admin for m in access.memberships(db, by_email)
                                                 if m.project_id in {x.project_id for x in access.memberships(db, account.email)})):
        raise access.AccessError("project_admin_required")
    state = auth_service.status(account)
    if state.status in (AccountStatus.INVITED, AccountStatus.INVITE_EXPIRED):
        return {"kind": "invite", "sent": auth_service.resend_invite(db, account.id)}
    return {"kind": "reset", "url": auth_service.new_link(db, account.id)}


def edit_account(db: Session, account: Account, *, name: str, email: str, by_email: str) -> Account:
    if not access.is_owner(db, by_email):
        raise access.AccessError("owner_required")
    new = access.norm(email)
    old = access.norm(account.email)
    if not name.strip():
        raise ValueError("name_required")
    if "@" not in new:
        raise ValueError("invalid_email")
    if new != old and db.scalar(select(Account.id).where(Account.email == new)) is not None:
        raise ValueError("email_exists")
    if access.account_email_errors(db, old, new):
        raise ValueError("domain_not_allowed")
    account.name = name.strip()
    user = db.scalar(select(User).where(User.email == old))
    if user is not None:
        user.name = name.strip()
    if new == old:
        db.flush()
        return account
    # E-mail is the stable account key used by project associations. Entries
    # point at users.id, so their history remains intact.
    for model in (ProjectMember, ProjectTeacherSubject, StageRespondent, ScheduleVersion,
                  NoLesson, Role, AccountPref, AccountSubject, CampaignReader, Administrator,
                  SentMail):
        db.execute(update(model).where(model.email == old).values(email=new))
    db.execute(update(SavedChartView).where(SavedChartView.owner_email == old).values(owner_email=new))
    db.execute(update(Absence).where(Absence.created_by == old).values(created_by=new))
    # Provenance columns also carry account identities, though they do not
    # grant access themselves.
    db.execute(update(ProjectMember).where(ProjectMember.added_by == old).values(added_by=new))
    db.execute(update(Administrator).where(Administrator.added_by == old).values(added_by=new))
    if user is not None:
        user.email = new
    account.email = new
    if owner_email(db) == old:
        set_owner_email(db, new)
    db.flush()
    return account
