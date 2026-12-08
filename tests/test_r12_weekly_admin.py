"""Round 12 W3: owners and project admins configure weekly questionnaires (Schedule tab, guided step 4, date question)."""
from __future__ import annotations

import html
import re
from datetime import date, datetime

import pytest
from sqlalchemy import select

from app.db import Absence, Campaign, Entry, ProjectMember, Question, Stage, StageRespondent, User
from tests.conftest import csrf
from tests.helpers5 import account

PARENT, SECOND = "weekly-admin@example.org", "weekly-admin-2@example.org"


@pytest.fixture
def stage(db, admin):
    """Mon 14 Sep – Fri 18 Dec 2026: 14 ISO weeks, each with school days."""
    for email in (PARENT, SECOND):
        account(db, email, "Weekly Parent", role="parent")
    project = Campaign(name={"fr": "Suivi", "lt": "", "en": "Follow-up"}, start_date=date(2026, 9, 14),
                       status="running", final_thanks={})
    db.add(project)
    db.flush()
    row = Stage(campaign_id=project.id, position=1, name={"fr": "Hebdo", "lt": "Hebdo", "en": "Weekly parent"},
                start_date=date(2026, 9, 14), end_date=date(2026, 12, 18), periodicity="weekly",
                due_weekday=4, late_days=1, max_reminders=2, max_days_back=14, period_mode="choice",
                school_days_only=True, reminders_on=True, reminder_time="16:00", instruction={}, thanks={})
    db.add(row)
    db.flush()
    for email in (PARENT, SECOND):
        db.add(ProjectMember(project_id=project.id, email=email, role="parent"))
        db.add(StageRespondent(stage_id=row.id, email=email))
    db.commit()
    admin.cookies.set("lang", "en")
    return row


def _schedule(client, stage, **changes):
    data = {"section": "schedule", "start_date": "2026-09-14", "end_date": "2026-12-18", "due_weekday": "4",
            "period_mode": "choice", "reminder_time": "16:00", "school_breaks": "exclude", "reminders_on": "1",
            "late_days": "1", "max_reminders": "2", "max_days_back": "14", **changes}
    return client.post(f"/admin/stages/{stage.id}/manual", data={"csrf_token": csrf(client), **data},
                       follow_redirects=False)


def _step4(client, stage, **changes):
    data = {"action": "continue", "start_date": "2026-09-14", "end_date": "2026-12-18", "weekday": "4",
            "late_days": "1", "period_mode": "choice", "max_days_back": "14", "reminders_on": "1",
            "reminder_time": "16:00", "school_breaks": "exclude", **changes}
    return client.post(f"/admin/stages/{stage.id}/setup/4", data={"csrf_token": csrf(client), **data},
                       follow_redirects=False)


def _page(client, stage, section="schedule"):
    response = client.get(f"/admin/stages/{stage.id}?section={section}")
    assert response.status_code == 200
    return html.unescape(response.text)


def _selected(text, name):
    body = re.search(rf'<select[^>]*name="{name}"[^>]*>(.*?)</select>', text, re.S).group(1)
    return re.findall(r'<option value="([^"]*)" selected>', body)


def _options(text, name):
    body = re.search(rf'<select[^>]*name="{name}"[^>]*>(.*?)</select>', text, re.S).group(1)
    return re.findall(r'<option value="([^"]*)"[^>]*>([^<]*)</option>', body)


def _callout(text):
    return re.search(r'<div class="q9-callout">(.*?)</div>', text, re.S).group(1)


def _absence(db, start, end):
    db.add(Absence(start=start, end=end, category="maladie", created_by=PARENT, created_by_role="parent"))
    db.commit()


def _saved(db, stage):
    db.expire_all()
    row = db.get(Stage, stage.id)
    return row.due_weekday, row.period_mode, row.late_days, row.max_reminders, row.max_days_back


# --------------------------------------------------------------------------- manual editor

def test_schedule_tab_shows_and_saves_the_weekly_settings(stage, db, admin):
    text = _page(admin, stage)
    labels = re.findall(r'<label class="flabel"[^>]*>([^<]*)</label>', text)
    assert labels == ["Start", "End", "Due day", "Questionnaire covers", "Reminder time", "School breaks",
                      "Available until", "Maximum reminders", "Fill in back up to"]
    assert _selected(text, "due_weekday") == ["4"] and _selected(text, "period_mode") == ["choice"]
    assert "School days after the due day to still send this week’s questionnaire." in text

    response = _schedule(admin, stage, due_weekday="2", period_mode="day", late_days="3", max_reminders="0",
                         max_days_back="30", reminder_time="17:30")
    assert response.status_code == 303
    assert _saved(db, stage) == (2, "day", 3, 0, 30)
    row = db.get(Stage, stage.id)
    assert (row.reminder_time, row.start_date, row.reminders_on) == ("17:30", date(2026, 9, 14), True)
    text = _page(admin, stage)
    assert _selected(text, "due_weekday") == ["2"] and _selected(text, "period_mode") == ["day"]


@pytest.mark.parametrize("due, late, sentence", [
    (4, 1, "due Friday, accepted until Monday."),
    (4, 0, "due Friday, accepted until the end of that day."),
    (1, 2, "due Tuesday, accepted until Thursday."),
    (4, 5, "due Friday, accepted for 5 more school days."),          # "until Friday" would read as the same day
    (5, 1, "due Friday, accepted until Monday."),                    # Saturday has no school: the engine moves it
])
def test_summary_is_computed_from_the_settings(stage, db, admin, due, late, sentence):
    stage.due_weekday, stage.late_days = due, late
    db.commit()
    callout = _callout(_page(admin, stage))
    assert "One questionnaire expected each week, " + sentence in callout
    assert "extra ones (one per day) never raise the expected number" in callout


def test_summary_describes_an_ordinary_week_not_the_holiday_week(stage, db, admin):
    """The week in progress (30 Nov – 6 Dec) and later ones decide; one day off must not change the sentence."""
    _absence(db, date(2026, 12, 4), date(2026, 12, 4))
    assert "due Friday, accepted until Monday." in _callout(_page(admin, stage))


def test_summary_of_a_week_only_questionnaire_and_without_dates(stage, db, admin):
    stage.period_mode = "week"
    stage.start_date = stage.end_date = None
    stage.campaign.start_date = None
    db.commit()
    callout = _callout(_page(admin, stage))
    assert "due Friday, accepted until Monday." in callout and "one per day" not in callout


@pytest.mark.parametrize("lang, sentence", [
    ("fr", "à remplir le vendredi et accepté jusqu’au lundi."),
    ("lt", "jis pildomas penktadienį, priimamas iki pirmadienio imtinai."),
])
def test_summary_is_inflected_in_french_and_lithuanian(stage, admin, lang, sentence):
    admin.cookies.set("lang", lang)
    text = _page(admin, stage)
    assert sentence in _callout(text) and "wk.admin" not in text


@pytest.mark.parametrize("field, value", [
    ("due_weekday", "7"), ("due_weekday", "-1"), ("due_weekday", "x"), ("period_mode", "month"),
    ("late_days", "-1"), ("late_days", ""), ("max_reminders", "-1"), ("max_reminders", "two"),
    ("max_days_back", "-1"), ("max_days_back", "367"), ("max_days_back", ""), ("reminder_time", "25:00"),
])
def test_refused_settings_show_the_error_in_place_keep_the_input_and_save_nothing(stage, db, admin, field, value):
    changes = {"due_weekday": "2", "period_mode": "week", "late_days": "5", "max_reminders": "4",
               "max_days_back": "20", "end_date": "2026-12-11", field: value}
    response = _schedule(admin, stage, **changes)
    assert response.status_code == 422
    text = html.unescape(response.text)
    assert f'id="err-{field}"' in text and len(re.findall(r'id="err-', text)) == 1
    for name in ("late_days", "max_reminders", "max_days_back", "end_date"):
        tag = re.search(rf'<input[^>]*name="{name}"[^>]*>', text).group(0)
        assert f'value="{changes[name]}"' in tag, tag
    assert _selected(text, "due_weekday") == ["4" if field == "due_weekday" else "2"]
    assert _selected(text, "period_mode") == ["choice" if field == "period_mode" else "week"]
    assert _saved(db, stage) == (4, "choice", 1, 2, 14)
    assert db.get(Stage, stage.id).end_date == date(2026, 12, 18)


def test_settings_can_change_after_answers_and_do_not_move_them(stage, db, admin):
    user = db.scalar(select(User).where(User.email == PARENT))
    if user is None:
        user = User(google_sub="weekly-admin", email=PARENT, name="Weekly Parent")
        db.add(user)
        db.flush()
    sent = datetime(2026, 11, 27, 15, 0)
    entry = Entry(stage_id=stage.id, user_id=user.id, period_key="2026-11-27", observed_on=date(2026, 11, 27),
                  created_at=sent, updated_at=sent, answers={}, author_role="parent")
    db.add(entry)
    db.commit()
    assert _schedule(admin, stage, due_weekday="0", period_mode="week", max_days_back="7").status_code == 303
    assert _saved(db, stage) == (0, "week", 1, 2, 7)
    db.refresh(entry)
    assert (entry.period_key, entry.observed_on) == ("2026-11-27", date(2026, 11, 27))


@pytest.mark.parametrize("on", [True, False])
def test_weekly_schedule_tab_has_the_reminder_switch_and_advanced_block(stage, db, admin, on):
    """Sheet 1: the weekly tab shows the Email reminder switch and the Advanced scheduling block."""
    stage.reminders_on = on
    db.commit()
    form = re.search(r'<form[^>]*id="schedule-form".*?</form>', _page(admin, stage), re.S).group(0)
    switch = re.search(r'<input type="checkbox" class="switch" name="reminders_on" value="1"( checked)?>', form)
    assert switch and bool(switch.group(1)) is on
    assert 'name="reminders_on" type="hidden"' not in form and 'type="hidden" name="reminders_on"' not in form
    assert 'id="custom-schedule"' in form and "?section=respondents" in form
    assert form.index('name="reminders_on"') < form.index('id="custom-schedule"') < form.index('class="q9-callout"')
    assert _schedule(admin, stage, reminders_on="" if on else "1").status_code == 303
    db.expire_all()
    assert db.get(Stage, stage.id).reminders_on is (not on)


@pytest.mark.parametrize("periodicity", ["once", "daily", "custom"])
def test_other_frequencies_keep_their_fields_and_ignore_weekly_ones(stage, db, admin, periodicity):
    stage.periodicity = periodicity
    db.commit()
    text = _page(admin, stage)
    for name in ("due_weekday", "period_mode", "max_days_back"):
        assert f'name="{name}"' not in text
    assert 'class="switch" name="reminders_on"' in text and "Number of days after the expected date." in text
    assert "expected submissions." in _callout(text)
    if periodicity != "custom":
        assert _schedule(admin, stage, due_weekday="9", period_mode="week", max_days_back="0",
                         late_days="-1").status_code == 303
        assert _saved(db, stage) == (4, "choice", 1, 2, 14)


# --------------------------------------------------------------------------- guided setup

def test_step4_saves_the_due_day_without_moving_the_start(stage, db, admin):
    text = html.unescape(admin.get(f"/admin/stages/{stage.id}/setup/4").text)
    assert _selected(text, "weekday") == ["4"]                      # the due day, not the Monday of the start date
    assert _options(text, "late_days") == [("0", "End of the due day"), ("1", "One school day later"),
                                           ("3", "Three school days later")]
    assert _options(text, "max_days_back") == [("7", "7 days"), ("14", "14 days"), ("21", "21 days"),
                                               ("30", "30 days")]
    response = _step4(admin, stage, weekday="2", late_days="3", period_mode="week", max_days_back="21")
    assert response.status_code == 303 and response.headers["location"].endswith("/setup/5")
    assert _saved(db, stage) == (2, "week", 3, 2, 21)
    assert db.get(Stage, stage.id).start_date == date(2026, 9, 14)
    review = html.unescape(admin.get(f"/admin/stages/{stage.id}/setup/5").text)
    assert "Every Wednesday" in review and "Wednesday at 16:00" in review


def test_step4_keeps_values_set_in_the_manual_editor_selectable(stage, db, admin):
    stage.late_days, stage.max_days_back = 2, 10
    db.commit()
    text = html.unescape(admin.get(f"/admin/stages/{stage.id}/setup/4").text)
    assert _selected(text, "late_days") == ["2"] and ("2", "2 school days later") in _options(text, "late_days")
    assert _selected(text, "max_days_back") == ["10"] and ("10", "10 days") in _options(text, "max_days_back")


@pytest.mark.parametrize("posted, field", [
    ({"weekday": "7"}, "due_weekday"), ({"late_days": "-1"}, "late_days"), ({"period_mode": ""}, "period_mode"),
    ({"max_days_back": "-1"}, "max_days_back"), ({"reminder_time": "9h"}, "reminder_time"),
])
def test_step4_refuses_invalid_settings_in_place(stage, db, admin, posted, field):
    response = _step4(admin, stage, **{"end_date": "2026-12-11", "weekday": "1", "school_breaks": "include", **posted})
    assert response.status_code == 422
    text = html.unescape(response.text)
    assert re.findall(r'id="err-([a-z_]+)"', text) == [field]
    assert 'name="end_date" value="2026-12-11"' in text and _selected(text, "school_breaks") == ["include"]
    assert _selected(text, "weekday") == ["4" if field == "due_weekday" else "1"]
    assert _saved(db, stage) == (4, "choice", 1, 2, 14)
    assert db.get(Stage, stage.id).end_date == date(2026, 12, 18)


def test_expected_submissions_count_iso_weeks_and_skip_weeks_off(stage, db, admin):
    def expected():
        text = html.unescape(admin.get(f"/admin/stages/{stage.id}/setup/4").text)
        return re.search(r"<strong>(\d+) expected submissions\.</strong>", text).group(1)
    assert expected() == "28"                                       # 14 weeks × 2 respondents
    stage.start_date = date(2026, 9, 16)                            # a Wednesday: still the same 14 ISO weeks
    db.commit()
    assert expected() == "28"
    _absence(db, date(2026, 10, 26), date(2026, 11, 1))
    assert expected() == "26"


def test_list_and_review_name_the_due_day(stage, db, admin):
    stage.due_weekday = 2                                           # the questionnaire starts on a Monday
    db.commit()
    listing = html.unescape(admin.get(f"/admin/projects/{stage.campaign_id}/questionnaires").text)
    assert "Weekly · Wednesdays" in listing and "Weekly · Mondays" not in listing
    assert "Weekly · Wednesdays" in _page(admin, stage, "review")


# --------------------------------------------------------------------------- date question

def _date_question(db, stage, days=5):
    question = Question(key="observed", type="date", required=True, position=1, hidden=False, stage_id=stage.id,
                        labels={"fr": "Date", "lt": "Data", "en": "Observation date"}, roles=["parent"],
                        max_days_back=days)
    db.add(question)
    db.commit()
    return question


def _save_question(client, question, days):
    return client.post(f"/admin/questions/{question.id}", data={
        "csrf_token": csrf(client), "label_en": "Day observed", "translation_fr": "Date", "translation_lt": "Data",
        "roles_shown": "1", "roles": "parent", "required": "1", "placement": "questionnaire",
        "max_days_back": days, "action": "save"}, follow_redirects=False)


def test_weekly_date_question_shows_a_note_and_ignores_a_posted_limit(stage, db, admin):
    stage.max_days_back = 21
    question = _date_question(db, stage)
    note = "The questionnaire’s “Fill in back up to” setting applies (21 days)."
    for url in (f"/admin/questions/{question.id}/edit", f"/admin/stages/{stage.id}/questions/new?type=date"):
        if "new" in url:
            db.delete(question)
            db.commit()
        text = html.unescape(admin.get(url).text)
        assert note in text and 'name="max_days_back"' not in text
    question = _date_question(db, stage)
    assert _save_question(admin, question, "300").status_code == 303
    db.refresh(question)
    assert question.labels["en"] == "Day observed" and question.max_days_back == 5


def test_daily_date_question_keeps_its_own_limit(stage, db, admin):
    stage.periodicity = "daily"
    question = _date_question(db, stage)
    text = admin.get(f"/admin/questions/{question.id}/edit").text
    assert 'name="max_days_back" value="5"' in text
    assert _save_question(admin, question, "9").status_code == 303
    db.refresh(question)
    assert question.max_days_back == 9


def test_copies_keep_the_weekly_settings(stage, db, admin):
    """Duplicating a questionnaire or copying the project keeps due day, period mode and fill-back limit."""
    from app import projects
    stage.due_weekday, stage.period_mode, stage.max_days_back = 2, "week", 21
    db.commit()
    response = admin.post(f"/admin/stages/{stage.id}/duplicate", data={
        "csrf_token": csrf(admin), "name": "Weekly parent (copy)", "project_id": "this"})
    assert response.status_code == 303
    copy = db.scalar(select(Stage).where(Stage.campaign_id == stage.campaign_id).order_by(Stage.id.desc()))
    assert copy.id != stage.id
    assert (copy.due_weekday, copy.period_mode, copy.max_days_back) == (2, "week", 21)
    from app.db import Setting, Student
    student = Student(name="Weekly Learner", class_label="5e")
    db.add(student)
    db.flush()
    owner = db.get(Setting, "owner_email").value
    project = projects.copy_project(db, stage.campaign, names={"fr": "Copie", "lt": "", "en": "Copy"},
                                    student_id=student.id, by_email=owner,
                                    start_date=date(2027, 1, 4))
    db.flush()
    copied = db.scalar(select(Stage).where(Stage.campaign_id == project.id, Stage.position == stage.position))
    assert (copied.due_weekday, copied.period_mode, copied.max_days_back) == (2, "week", 21)
