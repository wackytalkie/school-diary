"""Project/student lifecycle operations for the round-7b UI."""
from __future__ import annotations

from copy import deepcopy
from datetime import date
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import access
from .db import (Campaign, ProjectMember, Question, ScheduleVersion, Stage,
                 Student, utcnow)


def create_project(db: Session, *, names: dict, student_id: int, by_email: str,
                   start_date: date, public_holidays: str = "lt",
                   holiday_series_id: int | None = None) -> Campaign:
    """Create a draft and make its creator the first project administrator."""
    if not access.norm(by_email):
        raise access.AccessError("login_required")
    if not (access.is_owner(db, by_email) or access.managed_project_ids(db, by_email)):
        raise access.AccessError("project_admin_required")
    student = db.get(Student, student_id)
    if student is None:
        raise ValueError("student_not_found")
    # Non-owners may select only cards already visible to them or a fresh card
    # they just created (a card with no project yet).
    if not access.is_owner(db, by_email):
        used = access.student_project_ids(db, student_id)
        if used and student_id not in access.visible_student_ids(db, by_email):
            raise access.AccessError("student_forbidden")
    c = Campaign(name=deepcopy(names), start_date=start_date, status="draft", final_thanks={},
                 public_holidays=public_holidays, holiday_series_id=holiday_series_id,
                 student_id=student_id, created_at=utcnow())
    db.add(c)
    db.flush()
    # Ownership already grants every project permission.  It is not a project
    # role and must not manufacture a misleading Reader membership.  A
    # non-owner creator still becomes the project's first admin member.
    if not access.is_owner(db, by_email):
        db.add(ProjectMember(project_id=c.id, email=access.norm(by_email), role="reader",
                             is_admin=True, read_access=True, added_by=access.norm(by_email), added_at=utcnow()))
    db.flush()
    return c


def copy_project(db: Session, source: Campaign, *, names: dict, student_id: int,
                 by_email: str, start_date: date) -> Campaign:
    """Copy structure only; all questionnaire dates and indicator links are cleared."""
    access.require_manage(db, source.id, by_email)
    target = create_project(db, names=names, student_id=student_id, by_email=by_email,
                            start_date=start_date, public_holidays=source.public_holidays,
                            holiday_series_id=source.holiday_series_id)
    target.final_thanks = deepcopy(source.final_thanks or {})
    qmap: dict[int, Question] = {}
    for old_stage in sorted(source.stages, key=lambda x: (x.position, x.id)):
        new_stage = Stage(campaign_id=target.id, position=old_stage.position,
                          name=deepcopy(old_stage.name or {}), start_date=None, end_date=None,
                          periodicity=old_stage.periodicity, school_days_only=old_stage.school_days_only,
                          reminders_on=old_stage.reminders_on,
                          instruction=deepcopy(old_stage.instruction or {}),
                          thanks=deepcopy(old_stage.thanks or {}), late_days=old_stage.late_days,
                          max_reminders=old_stage.max_reminders, created_at=utcnow())
        db.add(new_stage)
        db.flush()
        for old_q in db.scalars(select(Question).where(Question.stage_id == old_stage.id)
                                .order_by(Question.position, Question.id)).all():
            new_q = Question(
                key=f"{old_q.key}_copy_{target.id}_{new_stage.id}", type=old_q.type,
                required=old_q.required, position=old_q.position, hidden=old_q.hidden,
                labels=deepcopy(old_q.labels), min=old_q.min, max=old_q.max,
                min_label=deepcopy(old_q.min_label), max_label=deepcopy(old_q.max_label),
                max_length=old_q.max_length, options=deepcopy(old_q.options),
                stage_id=new_stage.id, indicator_id=None, max_days_back=old_q.max_days_back,
                roles=deepcopy(old_q.roles), created_at=utcnow())
            db.add(new_q)
            db.flush()
            qmap[old_q.id] = new_q
        # Custom periodicity settings belong to respondent rows. Since members
        # and participants are explicitly not copied, no ScheduleVersion is copied.
    db.flush()
    return target


def project_cards(db: Session, email: str, today: date) -> list[dict]:
    """Complete “Mes projets” model (catalog 04-participant/01, sheet 45)."""
    ids = access.visible_project_ids(db, email)
    if not ids:
        return []
    rows = list(db.scalars(select(Campaign).where(Campaign.id.in_(ids)).order_by(
        Campaign.start_date, Campaign.id)).all())
    # The card order is actionable first. Counting is project-scoped inside
    # fill_overview, including people who have different roles per project.
    from .fill import fill_overview
    overview = fill_overview(db, email, "teacher", today, ZoneInfo("Europe/Vilnius"))
    open_by_project = {g["project"].id: g["open_count"] for g in overview["groups"]}
    owner = access.is_owner(db, email)
    can_create = owner or bool(access.managed_project_ids(db, email))
    out = []
    for project in rows:
        member = access.membership(db, project.id, email)
        student = db.get(Student, project.student_id) if project.student_id else None
        out.append({
            "project": project,
            "student": student,
            "student_label": student.label if student else "",
            "role": "owner" if owner else member.role if member else "owner",
            "owner": owner,
            "is_admin": owner or bool(member and member.is_admin),
            "read_access": owner or bool(member and
                (member.is_admin or member.read_access or member.role == "reader")),
            "status": project.status,
            "open_count": open_by_project.get(project.id, 0),
            "can_create": can_create,
            "action": "manage" if access.can_manage_project(db, project.id, email)
                      else "read" if access.can_read_project(db, project.id, email) else "open",
        })
    out.sort(key=lambda card: (not bool(card["open_count"]), card["project"].start_date,
                               card["project"].id))
    return out


def can_create_project(db: Session, email: str) -> bool:
    """Owner or administrator of at least one project may create another."""
    return access.is_owner(db, email) or bool(access.managed_project_ids(db, email))
