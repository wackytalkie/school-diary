"""Focused regressions for leaks found by the route-isolation probe (tests/test_round7c_core_isolation.py).

World: project A (managed by ``admin.a``) and project B (student "Bérénice Secretname", teacher ``teacher.b``),
plus the never-migrated legacy journal project the app creates at start-up ("legacy mode")."""
from datetime import date

import pytest
from baltcore_auth import Account
from sqlalchemy import select

from app import access, campaigns as C, lists
from app.db import AccountSubject, Campaign, ProjectMember, Question, Student
from tests.conftest import ADMIN, csrf
from tests.helpers5 import account
from tests.helpers_user5 import client_for

ADMIN_A = "admin.a@school.demo.edu"
TEACHER_B = "teacher.b@school.demo.edu"
SECRET = "Secretname"


@pytest.fixture
def world(db):
    account(db, ADMIN_A, "Admin A")
    account(db, TEACHER_B, "Teacher B")
    student_a = Student(name="Alice Visible", class_label="5e")
    student_b = Student(name=f"Bérénice {SECRET}", class_label="6e")
    db.add_all([student_a, student_b]); db.flush()
    project_a = Campaign(name={"fr": "Projet A"}, start_date=date(2027, 1, 1), status="draft",
                         final_thanks={}, student_id=student_a.id)
    project_b = Campaign(name={"fr": "Projet B"}, start_date=date(2027, 1, 1), status="draft",
                         final_thanks={}, student_id=student_b.id)
    db.add_all([project_a, project_b]); db.flush()
    db.add_all([ProjectMember(project_id=project_a.id, email=ADMIN_A, role="teacher", is_admin=True),
                ProjectMember(project_id=project_b.id, email=TEACHER_B, role="teacher")])
    db.commit()
    legacy = C.legacy_stage(db)
    assert legacy is not None and access.is_unmigrated_legacy(db, legacy.campaign_id)   # legacy mode
    return {"a": project_a, "b": project_b, "student_b": student_b, "legacy": legacy}


def test_student_save_checks_access_before_validation(world, new_client, login, db):
    """POST /admin/students/{id}: a refused (422) form must not render another project's student card."""
    client = client_for(new_client, login, ADMIN_A)
    student_b = world["student_b"]
    assert client.get(f"/admin/students/{student_b.id}").status_code == 403         # the GET was already gated
    response = client.post(f"/admin/students/{student_b.id}", data={"csrf_token": csrf(client)})
    assert response.status_code == 403 and SECRET not in response.text
    response = client.post(f"/admin/students/{student_b.id}", data={
        "csrf_token": csrf(client), "first_name": "X", "last_name": "Y", "class_label": "1"})
    assert response.status_code == 403
    db.expire_all()
    assert db.get(Student, student_b.id).name == f"Bérénice {SECRET}"


def test_teacher_subjects_by_email_are_scoped_like_account_ids(world, new_client, login, db):
    """POST /admin/teachers/{email}/subjects: A's admin cannot edit the subjects of B's teacher."""
    subject = lists.items(db, "subject")[0]
    client = client_for(new_client, login, ADMIN_A)
    response = client.post(f"/admin/teachers/{TEACHER_B}/subjects",
                           data={"csrf_token": csrf(client), "subject_ids": [str(subject.id)]})
    assert response.status_code == 403
    assert db.scalars(select(AccountSubject).where(AccountSubject.email == TEACHER_B)).all() == []
    owner = client_for(new_client, login, ADMIN)
    response = owner.post(f"/admin/teachers/{TEACHER_B}/subjects",
                          data={"csrf_token": csrf(owner), "subject_ids": [str(subject.id)]})
    assert response.status_code == 303                                               # the owner still can


def test_project_admin_cannot_invite_accounts_or_write_legacy_questions(world, new_client, login, db):
    """Legacy mode: A's admin passed require_admin on the global invite and the legacy questionnaire."""
    client = client_for(new_client, login, ADMIN_A)
    response = client.post("/admin/teachers/invite", data={
        "csrf_token": csrf(client), "list": "invited.by.a@school.demo.edu", "lang": "fr"})
    assert response.status_code == 403
    assert db.scalar(select(Account).where(Account.email == "invited.by.a@school.demo.edu")) is None
    before = len(db.scalars(select(Question).where(Question.stage_id == world["legacy"].id)).all())
    response = client.post("/admin/questions", data={
        "csrf_token": csrf(client), "type": "yesno", "label_fr": "Injected", "label_lt": "", "label_en": ""})
    assert response.status_code == 403
    assert client.get("/admin/questions/preview/frame").status_code == 403
    db.expire_all()
    assert len(db.scalars(select(Question).where(Question.stage_id == world["legacy"].id)).all()) == before
    owner = client_for(new_client, login, ADMIN)
    assert owner.post("/admin/questions", data={
        "csrf_token": csrf(owner), "type": "yesno", "label_fr": "Owner", "label_lt": "",
        "label_en": ""}).status_code == 303


def test_legacy_account_pages_are_owner_only(world, new_client, login, db):
    """Legacy mode: /admin/teachers lists every account of the instance, so only the owner may open or act on it."""
    client = client_for(new_client, login, ADMIN_A)
    assert client.get("/admin/teachers").status_code == 403
    assert "teacher.b" not in client.get("/admin/teachers").text
    a_member = db.scalar(select(Account).where(Account.email == ADMIN_A))
    assert client.get(f"/admin/teachers/{a_member.id}/role").status_code == 403   # even an account of A
    owner = client_for(new_client, login, ADMIN)
    assert owner.get("/admin/teachers").status_code == 303          # the owner passes the guard (→ /admin/users)


def test_project_admin_sees_own_people_on_members_and_no_global_account_links(world, new_client, login, db):
    """A project admin manages the people of his projects on the project's Members page; the global account
    list (/admin/teachers) and global settings are not offered to him in the navigation."""
    client = client_for(new_client, login, ADMIN_A)
    members = client.get(f"/admin/projects/{world['a'].id}/members")
    assert members.status_code == 200 and "admin.a@school.demo.edu" in members.text
    assert client.get(f"/admin/projects/{world['b'].id}/members").status_code == 403
    for url in ("/admin/projects", f"/admin/projects/{world['a'].id}", "/admin/students"):
        page = client.get(url).text
        assert 'href="/admin/teachers"' not in page and 'href="/admin/settings"' not in page, url
