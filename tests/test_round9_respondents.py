from __future__ import annotations

from datetime import date, datetime

import pytest
from sqlalchemy import select

from app import core9, hierarchy as H, schedules as S
from app.db import (Absence, Campaign, Entry, NoLesson, ProjectMember, Question,
                    Stage, StageRespondent, Student)
from scripts.seed_demo import ANONYMOUS_TEACHER, PEOPLE, TODAY, create_demo
from tests.conftest import csrf
from tests.helpers5 import account


LABELS = {"fr": "Suivi quotidien", "lt": "Kasdienis stebėjimas", "en": "Daily check-in"}
PARENT = "parent.round9@example.org"


@pytest.fixture
def respondent_project(app, db, new_client, login):
    app.state.clock = lambda: datetime(2026, 12, 4, 10, 0)
    user = account(db, PARENT, name="Demo Parent", role="parent", lang="en")
    student = Student(name="Demo Student", class_label="5A")
    db.add(student)
    db.flush()
    project = Campaign(name=LABELS, start_date=date(2026, 12, 1), status="running",
                       final_thanks={}, public_holidays="lt", student_id=student.id)
    db.add(project)
    db.flush()
    stage = Stage(campaign_id=project.id, position=1, name=LABELS,
                  start_date=date(2026, 12, 1), end_date=date(2026, 12, 10),
                  periodicity="daily", school_days_only=False, reminders_on=False,
                  late_days=3, instruction={}, thanks={})
    db.add(stage)
    db.flush()
    category = H.create_category(
        db, project.id,
        labels={"fr": "Apprentissage", "lt": "Mokymasis", "en": "Learning"}, code="A")
    category.description = {"fr": "Repensez à la journée.", "lt": "Pagalvokite apie dieną.",
                            "en": "Think about the day."}
    group = H.create_group(
        db, category,
        labels={"fr": "Autonomie", "lt": "Savarankiškumas", "en": "Independence"}, code="A.1")
    H.select_group(db, stage, group)
    stage.show_categories = stage.show_groups = True
    db.add_all([
        ProjectMember(project_id=project.id, email=PARENT, role="parent",
                      is_admin=False, read_access=True),
        StageRespondent(stage_id=stage.id, email=PARENT),
        Question(key="r9_ready", type="yesno", required=True, position=1,
                 hidden=False,
                 labels={"fr": "Prêt ?", "lt": "Pasiruošę?", "en": "Ready?"},
                 roles=["parent"], stage_id=stage.id, category_id=category.id, group_id=group.id),
        Question(key="r9_note", type="text", required=False, position=2,
                 hidden=False,
                 labels={"fr": "Note", "lt": "Pastaba", "en": "Note"},
                 roles=["parent"], max_length=200, stage_id=stage.id,
                 category_id=category.id, group_id=group.id),
        Question(key="r9_checks", type="checks", required=False, position=3,
                 hidden=False,
                 labels={"fr": "Activités", "lt": "Veiklos", "en": "Activities"},
                 roles=["parent"], stage_id=stage.id, category_id=category.id, group_id=group.id,
                 options=[{"id": "reading", "label": LABELS, "hidden": False},
                          {"id": "outside", "label": LABELS, "hidden": False}]),
    ])
    db.commit()
    client = new_client()
    assert login(client, PARENT, name="Demo Parent").status_code == 303
    assert client.get("/lang/en").status_code == 303
    return client, user, project, stage


def test_incomplete_server_draft_review_links_and_promotion(respondent_project, db):
    client, user, project, stage = respondent_project
    page = client.get(f"/fill/{stage.id}")
    assert page.status_code == 200
    assert "Save progress" in page.text and "Review and submit" in page.text
    assert "Learning" in page.text and "Independence" in page.text
    assert "Think about the day." in page.text
    assert "A · Learning" not in page.text and "A.1 · Independence" not in page.text

    saved = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "1", "r9_note": "Saved before completion",
        "action": "save",
    })
    assert saved.status_code == 303
    draft = core9.load_draft(db, PARENT, stage.id, core9.draft_slot_key(date(2026, 12, 4)))
    assert draft is not None and draft.answers == {"r9_note": "Saved before completion"}

    unresolved = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "1", "action": "review",
    })
    assert unresolved.status_code == 422
    assert "Some required questions" in unresolved.text
    assert f"/fill/{stage.id}?section=1#q-r9_ready" in unresolved.text

    review = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "1", "r9_ready": "no", "action": "review",
    })
    assert review.status_code == 200 and "Submit answers" in review.text
    submitted = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "action": "submit",
    })
    assert submitted.status_code == 303 and "/saved" in submitted.headers["location"]
    entry = db.scalar(select(Entry).where(Entry.stage_id == stage.id, Entry.user_id == user.id))
    assert entry is not None
    assert entry.answers == {"r9_note": "Saved before completion", "r9_ready": False}
    db.expire_all()
    assert core9.load_draft(db, PARENT, stage.id, core9.draft_slot_key(date(2026, 12, 4))) is None
    confirmation = client.get(submitted.headers["location"])
    assert confirmation.status_code == 200 and "23:59" in confirmation.text
    edit = client.get(f"/entries/{entry.id}/edit?section=1")
    assert edit.status_code == 200
    assert "Editing is open until" in edit.text and "23:59" in edit.text
    assert 'data-enhance="edit-markers"' in edit.text and 'data-original="no"' in edit.text


def test_text_prompt_hint_is_rendered_under_the_question(respondent_project, db):
    """Fails before Round 9 prompt hints were threaded into respondent rendering."""
    client, _user, _project, stage = respondent_project
    question = db.scalar(select(Question).where(
        Question.stage_id == stage.id, Question.key == "r9_note"))
    question.prompt_hint = {
        "fr": "Ajoutez uniquement le contexte utile.",
        "lt": "Įrašykite tik naudingą kontekstą.",
        "en": "Only add useful context.",
    }
    db.commit()
    page = client.get(f"/fill/{stage.id}")
    assert page.status_code == 200
    assert '<p class="r9-question-hint">Only add useful context.</p>' in page.text


def test_clearing_all_multi_answer_checkboxes_removes_draft_value(respondent_project, db):
    client, _user, _project, stage = respondent_project
    selected = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "1", "r9_checks": ["reading", "outside"],
        "action": "save",
    })
    assert selected.status_code == 303
    slot = core9.draft_slot_key(date(2026, 12, 4))
    assert core9.load_draft(db, PARENT, stage.id, slot).answers["r9_checks"] == ["reading", "outside"]
    cleared = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "1", "action": "save",
    })
    assert cleared.status_code == 303
    db.expire_all()
    assert "r9_checks" not in core9.load_draft(db, PARENT, stage.id, slot).answers


def test_removed_member_is_denied_every_respondent_and_reader_entry_point(respondent_project, db):
    client, user, project, stage = respondent_project
    entry = Entry(user_id=user.id, stage_id=stage.id, period_key="2026-12-03",
                  observed_on=date(2026, 12, 3), author_role="parent",
                  answers={"r9_ready": True}, created_at=datetime(2026, 12, 3, 9),
                  updated_at=datetime(2026, 12, 3, 9))
    db.add(entry)
    db.commit()
    db.delete(db.get(ProjectMember, (project.id, PARENT)))
    db.commit()
    for path in ("/fill", f"/fill/{stage.id}", "/entries", f"/entries/{entry.id}/view",
                 f"/entries/{entry.id}/edit", "/absences", "/reader", "/reader/entries",
                 "/reader/entries.csv"):
        assert client.get(path).status_code == 403, path


def test_reader_route_uses_project_capability_not_account_role(
        respondent_project, db, new_client, login):
    _parent_client, parent_user, project, stage = respondent_project
    reader_email = "teacher.reader.round9@example.org"
    account(db, reader_email, name="Teacher Reader", role="teacher", lang="en")
    db.add(ProjectMember(project_id=project.id, email=reader_email, role="reader",
                         read_access=True))
    db.add(Entry(user_id=parent_user.id, stage_id=stage.id, period_key="2026-12-03",
                 observed_on=date(2026, 12, 3), author_role="parent",
                 answers={"r9_ready": True}, created_at=datetime(2026, 12, 3, 9),
                 updated_at=datetime(2026, 12, 3, 9)))
    db.commit()
    reader = new_client()
    assert login(reader, reader_email, name="Teacher Reader").status_code == 303
    page = reader.get(f"/reader/entries?project={project.id}&range=all")
    assert page.status_code == 200 and page.context["total"] == 1
    assert "Demo Parent" in page.text


def test_reader_submission_cards_are_compact_and_paginate_by_twenty(
        respondent_project, db):
    """Fails on the former eagerly expanded, endless submission page."""
    client, user, project, stage = respondent_project
    db.add_all([Entry(
        user_id=user.id, stage_id=stage.id, period_key=f"visual6-{index}",
        observed_on=date(2026, 12, 1), author_role="parent",
        answers={"r9_ready": True, "r9_note": f"Note {index}",
                 "r9_checks": ["reading"]},
        created_at=datetime(2026, 12, 1, 8, index % 60),
        updated_at=datetime(2026, 12, 1, 8, index % 60),
    ) for index in range(25)])
    db.commit()
    page = client.get(f"/reader/entries?project={project.id}&range=all")
    assert page.status_code == 200
    assert page.context["total"] == 25 and len(page.context["views"]) == 20
    assert page.text.count('class="card r9-entry-row"') == 20
    assert page.text.count("Read all 3 answers") == 20
    assert "Load 5 more" in page.text      # fix10 R5: the button names how many are left
    assert page.text.count('<details class="card r9-entry-row"') == 20


@pytest.mark.parametrize("code, expected", [
    ("fr", "Absences d’Émile D."),
    ("en", "Émile D.'s absences"),
    ("lt", "Nebuvimai — Émile D."),
])
def test_absence_title_is_grammatical_in_each_locale(
        respondent_project, db, code, expected):
    client, _user, project, _stage = respondent_project
    student = db.get(Student, project.student_id)
    student.name = "Émile Dupont"
    db.commit()
    client.cookies.set("lang", code)
    page = client.get(f"/absences?project={project.id}")
    assert page.status_code == 200 and page.context["absence_title"] == expected


@pytest.mark.parametrize("code, expected", [
    # fix10 D30: one short date family (app/datefmt.py), still in each language's native order
    ("en", "Thu 3 Dec"),
    ("fr", "jeu. 3 déc."),
    ("lt", "Kt, gruod. 3 d."),
])
def test_full_dates_use_each_language_native_order(
        respondent_project, app, code, expected):
    client, _user, _project, _stage = respondent_project
    app.state.clock = lambda: datetime(2026, 12, 3, 10, 0)
    client.cookies.set("lang", code)
    page = client.get("/fill")
    assert page.status_code == 200
    assert page.context["today_text"] == expected


def test_parent_absence_is_audited_and_only_project_admin_can_delete(respondent_project, db):
    client, _user, project, _stage = respondent_project
    created = client.post("/absences", data={
        "csrf_token": csrf(client), "project": str(project.id),
        "start": "2026-12-04", "end": "", "category": "maladie", "note": "Medical appointment",
    })
    assert created.status_code == 303
    absence = db.scalar(select(Absence).where(Absence.student_id == project.student_id))
    assert absence is not None and absence.created_by == PARENT and absence.note == "Medical appointment"
    listing = client.get(f"/absences?project={project.id}")
    assert listing.status_code == 200 and "Demo Parent" in listing.text
    assert f'/absences/{absence.id}/delete' not in listing.text
    # fix10 R3: while the form is open the header "Add an absence" button is hidden (the form is the add action)
    assert "Medical appointment" in listing.text and "Save absence" in listing.text and "Close" in listing.text
    denied = client.post(f"/absences/{absence.id}/delete", data={
        "csrf_token": csrf(client), "project": str(project.id),
    })
    assert denied.status_code == 403
    member = db.get(ProjectMember, (project.id, PARENT))
    member.is_admin = True
    db.commit()
    allowed_page = client.get(f"/absences?project={project.id}")
    assert f'/absences/{absence.id}/delete' in allowed_page.text
    assert f'/absences/{absence.id}/edit?project={project.id}' in allowed_page.text
    edit_page = client.get(f"/absences/{absence.id}/edit?project={project.id}")
    assert edit_page.status_code == 200 and "Edit absence" in edit_page.text
    corrected = client.post(f"/absences/{absence.id}", data={
        "csrf_token": csrf(client), "project": str(project.id),
        "start": "2026-12-05", "end": "2026-12-06", "category": "famille",
        "note": "Family event",
    })
    assert corrected.status_code == 303
    db.expire_all()
    corrected_row = db.get(Absence, absence.id)
    assert (corrected_row.start, corrected_row.end, corrected_row.category, corrected_row.note) == (
        date(2026, 12, 5), date(2026, 12, 6), "famille", "Family event")
    member = db.get(ProjectMember, (project.id, PARENT))
    member.role = "teacher"
    db.commit()
    assert client.get("/absences").status_code == 200
    absence_id = absence.id
    deleted = client.post(f"/absences/{absence.id}/delete", data={
        "csrf_token": csrf(client), "project": str(project.id),
    })
    db.expire_all()
    assert deleted.status_code == 303 and db.get(Absence, absence_id) is None


def test_reader_start_has_no_active_tab_and_submissions_are_real_data(respondent_project, db):
    client, user, project, stage = respondent_project
    db.add(Entry(user_id=user.id, stage_id=stage.id, period_key="2026-12-04",
                 observed_on=date(2026, 12, 4), author_role="parent",
                 answers={"r9_ready": True}, created_at=datetime(2026, 12, 4, 9),
                 updated_at=datetime(2026, 12, 4, 9)))
    db.commit()
    start = client.get(f"/reader?project={project.id}")
    assert start.status_code == 200
    assert "Demo’s follow-up" in start.text and "Read submissions" in start.text
    assert 'aria-current="page"' not in start.text
    submissions = client.get(f"/reader/entries?project={project.id}&range=7")
    assert submissions.status_code == 200
    assert "Daily check-in" in submissions.text and "Demo Parent" in submissions.text
    exported = client.get(f"/reader/entries.csv?project={project.id}&range=7")
    assert exported.status_code == 200 and "Ready?" in exported.text


def test_today_and_reader_heads_stack_the_subtitle_and_reader_cards_have_icons(
        respondent_project, db, new_client, login):
    """Fails on the unwrapped reader subtitle and the unsupported list/chart icon names."""
    parent, _user, project, stage = respondent_project
    today = parent.get(f"/fill?project={project.id}")
    start = parent.get(f"/reader?project={project.id}")
    assert today.status_code == start.status_code == 200
    assert '<header class="page-head9"><div class="page-head9-copy"><h1>' in today.text
    assert '<header class="page-head9"><div class="page-head9-copy"><h1>' in start.text
    assert 'class="r9-choice-glyph list"' in start.text
    assert 'class="r9-choice-glyph chart"' in start.text

    student_email = "student.head.round9@example.org"
    account(db, student_email, name="Demo Student", role="student", lang="en")
    db.add(ProjectMember(project_id=project.id, email=student_email, role="student",
                         is_admin=False, read_access=False))
    db.add(StageRespondent(stage_id=stage.id, email=student_email))
    db.commit()
    student = new_client()
    assert login(student, student_email, name="Demo Student").status_code == 303
    student.cookies.set("lang", "en")
    student_today = student.get(f"/fill?project={project.id}")
    assert student_today.status_code == 200
    assert '<header class="page-head9"><div class="page-head9-copy"><h1>' in student_today.text


def test_project_switcher_prioritises_fill_and_opens_reader_start(
        respondent_project, db, new_client, login):
    parent, _user, project, _stage = respondent_project
    parent_switcher = parent.get("/projects")
    assert parent_switcher.status_code == 200
    assert f'href="/fill?project={project.id}"' in parent_switcher.text
    selected = (f"<summary><span>{LABELS['en']}</span>"
                f"<small>Demo S. · 5A</small>")
    for path in ("/fill", "/entries", f"/absences?project={project.id}"):
        page = parent.get(path)
        assert page.status_code == 200, path
        assert selected in page.text and "My projects</span>" not in page.text
    reader_email = "reader.round9@example.org"
    account(db, reader_email, name="Demo Reader", role="reader", lang="en")
    db.add(ProjectMember(project_id=project.id, email=reader_email, role="reader",
                         is_admin=False, read_access=True))
    db.commit()
    reader = new_client()
    assert login(reader, reader_email, name="Demo Reader").status_code == 303
    assert reader.get("/lang/en").status_code == 303
    for path in ("/", "/projects"):
        landing = reader.get(path, follow_redirects=False)
        assert landing.status_code == 303, path
        assert landing.headers["location"] == f"/reader?project={project.id}"
    start = reader.get(f"/reader?project={project.id}")
    assert start.status_code == 200 and selected in start.text

    second_student = Student(name="Second Learner", class_label="6B")
    db.add(second_student)
    db.flush()
    second = Campaign(name={"en": "Second reader project"}, start_date=date(2026, 12, 1),
                      status="running", final_thanks={}, student_id=second_student.id)
    db.add(second)
    db.flush()
    db.add(ProjectMember(project_id=second.id, email=reader_email, role="reader",
                         is_admin=False, read_access=True))
    db.commit()
    catalog = reader.get("/projects", follow_redirects=False)
    assert catalog.status_code == 200
    assert LABELS["en"] in catalog.text and "Second reader project" in catalog.text


def test_dateless_draft_project_does_not_crash_respondent_or_reader_paths(
        respondent_project, db):
    client, _user, _project, _stage = respondent_project
    dateless = Campaign(name={"fr": "Brouillon", "lt": "Juodraštis", "en": "Draft"},
                        start_date=None, status="draft", final_thanks={}, public_holidays="lt")
    db.add(dateless)
    db.flush()
    db.add(ProjectMember(project_id=dateless.id, email=PARENT, role="parent",
                         is_admin=False, read_access=True))
    db.commit()
    today = client.get(f"/fill?project={dateless.id}")
    assert today.status_code == 200
    # Draft projects are deliberately absent from reader destinations, but
    # their nullable date must not crash project discovery or sorting.
    reader = client.get(f"/reader?project={dateless.id}")
    assert reader.status_code == 403


def test_no_lesson_requires_confirmation_and_has_working_undo(app, db, new_client, login):
    app.state.clock = lambda: datetime.combine(TODAY, datetime.min.time()).replace(hour=10)
    seeded = create_demo(app)
    db.expire_all()
    project = db.get(Campaign, seeded["project_id"])
    stage = next(row for row in project.stages
                 if (row.name or {}).get("en") == "Teacher questionnaire per lesson")
    expected = S.open_days(db, stage, ANONYMOUS_TEACHER, TODAY)
    if not expected:
        candidates = [item for email, subject_id in S.participant_rows(db, stage)
                      if email == ANONYMOUS_TEACHER
                      for item in S.expected_days(db, stage, email, stage.start_date, TODAY, subject_id)
                      if TODAY <= item.possible_until and S.entry_for(db, item) is not None
                      and S.no_lesson_for(db, item) is None]
        assert candidates
        db.delete(S.entry_for(db, candidates[-1]))
        db.commit()
        expected = S.open_days(db, stage, ANONYMOUS_TEACHER, TODAY, candidates[-1].subject_id)
    lesson = expected[0]
    client = new_client()
    names = {email: name for email, name, _role in PEOPLE}
    assert login(client, ANONYMOUS_TEACHER, name=names[ANONYMOUS_TEACHER]).status_code == 303
    assert client.get("/lang/en").status_code == 303
    payload = {"csrf_token": csrf(client), "day": lesson.day.isoformat(),
               "subject_id": str(lesson.subject_id)}
    confirmation = client.post(f"/fill/{stage.id}/no-lesson", data=payload)
    assert confirmation.status_code == 200
    assert "no longer count toward expected completion" in confirmation.text
    assert db.scalar(select(NoLesson).where(NoLesson.stage_id == stage.id,
                                            NoLesson.day == lesson.day)) is None
    marked = client.post(f"/fill/{stage.id}/no-lesson", data={**payload, "confirm": "1"})
    assert marked.status_code == 303
    row = db.scalar(select(NoLesson).where(NoLesson.stage_id == stage.id,
                                           NoLesson.day == lesson.day))
    assert row is not None
    today = client.get(marked.headers["location"])
    assert today.status_code == 200 and "Undo" in today.text
    undone = client.post(f"/fill/{stage.id}/no-lesson/undo", data=payload)
    assert undone.status_code == 303
    db.expire_all()
    assert db.scalar(select(NoLesson).where(NoLesson.stage_id == stage.id,
                                            NoLesson.day == lesson.day)) is None


def test_today_recent_card_shows_a_localized_day_not_an_iso_date():
    """The Recent card on Today uses the localized day text (sheet 05), never a raw ISO date."""
    from pathlib import Path
    template = (Path(__file__).resolve().parents[1] / "app/templates/user9/today.html").read_text(encoding="utf-8")
    assert "recent.day.isoformat()" not in template and "{{ recent_text }}" in template


def test_ungrouped_questions_before_categories_form_a_general_section():
    """Fails on visual6, which named that section after the questionnaire itself."""
    from app.routes_user9 import _sectionize
    t = {"r9r.section.general": "General", "r9r.section.questions": "Questions"}.get
    q = {"type": "text", "key": "note", "id": 1, "required": False, "labels": {"en": "Note"}, "label": {"en": "Note"}}
    cat = {"type": "r8_category", "label": {"en": "A · Learning"}, "description": {}}
    sections = _sectionize([q, cat, {**q, "key": "n2"}], "en", t, "Daily parent questionnaire")
    assert [s["name"] for s in sections] == ["General", "Learning"]
    only = _sectionize([q], "en", t, "Daily parent questionnaire")
    assert [s["name"] for s in only] == ["Daily parent questionnaire"]
