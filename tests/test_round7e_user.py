"""Round-7e QA2 regressions for participant, reader, shared-header, and privacy screens."""
from datetime import date
import re

import pytest
from sqlalchemy import select

from app.db import ProjectMember, Stage, StageRespondent
from app.roles import set_prefs
from tests.helpers5 import account, entry
from tests.helpers_user5 import client_for
from tests.test_round7_user import (ADMIN, PARENT, READER, STUDENT, TEACHER,
                                    custom_world)
from tests.test_round7b_user import OTHER, OWNER, PERSON, project_world


NO_PROJECT = "nadia.no-project@example.test"


def test_no_project_user_is_sent_to_projects_without_student_header(new_client, login, db):
    account(db, NO_PROJECT, "Nadia Petit")
    client = client_for(new_client, login, NO_PROJECT)

    response = client.get("/entries")
    assert response.status_code == 200 and response.context["rows"] == []
    assert "Nadia Petit" not in response.text
    response = client.get("/projects")
    assert response.status_code == 200
    assert "Mes projets" in response.text
    assert "Vous ne participez à aucun projet pour l’instant" in response.text
    assert "Quand un administrateur vous ajoutera à un projet" in response.text
    assert "student-chip" not in response.text and "Mes réponses" not in response.text


def test_projects_banner_has_count_link_and_fill_button(project_world, new_client, login):
    client = client_for(new_client, login, PERSON)
    response = client.get("/projects")
    assert response.status_code == 200
    assert 'class="projects7-fill-link" href="/fill">2 à remplir dans 2 projets</a>' in response.text
    assert 'class="btn primary" href="/fill"' in response.text


def test_fill_uses_core_kind_order_and_hides_single_project_group_header(
        custom_world, new_client, login, db):
    project = custom_world["campaign"]
    free = Stage(campaign_id=project.id, position=0, name={"fr": "Journal libre"},
                 start_date=date(2027, 2, 1), end_date=date(2027, 3, 31),
                 periodicity="free", instruction={}, thanks={})
    db.add(free)
    db.flush()
    db.add(StageRespondent(stage_id=free.id, email=TEACHER))
    db.commit()

    client = client_for(new_client, login, TEACHER)
    response = client.get("/fill")
    group = response.context["groups"][0]
    assert group["lessons"] and [card["stage"].periodicity for card in group["cards"]] == ["free"]
    # Scheduled lesson actions remain before non-lesson questionnaires.
    assert response.text.index("Pas de cours aujourd’hui") < response.text.index("Journal libre")


def test_due_lesson_uses_round9_actions_instead_of_legacy_late_pill(custom_world, new_client, login):
    client = client_for(new_client, login, TEACHER)
    response = client.get("/fill")
    assert '<span class="st-pill warn">' not in response.text
    lesson = response.context["groups"][0]["lessons"][0]
    assert lesson["href"].replace("&", "&amp;") in response.text
    assert f'action="/fill/{lesson["stage"].id}/no-lesson"' in response.text

    stage, subject = custom_world["stage"], custom_world["subject"]
    response = client.get(f"/fill/{stage.id}?day=2027-02-24&subject_id={subject.id}")
    assert response.context["day_text"].startswith("mer. 24 févr.")   # fix10 D30 short date family
    assert response.context["subject_label"] == "Français"


def test_student_and_teacher_navigation_matches_participant_catalog(
        custom_world, new_client, login):
    student = client_for(new_client, login, STUDENT)
    response = student.get("/fill")
    assert "Bonjour Alex" in response.text
    assert "Un questionnaire est prêt pour toi aujourd’hui." in response.text
    assert len(response.context["week"]) == 5
    assert "Mes réponses" in response.text

    teacher = client_for(new_client, login, TEACHER)
    response = teacher.get("/entries")
    assert response.status_code == 200 and 'name="project"' not in response.text
    assert 'aria-current="page">Mes réponses</a>' in response.text


def test_parent_help_and_absences_are_project_scoped(custom_world, new_client, login):
    parent = client_for(new_client, login, PARENT)
    fill = parent.get("/fill")
    assert "Une absence aujourd’hui pour Alex ?" in fill.text      # fix10: names the student (resp-05)
    assert "Enregistrer une absence" in fill.text

    response = parent.get("/absences")
    assert response.status_code == 200
    assert response.context["project"].id == custom_world["campaign"].id
    assert response.context["absence_title"].startswith("Absences d’Alex M.")
    assert "Gestion :" not in response.text


def test_reader_projects_nav_and_scoped_parent_copy(custom_world, project_world, new_client, login, db):
    project_admin = client_for(new_client, login, ADMIN)
    for path in ("/projects", "/admin/students", "/admin/projects/new"):
        response = project_admin.get(path)
        assert response.status_code == 200, path
        assert "Gestion :" not in response.text, path

    project = project_world["projects"][0][0]
    db.add(ProjectMember(project_id=project.id, email=OWNER, role="reader"))
    db.commit()
    owner = client_for(new_client, login, OWNER)
    response = owner.get("/projects")
    card = response.text.split("Atelier théâtre", 1)[1].split("</article>", 1)[0]
    assert "Propriétaire" in card and "Lecteur / lectrice" not in card
    assert "Propriétaire · Lecteur" not in response.text

    reader = client_for(new_client, login, OTHER)
    projects = reader.get("/projects")
    assert all(f'href="/reader?project={project.id}"' in projects.text
               for project, _stage in project_world["projects"])
    assert 'aria-current="page">Réponses</a>' not in projects.text

    member = db.scalar(select(ProjectMember).where(
        ProjectMember.project_id == custom_world["campaign"].id,
        ProjectMember.email == PARENT))
    member.read_access = True
    db.commit()
    parent = client_for(new_client, login, PARENT)
    response = parent.get(f"/reader/entries?project={custom_world['campaign'].id}")
    assert response.status_code == 200
    assert response.context["project"].id == custom_world["campaign"].id
    assert "projet ouvert par l&#39;administrateur" not in response.text


def test_anonymous_reader_rows_show_subline_and_subject(
        custom_world, new_client, login, db):
    set_prefs(db, TEACHER, None, True)
    db.commit()
    entry(db, TEACHER, custom_world["stage"],
          f"2027-02-24#{custom_world['subject'].id}", {"r7_mood": 4},
          observed=date(2027, 2, 24), anonymous=True,
          subject_id=custom_world["subject"].id)
    reader = client_for(new_client, login, READER)
    entries = reader.get(f"/reader/entries?project={custom_world['campaign'].id}")
    assert entries.status_code == 200
    assert "Enseignant(e) · Français" in entries.text
    assert TEACHER not in entries.text and "Sam Lee" not in entries.text

    calendar = reader.get(f"/reader/calendar?project={custom_world['campaign'].id}")
    assert calendar.status_code == 200
    assert "Enseignant(e) · Français" in calendar.text


@pytest.mark.parametrize("code, phrase", [
    ("fr", "prénom, nom, classe"),
    ("lt", "vardas, pavardė, klasė"),
    ("en", "first name, last name, class"),
])
def test_privacy_has_approved_full_round7_text(client, code, phrase):
    client.cookies.set("lang", code)
    response = client.get("/privacy")
    assert response.status_code == 200 and phrase in response.text
    assert "Brevo" in response.text and "argon2" in response.text
