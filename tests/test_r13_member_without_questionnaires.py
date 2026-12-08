"""Round 13: a project member with nothing open yet is told that questionnaires will come (not "no project")."""
from __future__ import annotations

from datetime import date

from app.db import ProjectMember
from tests.helpers5 import account, campaign
from tests.helpers_user6 import login_as

SANDRA = "sandra13@school.demo.edu"


def test_member_of_a_project_with_no_questionnaire_for_them(app, db, new_client):
    account(db, SANDRA, "Sandra Test", role="teacher", lang="en")
    client = login_as(new_client(), db, SANDRA)
    client.cookies.set("lang", "en")
    page = client.get("/projects").text
    assert "You are not participating in any project yet." in page              # not a member anywhere
    project, _stages = campaign(db, "Projet test", date(2026, 12, 7), [], status="draft")
    db.add(ProjectMember(project_id=project.id, email=SANDRA, role="teacher"))
    db.commit()
    page = client.get("/projects").text
    assert "You have no questionnaires available right now." in page
    assert "you will receive an e-mail" in page and "not participating" not in page
