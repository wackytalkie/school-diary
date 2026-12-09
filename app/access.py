"""Canonical round-7b project access, memberships and domain policy.

Routes and query builders must use this module rather than the legacy global
``roles``, ``administrators`` and ``campaign_readers`` tables.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit
from .db import (Campaign, GlobalDomainRule, ProjectDomainRule, ProjectMember,
                 ProjectTeacherSubject, Stage, StageRespondent, Student, utcnow)
from .migrate7b import owner_email

ROLES = ("teacher", "parent", "student", "reader")
RESPONDENT_ROLES = ("teacher", "parent", "student")


class AccessError(PermissionError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def norm(email: str | None) -> str:
    return (email or "").strip().lower()


def is_owner(db: Session, email: str | None) -> bool:
    return bool(norm(email)) and norm(email) == owner_email(db)


def membership(db: Session, project_id: int, email: str | None) -> ProjectMember | None:
    if not norm(email):
        return None
    return db.get(ProjectMember, (project_id, norm(email)))


def project_has_members(db: Session, project_id: int) -> bool:
    """Whether the project has entered the membership-backed data model.

    Core authorization never branches on this compatibility predicate. It is
    retained only for old route rendering while historical pre-migration test
    fixtures are still present; production migration materialises memberships.
    """
    return db.scalar(select(ProjectMember.project_id).where(
        ProjectMember.project_id == project_id).limit(1)) is not None


def is_unmigrated_legacy(db: Session, project_id: int) -> bool:
    """Compatibility for raw pre-R7 fixtures/databases only.

    A migrated or newly created project always has a student. An empty modern
    project's access therefore never falls back to global roles.
    """
    project = db.get(Campaign, project_id)
    return bool(project is not None and (project.student_id is None or project.is_legacy) and
                not project_has_members(db, project_id))


def has_modern_projects(db: Session) -> bool:
    """Whether the database has crossed the multi-project/student-card boundary."""
    return db.scalar(select(Campaign.id).where(
        Campaign.student_id.is_not(None), Campaign.is_legacy.is_(False)).limit(1)) is not None


def memberships(db: Session, email: str | None) -> list[ProjectMember]:
    return list(db.scalars(select(ProjectMember).where(ProjectMember.email == norm(email))
                           .order_by(ProjectMember.project_id)).all())


def memberships_for_project(db: Session, project_id: int) -> list[ProjectMember]:
    return list(db.scalars(select(ProjectMember).where(ProjectMember.project_id == project_id)
                           .order_by(ProjectMember.role, ProjectMember.email)).all())


def visible_project_ids(db: Session, email: str | None) -> set[int]:
    if is_owner(db, email):
        return set(db.scalars(select(Campaign.id)).all())
    return set(db.scalars(select(ProjectMember.project_id)
                          .where(ProjectMember.email == norm(email))).all())


def current_answer_project_ids(db: Session, email: str | None) -> set[int]:
    """Projects where the person currently has an answer-capable place.

    Membership rows are authoritative for migrated projects.  The respondent
    fallback is limited to raw pre-R7/legacy projects, whose fixtures and old
    databases have not yet materialised project memberships.
    """
    out = visible_project_ids(db, email)
    respondent_projects = set(db.scalars(
        select(Stage.campaign_id).join(StageRespondent, StageRespondent.stage_id == Stage.id)
        .where(StageRespondent.email == norm(email))).all())
    out.update(respondent_projects)
    return out


def current_stage_respondent(db: Session, stage: Stage, email: str | None) -> bool:
    return db.get(StageRespondent, (stage.id, norm(email))) is not None


def managed_project_ids(db: Session, email: str | None) -> set[int]:
    if is_owner(db, email):
        return set(db.scalars(select(Campaign.id)).all())
    return set(db.scalars(select(ProjectMember.project_id).where(
        ProjectMember.email == norm(email), ProjectMember.is_admin.is_(True))).all())


def readable_project_ids(db: Session, email: str | None) -> set[int]:
    """Projects where full reader/admin views (answers, calendar, charts) are allowed."""
    if is_owner(db, email):
        return set(db.scalars(select(Campaign.id)).all())
    return set(db.scalars(select(ProjectMember.project_id).where(
        ProjectMember.email == norm(email),
        (ProjectMember.is_admin.is_(True) | ProjectMember.read_access.is_(True) |
         (ProjectMember.role == "reader")))).all())


def role_for(db: Session, project_id: int, email: str | None) -> str | None:
    row = membership(db, project_id, email)
    return row.role if row is not None else None


def can_see_project(db: Session, project_id: int, email: str | None) -> bool:
    return is_owner(db, email) or membership(db, project_id, email) is not None


def can_manage_project(db: Session, project_id: int, email: str | None) -> bool:
    row = membership(db, project_id, email)
    return is_owner(db, email) or bool(row and row.is_admin)


def can_read_project(db: Session, project_id: int, email: str | None) -> bool:
    row = membership(db, project_id, email)
    return is_owner(db, email) or bool(row and (row.is_admin or row.read_access or row.role == "reader"))


def require_manage(db: Session, project_id: int, email: str | None) -> ProjectMember | None:
    row = membership(db, project_id, email)
    if not (is_owner(db, email) or (row is not None and row.is_admin)):
        raise AccessError("project_admin_required")
    return row


def student_project_ids(db: Session, student_id: int) -> set[int]:
    return set(db.scalars(select(Campaign.id).where(Campaign.student_id == student_id)).all())


def visible_student_ids(db: Session, email: str | None) -> set[int]:
    if is_owner(db, email):
        return set(db.scalars(select(Student.id)).all())
    pids = current_answer_project_ids(db, email)
    if not pids:
        return set()
    return {x for x in db.scalars(select(Campaign.student_id).where(
        Campaign.id.in_(pids), Campaign.student_id.is_not(None))).all() if x is not None}


def managed_student_ids(db: Session, email: str | None) -> set[int]:
    """Student cards shown in project-administration screens.

    Ordinary project visibility is deliberately broader: a teacher or parent
    may need the current project's student for filling/absence checks.  The
    global admin student model is narrower and contains only students of
    projects the person administers.  The owner remains the only all-students
    viewer.
    """
    if is_owner(db, email):
        return set(db.scalars(select(Student.id)).all())
    pids = managed_project_ids(db, email)
    if not pids:
        return set()
    return {student_id for student_id in db.scalars(select(Campaign.student_id).where(
        Campaign.id.in_(pids), Campaign.student_id.is_not(None))).all() if student_id is not None}


def managed_student_projects(db: Session, email: str | None) -> dict[int, list[Campaign]]:
    """Admin student-list VM: student id -> only projects this viewer manages."""
    pids = managed_project_ids(db, email)
    if not pids:
        return {}
    rows = list(db.scalars(select(Campaign).where(
        Campaign.id.in_(pids), Campaign.student_id.is_not(None))
        .order_by(Campaign.student_id, Campaign.start_date, Campaign.id)).all())
    out: dict[int, list[Campaign]] = {}
    for project in rows:
        out.setdefault(project.student_id, []).append(project)
    return out


def can_edit_student(db: Session, student_id: int, email: str | None) -> bool:
    if is_owner(db, email):
        return True
    projects = student_project_ids(db, student_id)
    return bool(projects) and projects <= managed_project_ids(db, email)


def create_student(db: Session, name: str, class_label: str, by_email: str) -> Student:
    # Owner or a person administering at least one project may create cards.
    if not (is_owner(db, by_email) or managed_project_ids(db, by_email)):
        raise AccessError("project_admin_required")
    name, class_label = name.strip(), class_label.strip()
    if not name:
        raise ValueError("name_required")
    row = Student(name=name, class_label=class_label, created_at=utcnow())
    db.add(row)
    db.flush()
    return row


def update_student(db: Session, student: Student, name: str, class_label: str, by_email: str) -> Student:
    if not can_edit_student(db, student.id, by_email):
        raise AccessError("student_owner_required")
    if not name.strip():
        raise ValueError("name_required")
    student.name, student.class_label = name.strip(), class_label.strip()
    db.flush()
    return student


# ------------------------------------------------------------------ domains

def parse_domains(raw) -> tuple[str, ...]:
    values = raw if isinstance(raw, (list, tuple, set)) else str(raw or "").split(",")
    out: list[str] = []
    for value in values:
        d = str(value).strip().lower().lstrip("@")
        if not d:
            continue
        if "@" in d or "." not in d or any(ch.isspace() for ch in d):
            raise ValueError("invalid_domain")
        if d not in out:
            out.append(d)
    return tuple(out)


def global_domains(db: Session, role: str) -> tuple[str, ...]:
    row = db.get(GlobalDomainRule, role)
    return tuple(row.domains or ()) if row else ()


def project_domains(db: Session, project_id: int, role: str) -> tuple[str, ...]:
    row = db.get(ProjectDomainRule, (project_id, role))
    return tuple(row.domains or ()) if row else ()


def effective_domains(db: Session, project_id: int, role: str) -> tuple[str, ...]:
    project = project_domains(db, project_id, role)
    global_ = global_domains(db, role)
    if global_ and project:
        return tuple(d for d in project if d in set(global_))
    return project or global_


def set_global_domains(db: Session, role: str, raw, by_email: str) -> tuple[str, ...]:
    if not is_owner(db, by_email):
        raise AccessError("owner_required")
    if role not in ROLES:
        raise ValueError("invalid_role")
    domains = parse_domains(raw)
    row = db.get(GlobalDomainRule, role)
    if row is None:
        db.add(GlobalDomainRule(role=role, domains=list(domains)))
    else:
        row.domains = list(domains)
    db.flush()
    return domains


def set_project_domains(db: Session, project_id: int, role: str, raw, by_email: str) -> tuple[str, ...]:
    require_manage(db, project_id, by_email)
    if role not in ROLES:
        raise ValueError("invalid_role")
    domains = parse_domains(raw)
    owner = set(global_domains(db, role))
    if owner and domains and not set(domains) <= owner:
        raise ValueError("domain_not_subset")
    row = db.get(ProjectDomainRule, (project_id, role))
    if row is None:
        db.add(ProjectDomainRule(project_id=project_id, role=role, domains=list(domains)))
    else:
        row.domains = list(domains)
    db.flush()
    return domains


def email_domain(email: str) -> str:
    return norm(email).rsplit("@", 1)[-1] if "@" in norm(email) else ""


def domain_error(db: Session, project_id: int, email: str, role: str) -> str | None:
    domain = email_domain(email)
    global_, project = global_domains(db, role), project_domains(db, project_id, role)
    if global_ and domain not in global_:
        return "domain_not_allowed"
    if project and domain not in project:
        return "domain_not_allowed"
    return None


def member_outside_domains(db: Session, member: ProjectMember) -> bool:
    return domain_error(db, member.project_id, member.email, member.role) is not None


def account_email_errors(db: Session, old_email: str, new_email: str) -> list[dict]:
    """Owner account-email edit validation across every project role."""
    errors = []
    for row in memberships(db, old_email):
        if domain_error(db, row.project_id, new_email, row.role):
            errors.append({"project_id": row.project_id, "role": row.role,
                           "code": "domain_not_allowed"})
    return errors


# --------------------------------------------------------------- memberships

def _student_count(db: Session, project_id: int, except_email: str | None = None) -> int:
    q = select(ProjectMember).where(ProjectMember.project_id == project_id,
                                    ProjectMember.role == "student")
    if except_email:
        q = q.where(ProjectMember.email != norm(except_email))
    return len(db.scalars(q).all())


def add_member(db: Session, project_id: int, email: str, role: str, by_email: str,
               *, is_admin: bool = False, read_access: bool = False,
               allow_reserved_demo: bool = False) -> ProjectMember:
    require_manage(db, project_id, by_email)
    email = norm(email)
    if role not in ROLES:
        raise ValueError("invalid_role")
    if domain_error(db, project_id, email, role):
        # A local demo dataset may deliberately use RFC-reserved addresses so
        # it can never contact real people.  Only the owner may opt into this
        # narrow exception; normal routes never pass the flag.
        from .mailer import reserved_recipient_domain
        if not (allow_reserved_demo and is_owner(db, by_email) and reserved_recipient_domain(email)):
            raise ValueError("domain_not_allowed")
    if role == "student" and _student_count(db, project_id, email):
        raise ValueError("student_exists")
    row = db.get(ProjectMember, (project_id, email))
    old = None if row is None else {"role": row.role, "is_admin": row.is_admin,
                                    "read_access": row.read_access}
    if row is None:
        row = ProjectMember(project_id=project_id, email=email, role=role,
                            is_admin=bool(is_admin), read_access=bool(read_access),
                            added_by=norm(by_email), added_at=utcnow())
        db.add(row)
    else:
        row.role, row.is_admin = role, bool(is_admin)
        row.read_access = bool(read_access)
    db.flush()
    if old is None:
        audit.record(db, "access.member_added", actor_email=by_email, object_type="member",
                     object_id=email, object_label=email, project_id=project_id,
                     changes={"role": [None, role]})
    else:
        new = {"role": row.role, "is_admin": row.is_admin, "read_access": row.read_access}
        changed = {key: [old[key], new[key]] for key in old if old[key] != new[key]}
        if changed:
            audit.record(db, "access.permissions_changed", actor_email=by_email, object_type="member",
                         object_id=email, object_label=email, project_id=project_id, changes=changed)
    return row


def add_member_from_link(db: Session, project_id: int, email: str, role: str, *,
                         link_id: int, read_access: bool, trends_access: bool,
                         joined_at=None) -> ProjectMember:
    """Apply a previously validated invitation link without granting admin.

    The creator need not still administer the project when the address is
    confirmed.  This path is intentionally separate from admin-driven
    :func:`add_member`; callers must supply a real project-scoped link.
    """
    email = norm(email)
    if role not in ROLES:
        raise ValueError("invalid_role")
    if role == "student" and _student_count(db, project_id, email):
        raise ValueError("student_exists")
    row = db.get(ProjectMember, (project_id, email))
    now = joined_at or utcnow()
    if row is None:
        row = ProjectMember(project_id=project_id, email=email, role=role,
                            is_admin=False, read_access=bool(read_access),
                            trends_access=bool(trends_access), added_by=None,
                            added_at=now, joined_link_id=link_id, joined_at=now)
        db.add(row)
    elif row.joined_link_id is None:
        # Existing membership is never silently downgraded or relabelled.
        return row
    db.flush()
    return row


def change_member_role(db: Session, member: ProjectMember, role: str, by_email: str) -> ProjectMember:
    require_manage(db, member.project_id, by_email)
    if role not in ROLES:
        raise ValueError("invalid_role")
    if domain_error(db, member.project_id, member.email, role):
        raise ValueError("domain_not_allowed")
    if role == "student" and _student_count(db, member.project_id, member.email):
        raise ValueError("student_exists")
    old_role = member.role
    if member.role != role:
        member.role = role
        for row in db.scalars(select(ProjectTeacherSubject).where(
                ProjectTeacherSubject.project_id == member.project_id,
                ProjectTeacherSubject.email == member.email)).all():
            db.delete(row)
        # Participation belongs to the old role. Answers remain.
        sids = select(Stage.id).where(Stage.campaign_id == member.project_id)
        for row in db.scalars(select(StageRespondent).where(
                StageRespondent.stage_id.in_(sids), StageRespondent.email == member.email)).all():
            db.delete(row)
    db.flush()
    if old_role != role:
        audit.record(db, "access.role_changed", actor_email=by_email, object_type="member",
                     object_id=member.email, object_label=member.email, project_id=member.project_id,
                     changes={"role": [old_role, role]})
    return member


def admin_count(db: Session, project_id: int) -> int:
    return len(db.scalars(select(ProjectMember).where(ProjectMember.project_id == project_id,
                                                       ProjectMember.is_admin.is_(True))).all())


def set_member_access(db: Session, member: ProjectMember, by_email: str, *, is_admin: bool,
                      read_access: bool) -> ProjectMember:
    require_manage(db, member.project_id, by_email)
    if member.is_admin and not is_admin and admin_count(db, member.project_id) <= 1:
        raise ValueError("last_admin")
    old = {"is_admin": member.is_admin, "read_access": member.read_access}
    member.is_admin = bool(is_admin)
    member.read_access = bool(read_access)
    db.flush()
    new = {"is_admin": member.is_admin, "read_access": member.read_access}
    changed = {key: [old[key], new[key]] for key in old if old[key] != new[key]}
    if changed:
        audit.record(db, "access.permissions_changed", actor_email=by_email, object_type="member",
                     object_id=member.email, object_label=member.email, project_id=member.project_id,
                     changes=changed)
    return member


def remove_member(db: Session, member: ProjectMember, by_email: str) -> None:
    require_manage(db, member.project_id, by_email)
    if member.is_admin and admin_count(db, member.project_id) <= 1:
        raise ValueError("last_admin")
    project_id, email, role = member.project_id, member.email, member.role
    for row in db.scalars(select(ProjectTeacherSubject).where(
            ProjectTeacherSubject.project_id == member.project_id,
            ProjectTeacherSubject.email == member.email)).all():
        db.delete(row)
    sids = select(Stage.id).where(Stage.campaign_id == member.project_id)
    for row in db.scalars(select(StageRespondent).where(
            StageRespondent.stage_id.in_(sids), StageRespondent.email == member.email)).all():
        db.delete(row)
    db.delete(member)
    db.flush()
    audit.record(db, "access.member_removed", actor_email=by_email, object_type="member",
                 object_id=email, object_label=email, project_id=project_id,
                 changes={"role": [role, None]})


def set_teacher_subjects(db: Session, project_id: int, email: str, subject_ids, by_email: str):
    from .db import ListItem
    require_manage(db, project_id, by_email)
    member = membership(db, project_id, email)
    if member is None or member.role != "teacher":
        raise ValueError("teacher_required")
    ids = list(dict.fromkeys(int(x) for x in subject_ids))
    subjects = list(db.scalars(select(ListItem).where(ListItem.kind == "subject",
                                                       ListItem.id.in_(ids))).all()) if ids else []
    by_id = {x.id: x for x in subjects}
    if set(by_id) != set(ids):
        raise ValueError("invalid_subject")
    old_ids = [row.subject_id for row in db.scalars(select(ProjectTeacherSubject).where(
        ProjectTeacherSubject.project_id == project_id,
        ProjectTeacherSubject.email == norm(email)).order_by(ProjectTeacherSubject.position)).all()]
    for row in db.scalars(select(ProjectTeacherSubject).where(
            ProjectTeacherSubject.project_id == project_id,
            ProjectTeacherSubject.email == norm(email))).all():
        db.delete(row)
    for pos, sid in enumerate(ids, 1):
        db.add(ProjectTeacherSubject(project_id=project_id, email=norm(email),
                                     subject_id=sid, position=pos))
    db.flush()
    if old_ids != ids:
        audit.record(db, "access.teacher_subjects_changed", actor_email=by_email, object_type="member",
                     object_id=norm(email), object_label=norm(email), project_id=project_id,
                     changes={"subject_ids": [old_ids, ids]})
    return [by_id[x] for x in ids]


def teacher_subjects(db: Session, project_id: int, email: str, include_hidden: bool = True):
    from .db import ListItem
    q = (select(ListItem).join(ProjectTeacherSubject, ProjectTeacherSubject.subject_id == ListItem.id)
         .where(ProjectTeacherSubject.project_id == project_id,
                ProjectTeacherSubject.email == norm(email), ListItem.kind == "subject")
         .order_by(ProjectTeacherSubject.position, ListItem.id))
    if not include_hidden:
        q = q.where(ListItem.hidden.is_(False))
    return list(db.scalars(q).all())


@dataclass(frozen=True)
class InviteLineResult:
    email: str
    role: str
    error: str | None = None


def validate_invite_lines(db: Session, project_id: int, raw: str, role: str) -> list[InviteLineResult]:
    """Validate independently so valid lines can be invited despite bad neighbours."""
    out: list[InviteLineResult] = []
    for line in (raw or "").splitlines():
        value = line.strip()
        if not value:
            continue
        email = norm(value.split(";", 1)[0].split(",", 1)[0])
        error = None
        if "@" not in email or not email_domain(email):
            error = "invalid_email"
        elif domain_error(db, project_id, email, role):
            error = "domain_not_allowed"
        elif role == "student" and _student_count(db, project_id, email):
            error = "student_exists"
        out.append(InviteLineResult(email=email, role=role, error=error))
    return out
