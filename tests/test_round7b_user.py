"""Round-7b participant, reader, account, and shared-header screens."""
from datetime import date, datetime

import pytest
from baltcore_auth import Account
from sqlalchemy import select

from app import access
from app.db import Campaign, ListItem, ProjectMember, Stage, StageRespondent, Student
from tests.conftest import csrf
from tests.helpers5 import account
from tests.helpers_user5 import client_for
from tests.helpers_round9 import only_round9_scripts

PERSON = "person@example.test"
OTHER = "other@example.test"
OWNER = "owner@example.test"


@pytest.fixture
def project_world(app, db):
    app.state.clock = lambda: datetime(2027, 1, 14, 9, 0)
    account(db, PERSON, "Alex Member")
    account(db, OTHER, "Other Reader", role="reader")
    account(db, OWNER, "Owner")
    from app.migrate7b import set_owner_email
    set_owner_email(db, OWNER)
    maths = ListItem(kind="subject", labels={"fr": "Mathématiques", "lt": "Matematika", "en": "Mathematics"}, position=1)
    db.add(maths)
    students = [Student(name="Lina Petraitė", class_label="5e"), Student(name="Tomas Kazlas", class_label="6e")]
    db.add_all(students); db.flush()
    projects = []
    for i, (name, student, role) in enumerate((("Atelier théâtre", students[0], "teacher"),
                                                ("Lecture à la maison", students[1], "parent")), start=1):
        project = Campaign(name={"fr": name, "lt": name, "en": name}, start_date=date(2027, 1, 1),
                           status="running", final_thanks={}, student_id=student.id)
        db.add(project); db.flush()
        stage = Stage(campaign_id=project.id, position=1, name={"fr": f"Questionnaire {i}"},
                      start_date=date(2027, 1, 11), end_date=date(2027, 1, 17), periodicity="weekly",
                      due_weekday=3,          # R12: due on the clock's Thursday 14.01 → "to fill"
                      instruction={}, thanks={})
        db.add(stage); db.flush()
        db.add_all([ProjectMember(project_id=project.id, email=PERSON, role=role,
                                  read_access=(role == "parent")),
                    ProjectMember(project_id=project.id, email=OTHER, role="reader")])
        db.add(StageRespondent(stage_id=stage.id, email=PERSON))
        projects.append((project, stage))
    db.flush()
    access.set_teacher_subjects(db, projects[0][0].id, PERSON, [maths.id], OWNER)
    db.commit()
    return {"projects": projects, "maths": maths}


def test_projects_screen_cards_switcher_empty_state_and_mobile_hooks(project_world, new_client, login, db):
    client = client_for(new_client, login, PERSON)
    response = client.get("/projects")
    assert response.status_code == 200
    assert all(text in response.text for text in ("Mes projets", "Atelier théâtre", "Lecture à la maison",
                                                   "Lina P. · 5e", "Tomas K. · 6e", "2 à remplir"))
    assert "<details class=\"project-switcher\"" in response.text and only_round9_scripts(response.text)
    assert all(f'href="/fill?project={project.id}"' in response.text
               for project, _stage in project_world["projects"])
    assert 'href="/reader?project=' not in response.text  # respondent destination wins over read access
    assert 'href="/admin/projects/new"' not in response.text

    owner = client_for(new_client, login, OWNER)
    assert 'href="/admin/projects/new"' in owner.get("/projects").text

    db.query(ProjectMember).filter(ProjectMember.email == PERSON).delete()
    db.commit()
    empty = client.get("/projects")
    assert empty.status_code == 200 and "Vous ne participez à aucun projet pour l’instant" in empty.text
    css = open("app/static/r5-user.css", encoding="utf-8").read()
    assert "grid-template-columns: minmax(0, 1fr)" in css and ".projects7-grid" in css


def test_fill_is_grouped_across_projects_and_wrong_project_is_forbidden(project_world, new_client, login, db):
    client = client_for(new_client, login, PERSON)
    response = client.get("/fill")
    assert response.status_code == 200
    assert "ATELIER THÉÂTRE" in response.text.upper()
    assert "LECTURE À LA MAISON" in response.text.upper()
    assert "ATELIER THÉÂTRE · LINA P. · 5E · ENSEIGNANT(E)" not in response.text.upper()
    own = project_world["projects"][0][0]
    filtered = client.get(f"/fill?project={own.id}")
    assert [group["name"] for group in filtered.context["groups"]] == ["Atelier théâtre"]
    stranger = Campaign(name={"fr": "Secret"}, start_date=date(2027, 1, 1), status="running", final_thanks={})
    db.add(stranger); db.commit()
    assert client.get(f"/fill?project={stranger.id}").status_code == 403


def test_reader_pages_are_scoped_and_cross_project_access_is_403(project_world, new_client, login, db):
    reader = client_for(new_client, login, OTHER)
    project = project_world["projects"][0][0]
    assert reader.get("/reader/entries").headers["location"] == "/projects"
    assert reader.get("/reader/calendar").headers["location"] == "/projects"
    assert reader.get("/reader/charts").headers["location"] == "/projects"
    response = reader.get(f"/reader/entries?project={project.id}")
    assert response.status_code == 200
    assert 'name="project" value=' in response.text
    assert 'id="r-c"' not in response.text
    assert all(label in response.text for label in ("Réponses", "Remplissage", "Tendances"))
    secret = Campaign(name={"fr": "Secret"}, start_date=date(2027, 1, 1), status="running", final_thanks={})
    db.add(secret); db.flush()
    db.add(ProjectMember(project_id=secret.id, email=PERSON, role="reader")); db.commit()
    assert reader.get(f"/reader/entries?project={secret.id}").status_code == 403


def test_project_parent_has_cross_project_entry_history(project_world, new_client, login):
    client = client_for(new_client, login, PERSON)
    response = client.get("/entries")
    assert response.status_code == 200
    assert 'name="project"' not in response.text


def test_account_lists_subjects_per_project_and_owner_can_set_backup_password(project_world, new_client, login, db):
    member = client_for(new_client, login, PERSON)
    account_page = member.get("/auth/account")
    assert account_page.status_code == 200 and "Atelier théâtre" in account_page.text
    assert "Mathématiques" in account_page.text and "Matière par défaut" not in account_page.text

    owner = client_for(new_client, login, OWNER)
    page = owner.get("/auth/account")
    assert "Définissez un mot de passe de secours" in page.text
    assert 'id="backup-password"' in page.text
    response = owner.post("/account/backup-password", data={
        "csrf_token": csrf(owner), "password": "Correct-Horse-72", "confirm": "Correct-Horse-72"})
    assert response.status_code == 303 and response.headers["location"] == "/auth/account?backup=saved"
    db.expire_all()
    saved = db.scalar(select(Account).where(Account.email == OWNER))
    assert saved.password_hash and owner.get("/projects").status_code == 200
