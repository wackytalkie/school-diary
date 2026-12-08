from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select

from app import access, campaigns, charts7, projects
from app.db import (Absence, Campaign, Entry, HolidayPeriod, HolidaySeries, ListItem,
                    NoLesson, ProjectMember, Stage, StageRespondent, Student, User)
from tests.conftest import ADMIN, csrf


def post(client, path, data):
    return client.post(path, data={"csrf_token": csrf(client), **data}, follow_redirects=False)


def test_dateless_project_no_js_creation_overview_and_settings(admin, db):
    admin.cookies.set("lang", "en")
    student = Student(name="Demo Learner", class_label="5e")
    db.add(student)
    db.commit()

    created = post(admin, "/admin/projects", {
        "name": "Support draft", "student_id": str(student.id), "date_mode": "later",
        "start_date": "", "end_date": "",
    })
    assert created.status_code == 303
    project = db.scalar(select(Campaign).where(Campaign.name["en"].as_string() == "Support draft"))
    assert project is not None and project.start_date is None

    listing = admin.get("/admin/projects")
    assert listing.status_code == 200
    assert "Needs setup" in listing.text and "No dates yet" in listing.text
    overview = admin.get(f"/admin/projects/{project.id}")
    assert overview.status_code == 200
    assert "Recommended next step" in overview.text
    assert "Set up this project" in overview.text and "1 of 4" in overview.text

    saved = post(admin, f"/admin/projects/{project.id}/settings", {
        "section": "details", "name": "Support draft", "date_mode": "now",
        "start_date": "2027-01-11", "end_date": "2027-03-26",
    })
    assert saved.status_code == 303
    db.expire_all()
    assert (db.get(Campaign, project.id).start_date, db.get(Campaign, project.id).end_date) == (
        date(2027, 1, 11), date(2027, 3, 26))


def test_dateless_project_date_readers_do_not_crash(admin, db):
    student = Student(name="Second Learner", class_label="6e")
    db.add(student)
    db.flush()
    project = projects.create_project(
        db, names={"fr": "Brouillon", "lt": "Juodraštis", "en": "Draft"},
        student_id=student.id, by_email=ADMIN, start_date=None,
    )
    db.commit()

    summaries = campaigns.campaign_summaries(db, date(2027, 1, 5), "en")
    assert next(row for row in summaries if row["id"] == project.id)["start"] is None
    cards = admin.get("/projects").context["cards"]                          # live project switcher
    assert any(card["project"].id == project.id for card in cards)
    assert admin.get(f"/admin/students/{student.id}").status_code == 200


def test_admin_absence_page_shows_audit_and_supports_correction(admin, db):
    student = Student(name="Audit Learner", class_label="7e")
    db.add(student)
    db.flush()
    project = projects.create_project(
        db, names={"fr": "Audit", "lt": "Auditas", "en": "Audit"},
        student_id=student.id, by_email=ADMIN, start_date=None,
    )
    db.commit()
    added = post(admin, f"/admin/projects/{project.id}/absences", {
        "start": "2027-02-01", "end": "2027-02-02", "category": "maladie",
        "note": "  Medical appointment  ",
    })
    assert added.status_code == 303
    page = admin.get(f"/admin/projects/{project.id}/absences")
    assert page.status_code == 200
    assert "Recorded by" in page.text or "Enregistré par" in page.text
    absence = __import__("app.holidays", fromlist=["list_absences"]).list_absences(db, student.id)[0]
    original_audit = (absence.created_by, absence.created_by_role, absence.created_at)
    assert absence.note == "  Medical appointment  "
    corrected = post(admin, f"/admin/projects/{project.id}/absences/{absence.id}/edit", {
        "start": "2027-02-03", "end": "2027-02-03", "category": "famille", "note": "Corrected note",
    })
    assert corrected.status_code == 303
    db.expire_all()
    corrected_row = db.get(type(absence), absence.id)
    assert corrected_row.start == date(2027, 2, 3)
    assert corrected_row.note == "Corrected note"
    assert (corrected_row.created_by, corrected_row.created_by_role, corrected_row.created_at) == original_audit


def test_dated_project_persists_both_real_date_inputs(admin, db):
    admin.cookies.set("lang", "en")
    student = Student(name="Date Learner", class_label="5e")
    db.add(student)
    db.commit()
    form = admin.get("/admin/projects/new")
    assert form.status_code == 200
    assert 'type="date" name="start_date"' in form.text
    assert 'type="date" name="end_date"' in form.text
    assert "Advanced setup" in form.text
    created = post(admin, "/admin/projects", {
        "name": "Autumn support", "student_id": str(student.id), "date_mode": "now",
        "start_date": "2026-09-12", "end_date": "2026-12-18",
        "public_holidays": "lt", "holiday_series": "",
    })
    assert created.status_code == 303
    project = db.scalar(select(Campaign).where(Campaign.name["en"].as_string() == "Autumn support"))
    assert (project.start_date, project.end_date) == (date(2026, 9, 12), date(2026, 12, 18))


def test_invite_and_member_edit_use_per_person_trends_override(admin, db):
    student = Student(name="Access Learner", class_label="6e")
    db.add(student)
    db.flush()
    project = projects.create_project(db, names={"en": "Access"}, student_id=student.id,
                                      by_email=ADMIN, start_date=None)
    existing = access.add_member(db, project.id, "existing@school.demo.edu", "teacher", ADMIN)
    db.commit()
    one_page = admin.get(f"/admin/projects/{project.id}/members/invite?mode=one")
    assert 'id="invite-email"' in one_page.text and 'id="invite-list"' not in one_page.text
    list_page = admin.get(f"/admin/projects/{project.id}/members/invite?mode=list")
    assert 'id="invite-list"' in list_page.text and 'id="invite-name"' not in list_page.text
    invited = post(admin, f"/admin/projects/{project.id}/members/invite", {
        "mode": "one", "email": "new@school.demo.edu", "name": "New Teacher",
        "role": "teacher", "lang": "en", "trends": "1",
    })
    assert invited.status_code == 200
    db.expire_all()
    new_member = db.get(ProjectMember, (project.id, "new@school.demo.edu"))
    existing = db.get(ProjectMember, (project.id, existing.email))
    assert new_member.trends_access is True
    assert existing.trends_access is None
    assert charts7.chart_policy(db, project.id)["teacher"] is False
    saved = post(admin, f"/admin/projects/{project.id}/members/{existing.email}/access", {
        "trends_access": "1",
    })
    assert saved.status_code == 303
    db.expire_all()
    assert db.get(ProjectMember, (project.id, existing.email)).trends_access is True
    assert db.get(ProjectMember, (project.id, new_member.email)).trends_access is True


def test_invalid_absence_post_stays_on_round9_page(admin, db):
    student = Student(name="Invalid Absence Learner", class_label="7e")
    db.add(student)
    db.flush()
    project = projects.create_project(db, names={"en": "Absence errors"}, student_id=student.id,
                                      by_email=ADMIN, start_date=None)
    db.commit()
    response = post(admin, f"/admin/projects/{project.id}/absences", {
        "start": "not-a-date", "end": "", "category": "invalid", "note": "Keep me",
    })
    assert response.status_code == 422
    assert 'class="card a9-form-card"' in response.text
    assert 'name="note"' in response.text and 'value="Keep me"' in response.text
    assert "Absences" in response.text


def test_absences_include_holidays_no_lessons_legend_and_status(admin, db, app):
    # "Upcoming" and "Past" both need events on each side of today (Thursday 3 Dec 2026, 17:30 Vilnius).
    app.state.clock = lambda: datetime(2026, 12, 3, 15, 30)
    admin.cookies.set("lang", "en")
    student = Student(name="Calendar Learner", class_label="5e")
    series = HolidaySeries(name="Demo School calendar")
    series.periods.append(HolidayPeriod(name={"en": "Autumn break"},
                                        start=date(2026, 10, 19), end=date(2026, 10, 23)))
    subject = ListItem(kind="subject", labels={"en": "Mathematics"}, position=1)
    db.add_all([student, series, subject])
    db.flush()
    project = projects.create_project(db, names={"en": "Calendar events"}, student_id=student.id,
                                      by_email=ADMIN, start_date=date(2026, 9, 1),
                                      end_date=date(2027, 1, 31), holiday_series_id=series.id)
    stage = Stage(campaign_id=project.id, position=1, name={"en": "Lesson check-in"},
                  start_date=date(2026, 9, 1), end_date=date(2027, 1, 31), periodicity="custom")
    db.add(stage)
    db.flush()
    db.add(NoLesson(stage_id=stage.id, email=ADMIN, day=date(2027, 1, 12),
                    subject_id=subject.id, created_at=datetime(2026, 12, 1, 8)))
    db.add(Absence(start=date(2027, 1, 20), end=date(2027, 1, 21), category="autre",
                   note="Family appointment", created_by=ADMIN, created_by_role="admin",
                   created_at=datetime(2026, 12, 1, 8), student_id=student.id))
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}/absences")
    assert page.status_code == 200
    for text in ("Student absent", "School holiday", "No lesson", "Autumn break",
                 "Mathematics", "Family appointment", "Upcoming", "Past", "View calendar"):
        assert text in page.text
    assert 'class="absence"' in page.text and 'class="holiday"' in page.text
    assert 'class="no-lesson"' in page.text


def test_admin_dates_are_translated_in_each_locale(admin, db):
    student = Student(name="Locale Learner", class_label="5e")
    db.add(student)
    db.flush()
    project = projects.create_project(db, names={"en": "Locale", "fr": "Langue", "lt": "Kalba"},
                                      student_id=student.id, by_email=ADMIN,
                                      start_date=date(2026, 9, 12), end_date=date(2026, 12, 18))
    db.commit()
    # Fix10 D30: one short date family ("12 Sep–18 Dec 2026"), still translated per locale.
    expected = {"en": ("12 Sep–18 Dec 2026",), "fr": ("du 12 sept. au 18 déc. 2026",),
                "lt": ("2026 m. rugs. 12 d.–gruod. 18 d.",)}
    for lang, words in expected.items():
        admin.cookies.set("lang", lang)
        page = admin.get(f"/admin/projects/{project.id}")
        assert page.status_code == 200
        assert all(word in page.text for word in words)
        if lang != "en":
            assert "Sep" not in page.text and "Dec" not in page.text


def test_ready_project_has_progress_actions_and_setup_summary(admin, db, app):
    admin.cookies.set("lang", "en")
    student = Student(name="Ready Learner", class_label="5e")
    person = User(email="ready@school.demo.edu", name="Ready Teacher",
                  first_seen=datetime(2026, 1, 1), last_seen=datetime(2026, 1, 1))
    db.add_all([student, person])
    db.flush()
    project = projects.create_project(db, names={"en": "Ready project"}, student_id=student.id,
                                      by_email=ADMIN, start_date=date(2026, 11, 1),
                                      end_date=date(2026, 12, 31))
    project.status = "running"
    member = access.add_member(db, project.id, person.email, "teacher", ADMIN)
    stage = Stage(campaign_id=project.id, position=1, name={"en": "Weekly check-in"},
                  start_date=date(2026, 11, 1), end_date=date(2026, 12, 31), periodicity="weekly")
    db.add(stage)
    db.flush()
    db.add(StageRespondent(stage_id=stage.id, email=member.email, added_at=datetime(2026, 11, 1)))
    now = app.state.ctx.now()
    db.add(Entry(user_id=person.id, stage_id=stage.id, period_key="2026-W48",
                 observed_on=now.date(), author_role="teacher", answers={},
                 created_at=now, updated_at=now))
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}")
    assert page.status_code == 200
    for text in ("Project status", "submitted", "expected", "questionnaires",
                 "What would you like to do?", "Check completion", "Read submissions",
                 "Open Trends", "Project setup", "People", "Questionnaire", "Schedule"):
        assert text in page.text
    assert '<progress class="a9-meter"' in page.text


def test_settings_save_all_updates_both_dates_and_open_sections(admin, db):
    admin.cookies.set("lang", "en")
    student = Student(name="Settings Learner", class_label="5e")
    db.add(student)
    db.flush()
    project = projects.create_project(db, names={"en": "Before"}, student_id=student.id,
                                      by_email=ADMIN, start_date=None)
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}/settings?open=calendar")
    assert page.status_code == 200
    assert "Save all changes" in page.text and "a9-chevron" in page.text
    assert '<details class="card a9-setting" id="section-calendar" open>' in page.text
    saved = post(admin, f"/admin/projects/{project.id}/settings", {
        "section": "all", "name": "After", "date_mode": "now",
        "start_date": "2027-01-11", "end_date": "2027-03-26",
        "name_en": "After", "name_fr": "Après", "name_lt": "Po",
        "holiday_series_id": "", "public_holidays": "fr",
        "domains_teacher": "school.demo.edu", "domains_parent": "", "domains_student": "",
        "domains_reader": "", "charts_reader": "1",
    })
    assert saved.status_code == 303
    db.expire_all()
    updated = db.get(Campaign, project.id)
    assert (updated.start_date, updated.end_date, updated.public_holidays) == (
        date(2027, 1, 11), date(2027, 3, 26), "fr")
    assert updated.name["en"] == "After"


def test_submissions_filters_and_load_twenty_more(admin, db, app):
    admin.cookies.set("lang", "en")
    student = Student(name="Submission Learner", class_label="5e")
    person = User(email="respondent@school.demo.edu", name="Demo Respondent",
                  first_seen=datetime(2026, 1, 1), last_seen=datetime(2026, 1, 1))
    db.add_all([student, person])
    db.flush()
    project = projects.create_project(db, names={"en": "Submission project"}, student_id=student.id,
                                      by_email=ADMIN, start_date=date(2026, 9, 1),
                                      end_date=date(2026, 12, 31))
    stage = Stage(campaign_id=project.id, position=1, name={"en": "Weekly check-in"},
                  start_date=date(2026, 9, 1), end_date=date(2026, 12, 31), periodicity="weekly")
    db.add(stage)
    db.flush()
    now = app.state.ctx.now()
    for index in range(25):
        db.add(Entry(user_id=person.id, stage_id=stage.id, period_key=f"p-{index}",
                     observed_on=now.date(), author_role="teacher", answers={"answer": index},
                     created_at=now - timedelta(minutes=index), updated_at=now - timedelta(minutes=index)))
    db.commit()
    page = admin.get(f"/admin?project={project.id}&range=last30")
    assert page.status_code == 200
    assert page.text.count('<article id="submission-') == 20
    for text in ("Questionnaire", "Respondent", "Date range", "Status",
                 "Showing 25 submissions", "Load 5 more", "Read submission",
                 "Looking for something else?"):
        assert text in page.text
    more = admin.get(f"/admin?project={project.id}&range=last30&load=40")
    assert more.status_code == 200 and more.text.count('<article id="submission-') == 25
