"""Round 10, owner check 2026-12-07: the editor's Aperçu renders the questionnaire like the respondent form —
category/group headings are headings (not empty answer cards with "No answer"), and on a phone the
per-value scale labels sit next to their number."""
from tests.conftest import ADMIN
from tests.test_fix10_trends import _browser
from tests.test_fix13_scale_labels import _respondent_label_questions
from tests.test_round9_respondents import respondent_project  # noqa: F401  (fixture)


def test_preview_frame_renders_hierarchy_as_headings(respondent_project, new_client, login):
    _client, _user, _project, stage = respondent_project
    admin = new_client()
    login(admin, ADMIN)
    page = admin.get(f"/admin/stages/{stage.id}/preview/frame")
    assert page.status_code == 200
    assert '<h2>Apprentissage</h2>' in page.text
    assert '<h3 class="r9-group">Autonomie</h3>' in page.text
    assert 'class="card r9-question' in page.text
    assert "A · Apprentissage" not in page.text and "A.1 · Autonomie" not in page.text


def test_preview_frame_phone_scale_labels_follow_their_number(respondent_project, db, new_client, login):
    _client, _user, _project, stage = respondent_project
    _respondent_label_questions(db, stage)
    admin = new_client()
    login(admin, ADMIN)
    pw, browser, page = _browser(admin, 390)
    try:
        page.goto(f"http://app.local/admin/stages/{stage.id}/preview/frame")
        page.wait_for_timeout(100)
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        gaps = page.locator(".r9-target").evaluate_all(
            "els => els.map(el => el.querySelector('span:last-child').getBoundingClientRect().left"
            " - el.querySelector('.r9-target-num').getBoundingClientRect().right)")
        assert gaps and all(0 <= gap <= 30 for gap in gaps), gaps
    finally:
        try:
            browser.close()
        finally:
            pw.stop()
