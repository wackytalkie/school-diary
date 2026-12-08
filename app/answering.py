"""Who really answers a questionnaire (v9.16.1).

A respondent place (StageRespondent) counts only when the questionnaire has a visible question for that person's
role in the project. Prod 08.12: a student ticked in a parents-only questionnaire saw it on Today although it asked
him nothing. Such a place gives no Today card, no form, no invitation or reminder and no expected answer; the editor
and Manage access show it with a note so it can be unticked, and the editor no longer accepts new ones.

A questionnaire without any visible question yet (being set up) keeps every place: there is nothing to compare.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Iterable

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from .db import ProjectMember, Question, Stage, StageRespondent


def asked_roles_by_stage(db: Session, stage_ids: Iterable[int]) -> dict[int, set[str]]:
    """{stage id: roles with at least one visible question}; a stage without visible questions is absent."""
    from .campaigns import question_roles
    ids = [sid for sid in set(stage_ids) if sid is not None]
    out: dict[int, set[str]] = defaultdict(set)
    if not ids:
        return out
    for question in db.scalars(select(Question).where(Question.stage_id.in_(ids), Question.hidden.is_(False))).all():
        out[question.stage_id].update(question_roles(question))
    return out


def _roles_in_projects(db: Session, project_ids: Iterable[int]) -> dict[tuple[int, str], str]:
    ids = [pid for pid in set(project_ids) if pid is not None]
    if not ids:
        return {}
    return {(row.project_id, row.email.lower()): row.role for row in db.scalars(
        select(ProjectMember).where(ProjectMember.project_id.in_(ids))).all()}


_MEMO = "answering_pairs"


def _forget(session, *_args):
    session.info.pop(_MEMO, None)


# Pages ask the same question many times (Completion, heat map, Today): one answer per transaction; a flush, a
# new transaction or a rollback drops it, so a new tick or question is always seen.
for _name in ("after_begin", "after_flush", "after_soft_rollback", "after_commit", "after_transaction_end"):
    event.listen(Session, _name, _forget)


def _project_pairs(db: Session, project_ids: frozenset[int]) -> set[tuple[int, str]]:
    """Answering places of every questionnaire of these projects: three queries, once per transaction."""
    memo = db.info.setdefault(_MEMO, {})
    if project_ids in memo:
        return memo[project_ids]
    from .campaigns import question_roles
    asked: dict[int, set[str]] = defaultdict(set)
    for question in db.scalars(select(Question).join(Stage, Stage.id == Question.stage_id).where(
            Stage.campaign_id.in_(project_ids), Question.hidden.is_(False))).all():
        asked[question.stage_id].update(question_roles(question))
    members = _roles_in_projects(db, project_ids)
    legacy = None
    out = set()
    for stage_id, project_id, email in db.execute(select(
            StageRespondent.stage_id, Stage.campaign_id, StageRespondent.email).join(
            Stage, Stage.id == StageRespondent.stage_id).where(Stage.campaign_id.in_(project_ids))).all():
        roles = asked.get(stage_id)
        if not roles:
            out.add((stage_id, email))
            continue
        role = members.get((project_id, email.lower()))
        if role is None:                                    # legacy projects without members: account role
            if legacy is None:
                from .roles import roles_map
                legacy = roles_map(db)
            from .roles import TEACHER
            role = legacy.get(email.lower(), TEACHER)
        if role in roles:
            out.add((stage_id, email))
    memo[project_ids] = out
    return out


def answering_pairs(db: Session, stages: Iterable[Stage]) -> set[tuple[int, str]]:
    """{(stage id, e-mail)} of the respondent places of ``stages`` that really answer."""
    stages = [stage for stage in stages if stage is not None]
    if not stages:
        return set()
    wanted = {stage.id for stage in stages}
    pairs = _project_pairs(db, frozenset(stage.campaign_id for stage in stages))
    return {pair for pair in pairs if pair[0] in wanted}


def answering_emails(db: Session, stage: Stage) -> list[str]:
    """Respondents of ``stage`` who really answer it, sorted."""
    return sorted(email for _sid, email in answering_pairs(db, [stage]))


def answers(db: Session, stage: Stage, email: str) -> bool:
    """``email`` has a respondent place in ``stage`` and the stage asks their role something."""
    return (stage.id, email.lower()) in {(sid, e.lower()) for sid, e in answering_pairs(db, [stage])}


def role_asked(db: Session, stage: Stage, role: str | None) -> bool:
    """The stage has a visible question for ``role`` (or no visible question at all yet)."""
    roles = asked_roles_by_stage(db, [stage.id]).get(stage.id)
    return not roles or role in roles


def silent_places(db: Session, stage: Stage) -> list[str]:
    """Respondent places of ``stage`` that answer nothing (their role has no question), sorted."""
    answering = {email for _sid, email in answering_pairs(db, [stage])}
    return sorted(row.email for row in stage.respondents if row.email not in answering)
