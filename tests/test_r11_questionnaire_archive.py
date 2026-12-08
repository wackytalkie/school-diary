"""Round 11c — questionnaire delete/archive lifecycle and responsive action UI."""
from __future__ import annotations

import mimetypes
import os
from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text

from app import campaigns, fill, lifecycle10, projects, scheduler
from app.db import (Campaign, Entry, FillDraft, ProjectMember, Question, Stage, StageRespondent, Student, User)
from app.migrate11_questionnaires import add_columns
from tests.conftest import ADMIN, csrf, provision_account

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
TEACHER = "archive.teacher@school.demo.edu"


@pytest.fixture(autouse=True)
def _english_admin(request):
    if "admin" in request.fixturenames:
        request.getfixturevalue("admin").cookies.set("lang", "en")


def labels(value: str) -> dict[str, str]:
    return {"fr": value, "lt": value, "en": value}


def make_project(db, *, name="Archive project", status="running"):
    student = Student(name="Fictional Learner", class_label="5e")
    db.add(student)
    db.flush()
    project = projects.create_project(db, names=labels(name), student_id=student.id, by_email=ADMIN,
                                      start_date=date(2026, 11, 1), end_date=date(2026, 12, 31))
    project.status = status
    db.flush()
    return project


def make_stage(db, project, *, name="Weekly reflection", start=date(2026, 11, 1),
               end=date(2026, 12, 31), state="draft", key="r11_answer"):
    stage = Stage(campaign=project, position=len(project.stages) + 1, name=labels(name),
                  start_date=start, end_date=end, periodicity="weekly", school_days_only=False,
                  reminders_on=True, instruction={}, thanks={}, setup_state=state)
    db.add(stage)
    db.flush()
    question = Question(stage_id=stage.id, key=key, type="yesno", required=True, position=1,
                        hidden=False, labels=labels("Was the week manageable?"), roles=["teacher"])
    db.add(question)
    db.flush()
    return stage, question


def add_member(db, project, email=TEACHER, *, admin=False):
    provision_account(db, email, "Fictional Teacher")
    db.add(ProjectMember(project_id=project.id, email=email, role="teacher", is_admin=admin,
                         added_by=ADMIN, added_at=datetime(2026, 10, 1)))
    db.flush()


def add_respondent(db, stage, email=TEACHER):
    db.add(StageRespondent(stage_id=stage.id, email=email, added_at=datetime(2026, 10, 1)))
    db.flush()


def add_answer(db, stage, *, email=ADMIN, value=True):
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(email=email, name="Answer Author", first_seen=datetime(2026, 1, 1),
                    last_seen=datetime(2026, 1, 1))
        db.add(user)
        db.flush()
    entry = Entry(user_id=user.id, stage_id=stage.id, period_key=f"r11-{stage.id}-{user.id}",
                  observed_on=date(2026, 12, 1), author_role="teacher", answers={"r11_answer": value},
                  created_at=datetime(2026, 12, 1, 8), updated_at=datetime(2026, 12, 1, 8))
    db.add(entry)
    db.flush()
    return entry


def post(client, path, data=None):
    return client.post(path, data={"csrf_token": csrf(client), **(data or {})}, follow_redirects=False)


def test_startup_archive_columns_are_backward_compatible_and_idempotent(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE stages (id INTEGER PRIMARY KEY, name JSON)"))
        conn.execute(text("INSERT INTO stages (id, name) VALUES (7, '{}')"))
    assert add_columns(engine) == ["stages.archived_at", "stages.archived_by"]
    assert add_columns(engine) == []
    with engine.connect() as conn:
        assert conn.execute(text("SELECT id, archived_at, archived_by FROM stages")).one() == (7, None, None)
    engine.dispose()


def test_delete_started_draft_requires_confirmation_and_unlinks_questions(admin, db):
    project = make_project(db)
    stage, question = make_stage(db, project, start=date(2026, 9, 1), state="draft")
    other, other_question = make_stage(db, project, name="Other questionnaire", state="ready", key="r11_other")
    question.link_key = other_question.link_key = "r11_linked"
    db.add(FillDraft(account_email=TEACHER, stage_id=stage.id, slot_key="2026-W49",
                     answers={"r11_answer": True}, updated_at=datetime(2026, 12, 2)))
    db.commit()
    stage_id, question_id, other_id, other_question_id = stage.id, question.id, other.id, other_question.id

    listing = admin.get(f"/admin/projects/{project.id}/questionnaires").text
    review = admin.get(f"/admin/stages/{stage.id}?section=review").text
    assert f'/admin/stages/{stage.id}/delete' in listing and f'/admin/stages/{stage.id}/delete' in review
    confirm = admin.get(f"/admin/stages/{stage.id}/delete")
    assert confirm.status_code == 200 and "Delete “Weekly reflection”?" in confirm.text
    assert "Linked questions in other questionnaires are unlinked" in confirm.text
    assert admin.post(f"/admin/stages/{stage.id}/delete", data={}).status_code == 403
    done = post(admin, f"/admin/stages/{stage.id}/delete")
    assert done.status_code == 303
    db.expire_all()
    assert db.get(Stage, stage_id) is None and db.get(Question, question_id) is None
    assert db.get(Question, other_question_id).link_key is None and db.get(Stage, other_id) is not None
    assert db.get(FillDraft, (TEACHER, stage_id, "2026-W49")) is None


def test_answered_questionnaire_has_archive_not_delete_and_forged_delete_is_refused(admin, db):
    project = make_project(db)
    stage, _question = make_stage(db, project, state="ready")
    add_answer(db, stage)
    db.commit()
    listing = admin.get(f"/admin/projects/{project.id}/questionnaires").text
    review = admin.get(f"/admin/stages/{stage.id}?section=review").text
    assert f'/admin/stages/{stage.id}/archive' in listing and f'/admin/stages/{stage.id}/archive' in review
    assert f'/admin/stages/{stage.id}/delete' not in listing and f'/admin/stages/{stage.id}/delete' not in review
    assert admin.get(f"/admin/stages/{stage.id}/delete").status_code == 403
    assert post(admin, f"/admin/stages/{stage.id}/delete").status_code == 403
    assert db.get(Stage, stage.id) is not None


def test_finished_project_still_allows_deleting_an_unanswered_questionnaire(admin, db):
    project = make_project(db, status="finished")
    stage, _ = make_stage(db, project, start=date(2026, 9, 1), end=date(2026, 11, 30), state="ready")
    db.commit()
    listing = admin.get(f"/admin/projects/{project.id}/questionnaires").text
    assert f'/admin/stages/{stage.id}/delete' in listing
    assert post(admin, f"/admin/stages/{stage.id}/delete").status_code == 303


def test_archive_stops_collection_reminders_and_completion_but_keeps_history(
        admin, db, app, new_client, login):
    project = make_project(db)
    stage, question = make_stage(db, project, start=date(2026, 11, 1), end=date(2026, 12, 31), state="ready")
    add_member(db, project)
    add_respondent(db, stage)
    entry = add_answer(db, stage)
    db.commit()
    respondent = new_client()
    assert login(respondent, TEACHER).status_code == 303
    assert "Weekly reflection" in respondent.get(f"/fill?project={project.id}").text
    sd = campaigns.stage_dates(stage)
    assert fill.stage_fill_totals(db, sd, date(2026, 12, 3))[1] > 0

    confirm = admin.get(f"/admin/stages/{stage.id}/archive")
    assert confirm.status_code == 200 and "Keep 1 answer in Submissions, Trends and exports" in confirm.text
    assert post(admin, f"/admin/stages/{stage.id}/archive").status_code == 303
    db.expire_all()
    archived = db.get(Stage, stage.id)
    assert archived.archived_at is not None and archived.archived_by == ADMIN
    assert fill.stage_fill_totals(db, campaigns.stage_dates(archived), date(2026, 12, 3)) == (0, 0)
    assert "Weekly reflection" not in respondent.get(f"/fill?project={project.id}").text
    env = scheduler.SchedEnv(app.state.settings, app.state.translations, lambda *_: None, lambda: "Learner")
    planned = scheduler.plan(db, datetime(2026, 12, 3, 14), env)
    assert all(all(marker[2] != stage.id for marker in mail.markers) for mail in planned)

    assert db.get(Entry, entry.id) is not None and db.get(Question, question.id) is not None
    submissions = admin.get(f"/admin?project={project.id}")
    trends = admin.get(f"/admin/projects/{project.id}/charts?lens=time&question={question.id}&period=all")
    exported = admin.get(f"/admin/export.csv?project={project.id}").content.decode("utf-8-sig")
    assert submissions.context["total"] == 1 and "Was the week manageable?" in trends.text
    assert "Weekly reflection" in exported


def test_archived_tab_metadata_restore_and_read_only_before_and_after_end(admin, db, app):
    project = make_project(db)
    before, before_question = make_stage(db, project, name="Still open", end=date(2026, 12, 31), state="ready")
    ended, _ = make_stage(db, project, name="Already ended", end=date(2026, 11, 30), state="ready", key="ended")
    add_answer(db, before)
    add_answer(db, ended, value=False)
    db.commit()
    assert post(admin, f"/admin/stages/{before.id}/archive").status_code == 303
    assert post(admin, f"/admin/stages/{ended.id}/archive").status_code == 303

    active = admin.get(f"/admin/projects/{project.id}/questionnaires").text
    archived = admin.get(f"/admin/projects/{project.id}/questionnaires?tab=archived").text
    assert "Archived <span>(2)</span>" in active
    assert "Archived 3 Dec 2026 by Alex Morgan" in archived and "1 answer kept" in archived
    editor = admin.get(f"/admin/stages/{before.id}?section=review").text
    assert "archived and read-only" in editor and "Archive…" not in editor and "Delete…" not in editor
    assert admin.get(f"/admin/questions/{before_question.id}/edit").status_code == 403
    assert post(admin, f"/admin/stages/{before.id}/manual", {"section": "messages"}).status_code == 403

    assert post(admin, f"/admin/stages/{before.id}/restore").status_code == 303
    assert post(admin, f"/admin/stages/{ended.id}/restore").status_code == 303
    db.expire_all()
    assert lifecycle10.questionnaire_status(db, db.get(Stage, before.id), date(2026, 12, 3)) == "running"
    assert lifecycle10.questionnaire_status(db, db.get(Stage, ended.id), date(2026, 12, 3)) == "finished"


def test_action_guards_non_admin_other_project_and_archived_or_cancelled_project(app, db, admin, new_client, login):
    project = make_project(db)
    stage, _ = make_stage(db, project)
    other = make_project(db, name="Other project")
    add_member(db, other, admin=True)
    db.commit()
    outsider = new_client()
    assert login(outsider, TEACHER).status_code == 303
    assert outsider.get(f"/admin/stages/{stage.id}/delete").status_code == 403
    assert outsider.post(f"/admin/stages/{stage.id}/delete", data={"csrf_token": csrf(outsider)}).status_code == 403

    project.archived_at = datetime(2026, 12, 2)
    db.commit()
    assert admin.get(f"/admin/stages/{stage.id}/delete").status_code == 403
    project.archived_at = None
    project.status = "cancelled"
    db.commit()
    assert post(admin, f"/admin/stages/{stage.id}/delete").status_code == 403


def _browser(client, width):
    from tests.conftest import forbid_in_fast_lane
    forbid_in_fast_lane("A browser test")
    sync_api = pytest.importorskip("playwright.sync_api")

    def route(rt, req):
        url = req.url.split("app.local", 1)[1]
        if url.startswith("/static/"):
            path = STATIC / url[8:].split("?")[0]
            if path.is_file():
                rt.fulfill(status=200, body=path.read_bytes(),
                           content_type=mimetypes.guess_type(str(path))[0] or "text/plain")
            else:
                rt.fulfill(status=404, body="")
            return
        response = client.get(url, follow_redirects=True)
        rt.fulfill(status=response.status_code, body=response.content,
                   content_type=response.headers.get("content-type", "text/html"))

    pw = sync_api.sync_playwright().start()
    try:
        browser = pw.chromium.launch()
    except Exception as exc:  # pragma: no cover - Chromium is installed only in the browser lane
        pw.stop()
        if os.environ.get("DIARY_REQUIRE_BROWSER") == "1":
            pytest.fail(f"chromium unavailable in the browser CI job: {exc}")
        pytest.skip(f"chromium unavailable: {exc}")
    context = browser.new_context(viewport={"width": width, "height": 900})
    context.route("**/*", route)
    return pw, browser, context.new_page()


@pytest.mark.parametrize("width", [1280, 390])
def test_review_callout_stays_inside_card_and_summary_is_readable(admin, db, width):
    project = make_project(db)
    stage, _ = make_stage(db, project)
    add_member(db, project)
    add_respondent(db, stage)
    db.commit()
    pw, browser, page = _browser(admin, width)
    try:
        page.goto(f"http://app.local/admin/stages/{stage.id}?section=review")
        card = page.locator(".q9-editor-main").bounding_box()
        callout = page.locator(".q9-editor-main>.q9-callout").bounding_box()
        assert callout["y"] + callout["height"] <= card["y"] + card["height"] + .5
        assert page.locator(".q9-review-grid section").first.inner_text().find("1 question · 1 respondent") >= 0
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    finally:
        browser.close(); pw.stop()


@pytest.mark.parametrize("width", [1280, 390])
def test_questionnaire_more_menu_fits_viewport(admin, db, width):
    project = make_project(db)
    stage, _ = make_stage(db, project)
    db.commit()
    pw, browser, page = _browser(admin, width)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/questionnaires")
        page.locator(f"#dup-{stage.id} .q11-more summary").click()
        box = page.locator(f"#dup-{stage.id} .q11-menu").bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= width + .5
        menu = page.locator(f"#dup-{stage.id} .q11-menu").inner_text()
        assert "Duplicate…" in menu and "Delete…" in menu and "No answers yet" in menu
    finally:
        browser.close(); pw.stop()


def test_list_tabs_appear_only_with_an_archived_questionnaire_and_more_has_its_caret(admin, db):
    """Owner check: a lone "Active (n)" tab is not a choice; the menu button reads "More ▾" as in sheet 10."""
    project = make_project(db)
    stage, _question = make_stage(db, project, state="ready")
    add_answer(db, stage)
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}/questionnaires")
    assert page.status_code == 200
    assert 'class="q11-tabs"' not in page.text
    assert '<span aria-hidden="true">▾</span></summary>' in page.text
    stage.archived_at, stage.archived_by = datetime(2026, 12, 1, 9, 0), ADMIN
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}/questionnaires")
    assert 'class="q11-tabs"' in page.text and "?tab=archived" in page.text
