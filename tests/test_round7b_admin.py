"""Round-7b owner and project-administrator screens.

Each assertion in this module targets a route or field that did not exist on
the round-7 base commit, so every test is a must-fail-first regression test for
the multi-project admin UI.
"""
from datetime import date, datetime

import pytest
from baltcore_auth import Account
from sqlalchemy import select

from app import access
from app.db import Campaign, ProjectMember, Student
from tests.admin5_fixtures import SAM, MORGAN, post, world  # noqa: F401
from tests.conftest import ADMIN, provision_account
from tests.helpers_round9 import only_round9_scripts


@pytest.fixture
def modern(db, world):
    student = db.scalar(select(Student).order_by(Student.id))
    world["c"].student_id = student.id
    world["d"].student_id = student.id
    sam = access.membership(db, world["c"].id, SAM)
    if sam is None:
        sam = ProjectMember(project_id=world["c"].id, email=SAM,
                              role="teacher", is_admin=True)
        db.add(sam)
    else:
        sam.is_admin = True
    morgan = access.membership(db, world["c"].id, MORGAN)
    if morgan is None:
        db.add(ProjectMember(project_id=world["c"].id, email=MORGAN,
                             role="reader", read_access=True))
    else:
        morgan.read_access = True
    db.add(ProjectMember(project_id=world["d"].id, email=ADMIN, role="reader", is_admin=True,
                         read_access=True))
    db.commit()
    return {**world, "student": student}


def test_owner_project_and_student_screens_match_multi_project_structure(admin, modern):
    projects = admin.get("/admin/projects")
    assert projects.status_code == 200
    assert "Tous les projets" in projects.text
    assert modern["student"].label in projects.text
    assert 'href="/admin/projects/new"' in projects.text
    assert "Définissez un mot de passe de secours" in projects.text

    students = admin.get("/admin/students")
    assert students.status_code == 200
    assert "Tous les élèves suivis" in students.text
    assert 'href="/admin/students/new"' in students.text
    assert 'class="data r7-card-table students7"' in students.text
    assert only_round9_scripts(students.text)

    global_settings = admin.get("/admin/settings")
    assert global_settings.status_code == 200
    assert "Paramètres globaux" in global_settings.text
    assert "Domaines autorisés" in global_settings.text
    assert "Transférer la propriété" in global_settings.text
    assert "Destinataires des notifications" not in global_settings.text


def test_new_student_and_project_post_through_core_services(admin, db, modern):
    made = post(admin, "/admin/students/new", {"name": "Camille Example", "class_label": "5e"})
    assert made.status_code == 303
    card = db.scalar(select(Student).where(Student.name == "Camille Example"))
    assert card is not None and card.label == "Camille E. · 5e"

    created = post(admin, "/admin/projects", {
        "name_fr": "Projet Camille", "name_lt": "", "name_en": "",
        "student_id": str(card.id), "start_date": "2027-03-01",
        "public_holidays": "lt", "holiday_series": "",
    })
    assert created.status_code == 303
    project = db.scalar(select(Campaign).where(Campaign.name["fr"].as_string() == "Projet Camille"))
    assert project.student_id == card.id
    # Ownership is the permission; it is not also a Reader/project-admin role.
    assert access.membership(db, project.id, ADMIN) is None


def test_members_page_partial_invite_role_subject_and_last_admin(admin, db, modern):
    cid = modern["c"].id
    page = admin.get(f"/admin/projects/{cid}/members")
    assert page.status_code == 200
    assert "Inviter des membres" in page.text
    assert "Accès et notifications avancés" in page.text and "Gérer les accès" in page.text
    assert 'class="card a9-member-list"' in page.text
    assert f'href="/admin/projects/{cid}/members/invite"' in page.text

    invited = post(admin, f"/admin/projects/{cid}/members/invite", {
        "list": "new.teacher@school.demo.edu\nbad-address", "role": "teacher", "lang": "fr",
    })
    assert invited.status_code == 200
    assert "1 personne invitée" in invited.text   # Fix10: correct singular (was "1 personnes invitées")
    assert "Lignes" in invited.text or "bad-address" in invited.text
    assert access.membership(db, cid, "new.teacher@school.demo.edu").role == "teacher"

    # Sam is the only explicit project admin: the service error must be shown,
    # not silently remove the final admin flag.
    rejected = post(admin, f"/admin/projects/{cid}/members/access", {
        "member_email": [SAM, MORGAN, "new.teacher@school.demo.edu"],
    })
    assert rejected.status_code == 422
    assert "au moins un administrateur" in rejected.text
    assert access.membership(db, cid, SAM).is_admin


@pytest.mark.parametrize("lang, expected, forbidden", [
    ("en", (
        "Set a backup password", "Members", "Invite members", "Advanced access and notifications",
        "Active", "Project settings", "Notifications", "Save all changes",
    ), (
        "Définissez un mot de passe de secours", "Liste", "Langue de l'e-mail",
        "Destinataires des notifications", "Enregistrer les accès", "Actif",
        "hors domaines autorisés", "Les destinataires se gèrent dans",
    )),
    ("lt", (
        "Nustatykite atsarginį slaptažodį", "Nariai", "Kviesti narius",
        "Išplėstinė prieiga ir pranešimai", "Aktyvūs", "Projekto nuostatos",
        "Pranešimai", "Išsaugoti visus pakeitimus",
    ), (
        "Définissez un mot de passe de secours", "Liste", "Langue de l'e-mail",
        "Destinataires des notifications", "Enregistrer les accès", "Actif",
        "hors domaines autorisés", "Les destinataires se gèrent dans",
    )),
])
def test_members_and_project_settings_are_language_pure_and_owner_banner_is_single(
        admin, modern, lang, expected, forbidden):
    """Regression: R7b copied French strings into EN/LT and admin pages rendered a second owner warning."""
    admin.cookies.set("lang", lang)
    cid = modern["c"].id
    members = admin.get(f"/admin/projects/{cid}/members")
    settings = admin.get(f"/admin/projects/{cid}/settings")
    assert members.status_code == settings.status_code == 200
    html = members.text + settings.text
    for text in expected:
        assert text in html, (lang, text)
    for text in forbidden:
        assert text not in html, (lang, text)
    assert members.text.count('class="alert warn owner-password-banner"') == 1
    assert settings.text.count('class="alert warn owner-password-banner"') == 1
    assert 'class="card a9-member-list"' in members.text
    assert 'id="settings-form"' in settings.text


def test_project_settings_domains_absences_and_copy_are_scoped(admin, db, modern):
    cid = modern["c"].id
    access.set_global_domains(db, "teacher", "example.test", ADMIN)
    db.commit()
    settings = admin.get(f"/admin/projects/{cid}/settings")
    assert settings.status_code == 200
    assert "Domaines d’accès" in settings.text
    assert "Accès aux résultats" in settings.text
    assert 'name="domains_teacher"' in settings.text
    assert 'name="charts_reader"' in settings.text
    assert "Enregistrer toutes les modifications" in settings.text

    bad = post(admin, f"/admin/projects/{cid}/settings", {
        "section": "domains", "domains_teacher": "outside.test",
        "domains_parent": "", "domains_student": "", "domains_reader": "",
    })
    assert bad.status_code == 422
    assert "Vérifiez la section ouverte" in bad.text

    absence = post(admin, f"/admin/projects/{cid}/absences", {
        "start": "2027-02-01", "end": "2027-02-02", "category": "maladie",
    })
    assert absence.status_code == 303
    assert len(__import__("app.holidays", fromlist=["list_absences"]).list_absences(
        db, modern["student"].id)) >= 1

    copied = post(admin, f"/admin/projects/{cid}/copy", {
        "name_fr": "Copie", "name_lt": "", "name_en": "",
        "student_id": str(modern["student"].id), "start_date": "2027-03-10",
    })
    assert copied.status_code == 200
    assert "Projet copié" in copied.text and "Dates à fixer" in copied.text
    target = db.scalar(select(Campaign).where(Campaign.name["fr"].as_string() == "Copie"))
    assert target is not None and all(stage.start_date is None for stage in target.stages)


def test_owner_directory_account_actions_and_transfer_guard(admin, db, modern):
    eligible_email = "eligible.owner@example.test"
    eligible = Account(email=eligible_email, name="Eligible Owner", status="active",
                       password_hash="password-set", created_at=datetime(2026, 1, 1))
    db.add(eligible)
    db.commit()
    page = admin.get("/admin/users")
    assert page.status_code == 200
    assert "Tous les utilisateurs" in page.text
    assert "Projets et rôles" in page.text
    assert "Modifier" in page.text
    assert 'class="data r7-card-table users7"' in page.text

    account = db.scalar(select(Account).where(Account.email == MORGAN))
    edited = post(admin, f"/admin/users/{account.id}", {
        "name": "Reader Example", "email": MORGAN,
    })
    assert edited.status_code == 303
    db.refresh(account)
    assert account.name == "Reader Example"

    transfer = admin.get("/admin/owner/transfer")
    assert transfer.status_code == 200
    assert "mot de passe" in transfer.text.lower()
    assert f'<option value="{ADMIN}">' not in transfer.text
    assert f'<option value="{eligible_email}">' in transfer.text

    directory = admin.get("/admin/users")
    assert "<strong>Propriétaire</strong> · Lecteur" not in directory.text


def test_other_project_admin_gets_403_for_every_project_management_surface(
        new_client, login, db, modern):
    provision_account(db, SAM, "Sam")
    client = new_client()
    assert login(client, SAM, name="Sam").status_code == 303
    forbidden = modern["d"].id
    for path in ("members", "settings", "absences", "copy"):
        assert client.get(f"/admin/projects/{forbidden}/{path}").status_code == 403
    assert client.get("/admin/users").status_code == 403
    assert client.get("/admin/owner/transfer").status_code == 403

    made = post(client, "/admin/students/new", {"name": "Fresh Student", "class_label": "6e"})
    assert made.status_code == 303 and made.headers["location"].startswith("/admin/projects/new")
    card = db.scalar(select(Student).where(Student.name == "Fresh Student"))
    form = client.get(made.headers["location"])
    assert form.status_code == 200 and f'value="{card.id}" selected' in form.text
    project = post(client, "/admin/projects", {
        "name_fr": "Projet neuf", "name_lt": "", "name_en": "",
        "student_id": str(card.id), "start_date": "2027-04-01",
        "public_holidays": "lt", "holiday_series": "",
    })
    assert project.status_code == 303
    created = db.scalar(select(Campaign).where(Campaign.name["fr"].as_string() == "Projet neuf"))
    assert created.student_id == card.id and access.membership(db, created.id, SAM).is_admin


def test_mobile_admin_hooks_cover_new_card_tables():
    css = (__import__("pathlib").Path(__file__).parents[1] / "app/static/r5-admin.css").read_text()
    assert "@media (max-width: 480px)" in css
    assert ".invite-grid" in css and ".members7 .row-actions" in css
    assert "table.r7-card-table" in css and "content: attr(data-label)" in css
