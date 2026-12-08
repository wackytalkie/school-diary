"""Round 11: respondent-identical preview and real-form draft autosave."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date

from sqlalchemy import func, select

from app import core9, lists, schedules as S
from app.db import (Entry, FillDraft, ProjectMember, Question, StageRespondent)
from tests.conftest import ADMIN, csrf
from tests.helpers5 import account
from tests.test_fix10_trends import _browser
from tests.test_fix12_types import COLS, ROWS
from tests.test_round9_quest import _labels
from tests.test_round9_respondents import PARENT, respondent_project  # noqa: F401


def _admin(new_client, login):
    client = new_client()
    assert login(client, ADMIN).status_code == 303
    assert client.get("/lang/en").status_code == 303
    return client


def test_preview_is_user9_form_role_filtered_and_never_writes(
        respondent_project, db, new_client, login):
    _parent, _user, _project, stage = respondent_project
    placement = db.scalar(select(Question).where(Question.stage_id == stage.id))
    db.add_all([
        Question(key="r11_teacher", type="text", required=False, position=40, hidden=False,
                 labels=_labels("Teacher-only reflection"), roles=["teacher"], stage_id=stage.id,
                 category_id=placement.category_id, group_id=placement.group_id),
        Question(key="r11_matrix", type="matrix", required=True, position=41, hidden=False,
                 labels=_labels("Lesson checkpoints"), min=0, max=4, allow_na=True,
                 roles=["teacher"], matrix_rows=ROWS, matrix_columns=COLS, stage_id=stage.id,
                 category_id=placement.category_id, group_id=placement.group_id),
    ])
    db.commit()
    placement = db.scalar(select(Question).where(Question.stage_id == stage.id))
    db.add(Question(key="r11_preview_matrix", type="matrix", required=True, position=91,
                    hidden=False, labels=_labels("Preview checkpoints"), min=0, max=4,
                    allow_na=True, roles=["parent"], matrix_rows=ROWS, matrix_columns=COLS,
                    stage_id=stage.id, category_id=placement.category_id,
                    group_id=placement.group_id))
    db.commit()
    admin = _admin(new_client, login)

    before = (
        db.scalar(select(func.count()).select_from(FillDraft)),
        db.scalar(select(func.count()).select_from(Entry)),
    )
    teacher = admin.get(f"/admin/stages/{stage.id}/preview/frame")
    assert teacher.status_code == 200
    assert teacher.context["mode"] == "preview"
    assert 'class="r9-savebar' in teacher.text and 'class="r10-matrix"' in teacher.text
    assert "Answers are not saved in the preview." in teacher.text
    assert "Teacher-only reflection" in teacher.text and "Ready?" not in teacher.text
    assert 'data-autosave="true"' not in teacher.text
    assert 'type="button" form="fill-form" name="action" value="save"' in teacher.text

    parent = admin.get(f"/admin/stages/{stage.id}/preview/frame?role=parent&section=1")
    assert parent.status_code == 200
    assert "Ready?" in parent.text and "Teacher-only reflection" not in parent.text
    assert f'href="/admin/stages/{stage.id}/preview/frame?role=teacher&amp;section=1"' in parent.text

    posted = admin.post(f"/admin/stages/{stage.id}/preview/frame?role=parent", data={
        "csrf_token": csrf(admin), "section": "1", "r9_ready": "yes", "action": "save",
    })
    # "Save progress" stores nothing and stays where it is.
    assert posted.status_code == 303
    assert posted.headers["location"] == f"/admin/stages/{stage.id}/preview/frame?role=parent&section=1"
    db.expire_all()
    after = (
        db.scalar(select(func.count()).select_from(FillDraft)),
        db.scalar(select(func.count()).select_from(Entry)),
    )
    assert after == before


def test_preview_custom_lesson_uses_first_real_schedule_and_draft_without_dates_works(
        respondent_project, db, new_client, login, app):
    _parent, _user, project, stage = respondent_project
    teacher_email = "lesson.preview@example.org"
    account(db, teacher_email, name="Lesson Teacher", role="teacher", lang="en")
    db.add_all([
        ProjectMember(project_id=project.id, email=teacher_email, role="teacher",
                      is_admin=False, read_access=False),
        StageRespondent(stage_id=stage.id, email=teacher_email),
        Question(key="r11_lesson", type="text", required=False, position=90, hidden=False,
                 labels=_labels("Lesson note"), roles=["teacher"], stage_id=stage.id),
    ])
    stage.periodicity = "custom"
    subject = lists.items(db, lists.SUBJECT, include_hidden=False)[0]
    S.set_teacher_subjects(db, teacher_email, [subject.id], admin=True, project_id=project.id)
    version, errors = S.save_schedule(db, stage, teacher_email, subject.id, {
        "weekdays": [0], "time_mode": "morning", "exact_time": "", "reminder_delay": 1,
    }, date(2026, 12, 4), role="teacher", settings=app.state.settings)
    assert version is not None and errors == {}
    db.commit()

    admin = _admin(new_client, login)
    page = admin.get(f"/admin/stages/{stage.id}/preview/frame?role=teacher")
    assert page.status_code == 200
    assert "Mathematics" in page.text
    assert "Mon 7 Dec" in page.text

    project.status = "draft"
    project.start_date = None
    stage.start_date = stage.end_date = None
    db.commit()
    dateless = admin.get(f"/admin/stages/{stage.id}/preview/frame?role=parent")
    assert dateless.status_code == 200 and "Ready?" in dateless.text


def test_autosave_action_merges_one_draft_and_stops_after_submission(
        respondent_project, db):
    client, user, _project, stage = respondent_project
    page = client.get(f"/fill/{stage.id}")
    assert 'data-autosave="true"' in page.text
    assert "Not saved — check your connection" in page.text

    invalid = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "1", "part": "1",
        "r9_ready": "not-a-choice", "action": "autosave",
    })
    assert invalid.status_code == 422 and invalid.json()["errors"] == {"r9_ready": "invalid"}
    assert db.scalar(select(func.count()).select_from(FillDraft)) == 0

    first = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "1", "part": "1",
        "r9_note": "Saved in the background", "action": "autosave",
    })
    assert first.status_code == 200 and first.json() == {"ok": True, "saved_at": "12:00"}
    second = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "1", "part": "1",
        "r9_note": "Saved in the background", "r9_ready": "yes", "action": "autosave",
    })
    assert second.status_code == 200
    slot = core9.draft_slot_key(date(2026, 12, 4))
    db.expire_all()
    drafts = list(db.scalars(select(FillDraft).where(
        FillDraft.account_email == PARENT, FillDraft.stage_id == stage.id)).all())
    assert len(drafts) == 1
    assert drafts[0].slot_key == slot
    assert drafts[0].answers == {"r9_note": "Saved in the background", "r9_ready": True}

    submitted = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "action": "submit",
    })
    assert submitted.status_code == 303
    entry = db.scalar(select(Entry).where(Entry.stage_id == stage.id, Entry.user_id == user.id))
    assert entry is not None
    blocked = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "1", "r9_note": "Must not return",
        "action": "autosave",
    })
    assert blocked.status_code == 409
    db.expire_all()
    assert core9.load_draft(db, PARENT, stage.id, slot) is None
    edit = client.get(f"/entries/{entry.id}/edit?section=1")
    assert edit.status_code == 200 and 'data-autosave="true"' not in edit.text


def test_concurrent_autosaves_create_one_draft_without_losing_answers(
        respondent_project, db, app):
    _client, _user, _project, stage = respondent_project
    slot = core9.draft_slot_key(date(2026, 12, 4))

    def merge(patch):
        with app.state.sessionmaker() as worker_db:
            core9.merge_draft(worker_db, PARENT, stage.id, slot, patch)
            worker_db.commit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(merge, ({"r9_note": "Concurrent"}, {"r9_ready": True})))

    db.expire_all()
    drafts = list(db.scalars(select(FillDraft).where(
        FillDraft.account_email == PARENT, FillDraft.stage_id == stage.id)).all())
    assert len(drafts) == 1
    assert drafts[0].answers == {"r9_note": "Concurrent", "r9_ready": True}


def test_browser_autosaves_after_change_and_on_pagehide_but_not_in_preview(
        respondent_project, db, new_client, login):
    client, _user, _project, stage = respondent_project
    pw, browser, page = _browser(client, 1000)
    try:
        page.goto(f"http://app.local/fill/{stage.id}?section=1")
        page.locator('textarea[name="r9_note"]').fill("Debounced answer")
        page.wait_for_timeout(2300)
        db.expire_all()
        draft = db.scalar(select(FillDraft).where(FillDraft.stage_id == stage.id))
        assert draft is not None and draft.answers["r9_note"] == "Debounced answer"
        assert "Saved 12:00" in page.locator("[data-autosave-status]").inner_text()

        # Leaving: Chromium sends keepalive requests outside Playwright's request routing, so the
        # harness cannot deliver them to the test client. Check the page sends the leave-save (keepalive,
        # current answers) and post that exact request body to the server ourselves.
        page.evaluate("""() => { window.__leave = [];
            const orig = window.fetch;
            window.fetch = (url, opts) => { window.__leave.push({url, keepalive: !!(opts && opts.keepalive),
                body: String(opts && opts.body)}); return orig(url, opts); }; }""")
        page.locator('textarea[name="r9_note"]').fill("Saved while leaving")
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
        sent = page.evaluate("window.__leave")
        assert len(sent) == 1 and sent[0]["keepalive"] and sent[0]["url"] == f"/fill/{stage.id}"
        assert "Saved+while+leaving" in sent[0]["body"] and "action=autosave" in sent[0]["body"]
        posted = client.post(sent[0]["url"], content=sent[0]["body"],
                             headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert posted.status_code == 200 and posted.json()["ok"]
        db.expire_all()
        draft = db.scalar(select(FillDraft).where(FillDraft.stage_id == stage.id))
        assert draft.answers["r9_note"] == "Saved while leaving"
    finally:
        try:
            browser.close()
        finally:
            pw.stop()

    placement = db.scalar(select(Question).where(Question.stage_id == stage.id))
    db.add(Question(key="r11_preview_matrix", type="matrix", required=True, position=91,
                    hidden=False, labels=_labels("Preview checkpoints"), min=0, max=4,
                    allow_na=True, roles=["parent"], matrix_rows=ROWS, matrix_columns=COLS,
                    stage_id=stage.id, category_id=placement.category_id,
                    group_id=placement.group_id))
    db.commit()
    admin = _admin(new_client, login)
    before = db.scalar(select(func.count()).select_from(FillDraft))
    pw, browser, page = _browser(admin, 390)
    try:
        page.goto(f"http://app.local/admin/stages/{stage.id}/preview/frame?role=parent&section=1")
        page.locator('textarea[name="r9_note"]').fill("Preview only")
        page.wait_for_timeout(2300)
        assert page.locator(".r10-matrix").count() == 1
        assert page.locator(".r10-matrix-col").evaluate_all(
            "els => els.filter(e => e.getBoundingClientRect().height > 0).length") == len(ROWS) * len(COLS)
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
    finally:
        try:
            browser.close()
        finally:
            pw.stop()
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(FillDraft)) == before


def test_preview_navigates_like_the_form_hides_admin_banners_and_single_role_switch(
        respondent_project, db, new_client, login):
    """Owner check 2026-12-07: in the preview "Next part"/"Continue" did nothing (the POST only
    re-rendered part 1), the admin's own password banner showed inside the respondent's form, and a
    one-role questionnaire showed a "View as" switch with a single choice."""
    _parent, _user, _project, stage = respondent_project
    admin = _admin(new_client, login)
    page = admin.get(f"/admin/stages/{stage.id}/preview/frame?role=parent&section=1")
    assert page.status_code == 200
    assert "owner-password-banner" not in page.text
    assert 'class="r11-preview-roles"' not in page.text   # parent is the only role here
    sections = len(page.context["sections"])
    parts = len(page.context["sections"][0]["parts"])
    before = db.scalar(select(func.count()).select_from(FillDraft))
    moved = admin.post(f"/admin/stages/{stage.id}/preview/frame?role=parent", data={
        "csrf_token": csrf(admin), "section": "1", "part": "1", "action": "continue"})
    assert moved.status_code == 303
    expected = ("section=1&part=2" if parts > 1 else "section=2" if sections > 1 else "section=1")
    assert moved.headers["location"].endswith(expected)
    if parts > 1:
        back = admin.post(f"/admin/stages/{stage.id}/preview/frame?role=parent", data={
            "csrf_token": csrf(admin), "section": "1", "part": "2", "action": "back"})
        assert back.headers["location"].endswith("role=parent&section=1")
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(FillDraft)) == before


def test_preview_navigation_stays_inside_its_frame(respondent_project, db, new_client, login):
    """Owner check on v9.6: in the editor's preview, Continue / Next part opened the frame page in the whole
    window (the frame had <base target="_top">) and there was no way back to the preview screen."""
    _parent, _user, _project, stage = respondent_project
    placement = db.scalar(select(Question).where(Question.stage_id == stage.id))
    db.add(Question(key="r11_frame_teacher", type="text", required=False, position=60, hidden=False,
                    labels=_labels("Teacher note"), roles=["teacher"], stage_id=stage.id,
                    category_id=placement.category_id, group_id=placement.group_id))
    db.commit()
    admin = _admin(new_client, login)
    frame_page = admin.get(f"/admin/stages/{stage.id}/preview/frame")
    assert '<base target="_top">' not in frame_page.text
    assert 'class="brand" target="_top"' in frame_page.text
    pw, browser, page = _browser(admin, 1280)
    try:
        top = f"http://app.local/admin/stages/{stage.id}/preview"
        page.goto(top)
        frame = page.frame_locator("iframe.preview-frame").first
        frame.locator(".r11-preview-roles a", has_text="Parent").click()
        page.wait_for_timeout(500)
        assert page.url == top
        inner = [f for f in page.frames if "/preview/frame" in f.url]
        assert inner and "role=parent" in inner[0].url
    finally:
        try:
            browser.close()
        finally:
            pw.stop()
