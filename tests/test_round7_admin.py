"""Round-7 administrator screens: approved sheets 34–37, 39, and 42–44."""
from datetime import date, datetime
from pathlib import Path
import re

from sqlalchemy import select

from baltcore_auth import Account

from app import campaigns as C
from app import lists
from app import schedules as S
from app.db import ProjectMember, ProjectTeacherSubject, Question, ScheduleVersion, Stage
from tests.admin5_fixtures import SAM, post, world  # noqa: F401
from tests.helpers5 import account, campaign
from tests.helpers_round9 import only_round9_scripts


ROOT = Path(__file__).parents[1]


def _question(db, key: str) -> Question:
    db.expire_all()
    return db.scalar(select(Question).where(Question.key == key))


def _scale_form(q: Question, **over):
    data = {
        "key": q.key,
        "label_fr": (q.labels or {}).get("fr", ""),
        "label_lt": (q.labels or {}).get("lt", ""),
        "label_en": (q.labels or {}).get("en", ""),
        "roles_shown": "1",
        "roles": ["teacher"],
        "min": str(q.min),
        "max": str(q.max),
        "min_label_fr": "",
        "min_label_lt": "",
        "min_label_en": "",
        "max_label_fr": "",
        "max_label_lt": "",
        "max_label_en": "",
    }
    data.update(over)
    return data


def _only_altcha_scripts(html: str) -> bool:
    return only_round9_scripts(html)


def test_settings_sections_are_collapsed_and_error_section_opens(admin):
    page = admin.get("/admin/settings")
    assert page.status_code == 200
    assert page.text.count('class="card settings-details') >= 8
    assert not re.search(r'<details class="card settings-details[^>]*\sopen(?:\s|>)', page.text)

    bad = post(admin, "/admin/settings/recipients", {"email": "not-an-email", "lang": "fr"})
    assert bad.status_code == 422
    assert re.search(r'<details class="card settings-details[^>]*sec-error[^>]*\sopen(?:\s|>)', bad.text)
    assert "Erreur à corriger" in bad.text
    assert 'aria-invalid="true"' in bad.text


def test_projects_show_round9_questionnaire_counts_and_summary_link(admin, world, db):
    s2, s3 = world["s2"], world["s3"]
    s3.start_date = date(2027, 1, 10)
    db.commit()

    listing = admin.get("/admin/projects")
    assert listing.status_code == 200
    assert "Projets" in listing.text
    row = next(item for item in listing.context["rows"] if item["project"].id == world["c"].id)
    assert row["questionnaires"] == len(world["c"].stages)
    project = admin.get(f"/admin/projects/{world['c'].id}")
    assert project.status_code == 200
    assert 'id="questionnaires"' in project.text
    assert f'href="/admin/projects/{world["c"].id}/questionnaires"' in project.text   # Round 10: card → list
    # Fix10: the Questionnaires card summarises the schedules ("Quotidien et hebdomadaire").
    assert "hebdomadaire" in project.text.lower()
    assert "Suivi hebdomadaire" not in listing.text and "Bilan" not in listing.text
    assert "chevauche le n° 2" not in project.text
    assert f'/admin/stages/{s3.id}/move' not in project.text


def test_custom_questionnaire_form_creates_personal_schedule(admin, app, db):
    app.state.clock = lambda: datetime(2027, 1, 14, 10)
    account(db, SAM, "Sam Lee")
    subject = lists.items(db, lists.SUBJECT)[0]
    S.set_teacher_subjects(db, SAM, [subject.id], admin=True)
    project, _ = campaign(db, "Planning", date(2027, 2, 1), [], status="draft")
    db.add(ProjectMember(project_id=project.id, email=SAM, role="teacher",
                         added_by="test-fixture"))
    S.set_teacher_subjects(db, SAM, [subject.id], admin=True, project_id=project.id)
    db.commit()
    form = {
        "name_fr": "Planning personnalisé",
        "name_lt": "",
        "name_en": "",
        "instruction_fr": "",
        "instruction_lt": "",
        "instruction_en": "",
        "thanks_fr": "",
        "thanks_lt": "",
        "thanks_en": "",
        "start_date": "2027-02-01",
        "end_date": "2027-02-28",
        "periodicity": "custom",
        "reminders_on": "1",
        "late_days": "3",
        "max_reminders": "2",
        "respondents": [SAM],
        "schedule_count": "1",
        "schedule_0_email": SAM,
        "schedule_0_subject_id": str(subject.id),
        "schedule_0_time_mode": "afternoon",
        "schedule_0_exact_time": "",
        "schedule_0_reminder_delay": "2",
    }
    invalid = post(admin, f"/admin/projects/{project.id}/stages", form)
    assert invalid.status_code == 422
    assert "Personnalisé" in invalid.text
    assert 'name="schedule_0_weekdays"' in invalid.text
    assert 'name="schedule_0_effective_from"' not in invalid.text
    assert "Rattrapage possible pendant" in invalid.text
    assert "Rappels max" in invalid.text

    form["schedule_0_weekdays"] = ["0", "2"]
    saved = post(admin, f"/admin/projects/{project.id}/stages", form)
    assert saved.status_code == 303
    stage = db.scalar(select(Stage).where(Stage.campaign_id == project.id))
    version = db.scalar(select(ScheduleVersion).where(ScheduleVersion.stage_id == stage.id))
    assert (stage.periodicity, stage.late_days, stage.max_reminders) == ("custom", 3, 2)
    assert version.weekdays == [0, 2] and version.time_mode == "afternoon"
    assert version.effective_from == stage.start_date

    current, (current_stage,) = campaign(db, "Planning en cours", date(2027, 1, 11), [{
        "start": date(2027, 1, 11), "end": date(2027, 1, 22), "per": "custom",
        "resp": [SAM], "questions": [{"key": "planning_current"}],
    }])
    db.add(ProjectMember(project_id=current.id, email=SAM, role="teacher",
                         added_by="test-fixture"))
    db.add(ProjectTeacherSubject(project_id=current.id, email=SAM,
                                 subject_id=subject.id, position=1))
    db.flush()
    S.save_schedule(db, current_stage, SAM, subject.id,
                    {"weekdays": [0, 2], "time_mode": "morning", "reminder_delay": 1},
                    date(2027, 1, 14), existing_stage=False, role="teacher")
    db.commit()
    listing = admin.get("/admin/projects")
    row = next(item for item in listing.context["camps"] if item["id"] == current.id)
    assert "jour" in row["rate_txt"] and "réponse" not in row["rate_txt"]

    edit = admin.get(f"/admin/stages/{stage.id}?section=schedule")
    assert edit.status_code == 200
    assert 'name="effective_from"' in edit.text
    assert "En vigueur à partir du" in edit.text
    assert "historique" not in edit.text.lower()
    assert 'src="/static/js/q9.js"' in edit.text
    assert not re.search(r"<script(?![^>]+src=)", edit.text)


def test_users_subject_chips_and_inline_editor_persist(admin, world, db):
    subjects = lists.items(db, lists.SUBJECT)[:2]
    S.set_teacher_subjects(db, SAM, [subjects[0].id], admin=True)
    db.commit()
    acc = db.scalar(select(Account).where(Account.email == SAM))

    page = admin.get(f"/admin/teachers?subjects={acc.id}")
    assert page.status_code == 200
    assert "Inviter" in page.text and '<summary>?</summary>' in page.text
    assert lists.label(subjects[0], "fr") in page.text
    assert 'class="subject-edit-row"' in page.text
    assert page.text.count('name="subject_ids"') >= 2

    saved = post(admin, f"/admin/teachers/{SAM}/subjects",
                 {"subject_ids": [str(subjects[1].id), str(subjects[0].id)]})
    assert saved.status_code == 303
    assert S.teacher_subject_ids(db, SAM) == [subjects[1].id, subjects[0].id]


def test_admin_layout_receives_round7_navigation_context(admin, world):
    page = admin.get("/admin/projects")
    assert page.status_code == 200
    nav = page.context["nav7"]
    assert [tab["id"] for tab in nav["management_tabs"]] == [
        "projects", "summary", "users", "absences", "settings"
    ]
    assert "Gestion :" not in page.text
    layout = (ROOT / "app/templates/admin5/_layout.html").read_text()
    assert '{% include "_nav7.html"' in layout


def test_indicator_picker_is_in_question_editor_and_scale_link_errors(admin, world, db):
    question = _question(db, "bilan_hum")
    target = _question(db, "humeur_init")
    edit = admin.get(f"/admin/questions/{question.id}/edit")
    assert edit.status_code == 200
    # Round 10: "Linked questions" section; candidates are listed in the "Link similar question" dialog.
    assert "Questions liées" in edit.text and 'value="link_open"' in edit.text
    assert 'name="min"' in edit.text and 'name="max"' in edit.text
    picker = admin.get(f"/admin/questions/{question.id}/edit?link=1")
    assert f'name="link_pick" value="{target.id}"' in picker.text

    linked = post(admin, f"/admin/questions/{question.id}",
                  _scale_form(question, indicator_id=str(target.id)))
    assert linked.status_code == 303
    assert _question(db, "bilan_hum").link_key is not None   # Round 10: link groups are the only link model
    linked_page = admin.get(f"/admin/questions/{question.id}/edit")
    assert 'name="unlink"' in linked_page.text
    assert f'value="{target.id}"' in linked_page.text

    rejected = post(admin, f"/admin/questions/{question.id}", _scale_form(question, max="10"))
    assert rejected.status_code == 422
    assert 'class="alert danger"' in rejected.text
    assert 'name="unlink"' in rejected.text
    assert 'name="max" value="10"' in rejected.text
    assert (_question(db, "bilan_hum").min, _question(db, "bilan_hum").max) == (1, 5)
    assert admin.get(f"/admin/questions/{question.id}/indicator").status_code == 404


def test_chart_data_and_admin_tables_have_mobile_fallbacks(admin, world):
    charts = admin.get(f"/admin/projects/{world['c'].id}/charts?lens=roles&period=all")
    assert charts.status_code == 200
    assert "Afficher les données" in charts.text
    assert 'class="table-wrap chart-data-desktop"' in charts.text
    assert 'class="chart-data-mobile"' in charts.text
    assert "· n " in charts.text or "Aucune réponse" in charts.text

    projects = admin.get("/admin/projects")
    project = admin.get(f"/admin/projects/{world['c'].id}")
    users = admin.get("/admin/teachers")
    assert 'class="a9-project-grid"' in projects.text
    assert 'class="a9-hub-grid"' in project.text
    assert 'class="data teachers teachers5"' in users.text
    assert 'class="a9-summary-grid"' in project.text
    assert all(_only_altcha_scripts(r.text) for r in (projects, project, users, charts))

    css = (ROOT / "app/static/r5-admin.css").read_text()
    assert "@media (max-width: 480px)" in css
    assert "table.r7-card-table" in css and "content: attr(data-label)" in css
    assert ".r7-timeline-mobile" in css
    assert "@media (max-width: 720px)" in css
    assert ".chart-data-desktop { display: none; }" in css
    r9_css = (ROOT / "app/static/admin9.css").read_text()
    assert "@media(max-width:760px)" in r9_css
    assert ".a9-project-grid" in r9_css and ".a9-hub-grid" in r9_css
    assert ".chart-data-mobile { display: flex" in css
    assert ".viz-scroll { overflow-x: auto; }" in css
