"""Round 13, the owner's answers on the open doubts: a draft project shows Draft; "Launch now" for a past start;
no launching once the project has ended; the project page counts and the Save button follow the life cycle."""
from __future__ import annotations

import html
import re
from datetime import date, datetime

import pytest

from app import campaigns as C
from app import lifecycle10
from app import lifecycle13 as L
from app.db import Campaign, Stage
from tests.conftest import csrf
from tests.helpers5 import account, campaign

T = "teach13d@school.demo.edu"


@pytest.fixture
def make(app, db, admin):
    app.state.clock = lambda: datetime(2026, 12, 8, 9, 30)          # Tuesday 8 Dec
    admin.cookies.set("lang", "en")
    account(db, T, "Teacher Thirteen")
    counter = iter(range(100))

    def build(*, status="draft", setup="draft", start=date(2026, 12, 7), end=date(2026, 12, 18), stages=None):
        stages = stages or [{"start": start, "end": end, "setup": setup}]
        project, made = campaign(db, f"Projet 13d {next(counter)}", date(2026, 12, 7), [
            {"start": s["start"], "end": s["end"], "per": "daily", "resp": [T],
             "questions": [{"key": f"r13d{next(counter)}"}]} for s in stages], status=status)
        for stage, spec in zip(made, stages):
            stage.setup_state = spec["setup"]
        db.commit()
        return project, made
    return build


def _review(client, stage):
    response = client.get(f"/admin/stages/{stage.id}?section=review")
    assert response.status_code == 200
    return html.unescape(response.text)


def test_a_draft_project_shows_its_questionnaires_as_draft(make):
    _project, (stage,) = make(status="draft", setup="ready")
    assert L.status(stage, date(2026, 12, 9)) == L.DRAFT


@pytest.mark.parametrize("lang, start, label", [
    ("en", date(2026, 12, 7), "Launch now"), ("en", date(2026, 12, 8), "Launch now"),
    ("en", date(2026, 12, 10), "Launch on 10 Dec"),
    ("fr", date(2026, 12, 7), "Lancer maintenant"), ("lt", date(2026, 12, 7), "Paleisti dabar"),
])
def test_launch_choice_says_now_when_the_start_is_today_or_past(make, admin, lang, start, label):
    _project, (stage,) = make(start=start)
    admin.cookies.set("lang", lang)
    text = _review(admin, stage)
    choice = re.search(r'value="launch"[^>]*><span><strong>([^<]*)</strong>', text)
    assert choice and choice.group(1) == label


@pytest.mark.parametrize("status", [C.FINISHED, C.CANCELLED])
def test_an_ended_project_cannot_launch(make, admin, db, status):
    project, (stage,) = make(status=status)
    assert L.launch_problems(db, stage) == [L.PROJECT_ENDED]
    assert L.launch(db, stage, date(2026, 12, 9)) == [L.PROJECT_ENDED]
    db.rollback()
    response = admin.post(f"/admin/stages/{stage.id}/launch",
                          data={"csrf_token": csrf(admin), "launch_choice": "launch"}, follow_redirects=False)
    assert response.status_code in (403, 422)
    db.expire_all()
    assert db.get(Stage, stage.id).setup_state == "draft"
    assert db.get(Campaign, project.id).status == status
    text = _review(admin, stage)
    assert "launch_choice" not in text


def test_finished_project_review_says_the_project_has_ended(make, admin):
    _project, (stage,) = make(status=C.FINISHED)
    assert "The project has ended" in _review(admin, stage)


def test_project_page_counts_follow_the_life_cycle(make, db):
    project, _stages = make(status="running", stages=[
        {"start": date(2026, 12, 7), "end": date(2026, 12, 18), "setup": "ready"},
        {"start": date(2026, 12, 7), "end": date(2026, 12, 18), "setup": "ready"},
        {"start": date(2026, 12, 14), "end": date(2026, 12, 18), "setup": "ready"},
        {"start": date(2026, 12, 7), "end": date(2026, 12, 18), "setup": "draft"},
    ])
    counts = lifecycle10.questionnaire_counts(db, project, date(2026, 12, 8))
    assert (counts["running"], counts["scheduled"], counts["draft"], counts["finished"]) == (2, 1, 1, 0)
    draft_project, _ = make(status="draft", setup="ready")
    counts = lifecycle10.questionnaire_counts(db, draft_project, date(2026, 12, 8))
    assert counts["draft"] == 1 and counts["scheduled"] == 0


def test_project_page_header_shows_the_counts(make, admin):
    project, _ = make(status="running", stages=[
        {"start": date(2026, 12, 7), "end": date(2026, 12, 18), "setup": "ready"},
        {"start": date(2026, 12, 14), "end": date(2026, 12, 18), "setup": "ready"},
        {"start": date(2026, 12, 7), "end": date(2026, 12, 18), "setup": "draft"},
    ])
    text = html.unescape(admin.get(f"/admin/projects/{project.id}").text)
    assert "1 active · 1 scheduled · 1 draft" in text.lower()


@pytest.mark.parametrize("setup, label", [("draft", "Save draft"), ("ready", "Save")])
def test_editor_save_button_reads_save_for_a_launched_questionnaire(make, admin, setup, label):
    _project, (stage,) = make(status="running", setup=setup)
    text = html.unescape(admin.get(f"/admin/stages/{stage.id}?section=questions").text)
    button = re.search(r'class="q12-save-draft">.*?<button class="btn primary" type="submit">([^<]*)</button>', text, re.S)
    assert button and button.group(1) == label
