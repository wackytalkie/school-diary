"""Round 11d: draft resume, persistent review access, and Today draft progress.

Every non-browser regression in this module was run against the pre-r11d
implementation before the production changes and failed for the missing
behaviour it names.  The browser test remains skippable when Chromium is not
installed, like the existing responsive suite.
"""
from __future__ import annotations

from datetime import date, datetime

import pytest
from sqlalchemy import select

from app import core9
from app.db import ProjectMember, Question, StageRespondent
from tests.conftest import csrf
from tests.helpers5 import account
from tests.helpers_user5 import client_for
from tests.test_fix10_resp import _second_section
from tests.test_fix10_trends import _browser
from tests.test_fix12_types import COLS, ROWS
from tests.test_round7_user import TEACHER, custom_world  # noqa: F401
from tests.test_round9_quest import _labels
from tests.test_round9_respondents import PARENT, respondent_project  # noqa: F401


def _slot() -> str:
    return core9.draft_slot_key(date(2026, 12, 4))


def _resume_location(response) -> str:
    if response.status_code == 303:
        return response.headers["location"]
    assert response.history, "opening the bare questionnaire URL must redirect to the draft target"
    return response.history[0].headers["location"]


def _follow_resume(client, response):
    return client.get(_resume_location(response).split("#", 1)[0])


def test_saved_draft_resumes_at_first_unanswered_required_in_a_later_section(
        respondent_project, db):
    client, _user, project, stage = respondent_project
    _second_section(db, project, stage, n=2)
    core9.save_draft(db, PARENT, stage.id, _slot(), {"r9_ready": True})
    db.commit()

    page = client.get(f"/fill/{stage.id}")
    assert _resume_location(page) == f"/fill/{stage.id}?section=2&part=1#q-fx_q0"
    page = _follow_resume(client, page)
    assert 'data-question="fx_q0"' in page.text
    assert 'id="q-fx_q0"' in page.text


def test_saved_draft_prefers_first_optional_after_all_required_are_answered(
        respondent_project, db):
    client, _user, project, stage = respondent_project
    _second_section(db, project, stage, n=2)
    core9.save_draft(db, PARENT, stage.id, _slot(), {"r9_ready": True, "fx_q0": False})
    db.commit()

    page = client.get(f"/fill/{stage.id}")
    assert _resume_location(page) == f"/fill/{stage.id}?section=1&part=1#q-r9_note"
    page = _follow_resume(client, page)
    assert 'data-question="r9_note"' in page.text


def test_fully_answered_draft_opens_the_last_part_without_an_anchor(
        respondent_project, db):
    client, _user, project, stage = respondent_project
    _second_section(db, project, stage, n=10)
    answers = {"r9_ready": True, "r9_note": "Complete", "r9_checks": ["reading"]}
    answers.update({f"fx_q{index}": bool(index % 2) for index in range(10)})
    core9.save_draft(db, PARENT, stage.id, _slot(), answers)
    db.commit()

    page = client.get(f"/fill/{stage.id}")
    assert _resume_location(page) == f"/fill/{stage.id}?section=2&part=2"


def test_partly_answered_matrix_is_unanswered_for_resume_and_progress(
        respondent_project, db):
    client, _user, _project, stage = respondent_project
    placement = db.scalar(select(Question).where(Question.stage_id == stage.id))
    db.add(Question(
        key="r11_matrix_resume", type="matrix", required=True, position=4, hidden=False,
        labels=_labels("Daily checkpoints"), min=0, max=4, allow_na=True,
        roles=["parent"], matrix_rows=ROWS, matrix_columns=COLS, stage_id=stage.id,
        category_id=placement.category_id, group_id=placement.group_id,
    ))
    core9.save_draft(db, PARENT, stage.id, _slot(), {
        "r9_ready": True,
        "r11_matrix_resume": {"focus|morning": 2},
    })
    db.commit()

    page = client.get(f"/fill/{stage.id}")
    assert _resume_location(page) == f"/fill/{stage.id}?section=1&part=1#q-r11_matrix_resume"
    page = _follow_resume(client, page)
    assert page.context["answered"] == 1
    today = client.get(f"/fill?project={stage.campaign_id}")
    card = today.context["groups"][0]["cards"][0]
    assert card["answered"] == 1 and card["total"] == 4


def test_explicit_section_is_unchanged_even_when_draft_resume_target_is_elsewhere(
        respondent_project, db):
    client, _user, project, stage = respondent_project
    _second_section(db, project, stage, n=10)
    core9.save_draft(db, PARENT, stage.id, _slot(), {"r9_ready": True})
    db.commit()

    bare = client.get(f"/fill/{stage.id}")
    assert _resume_location(bare) == f"/fill/{stage.id}?section=2&part=1#q-fx_q0"
    page = client.get(f"/fill/{stage.id}?section=1")
    assert not page.history
    assert page.context["section_index"] == 0
    assert 'data-question="r9_note"' in page.text
    explicit_part = client.get(f"/fill/{stage.id}?section=2&part=2")
    assert not explicit_part.history and explicit_part.status_code == 200
    assert explicit_part.context["section_index"] == 1 and explicit_part.context["part_index"] == 1


def test_teacher_resume_redirect_keeps_the_lesson_slot_context(
        custom_world, db, new_client, login):
    stage, subject = custom_world["stage"], custom_world["subject"]
    teacher = client_for(new_client, login, TEACHER)
    day = date(2027, 2, 24)
    core9.save_draft(db, TEACHER, stage.id, core9.draft_slot_key(day, subject.id), {})
    db.commit()

    page = teacher.get(f"/fill/{stage.id}?day={day.isoformat()}&subject_id={subject.id}")
    assert _resume_location(page) == (
        f"/fill/{stage.id}?section=1&part=1&day={day.isoformat()}&subject_id={subject.id}#q-r7_mood"
    )
    page = _follow_resume(teacher, page)
    assert page.context["subject_label"] == "Français"


def test_review_attempt_unlocks_review_on_every_part_and_is_shared_between_clients(
        respondent_project, db, new_client, login):
    client, _user, project, stage = respondent_project
    _second_section(db, project, stage, n=10)

    first_before = client.get(f"/fill/{stage.id}?section=2&part=1").text
    last_before = client.get(f"/fill/{stage.id}?section=2&part=2").text
    assert 'name="action" value="review"' not in first_before
    assert 'name="action" value="review"' in last_before

    checked = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "2", "part": "2", "action": "review",
    })
    assert checked.status_code == 422
    db.expire_all()
    draft = core9.load_draft(db, PARENT, stage.id, _slot())
    assert draft is not None and draft.review_requested_at == datetime(2026, 12, 4, 10, 0)
    autosaved = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "2", "part": "1",
        "fx_q0": "yes", "action": "autosave",
    })
    assert autosaved.status_code == 200
    db.expire_all()
    assert core9.load_draft(db, PARENT, stage.id, _slot()).review_requested_at == datetime(
        2026, 12, 4, 10, 0)

    other = new_client()
    assert login(other, PARENT, name="Demo Parent").status_code == 303
    assert other.get("/lang/en").status_code == 303
    first_after = other.get(f"/fill/{stage.id}?section=2&part=1").text
    assert 'name="action" value="continue"' in first_after
    assert 'name="action" value="review"' in first_after
    assert 'name="action" value="review"' in other.get(f"/fill/{stage.id}?section=1").text


def test_review_requested_flag_is_removed_with_submitted_draft(respondent_project, db):
    client, _user, _project, stage = respondent_project
    reviewed = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "1", "part": "1",
        "r9_ready": "yes", "action": "review",
    })
    assert reviewed.status_code == 200
    draft = core9.load_draft(db, PARENT, stage.id, _slot())
    assert draft is not None and draft.review_requested_at is not None

    submitted = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "action": "submit",
    })
    assert submitted.status_code == 303
    db.expire_all()
    assert core9.load_draft(db, PARENT, stage.id, _slot()) is None


def test_parent_today_adds_chip_bar_and_saved_time_only_for_a_draft(respondent_project, db):
    client, _user, project, stage = respondent_project
    before = client.get(f"/fill?project={project.id}")
    card_before = before.text.split('class="card r9-primary-task', 1)[1].split("</section>", 1)[0]
    assert "In progress" not in card_before and "r9-today-progress" not in card_before

    core9.save_draft(db, PARENT, stage.id, _slot(), {"r9_ready": False},
                     datetime(2026, 12, 4, 9, 17))
    db.commit()
    after = client.get(f"/fill?project={project.id}")
    card = after.text.split('class="card r9-primary-task', 1)[1].split("</section>", 1)[0]
    assert "In progress" in card and "1 of 3 answered" in card
    assert 'class="r9-today-progress"' in card and 'value="1"' in card
    assert "Continue questionnaire" in card and "Last saved at\u00a011:17" in card


def test_student_today_adds_draft_progress(student_today_world, db):
    client, project, stage, email = student_today_world
    before = client.get(f"/fill?project={project.id}")
    before_card = before.text.split('class="card r9-student-hero', 1)[1].split("</section>", 1)[0]
    assert "In progress" not in before_card and "r9-today-progress" not in before_card
    core9.save_draft(db, email, stage.id, _slot(), {"r11_student_required": True},
                     datetime(2026, 12, 4, 9, 23))
    db.commit()

    page = client.get(f"/fill?project={project.id}")
    card = page.text.split('class="card r9-student-hero', 1)[1].split("</section>", 1)[0]
    assert "In progress" in card and "1 of 1 answered" in card
    assert 'class="r9-today-progress"' in card and "Last saved at\u00a011:23" in card
    assert "Continue questionnaire" in card


def test_teacher_lesson_today_adds_draft_progress_and_keeps_no_draft_unchanged(
        custom_world, db, new_client, login):
    stage, subject = custom_world["stage"], custom_world["subject"]
    teacher = client_for(new_client, login, TEACHER)
    before = teacher.get(f"/fill?project={stage.campaign_id}")
    lesson_before = before.context["groups"][0]["lessons"][0]
    assert "draft" not in lesson_before or lesson_before["draft"] is None

    day = date(2027, 2, 25)
    core9.save_draft(db, TEACHER, stage.id, core9.draft_slot_key(day, subject.id),
                     {"r7_mood": 3}, datetime(2027, 2, 25, 8, 24))
    db.commit()
    after = teacher.get(f"/fill?project={stage.campaign_id}")
    lesson = after.context["groups"][0]["lessons"][0]
    assert lesson["answered"] == 1 and lesson["total"] == 1
    assert lesson["draft_time"] == "10:24"
    card = after.text.split('class="card r9-lesson ', 1)[1].split("</article>", 1)[0]
    assert "En cours" in card and "Réponses : 1 sur 1" in card
    assert 'class="r9-today-progress"' in card and "Continuer le questionnaire" in card
    assert "Dernier enregistrement à\u00a010:24" in card


def test_savebar_and_today_card_have_no_horizontal_overflow_at_desktop_or_phone(
        respondent_project, student_today_world, custom_world, db, new_client, login, app):
    client, _user, project, stage = respondent_project
    app.state.clock = lambda: datetime(2026, 12, 4, 10, 0)
    _second_section(db, project, stage, n=10)
    client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "2", "part": "2", "action": "review",
    })
    core9.save_draft(db, PARENT, stage.id, _slot(), {"r9_ready": True})
    student, student_project, student_stage, student_email = student_today_world
    core9.save_draft(db, student_email, student_stage.id, _slot(),
                     {"r11_student_required": True})
    teacher_stage, subject = custom_world["stage"], custom_world["subject"]
    core9.save_draft(db, TEACHER, teacher_stage.id,
                     core9.draft_slot_key(date(2027, 2, 25), subject.id), {"r7_mood": 3})
    db.commit()
    teacher = client_for(new_client, login, TEACHER)

    for width in (1280, 390):
        app.state.clock = lambda: datetime(2026, 12, 4, 10, 0)
        pw, browser, page = _browser(client, width)
        try:
            page.goto(f"http://app.local/fill/{stage.id}?section=2&part=1")
            assert page.locator('.r9-savebar button[value="review"]').is_visible()
            assert page.locator('.r9-savebar button[value="continue"]').is_visible()
            assert page.evaluate("document.documentElement.scrollWidth") <= width
            page.goto(f"http://app.local/fill?project={project.id}")
            assert page.locator(".r9-primary-task .r9-today-progress").is_visible()
            assert page.evaluate("document.documentElement.scrollWidth") <= width
        finally:
            try:
                browser.close()
            finally:
                pw.stop()
        for role_client, url, selector in (
            (student, f"/fill?project={student_project.id}", ".r9-student-hero .r9-today-progress"),
        ):
            pw, browser, page = _browser(role_client, width)
            try:
                page.goto(f"http://app.local{url}")
                assert page.locator(selector).first.is_visible()
                assert page.evaluate("document.documentElement.scrollWidth") <= width
            finally:
                try:
                    browser.close()
                finally:
                    pw.stop()
        app.state.clock = lambda: datetime(2027, 2, 25, 8, 30)
        pw, browser, page = _browser(teacher, width)
        try:
            page.goto(f"http://app.local/fill?project={teacher_stage.campaign_id}")
            assert page.locator(".r9-lesson .r9-today-progress").first.is_visible()
            assert page.evaluate("document.documentElement.scrollWidth") <= width
            card = page.locator(".r9-lesson").filter(has=page.locator(".r9-today-progress")).first
            # "Last saved" belongs to the progress line; the actions hold only the two buttons,
            # side by side on a desktop and stacked on a phone (production card, 2026-12-07).
            assert "Dernier enregistrement à" in card.locator(".r9-lesson-main p").first.inner_text()
            assert card.locator(".r9-lesson-actions .r9-draft-time").count() == 0
            primary = card.locator(".r9-lesson-actions a.btn.primary").bounding_box()
            no_lesson = card.locator(".r9-lesson-actions form .btn").bounding_box()
            if width > 720:
                assert abs((no_lesson["y"] + no_lesson["height"] / 2) - (primary["y"] + primary["height"] / 2)) <= 1
                assert no_lesson["x"] >= primary["x"] + primary["width"]
            else:
                assert no_lesson["y"] >= primary["y"] + primary["height"]
            card.screenshot(path=f"/tmp/r11d-lesson-{width}.png")
        finally:
            try:
                browser.close()
            finally:
                pw.stop()


def test_fill_draft_review_column_is_added_idempotently_to_an_existing_schema(tmp_path):
    from sqlalchemy import create_engine, text
    from app import migrate9
    from app.db import Base

    path = tmp_path / "old.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE fill_drafts (account_email VARCHAR(320) NOT NULL, "
            "stage_id INTEGER NOT NULL, slot_key VARCHAR(160) NOT NULL, answers JSON NOT NULL, "
            "updated_at DATETIME NOT NULL, PRIMARY KEY (account_email, stage_id, slot_key))"
        ))
    Base.metadata.create_all(engine)
    first = migrate9.add_columns(engine)
    second = migrate9.add_columns(engine)
    with engine.begin() as conn:
        columns = {row[1] for row in conn.execute(text("PRAGMA table_info(fill_drafts)"))}
    assert first == ["fill_drafts.review_requested_at"]
    assert second == []
    assert "review_requested_at" in columns


@pytest.fixture
def student_today_world(respondent_project, db, new_client, login):
    _parent_client, _user, project, stage = respondent_project
    email = "student.r11d@example.org"
    account(db, email, name="Fictional Student", role="student", lang="en")
    db.add_all([
        ProjectMember(project_id=project.id, email=email, role="student",
                      is_admin=False, read_access=False),
        StageRespondent(stage_id=stage.id, email=email),
        Question(key="r11_student_required", type="yesno", required=True, position=30,
                 hidden=False, labels=_labels("Ready to learn?"), roles=["student"],
                 stage_id=stage.id),
    ])
    db.commit()
    client = new_client()
    assert login(client, email, name="Fictional Student").status_code == 303
    assert client.get("/lang/en").status_code == 303
    return client, project, stage, email
