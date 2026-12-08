"""Round 12 W2: weekly questionnaires on the respondent side, through the real routes.

Calendar of the fixture: questionnaire 16 Nov – 18 Dec 2026, due Friday, 1 school day of catch-up, back up to 14
days. Expected texts, dates and keys are written out literally.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from app.db import Entry, FillDraft, ProjectMember, Question, User
from tests.conftest import ADMIN, csrf
from tests.helpers5 import account, campaign, entry
from tests.helpers_user5 import client_for
from tests.helpers_user6 import login_as

PARENT = "camille.parent@example.org"
TEACHER = "sam@school.demo.edu"
STUDENT = "kid@school.demo.edu"
READER = "morgan@school.demo.edu"
WEEK_49, WEEK_50 = "2026-W49", "2026-W50"          # 30 Nov–6 Dec, 7–13 Dec


class World:
    def __init__(self, app, db, new_client):
        self.app, self.db, self.new_client = app, db, new_client
        for email, name, role in ((PARENT, "Camille Martin", "parent"), (TEACHER, "Sam Lee", "teacher"),
                                  (STUDENT, "Emile D", "student"), (READER, "Morgan Davis", "reader")):
            account(db, email, name, role=role, lang="en")
        self.camp, (self.stage, self.daily) = campaign(db, "Demo", date(2026, 11, 16), [
            {"name": "Weekly", "start": date(2026, 11, 16), "end": date(2026, 12, 18), "per": "weekly", "due": 4,
             "late_days": 1, "resp": [PARENT, TEACHER, STUDENT], "questions": [
                 {"key": "obs_date", "type": "date", "required": True, "max_days_back": 2,
                  "label": "Observation date"},
                 {"key": "feeling", "type": "scale", "required": True, "label": "Mood"},
                 {"key": "q2", "label": "Q2"}, {"key": "q3", "label": "Q3"}, {"key": "q4", "label": "Q4"},
                 {"key": "q5", "label": "Q5"}, {"key": "q6", "label": "Q6"}, {"key": "q7", "label": "Q7"},
                 {"key": "note", "type": "text", "label": "Note"}]},
            {"name": "Daily", "start": date(2026, 11, 16), "end": date(2026, 12, 18), "per": "daily",
             "resp": [], "questions": [{"key": "day_q", "label": "Day question"}]}])
        for question in db.scalars(select(Question)):
            question.roles = ["teacher", "parent", "student"]
        for email, role in ((PARENT, "parent"), (TEACHER, "teacher"), (STUDENT, "student"), (READER, "reader")):
            db.add(ProjectMember(project_id=self.camp.id, email=email, role=role, read_access=role == "reader"))
        db.commit()
        self.url = f"/fill/{self.stage.id}"
        self.at(7)

    def at(self, day, hour=9, month=12):
        self.app.state.clock = lambda: datetime(2026, month, day, hour)

    def client(self, email=PARENT):
        client = login_as(self.new_client(), self.db, email)
        client.cookies.set("lang", "en")
        return client

    def first(self, client, scope, key, source, action="continue", **answers):
        """Post the first screen as a browser does: both lists are sent, the radio says which one counts."""
        data = {"csrf_token": csrf(client), "section": "1", "part": "1", "period_scope": scope,
                "period_day": "2026-12-07", "period_week": WEEK_50, "period_from": source, "action": action, **answers}
        data[f"period_{scope}"] = key
        return client.post(f"{self.url}?period={source}", data=data)

    def entries(self, email=PARENT):
        self.db.expire_all()
        return self.db.scalars(select(Entry).join(User).where(User.email == email, Entry.stage_id == self.stage.id)
                               .order_by(Entry.id)).all()

    def drafts(self, email=PARENT):
        self.db.expire_all()
        return {row.slot_key: row.answers for row in self.db.scalars(
            select(FillDraft).where(FillDraft.account_email == email))}

    def cards(self, client):
        page = client.get(f"/fill?project={self.camp.id}")
        assert page.status_code == 200
        return page, [card for group in page.context["groups"] for card in group["cards"]]


@pytest.fixture
def w(app, db, new_client):
    return World(app, db, new_client)


def options(page, name):
    """[(value, label, selected, disabled)] of one drop-down of the page."""
    body = re.search(rf'<select[^>]* name="{name}".*?</select>', page.text, re.S).group(0)
    return [(value, label, "selected" in flags, "disabled" in flags)
            for value, flags, label in re.findall(r'<option value="([^"]*)"([^>]*)>([^<]*)</option>', body)]


def checked_scope(page):
    return re.findall(r'name="period_scope" value="(\w+)" required checked', page.text)


# --------------------------------------------------------------------------- first screen

def test_first_screen_offers_days_and_weeks_instead_of_the_date_question(w):
    entry(w.db, PARENT, w.stage, "2026-12-03", {"feeling": 3}, created=datetime(2026, 12, 3, 10),
          observed=date(2026, 12, 3))
    entry(w.db, PARENT, w.stage, WEEK_49, {"feeling": 3}, created=datetime(2026, 12, 4, 10),
          observed=date(2026, 11, 30))
    page = w.client().get(w.url)
    assert page.status_code == 200
    assert "This questionnaire is for" in page.text
    assert "You can send one questionnaire per day and one summary per week." in page.text
    days = options(page, "period_day")
    assert days[0] == ("2026-12-07", "Mon 7 Dec 2026 · today", True, False)
    assert days[1] == ("2026-12-06", "Sun 6 Dec", False, False)
    assert days[4] == ("2026-12-03", "Thu 3 Dec · already sent", False, True)
    assert days[-1][0] == "2026-11-23" and len(days) == 15
    assert options(page, "period_week") == [
        (WEEK_50, "7–13 Dec 2026 · this week", True, False),
        (WEEK_49, "30 Nov–6 Dec · already sent", False, True),
        ("2026-W48", "23–29 Nov 2026", False, False)]
    assert checked_scope(page) == ["day"]
    assert "Today or up to 14 days back." in page.text
    assert 'name="obs_date"' not in page.text and "Observation date" not in page.text
    assert page.context["total"] == 8


@pytest.mark.parametrize("mode,shown,hidden", [("day", "period_day", "period_week"),
                                               ("week", "period_week", "period_day")])
def test_mode_shows_only_its_card_and_refuses_the_other_kind(w, mode, shown, hidden):
    w.stage.period_mode = mode
    w.db.commit()
    client = w.client()
    page = client.get(w.url)
    assert f'name="{shown}"' in page.text and f'name="{hidden}"' not in page.text
    assert checked_scope(page) == [mode]
    other, key = ("week", WEEK_50) if mode == "day" else ("day", "2026-12-07")
    refused = w.first(client, other, key, "2026-12-07", feeling="4")
    assert refused.status_code == 422 and "This day or week cannot be chosen" in refused.text
    assert w.entries() == []


def test_default_is_this_week_then_the_first_free_day(w):
    entry(w.db, PARENT, w.stage, "2026-12-07", {"feeling": 3}, created=datetime(2026, 12, 7, 6),
          observed=date(2026, 12, 7))
    client = w.client()
    page = client.get(w.url)
    assert checked_scope(page) == ["week"] and page.context["period_key"] == WEEK_50
    entry(w.db, PARENT, w.stage, WEEK_50, {"feeling": 3}, created=datetime(2026, 12, 7, 7), observed=date(2026, 12, 7))
    page = client.get(w.url)
    assert checked_scope(page) == ["day"] and page.context["period_key"] == "2026-12-06"


def test_choice_is_carried_to_every_part_review_and_the_stored_summary(w):
    client = w.client()
    moved = w.first(client, "week", "2026-W48", "2026-12-07", feeling="4")
    assert moved.status_code == 303
    assert moved.headers["location"] == f"{w.url}?section=1&part=2&period=2026-W48"
    second = client.get(moved.headers["location"])
    assert '<input type="hidden" name="period" value="2026-W48">' in second.text
    assert "Week · 23–29 Nov · summary" in second.text and 'name="period_day"' not in second.text
    common = {"csrf_token": csrf(client), "section": "1", "part": "2", "period": "2026-W48", "note": "calm"}
    back = client.post(w.url, data={**common, "action": "back"})
    assert back.headers["location"] == f"{w.url}?section=1&part=1&period=2026-W48"
    first = client.get(back.headers["location"])
    assert checked_scope(first) == ["week"]
    assert [row[0] for row in options(first, "period_week") if row[2]] == ["2026-W48"]
    review = client.post(w.url, data={**common, "action": "review"})
    assert review.status_code == 200 and "Week · 23–29 Nov · summary" in review.text
    assert 'name="period" value="2026-W48"' in review.text
    sent = client.post(w.url, data={"csrf_token": csrf(client), "period": "2026-W48", "action": "submit"})
    (row,) = w.entries()
    assert sent.headers["location"] == f"/entries/{row.id}/saved"
    assert (row.period_key, row.observed_on) == ("2026-W48", date(2026, 11, 23))
    # two weeks back although the date question itself allows two days: the questionnaire's own limit counts
    assert row.answers == {"obs_date": "2026-11-23", "feeling": 4, "note": "calm"}
    assert w.drafts() == {}
    saved = client.get(sent.headers["location"])
    assert (saved.context["answers"], saved.context["total"]) == (2, 8)


def test_day_choice_is_stored_as_the_observation_date(w):
    client = w.client()
    sent = w.first(client, "day", "2026-12-02", "2026-12-07", action="submit", feeling="5")
    assert sent.status_code == 303
    (row,) = w.entries()
    assert (row.period_key, row.observed_on) == ("2026-12-02", date(2026, 12, 2))
    assert row.answers == {"obs_date": "2026-12-02", "feeling": 5}


def test_changing_the_choice_moves_the_answers(w):
    client = w.client()
    w.first(client, "day", "2026-12-07", "2026-12-07", feeling="4", q2="2")
    client.post(w.url, data={"csrf_token": csrf(client), "section": "1", "part": "2", "period": "2026-12-07",
                             "note": "kept", "action": "save"})
    assert w.drafts() == {"2026-12-07": {"feeling": 4, "q2": 2, "note": "kept"}}
    w.first(client, "week", WEEK_50, "2026-12-07", feeling="4", q2="3")
    assert w.drafts() == {"W:2026-W50": {"feeling": 4, "q2": 3, "note": "kept"}}
    # autosave does the same and tells the page where the draft now is
    reply = w.first(client, "day", "2026-12-04", WEEK_50, action="autosave", feeling="4", q2="3")
    assert reply.json()["ok"] is True and reply.json()["period"] == "2026-12-04" and "open" not in reply.json()
    assert w.drafts() == {"2026-12-04": {"feeling": 4, "q2": 3, "note": "kept"}}


def test_two_questionnaires_in_progress_are_never_mixed(w):
    client = w.client()
    w.first(client, "day", "2026-12-04", "2026-12-04", feeling="1")
    w.first(client, "day", "2026-12-07", "2026-12-07", feeling="5")
    refused = w.first(client, "day", "2026-12-04", "2026-12-07", feeling="5")
    assert refused.status_code == 422
    assert "You have already started a questionnaire for this day or week." in refused.text
    assert f'href="{w.url}?period=2026-12-04"' in refused.text
    assert w.drafts() == {"2026-12-04": {"feeling": 1}, "2026-12-07": {"feeling": 5}}


def test_choosing_a_period_in_progress_from_an_empty_page_keeps_its_answers(w):
    client = w.client()
    client.post(w.url, data={"csrf_token": csrf(client), "section": "1", "part": "2", "period": "2026-12-04",
                             "note": "from Friday", "action": "save"})
    # the empty page of today posts an empty "note" when the part holding it is the one on screen
    reply = client.post(w.url, data={
        "csrf_token": csrf(client), "section": "1", "part": "2", "period_scope": "day", "period_day": "2026-12-04",
        "period_from": "2026-12-07", "note": "", "action": "autosave"})
    assert reply.json()["open"] == f"{w.url}?section=1&part=1&period=2026-12-04"
    assert w.drafts() == {"2026-12-04": {"note": "from Friday"}}


@pytest.mark.parametrize("scope,key,message", [
    ("day", "2026-12-08", "This day or week cannot be chosen"),            # future
    ("day", "2026-11-22", "This day or week cannot be chosen"),            # more than 14 days back
    ("week", "2026-W51", "This day or week cannot be chosen"),             # next week
    ("day", WEEK_50, "This day or week cannot be chosen"),                 # a week in the day list
    ("day", "nonsense", "This day or week cannot be chosen"),
    ("day", "2026-12-03", "You have already sent a questionnaire"),        # taken
    ("day", "", "Choose a day or a week."),
    ("", "", "Choose a day or a week."),
])
def test_server_checks_the_choice_and_keeps_the_answers(w, scope, key, message):
    entry(w.db, PARENT, w.stage, "2026-12-03", {"feeling": 3}, created=datetime(2026, 12, 3, 10),
          observed=date(2026, 12, 3))
    client = w.client()
    for action in ("submit", "continue"):
        refused = w.first(client, scope, key, "2026-12-07", action=action, feeling="4")
        assert refused.status_code == 422 and message in refused.text
        assert checked_scope(refused) == ["day"]
    auto = w.first(client, scope, key, "2026-12-07", action="autosave", feeling="4")
    assert auto.status_code == 422 and auto.json()["error"] == "period" and message in auto.json()["message"]
    assert [row.period_key for row in w.entries()] == ["2026-12-03"]
    assert w.drafts() == {"2026-12-07": {"feeling": 4}}


def test_hidden_period_is_checked_too_and_a_sent_one_opens_the_submission(w):
    client = w.client()
    data = {"csrf_token": csrf(client), "feeling": "4", "action": "submit", "section": "1", "part": "1"}
    assert client.post(w.url, data={**data, "period": "2026-12-09"}).status_code == 422
    assert w.entries() == []
    assert client.post(w.url, data={**data, "period": "2026-12-07"}).status_code == 303
    (row,) = w.entries()
    again = client.post(w.url, data={**data, "period": "2026-12-07"})
    assert again.status_code == 303 and again.headers["location"] == f"/entries/{row.id}/view"
    assert client.get(f"{w.url}?period=2026-12-07").context["entry"].id == row.id
    assert client.get(f"{w.url}?period=bad").status_code == 404
    assert client.get(f"{w.url}?period=2026-12-09").status_code == 403


def test_post_without_a_choice_is_today_or_this_week(w):
    client = w.client()
    assert client.post(w.url, data={"csrf_token": csrf(client), "feeling": "4"}).headers["location"] == "/fill"
    w.stage.period_mode = "week"
    w.db.commit()
    # an old client still sends the date question: it is ignored, not refused and not stored
    reply = client.post(w.url, data={"csrf_token": csrf(client), "feeling": "2", "obs_date": "2026-12-01"})
    assert reply.headers["location"] == "/fill"
    assert [(row.period_key, row.answers["obs_date"]) for row in w.entries()] == [
        ("2026-12-07", "2026-12-07"), (WEEK_50, "2026-12-07")]


def test_edit_keeps_the_period_and_its_date(w):
    client = w.client()
    w.first(client, "week", WEEK_49, "2026-12-07", action="submit", feeling="4")
    (row,) = w.entries()
    page = client.get(f"/entries/{row.id}/edit")
    assert page.status_code == 200 and "Week · 30 Nov–6 Dec · summary" in page.text
    assert 'name="obs_date"' not in page.text and 'name="period_scope"' not in page.text
    for action in ({"action": "save", "section": "1", "part": "1"}, {}):
        saved = client.post(f"/entries/{row.id}", data={"csrf_token": csrf(client), "feeling": "2",
                                                        "obs_date": "2026-12-05", **action})
        assert saved.status_code == 303
        (row,) = w.entries()
        assert (row.period_key, row.observed_on) == (WEEK_49, date(2026, 11, 30))
        assert row.answers == {"obs_date": "2026-11-30", "feeling": 2}


def test_a_heading_that_only_held_the_date_question_is_not_an_empty_section():
    from app.questions import without_date_question
    rows = [{"id": "c1", "type": "r8_category"}, {"id": "g1", "type": "r8_group"}, {"id": "d", "type": "date"},
            {"id": "c2", "type": "r8_category"}, {"id": "d2", "type": "date"}, {"id": "a", "type": "scale"}]
    assert [row["id"] for row in without_date_question(rows)] == ["c2", "a"]


def test_admin_preview_shows_the_choice(w, login):
    admin = client_for(w.new_client, login, ADMIN)
    admin.cookies.set("lang", "en")
    page = admin.get(f"/admin/stages/{w.stage.id}/preview/frame?role=parent")
    assert page.status_code == 200
    assert options(page, "period_day")[0][1] == "Mon 7 Dec 2026 · today"
    assert "Observation date" not in page.text and "r9-parent-overview-mobile\"" not in page.text


# --------------------------------------------------------------------------- Today (mockups 3 and 4)

def week_49_done(w, email=PARENT):
    entry(w.db, email, w.stage, "2026-12-02", {"feeling": 3}, created=datetime(2026, 12, 2, 10),
          observed=date(2026, 12, 2))


def test_today_before_the_due_day(w):
    week_49_done(w)
    page, (card,) = w.cards(w.client())
    assert card["week"]["badge"] == "Due Friday" and card["optional"]
    assert "Optional today · one questionnaire per day, for a day or the whole week" in page.text
    assert card["href"] == w.url and page.context["total"] == 0
    assert "Today (" not in page.text


def test_today_on_the_due_day(w):
    week_49_done(w)
    w.at(11)
    page, (card,) = w.cards(w.client())
    assert card["week"]["badge"] == "Due today" and not card["optional"]
    assert card["week"]["text"] == "About 2 minutes · accepted until Mon 14 Dec"
    assert "0 of 8 answered" in page.text and "Start questionnaire" in page.text
    assert page.context["total"] == 1 and "Today (1)" in page.text


def test_today_in_the_catch_up(w):
    w.at(14)
    client = w.client()
    page, cards = w.cards(client)
    assert [(card["week"]["badge"], card["title"], card["week"]["text"], card["week"]["action"]) for card in cards] == [
        ("Last week · until today", "Weekly · 7–13 Dec", "Last week has no questionnaire yet", "Fill in for last week"),
        ("Due Friday", "Weekly", "Optional today · this week 14–20 Dec", "Fill in")]
    assert page.context["total"] == 1
    opened = client.get(cards[0]["href"])
    assert checked_scope(opened) == ["week"]
    assert [row[0] for row in options(opened, "period_week") if row[2]] == [WEEK_50]
    assert [row[0] for row in options(opened, "period_day") if row[2]] == ["2026-12-13"]
    assert client.get(cards[1]["href"]).context["period_key"] == "2026-12-14"


def test_today_after_sending_and_the_day_after(w):
    week_49_done(w)
    w.at(9)
    client = w.client()
    w.first(client, "day", "2026-12-09", "2026-12-09", action="submit", feeling="4")
    row = w.entries()[-1]
    page, (card,) = w.cards(client)
    assert card["week"] == {
        "badge": "Sent today", "tone": "ok", "view": True, "action": "View",
        "text": "This week is done · you can add another questionnaire tomorrow",
        "note": "Day · Wed 9 Dec · edit until 23:59"}
    assert f'href="/entries/{row.id}/view">View</a>' in page.text
    assert (page.context["done"], page.context["total"]) == (1, 1)
    w.at(10)
    page, (card,) = w.cards(client)
    assert card["week"]["badge"] == "Week done" and card["optional"] and page.context["total"] == 0
    assert "Optional · add today’s observation or a summary of the week" in page.text
    assert client.get(card["href"]).context["period_key"] == "2026-12-10"


def test_today_summary_sent_today_says_until_when_it_can_be_edited(w):
    week_49_done(w)
    w.at(9)
    client = w.client()
    w.first(client, "week", WEEK_50, "2026-12-09", action="submit", feeling="4")
    _page, (card,) = w.cards(client)
    assert card["week"]["note"] == "Week · 7–13 Dec · summary · edit until Mon 14 Dec"


@pytest.mark.parametrize("email,layout,text", [
    (STUDENT, "r9-student-hero optional", "Optional · you can tell us about today or the whole week"),
    (TEACHER, "r9-lesson no-time optional", "Optional · add today’s observation or a summary of the week")])
def test_today_states_in_the_student_and_teacher_layouts(w, email, layout, text):
    entry(w.db, email, w.stage, "2026-12-07", {"feeling": 3}, created=datetime(2026, 12, 7, 10),
          observed=date(2026, 12, 7))
    w.at(9)
    page, (card,) = w.cards(w.client(email))
    assert card["week"]["badge"] == "Week done"
    assert layout in page.text and text in page.text and ">Week done</span>" in page.text


def test_resume_opens_the_slot_in_progress(w):
    w.at(14)
    client = w.client()
    w.first(client, "day", "2026-12-10", "2026-12-14", feeling="4")
    w.first(client, "week", "2026-W51", "2026-12-14", q2="1")
    _page, cards = w.cards(client)
    assert [card["href"] for card in cards] == [f"{w.url}?period=2026-12-10", f"{w.url}?period=2026-W51"]
    assert [card["week"]["action"] for card in cards] == ["Continue questionnaire"] * 2
    assert [card["answered"] for card in cards] == [1, 1]
    resumed = client.get(cards[0]["href"])
    assert resumed.status_code == 303 and "period=2026-12-10" in resumed.headers["location"]
    bare = client.get(w.url)                                    # the plain link is the current week's
    assert bare.status_code == 303 and "period=2026-W51" in bare.headers["location"]


# --------------------------------------------------------------------------- browser lane (skipped without Chromium)

@pytest.mark.parametrize("width", [1280, 390])
def test_browser_choice_layout_and_autosave(w, width):
    from tests.test_fix10_trends import _browser
    w.at(14)
    pw, browser, page = _browser(w.client(), width)
    try:
        page.goto(f"http://app.local/fill?project={w.camp.id}")
        assert page.locator(".wk-btn").count() == 2
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        page.goto(f"http://app.local{w.url}")
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        day, week = (page.locator(".wk-opt").nth(index).bounding_box() for index in (0, 1))
        if width == 390:
            assert week["y"] >= day["y"] + day["height"]
        else:
            assert week["x"] >= day["x"] + day["width"]
        # the scale's radio is visually covered by its styled label: set it as a click would
        page.locator('input[name="feeling"][value="4"]').evaluate(
            "e => { e.checked = true; e.dispatchEvent(new Event('change', {bubbles: true})); }")
        page.locator('select[name="period_week"]').select_option(WEEK_50)
        assert page.locator('input[name="period_scope"][value="week"]').is_checked()
        page.wait_for_timeout(800)
        assert w.drafts() == {"W:2026-W50": {"feeling": 4}}
        assert page.locator('input[name="period_from"]').input_value() == WEEK_50
        page.locator('select[name="period_day"]').select_option("2026-12-10")
        page.wait_for_timeout(800)
        assert w.drafts() == {"2026-12-10": {"feeling": 4}}
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


# --------------------------------------------------------------------------- labels, "Sent late", exports

@pytest.fixture
def late_world(w):
    """Week 16–22 Nov: due Fri 20, accepted until Mon 23. The summary was sent on Tue 1 Dec."""
    w.late = entry(w.db, PARENT, w.stage, "2026-W47", {"feeling": 2}, created=datetime(2026, 12, 1, 18, 15),
                   observed=date(2026, 11, 16))
    w.on_time = entry(w.db, PARENT, w.stage, "2026-12-02", {"feeling": 4}, created=datetime(2026, 12, 2, 18, 15),
                      observed=date(2026, 12, 2))
    for row in (w.late, w.on_time):
        row.author_role = "parent"
    w.db.commit()
    return w


def block(page, marker, row):
    """The list item of one entry."""
    start = page.text.index(f'id="{marker}-{row.id}"')
    return page.text[start:page.text.index("</summary>", start)]


def test_labels_for_the_respondent_without_any_late_mark(late_world):
    w = late_world
    client = w.client()
    mine = client.get("/entries")
    assert '<span class="wk-tag day">Day · Wed 2 Dec</span>' in block(mine, "entry", w.on_time)
    assert '<span class="wk-tag week">Week · 16–22 Nov · summary</span>' in block(mine, "entry", w.late)
    view = client.get(f"/entries/{w.late.id}/view")
    assert "Week · 16–22 Nov · summary" in view.text
    today, _cards = w.cards(client)
    form = client.get(w.url)
    for page in (mine, view, today, form):
        assert page.status_code == 200
        main = page.text.split("<main", 1)[1]
        assert not re.search(r"\blate\b", re.sub(r"<[^>]+>", " ", main), re.I)


def test_reader_list_and_csv(late_world):
    w = late_world
    reader = w.client(READER)
    query = f"project={w.camp.id}&range=all"
    page = reader.get(f"/reader/entries?{query}")
    assert "Sent late" in block(page, "entry", w.late) and "Week · 16–22 Nov · summary" in block(page, "entry", w.late)
    assert "Sent late" not in block(page, "entry", w.on_time) and "Day · Wed 2 Dec" in block(page, "entry", w.on_time)
    rows = list(csv.reader(io.StringIO(reader.get(f"/reader/entries.csv?{query}").text)))
    assert rows[0] == ["Date", "Questionnaire", "Respondent", "Question", "Answer",
                       "Period", "Period start", "Period end", "Sent late"]
    assert [row[5:] for row in rows[1:]] == [["Day", "2026-12-02", "2026-12-02", "No"],
                                             ["Week", "2026-11-16", "2026-11-22", "Yes"]]


def test_a_respondent_with_results_access_never_sees_the_mark_on_their_own_answer(late_world):
    w = late_world
    w.db.scalar(select(ProjectMember).where(ProjectMember.email == PARENT)).read_access = True
    other = entry(w.db, TEACHER, w.stage, "2026-W47", {"feeling": 2}, created=datetime(2026, 12, 1, 18),
                  observed=date(2026, 11, 16))
    client = w.client()
    page = client.get(f"/reader/entries?project={w.camp.id}&range=all")
    assert "Sent late" not in block(page, "entry", w.late) and "Sent late" in block(page, "entry", other)
    rows = list(csv.reader(io.StringIO(client.get(f"/reader/entries.csv?project={w.camp.id}&range=all").text)))
    assert sorted(row[8] for row in rows[1:]) == ["", "", "Yes"]


def test_admin_list_and_exports(late_world, login):
    w = late_world
    entry(w.db, PARENT, w.daily, "2026-12-02", {"day_q": 3}, created=datetime(2026, 12, 2, 19))
    admin = client_for(w.new_client, login, ADMIN)
    admin.cookies.set("lang", "en")
    page = admin.get(f"/admin?project={w.camp.id}")
    late, on_time = block(page, "submission", w.late), block(page, "submission", w.on_time)
    assert '<span class="badge warn">Sent late</span>' in late and "Week · 16–22 Nov · summary" in late
    assert "Sent late" not in on_time and "Day · Wed 2 Dec" in on_time
    names = ["period", "period_type", "period_start", "period_end", "sent_late"]
    expected = [["2026-W47", "week", "2026-11-16", "2026-11-22", "yes"],
                ["2026-12-02", "day", "2026-12-02", "2026-12-02", "no"],
                ["2026-12-02", "", "", "", ""]]
    exported = admin.get(f"/admin/export.csv?project={w.camp.id}").content.decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(exported)))
    assert [[row[name] for name in names] for row in rows] == expected
    assert [row["feeling"] for row in rows] == ["2", "4", ""]
    sheet = load_workbook(io.BytesIO(admin.get(f"/admin/export.xlsx?project={w.camp.id}").content)).active
    header, *cells = sheet.iter_rows(values_only=True)
    assert [[row[header.index(name)] or "" for name in names] for row in cells] == expected
    # an export without weekly answers keeps the columns it had
    daily = admin.get(f"/admin/export.csv?project={w.camp.id}&stage={w.daily.id}").content.decode("utf-8-sig")
    assert daily.splitlines()[0] == ("entry_id,teacher_email,teacher_name,day,created_at,updated_at,"
                                     "anonymous,project,questionnaire,period,day_q")


def test_long_export_has_the_period_columns(late_world, login):
    w = late_world
    w.db.scalar(select(Question).where(Question.key == "feeling")).allow_na = True       # one row per answer
    w.db.commit()
    admin = client_for(w.new_client, login, ADMIN)
    text = admin.get(f"/admin/export.csv?project={w.camp.id}").content.decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text)))
    assert [(row["period_type"], row["sent_late"], row["role"], row["question_code"], row["answer"]) for row in rows] \
        == [("week", "yes", "parent", "feeling", "2"), ("day", "no", "parent", "feeling", "4")]


@pytest.mark.parametrize("lang,day,week,late", [
    ("fr", "Jour · mer. 2 déc.", "Semaine · du 16 au 22 nov. · bilan", "Envoyé en retard"),
    ("lt", "Diena · Tr, gruod. 2 d.", "Savaitė · lapkr. 16–22 d. · apžvalga", "Išsiųsta pavėluotai")])
def test_labels_in_french_and_lithuanian(late_world, lang, day, week, late):
    w = late_world
    reader = w.client(READER)
    reader.cookies.set("lang", lang)
    page = reader.get(f"/reader/entries?project={w.camp.id}&range=all")
    assert day in block(page, "entry", w.on_time)
    assert week in block(page, "entry", w.late) and late in block(page, "entry", w.late)
    parent = w.client()
    parent.cookies.set("lang", lang)
    for path in (w.url, f"/fill?project={w.camp.id}", "/entries"):
        page = parent.get(path)
        assert page.status_code == 200 and "wk.resp." not in page.text and "wk.label." not in page.text


def test_sending_last_week_in_the_catch_up_shows_sent_today(w):
    """Decision 11: the catch-up week sent today stays on Today as "Sent today" + View until the day ends."""
    w.at(14)
    client = w.client()
    w.first(client, "week", WEEK_50, "2026-12-14", action="submit", feeling="4")
    row = w.entries()[-1]
    assert row.period_key == WEEK_50
    page, cards = w.cards(client)
    assert [(card["week"]["badge"], card["title"], card["week"]["action"]) for card in cards] == [
        ("Sent today", "Weekly · 7–13 Dec", "View"), ("Due Friday", "Weekly", "Fill in")]
    assert f'href="/entries/{row.id}/view">View</a>' in page.text
    assert cards[0]["week"]["text"] == "Last week is done"
    assert cards[1]["week"]["text"] == "Optional today · this week 14–20 Dec"
    assert (page.context["done"], page.context["total"]) == (1, 1)
    w.at(15)
    _page, cards = w.cards(client)
    assert [card["week"]["badge"] for card in cards] == ["Due Friday"]
