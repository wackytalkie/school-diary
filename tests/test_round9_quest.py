from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select

from app.db import (Campaign, ProjectMember, Question, QuestionCategory,
                    QuestionGroup, Setting, Stage, StageRespondent, Student)
from tests.conftest import ADMIN, csrf


def _labels(value: str) -> dict[str, str]:
    return {"fr": value, "lt": value, "en": value}


def new_project(db, *, start: date | None = None) -> Campaign:
    student = Student(name="Demo Learner", class_label="5e")
    db.add(student)
    db.flush()
    project = Campaign(name=_labels("Demo Project"), start_date=start, status="draft",
                       final_thanks={}, public_holidays="lt", student_id=student.id)
    db.add(project)
    db.flush()
    return project


def add_stage(db, project: Campaign) -> Stage:
    stage = Stage(campaign_id=project.id, position=1, name=_labels("Check-in"),
                  start_date=date(2027, 1, 1), end_date=date(2027, 1, 31),
                  periodicity="daily", school_days_only=True, reminders_on=True,
                  instruction={}, thanks={})
    db.add(stage)
    db.flush()
    return stage


def _owner(new_client, login):
    client = new_client()
    assert login(client, ADMIN, name="Demo Owner").status_code == 303
    client.cookies.set("lang", "en")
    return client


def test_dateless_draft_can_open_path_and_start_guided_without_members(
        app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=None)
    db.commit()

    page = client.get(f"/admin/projects/{project.id}/questionnaires/new")
    assert page.status_code == 200
    assert "Create questionnaire" in page.text
    editor = client.get(f"/admin/projects/{project.id}/edit")
    assert editor.status_code == 200
    overview = client.get(f"/admin/projects/{project.id}")
    assert overview.status_code == 200

    response = client.post(f"/admin/projects/{project.id}/questionnaires/new", data={
        "csrf_token": csrf(client), "mode": "guided",
    })
    assert response.status_code == 303 and response.headers["location"].endswith("/setup/1")
    stage_id = int(response.headers["location"].split("/")[-3])
    db.expire_all()
    stage = db.get(Stage, stage_id)
    assert stage.setup_state == "draft" and stage.wizard_step == 1
    assert project.start_date is None

    continued = client.post(f"/admin/stages/{stage_id}/setup/1", data={
        "csrf_token": csrf(client), "name": "Weekly check-in",
        "periodicity": "weekly", "action": "continue",
    })
    assert continued.status_code == 303 and continued.headers["location"].endswith("/setup/2")


def test_manual_path_picker_opens_round9_editor_and_structure_library(
        app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    db.commit()

    started = client.post(f"/admin/projects/{project.id}/questionnaires/new", data={
        "csrf_token": csrf(client), "mode": "manual",
    })
    assert started.status_code == 303
    stage_id = int(started.headers["location"].rsplit("/", 1)[-1])
    db.expire_all()
    assert db.get(Setting, f"r9q.stage.{stage_id}").value == "manual"

    editor = client.get(started.headers["location"])
    assert editor.status_code == 200
    assert "Manual editor" in editor.text and "Add question" in editor.text
    library = client.get(f"/admin/projects/{project.id}/questionnaire-structure")
    assert library.status_code == 200
    assert "Categories and groups" in library.text


@pytest.mark.parametrize("qtype, needle", [
    ("scale", 'name="min"'),
    ("change", "symmetric five-point change scale"),
    ("number", 'name="unit_key"'),
    ("yesno", "Yes / No"),
    ("choice", 'name="opt_label_en"'),
    ("text", 'name="text_size"'),
])
def test_each_round9_question_form_has_common_and_type_specific_controls(
        app, db, new_client, login, qtype, needle):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    db.add(Setting(key=f"r9q.stage.{stage.id}", value="manual"))
    db.commit()

    page = client.get(f"/admin/stages/{stage.id}/questions/new?type={qtype}")
    assert page.status_code == 200
    assert needle in page.text
    # Round 10: the free-text link key left the form (links = "Linked questions" section, chart types only).
    for field in ('name="roles"', 'name="placement"', 'name="required"',
                  'name="translation_fr"',
                  'name="translation_lt"', 'name="translation_en"'):
        assert field in page.text


def test_wizard_structure_schedule_back_and_save_exit_are_server_side(
        app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=None)
    stage = add_stage(db, project)
    stage.setup_state = "draft"
    stage.wizard_step = 3
    stage.periodicity = "weekly"
    db.add(Setting(key=f"r9q.stage.{stage.id}", value="guided"))
    question = Question(key="participation", type="scale", required=True,
                        position=1, hidden=False, stage_id=stage.id,
                        labels=_labels("Participation"), roles=["teacher"],
                        min=0, max=4, allow_na=True)
    db.add(question)
    db.commit()

    structured = client.post(f"/admin/stages/{stage.id}/setup/3", data={
        "csrf_token": csrf(client), "action": "continue",
        "category_name": "Learning", "group_name": "During lessons",
        "question_ids": str(question.id),
    })
    assert structured.status_code == 303 and structured.headers["location"].endswith("/setup/4"), structured.text
    db.expire_all()
    category = db.scalar(select(QuestionCategory).where(
        QuestionCategory.project_id == project.id))
    assert category is not None and category.labels["en"] == "Learning"
    assert db.scalar(select(QuestionGroup))
    assert question.category_id is not None and question.group_id is not None

    scheduled = client.post(f"/admin/stages/{stage.id}/setup/4", data={
        "csrf_token": csrf(client), "action": "continue",
        "start_date": "2027-01-04", "end_date": "2027-02-28",
        "weekday": "4", "late_days": "1", "reminders_on": "1",
    })
    assert scheduled.status_code == 303 and scheduled.headers["location"].endswith("/setup/5")
    db.expire_all()
    # Round 12: "weekday" is the weekly due day, it no longer moves the start date to that weekday
    assert stage.start_date == date(2027, 1, 4) and stage.due_weekday == 4
    assert stage.campaign.start_date == date(2027, 1, 4)
    assert stage.reminders_on is True and stage.late_days == 1

    back = client.post(f"/admin/stages/{stage.id}/setup/5", data={
        "csrf_token": csrf(client), "action": "back",
    })
    assert back.status_code == 303 and back.headers["location"].endswith("/setup/4")
    saved = client.post(f"/admin/stages/{stage.id}/setup/4", data={
        "csrf_token": csrf(client), "action": "save_exit",
        "start_date": "2027-01-08", "end_date": "2027-02-28",
    })
    assert saved.status_code == 303 and saved.headers["location"].endswith(f"/admin/projects/{project.id}")


def test_question_form_persists_current_language_link_key_and_na(
        app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    db.add(Setting(key=f"r9q.stage.{stage.id}", value="manual"))
    db.commit()

    response = client.post(f"/admin/stages/{stage.id}/questions", data={
        "csrf_token": csrf(client), "type": "scale", "key": "focus",
        "label_en": "How focused was the learner?", "min": "0", "max": "4",
        "min_label_en": "Not at all", "max_label_en": "Consistently",
        "roles_shown": "1", "roles": "teacher", "required": "1",
        "allow_na_shown": "1", "allow_na": "1", "placement": "questionnaire",
        "link_key": "focus_across_roles",
    })
    assert response.status_code == 303
    db.expire_all()
    question = db.scalar(select(Question).where(Question.key == "focus"))
    assert question.labels["en"] == "How focused was the learner?"
    # Round 10: links only through link groups — a posted (removed) link_key field is ignored.
    assert question.link_key is None
    assert question.allow_na is True and question.required is True

    text_response = client.post(f"/admin/stages/{stage.id}/questions", data={
        "csrf_token": csrf(client), "type": "text", "key": "note",
        "label_en": "Add a short note", "roles_shown": "1",
        "roles": "teacher", "placement": "questionnaire",
        "text_size": "short",
    })
    assert text_response.status_code == 303
    db.expire_all()
    text_question = db.scalar(select(Question).where(Question.key == "note"))
    assert text_question.max_length == 500


def test_manual_move_and_undo_work_without_javascript(app, db, new_client, login):
    from app import hierarchy as H

    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    category = H.create_category(db, project.id, labels={
        "fr": "Learning", "lt": "Learning", "en": "Learning"})
    group = H.create_group(db, category, labels={
        "fr": "Lessons", "lt": "Lessons", "en": "Lessons"})
    question = Question(key="note", type="text", required=False, position=1,
                        hidden=False, labels={"fr": "Note", "lt": "Note", "en": "Note"},
                        stage_id=stage.id, roles=["teacher"], max_length=5000)
    db.add(question)
    db.commit()

    moved = client.post(f"/admin/questions/{question.id}/move-to", data={
        "csrf_token": csrf(client), "placement": f"group:{group.id}",
    })
    assert moved.status_code == 303 and "moved=" in moved.headers["location"]
    db.expire_all()
    assert (question.category_id, question.group_id) == (category.id, group.id)

    undone = client.post(f"/admin/questions/{question.id}/move-to", data={
        "csrf_token": csrf(client), "placement": "questionnaire",
    })
    assert undone.status_code == 303
    db.expire_all()
    assert question.category_id is None and question.group_id is None


def test_manual_move_notice_ignores_question_from_another_project(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    other_project = new_project(db, start=date(2027, 1, 1))
    other_stage = add_stage(db, other_project)
    foreign = Question(key="private_wording", type="text", required=False, position=1,
                       hidden=False, labels={"fr": "Secret", "lt": "Secret", "en": "Private wording"},
                       stage_id=other_stage.id, roles=["teacher"], max_length=5000)
    db.add(foreign)
    db.commit()

    response = client.get(f"/admin/stages/{stage.id}?moved={foreign.id}")
    assert response.status_code == 200
    assert response.context["moved_question"] is None
    assert "Private wording" not in response.text and "Secret" not in response.text


def test_review_uses_core_launch_readiness_and_does_not_block_authoring(
        app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=None)
    stage = add_stage(db, project)
    stage.setup_state = "draft"
    stage.wizard_step = 5
    db.commit()

    blocked = client.post(f"/admin/stages/{stage.id}/setup/5", data={
        "csrf_token": csrf(client), "action": "create", "launch_choice": "launch",
    })
    assert blocked.status_code == 422 and "Not ready to launch" in blocked.text

    member = ProjectMember(project_id=project.id, email="teacher@example.org",
                           role="teacher", is_admin=False, read_access=False,
                           added_by=ADMIN)
    # Round 13: a questionnaire without questions cannot be launched either.
    db.add_all([member, StageRespondent(stage_id=stage.id, email=member.email),
                Question(key="launch_ready", type="scale", required=True, position=1, hidden=False,
                         labels=_labels("Focus"), roles=["teacher"], min=0, max=4, stage_id=stage.id)])
    project.start_date = date(2027, 1, 1)
    db.commit()
    launched = client.post(f"/admin/stages/{stage.id}/setup/5", data={
        "csrf_token": csrf(client), "action": "create", "launch_choice": "launch",
    })
    assert launched.status_code == 303
    db.expire_all()
    assert stage.setup_state == "ready"
    assert project.status in ("scheduled", "running")


def test_existing_stage_without_marker_uses_round9_and_keep_as_draft_stays_draft(
        app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    stage.setup_state = "draft"
    stage.wizard_step = 5
    db.commit()

    editor = client.get(f"/admin/stages/{stage.id}")
    assert editor.status_code == 200
    assert "Manual editor" in editor.text
    assert "Respondents &amp; frequency" in editor.text
    kept = client.post(f"/admin/stages/{stage.id}/setup/5", data={
        "csrf_token": csrf(client), "action": "create", "launch_choice": "draft",
    })
    assert kept.status_code == 303
    db.expire_all()
    assert stage.setup_state == "draft"
    assert "Draft" in client.get(f"/admin/stages/{stage.id}").text


def test_schedule_reminder_holidays_and_structure_descriptions_persist(
        app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    category = QuestionCategory(project_id=project.id, position=1,
                                labels=_labels("Learning"), direction="better")
    db.add(category)
    db.commit()

    saved = client.post(f"/admin/stages/{stage.id}/setup/4", data={
        "csrf_token": csrf(client), "action": "save_exit",
        "start_date": "2027-01-01", "end_date": "2027-01-31",
        "reminders_on": "1", "reminder_time": "15:25", "school_breaks": "include",
    })
    assert saved.status_code == 303
    db.expire_all()
    assert stage.reminder_time == "15:25" and stage.school_days_only is False

    described = client.post(
        f"/admin/projects/{project.id}/questionnaire-structure/category/{category.id}",
        data={"csrf_token": csrf(client), "label_fr": "Apprentissage",
              "label_lt": "Mokymasis", "label_en": "Learning",
              "description_fr": "Description", "description_lt": "Aprašymas",
              "description_en": "Description", "direction": "better"})
    assert described.status_code == 303
    db.expire_all()
    assert category.description == {"fr": "Description", "lt": "Aprašymas",
                                    "en": "Description"}


def test_long_questionnaire_and_structure_library_collapse_without_javascript(
        app, db, new_client, login):
    """Fails on the former endless editor/library lists."""
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    category = QuestionCategory(project_id=project.id, position=1,
                                labels=_labels("Learning"), direction="better")
    db.add(category)
    db.flush()
    group = QuestionGroup(category_id=category.id, position=1,
                          labels=_labels("Lessons"), direction="better")
    db.add(group)
    db.flush()
    db.add_all([Question(
        key=f"long_{index}", type="text", required=False, position=index,
        hidden=False, labels=_labels(f"Question {index}"), roles=["teacher"],
        max_length=500, stage_id=stage.id, category_id=category.id, group_id=group.id,
    ) for index in range(1, 17)])
    # fix10: a short library opens fully (admin-23); the library is long once it has
    # more than 12 groups, so the collapse check needs a long library.
    db.add_all([QuestionGroup(category_id=category.id, position=index,
                              labels=_labels(f"Extra {index}"), direction="better")
                for index in range(2, 15)])
    db.commit()

    editor = client.get(f"/admin/stages/{stage.id}")
    library = client.get(f"/admin/projects/{project.id}/questionnaire-structure")
    assert editor.status_code == library.status_code == 200
    assert 'class="q9-tree-section"' in editor.text
    assert 'class="q9-tree-section" open' not in editor.text
    assert "Collapse all" in editor.text and "Expand all" in editor.text
    assert 'class="q9-library-section"' in library.text
    assert 'class="q9-library-section" open' not in library.text


def test_na_preview_has_one_relation_control_and_tracks_saved_state(
        app, db, new_client, login):
    """Fails when N/A was always shown and controlled by duplicate checkboxes."""
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    db.commit()
    blank = client.get(f"/admin/stages/{stage.id}/questions/new?type=scale")
    assert blank.text.count('name="allow_na"') == 1
    assert "Offer" in blank.text and "(N/A)" in blank.text
    assert 'class="na"' in blank.text
    assert 'class="na q9-na-hidden"' not in blank.text

    saved = client.post(f"/admin/stages/{stage.id}/questions", data={
        "csrf_token": csrf(client), "type": "scale", "key": "focus_na",
        "label_en": "Focus", "roles_shown": "1", "roles": "teacher",
        "placement": "questionnaire", "min": "0", "max": "4",
        "allow_na_shown": "1",
    })
    assert saved.status_code == 303
    question = db.scalar(select(Question).where(Question.key == "focus_na"))
    edit = client.get(f"/admin/questions/{question.id}/edit")
    assert edit.text.count('name="allow_na"') == 1
    assert 'class="na q9-na-hidden"' in edit.text


def test_review_never_claims_ready_when_schedule_has_zero_expected_submissions(
        app, db, new_client, login):
    """Fails on review pages that trusted structural readiness alone."""
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 2))  # Saturday only.
    project.end_date = date(2027, 1, 2)
    stage = add_stage(db, project)
    stage.start_date = stage.end_date = date(2027, 1, 2)
    stage.setup_state = "draft"
    stage.wizard_step = 5
    db.add_all([
        ProjectMember(project_id=project.id, email="teacher.zero@example.org",
                      role="teacher", is_admin=False, read_access=False, added_by=ADMIN),
        StageRespondent(stage_id=stage.id, email="teacher.zero@example.org"),
        Question(key="zero_expected", type="scale", required=True, position=1,
                 hidden=False, labels=_labels("Focus"), roles=["teacher"],
                 min=0, max=4, stage_id=stage.id),
    ])
    db.commit()
    page = client.get(f"/admin/stages/{stage.id}/setup/5")
    assert page.status_code == 200
    assert "Ready to launch" not in page.text
    assert "No dates or no expected submission in its schedule" in page.text     # Round 13 shared text
    # fix10 D30: one short date family (app/datefmt.py).
    assert "2 Jan 2027" in page.text and ">2027-01-02<" not in page.text


def test_text_prompt_hint_persists_on_question(app, db, new_client, login):
    """Fails before the nullable prompt_hint field and migration existed."""
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    db.commit()
    saved = client.post(f"/admin/stages/{stage.id}/questions", data={
        "csrf_token": csrf(client), "type": "text", "key": "hinted_note",
        "label_en": "Anything else?", "prompt_hint_en": "Only add useful context.",
        "roles_shown": "1", "roles": "teacher", "placement": "questionnaire",
        "text_size": "short",
    })
    assert saved.status_code == 303
    db.expire_all()
    question = db.scalar(select(Question).where(Question.key == "hinted_note"))
    assert question.prompt_hint == {"fr": "", "lt": "", "en": "Only add useful context."}


def test_editor_has_no_duplicate_flat_list_and_row_menu_keeps_hide_without_move_up_down(
        app, db, new_client, login):
    """Fails on the visual6 editor, which repeated every question in a second flat list. Round 10 fixes
    (owner): the row menu has no Move up / Move down any more — the question code decides the order."""
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    db.add_all([Question(key=f"q{i}", type="text", required=False, position=i, hidden=False,
                         labels=_labels(f"Question {i}"), roles=["teacher"], max_length=500,
                         stage_id=stage.id) for i in (1, 2)])
    db.commit()
    page = client.get(f"/admin/stages/{stage.id}").text
    assert "q9-secondary-actions" not in page
    second = db.scalar(select(Question).where(Question.key == "q2"))
    assert page.count('class="q9-move-panel"') == 2 and "q9-order-actions" not in page
    assert f'action="/admin/questions/{second.id}/move"' not in page and 'name="direction"' not in page
    assert "Move up" not in page and "Move down" not in page
    assert f'action="/admin/questions/{second.id}/visibility"' in page
    response = client.post(f"/admin/questions/{second.id}/move",
                           data={"csrf_token": csrf(client), "direction": "up"})
    assert response.status_code in (404, 405)


def test_wizard_current_choice_names_people_or_says_none(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=None)
    stage = add_stage(db, project)
    stage.setup_state = "draft"
    stage.wizard_step = 1
    db.add(Setting(key=f"r9q.stage.{stage.id}", value="guided"))
    db.commit()
    client.cookies.set("lang", "en")
    page = client.get(f"/admin/stages/{stage.id}/setup/1").text
    summary = page[page.index('class="q9-inline-summary"'):]
    summary = summary[:summary.index("</div>")]
    assert "No respondents selected yet" in summary and "<span>0 ·" not in summary
