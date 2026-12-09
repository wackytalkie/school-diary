"""Round 16 (owner decision 09.12): the frequency may change after answers in the manual editor too (wizard step 1 already
allowed it), and Trends completion / the event heatmap / the campaign timeline match entries across a daily <-> once
change the same way Today and the completion grid do (fill.matched_key, from w2).

Prod-like case (fictional people): parent Dana Parent, "Parent retrospective questionnaire" 08.12-20.12 answered on
09.12 08:57 Vilnius while it was daily, then switched to once by the admin. Entries are never re-keyed.

Mutation evidence (observed 2026-12-09, ``pytest -p no:cacheprovider -q -n 4 tests/test_r16_frequency_change.py``
after ``rm -rf app/__pycache__ tests/__pycache__``; to rerun: apply one row, run, restore). Belongs in
tests/mutations/ (outside w5's file list):

| Mutation | Red tests | Observed |
|---|---|---|
| M1 routes_q9 `_stage_editor_state`: drop the `editable["periodicity"]` override (old lock) | all except `test_ended_...` (a guard) | `'daily' == 'once'`: POST ignored; heatmap/completion setups never switch |
| M2 charts7 `completion_units`: drop `filled |= cross` | both `test_charts_completion_...` | `(0, 1) == (1, 1)`, `(0, 3) == (1, 3)` |
| M3 charts7 heatmap completed event: `"period_key": entry.period_key` | `test_event_heatmap_...` | a `missed` tile beside the completed one |
| M4 fill `campaign_fills`: `e.period_key` only | `test_campaign_timeline_...` | only key `2026-12-09` in fills |
| M5 editor_section.html: old frequency hints | `test_editor_offers_...`, `test_ended_...` | new hint / ended text missing |
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app import campaigns as C, charts7 as D, fill as F
from app.db import Entry, Stage, StageRespondent
from tests.admin5_fixtures import post
from tests.conftest import ADMIN
from tests.test_r16_today_once import ONCE_TITLE, PARENT, _build, _card, _entry

VILNIUS = ZoneInfo("Europe/Vilnius")
AT_0900 = datetime(2026, 12, 9, 7, 0)                 # 09.12 09:00 Vilnius, the prod screenshot
CHANGE_HINT = "The frequency can now only switch between Once and Daily, and the answers keep counting"
REFUSED = "This frequency cannot be chosen any more: after the first answer only Once and Daily can be swapped."
OLD_LOCK = "The frequency cannot change: the questionnaire already has answers."
ENDED_LOCK = "The frequency cannot change: the questionnaire or its project has ended."


@pytest.fixture
def world(app, db, new_client, login):
    return _build(app, db, new_client, login, PARENT, "Dana Parent", "parent")


def _respondents_page(app, admin, stage, at_utc):
    app.state.clock = lambda: at_utc
    admin.cookies.set("lang", "en")
    page = admin.get(f"/admin/stages/{stage.id}?section=respondents")
    assert page.status_code == 200
    return page


def _change_frequency(app, admin, stage, periodicity, at_utc=AT_0900, expect=303):
    app.state.clock = lambda: at_utc
    response = post(admin, f"/admin/stages/{stage.id}/manual",
                    {"section": "respondents", "periodicity": periodicity, "respondents": [PARENT]})
    assert response.status_code == expect, response.text[:500]
    return response


def _stored(db, stage):
    db.expire_all()
    return {row.id: (row.period_key, dict(row.answers), row.observed_on)
            for row in db.scalars(select(Entry).where(Entry.stage_id == stage.id))}


def _periodicity_inputs(text):
    return [chunk.split(">")[0] for chunk in text.split('<input type="radio" name="periodicity"')[1:]]


def _completion(db, project, stage, start, end, today):
    window = D.Window(start, end, start, start, "day", "", today=today)
    units = D.completion_units(db, project, window, VILNIUS, today)
    assert units, "no completion units: the stage was not even considered"
    return D.completion_total(units, stage_ids={stage.id})


# ------------------------------------------------------------------------------- editor: lock removed

def test_editor_offers_the_frequency_after_answers(app, db, admin, world):
    once = world["once"]
    _entry(db, world["user"], once, "once", datetime(2026, 12, 9, 6, 57, 38), date(2026, 12, 9))
    page = _respondents_page(app, admin, once, AT_0900)
    assert page.context["has_answers"] is True
    assert page.context["editable"]["periodicity"] is True
    # w6 (review 9): after the first answer only Once and Daily stay selectable
    inputs = dict(zip(("once", "daily", "weekly", "custom"), _periodicity_inputs(page.text)))
    assert [name for name, item in inputs.items() if "disabled" not in item] == ["once", "daily"]
    assert CHANGE_HINT in page.text and OLD_LOCK not in page.text
    # every other lock stays as it was: the start date and school days still lock on the first answer
    assert page.context["editable"]["start_date"] is False
    assert page.context["editable"]["school_days_only"] is False
    schedule = admin.get(f"/admin/stages/{once.id}?section=schedule")
    assert 'name="start_date"' in schedule.text and "The start date cannot change" in schedule.text


def test_editor_daily_to_once_after_answers_keeps_entries(app, db, admin, world):
    once, user = world["once"], world["user"]
    once.periodicity = "daily"
    db.commit()
    first = _entry(db, user, once, "2026-12-08", datetime(2026, 12, 8, 9), date(2026, 12, 8))
    latest = _entry(db, user, once, "2026-12-09", datetime(2026, 12, 9, 6, 57, 38), date(2026, 12, 9))
    before = _stored(db, once)

    _change_frequency(app, admin, once, "once")

    db.expire_all()
    assert db.get(Stage, once.id).periodicity == "once"
    assert _stored(db, once) == before                                # keys, answers, days untouched
    assert {row.email for row in db.scalars(select(StageRespondent).where(
        StageRespondent.stage_id == once.id))} == {PARENT}
    assert first.id != latest.id
    card = _card(world["page"](AT_0900).text, ONCE_TITLE)
    assert '<span class="badge ok">Submitted</span>' in card and f"/entries/{latest.id}/view" in card


def test_editor_once_to_daily_after_answers_keeps_entries(app, db, admin, world):
    once, user = world["once"], world["user"]
    entry = _entry(db, user, once, "once", datetime(2026, 12, 9, 6, 57, 38), date(2026, 12, 9))
    before = _stored(db, once)

    _change_frequency(app, admin, once, "daily")

    db.expire_all()
    assert db.get(Stage, once.id).periodicity == "daily"
    assert _stored(db, once) == before
    today = _card(world["page"](AT_0900).text, ONCE_TITLE)
    assert '<span class="badge ok">Submitted</span>' in today and f"/entries/{entry.id}/view" in today
    tomorrow = _card(world["page"](datetime(2026, 12, 10, 7, 0)).text, ONCE_TITLE)
    assert '<span class="badge accent">Due today</span>' in tomorrow


def test_ended_questionnaire_keeps_its_frequency_locked(app, db, admin, world):
    """Guard: only the answer-based lock goes; an ended questionnaire stays locked (page and forged POST)."""
    once = world["once"]
    _entry(db, world["user"], once, "once", datetime(2026, 12, 9, 6, 57), date(2026, 12, 9))
    ended = datetime(2027, 1, 15, 9, 0)                               # after 20.12 + 10 late days
    page = _respondents_page(app, admin, once, ended)
    assert page.context["state"] == C.DONE and page.context["editable"]["periodicity"] is False
    inputs = _periodicity_inputs(page.text)
    assert len(inputs) == 4 and all("disabled" in item for item in inputs)
    assert ENDED_LOCK in page.text and CHANGE_HINT not in page.text
    refused = _change_frequency(app, admin, once, "daily", ended, expect=422)
    assert REFUSED in refused.text
    db.expire_all()
    assert db.get(Stage, once.id).periodicity == "once"


# ------------------------------------------------------------------------------- w6: only daily <-> once after answers

@pytest.mark.parametrize("target", ["weekly", "custom"])
def test_editor_refuses_other_changes_after_the_first_answer(app, db, admin, world, target):
    """Review 9 (owner decision 09.12): after the first answer the server refuses anything but daily <-> once."""
    once, user = world["once"], world["user"]
    once.periodicity = "daily"
    db.commit()
    _entry(db, user, once, "2026-12-08", datetime(2026, 12, 8, 9), date(2026, 12, 8))
    admin.cookies.set("lang", "en")
    refused = _change_frequency(app, admin, once, target, expect=422)
    assert REFUSED in refused.text and 'id="err-periodicity"' in refused.text
    db.expire_all()
    assert db.get(Stage, once.id).periodicity == "daily"


def test_editor_weekly_with_answers_offers_no_frequency(app, db, admin, world):
    once, user = world["once"], world["user"]
    once.periodicity = "weekly"
    db.commit()
    _entry(db, user, once, "2026-W50", datetime(2026, 12, 9, 6, 57), date(2026, 12, 9))
    page = _respondents_page(app, admin, once, AT_0900)
    assert page.context["editable"]["periodicity"] is False
    assert all("disabled" in item for item in _periodicity_inputs(page.text))
    assert OLD_LOCK in page.text and CHANGE_HINT not in page.text
    _change_frequency(app, admin, once, "once", expect=422)
    db.expire_all()
    assert db.get(Stage, once.id).periodicity == "weekly"


def test_editor_any_change_before_the_first_answer(app, db, admin, world):
    once = world["once"]
    page = _respondents_page(app, admin, once, AT_0900)
    assert not any("disabled" in item for item in _periodicity_inputs(page.text))
    _change_frequency(app, admin, once, "weekly")
    db.expire_all()
    assert db.get(Stage, once.id).periodicity == "weekly"


def test_wizard_step_one_follows_the_same_rule(app, db, admin, world):
    once, user = world["once"], world["user"]
    once.periodicity = "daily"
    db.commit()
    _entry(db, user, once, "2026-12-08", datetime(2026, 12, 8, 9), date(2026, 12, 8))
    app.state.clock = lambda: AT_0900
    admin.cookies.set("lang", "en")
    page = admin.get(f"/admin/stages/{once.id}/setup/1")
    assert page.status_code == 200
    inputs = dict(zip(("once", "daily", "weekly", "custom"), _periodicity_inputs(page.text)))
    assert [name for name, item in inputs.items() if "disabled" not in item] == ["once", "daily"]
    assert CHANGE_HINT in page.text
    refused = post(admin, f"/admin/stages/{once.id}/setup/1",
                   {"name": "Parent retrospective questionnaire", "periodicity": "weekly",
                    "respondents": [PARENT], "action": "continue"})
    assert refused.status_code == 422 and REFUSED in refused.text
    db.expire_all()
    assert db.get(Stage, once.id).periodicity == "daily"
    accepted = post(admin, f"/admin/stages/{once.id}/setup/1",
                    {"name": "Parent retrospective questionnaire", "periodicity": "once",
                     "respondents": [PARENT], "action": "continue"})
    assert accepted.status_code == 303
    db.expire_all()
    assert db.get(Stage, once.id).periodicity == "once"


# ------------------------------------------------------------------------------- charts use the same matching

def _daily_answer_then_once(app, db, admin, world):
    """The prod case: answered on 09.12 08:57 while daily, then switched to once in the editor."""
    once, user = world["once"], world["user"]
    once.periodicity = "daily"
    db.commit()
    entry = _entry(db, user, once, "2026-12-09", datetime(2026, 12, 9, 6, 57, 38), date(2026, 12, 9))
    _change_frequency(app, admin, once, "once")
    db.expire_all()
    return db.get(Stage, once.id), entry


def test_charts_completion_counts_the_daily_answer_after_the_change_to_once(app, db, admin, world):
    once, entry = _daily_answer_then_once(app, db, admin, world)
    project = world["project"]
    # Today: the once card is answered by the daily entry
    card = _card(world["page"](AT_0900).text, ONCE_TITLE)
    assert '<span class="badge ok">Submitted</span>' in card and f"/entries/{entry.id}/view" in card
    for today in (date(2026, 12, 9), date(2026, 12, 21)):
        grid = F.stage_fill_totals(db, C.stage_dates(once), today, VILNIUS)
        charts = _completion(db, project, once, date(2026, 12, 8), date(2026, 12, 20), today)
        assert charts == grid, today
        assert charts == (1, 1), today                                # done 1 of 1, never 0 of 1


def test_charts_completion_counts_the_once_answer_on_its_day_after_the_change_to_daily(app, db, admin, world):
    once, user = world["once"], world["user"]
    _entry(db, user, once, "once", datetime(2026, 12, 9, 6, 57, 38), date(2026, 12, 9))
    _change_frequency(app, admin, once, "daily")
    db.expire_all()
    once = db.get(Stage, once.id)
    today = date(2026, 12, 11)
    grid = F.stage_fill_totals(db, C.stage_dates(once), today, VILNIUS)
    # Window up to yesterday: Trends counts today's still-open day as due, the grid does not (pre-existing,
    # unrelated to the frequency match).
    charts = _completion(db, world["project"], once, date(2026, 12, 8), date(2026, 12, 10), today)
    assert charts == grid
    assert charts == (1, 3)                                           # 09.12 done; 08.12 and 10.12 not


def test_event_heatmap_does_not_mark_the_answered_once_period_missed(app, db, admin, world):
    once, entry = _daily_answer_then_once(app, db, admin, world)
    project = world["project"]
    today = date(2026, 12, 21)
    app.state.clock = lambda: datetime(2026, 12, 21, 9, 0)
    t = lambda key, **kw: key  # noqa: E731
    query = replace(D.DynamicsQuery(period="all"), view_as="heatmap", step="week",
                    questionnaires=(once.id,))
    window = D.Window(date(2026, 12, 7), date(2026, 12, 27), date(2026, 11, 16), date(2026, 12, 6), "week", "",
                      today=today)
    records = D.answer_records(db, project, query, VILNIUS, "en", t, viewer_email=ADMIN, viewer_role="admin",
                               viewer_is_admin=True)
    slots = D.slots_for(db, project, window, "en", t, today)
    heatmap = D._r8_event_heatmap(db, project, query, records, slots, window, "en", t, viewer_email=ADMIN,
                                  viewer_role="admin", viewer_is_admin=True)
    rows = [row for row in heatmap["rows"] if row["stage_id"] == once.id]
    assert rows
    states = [tile["state"] for row in rows for tiles in row["cells"].values() for tile in tiles]
    assert "completed" in states
    assert "missed" not in states and "pending" not in states, states
    assert {tile.get("entry_id") for row in rows for tiles in row["cells"].values() for tile in tiles
            if tile["state"] == "completed"} == {entry.id}


def test_campaign_timeline_fills_the_once_period_after_the_change(app, db, admin, world):
    once, entry = _daily_answer_then_once(app, db, admin, world)
    fills = F.campaign_fills(db, world["project"], VILNIUS)
    assert (PARENT, once.id, "once") in fills
    assert fills[(PARENT, once.id, "once")] == datetime(2026, 12, 9, 8, 57, 38, tzinfo=VILNIUS)
