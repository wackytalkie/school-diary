"""Round-7c admin regressions from the approved visual-QA catalog.

Every assertion below fails on the round-7 base commit: the layouts, labels,
or route parameters did not exist there.
"""
import re
from datetime import date

import pytest
from baltcore_auth import Account
from sqlalchemy import select

from app import access, fill, lists, schedules
from app.db import ProjectMember, ProjectTeacherSubject, Question, Student
from tests.admin5_fixtures import SAM, MORGAN, post, world  # noqa: F401
from tests.conftest import ADMIN
from tests.helpers5 import campaign


@pytest.fixture
def modern(db, world):
    student = db.scalar(select(Student).order_by(Student.id))
    for project in (world["c"], world["d"]):
        project.student_id = student.id
    sam = access.membership(db, world["c"].id, SAM)
    if sam is None:
        db.add(ProjectMember(project_id=world["c"].id, email=SAM,
                             role="teacher", is_admin=True))
    else:
        sam.is_admin = True
    if access.membership(db, world["c"].id, MORGAN) is None:
        db.add(ProjectMember(project_id=world["c"].id, email=MORGAN,
                             role="reader", read_access=True))
    if access.membership(db, world["d"].id, ADMIN) is None:
        db.add(ProjectMember(project_id=world["d"].id, email=ADMIN,
                             role="reader", is_admin=True, read_access=True))
    candidate = db.scalar(select(Account).where(Account.email == MORGAN))
    candidate.status = "active"
    candidate.password_hash = "test-password-marker"
    db.commit()
    return {**world, "student": student}


def test_owner_projects_student_and_new_project_match_catalog(admin, modern):
    projects = admin.get("/admin/projects")
    assert projects.status_code == 200
    assert "Créez un projet ou reprenez là où vous vous êtes arrêté." in projects.text
    assert 'class="a9-project-grid"' in projects.text
    assert 'class="table-footer"' not in projects.text
    assert '<th scope="col">Questionnaire en cours</th>' not in projects.text

    card = admin.get(f"/admin/students/{modern['student'].id}")
    assert card.status_code == 200
    assert 'name="first_name"' in card.text
    assert 'name="last_name"' in card.text
    assert 'name="class_label"' in card.text
    assert "Projets de cet élève" in card.text

    new_project = admin.get("/admin/projects/new")
    assert "Commencez par l’essentiel. Les dates et les options avancées peuvent être ajoutées plus tard." \
        in new_project.text
    assert new_project.text.count('type="date"') == 2
    assert 'name="start_date"' in new_project.text and 'name="end_date"' in new_project.text
    assert "Configuration avancée" in new_project.text
    assert "Questionnaires suivantes" not in new_project.text


def test_project_header_uses_project_wording_in_french_and_english(admin, modern):
    cid = modern["c"].id
    french = admin.get(f"/admin/projects/{cid}")
    assert "Paramètres du Projet" in french.text
    assert "Configuration du projet" in french.text
    assert "Questionnaire" in french.text
    settings = admin.get(f"/admin/projects/{cid}/settings")
    assert "Copier le projet" in settings.text
    assert "Archiver le projet" in settings.text

    admin.cookies.set("lang", "en")
    english = admin.get(f"/admin/projects/{cid}")
    assert "Project settings" in english.text
    assert "Project setup" in english.text
    settings = admin.get(f"/admin/projects/{cid}/settings")
    assert "Copy project" in settings.text
    assert "Archive project" in settings.text
    assert modern["student"].label in english.text


def test_global_transfer_and_owner_membership_labels(admin, modern):
    settings = admin.get("/admin/settings")
    assert "Connexion" in settings.text
    assert "Mot de passe : toujours" in settings.text
    assert "Protection anti-robot" in settings.text

    transfer = admin.get("/admin/owner/transfer")
    assert '<option value="" disabled selected>Choisir le nouveau propriétaire</option>' in transfer.text

    users = admin.get("/admin/users")
    assert users.status_code == 200
    assert "Propriétaire" in users.text
    assert "r7b.admin.role." not in users.text


def test_owner_transfer_requires_a_separate_confirmation_submit(admin, modern, db):
    candidate = db.scalar(select(Account).where(Account.email == SAM))
    candidate.status = "active"
    candidate.password_hash = "test-password-marker"
    db.commit()
    review = post(admin, "/admin/owner/transfer", {
        "phase": "confirm", "new_email": SAM, "confirmation": SAM, "keep_admin": "1",
    })
    assert review.status_code == 200
    assert "Confirmer le transfert" in review.text
    assert 'name="phase" value="apply"' in review.text
    assert access.is_owner(db, ADMIN)


def test_members_absences_and_copy_have_catalog_columns(admin, modern):
    cid = modern["c"].id
    members = admin.get(f"/admin/projects/{cid}/members")
    assert members.status_code == 200
    for text in ("Membres", "Enseignant", "Répondant", "Gérer"):
        assert text in members.text
    # Fix10: the "What this person can do" column shows one sub-line (questionnaire count or read
    # scope); "Accès aux Tendances" is only printed for members whose access differs from the role.
    assert re.search(r"\d+ questionnaires?<|Réponses et (tendances|remplissage)<", members.text)
    assert 'class="card a9-member-list"' in members.text
    assert "Accès et notifications avancés" in members.text

    added = post(admin, f"/admin/projects/{cid}/absences", {
        "start": "2027-01-11", "end": "2027-01-13", "category": "maladie",
    })
    assert added.status_code == 303
    absences = admin.get(f"/admin/projects/{cid}/absences")
    assert "Enregistrer une absence" in absences.text
    assert "jours d’école" in absences.text
    assert "Enregistré par" in absences.text
    assert "Élève absent" in absences.text

    copy = admin.get(f"/admin/projects/{cid}/copy")
    assert "Les dates, membres et réponses ne le sont pas" in copy.text
    assert 'type="date"' not in copy.text


def test_fill_route_forwards_selected_two_week_window(admin, modern, monkeypatch):
    seen = {}
    real = fill.fill_grid

    def spy(*args, **kwargs):
        seen["window_start"] = kwargs.get("window_start")
        return real(*args, **kwargs)

    monkeypatch.setattr(fill, "fill_grid", spy)
    response = admin.get(
        f"/admin/projects/{modern['c'].id}/fill",
        params={"stage": modern["s2"].id, "window_start": "2027-01-11"},
    )
    assert response.status_code == 200
    assert seen["window_start"] == date(2027, 1, 11)
    assert response.text.index('href="/admin/projects"') < response.text.index(
        f'href="/admin/projects/{modern["c"].id}"')
    assert response.text.count("›") >= 2


def test_custom_fill_and_schedule_use_catalog_grid(admin, modern, db):
    subject = lists.items(db, lists.SUBJECT)[0]
    project, (stage,) = campaign(db, "Planning", date(2027, 1, 4), [{
        "start": date(2027, 1, 4), "end": date(2027, 1, 29),
        "per": "custom", "resp": [SAM], "questions": [{"key": "planning"}],
    }])
    project.student_id = modern["student"].id
    member = access.membership(db, project.id, SAM)
    if member is None:
        db.add(ProjectMember(project_id=project.id, email=SAM, role="teacher"))
    else:
        member.role = "teacher"
    db.add(ProjectTeacherSubject(project_id=project.id, email=SAM,
                                 subject_id=subject.id, position=1))
    db.flush()
    schedules.save_schedule(
        db, stage, SAM, subject.id,
        {"weekdays": [0, 2], "time_mode": "exact", "exact_time": "14:05",
         "reminder_delay": 1},
        date(2027, 1, 4), existing_stage=False, role="teacher",
    )
    db.commit()

    grid = admin.get(f"/admin/projects/{project.id}/fill", params={"stage": stage.id})
    assert grid.status_code == 200
    assert 'name="window_start"' in grid.text
    assert "Semaines" in grid.text and "Par jour" in grid.text
    assert (subject.labels.get("fr") or "") in grid.text
    assert all(day in grid.text for day in ("Lun", "Mar", "Mer", "Jeu", "Ven"))

    editor = admin.get(f"/admin/stages/{stage.id}?section=schedule")
    assert 'name="schedule_0_active"' in editor.text
    assert 'value="14:05"' in editor.text
    assert f'/admin/stages/{stage.id}/schedule"' not in editor.text
    assert "Un rappel est envoyé après" in editor.text

    saved = post(admin, f"/admin/stages/{stage.id}/manual", {
        "section": "schedule", "start_date": "2027-01-04", "end_date": "2027-01-29",
        "school_breaks": "exclude", "reminders_on": "1", "reminder_time": "16:00",
        "late_days": "3", "max_reminders": "2", "schedule_count": "1",
        "schedule_0_active": "1", "schedule_0_email": SAM,
        "schedule_0_subject_id": str(subject.id), "schedule_0_weekdays": [1, 3],
        "schedule_0_time_mode": "exact", "schedule_0_exact_time": "15:10",
        "schedule_0_reminder_delay": "2", "schedule_0_effective_from": "2027-01-14",
    })
    assert saved.status_code == 303
    db.expire_all()
    version = schedules.latest_version(db, stage.id, SAM, subject.id)
    assert version.weekdays == [1, 3] and version.exact_time == "15:10" and version.reminder_delay == 2


def test_question_identifier_is_internal_only_with_role_hint(admin, modern, db):
    question = db.scalar(select(Question).where(Question.stage_id == modern["s2"].id))
    page = admin.get(f"/admin/questions/{question.id}/edit")
    assert page.status_code == 200
    assert page.context["nav7"]["project_id"] == modern["c"].id
    assert 'type="hidden" name="key"' in page.text
    assert '<code class="q-key">' not in page.text
    assert 'type="text" id="key"' not in page.text
    assert "Aucun répondant actuel" in page.text
