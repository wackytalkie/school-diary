"""Round 16, backlog item 2: the parent greeting follows the time of day in Europe/Vilnius (the app's clock).

05:00-11:59 morning, 12:00-17:59 afternoon, 18:00-04:59 evening; EN Good morning / Good afternoon / Good evening,
FR Bonjour / Bonjour / Bonsoir, LT Labas rytas / Laba diena / Labas vakaras. Neutral greetings (student "Hi") stay.
"""
from __future__ import annotations

from datetime import datetime

import pytest

from app.routes_user9 import day_part
from tests.test_r16_today_once import world  # noqa: F401  (fixture: parent Dana with two questionnaires)

# Vilnius local wall time on 9 Dec 2026 is UTC+2 (winter): local 04:59 = 02:59 UTC.
BOUNDARIES = [
    # (UTC clock, local time, en, fr, lt)
    (datetime(2026, 12, 9, 2, 59), "04:59", "Good evening, Dana", "Bonsoir, Dana", "Labas vakaras, Dana"),
    (datetime(2026, 12, 9, 3, 0), "05:00", "Good morning, Dana", "Bonjour, Dana", "Labas rytas, Dana"),
    (datetime(2026, 12, 9, 9, 59), "11:59", "Good morning, Dana", "Bonjour, Dana", "Labas rytas, Dana"),
    (datetime(2026, 12, 9, 10, 0), "12:00", "Good afternoon, Dana", "Bonjour, Dana", "Laba diena, Dana"),
    (datetime(2026, 12, 9, 15, 59), "17:59", "Good afternoon, Dana", "Bonjour, Dana", "Laba diena, Dana"),
    (datetime(2026, 12, 9, 16, 0), "18:00", "Good evening, Dana", "Bonsoir, Dana", "Labas vakaras, Dana"),
    (datetime(2026, 12, 9, 21, 59), "23:59", "Good evening, Dana", "Bonsoir, Dana", "Labas vakaras, Dana"),
]


def _heading(text):
    return text.split('<div class="page-head9-copy"><h1>')[1].split("</h1>")[0]


@pytest.mark.parametrize("at_utc, local, en, fr, lt", BOUNDARIES, ids=[row[1] for row in BOUNDARIES])
def test_parent_greeting_at_the_boundaries_in_three_languages(world, at_utc, local, en, fr, lt):
    client = world["client"]
    for lang, expected in (("en", en), ("fr", fr), ("lt", lt)):
        assert client.get(f"/lang/{lang}").status_code == 303
        assert _heading(world["page"](at_utc).text) == expected, (local, lang)


def test_greeting_uses_the_zone_rules_not_a_fixed_offset(world):
    """Summer time: 09:00 UTC on 1 Jul 2027 is 12:00 in Vilnius (UTC+3), i.e. afternoon (UTC+2 would say morning)."""
    assert _heading(world["page"](datetime(2027, 7, 1, 9, 0)).text) == "Good afternoon, Dana"
    assert _heading(world["page"](datetime(2027, 7, 1, 8, 59)).text) == "Good morning, Dana"


def test_day_part_every_hour():
    expected = (["evening"] * 5 + ["morning"] * 7 + ["afternoon"] * 6 + ["evening"] * 6)
    assert [day_part(hour) for hour in range(24)] == expected
