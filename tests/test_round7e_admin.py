"""QA-round-2 regressions for the owner and project-admin surfaces."""
from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select

from app import access
from app.db import ProjectMember, Stage, StageRespondent, Student
from tests.admin5_fixtures import SAM, post, world  # noqa: F401
from tests.helpers5 import account


@pytest.fixture
def project_world(db, world):
    student = db.scalar(select(Student).order_by(Student.id))
    world["c"].student_id = student.id
    member = access.membership(db, world["c"].id, SAM)
    if member is None:
        db.add(ProjectMember(project_id=world["c"].id, email=SAM,
                             role="teacher", is_admin=True))
    else:
        member.role, member.is_admin = "teacher", True
    db.commit()
    return {**world, "student": student}


def test_open_ended_questionnaire_overview_never_formats_none(admin, db, project_world):
    project_world["s2"].end_date = None
    db.commit()

    page = admin.get(f"/admin/projects/{project_world['c'].id}")

    assert page.status_code == 200
    assert "sans date de fin" in page.text


def test_stage_picker_and_post_are_limited_to_project_members(admin, db, project_world):
    outsider = "nadia@school.demo.edu"
    account(db, outsider, "Nadia Petit")
    db.commit()

    page = admin.get(f"/admin/projects/{project_world['c'].id}/stages/new")
    assert page.status_code == 200
    assert outsider not in page.text
    assert 'type="date" id="start-date" name="start_date"' in page.text

    rejected = post(admin, f"/admin/projects/{project_world['c'].id}/stages", {
        "name_fr": "Intrus", "start_date": "2027-02-01", "end_date": "2027-02-05",
        "periodicity": "once", "respondents": outsider,
    })
    assert rejected.status_code == 422


def test_new_questionnaire_route_allows_an_explicit_overlapping_start(admin, db, project_world):
    project = project_world["c"]
    response = post(admin, f"/admin/projects/{project.id}/stages", {
        "name_fr": "Questionnaire chevauchant",
        "name_lt": "", "name_en": "",
        "instruction_fr": "", "instruction_lt": "", "instruction_en": "",
        "thanks_fr": "", "thanks_lt": "", "thanks_en": "",
        "start_date": "2027-01-20", "end_date": "2027-02-05",
        "periodicity": "weekly", "school_days_only": "1",
        "reminders_on": "1", "late_days": "3", "max_reminders": "2",
        "respondents": [SAM],
    })
    assert response.status_code == 303
    made = db.scalar(select(Stage).where(
        Stage.campaign_id == project.id,
        Stage.name["fr"].as_string() == "Questionnaire chevauchant"))
    assert made is not None and made.start_date == date(2027, 1, 20)
    assert made.start_date <= project_world["s2"].end_date


def test_role_change_has_non_mutating_continue_step_and_affected_list(admin, db, project_world):
    cid = project_world["c"].id
    before = db.scalar(select(StageRespondent).where(
        StageRespondent.stage_id == project_world["s2"].id,
        StageRespondent.email == SAM))
    assert before is not None

    first = post(admin, f"/admin/projects/{cid}/members/{SAM}/role", {"role": "parent"})
    assert first.status_code == 200
    assert "Confirmer le changement de rôle" in first.text
    assert "Questionnaires affectés" in first.text
    assert access.membership(db, cid, SAM).role == "teacher"

    applied = post(admin, f"/admin/projects/{cid}/members/{SAM}/role", {
        "role": "parent", "phase": "apply",
    })
    assert applied.status_code == 303
    assert access.membership(db, cid, SAM).role == "parent"
    assert db.scalar(select(StageRespondent).where(
        StageRespondent.stage_id == project_world["s2"].id,
        StageRespondent.email == SAM)) is None


def test_new_project_calendar_and_student_required_fields(admin, project_world):
    project = admin.get("/admin/projects/new")
    assert project.status_code == 200
    assert 'id="calendar"' in project.text
    assert 'name="holiday_series"' in project.text
    assert 'name="public_holidays" value="lt"' in project.text

    invalid = post(admin, "/admin/students/new", {
        "first_name": "Camille", "last_name": "", "class_label": "",
    })
    assert invalid.status_code == 422
    assert 'id="student-last"' in invalid.text and 'aria-invalid="true"' in invalid.text
    assert 'placeholder="4ème"' in invalid.text


def test_admin_css_covers_untyped_fields_and_phone_overflow(admin, project_world):
    css = admin.get("/static/r5-common.css").text + admin.get("/static/r5-admin.css").text
    assert 'input:not([type])' in css
    assert ".per-seg" in css and "grid-template-columns: repeat(2" in css
    assert ".schedule-delay" in css and "minmax(0, 1fr)" in css


def test_obsolete_screen_reader_sentences_and_reader_key_are_gone(admin, project_world):
    stage = admin.get(f"/admin/stages/{project_world['s2'].id}")
    assert "Aussi parent" not in stage.text
    assert "Le début est le lendemain" not in stage.text

    members = admin.get(f"/admin/projects/{project_world['c'].id}/members")
    assert "c6a.role_pl_reader" not in members.text

    overview = admin.get(f"/admin/projects/{project_world['c'].id}")
    assert "Chaque étape commence le lendemain" not in overview.text
    assert "Chaque questionnaire commence le lendemain" not in overview.text
    assert "questionnaires peuvent se chevaucher" not in overview.text
    assert 'class="a9-summary-grid"' in overview.text
