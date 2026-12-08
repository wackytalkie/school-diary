"""Round 13: one life cycle for a questionnaire (app/lifecycle13.py) — status from launch + dates, never answers."""
from __future__ import annotations

from datetime import date

from app import campaigns as C
from app import lifecycle13 as L
from tests.helpers5 import account, campaign

T = "teach13@school.demo.edu"


def _world(db, status="draft", setup="draft", resp=(T,), questions=None,
           start=date(2026, 12, 7), end=date(2026, 12, 18), key="q1"):
    questions = [{"key": key}] if questions is None else questions
    if not db.query(__import__("app.db", fromlist=["User"]).User).filter_by(email=T).first():
        account(db, T, "Teacher Thirteen")
    project, (stage,) = campaign(db, "Projet 13", date(2026, 12, 7), [
        {"start": start, "end": end, "per": "daily", "resp": list(resp), "questions": list(questions)}],
        status=status)
    stage.setup_state = setup
    db.commit()
    return project, stage


def test_status_comes_from_launch_and_dates_only(db):
    project, stage = _world(db, status="running", setup="draft")
    assert L.status(stage, date(2026, 12, 9)) == L.DRAFT
    stage.setup_state = "ready"
    assert L.status(stage, date(2026, 12, 1)) == L.SCHEDULED
    assert L.status(stage, date(2026, 12, 9)) == L.ACTIVE
    assert L.status(stage, date(2026, 12, 19)) == L.FINISHED
    project.status = C.CANCELLED
    assert L.status(stage, date(2026, 12, 9)) == L.FINISHED
    project.status = C.RUNNING
    from datetime import datetime
    stage.archived_at = datetime(2026, 12, 10)
    assert L.status(stage, date(2026, 12, 9)) == L.ARCHIVED


def test_launch_problems_name_what_is_missing(db):
    _project, stage = _world(db, resp=(), questions=())
    assert L.launch_problems(db, stage) == [L.NO_QUESTIONS, L.NO_RESPONDENTS]


def test_a_dateless_questionnaire_cannot_be_launched(db):
    _project, stage = _world(db, end=None)
    assert L.launch_problems(db, stage) == [L.NO_EXPECTED]


def test_launch_launches_the_questionnaire_and_its_draft_project(db):
    project, stage = _world(db)
    assert L.launch(db, stage, date(2026, 12, 9)) == []
    assert stage.setup_state == "ready" and project.status == C.RUNNING
    other_project, other = _world(db, start=date(2026, 12, 14), key="q2")
    assert L.launch(db, other, date(2026, 12, 9)) == []
    assert other_project.status == C.SCHEDULED


def test_launch_refuses_and_changes_nothing_when_not_ready(db):
    project, stage = _world(db, resp=())
    assert L.launch(db, stage, date(2026, 12, 9)) == [L.NO_RESPONDENTS]
    assert stage.setup_state == "draft" and project.status == C.DRAFT
