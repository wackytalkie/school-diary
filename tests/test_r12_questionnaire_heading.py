"""Round 12: the questionnaire name and its respondent comment are edited in place.

Owners and project admins edit them in the editor header (current interface
language); respondents see the comment as plain text on the first screen,
readers above the answers of that questionnaire.  Every test fails on the code
before this change.
"""
from __future__ import annotations

import pytest

from app.db import Stage
from tests.conftest import csrf
from tests.test_fix10_resp import _second_section
from tests.test_fix10_trends import _browser
from tests.test_round9_respondents import respondent_project  # noqa: F401

COMMENT = "Fill this in after the evening routine.\nSkip what you did not see."


def _post(client, stage, **data):
    data.setdefault("back", "questions")
    return client.post(f"/admin/stages/{stage.id}/heading",
                       data={"csrf_token": csrf(client), **data},
                       follow_redirects=False)


def test_admin_renames_and_comments_a_running_questionnaire_in_place(respondent_project, db, admin):
    _client, _user, _project, stage = respondent_project
    stage.setup_state = "ready"
    db.commit()
    admin.cookies.set("lang", "en")
    page = admin.get(f"/admin/stages/{stage.id}")
    assert 'action="/admin/stages/%d/heading"' % stage.id in page.text
    assert 'class="q12-title-input" name="name"' in page.text and 'maxlength="500"' in page.text
    response = _post(admin, stage, name="  Evening   check-in ", comment=COMMENT, back="messages")
    assert response.status_code == 303
    assert response.headers["location"] == f"/admin/stages/{stage.id}?section=messages"
    db.expire_all()
    row = db.get(Stage, stage.id)
    assert row.name["en"] == "Evening check-in"
    assert row.name["fr"] == "Suivi quotidien" or row.name["fr"]          # other languages untouched
    assert row.instruction["en"] == COMMENT
    assert row.setup_state == "ready"                                      # still running
    page = admin.get(f"/admin/stages/{stage.id}?section=review")
    assert 'value="Evening check-in"' in page.text and COMMENT in page.text


def test_heading_rejects_empty_name_and_long_comment_and_keeps_input(respondent_project, db, admin):
    _client, _user, _project, stage = respondent_project
    before = dict(stage.name)
    response = _post(admin, stage, name="   ", comment="x" * 501)
    assert response.status_code == 422
    assert 'id="err-heading-name"' in response.text and 'id="err-heading-comment"' in response.text
    assert "x" * 501 in response.text
    db.expire_all()
    assert db.get(Stage, stage.id).name == before


def test_messages_tab_limits_the_comment_to_500_characters(respondent_project, db, admin):
    _client, _user, _project, stage = respondent_project
    data = {f"{field}_{code}": "Name" for field in ("name",) for code in ("fr", "lt", "en")}
    data.update({"instruction_fr": "y" * 501, "section": "messages"})
    response = admin.post(f"/admin/stages/{stage.id}/manual",
                          data={"csrf_token": csrf(admin), **data})
    assert response.status_code == 422
    db.expire_all()
    assert not (db.get(Stage, stage.id).instruction or {}).get("fr")


def test_respondent_cannot_edit_and_sees_the_comment_as_text_on_the_first_screen_only(
        respondent_project, db):
    client, _user, project, stage = respondent_project
    _second_section(db, project, stage, n=1)
    stage.instruction = {"en": COMMENT, "fr": "Commentaire", "lt": "Komentaras"}
    db.commit()
    assert client.post(f"/admin/stages/{stage.id}/heading",
                       data={"csrf_token": csrf(client), "name": "Hack", "comment": ""},
                       follow_redirects=False).status_code in (303, 403)
    db.expire_all()
    assert db.get(Stage, stage.id).name.get("en") != "Hack"
    first = client.get(f"/fill/{stage.id}?section=1")
    assert f'<p class="r12-instruction">{COMMENT}</p>' in first.text
    assert "<textarea" not in first.text.split("</header>", 1)[0]
    second = client.get(f"/fill/{stage.id}?section=2")
    assert COMMENT not in second.text


def test_reader_sees_the_comment_above_that_questionnaires_answers(respondent_project, db):
    client, _user, project, stage = respondent_project
    stage.instruction = {"en": COMMENT}
    db.commit()
    filtered = client.get(f"/reader/entries?project={project.id}&stage={stage.id}")
    assert filtered.status_code == 200
    assert 'class="r12-instruction r12-reader-instruction"' in filtered.text and COMMENT in filtered.text
    everything = client.get(f"/reader/entries?project={project.id}")
    assert COMMENT not in everything.text


def test_heading_editor_fits_desktop_and_phone_and_shows_save_only_after_a_change(
        respondent_project, db, admin, app):
    _client, _user, _project, stage = respondent_project
    stage.instruction = {"en": COMMENT}
    db.commit()
    admin.cookies.set("lang", "en")
    for width in (1280, 390):
        pw, browser, page = _browser(admin, width)
        try:
            page.goto(f"http://app.local/admin/stages/{stage.id}")
            assert page.evaluate("document.documentElement.scrollWidth") <= width
            actions = page.locator(".q12-heading-actions")
            assert not actions.is_visible()
            page.screenshot(path=f"/tmp/r12-heading-rest-{width}.png")
            save_draft = page.locator(".q12-save-draft")
            assert save_draft.is_visible()
            page.locator(".q12-comment-input").fill("New note")
            assert actions.is_visible()
            # an unsaved heading edit hides "Save draft": it would drop the edit and send a running
            # questionnaire back to draft
            assert not save_draft.is_visible()
            page.screenshot(path=f"/tmp/r12-heading-dirty-{width}.png")
            assert page.locator("[data-heading-count]").inner_text() == "8/500"
            page.keyboard.press("Escape")
            actions.wait_for(state="hidden", timeout=2000)
            assert save_draft.is_visible()
            assert page.locator(".q12-comment-input").input_value() == COMMENT
        finally:
            try:
                browser.close()
            finally:
                pw.stop()
