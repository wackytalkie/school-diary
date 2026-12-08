"""Round 13 (tasks 2 and 7): launch a questionnaire from the Review tab of the manual editor or wizard step 5."""
from __future__ import annotations

import html
import re
from datetime import date, datetime

import pytest

from app.db import Campaign, Question, Stage
from tests.conftest import csrf
from tests.helpers5 import account, campaign

T = "teach13q@school.demo.edu"
SAVED = "<strong>Saved at 11:30</strong>"
NOT_SAVED = '<p class="alert-title">Not saved</p>'


@pytest.fixture
def make(app, db, admin):
    app.state.clock = lambda: datetime(2026, 12, 8, 9, 30)          # Tuesday 8 Dec, 11:30 in Vilnius
    admin.cookies.set("lang", "en")
    account(db, T, "Teacher Thirteen")

    def build(*, status="draft", setup="draft", start=date(2026, 12, 7), end=date(2026, 12, 18), resp=(T,),
              questions=({"key": "r13q"},)):
        project, (stage,) = campaign(db, "Projet 13", date(2026, 12, 7), [
            {"start": start, "end": end, "per": "daily", "resp": list(resp), "questions": list(questions)}],
            status=status)
        stage.setup_state = setup
        db.commit()
        return project, stage
    return build


def _post(client, path, **data):
    return client.post(path, data={"csrf_token": csrf(client), **data}, follow_redirects=False)


def _review(client, stage):
    response = client.get(f"/admin/stages/{stage.id}?section=review")
    assert response.status_code == 200
    return html.unescape(response.text)


def _state(db, project, stage):
    db.expire_all()
    return db.get(Stage, stage.id).setup_state, db.get(Campaign, project.id).status


def _problems(text):
    block = re.search(r'<div class="q9-readiness (ok|warn)">.*?</div></div>', text, re.S)
    assert block, "no readiness block"
    return block.group(1), re.findall(r"<p>([^<]*)</p>", block.group(0))


def _side(text):
    return re.search(r'<div class="q9-side-status"><strong>([^<]*)</strong><span>([^<]*)</span>', text).groups()


def test_review_tab_lists_what_is_missing_and_offers_both_choices(make, admin):
    _project, stage = make(resp=(), questions=())
    text = _review(admin, stage)
    assert _problems(text) == ("warn", ["No questions yet", "No respondents yet"])
    assert f'action="/admin/stages/{stage.id}/launch"' in text
    assert re.search(r'name="launch_choice" value="draft" checked', text)
    assert 'name="launch_choice" value="launch"' in text and "Keep as draft" in text


def test_review_tab_launches_a_ready_questionnaire_and_then_shows_its_status(make, admin, db):
    project, stage = make()
    text = _review(admin, stage)
    # Mon 7 – Fri 18 Dec 2026, school days, one respondent: 10 daily answers.
    assert _problems(text) == ("ok", ["The project covers 10 expected submissions."])
    assert re.search(r'name="launch_choice" value="launch" checked', text)
    assert _side(text) == ("Draft", "Not visible to respondents")

    response = _post(admin, f"/admin/stages/{stage.id}/launch", launch_choice="launch")
    assert response.status_code == 303
    assert response.headers["location"] == f"/admin/stages/{stage.id}?section=review"
    assert _state(db, project, stage) == ("ready", "running")
    text = _review(admin, stage)
    assert SAVED in text
    assert '<div class="q13-status"><span class="badge ok">Active</span><span>Visible to respondents</span>' in text
    assert "launch_choice" not in text and "/launch" not in text and "q9-readiness" not in text
    assert _side(text) == ("Active", "Visible to respondents")


def test_launch_is_refused_with_the_reasons_and_changes_nothing(make, admin, db):
    project, stage = make(resp=())
    response = _post(admin, f"/admin/stages/{stage.id}/launch", launch_choice="launch")
    text = html.unescape(response.text)
    assert response.status_code == 422 and NOT_SAVED in text
    assert _problems(text) == ("warn", ["No respondents yet"])
    assert _state(db, project, stage) == ("draft", "draft")


def test_a_project_without_dates_is_not_launched(make, admin, db):
    """The readiness rule wizard step 5 already had holds on both screens."""
    project, stage = make()
    project.start_date = None
    db.commit()
    for path, extra in ((f"/admin/stages/{stage.id}/launch", {}),
                        (f"/admin/stages/{stage.id}/setup/5", {"action": "create"})):
        response = _post(admin, path, launch_choice="launch", **extra)
        assert response.status_code == 422, path
        assert _problems(html.unescape(response.text)) == ("warn", ["Add the Project dates."]), path
        assert _state(db, project, stage) == ("draft", "draft"), path


def test_keep_as_draft_is_confirmed_and_never_takes_a_launched_questionnaire_back(make, admin, db):
    project, stage = make()
    assert _post(admin, f"/admin/stages/{stage.id}/launch", launch_choice="draft").status_code == 303
    assert SAVED in _review(admin, stage)
    assert _state(db, project, stage) == ("draft", "draft")

    stage.setup_state, project.status = "ready", "running"
    db.commit()
    for path, extra in ((f"/admin/stages/{stage.id}/launch", {}),
                        (f"/admin/stages/{stage.id}/setup/5", {"action": "create"})):
        assert _post(admin, path, launch_choice="draft", **extra).status_code == 303
        assert _state(db, project, stage) == ("ready", "running"), path


def test_wizard_step_5_uses_the_same_rules(make, admin, db):
    """Old code launched a questionnaire without a single question."""
    project, stage = make(questions=())
    response = _post(admin, f"/admin/stages/{stage.id}/setup/5", action="create", launch_choice="launch")
    assert response.status_code == 422
    assert _problems(html.unescape(response.text)) == ("warn", ["No questions yet"])
    assert _state(db, project, stage) == ("draft", "draft")

    db.add(Question(key="r13late", type="scale", required=True, position=1, hidden=False, min=0, max=4,
                    labels={"fr": "Q", "lt": "Q", "en": "Q"}, stage_id=stage.id))
    db.commit()
    assert _post(admin, f"/admin/stages/{stage.id}/setup/5", action="create",
                 launch_choice="launch").status_code == 303
    assert _state(db, project, stage) == ("ready", "running")
    page = admin.get(f"/admin/stages/{stage.id}/setup/5").text
    assert '<span class="badge ok">Active</span>' in page and "launch_choice" not in page


@pytest.mark.parametrize("lang, start, end, label, hint", [
    ("en", date(2026, 12, 10), date(2026, 12, 18), "Scheduled · from 10 Dec",
     "Respondents will see it from its start date"),
    ("fr", date(2026, 12, 7), date(2026, 12, 18), "Actif", "Visible par les répondants"),
    ("lt", date(2026, 12, 1), date(2026, 12, 4), "Baigta", "Daugiau atsakymų nelaukiama"),
])
def test_side_box_shows_the_launched_status_on_every_tab(make, admin, lang, start, end, label, hint):
    _project, stage = make(status="running", setup="ready", start=start, end=end)
    admin.cookies.set("lang", lang)
    for section in ("questions", "respondents", "schedule", "messages", "review"):
        page = html.unescape(admin.get(f"/admin/stages/{stage.id}?section={section}").text)
        assert _side(page) == (label, hint), section


def test_archived_or_cancelled_has_no_launch_control(make, admin, db):
    project, stage = make(status="running")
    stage.archived_at = datetime(2026, 12, 8)
    db.commit()
    assert "launch_choice" not in _review(admin, stage)
    assert _post(admin, f"/admin/stages/{stage.id}/launch", launch_choice="launch").status_code == 403
    stage.archived_at, project.status = None, "cancelled"
    db.commit()
    assert "launch_choice" not in _review(admin, stage)
    assert _post(admin, f"/admin/stages/{stage.id}/launch", launch_choice="launch").status_code == 403
    assert _state(db, project, stage) == ("draft", "cancelled")


def test_launch_needs_the_csrf_token_and_a_project_admin(make, admin, db, new_client, login):
    project, stage = make()
    assert admin.post(f"/admin/stages/{stage.id}/launch", data={"launch_choice": "launch"},
                      follow_redirects=False).status_code == 403
    teacher = new_client()
    assert login(teacher, T, name="Teacher Thirteen").status_code == 303
    assert _post(teacher, f"/admin/stages/{stage.id}/launch", launch_choice="launch").status_code in (403, 404)
    assert _state(db, project, stage) == ("draft", "draft")
