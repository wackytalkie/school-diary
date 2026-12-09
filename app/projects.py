"""Project/student lifecycle operations for the round-7b UI."""
from __future__ import annotations

from copy import deepcopy
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import access, audit
from .db import (Campaign, ProjectMember, Question, Stage,
                 StageCategory, StageGroup, Student, utcnow)


def create_project(db: Session, *, names: dict, student_id: int, by_email: str,
                   start_date: date | None, end_date: date | None = None, public_holidays: str = "lt",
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
    c = Campaign(name=deepcopy(names), start_date=start_date, end_date=end_date,
                 status="draft", final_thanks={},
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
    audit.record(db, "project.created", actor_email=by_email, object_type="project",
                 object_id=c.id, object_label=next((v for v in names.values() if v), None), project_id=c.id,
                 meta={"student_id": student_id})
    return c


def copy_project(db: Session, source: Campaign, *, names: dict, student_id: int,
                 by_email: str, start_date: date) -> Campaign:
    """Copy structure only; all questionnaire dates are cleared.

    The copy is independent (owner, 2026-12-06): links among the copied questions are kept with fresh
    group keys, and nothing links back to the source project (links never cross projects)."""
    access.require_manage(db, source.id, by_email)
    target = create_project(db, names=names, student_id=student_id, by_email=by_email,
                            start_date=start_date, public_holidays=source.public_holidays,
                            holiday_series_id=source.holiday_series_id)
    target.final_thanks = deepcopy(source.final_thanks or {})
    from . import hierarchy
    category_map, group_map = hierarchy.clone_project_library(db, source.id, target.id)
    qmap: dict[int, Question] = {}
    for old_stage in sorted(source.stages, key=lambda x: (x.position, x.id)):
        new_stage = Stage(campaign_id=target.id, position=old_stage.position, setup_state="draft",
                          name=deepcopy(old_stage.name or {}), start_date=None, end_date=None,
                          periodicity=old_stage.periodicity, school_days_only=old_stage.school_days_only,
                          reminders_on=old_stage.reminders_on, reminder_time=old_stage.reminder_time,
                          instruction=deepcopy(old_stage.instruction or {}),
                          thanks=deepcopy(old_stage.thanks or {}), late_days=old_stage.late_days,
                          max_reminders=old_stage.max_reminders,
                          due_weekday=old_stage.due_weekday, period_mode=old_stage.period_mode,
                          max_days_back=old_stage.max_days_back,
                          show_categories=old_stage.show_categories,
                          show_groups=old_stage.show_groups, created_at=utcnow())
        db.add(new_stage)
        db.flush()
        for selected in db.scalars(select(StageCategory).where(
                StageCategory.stage_id == old_stage.id)).all():
            db.add(StageCategory(stage_id=new_stage.id,
                                 category_id=category_map[selected.category_id],
                                 position=selected.position))
        for selected in db.scalars(select(StageGroup).where(
                StageGroup.stage_id == old_stage.id)).all():
            db.add(StageGroup(stage_id=new_stage.id,
                              group_id=group_map[selected.group_id],
                              position=selected.position))
        for old_q in db.scalars(select(Question).where(Question.stage_id == old_stage.id)
                                .order_by(Question.position, Question.id)).all():
            new_q = Question(
                key=f"{old_q.key}_copy_{target.id}_{new_stage.id}", type=old_q.type,
                required=old_q.required, position=old_q.position, hidden=old_q.hidden,
                labels=deepcopy(old_q.labels), min=old_q.min, max=old_q.max,
                prompt_hint=deepcopy(old_q.prompt_hint),
                min_label=deepcopy(old_q.min_label), max_label=deepcopy(old_q.max_label),
                scale_labels=deepcopy(old_q.scale_labels),
                max_length=old_q.max_length, options=deepcopy(old_q.options),
                stage_id=new_stage.id, indicator_id=None, max_days_back=old_q.max_days_back,
                roles=deepcopy(old_q.roles), allow_na=old_q.allow_na,
                change_labels=deepcopy(old_q.change_labels),
                unit_key=old_q.unit_key, unit_labels=deepcopy(old_q.unit_labels),
                decimals=old_q.decimals, link_key=None,
                chart_direction=old_q.chart_direction,
                yes_no_labels=deepcopy(old_q.yes_no_labels),
                matrix_rows=deepcopy(old_q.matrix_rows),
                matrix_columns=deepcopy(old_q.matrix_columns),
                category_id=category_map.get(old_q.category_id),
                group_id=group_map.get(old_q.group_id), created_at=utcnow())
            db.add(new_q)
            db.flush()
            qmap[old_q.id] = new_q
        # Custom periodicity settings belong to respondent rows. Since members
        # and participants are explicitly not copied, no ScheduleVersion is copied.
    db.flush()
    from . import links
    copies_by_key: dict[str, list[Question]] = {}
    for old_id, new_q in qmap.items():
        old_key = links.group_key(db.get(Question, old_id))
        if old_key is not None:
            copies_by_key.setdefault(old_key, []).append(new_q)
    for old_key in sorted(copies_by_key):
        copies = copies_by_key[old_key]
        if len(copies) > 1:
            fresh = links.new_key(db, min(q.id for q in copies))
            for new_q in copies:
                new_q.link_key = fresh
            db.flush()
    audit.record(db, "project.copied", actor_email=by_email, object_type="project",
                 object_id=target.id, object_label=next((v for v in names.values() if v), None),
                 project_id=target.id, meta={"source_project_id": source.id})
    return target


def can_create_project(db: Session, email: str) -> bool:
    """Owner or administrator of at least one project may create another."""
    return access.is_owner(db, email) or bool(access.managed_project_ids(db, email))
