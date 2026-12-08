"""Stable shared APIs for the Round-9 implementation workers."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, object_session

from . import access, campaigns, fill
from .db import (Campaign, Entry, FillDraft, ProjectMember, Question,
                 QuestionCategory, QuestionGroup, Stage, StageRespondent, utcnow)
from .questions import answers_to_form_values, validate_answers
from .roles import norm


class DraftValidationError(ValueError):
    def __init__(self, errors: dict[str, str]):
        super().__init__("draft answers are not ready to submit")
        self.errors = errors


YES_NO_DEFAULTS = {
    "yes": {"fr": "Oui", "lt": "Taip", "en": "Yes"},
    "no": {"fr": "Non", "lt": "Ne", "en": "No"},
}


def validate_project_dates(start: date | None, end: date | None) -> bool:
    """Whether an optional inclusive Project date range is internally valid."""
    return start is None or end is None or end >= start


def project_dates(project: Campaign) -> tuple[date | None, date | None, str]:
    """Resolve Project dates and say whether the end is explicit or derived.

    A NULL ``Campaign.end_date`` preserves the pre-9b behavior by deriving the
    end from questionnaire schedules. New Questionnaire forms use the first
    two returned values as their defaults.
    """
    if project.end_date is not None:
        if not validate_project_dates(project.start_date, project.end_date):
            raise ValueError("project_end_before_start")
        return project.start_date, project.end_date, "project"
    return project.start_date, campaigns.campaign_end(project), "questionnaires"


def effective_direction(question: Question | dict[str, Any]) -> str:
    """Return ``higher``, ``lower`` or ``none`` for one question.

    Explicit question settings win. NULL inherits group, then category, and
    an unstructured question retains the historical higher-is-better default.
    Dictionary records may provide ``group_direction`` and
    ``category_direction`` so bulk analytics can call this resolver without
    issuing per-question queries.
    """
    if isinstance(question, dict):
        explicit = question.get("chart_direction")
        group_direction = question.get("group_direction")
        category_direction = question.get("category_direction")
    else:
        explicit = question.chart_direction
        group_direction = category_direction = None
        db = object_session(question)
        if db is not None and question.group_id is not None:
            group = db.get(QuestionGroup, question.group_id)
            group_direction = group.direction if group is not None else None
        if db is not None and question.category_id is not None:
            category = db.get(QuestionCategory, question.category_id)
            category_direction = category.direction if category is not None else None
    if explicit in ("higher", "lower", "none"):
        return explicit
    inherited = group_direction or category_direction or "better"
    return "lower" if inherited in ("lower", "worse") else \
        "none" if inherited == "none" else "higher"


def effective_yes_no_labels(question: Question | dict[str, Any]) -> dict[str, dict[str, str]]:
    """Return complete localized Yes/No labels without mutating stored JSON."""
    custom = question.get("yes_no_labels") if isinstance(question, dict) else question.yes_no_labels
    result = deepcopy(YES_NO_DEFAULTS)
    if isinstance(custom, dict):
        for answer in ("yes", "no"):
            labels = custom.get(answer)
            if isinstance(labels, dict):
                for lang in ("fr", "lt", "en"):
                    if isinstance(labels.get(lang), str) and labels[lang]:
                        result[answer][lang] = labels[lang]
    return result


def yes_no_labels(question: Question | dict[str, Any], lang: str) -> tuple[str, str]:
    """Return the effective (Yes label, No label) pair for one locale."""
    if lang not in ("fr", "lt", "en"):
        raise ValueError("invalid_language")
    labels = effective_yes_no_labels(question)
    return labels["yes"][lang], labels["no"][lang]


def linked_identity(question: Question | dict[str, Any]) -> str:
    """Return the question's link group key (``links.group_key``), else its own identity.

    Round 10: link groups are the single link model, so this is the one place charts
    learn which questions are "the same question" across questionnaires."""
    from .links import group_key
    key = group_key(question)
    if key:
        return str(key)
    if isinstance(question, dict):
        return str(question.get("code") or question.get("key") or "")
    return str(question.key)


def can_toggle_multiple(question: Question) -> bool:
    """Whether an unanswered Choice/Checks question may change cardinality."""
    if question.type not in ("choice", "checks"):
        return False
    db = object_session(question)
    if db is None:
        raise ValueError("question must be attached to a Session")
    entry_answers = db.scalars(select(Entry.answers).where(
        Entry.stage_id == question.stage_id)).all()
    if any(question.key in (answers or {}) for answers in entry_answers):
        return False
    draft_answers = db.scalars(select(FillDraft.answers).where(
        FillDraft.stage_id == question.stage_id)).all()
    return not any(question.key in (answers or {}) for answers in draft_answers)


def toggle_multiple(question: Question) -> Question:
    """Switch Choice ↔ Checks, refusing once any persisted answer exists."""
    if question.type not in ("choice", "checks"):
        raise ValueError("question_not_choice")
    if not can_toggle_multiple(question):
        raise ValueError("question_has_answers")
    question.type = "checks" if question.type == "choice" else "choice"
    db = object_session(question)
    if db is not None:
        db.flush()
    return question


def project_launch_readiness(project: Campaign) -> dict[str, Any]:
    """Return the ordered setup checklist and launch blockers for ``project``."""
    db = object_session(project)
    if db is None:
        raise ValueError("project must be attached to a Session")
    member_count = db.scalar(select(func.count()).select_from(ProjectMember).where(
        ProjectMember.project_id == project.id)) or 0
    stages = list(db.scalars(select(Stage).where(Stage.campaign_id == project.id)
                             .order_by(Stage.position, Stage.id)).all())
    stage_ids = [stage.id for stage in stages]
    from .answering import answering_pairs              # v9.15.1: a silent place does not make a stage ready
    respondent_stage_ids = {sid for sid, _email in answering_pairs(db, stages)}
    dated = project.start_date is not None
    launchable_stage = next((stage for stage in stages if stage.id in respondent_stage_ids), None)
    launch_blockers: list[str] = []
    if not dated:
        launch_blockers.append("dates_required")
    if not stages:
        launch_blockers.append("questionnaire_required")
    elif launchable_stage is None:
        launch_blockers.append("questionnaire_respondents_required")

    states = [True, member_count > 0, bool(stages), not launch_blockers]
    labels = ["project_created", "add_members", "create_questionnaire", "review_and_launch"]
    reasons = [[], ["members_required"] if not states[1] else [],
               ["questionnaire_required"] if not states[2] else [], launch_blockers]
    current_index = next((idx for idx, done in enumerate(states) if not done), len(states) - 1)
    steps = []
    for index, (key, done, blocking) in enumerate(zip(labels, states, reasons)):
        steps.append({
            "key": key,
            "position": index + 1,
            "done": bool(done),
            "current": index == current_index and not done,
            "locked": index > current_index,
            "blocking_reasons": list(blocking),
        })
    next_step = next((step["key"] for step in steps if not step["done"]), None)
    return {
        "steps": steps,
        "ready": not launch_blockers,
        "blocking_reasons": launch_blockers,
        "next_recommended_step": next_step,
    }


def member_capabilities(project: Campaign | int, account: str | Any, db: Session | None = None) -> dict[str, bool]:
    """Resolve fill, result, Trends and administration rights independently."""
    if isinstance(project, Campaign):
        db = db or object_session(project)
        project_id = project.id
    else:
        project_id = int(project)
    if db is None:
        raise ValueError("a Session is required")
    email = norm(account if isinstance(account, str) else getattr(account, "email", ""))
    owner = access.is_owner(db, email)
    member = access.membership(db, project_id, email)
    admin = owner or bool(member and member.is_admin)
    places = list(db.scalars(select(Stage).join(StageRespondent, Stage.id == StageRespondent.stage_id).where(
        Stage.campaign_id == project_id, StageRespondent.email == email)).all()) \
        if member and member.role in access.RESPONDENT_ROLES else []
    from .answering import answering_pairs                    # v9.16.1: only places that ask him something
    fill_access = any(email_ == email for _sid, email_ in answering_pairs(db, places))
    read = owner or bool(member and (member.is_admin or member.read_access or member.role == "reader"))
    from .charts7 import has_chart_access
    return {"fill": fill_access, "submissions": read, "completion": read,
            "trends": bool(has_chart_access(db, project_id, email)), "admin": admin}


def draft_slot_key(expected_date: date | str, lesson_or_slot_id: str | int | None = None) -> str:
    day = expected_date.isoformat() if isinstance(expected_date, date) else str(expected_date).strip()
    date.fromisoformat(day)
    suffix = "" if lesson_or_slot_id in (None, "") else f"#{lesson_or_slot_id}"
    return f"{day}{suffix}"


def draft_slot_key_week(monday: date) -> str:
    """Stable draft slot for one ISO-week summary (distinct from its Monday)."""
    from .periods import iso_week_key
    return f"W:{iso_week_key(monday)}"


def save_draft(db: Session, account: str | Any, questionnaire_id: int, slot_key: str,
               answers: dict[str, Any], updated_at: datetime | None = None) -> FillDraft:
    email = norm(account if isinstance(account, str) else getattr(account, "email", ""))
    if not email or db.get(Stage, questionnaire_id) is None:
        raise ValueError("invalid draft owner or questionnaire")
    slot_key = str(slot_key).strip()
    if not slot_key:
        raise ValueError("slot_key is required")
    key = (email, questionnaire_id, slot_key)
    row = db.get(FillDraft, key)
    if row is None:
        row = FillDraft(account_email=email, stage_id=questionnaire_id, slot_key=slot_key)
        db.add(row)
    row.answers = deepcopy(dict(answers or {}))
    row.updated_at = updated_at or utcnow()
    db.flush()
    return row


def merge_draft(db: Session, account: str | Any, questionnaire_id: int, slot_key: str,
                patch: dict[str, Any], updated_at: datetime | None = None) -> FillDraft:
    """Atomically merge one posted form part into its one draft row.

    JSON Merge Patch preserves partial-save semantics: values replace the
    same question and ``None`` removes a cleared answer. The SQLite upsert is
    the concurrency boundary for simultaneous autosaves.
    """
    email = norm(account if isinstance(account, str) else getattr(account, "email", ""))
    if not email or db.get(Stage, questionnaire_id) is None:
        raise ValueError("invalid draft owner or questionnaire")
    slot_key = str(slot_key).strip()
    if not slot_key:
        raise ValueError("slot_key is required")
    when = updated_at or utcnow()
    payload = deepcopy(dict(patch or {}))
    initial = {key: value for key, value in payload.items() if value is not None}
    stmt = sqlite_insert(FillDraft).values(
        account_email=email, stage_id=questionnaire_id, slot_key=slot_key,
        answers=initial, updated_at=when,
    ).on_conflict_do_update(
        index_elements=[FillDraft.account_email, FillDraft.stage_id, FillDraft.slot_key],
        set_={
            "answers": func.json_patch(FillDraft.answers, json.dumps(payload)),
            "updated_at": when,
        },
    )
    db.execute(stmt)
    db.flush()
    db.expire_all()
    row = db.get(FillDraft, (email, questionnaire_id, slot_key))
    if row is None:
        raise RuntimeError("draft upsert failed")
    return row


def load_draft(db: Session, account: str | Any, questionnaire_id: int, slot_key: str) -> FillDraft | None:
    email = norm(account if isinstance(account, str) else getattr(account, "email", ""))
    return db.get(FillDraft, (email, questionnaire_id, str(slot_key).strip())) if email else None


def request_draft_review(db: Session, account: str | Any, questionnaire_id: int, slot_key: str,
                         requested_at: datetime | None = None) -> FillDraft:
    """Remember the first review attempt without disturbing later autosaves."""
    row = load_draft(db, account, questionnaire_id, slot_key)
    when = requested_at or utcnow()
    if row is None:
        row = save_draft(db, account, questionnaire_id, slot_key, {}, when)
    if row.review_requested_at is None:
        row.review_requested_at = when
        db.flush()
    return row


def promote_draft_to_entry(db: Session, account: str | Any, questionnaire_id: int, slot_key: str, *,
                           user_id: int, role: str, now_utc: datetime, tz,
                           questions: list[dict] | None = None):
    """Validate a saved draft with the production validator, then create its Entry."""
    row = load_draft(db, account, questionnaire_id, slot_key)
    if row is None:
        raise ValueError("draft_not_found")
    stage = db.get(Stage, questionnaire_id)
    if stage is None:
        raise ValueError("questionnaire_not_found")
    email = row.account_email
    questions = questions or fill.form_questions(db, stage.id, stored=row.answers, role=role)
    values = answers_to_form_values(row.answers)
    form = {key: value if isinstance(value, list) else [value] for key, value in values.items()}
    from .periods import local_today
    answers, errors = validate_answers(questions, form, today=local_today(now_utc, tz))
    if errors:
        raise DraftValidationError(errors)
    sd = campaigns.stage_dates(stage)
    if stage.periodicity == "custom":
        from .schedules import parse_period_key
        observed_on, subject_id = parse_period_key(row.slot_key)
        if observed_on is None:
            raise ValueError("invalid_slot_key")
        entry = fill.create_custom_entry(db, sd, user_id, email, role, answers, observed_on,
                                         subject_id, now_utc, tz, questions)
    elif stage.periodicity == "weekly" and stage.due_weekday is not None:
        from . import weekly
        selected_key = row.slot_key[2:] if row.slot_key.startswith("W:") else row.slot_key
        if weekly.parse_key(selected_key) is None:
            raise ValueError("invalid_slot_key")
        entry = fill.create_weekly_entry(db, sd, user_id, email, role, answers,
                                         selected_key, now_utc, tz, questions)
    else:
        entry = fill.create_entry(db, sd, user_id, email, role, answers, now_utc, tz, questions)
    # The existing creation functions commit after their full validation.
    persisted = db.get(FillDraft, (email, questionnaire_id, row.slot_key))
    if persisted is not None:
        db.delete(persisted)
        db.commit()
    return entry
