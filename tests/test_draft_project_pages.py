"""A project left half set up (dates or not, questionnaire only started in the wizard or manual editor, members or
not) must open on every page without a server error (prod 500: KeyError 'stages' in the completion timeline)."""
from __future__ import annotations

from datetime import date

import pytest

from app import access
from app.db import Campaign, Student
from tests.conftest import ADMIN, csrf

PAGES = ("", "/members", "/absences", "/settings", "/fill", "/charts", "/questionnaire-structure",
         "/questionnaires/new")
OTHER = ("/admin?project={id}", "/reader/calendar?project={id}", "/reader/charts?project={id}",
         "/reader/entries?project={id}", "/admin/projects", "/projects")


@pytest.mark.parametrize("dated", [True, False])
@pytest.mark.parametrize("mode", ["guided", "manual", None])
@pytest.mark.parametrize("with_member", [True, False])
def test_half_set_up_project_opens_everywhere(app, db, new_client, login, dated, mode, with_member):
    client = new_client()
    assert login(client, ADMIN, name="Owner").status_code == 303
    client.cookies.set("lang", "en")
    student = Student(name="Draft Learner", class_label="5e")
    db.add(student)
    db.flush()
    project = Campaign(name={"en": "Test", "fr": "Test", "lt": "Test"}, status="draft", final_thanks={},
                       public_holidays="lt", student_id=student.id,
                       start_date=date(2027, 1, 4) if dated else None,
                       end_date=date(2027, 3, 26) if dated else None)
    db.add(project)
    db.flush()
    if with_member:
        access.add_member(db, project.id, "teacher.draft@school.demo.edu", "teacher", ADMIN)
    db.commit()
    if mode:
        started = client.post(f"/admin/projects/{project.id}/questionnaires/new",
                              data={"csrf_token": csrf(client), "mode": mode})
        assert started.status_code == 303
    failures = []
    for path in [f"/admin/projects/{project.id}{p}" for p in PAGES] + [p.format(id=project.id) for p in OTHER]:
        response = client.get(path)
        if response.status_code >= 500:
            failures.append((path, response.status_code))
    assert not failures, failures
