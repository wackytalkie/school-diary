"""Roles and access rules (R5.1, R5.7; round 6: role ``parent``, R6.1/R6.3).

Role of an account (by lower-case e-mail): ``admin`` when listed in ADMIN_EMAILS (never stored), else the
``roles`` row, else ``teacher`` (default for invited / Google @domain accounts).

Access matrix (who may see / fill what) — every page of round 5 goes through these helpers:

=============  ==============================  ===============================  ===============================
role           campaigns visible               stages fillable                  entries visible
=============  ==============================  ===============================  ===============================
admin          all                             none (admin never fills)         all (real author + badge)
teacher        those with a stage he answers   running stage, respondent        own entries only
student        those with a stage he answers   running stage, respondent        own entries only
reader         granted campaigns (not draft)   none                             entries of granted campaigns
parent         own questionnaires (respondent) running stage, respondent        own entries + entries of granted
               + reader tabs of granted ones                                    campaigns (reader rules)
=============  ==============================  ===============================  ===============================

Readers and parents may have ANY e-mail address (accounts invited with ``allow_any_domain``, password only);
teachers and the student stay inside ALLOWED_DOMAIN.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from baltcore_auth import Account

from . import admins as A
from .db import AccountPref, Campaign, CampaignReader, Entry, ProjectMember, Role, Stage, StageRespondent, User, utcnow

ADMIN, TEACHER, READER, STUDENT, PARENT = "admin", "teacher", "reader", "student", "parent"
ROLES = (TEACHER, READER, STUDENT, PARENT)  # assignable roles (admin comes from ADMIN_EMAILS)
RESPONDENT_ROLES = (TEACHER, STUDENT, PARENT)
ANSWER_ROLES = (TEACHER, PARENT, STUDENT)   # "Qui répond" order (R6.2)
READ_ROLES = (READER, PARENT)               # roles that can be granted read access to campaigns
ANY_DOMAIN_ROLES = (READER, PARENT)         # roles that may use an address outside ALLOWED_DOMAIN


def norm(email: str | None) -> str:
    return (email or "").strip().lower()


# --------------------------------------------------------------------------- roles

def get_role(db: Session, email: str, settings, project_id: int | None = None) -> str:
    email = norm(email)
    from . import access
    if project_id is not None:
        member = access.membership(db, project_id, email)
        if member is not None:
            return member.role
        return ADMIN if access.is_owner(db, email) else TEACHER
    if A.is_owner(email, settings, db):
        return ADMIN
    member_roles = list(db.scalars(select(ProjectMember.role).where(ProjectMember.email == email)
                                   .order_by(ProjectMember.project_id)).all())
    if member_roles and len(set(member_roles)) == 1:
        return member_roles[0]
    row = db.get(Role, email)
    return row.role if row is not None and row.role in ROLES else TEACHER


def respondent_role(db: Session, email: str, settings) -> str:
    """Role an account ANSWERS with: :func:`get_role`, except an administrator with "Aussi parent" answers as
    ``parent`` (sheet 33). Other administrators keep ``admin`` (never respondents)."""
    role = get_role(db, email, settings)
    if role == ADMIN and A.also_parent(db, email, settings):
        return PARENT
    return role


def roles_map(db: Session) -> dict[str, str]:
    """e-mail -> stored role (accounts without a row are teachers)."""
    return {r.email: r.role for r in db.scalars(select(Role)).all()}


def role_change_impact(db: Session, email: str, new_role: str, settings) -> dict[str, list]:
    """What :func:`set_role` would remove (shown as a warning before confirming the change):
    ``stages`` = [Stage] respondent places lost (→ reader: all of them; between respondent roles teacher / student
    / parent: all of them, since every place was given for the old role — owner decision), ``campaigns`` =
    [Campaign] reader grants lost (reader/parent → teacher/student; reader ↔ parent keeps them). Entries are never
    touched."""
    email = norm(email)
    old = get_role(db, email, settings)
    out: dict[str, list] = {"stages": [], "campaigns": []}
    if old == ADMIN or new_role == old:
        return out
    if new_role == READER or (old in RESPONDENT_ROLES and new_role in RESPONDENT_ROLES):
        sids = [r.stage_id for r in db.scalars(select(StageRespondent).where(StageRespondent.email == email)).all()]
        out["stages"] = sorted(db.scalars(select(Stage).where(Stage.id.in_(sids))).all(),
                               key=lambda s: (s.campaign_id, s.position)) if sids else []
    if old in READ_ROLES and new_role not in READ_ROLES:
        cids = [r.campaign_id for r in db.scalars(select(CampaignReader).where(CampaignReader.email == email)).all()]
        out["campaigns"] = list(db.scalars(select(Campaign).where(Campaign.id.in_(cids)).order_by(Campaign.id)).all()) \
            if cids else []
    return out


def set_role(db: Session, email: str, role: str, settings) -> dict[str, list]:
    """Assign a role (admins keep theirs: ValueError). Changing the role removes what no longer applies (see
    :func:`role_change_impact`, returned): respondent places when becoming a reader or switching teacher ↔
    student, reader grants when leaving the reader role. Entries are kept. Caller commits."""
    email = norm(email)
    if role not in ROLES:
        raise ValueError(f"invalid role {role!r}")
    if A.is_admin(db, email, settings):
        raise ValueError("admin role cannot be changed")   # added admins: admins.remove_admin first
    impact = role_change_impact(db, email, role, settings)
    row = db.get(Role, email)
    if row is None:
        db.add(Role(email=email, role=role, updated_at=utcnow()))
    else:
        row.role, row.updated_at = role, utcnow()
    if impact["stages"]:
        sids = {s.id for s in impact["stages"]}
        for r in db.scalars(select(StageRespondent).where(StageRespondent.email == email,
                                                          StageRespondent.stage_id.in_(sids))).all():
            db.delete(r)
    if role not in READ_ROLES:
        for r in db.scalars(select(CampaignReader).where(CampaignReader.email == email)).all():
            db.delete(r)
    db.flush()
    for st in impact["stages"]:
        db.expire(st, ["respondents"])
    return impact


def entry_author_role(db: Session, entry: Entry, settings, cache: dict | None = None) -> str:
    """Role of the author AT WRITING TIME (``entries.author_role``, review N1): ``teacher``, ``student`` or
    ``parent``. Entries written before the column existed fall back to the author's current role (the startup
    migration backfills)."""
    if entry.author_role in ANSWER_ROLES:
        return entry.author_role
    email = norm(entry.user.email if entry.user is not None else db.get(User, entry.user_id).email)
    if cache is not None and email in cache:
        return cache[email]
    cur = respondent_role(db, email, settings)
    role = cur if cur in (STUDENT, PARENT) else TEACHER
    if cache is not None:
        cache[email] = role
    return role


def accounts_with_role(db: Session, role: str, settings, include_blocked: bool = False) -> list[Account]:
    """Accounts (not admins) whose role is ``role``, ordered by name/e-mail."""
    rmap = roles_map(db)
    admins = A.admin_emails(db, settings)
    out = []
    for acc in db.scalars(select(Account).order_by(Account.email)).all():
        if norm(acc.email) in admins:
            continue
        if acc.blocked and not include_blocked:
            continue
        if rmap.get(norm(acc.email), TEACHER) == role:
            out.append(acc)
    out.sort(key=lambda a: ((a.name or a.email).lower(), a.email))
    return out


def eligible_respondents(db: Session, settings, project_id: int | None = None) -> list[tuple[Account, str]]:
    """(account, role) for the stage editor's Répondants list: teachers, the student and parents, not blocked, no
    admin, no readers (mockup 27: "Les lecteurs et les comptes bloqués n'apparaissent pas ici"). Administrators
    with "Aussi parent" are listed in the Parents group (sheet 33, mockup 173)."""
    if project_id is not None:
        from . import access
        if access.is_unmigrated_legacy(db, project_id):
            project_id = None
    if project_id is not None:
        from . import access
        members = {row.email: row for row in access.memberships_for_project(db, project_id)}
        out = []
        accounts = db.scalars(select(Account).where(Account.email.in_(members))).all() if members else ()
        for acc in accounts:
            member = members[norm(acc.email)]
            if not acc.blocked and member.role in RESPONDENT_ROLES:
                out.append((acc, member.role))
        out.sort(key=lambda p: (ANSWER_ROLES.index(p[1]), (p[0].name or p[0].email).lower(), p[0].email))
        return out

    rmap = roles_map(db)
    admins = A.admin_emails(db, settings)
    parent_admins = A.parent_admin_emails(db, settings)
    out = []
    for acc in db.scalars(select(Account)).all():
        e = norm(acc.email)
        if acc.blocked:
            continue
        if e in admins:
            if e in parent_admins:
                out.append((acc, PARENT))
            continue
        role = rmap.get(e, TEACHER)
        if role in RESPONDENT_ROLES:
            out.append((acc, role))
    out.sort(key=lambda p: (ANSWER_ROLES.index(p[1]), (p[0].name or p[0].email).lower(), p[0].email))
    return out


def role_domain_error(email: str, role: str, settings, db: Session | None = None,
                      project_id: int | None = None) -> str | None:
    """Teachers and the student must stay inside ALLOWED_DOMAIN (R6.1); readers and parents may use any address.
    Returns ``error.domain_role`` or None."""
    if db is not None and project_id is not None:
        from .access import domain_error
        return "error.domain_role" if domain_error(db, project_id, email, role) else None
    domain = norm(email).rsplit("@", 1)[-1]
    if role not in ANY_DOMAIN_ROLES and settings.allowed_domain and domain != settings.allowed_domain:
        return "error.domain_role"
    return None


# --------------------------------------------------------------------------- preferences (Mon compte)

def get_prefs(db: Session, email: str) -> AccountPref:
    """Preferences row (unsaved default object when the account never saved any)."""
    row = db.get(AccountPref, norm(email))
    return row if row is not None else AccountPref(email=norm(email), default_subject_id=None,
                                                    anonymous_default=False)


def set_prefs(db: Session, email: str, default_subject_id: int | None, anonymous_default: bool) -> AccountPref:
    """Save the remaining profile preference. ``default_subject_id`` is ignored since round 7."""
    email = norm(email)
    row = db.get(AccountPref, email)
    if row is None:
        row = AccountPref(email=email)
        db.add(row)
    row.anonymous_default = bool(anonymous_default)
    db.flush()
    return row


def get_subjects(db: Session, email: str, include_hidden: bool = True, project_id: int | None = None):
    from .schedules import teacher_subjects
    return teacher_subjects(db, email, include_hidden, project_id=project_id)


def set_subjects(db: Session, email: str, subject_ids, *, admin: bool, project_id: int | None = None):
    from .schedules import set_teacher_subjects
    return set_teacher_subjects(db, email, subject_ids, admin=admin, project_id=project_id)


# --------------------------------------------------------------------------- access

def is_respondent(db: Session, stage_id: int, email: str) -> bool:
    return db.get(StageRespondent, (stage_id, norm(email))) is not None


def respondent_stage_ids(db: Session, email: str) -> set[int]:
    return set(db.scalars(select(StageRespondent.stage_id).where(StageRespondent.email == norm(email))).all())


def reader_campaign_ids(db: Session, email: str) -> set[int]:
    from . import access
    rows = access.readable_project_ids(db, email)
    legacy = set(db.scalars(select(CampaignReader.campaign_id).where(
        CampaignReader.email == norm(email))).all())
    # A raw pre-R7 project can already have acquired its student card while
    # still using CampaignReader rows.  ProjectMember presence, not the card,
    # is the migration boundary for reader grants.
    return rows | {cid for cid in legacy if not access.project_has_members(db, cid)}


def read_campaign_ids(db: Session, email: str) -> set[int]:
    """Reader tabs (Entrées · Calendrier · Dynamique) of a reader OR a parent: granted campaigns, not draft."""
    ids = reader_campaign_ids(db, email)
    if not ids:
        return set()
    return set(db.scalars(select(Campaign.id).where(Campaign.id.in_(ids), Campaign.status != "draft")).all())


def visible_campaign_ids(db: Session, email: str, role: str) -> set[int]:
    """Campaigns a user may open (admin: all; reader: granted and not draft; respondents (teacher, student,
    parent): where they answer a stage, campaign not draft — a parent's reader tabs: :func:`read_campaign_ids`)."""
    from . import access
    if access.is_owner(db, email):
        return access.visible_project_ids(db, email)
    ids = access.visible_project_ids(db, email)
    if role == READER:
        ids |= reader_campaign_ids(db, email)
    else:
        sids = respondent_stage_ids(db, email)
        legacy = set(db.scalars(select(Stage.campaign_id).where(Stage.id.in_(sids))).all()) if sids else set()
        ids |= {cid for cid in legacy if access.is_unmigrated_legacy(db, cid)}
    if not ids:
        return set()
    return set(db.scalars(select(Campaign.id).where(Campaign.id.in_(ids), Campaign.status != "draft")).all())


def can_read_campaign(db: Session, campaign_id: int, email: str, role: str) -> bool:
    """Read-only campaign pages (calendar, fill table, charts, entries): admin, granted readers and granted
    parents (R6.3)."""
    from . import access
    if access.is_owner(db, email) or not access.is_unmigrated_legacy(db, campaign_id):
        return access.can_read_project(db, campaign_id, email)
    if role in READ_ROLES:
        return campaign_id in read_campaign_ids(db, email)
    return False


def can_view_entry(db: Session, entry: Entry, viewer_email: str, viewer_role: str, viewer_user_id: int | None) -> bool:
    """Admin: every entry. Teacher/student: own entries. Reader: entries of granted campaigns. Parent: own entries
    and entries of granted campaigns (reader rules)."""
    from . import access
    if entry.stage_id is not None:
        stage = db.get(Stage, entry.stage_id)
        if stage is not None:
            if can_read_campaign(db, stage.campaign_id, viewer_email, viewer_role):
                return True
            if access.is_unmigrated_legacy(db, stage.campaign_id):
                return bool(viewer_role in RESPONDENT_ROLES and viewer_user_id == entry.user_id)
            member = access.membership(db, stage.campaign_id, viewer_email)
            return bool(member and member.role in RESPONDENT_ROLES and viewer_user_id == entry.user_id)
    if viewer_role == ADMIN:
        return access.is_owner(db, viewer_email)
    if viewer_user_id is not None and entry.user_id == viewer_user_id and viewer_role in RESPONDENT_ROLES:
        return True
    if viewer_role in READ_ROLES:
        if entry.stage_id is None:
            return False
        stage = db.get(Stage, entry.stage_id)
        return stage is not None and stage.campaign_id in read_campaign_ids(db, viewer_email)
    return False


def author_role(db: Session, entry: Entry, settings, cache: dict | None = None) -> str:
    """Role of the entry's author (teacher / student / admin / reader)."""
    email = norm(entry.user.email if entry.user is not None else db.get(User, entry.user_id).email)
    if cache is not None:
        if email not in cache:
            cache[email] = get_role(db, email, settings)
        return cache[email]
    return get_role(db, email, settings)
