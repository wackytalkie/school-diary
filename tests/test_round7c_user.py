"""Round-7c regressions from participant/reader/login visual QA."""
from sqlalchemy import select

from app.db import ProjectMember
from app.roles import set_prefs
from tests.helpers5 import entry
from tests.helpers_user5 import SAM, MORGAN, client_for
from tests.test_round7_user import ADMIN, READER, STUDENT, TEACHER, custom_world
from tests.test_round7b_user import PERSON, OWNER, project_world
from tests.test_user5_pages import w


def test_due_custom_questionnaire_does_not_crash_entry_or_student_landings(
        custom_world, new_client, login):
    teacher = client_for(new_client, login, TEACHER)
    assert teacher.get("/entries").status_code == 200
    assert teacher.get("/").status_code == 303
    student = client_for(new_client, login, STUDENT)
    assert student.get("/student").status_code == 200


def test_reader_charts_have_plural_helper_and_render(w, new_client, login):
    reader = client_for(new_client, login, MORGAN)
    response = reader.get("/reader/charts", params={"campaign": w["camp"].id})
    assert response.status_code == 200
    assert response.context["charts"]
    assert "chart-data-mobile" in response.text


def test_custom_form_uses_questionnaire_subtitle_day_heading_and_late_state(
        custom_world, new_client, login):
    stage, subject = custom_world["stage"], custom_world["subject"]
    teacher = client_for(new_client, login, TEACHER)
    response = teacher.get(f"/fill/{stage.id}?day=2027-02-24&subject_id={subject.id}")
    assert response.status_code == 200
    assert "Suivi 2e trimestre · questionnaire 1 sur 1" in response.text
    assert "Mercredi 24.02 · Français" in response.text
    assert "En retard" in response.text
    assert "Rattrapage possible jusqu&#39;au lundi 01.03" in response.text


def test_reader_navigation_has_no_dead_own_entries_or_access_count(
        custom_world, new_client, login):
    reader = client_for(new_client, login, READER)
    response = reader.get(f"/reader/entries?project={custom_world['campaign'].id}")
    assert response.status_code == 200
    assert 'href="/entries"' not in response.text
    assert "Projets accessibles" not in response.text
    assert "Questionnaire" in response.text and "Tous les questionnaires" in response.text


def test_reader_entry_without_subject_snapshot_uses_single_project_subject(
        custom_world, new_client, login, db):
    set_prefs(db, TEACHER, None, True)
    entry(db, TEACHER, custom_world["stage"], "2027-02-24", {"r7_mood": 4},
          observed=custom_world["stage"].start_date, subject_id=None)
    reader = client_for(new_client, login, READER)
    response = reader.get(f"/reader/entries?project={custom_world['campaign'].id}")
    assert response.status_code == 200
    assert "Enseignant(e) · Français" in response.text


def test_project_admin_can_create_and_owner_switcher_is_labelled(
        project_world, new_client, login, db):
    project_id = project_world["projects"][0][0].id
    member = db.scalar(select(ProjectMember).where(
        ProjectMember.project_id == project_id, ProjectMember.email == PERSON))
    member.is_admin = True
    db.commit()
    admin = client_for(new_client, login, PERSON)
    assert 'href="/admin/campaigns/new"' in admin.get("/projects").text

    owner = client_for(new_client, login, OWNER)
    page = owner.get("/projects")
    assert "Propriétaire" in page.text
    assert 'project-menu-new' in page.text and 'M8 3.5v9' in page.text


def test_fill_uses_catalog_weekly_copy_and_reader_only_project_note(
        project_world, new_client, login, db):
    reader_project = project_world["projects"][1][0]
    member = db.scalar(select(ProjectMember).where(
        ProjectMember.project_id == reader_project.id, ProjectMember.email == PERSON))
    member.role = "reader"
    db.commit()
    person = client_for(new_client, login, PERSON)
    response = person.get("/fill")
    assert response.status_code == 200
    assert "Chaque semaine" in response.text and "avant dimanche soir" in response.text
    assert "« Lecture à la maison » : vous êtes lectrice, rien à remplir." in response.text


def test_parent_project_admin_keeps_parent_absences_page(
        custom_world, new_client, login):
    parent_admin = client_for(new_client, login, ADMIN)
    response = parent_admin.get("/absences")
    assert response.status_code == 303
    response = parent_admin.get(response.headers["location"])
    assert response.status_code == 200
    assert response.context["project"].id == custom_world["campaign"].id
    assert "Absences de l&#39;élève" in response.text


def test_reader_custom_calendar_uses_subject_rows_and_vertical_mobile_model(
        custom_world, new_client, login):
    reader = client_for(new_client, login, READER)
    response = reader.get(f"/reader/calendar?project={custom_world['campaign'].id}")
    assert response.status_code == 200
    assert response.context["ft"]["custom"] is True
    assert "Français" in response.text and "Par jour" in response.text
    assert "reader7-mobile-timeline" in response.text


def test_login_notice_and_account_copy_follow_multi_project_catalog(
        custom_world, new_client, login, client):
    login_page = client.get("/")
    assert "pour suivre l&#39;élève du projet avec l&#39;école" in login_page.text
    assert "destinataires choisis par les administrateurs du projet" in login_page.text
    teacher = client_for(new_client, login, TEACHER)
    account = teacher.get("/auth/account")
    assert "Vos matières et la façon" not in account.text
    assert "Attribuées par l&#39;admin de chaque projet." in account.text
