from datetime import date, datetime

import pytest
from sqlalchemy.exc import IntegrityError

from app import campaigns, fill, weekly
from app import core9
from app.core9 import draft_slot_key_week
from app.db import (Campaign, Entry, HolidayPeriod, HolidaySeries, ProjectMember,
                    Stage, StageRespondent)
from tests.helpers5 import account

EMAIL = "parent.weekly@school.demo.edu"


@pytest.fixture
def weekly_world(db):
    user = account(db, EMAIL, "Weekly Parent", role="parent")
    campaign = Campaign(
        name={"fr": "Suivi", "lt": "", "en": "Weekly"},
        start_date=date(2026, 11, 30), status="running", final_thanks={},
    )
    db.add(campaign)
    db.flush()
    db.add(ProjectMember(project_id=campaign.id, email=EMAIL, role="parent"))
    stage = Stage(
        campaign_id=campaign.id, position=1, name={"fr": "Hebdomadaire"},
        start_date=date(2026, 11, 30), end_date=date(2026, 12, 18),
        periodicity="weekly", due_weekday=4, late_days=1,
        max_reminders=2, max_days_back=14, period_mode="choice",
        school_days_only=True, reminders_on=True, reminder_time="16:00",
        instruction={}, thanks={},
    )
    db.add(stage)
    db.flush()
    db.add(StageRespondent(stage_id=stage.id, email=EMAIL))
    db.commit()
    return campaign, stage, user


def add_entry(db, stage, user, key, observed, sent):
    row = Entry(
        stage_id=stage.id, user_id=user.id, period_key=key,
        observed_on=observed, created_at=sent, updated_at=sent, answers={},
        author_role="parent",
    )
    db.add(row)
    db.commit()
    return row


def test_due_catchup_and_holiday_use_school_calendar(db, weekly_world):
    campaign, stage, _user = weekly_world
    monday = date(2026, 12, 7)
    assert weekly.due_date(stage, monday) == date(2026, 12, 11)
    assert weekly.catchup_end(db, stage, monday) == date(2026, 12, 14)
    stage.late_days = 0
    assert weekly.catchup_end(db, stage, monday) == date(2026, 12, 11)

    stage.late_days = 1
    series = HolidaySeries(name="Test break")
    series.periods.append(HolidayPeriod(
        name={"fr": "Congé"}, start=date(2026, 12, 14), end=date(2026, 12, 14)))
    db.add(series)
    db.flush()
    campaign.holiday_series_id = series.id
    db.commit()
    assert weekly.catchup_end(db, stage, monday) == date(2026, 12, 15)


def test_today_states_and_fill_open_count(db, weekly_world):
    _campaign, stage, user = weekly_world
    # A prior-week questionnaire closes that week; on Monday 7 only the new
    # optional week is shown and it is not counted.
    add_entry(db, stage, user, "2026-12-03", date(2026, 12, 3), datetime(2026, 12, 3, 10))
    states = weekly.today_states(db, stage, user.id, date(2026, 12, 7))
    assert [(s.monday, s.sunday, s.state) for s in states] == [
        (date(2026, 12, 7), date(2026, 12, 13), "upcoming")]
    overview = fill.fill_overview(db, EMAIL, "parent", date(2026, 12, 7),
                                  __import__("zoneinfo").ZoneInfo("Europe/Vilnius"))
    assert overview["open_count"] == 0

    due = weekly.today_states(db, stage, user.id, date(2026, 12, 11))
    assert [(s.monday, s.state) for s in due] == [(date(2026, 12, 7), "due")]

    states = weekly.today_states(db, stage, user.id, date(2026, 12, 14))
    assert [(s.monday, s.state) for s in states] == [
        (date(2026, 12, 7), "overdue"),
        (date(2026, 12, 14), "upcoming"),
    ]
    overview = fill.fill_overview(db, EMAIL, "parent", date(2026, 12, 14),
                                  __import__("zoneinfo").ZoneInfo("Europe/Vilnius"))
    assert overview["open_count"] == 1
    assert [card["week_state"].state for card in overview["cards"]] == ["overdue", "upcoming"]

    assert weekly.week_state(db, stage, user.id, date(2026, 12, 7), date(2026, 12, 15)).state == "missed"
    assert [s.monday for s in weekly.today_states(db, stage, user.id, date(2026, 12, 15))] == [
        date(2026, 12, 14)]


def test_choices_modes_keys_and_draft_slot(db, weekly_world):
    _campaign, stage, user = weekly_world
    add_entry(db, stage, user, "2026-12-03", date(2026, 12, 3), datetime(2026, 12, 3, 10))
    choices = weekly.choices(db, stage, user.id, date(2026, 12, 7))
    assert [c.start for c in choices["day"]] == [
        date(2026, 12, 7), date(2026, 12, 6), date(2026, 12, 5), date(2026, 12, 4),
        date(2026, 12, 3), date(2026, 12, 2), date(2026, 12, 1), date(2026, 11, 30),
    ]
    assert next(c for c in choices["day"] if c.start == date(2026, 12, 3)).taken
    assert [(c.key, c.this_week) for c in choices["week"]] == [
        ("2026-W50", True), ("2026-W49", False)]
    stage.period_mode = "day"
    assert weekly.choices(db, stage, user.id, date(2026, 12, 7))["week"] == []
    stage.period_mode = "week"
    assert weekly.choices(db, stage, user.id, date(2026, 12, 7))["day"] == []
    assert draft_slot_key_week(date(2026, 12, 7)) == "W:2026-W50"


def test_day_and_summary_entries_group_once_and_keep_exact_uniqueness(db, weekly_world):
    _campaign, stage, user = weekly_world
    rows = [
        add_entry(db, stage, user, "2026-12-09", date(2026, 12, 9), datetime(2026, 12, 9, 10)),
        add_entry(db, stage, user, "2026-12-10", date(2026, 12, 10), datetime(2026, 12, 10, 10)),
        add_entry(db, stage, user, "2026-W50", date(2026, 12, 7), datetime(2026, 12, 11, 10)),
    ]
    state = weekly.week_state(db, stage, user.id, date(2026, 12, 7), date(2026, 12, 11))
    assert state.state == "done" and state.on_time is True
    assert [entry.period_key for entry in state.entries] == [row.period_key for row in rows]
    assert weekly.completion(db, stage, user.id, date(2026, 12, 11)) == (1, 2)

    for key, observed in (("2026-12-09", date(2026, 12, 9)),
                          ("2026-W50", date(2026, 12, 7))):
        duplicate = Entry(stage_id=stage.id, user_id=user.id, period_key=key,
                          observed_on=observed, created_at=datetime(2026, 12, 11, 11),
                          updated_at=datetime(2026, 12, 11, 11), answers={})
        db.add(duplicate)
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()


def test_late_completion_and_edit_deadlines(db, weekly_world):
    _campaign, stage, user = weekly_world
    late = add_entry(db, stage, user, "2026-W49", date(2026, 11, 30), datetime(2026, 12, 9, 10))
    assert weekly.is_late(db, late)
    assert weekly.week_state(db, stage, user.id, date(2026, 11, 30), date(2026, 12, 9)).on_time is False
    assert weekly.edit_deadline(db, late) == date(2026, 12, 9)
    assert weekly.completion(db, stage, user.id, date(2026, 12, 9)) == (0, 1)

    day = add_entry(db, stage, user, "2026-12-04", date(2026, 12, 4), datetime(2026, 12, 7, 10))
    assert not weekly.is_late(db, day)
    assert weekly.edit_deadline(db, day) == date(2026, 12, 7)
    assert fill.can_edit(db, day, user.id, EMAIL, "parent", date(2026, 12, 7))
    assert not fill.can_edit(db, day, user.id, EMAIL, "parent", date(2026, 12, 8))

    summary = add_entry(db, stage, user, "2026-W50", date(2026, 12, 7), datetime(2026, 12, 9, 10))
    assert weekly.edit_deadline(db, summary) == date(2026, 12, 14)
    assert fill.can_edit(db, summary, user.id, EMAIL, "parent", date(2026, 12, 14))
    assert not fill.can_edit(db, summary, user.id, EMAIL, "parent", date(2026, 12, 15))
    # The on-time day entry closes W49 on time; the W50 summary closes W50.
    assert weekly.completion(db, stage, user.id, date(2026, 12, 15)) == (2, 2)
    assert fill.edit_until(summary) == date(2026, 12, 14)


def test_week_draft_saves_loads_and_promotes_with_week_storage_key(db, weekly_world):
    _campaign, stage, user = weekly_world
    slot = draft_slot_key_week(date(2026, 12, 7))
    core9.save_draft(db, EMAIL, stage.id, slot, {})
    assert core9.load_draft(db, EMAIL, stage.id, slot).slot_key == "W:2026-W50"
    entry = core9.promote_draft_to_entry(
        db, EMAIL, stage.id, slot, user_id=user.id, role="parent",
        now_utc=datetime(2026, 12, 9, 10),
        tz=__import__("zoneinfo").ZoneInfo("Europe/Vilnius"), questions=[],
    )
    assert (entry.period_key, entry.observed_on) == ("2026-W50", date(2026, 12, 7))
    assert core9.load_draft(db, EMAIL, stage.id, slot) is None



def _break(db, campaign, start, end):
    series = HolidaySeries(name="Winter break")
    series.periods.append(HolidayPeriod(name={"fr": "Vacances d'hiver"}, start=start, end=end))
    db.add(series)
    db.flush()
    campaign.holiday_series_id = series.id
    db.commit()


def test_a_week_without_school_days_is_optional(db, weekly_world):
    """Owner decision 2026-12-08: a week entirely off is optional — no reminder, not expected."""
    campaign, stage, user = weekly_world
    _break(db, campaign, date(2026, 12, 7), date(2026, 12, 13))
    state = weekly.week_state(db, stage, user.id, date(2026, 12, 7), date(2026, 12, 11))
    assert state.state == "off" and state.off == "vac"
    # the week before (due Fri 4 Dec, 1 school day of catch-up) stays overdue through the break
    today = weekly.today_states(db, stage, user.id, date(2026, 12, 11))
    assert [(s.monday, s.state) for s in today] == [(date(2026, 11, 30), "overdue"), (date(2026, 12, 7), "off")]
    overview = fill.fill_overview(db, EMAIL, "parent", date(2026, 12, 11), weekly._VILNIUS)
    assert overview["open_count"] == 1                     # only the overdue week counts
    # Mon 14 Dec: last day of that catch-up; the off week is never overdue
    assert [(s.monday, s.state) for s in weekly.today_states(db, stage, user.id, date(2026, 12, 14))] == [
        (date(2026, 11, 30), "overdue"), (date(2026, 12, 14), "upcoming")]
    assert [s.monday for s in weekly.today_states(db, stage, user.id, date(2026, 12, 15))] == [date(2026, 12, 14)]
    # completion: weeks 30 Nov (due 4 Dec, missed) and 14 Dec (due 18 Dec) are expected; 7 Dec is not
    assert weekly.completion(db, stage, user.id, date(2026, 12, 18)) == (0, 2)
    # an optional week may still be filled, and is never "late"
    entry = add_entry(db, stage, user, "2026-W50", date(2026, 12, 7), datetime(2026, 12, 17, 9))
    assert not weekly.is_late(db, entry)
    assert weekly.completion(db, stage, user.id, date(2026, 12, 18)) == (0, 2)


def test_due_day_on_a_holiday_moves_to_the_nearest_school_day(db, weekly_world):
    campaign, stage, user = weekly_world
    _break(db, campaign, date(2026, 12, 11), date(2026, 12, 11))          # Friday off
    monday = date(2026, 12, 7)
    assert weekly.effective_due(db, stage, monday) == date(2026, 12, 10)   # last school day before it
    assert weekly.catchup_end(db, stage, monday) == date(2026, 12, 14)
    _break(db, campaign, date(2026, 12, 9), date(2026, 12, 9))             # Wednesday off, due Wednesday
    stage.due_weekday = 2
    db.commit()
    assert weekly.effective_due(db, stage, monday) == date(2026, 12, 10)   # first school day after it


def test_due_day_stays_inside_a_partial_first_or_last_week(db, weekly_world):
    _campaign, stage, _user = weekly_world
    stage.start_date = date(2026, 12, 3)                                    # starts Thursday
    stage.end_date = date(2026, 12, 16)                                     # ends Wednesday
    stage.due_weekday = 1                                                   # due Tuesday
    db.commit()
    assert weekly.effective_due(db, stage, date(2026, 11, 30)) == date(2026, 12, 3)
    stage.due_weekday = 4                                                   # due Friday
    db.commit()
    assert weekly.effective_due(db, stage, date(2026, 12, 14)) == date(2026, 12, 16)
    assert weekly.effective_due(db, stage, date(2026, 12, 7)) == date(2026, 12, 11)


def test_the_current_week_is_offered_whatever_the_fill_back_limit(db, weekly_world):
    _campaign, stage, user = weekly_world
    wednesday = date(2026, 12, 9)
    stage.period_mode, stage.max_days_back = "week", 1
    db.commit()
    assert [c.key for c in weekly.choices(db, stage, user.id, wednesday)["week"]] == ["2026-W50"]
    stage.period_mode, stage.max_days_back = "choice", 0                     # migrated "today only"
    db.commit()
    picked = weekly.choices(db, stage, user.id, wednesday)
    assert [c.key for c in picked["day"]] == ["2026-12-09"] and [c.key for c in picked["week"]] == ["2026-W50"]


def test_a_partial_week_of_only_saturday_and_sunday_is_optional(db, weekly_world):
    _campaign, stage, user = weekly_world
    stage.start_date = date(2026, 11, 28)                                    # starts on a Saturday
    db.commit()
    assert weekly.off_kind(db, stage, date(2026, 11, 23)) == "weekend"
    assert weekly.completion(db, stage, user.id, date(2026, 12, 1)) == (0, 0)
    stage.school_days_only = False                                           # weekends count as days here
    db.commit()
    assert weekly.off_kind(db, stage, date(2026, 11, 23)) is None


def test_an_invited_respondent_without_a_user_is_still_expected(db, weekly_world):
    _campaign, stage, _user = weekly_world
    sd = campaigns.stage_dates(stage)
    assert fill.respondent_totals(db, sd, None, date(2026, 12, 8)) == (0, 1)              # week of 30 Nov
    assert fill.respondent_totals(db, sd, None, date(2026, 12, 8), with_optional=True) == (0, 1, 0)
