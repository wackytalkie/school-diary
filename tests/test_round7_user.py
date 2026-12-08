"""Round-7 respondent UI: shared nav, custom Remplir days, no-lesson, form, and Mon compte."""
from datetime import date, datetime

import pytest
from sqlalchemy import select
from baltcore_auth import Account

from app import admins as A
from app import lists
from app import schedules as S
from app.db import Entry, NoLesson, ProjectMember, ProjectTeacherSubject, StageRespondent, Student
from tests.conftest import ADMIN, csrf
from tests.helpers5 import account, campaign, entry
from tests.helpers_user5 import client_for
from tests.helpers_user6 import login_as
from tests.helpers_round9 import only_round9_scripts

TEACHER = "sam@school.demo.edu"
STUDENT = "alex@school.demo.edu"
READER = "morgan@school.demo.edu"
PARENT = "taylor@gmail.com"
ADMIN2 = "laura@gmail.com"


@pytest.fixture
def custom_world(app, db, settings):
    app.state.clock = lambda: datetime(2027, 2, 25, 8, 30)  # 10:30 Vilnius, Thursday
    account(db, TEACHER, "Sam Lee")
    account(db, STUDENT, "Alex Martin", role="student")
    account(db, READER, "Morgan V.", role="reader")
    account(db, PARENT, "Taylor L.", role="parent")
    db.scalar(select(Account).where(Account.email == PARENT)).domain_exempt = True
    account(db, ADMIN, "Alex Morgan")
    account(db, ADMIN2, "Laura")
    A.set_also_parent(db, ADMIN, True, ADMIN, settings)
    A.add_admin(db, ADMIN2, ADMIN, settings, also_parent_flag=False)
    subject = next(x for x in lists.items(db, lists.SUBJECT) if x.labels["fr"] == "Français")
    S.set_teacher_subjects(db, TEACHER, [subject.id], admin=True)
    _campaign, (stage,) = campaign(db, "Suivi 2e trimestre", date(2027, 2, 22), [{
        "name": "Suivi par cours", "start": date(2027, 2, 22), "end": date(2027, 3, 5),
        "per": "custom", "late_days": 3, "resp": [TEACHER, STUDENT, PARENT, ADMIN],
        "questions": [{"key": "r7_mood", "type": "scale", "required": True, "label": "Humeur"}],
    }])
    student_card = Student(name="Alex Martin", class_label="4e")
    db.add(student_card); db.flush()
    _campaign.student_id = student_card.id
    db.add_all([
        ProjectMember(project_id=_campaign.id, email=TEACHER, role="teacher", added_by=ADMIN),
        ProjectTeacherSubject(project_id=_campaign.id, email=TEACHER,
                              subject_id=subject.id, position=1),
        ProjectMember(project_id=_campaign.id, email=STUDENT, role="student", added_by=ADMIN),
        ProjectMember(project_id=_campaign.id, email=PARENT, role="parent", added_by=ADMIN),
        ProjectMember(project_id=_campaign.id, email=ADMIN, role="parent", is_admin=True, added_by=ADMIN2),
        ProjectMember(project_id=_campaign.id, email=READER, role="reader", read_access=True,
                      added_by=ADMIN),
        ProjectMember(project_id=_campaign.id, email=ADMIN2, role="reader", is_admin=True,
                      read_access=True, added_by=ADMIN),
    ])
    db.flush()
    teacher_version, errors = S.save_schedule(
        db, stage, TEACHER, subject.id,
        {"weekdays": [0, 1, 2, 3], "time_mode": "exact", "exact_time": "10:30", "reminder_delay": 1},
        date(2027, 2, 1), existing_stage=False, role="teacher")
    assert teacher_version and not errors
    student_version, errors = S.save_schedule(
        db, stage, STUDENT, None,
        {"weekdays": [3], "time_mode": "evening", "exact_time": "", "reminder_delay": 1},
        date(2027, 2, 1), existing_stage=False, role="student")
    assert student_version and not errors
    for email in (PARENT, ADMIN):
        version, errors = S.save_schedule(
            db, stage, email, None,
            {"weekdays": [3], "time_mode": "evening", "exact_time": "", "reminder_delay": 1},
            date(2027, 2, 1), existing_stage=False, role="parent", settings=settings)
        assert version and not errors
    db.commit()
    return {"campaign": _campaign, "stage": stage, "subject": subject}


def test_fill_lists_exact_core_open_days_and_has_no_script(custom_world, new_client, login):
    teacher = client_for(new_client, login, TEACHER)
    response = teacher.get("/fill")
    assert response.status_code == 200
    lessons = response.context["groups"][0]["lessons"]
    assert [row["day"] for row in lessons] == [date(2027, 2, 25)]
    assert response.context["total"] == 1 and response.context["done"] == 0
    assert lessons[0]["href"].replace("&", "&amp;") in response.text
    assert f'action="/fill/{lessons[0]["stage"].id}/no-lesson"' in response.text
    assert "Comprendre les statuts" not in response.text and 'href="#status-help"' not in response.text  # no dead self-link
    assert only_round9_scripts(response.text)


def test_no_lesson_and_undo_persist_and_are_teacher_only(custom_world, new_client, login, db, app):
    stage, subject = custom_world["stage"], custom_world["subject"]
    teacher = client_for(new_client, login, TEACHER)
    payload = {"csrf_token": csrf(teacher), "day": "2027-02-24", "subject_id": str(subject.id)}
    response = teacher.post(f"/fill/{stage.id}/no-lesson", data=payload)
    assert response.status_code == 200 and 'name="confirm" value="1"' in response.text
    response = teacher.post(f"/fill/{stage.id}/no-lesson", data={**payload, "confirm": "1"})
    assert response.status_code == 303 and "no_lesson=marked" in response.headers["location"]
    db.expire_all()
    assert db.scalar(select(NoLesson).where(NoLesson.stage_id == stage.id, NoLesson.day == date(2027, 2, 24)))
    marked = teacher.get(response.headers["location"])
    assert "Pas de cours" in marked.text

    student = client_for(new_client, login, STUDENT)
    assert student.post(f"/fill/{stage.id}/no-lesson", data={
        "csrf_token": csrf(student), "day": "2027-02-25", "subject_id": str(subject.id)}).status_code == 403

    response = teacher.post(f"/fill/{stage.id}/no-lesson/undo", data=payload)
    assert response.status_code == 303 and response.headers["location"] == f"/fill?project={custom_world['campaign'].id}"
    db.expire_all()
    assert db.scalar(select(NoLesson).where(NoLesson.stage_id == stage.id)) is None

    app.state.clock = lambda: datetime(2027, 2, 26, 8, 30)
    assert teacher.post(f"/fill/{stage.id}/no-lesson", data={
        "csrf_token": csrf(teacher), "day": "2027-02-22", "subject_id": str(subject.id),
        "confirm": "1"}).status_code == 403


def test_custom_day_form_creates_right_period_subject_and_observed_day(custom_world, new_client, login, db):
    stage, subject = custom_world["stage"], custom_world["subject"]
    teacher = client_for(new_client, login, TEACHER)
    url = f"/fill/{stage.id}?day=2027-02-24&subject_id={subject.id}"
    response = teacher.get(url)
    assert response.status_code == 200
    assert response.context["day_text"].startswith("mer. 24 févr.")   # fix10 D30 short date family
    assert response.context["subject_label"] == "Français"
    assert response.context["title"] == "Suivi par cours"
    assert response.context["query_suffix"] == f"day=2027-02-24&subject_id={subject.id}"
    response = teacher.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(teacher), "observed_on": "2027-02-24", "subject_id": str(subject.id),
        "r7_mood": "4"})
    assert response.status_code == 303 and response.headers["location"] == "/fill"
    db.expire_all()
    saved = db.scalar(select(Entry).where(Entry.stage_id == stage.id, Entry.period_key == f"2027-02-24#{subject.id}"))
    assert saved is not None and saved.observed_on == date(2027, 2, 24) and saved.subject_id == subject.id
    assert saved.answers == {"r7_mood": 4}


def test_nav_variants_and_zero_count(custom_world, new_client, login, db):
    teacher = client_for(new_client, login, TEACHER)
    html = teacher.get("/fill").text
    assert "Aujourd’hui (4)" in html and "Mes réponses" in html and "/entries/new" not in html

    student = client_for(new_client, login, STUDENT)
    html = student.get("/fill").text
    assert "Aujourd’hui (1)" in html and "Mes réponses" in html and "Mes questionnaires" not in html

    reader = client_for(new_client, login, READER)
    reader_page = reader.get(f"/reader/entries?project={custom_world['campaign'].id}")
    assert reader_page.status_code == 200, (reader_page.status_code, reader_page.headers.get("location"))
    html = reader_page.text
    assert 'href="/fill" class="tab"' not in html
    for label in ("Réponses", "Remplissage", "Tendances"):
        assert label in html, label

    parent = login_as(new_client(), db, PARENT)
    html = parent.get("/fill").text
    assert "Aujourd’hui (1)" in html and ">Absences</a>" in html and "Gestion :" not in html

    admin = client_for(new_client, login, ADMIN2)
    html = admin.get(f"/admin?project={custom_world['campaign'].id}").text
    assert "Aujourd’hui" not in html and "Gestion :" not in html
    assert all(label in html for label in
               ("Projet", "Questionnaire", "Membres", "Absences", "Réponses", "Remplissage", "Tendances"))

    parent_admin = client_for(new_client, login, ADMIN)
    html = parent_admin.get(f"/fill?project={custom_world['campaign'].id}").text
    assert "Aujourd’hui (1)" in html and "Gestion :" not in html
    assert all(label in html for label in
               ("Projet", "Questionnaire", "Membres", "Absences", "Réponses", "Remplissage", "Tendances"))

    # Fill every teacher day: the tab remains, without a zero in parentheses.
    stage, subject = custom_world["stage"], custom_world["subject"]
    for expected in S.open_days(db, stage, TEACHER, date(2027, 2, 25), subject.id):
        entry(db, TEACHER, stage, expected.key, {"r7_mood": 4},
              created=datetime(2027, 2, 25, 8, 30), observed=expected.day, subject_id=subject.id)
    html = teacher.get("/fill").text
    assert ">Aujourd’hui</a>" in html and "Aujourd’hui (0)" not in html


def test_account_has_read_only_subjects_and_no_default_subject(custom_world, new_client, login):
    teacher = client_for(new_client, login, TEACHER)
    response = teacher.get("/auth/account")
    assert response.status_code == 200 and "Mes matières" in response.text and "Français" in response.text
    assert "Attribuées par l&#39;admin de chaque projet." in response.text
    assert "Vos matières et la façon" not in response.text
    assert "Matière par défaut" not in response.text and 'name="default_subject_id"' not in response.text


def test_mobile_fill_and_navigation_share_one_scrollable_row():
    """Today page (user9/today.html): on a phone each lesson row stacks into one column; the main nav row wraps."""
    today = open("app/templates/user9/today.html", encoding="utf-8").read()
    user_css = open("app/static/user9.css", encoding="utf-8").read()
    base_css = open("app/static/style.css", encoding="utf-8").read()
    assert 'class="card r9-lesson ' in today
    mobile = user_css[user_css.index("@media(max-width:720px){.main"):]
    mobile = mobile[:mobile.index("}}") + 2]
    assert ".r9-lesson{grid-template-columns:1fr;" in mobile and ".r9-lesson-actions .btn{width:100%}" in mobile
    assert ".nav7-row { align-items: center; flex-wrap: wrap; overflow: visible; }" in base_css
    assert ".nav7-fill" not in base_css
