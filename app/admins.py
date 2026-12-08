"""Additional administrators (round 6, PLAN "Additional administrators", sheet 33, assumptions 86–94).

* The **owner** is every e-mail of ADMIN_EMAILS (server config): Google only (package ``privileged_emails``), can
  never be removed, blocked or demoted.
* **Added administrators** are rows of ``administrators`` with ``added_by`` set. Same rights as the owner EXCEPT
  managing administrators (add / remove / "Aussi parent"), which only the owner may do (:class:`AdminError`
  ``error.owner_only`` otherwise). Any e-mail address; password sign-in, and Google always allowed (package
  ``google_always``, even when the teachers' Google toggle is off).
* **Aussi parent** (owner or added admin): the account's stored role row is ``parent`` so it is a respondent of the
  stage editor's Parents group, fills parent questions (entries ``author_role = parent``) and gets "Mes
  questionnaires" inside the admin UI. Without it the stored role row is ``reader`` (a non-respondent placeholder:
  while admin, :func:`roles.get_role` returns ``admin`` whatever the row says). So removing an administrator
  leaves exactly the role of assumption 89: Parent if "Aussi parent", else Lecteur with no campaigns.

Every mutating function checks ``by_email`` is the owner. Callers commit. Role changes take effect on the next
request (the current user is recomputed per request; sessions are kept).
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from baltcore_auth import Account

from .db import Administrator, CampaignReader, ProjectMember, Role, StageRespondent, utcnow

PARENT, READER = "parent", "reader"
OWNER_ONLY = "error.owner_only"
NOT_ADMIN = "error.not_admin"
ALREADY_ADMIN = "error.already_admin"
IS_OWNER = "error.is_owner"
NO_ACCOUNT = "error.no_account"


class AdminError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def norm(email: str | None) -> str:
    return (email or "").strip().lower()


# --------------------------------------------------------------------------- queries

def is_owner(email: str | None, settings, db: Session | None = None) -> bool:
    e = norm(email)
    if db is not None:
        from .migrate7b import owner_email
        stored = owner_email(db)
        if stored:
            return bool(e) and e == stored
    return bool(e) and settings.is_admin_email(e)


def _row(db: Session, email: str) -> Administrator | None:
    return db.get(Administrator, norm(email))


def is_added_admin(db: Session, email: str | None, settings) -> bool:
    e = norm(email)
    if not e or is_owner(e, settings, db):
        return False
    if db.scalar(select(ProjectMember.project_id).where(
            ProjectMember.email == e, ProjectMember.is_admin.is_(True)).limit(1)) is not None:
        return True
    row = _row(db, e)
    return row is not None and row.added_by is not None


def is_legacy_global_admin(db: Session, email: str | None) -> bool:
    """Owner-added administrator of the pre-project (R6) model: an ``Administrator`` row with ``added_by``.
    Project admins (``ProjectMember.is_admin``) are not global administrators."""
    row = _row(db, norm(email))
    return row is not None and row.added_by is not None


def is_admin(db: Session, email: str | None, settings) -> bool:
    """Database owner or administrator of at least one project."""
    return is_owner(email, settings, db) or is_added_admin(db, email, settings)


def also_parent(db: Session, email: str | None, settings) -> bool:
    """Administrator (owner or added) with "Aussi parent"."""
    if not is_admin(db, email, settings):
        return False
    row = _row(db, email)
    return bool(row is not None and row.also_parent)


def admin_emails(db: Session, settings) -> set[str]:
    """Every administrator e-mail (owners + added)."""
    from .migrate7b import owner_email
    out = {owner_email(db)} if owner_email(db) else {norm(e) for e in settings.admin_emails}
    out |= set(db.scalars(select(ProjectMember.email).where(ProjectMember.is_admin.is_(True))).all())
    out |= {r.email for r in db.scalars(select(Administrator).where(Administrator.added_by.is_not(None))).all()}
    return out


def parent_admin_emails(db: Session, settings) -> set[str]:
    """Administrators with "Aussi parent" (stage respondents of the Parents group)."""
    admins = admin_emails(db, settings)
    return {r.email for r in db.scalars(select(Administrator).where(Administrator.also_parent.is_(True))).all()
            if r.email in admins}


@dataclass(frozen=True)
class AdminInfo:
    email: str
    owner: bool
    added_by: str | None
    added_at: object
    also_parent: bool


def info(db: Session, email: str, settings) -> AdminInfo | None:
    """Row data for the Enseignants list / admin role page; None when not an administrator."""
    e = norm(email)
    if not is_admin(db, e, settings):
        return None
    row = _row(db, e)
    return AdminInfo(e, is_owner(e, settings, db), row.added_by if row else None, row.added_at if row else None,
                     bool(row and row.also_parent))


# --------------------------------------------------------------------------- mutations (owner only)

def require_owner(by_email: str | None, settings, db: Session | None = None) -> None:
    if not is_owner(by_email, settings, db):
        raise AdminError(OWNER_ONLY)


def _set_role_row(db: Session, email: str, role: str) -> None:
    row = db.get(Role, email)
    if row is None:
        db.add(Role(email=email, role=role, updated_at=utcnow()))
    else:
        row.role, row.updated_at = role, utcnow()


def _drop_places(db: Session, email: str) -> int:
    rows = db.scalars(select(StageRespondent).where(StageRespondent.email == email)).all()
    for r in rows:
        db.delete(r)
    return len(rows)


def _drop_grants(db: Session, email: str) -> int:
    rows = db.scalars(select(CampaignReader).where(CampaignReader.email == email)).all()
    for r in rows:
        db.delete(r)
    return len(rows)


def add_admin(db: Session, email: str, by_email: str, settings, also_parent_flag: bool | None = None,
              now=None) -> Administrator:
    """Make an existing account an administrator (owner only). ``also_parent_flag`` None = keep being a parent
    if the account's role was ``parent``. Reader grants are dropped (an administrator sees everything); stage
    places are kept only as a parent who stays "Aussi parent". Entries, absences and campaigns are kept."""
    require_owner(by_email, settings, db)
    e = norm(email)
    if is_owner(e, settings, db):
        raise AdminError(IS_OWNER)
    if is_added_admin(db, e, settings):
        raise AdminError(ALREADY_ADMIN)
    if db.scalar(select(Account.id).where(Account.email == e)) is None:
        raise AdminError(NO_ACCOUNT)
    old = db.get(Role, e)
    old_role = old.role if old is not None else "teacher"
    keep_parent = (old_role == PARENT) if also_parent_flag is None else bool(also_parent_flag)
    if not (keep_parent and old_role == PARENT):
        _drop_places(db, e)
    _drop_grants(db, e)
    _set_role_row(db, e, PARENT if keep_parent else READER)
    row = _row(db, e)
    if row is None:
        row = Administrator(email=e, added_by=norm(by_email), added_at=now or utcnow(), also_parent=keep_parent)
        db.add(row)
    else:
        row.added_by, row.added_at, row.also_parent = norm(by_email), now or utcnow(), keep_parent
    db.flush()
    return row


def set_also_parent(db: Session, email: str, on: bool, by_email: str, settings) -> int:
    """"Aussi parent" of an administrator (owner or added; owner only). Turning it off removes the account from
    the stages where it answers as a parent (answers kept). Returns the number of stage places removed."""
    require_owner(by_email, settings, db)
    e = norm(email)
    if not is_admin(db, e, settings):
        raise AdminError(NOT_ADMIN)
    row = _row(db, e)
    if row is None:          # the owner's preference row
        row = Administrator(email=e, added_by=None, added_at=utcnow(), also_parent=False)
        db.add(row)
    removed = 0
    if not on:
        removed = _drop_places(db, e)
    row.also_parent = bool(on)
    _set_role_row(db, e, PARENT if on else READER)
    db.flush()
    return removed


def removal_preview(db: Session, email: str, settings) -> dict:
    """What :func:`remove_admin` does (confirmation page, mockup 166): ``new_role`` parent | reader,
    ``also_parent``, ``places`` = stage places kept (parent) — data (entries, absences, campaigns) is kept."""
    e = norm(email)
    if not is_added_admin(db, e, settings):
        raise AdminError(IS_OWNER if is_owner(e, settings, db) else NOT_ADMIN)
    ap = also_parent(db, e, settings)
    places = len(db.scalars(select(StageRespondent).where(StageRespondent.email == e)).all()) if ap else 0
    return {"email": e, "new_role": PARENT if ap else READER, "also_parent": ap, "places": places}


def remove_admin(db: Session, email: str, by_email: str, settings) -> str:
    """Remove an added administrator (owner only; the owner can't be removed). New role (assumption 89): Parent if
    "Aussi parent" (keeps his parent places), else Lecteur with no campaigns. Entries, absences and campaigns are
    kept; sessions stay open and the admin tabs disappear on the next request. Returns the new role."""
    require_owner(by_email, settings, db)
    preview = removal_preview(db, email, settings)
    e = preview["email"]
    role = preview["new_role"]
    if role == READER:
        _drop_places(db, e)
        _drop_grants(db, e)
    _set_role_row(db, e, role)
    db.delete(_row(db, e))
    db.flush()
    return role
