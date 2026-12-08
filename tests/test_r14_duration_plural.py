"""Round 14: "About 1 minutes · 3 questions in 1 short sections" — the duration line of Today follows the plural
rules of each language (real demo cases: Alice and the parent on Wed 9 Dec)."""
from __future__ import annotations

import re
from datetime import datetime

import pytest

from tests.helpers_round13 import ALICE, demo_with_weekly_and_once
from tests.helpers_user6 import login_as

PARENT, STUDENT = "parent.demo@example.org", "student.demo@example.org"


@pytest.fixture
def today(app, db, new_client):
    project, _weekly, _once = demo_with_weekly_and_once(app, db)

    def page(email, lang, day=9):
        client = login_as(new_client(), db, email)
        client.cookies.set("lang", lang)
        app.state.clock = lambda: datetime(2026, 12, day, 9)
        response = client.get(f"/fill?project={project.id}")
        assert response.status_code == 200
        return response.text
    return page


@pytest.mark.parametrize("email, lang, expected", [
    (ALICE, "en", ["About 1 minute · 3 questions", "About 7 minutes · 37 questions"]),
    (ALICE, "fr", ["Environ 1 minute · 3 questions", "Environ 7 minutes · 37 questions"]),
    (ALICE, "lt", ["Apie 1 min. · 3 klausimai", "Apie 7 min. · 37 klausimai"]),
    (PARENT, "en", ["About 1 minute · 3 questions in 1 short section",
                    "About 10 minutes · 60 questions in 5 short sections"]),
    (PARENT, "fr", ["Environ 1 minute · 3 questions en 1 courte section",
                    "Environ 10 minutes · 60 questions en 5 courtes sections"]),
    (PARENT, "lt", ["Apie 1 min. · 3 klausimai 1 trumpoje dalyje",
                    "Apie 10 min. · 60 klausimų 5 trumpose dalyse"]),
])
def test_duration_line_uses_the_plural_rules(today, email, lang, expected):
    text = today(email, lang)
    for line in expected:
        assert line in text, (line, sorted(set(re.findall(r"(?:About|Environ|Apie) \d+[^<]*", text))))
    assert "1 minutes" not in text and "1 short sections" not in text


@pytest.mark.parametrize("lang, expected", [("en", "· about 14 minutes"), ("fr", "· environ 14 minutes"),
                                            ("lt", "· apie 14 min.")])
def test_student_quick_line(today, lang, expected):
    assert expected in today(STUDENT, lang, day=8)
