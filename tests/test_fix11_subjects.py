"""Fix 11: project-local teacher subjects in the Round-9 Members UI.

Each regression states the old-code failure it guards.  The route requests exercise the
real FastAPI/Jinja application; no template is rendered in isolation.
"""
from __future__ import annotations

from urllib.parse import quote

from datetime import date, datetime

import pytest
from sqlalchemy import select

from app import access, lists, projects
from app.db import (ProjectMember, ScheduleVersion, Stage, StageRespondent,
                    Student)
from tests.conftest import ADMIN, csrf
from tests.helpers_user5 import client_for

TEACHER = "subject.teacher@school.demo.edu"
PROJECT_ADMIN = "project.admin@school.demo.edu"
PLAIN_MEMBER = "plain.member@school.demo.edu"
OTHER_ADMIN = "other.admin@school.demo.edu"


def _project(db, name: str):
    student = Student(name=f"{name} Learner", class_label="5e")
    db.add(student)
    db.flush()
    return projects.create_project(
        db,
        names={"en": name, "fr": name, "lt": name},
        student_id=student.id,
        by_email=ADMIN,
        start_date=date(2027, 1, 11),
        end_date=date(2027, 3, 26),
    )


@pytest.fixture
def subject_world(db):
    first, second, replacement, hidden = lists.items(
        db, lists.SUBJECT, include_hidden=False)[:4]
    hidden.hidden = True
    project = _project(db, "Subject project")
    other = _project(db, "Other project")
    teacher = access.add_member(db, project.id, TEACHER, "teacher", ADMIN)
    access.add_member(db, other.id, TEACHER, "teacher", ADMIN)
    access.add_member(db, project.id, PROJECT_ADMIN, "reader", ADMIN, is_admin=True)
    access.add_member(db, project.id, PLAIN_MEMBER, "teacher", ADMIN)
    access.add_member(db, other.id, OTHER_ADMIN, "teacher", ADMIN, is_admin=True)
    access.set_teacher_subjects(db, project.id, teacher.email, [first.id], ADMIN)
    access.set_teacher_subjects(db, other.id, teacher.email, [second.id], ADMIN)
    db.commit()
    return {"project": project, "other": other, "teacher": teacher,
            "first": first, "second": second, "replacement": replacement,
            "hidden": hidden,
            "active_count": len(lists.items(db, lists.SUBJECT, include_hidden=False))}


def _post_subjects(client, project_id: int, email: str, subject_ids: list[int]):
    return client.post(
        f"/admin/projects/{project_id}/members/{email}/subjects",
        data={"csrf_token": csrf(client),
              "subject_ids": [str(subject_id) for subject_id in subject_ids]},
        follow_redirects=False,
    )


def test_members_render_subject_chips_link_and_no_js_open_form(admin, subject_world):
    """Old code failed: it rendered comma-separated text, with no Subjects link/form."""
    admin.cookies.set("lang", "en")
    project = subject_world["project"]
    teacher = subject_world["teacher"]
    first = subject_world["first"]

    page = admin.get(f"/admin/projects/{project.id}/members")
    assert page.status_code == 200
    assert f'<span class="chip">{first.labels["en"]}</span>' in page.text
    assert f'href="?subjects={quote(teacher.email)}"' in page.text
    assert ">✎ Subjects<" in page.text
    assert "Roles, subjects, and permissions apply only to this project." in page.text

    opened = admin.get(f"/admin/projects/{project.id}/members?subjects={teacher.email}")
    assert opened.status_code == 200
    assert (f'action="/admin/projects/{project.id}/members/{teacher.email}/subjects"'
            in opened.text)
    assert f'name="subject_ids" value="{first.id}" checked' in opened.text
    assert opened.text.count('name="subject_ids"') == subject_world["active_count"]
    assert subject_world["hidden"].labels["en"] not in opened.text
    assert 'type="submit">Save</button>' in opened.text
    assert f'href="/admin/projects/{project.id}/members">Cancel</a>' in opened.text


def test_saving_subjects_changes_only_the_selected_project(
        new_client, login, db, subject_world):
    """Old code failed at the UI boundary: Round 9 offered no form that could submit this save."""
    project, other = subject_world["project"], subject_world["other"]
    teacher, first, second, replacement = (
        subject_world["teacher"], subject_world["first"], subject_world["second"],
        subject_world["replacement"])
    project_admin = client_for(new_client, login, PROJECT_ADMIN)

    form = project_admin.get(f"/admin/projects/{project.id}/members?subjects={teacher.email}")
    assert (f'action="/admin/projects/{project.id}/members/{teacher.email}/subjects"'
            in form.text)

    saved = _post_subjects(project_admin, project.id, teacher.email, [replacement.id])
    assert saved.status_code == 303
    assert saved.headers["location"] == f"/admin/projects/{project.id}/members"
    db.expire_all()
    assert [row.id for row in access.teacher_subjects(db, project.id, teacher.email)] == [replacement.id]
    assert [row.id for row in access.teacher_subjects(db, other.id, teacher.email)] == [second.id]
    assert len({first.id, second.id, replacement.id}) == 3


@pytest.mark.parametrize("email", [PLAIN_MEMBER, OTHER_ADMIN])
def test_non_admin_and_other_project_admin_cannot_save_subjects(
        new_client, login, db, subject_world, email):
    """Old code failed: the protected save route existed, but its admin-only form did not."""
    project, teacher, replacement = (subject_world["project"], subject_world["teacher"],
                                     subject_world["replacement"])
    owner = client_for(new_client, login, ADMIN)
    form = owner.get(f"/admin/projects/{project.id}/members?subjects={teacher.email}")
    assert (f'action="/admin/projects/{project.id}/members/{teacher.email}/subjects"'
            in form.text)
    client = client_for(new_client, login, email)
    denied = _post_subjects(client, project.id, teacher.email, [replacement.id])
    assert denied.status_code in (403, 404)
    db.expire_all()
    assert [row.id for row in access.teacher_subjects(db, project.id, teacher.email)] == [
        subject_world["first"].id]


def test_archived_project_has_no_subject_edit_link(admin, db, subject_world):
    """Old code failed: it had no live edit link; the new link must not leak into archives."""
    project, teacher = subject_world["project"], subject_world["teacher"]
    live = admin.get(f"/admin/projects/{project.id}/members")
    assert f"?subjects={quote(teacher.email)}" in live.text
    project.status = "finished"
    project.archived_at = datetime(2026, 12, 3, 12, 0)
    db.commit()

    page = admin.get(f"/admin/projects/{project.id}/members")
    assert page.status_code == 200
    assert subject_world["first"].labels["fr"] in page.text
    assert f"?subjects={quote(teacher.email)}" not in page.text
    assert f"/members/{teacher.email}/subjects" not in page.text


def test_assigning_subject_makes_teacher_schedule_editable_and_savable(
        admin, db, subject_world):
    """Old code failed: no Members UI could unblock the disabled no-subject schedule row."""
    admin.cookies.set("lang", "en")
    project, teacher, subject = (subject_world["project"], subject_world["teacher"],
                                 subject_world["first"])
    access.set_teacher_subjects(db, project.id, teacher.email, [], ADMIN)
    stage = Stage(
        campaign_id=project.id,
        position=1,
        name={"en": "Lesson check-in", "fr": "Lesson check-in", "lt": "Lesson check-in"},
        start_date=date(2027, 1, 11),
        end_date=date(2027, 3, 26),
        periodicity="custom",
        setup_state="draft",
    )
    db.add(stage)
    db.flush()
    db.add(StageRespondent(stage_id=stage.id, email=teacher.email,
                           added_at=datetime(2026, 12, 3, 12, 0)))
    db.commit()

    blocked = admin.get(f"/admin/stages/{stage.id}?section=schedule")
    assert blocked.status_code == 200
    assert "A schedule cannot be set until this teacher has at least one subject." in blocked.text
    assert (f'href="/admin/projects/{project.id}/members?subjects={quote(teacher.email)}"'
            in blocked.text)

    assigned = _post_subjects(admin, project.id, teacher.email, [subject.id])
    assert assigned.status_code == 303
    editable = admin.get(f"/admin/stages/{stage.id}?section=schedule")
    assert editable.status_code == 200
    assert subject.labels["en"] in editable.text
    assert "A schedule cannot be set until this teacher has at least one subject." not in editable.text

    saved = admin.post(
        f"/admin/stages/{stage.id}/manual",
        data={
            "csrf_token": csrf(admin), "section": "schedule",
            "start_date": "2027-01-11", "end_date": "2027-03-26",
            "reminder_time": "16:00", "school_breaks": "exclude",
            "late_days": "3", "max_reminders": "2", "reminders_on": "1",
            "schedule_count": "1", "schedule_0_active": "1",
            "schedule_0_email": teacher.email, "schedule_0_subject_id": str(subject.id),
            "schedule_0_weekdays": ["0", "2"],
            "schedule_0_effective_from": "2027-01-11",
            "schedule_0_time_mode": "morning", "schedule_0_exact_time": "",
            "schedule_0_reminder_delay": "1",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    db.expire_all()
    version = db.scalar(select(ScheduleVersion).where(
        ScheduleVersion.stage_id == stage.id,
        ScheduleVersion.email == teacher.email,
        ScheduleVersion.subject_id == subject.id,
    ))
    assert version is not None
    assert version.weekdays == [0, 2]
