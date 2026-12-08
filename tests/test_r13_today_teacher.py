"""Round 13 (approved mockup "Teacher Today"): lesson wording only where today holds lessons; questionnaires
without a lesson have no time column and a questionnaire button."""
from __future__ import annotations

import re
from datetime import datetime

import pytest

from tests.helpers_round13 import ALICE, demo_with_weekly_and_once
from tests.helpers_user6 import login_as


@pytest.fixture
def alice(app, db, new_client):
    project, _weekly, _once = demo_with_weekly_and_once(app, db)
    client = login_as(new_client(), db, ALICE)
    client.cookies.set("lang", "en")

    def page(day):
        app.state.clock = lambda: datetime(2026, 12, day, 9)
        response = client.get(f"/fill?project={project.id}")
        assert response.status_code == 200
        return response.text
    return page


def _cards(text, title):
    return re.findall(r'<article class="card r9-lesson ([^"]*)">\s*<div class="r9-lesson-main"><div class="title-row"><h3>'
                      + re.escape(title), text)


def test_only_an_optional_weekly_questionnaire(alice):
    text = alice(8)                                    # Tuesday: no lesson, weekly before its due day
    assert '<section class="card r9-day-summary">' not in text and '<span class="meta">' not in text.split("Still open")[0]
    assert _cards(text, "Weekly teacher questionnaire") == ["no-time optional"]
    assert "Fill this lesson</a>" not in text.split("Still open from earlier days")[0]


def test_weekly_and_one_time_without_a_lesson(alice):
    text = alice(10)                                   # Thursday: no lesson of Alice
    assert "<h2>0 of 1 questionnaire complete</h2>" in text and "Each lesson is saved separately.</p>" not in text
    assert '<span class="meta">' not in text.split("Still open")[0]
    assert _cards(text, "Retrospective Teacher Questionnaire (Sept–Nov 2026)") == ["no-time due"]
    once_card = text.split("Retrospective Teacher Questionnaire (Sept–Nov 2026)")[1].split("</article>")[0]
    assert "Start questionnaire" in once_card and "Fill this lesson" not in once_card


def test_a_lesson_with_both_questionnaires(alice):
    text = alice(9)                                    # Wednesday: Mathematics at 12:00
    assert "<h2>0 of 2 questionnaires complete</h2>" in text and '<span class="meta">1 scheduled lesson</span>' in text
    assert "Each lesson is saved separately" in text and "Plans changed?" in text
    assert re.search(r'r9-lesson due">\s*<div class="r9-time"><strong>12:00', text)
    assert _cards(text, "Weekly teacher questionnaire") == ["no-time optional"]
