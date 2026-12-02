"""Idempotent migration from the single-student/global-role model to projects.

The legacy tables deliberately remain in place.  They are read only here so a
production database can be upgraded without widening a reader's access.
"""
from __future__ import annotations

import logging

from baltcore_auth import Account
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .db import (Absence, AccountSubject, Administrator, Campaign, CampaignReader,
                 GlobalDomainRule, NotifyRecipient, ProjectMember, ProjectNotifyRecipient,
                 ProjectTeacherSubject, Role, Setting, Student, utcnow)

log = logging.getLogger(__name__)

OWNER_KEY = "owner_email"
MIGRATION_KEY = "migration_r7b_complete"

ALTER_COLUMNS = {
    "campaigns": (("student_id", "INTEGER REFERENCES students(id)"),),
    "absences": (("student_id", "INTEGER REFERENCES students(id)"),),
    "notify_log": (("project_id", "INTEGER REFERENCES campaigns(id)"),),
}


def add_columns(engine: Engine) -> list[str]:
    """Add round-7b columns to existing tables; ``create_all`` owns new tables."""
    added: list[str] = []
    with engine.begin() as conn:
        for table, columns in ALTER_COLUMNS.items():
            have = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            if not have:
                continue
            for name, ddl in columns:
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
                    added.append(f"{table}.{name}")
    if added:
        log.info("round-7b migration: added columns %s", ", ".join(added))
    return added


def _norm(email: str | None) -> str:
    return (email or "").strip().lower()


def _student_parts(label: str) -> tuple[str, str]:
    raw = (label or "").strip()
    for sep in ("·", ","):
        if sep in raw:
            name, cls = raw.split(sep, 1)
            return name.strip(), cls.strip()
    return raw or "Student", ""


def owner_email(db: Session) -> str:
    row = db.get(Setting, OWNER_KEY)
    return _norm(row.value if row else "")


def set_owner_email(db: Session, email: str) -> str:
    email = _norm(email)
    row = db.get(Setting, OWNER_KEY)
    if row is None:
        db.add(Setting(key=OWNER_KEY, value=email))
    else:
        row.value = email
    db.flush()
    return email


def _migration_done(db: Session) -> bool:
    row = db.get(Setting, MIGRATION_KEY)
    return bool(row and row.value == "1")


def _mark_done(db: Session) -> None:
    row = db.get(Setting, MIGRATION_KEY)
    if row is None:
        db.add(Setting(key=MIGRATION_KEY, value="1"))
    else:
        row.value = "1"


def _legacy_domains(settings) -> tuple[str, ...]:
    """Domains enforced globally before project-local rules existed."""
    raw = getattr(settings, "allowed_domains", None)
    if raw is None:
        raw = (getattr(settings, "allowed_domain", ""),)
    elif isinstance(raw, str):
        raw = raw.split(",")
    out = []
    for value in raw:
        domain = str(value or "").strip().lower().lstrip("@")
        if domain and domain not in out:
            out.append(domain)
    return tuple(out)


def _carry_domains(db: Session, settings) -> int:
    """Preserve the round-6 teacher/student domain policy as owner rules."""
    domains = list(_legacy_domains(settings))
    if not domains:
        return 0
    changed = 0
    for role in ("teacher", "student"):
        if db.get(GlobalDomainRule, role) is None:
            db.add(GlobalDomainRule(role=role, domains=domains))
            changed += 1
    return changed


def _remove_migrated_owner_memberships(db: Session, owner: str) -> int:
    """Remove only owner rows created by the old migration.

    A real membership added later by a project administrator has ``added_by``
    and is intentionally retained, so the UI can show both Propriétaire and
    that project role.
    """
    if not owner:
        return 0
    removed = 0
    for row in db.scalars(select(ProjectMember).where(
            ProjectMember.email == owner, ProjectMember.added_by.is_(None))).all():
        for subject in db.scalars(select(ProjectTeacherSubject).where(
                ProjectTeacherSubject.project_id == row.project_id,
                ProjectTeacherSubject.email == owner)).all():
            db.delete(subject)
        db.delete(row)
        removed += 1
    return removed


def migrate(db: Session, settings) -> dict[str, int]:
    """Backfill cards, memberships and project-local settings exactly once.

    The completion marker is written in the caller's transaction together with
    every converted row. Once present, later startups perform no conversion or
    repair work at all.
    """
    stats = {k: 0 for k in (
        "owner", "students", "projects", "members", "admins", "subjects",
        "recipients", "absences", "domains", "owner_memberships_removed",
    )}
    if _migration_done(db):
        return stats

    if not owner_email(db):
        # ADMIN_EMAILS is ordered configuration: the written first address is
        # the bootstrap owner.  Do not sort it or convert it to a set.
        bootstrap = next((_norm(e) for e in settings.admin_emails if _norm(e)), "")
        if bootstrap:
            set_owner_email(db, bootstrap)
            stats["owner"] = 1

    owner = owner_email(db)
    stats["domains"] = _carry_domains(db, settings)
    stats["owner_memberships_removed"] = _remove_migrated_owner_memberships(db, owner)

    campaigns = list(db.scalars(select(Campaign).order_by(Campaign.id)).all())
    # Databases started once by the pre-marker implementation already have
    # their project links. Mark them complete without replaying legacy global
    # roles into projects created or edited since that first migration.
    already_converted = bool(campaigns) and all(c.student_id is not None for c in campaigns)
    if already_converted:
        _mark_done(db)
        db.flush()
        return stats

    student = db.scalars(select(Student).order_by(Student.id)).first()
    if student is None:
        name, class_label = _student_parts(getattr(settings, "student_label", ""))
        student = Student(name=name, class_label=class_label, created_at=utcnow())
        db.add(student)
        db.flush()
        stats["students"] = 1
    for campaign in campaigns:
        if campaign.student_id is None:
            campaign.student_id = student.id
            stats["projects"] += 1

    role_rows = {_norm(r.email): r.role for r in db.scalars(select(Role)).all()}
    accounts = list(db.scalars(select(Account).order_by(Account.email)).all())
    reader_grants = {(r.campaign_id, _norm(r.email)) for r in db.scalars(select(CampaignReader)).all()}
    added_admins = {_norm(r.email) for r in db.scalars(
        select(Administrator).where(Administrator.added_by.is_not(None))).all()}

    for campaign in campaigns:
        for account in accounts:
            email = _norm(account.email)
            if email == owner:
                continue
            role = role_rows.get(email, "teacher")
            granted = (campaign.id, email) in reader_grants
            if role == "reader" and not granted and email not in added_admins:
                continue                    # critical: do not widen legacy reader access
            row = db.get(ProjectMember, (campaign.id, email))
            if row is None:
                row = ProjectMember(project_id=campaign.id, email=email, role=role,
                                    is_admin=email in added_admins,
                                    read_access=bool(granted and role != "reader"),
                                    added_by=None, added_at=utcnow())
                db.add(row)
                stats["members"] += 1
                if row.is_admin:
                    stats["admins"] += 1
            elif email in added_admins and not row.is_admin:
                row.is_admin = True
                stats["admins"] += 1

        for old in db.scalars(select(AccountSubject).order_by(
                AccountSubject.email, AccountSubject.position, AccountSubject.subject_id)).all():
            key = (campaign.id, _norm(old.email), old.subject_id)
            if db.get(ProjectTeacherSubject, key) is None:
                db.add(ProjectTeacherSubject(project_id=campaign.id, email=key[1],
                                             subject_id=old.subject_id, position=old.position))
                stats["subjects"] += 1
        for old in db.scalars(select(NotifyRecipient).order_by(NotifyRecipient.id)).all():
            exists = db.scalar(select(ProjectNotifyRecipient.id).where(
                ProjectNotifyRecipient.project_id == campaign.id,
                ProjectNotifyRecipient.email == _norm(old.email)))
            if exists is None:
                db.add(ProjectNotifyRecipient(project_id=campaign.id, email=_norm(old.email), lang=old.lang))
                stats["recipients"] += 1

    for absence in db.scalars(select(Absence).where(Absence.student_id.is_(None))).all():
        absence.student_id = student.id
        stats["absences"] += 1
    _mark_done(db)
    db.flush()
    return stats
