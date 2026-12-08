"""Regressions for the final Round-9 review findings (fix7b)."""
from __future__ import annotations

import re
from datetime import date, datetime

from app import hierarchy as H
from app.db import (Campaign, Entry, ProjectMember, Question, Stage, StageRespondent,
                    Student)
from tests.conftest import ADMIN
from tests.helpers5 import account


def _labels(value: str) -> dict[str, str]:
    return {"fr": value, "lt": value, "en": value}


def _project(db, name: str, *, status: str = "draft", start: date | None = date(2026, 11, 30)):
    student = Student(name=f"{name} Learner", class_label="5e")
    db.add(student)
    db.flush()
    project = Campaign(name=_labels(name), start_date=start, status=status,
                       final_thanks={}, public_holidays="lt", student_id=student.id)
    db.add(project)
    db.flush()
    return project


def _stage(db, project, *, periodicity: str = "daily", position: int = 1) -> Stage:
    stage = Stage(campaign_id=project.id, position=position, name=_labels(f"Check-in {position}"),
                  start_date=date(2026, 11, 30), end_date=date(2026, 12, 31),
                  periodicity=periodicity, school_days_only=True, reminders_on=False,
                  instruction={}, thanks={})
    db.add(stage)
    db.flush()
    return stage


def _question(db, stage, key: str) -> None:
    db.add(Question(key=key, type="yesno", required=True, position=1, hidden=False,
                    labels=_labels("Ready?"), roles=["student", "teacher", "parent"],
                    stage_id=stage.id))


def _owner(new_client, login):
    client = new_client()
    assert login(client, ADMIN, name="Demo Owner").status_code == 303
    client.cookies.set("lang", "en")
    return client


def test_running_project_without_questionnaires_renders_and_is_not_marked_ready(
        db, new_client, login):
    """Old template indexed stage_models[0] and crashed with 500; the badge was hard-coded."""
    project = _project(db, "Empty running", status="running")
    db.commit()
    page = _owner(new_client, login).get(f"/admin/projects/{project.id}")
    assert page.status_code == 200
    # Round 10: the Questionnaires card always opens the questionnaire list (its empty state offers Create).
    assert (f'id="questionnaires" href="/admin/projects/{project.id}/questionnaires"'
            in page.text) and "<strong>None yet</strong>" in page.text
    assert '<span class="badge ok">Ready</span>' not in page.text


def test_ready_running_project_keeps_ready_badge_and_questionnaire_link(
        db, new_client, login):
    project = _project(db, "Ready running", status="running")
    stage = _stage(db, project)
    account(db, "teacher.fix7b@example.org", name="Demo Teacher", role="teacher", lang="en")
    db.add_all([ProjectMember(project_id=project.id, email="teacher.fix7b@example.org",
                              role="teacher", is_admin=False, read_access=False),
                StageRespondent(stage_id=stage.id, email="teacher.fix7b@example.org")])
    db.commit()
    page = _owner(new_client, login).get(f"/admin/projects/{project.id}")
    assert page.status_code == 200
    assert f'id="questionnaires" href="/admin/projects/{project.id}/questionnaires"' in page.text   # Round 10: list
    assert '<span class="badge ok">Ready</span>' in page.text


def test_student_week_strip_ignores_another_projects_week(app, db, new_client, login):
    """The week strip came from fill.home of whichever project held the daily stage."""
    app.state.clock = lambda: datetime(2026, 12, 4, 10, 0)
    email = "student.fix7b@example.org"
    user = account(db, email, name="Demo Student", role="student", lang="en")
    first = _project(db, "First project", status="running")
    first_stage = _stage(db, first, periodicity="daily")
    _question(db, first_stage, "fix7b_first")
    second = _project(db, "Second project", status="running")
    second_stage = _stage(db, second, periodicity="weekly")
    _question(db, second_stage, "fix7b_second")
    for project, stage in ((first, first_stage), (second, second_stage)):
        db.add_all([ProjectMember(project_id=project.id, email=email, role="student",
                                  is_admin=False, read_access=False),
                    StageRespondent(stage_id=stage.id, email=email)])
    stamp = datetime(2026, 11, 30, 15, 0)
    db.add(Entry(user_id=user.id, stage_id=first_stage.id, period_key="2026-11-30",
                 observed_on=date(2026, 11, 30), author_role="student",
                 answers={"fix7b_first": True}, created_at=stamp, updated_at=stamp))
    db.commit()
    client = new_client()
    assert login(client, email, name="Demo Student").status_code == 303
    client.cookies.set("lang", "en")

    own = client.get(f"/fill?project={first.id}")
    assert own.status_code == 200
    assert re.search(r'<div class="r9-week"><span class="done"', own.text)

    other = client.get(f"/fill?project={second.id}")
    assert other.status_code == 200
    assert '<div class="r9-week">' in other.text
    assert not re.search(r'<div class="r9-week"><span class="done"', other.text)


def test_custom_dates_hidden_attribute_wins_and_apply_stays_visible(db, new_client, login):
    """`.a9-custom-dates{display:grid}` overrode [hidden] and hid Apply inside it."""
    project = _project(db, "Submissions", status="running")
    _stage(db, project)
    db.commit()
    page = _owner(new_client, login).get(f"/admin?project={project.id}&range=last30")
    assert page.status_code == 200
    block = re.search(r'<div class="a9-custom-dates"[^>]*>(.*?)</div>', page.text, re.S)
    assert block is not None and "type=\"submit\"" not in block.group(1)
    assert '<div class="a9-filter-actions"><button class="btn primary" type="submit">Apply' in page.text
    css = (app_static("admin9.css"))
    assert ".a9-custom-dates[hidden]{display:none}" in css


def app_static(name: str) -> str:
    from pathlib import Path
    return (Path(__file__).resolve().parents[1] / "app" / "static" / name).read_text()


def test_library_category_rows_have_edit_link(db, new_client, login):
    project = _project(db, "Library")
    category = H.create_category(db, project.id, labels=_labels("Learning"), code="A")
    H.create_group(db, category, labels=_labels("Focus"), code="A.1")
    db.commit()
    page = _owner(new_client, login).get(
        f"/admin/projects/{project.id}/questionnaire-structure?show=all")
    assert page.status_code == 200
    summary = re.search(r'<details class="q9-library-section"[^>]*><summary>(.*?)</summary>',
                        page.text, re.S)
    assert summary is not None
    assert (f'href="/admin/projects/{project.id}/questionnaire-structure/category/{category.id}"'
            in summary.group(1))
    edit = _owner(new_client, login).get(
        f"/admin/projects/{project.id}/questionnaire-structure/category/{category.id}")
    assert edit.status_code == 200
