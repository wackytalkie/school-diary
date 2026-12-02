"""Diary rules on top of the baltcore-auth package (SPEC Round 4).

The package owns sign-in (password, Google, invitations, sessions, blocking). This module keeps only what is
specific to the diary: who is admin (ADMIN_EMAILS), the diary ``users`` row that entries belong to
(upserted on every login), the one-time migration of pre-round-4 users to package accounts, and the
login-toggle setting.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta

from baltcore_auth import Account, Auth
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from . import qstore
from .config import Settings
from .db import Entry, User, utcnow

# Denial reason of the diary's own pages (rendered as i18n key "denied.forbidden").
FORBIDDEN = "forbidden"

GOOGLE_TOGGLE_KEY = "google_login_enabled"
LAST_SEEN_THROTTLE = timedelta(minutes=5)


@dataclass(frozen=True)
class CurrentUser:
    id: int          # diary users.id (entries belong to it)
    account_id: int  # baltcore-auth account id
    email: str
    name: str
    is_admin: bool
    # Round 5 (R5.1): admin | teacher | reader | student | parent (app/roles.py)
    role: str = "teacher"
    # Round 6 "Additional administrators": owner = ADMIN_EMAILS (manages administrators); also_parent = an
    # administrator with "Aussi parent" (answers parent questionnaires inside the admin UI).
    is_owner: bool = False
    also_parent: bool = False

    @property
    def is_teacher(self) -> bool:
        return self.role == "teacher"

    @property
    def is_reader(self) -> bool:
        return self.role == "reader"

    @property
    def is_student(self) -> bool:
        return self.role == "student"

    @property
    def answer_role(self) -> str:
        """Role this user answers questionnaires with: ``parent`` for an administrator "Aussi parent"."""
        return "parent" if self.is_admin and self.also_parent else self.role

    def as_respondent(self) -> "CurrentUser":
        """Same user with ``role = answer_role`` (``is_admin`` kept): an administrator "Aussi parent" goes through
        the parent pages (home, form, own entries) exactly like a parent, inside the admin layout."""
        if self.answer_role == self.role:
            return self
        return replace(self, role=self.answer_role)


def google_login_enabled(db: Session) -> bool:
    return qstore.get_setting(db, GOOGLE_TOGGLE_KEY, "1") == "1"


def set_google_login_enabled(db: Session, enabled: bool) -> None:
    qstore.set_setting(db, GOOGLE_TOGGLE_KEY, "1" if enabled else "0")


def user_by_email(db: Session, email: str) -> User | None:
    """Diary user by e-mail, case-insensitively (account e-mails are lower-case; legacy rows may not be)."""
    email = (email or "").strip().lower()
    return db.scalars(select(User).where(func.lower(User.email) == email).order_by(User.id)).first()


def upsert_user(db: Session, account: Account, touch: bool = True) -> User:
    """Diary ``users`` row for this account (by e-mail): created on first login, name/last_seen kept fresh."""
    now = utcnow()
    user = user_by_email(db, account.email)
    if user is None:
        user = User(email=account.email, name=account.name or "", first_seen=now, last_seen=now)
        db.add(user)
    else:
        if account.name:
            user.name = account.name
        if touch:
            user.last_seen = now
    db.commit()
    return user


def normalize_user_emails(db: Session) -> int:
    """Lower-case ``users.email``; rows that differ only by case are merged into one (entries repointed to the
    surviving row, earliest first_seen, latest last_seen, blocked if any was). Idempotent; returns rows merged."""
    groups: dict[str, list[User]] = {}
    for user in db.scalars(select(User).order_by(User.id)).all():
        groups.setdefault((user.email or "").strip().lower(), []).append(user)
    merged = 0
    for email, users in groups.items():
        if not email:
            continue
        # survivor: the row already in lower case if any, else the oldest row
        survivor = next((u for u in users if u.email == email), users[0])
        for other in users:
            if other is survivor:
                continue
            db.execute(update(Entry).where(Entry.user_id == other.id).values(user_id=survivor.id))
            survivor.first_seen = min(survivor.first_seen, other.first_seen)
            survivor.last_seen = max(survivor.last_seen, other.last_seen)
            survivor.blocked = bool(survivor.blocked or other.blocked)
            if not survivor.name and other.name:
                survivor.name = other.name
            db.delete(other)
            merged += 1
        db.flush()
        if survivor.email != email:
            survivor.email = email
    db.commit()
    return merged


def migrate_users(db: Session) -> int:
    """R4.4: every diary user without an account gets one (active, blocked copied, name copied, lang fr).
    E-mails are lower-cased first (case duplicates merged). Idempotent; returns the number of accounts created.
    """
    normalize_user_emails(db)
    existing = {e.lower() for e in db.scalars(select(Account.email)).all()}
    created = 0
    for user in db.scalars(select(User).order_by(User.id)).all():
        email = (user.email or "").strip().lower()
        if not email or email in existing:
            continue
        db.add(Account(email=email, name=user.name or "", lang="fr", status="active",
                       blocked=bool(user.blocked), created_at=user.first_seen or utcnow(),
                       last_login_at=user.last_seen))
        existing.add(email)
        created += 1
    if created:
        db.commit()
    return created


def current_user(request, db: Session, auth: Auth, settings: Settings) -> CurrentUser | None:
    """Package session -> diary user. None for anonymous / blocked / signed-out sessions."""
    account = auth.current_account(request, db)
    if account is None:
        return None
    user = user_by_email(db, account.email)
    if user is None:
        user = upsert_user(db, account)
    elif utcnow() - user.last_seen > LAST_SEEN_THROTTLE:
        user.last_seen = utcnow()
        db.commit()
    from . import access, admins
    from .roles import get_role
    is_admin = admins.is_admin(db, account.email, settings)
    is_owner = admins.is_owner(account.email, settings, db)
    role = get_role(db, account.email, settings)
    # A parent who administers a project remains a parent on parent routes.
    # Admin dependencies re-elevate project administrators for management
    # routes, instead of leaking a session-wide flag into /absences.
    session_admin = is_admin and (is_owner or role != "parent" or not access.memberships(db, account.email))
    return CurrentUser(id=user.id, account_id=account.id, email=account.email,
                       name=user.name or account.name or "", is_admin=session_admin,
                       role=role, is_owner=is_owner,
                       also_parent=is_admin and admins.also_parent(db, account.email, settings))
