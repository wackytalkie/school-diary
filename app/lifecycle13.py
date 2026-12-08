"""Round 13: one life cycle for a questionnaire, shared by the editor, the project launch, Today and the mails.

A questionnaire is *launched* (``Stage.setup_state == "ready"``) or a *draft*.  Its status comes from that and
its dates only; answers never change it:

* ``draft``      not launched, or its project is still a draft: no invitation, no reminder, not on Today, the form does not open;
* ``scheduled``  launched, starts later;
* ``active``     launched and running;
* ``finished``   its dates are over, or the project ended / was cancelled;
* ``archived``   archived (Round 11).

``launch_problems`` lists what is missing before a questionnaire can be launched; ``launch`` launches it
(and the project, the first time).
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import campaigns as C, offdays, schedules as S, weekly as W
from .db import Question, Stage

DRAFT, SCHEDULED, ACTIVE, FINISHED, ARCHIVED = "draft", "scheduled", "active", "finished", "archived"
STATUSES = (DRAFT, SCHEDULED, ACTIVE, FINISHED, ARCHIVED)
# Reasons a questionnaire cannot be launched (i18n: r9s.launch.problem.<code>).
NO_QUESTIONS, NO_RESPONDENTS, NO_EXPECTED = "no_questions", "no_respondents", "no_expected"
PROJECT_ENDED = "project_ended"
SILENT_PLACES = "silent_places"          # v9.16.1: someone is ticked whose role the questionnaire asks nothing          # a finished or cancelled project launches nothing


def is_launched(stage: Stage) -> bool:
    return (getattr(stage, "setup_state", "ready") or "ready") == "ready"


def status(stage: Stage, today: date) -> str:
    if getattr(stage, "archived_at", None) is not None:
        return ARCHIVED
    project = stage.campaign
    if not is_launched(stage) or (project is not None and project.status == C.DRAFT):
        return DRAFT                            # a draft project shows nothing, whatever its questionnaires say
    if project is not None and project.status in (C.FINISHED, C.CANCELLED):
        return FINISHED
    start = stage.start_date or (project.start_date if project is not None else None)
    if start is None or today < start:
        return SCHEDULED
    if stage.end_date is not None and today > stage.end_date:
        return FINISHED
    return ACTIVE


def launch_problems(db: Session, stage: Stage) -> list[str]:
    if stage.campaign is not None and stage.campaign.status in (C.FINISHED, C.CANCELLED):
        return [PROJECT_ENDED]
    problems = []
    if db.scalar(select(Question.id).where(Question.stage_id == stage.id, Question.hidden.is_(False)).limit(1)) is None:
        problems.append(NO_QUESTIONS)
    from . import answering
    if not stage.respondents:
        problems.append(NO_RESPONDENTS)        # nothing can be expected from nobody: that is the reason
    elif answering.silent_places(db, stage):
        problems.append(SILENT_PLACES)
    elif expected_count(db, stage) == 0:
        problems.append(NO_EXPECTED)
    return problems


def launch(db: Session, stage: Stage, today: date) -> list[str]:
    """Launch ``stage`` (and its draft project). Returns the problems instead when it is not ready; nothing is
    changed then. Caller commits."""
    problems = launch_problems(db, stage)
    if problems:
        return problems
    stage.setup_state = "ready"
    project = stage.campaign
    if project.status == C.DRAFT:
        project.status = C.RUNNING if stage.start_date and stage.start_date <= today else C.SCHEDULED
    db.flush()
    return []


def expected_count(db: Session, stage: Stage) -> int:
    """Submissions the schedule expects over the questionnaire's dates (0 = nothing to collect)."""
    from . import answering
    if stage.start_date is None or stage.end_date is None:
        return 0
    if stage.periodicity == "custom":
        total = 0
        for row in S.schedule_rows(db, stage):
            if not row["disabled"] and row["version"] is not None:
                total += len(S.expected_days(db, stage, row["email"],
                                             stage.start_date, stage.end_date,
                                             row["subject_id"]))
        return total
    if W.is_weekly(stage):
        calendar = offdays.calendar_for(db, stage.campaign)
        weeks = [monday for monday in W.expected_weeks(stage)
                 if W.off_kind(db, stage, monday, calendar) is None]
        return len(weeks) * len(answering.answering_emails(db, stage))
    from .periods import stage_periods
    try:
        periods = stage_periods(stage.start_date, stage.end_date,
                                stage.periodicity, stage.school_days_only)
    except (TypeError, ValueError):
        return 0
    calendar = offdays.calendar_for(db, stage.campaign)
    periods = [period for period in periods if
               calendar.period_kind(period.start, period.end,
                                    bool(stage.school_days_only)) is None]
    return len(periods) * len(answering.answering_emails(db, stage))
