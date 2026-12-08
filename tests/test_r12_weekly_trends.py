"""Round 12 (mockup 7, decisions 7, 8, 12): weekly questionnaires in Trends and completion.

One weekly questionnaire (due Friday, catch-up one school day), two parents, one item on a 0–4 scale:

* 23–29 Nov: Anna fills five days (4 each), Bruno one day (0);
* 30 Nov–6 Dec: Anna fills three days (2, 4, 4), Bruno one summary of the week (1);
* 7–13 Dec: Anna sends one day after the catch-up (Monday 14 Dec), Bruno nothing.
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from app import charts as CH, charts7 as D, weekly
from app.db import (Campaign, Entry, HolidayPeriod, HolidaySeries, ProjectMember, Question, QuestionCategory,
                    SavedChartView, Stage, StageRespondent)
from tests.conftest import ADMIN, csrf
from tests.helpers5 import account

ANNA, BRUNO, TEACH = "anna.w4@school.demo.edu", "bruno.w4@school.demo.edu", "teach.w4@school.demo.edu"
W48, W49, W50 = date(2026, 11, 23), date(2026, 11, 30), date(2026, 12, 7)
I18N = Path(__file__).resolve().parents[1] / "app" / "i18n"


def _stage(db, project, position, name, per, people):
    stage = Stage(campaign_id=project.id, position=position, name={"fr": name, "lt": name, "en": name},
                  start_date=date(2026, 11, 23), end_date=date(2026, 12, 18), periodicity=per,
                  due_weekday=4, late_days=1, max_reminders=2, max_days_back=14, period_mode="choice",
                  school_days_only=True, reminders_on=True, reminder_time="16:00", instruction={}, thanks={})
    db.add(stage)
    db.flush()
    for email in people:
        db.add(StageRespondent(stage_id=stage.id, email=email))
    return stage


def _question(db, stage, key, label, kind="scale", **extra):
    question = Question(key=key, type=kind, stage_id=stage.id, position=1, required=False,
                        labels={"fr": label, "lt": label, "en": label},
                        **({"min": 0, "max": 4} if kind == "scale" else {}), **extra)
    db.add(question)
    db.flush()
    return question


def _send(db, stage, user, key, sent, answers, role="parent"):
    _scope, start, _end = weekly.parse_key(key)
    entry = Entry(stage_id=stage.id, user_id=user.id, period_key=key, observed_on=start, created_at=sent,
                  updated_at=sent, answers=answers, author_role=role)
    db.add(entry)
    db.flush()
    return entry


@pytest.fixture
def world(app, db, new_client, login):
    app.state.clock = lambda: datetime(2026, 12, 16, 9, 0)          # Wednesday
    anna = account(db, ANNA, "Anna", role="parent")
    bruno = account(db, BRUNO, "Bruno", role="parent")
    teacher = account(db, TEACH, "Tess")
    project = Campaign(name={"fr": "Suivi", "lt": "Stebėjimas", "en": "Follow-up"},
                       start_date=date(2026, 11, 23), status="running", final_thanks={})
    db.add(project)
    db.flush()
    for email, role in ((ANNA, "parent"), (BRUNO, "parent"), (TEACH, "teacher")):
        db.add(ProjectMember(project_id=project.id, email=email, role=role))
    week = _stage(db, project, 1, "Weekly parents", "weekly", [ANNA, BRUNO])
    daily = _stage(db, project, 2, "Daily teacher", "daily", [TEACH])
    mood = _question(db, week, "w4_mood", "Mood at home")
    place = _question(db, week, "w4_place", "Where", "choice", options=[
        {"id": x, "label": {"fr": x, "lt": x, "en": x}, "hidden": False} for x in ("desk", "floor")])
    calm = _question(db, daily, "w4_calm", "Calm in class")
    for day in range(23, 28):
        _send(db, week, anna, f"2026-11-{day}", datetime(2026, 11, day, 15), {"w4_mood": 4, "w4_place": "desk"})
    _send(db, week, bruno, "2026-11-24", datetime(2026, 11, 24, 15), {"w4_mood": 0, "w4_place": "floor"})
    for day, value in ((1, 2), (2, 4), (3, 4)):
        _send(db, week, anna, f"2026-12-0{day}", datetime(2026, 12, day, 15),
              {"w4_mood": value, "w4_place": "desk"})
    _send(db, week, bruno, "2026-W49", datetime(2026, 12, 4, 15), {"w4_mood": 1, "w4_place": "floor"})
    for day, value in ((1, 1), (2, 2)):
        _send(db, daily, teacher, f"2026-12-0{day}", datetime(2026, 12, day, 15), {"w4_calm": value}, "teacher")
    db.commit()
    client = new_client()
    assert login(client, ADMIN, name="Owner").status_code == 303
    client.cookies.set("lang", "en")
    return {"project": project, "week": week, "daily": daily, "mood": mood, "place": place, "calm": calm,
            "anna": anna, "bruno": bruno, "client": client, "db": db, "app": app}


def _late_week(world):
    """Week of 7 Dec: Anna's only questionnaire arrives on Tuesday 15 Dec, after the catch-up."""
    _send(world["db"], world["week"], world["anna"], "2026-12-09", datetime(2026, 12, 15, 15), {"w4_mood": 3})
    world["db"].commit()


def _page(world, question="mood", **params):
    response = world["client"].get(f"/admin/projects/{world['project'].id}/charts", params={
        "lens": "time", "question": world[question].id, "period": "all", **params})
    assert response.status_code == 200
    return response


def _card(world, question="mood", **params):
    cards = _page(world, question, **params).context["dyn"]["timeline_charts"]
    assert len(cards) == 1
    return cards[0]


def _points(card) -> dict[str, dict[str, float]]:
    return {s["name"]: {p["date"]: round(p["value"], 2) for p in s["points"]} for s in card["series"]}


# ---------------------------------------------------------------- Over time

def test_days_average_each_respondent_first(world):
    assert _points(_card(world)) == {"Parent": {"23–29 Nov": 2.0, "30 Nov–6 Dec": 3.33}}


def test_week_summaries_are_their_own_series(world):
    assert _points(_card(world, weekly="summaries")) == {"Parent · week summaries": {"30 Nov–6 Dec": 1.0}}


def test_both_side_by_side_never_mixes_them(world):
    response = _page(world, weekly="both")
    card = response.context["dyn"]["timeline_charts"][0]
    assert _points(card) == {"Parent": {"23–29 Nov": 2.0, "30 Nov–6 Dec": 3.33},
                             "Parent · week summaries": {"30 Nov–6 Dec": 1.0}}
    # Hollow markers in both layouts, beside the days; the key figure is the days, not (3.33 + 1) / 2.
    page = response.text
    assert len(re.findall(r'<circle class="wk-hollow c\d+ s2" cx="[\d.]+" cy="[\d.]+" r="[\d.]+"><title>[^<]+', page)) == 2
    wide = card["plots"]["wide"]["markers"]
    hollow = [m for m in wide if m["marker"] == "hollow"]
    solid = [m for m in wide if m["marker"] != "hollow"]
    assert len(hollow) == 1 and len(solid) == 2
    assert hollow[0]["x"] > max(m["x"] for m in solid)
    assert hollow[0]["colour"] == solid[0]["colour"]
    kpis = dict(re.findall(r"<li class=\"[^\"]*\"><span>([^<]*)</span><strong>([^<]*)</strong>", page))
    assert kpis["Average · now"] == "3.3"


def test_answer_counts_are_shown_without_a_warning(world):
    page = _page(world, weekly="both").text
    table = page.split('class="table-wrap chart-data-desktop"', 1)[1].split("</table>", 1)[0]
    assert "<strong>3.3</strong><small>3 answers</small>" in table
    assert "<strong>1</strong><small>1 answer</small>" in table
    assert "r10-few" not in page


def test_switch_follows_the_mockup_and_only_with_a_weekly_questionnaire(world):
    page = _page(world).text
    form = re.search(r'<form class="wk-seg".*?</form>', page, re.S).group(0)
    assert "Weekly questionnaires:" in form
    assert re.findall(r'<button class="btn sm (\w+)" name="weekly" value="(\w+)" aria-pressed="(\w+)">([^<]+)',
                      form) == [("primary", "days", "true", "Days"),
                                ("secondary", "summaries", "false", "Week summaries"),
                                ("secondary", "both", "false", "Both, side by side")]
    assert page.index('class="dyn-card-controls"') < page.index('class="wk-seg"') < page.index('class="dyn-kpis"')
    assert "Week summaries are a separate series (hollow markers) and are never mixed with days." in page
    daily = _page(world, "calm").text
    assert "Calm in class" in daily
    assert "wk-seg" not in daily and "Weekly questionnaires:" not in daily and "wk-hollow" not in daily


def test_daily_questionnaires_do_not_change_with_the_switch(world):
    expected = {"Teacher": {"30 Nov–6 Dec": 1.5}}
    for view in ("days", "summaries", "both"):
        assert _points(_card(world, "calm", weekly=view)) == expected


@pytest.mark.parametrize("view", ["days", "both"])
def test_daily_steps_put_days_on_their_dates_and_never_a_summary(world, view):
    records = _records(world)
    assert {r.weekly_scope for r in records} == {"day", "week"}
    shown = D.weekly_records(records, view, "day")
    assert sorted((r.day, r.value) for r in shown if r.day >= W49) == [
        (date(2026, 12, 1), 2), (date(2026, 12, 2), 4), (date(2026, 12, 3), 4)]


def _records(world):
    query = D.parse_query({"questions": [str(world["mood"].id)]}, world["project"])
    return D.answer_records(world["db"], world["project"], query, world["app"].state.settings.tz, "en",
                            lambda key, **kw: key, viewer_email=ADMIN, viewer_role="admin", viewer_is_admin=True)


def test_a_daily_axis_on_the_page_plots_days_only(world):
    card = _card(world, weekly="both", step="day", period="custom", **{"from": "2026-11-30", "to": "2026-12-06"})
    values = [list(points.values()) for points in _points(card).values()]
    assert values == [[2.0, 4.0, 4.0]]


def test_choice_shares_follow_the_switch(world):
    both = _card(world, "place", weekly="both")["legacy"]
    shares = {s["name"]: {p["date"]: round(p["value"], 1) for p in s["points"]} for s in both["series"]}
    # 23–29 Nov: five "desk" of Anna and one "floor" of Bruno are two respondents, half and half.
    assert shares == {"Parent · desk": {"23.11": 50.0, "30.11": 100.0},
                      "Parent · floor": {"23.11": 50.0, "30.11": 0.0},
                      "Parent · week summaries · floor": {"30.11": 100.0}}
    page = _page(world, "place", weekly="both").text
    assert 'class="wk-seg"' in page and 'class="dyn-bar wk-hollow-bar' in page


def test_bars_draw_summaries_hollow(world):
    param = _card(world)["controls"]["chart_param"]
    page = _page(world, weekly="both", **{param: "bars"}).text
    assert 'class="dyn-bar r10-bar wk-hollow-bar' in page


# ---------------------------------------------------------------- saved analyses, CSV, navigation

def test_old_saved_analysis_means_days_and_a_new_one_keeps_the_choice(world):
    db, project, client = world["db"], world["project"], world["client"]
    old = SavedChartView(project_id=project.id, owner_email=ADMIN, name="Old", shared=False, params={
        "lens": "time", "questions": [str(world["mood"].id)], "period": "all"})
    db.add(old)
    db.commit()
    url = f"/admin/projects/{project.id}/charts"
    # A choice made earlier in the session does not leak into the saved analysis.
    _page(world, weekly="both")
    card = client.get(url, params={"view": old.id}).context["dyn"]["timeline_charts"][0]
    assert _points(card) == {"Parent": {"23–29 Nov": 2.0, "30 Nov–6 Dec": 3.33}}

    saved = client.post(f"/projects/{project.id}/dynamics/views", params={
        "lens": "time", "questions": world["mood"].id, "period": "all", "weekly": "summaries"},
        data={"csrf_token": csrf(client), "name": "Summaries", "scope": "private"})
    assert saved.status_code == 303 and "view=" in saved.headers["location"]
    response = client.get(saved.headers["location"])
    assert _points(response.context["dyn"]["timeline_charts"][0]) == {
        "Parent · week summaries": {"30 Nov–6 Dec": 1.0}}
    assert '<input type="hidden" name="weekly" value="summaries">' in response.text


def test_the_choice_is_kept_in_the_session_and_unknown_values_mean_days(world):
    assert "Parent · week summaries" in _points(_card(world, weekly="both"))
    assert "Parent · week summaries" in _points(_card(world))
    assert list(_points(_card(world, weekly="days"))) == ["Parent"]
    assert list(_points(_card(world))) == ["Parent"]
    assert D.parse_query({"weekly": "nonsense"}).weekly_view == "days"
    assert "weekly" not in D.parse_query({}).params()


def test_csv_exports_what_the_switch_shows(world):
    def rows(**extra):
        response = world["client"].get(f"/projects/{world['project'].id}/dynamics.csv", params={
            "lens": "time", "question": world["mood"].id, "period": "all", **extra})
        assert response.status_code == 200
        return [(r["series"], r["period"], r["value"], r["answers"])
                for r in csv.DictReader(io.StringIO(response.text))]
    days = [("Parent", "23–29 Nov", "2", "6"), ("Parent", "30 Nov–6 Dec", "3.3", "3")]
    assert rows() == days
    assert rows(weekly="both") == days + [("Parent · week summaries", "30 Nov–6 Dec", "1", "1")]


# ---------------------------------------------------------------- completion

def _completion(world, today):
    world["app"].state.clock = lambda: datetime.combine(today, datetime.min.time()).replace(hour=9)
    page = _page(world).text
    kpis = dict(re.findall(r"<li class=\"[^\"]*\"><span>([^<]*)</span><strong>([^<]*)</strong>", page))
    return kpis["Completion"]


def test_completion_counts_weeks_on_time_once(world):
    # Two complete weeks of two parents: 4 of 4, although Anna sent eight questionnaires.
    assert _completion(world, date(2026, 12, 10)) == "100 %"


def test_late_questionnaires_do_not_count(world):
    _late_week(world)
    # 7–13 Dec: expected from both, on time from nobody: 4 of 6.
    assert _completion(world, date(2026, 12, 16)) == "67 %"


def test_an_off_week_is_not_expected(world):
    series = HolidaySeries(name="Break")
    series.periods.append(HolidayPeriod(name={"fr": "Congé"}, start=W50, end=date(2026, 12, 13)))
    world["db"].add(series)
    world["db"].flush()
    world["project"].holiday_series_id = series.id
    world["db"].commit()
    assert _completion(world, date(2026, 12, 16)) == "100 %"


def _heat(world, today):
    world["app"].state.clock = lambda: datetime.combine(today, datetime.min.time()).replace(hour=9)
    response = world["client"].get(f"/admin/projects/{world['project'].id}/charts", params={
        "lens": "heatmap", "period": "all", "questionnaires": world["week"].id})
    assert response.status_code == 200
    (chart,) = [c for c in response.context["dyn"]["charts"] if c.get("kind") == "event_heatmap"]
    slots = {slot["start"] if isinstance(slot, dict) else slot.start:
             slot["key"] if isinstance(slot, dict) else slot.key for slot in chart["slots"]}
    return response.text, {
        (row["respondent_id"], monday): row["cells"][key]
        for row in chart["rows"] for monday, key in slots.items()}


def test_heatmap_shows_late_open_and_missed_weeks(world):
    text, cells = _heat(world, date(2026, 12, 14))                  # last catch-up day
    assert [(c["state"], c["open_week"]) for c in cells[(BRUNO, W50)]] == [("pending", True)]
    assert "Not sent yet, can still be sent" in text and "Sent late" not in text
    _late_week(world)
    text, cells = _heat(world, date(2026, 12, 16))
    assert [c["state"] for c in cells[(BRUNO, W50)]] == ["missed"]
    assert [(c["state"], c["late"], c["missed_week"]) for c in cells[(ANNA, W50)]] == [("completed", True, True)]
    assert [(c["state"], c["late"]) for c in cells[(ANNA, W48)]] == [("completed", False)] * 5
    assert [c["state"] for c in cells[(BRUNO, W49)]] == ["completed"]
    assert 'class="dyn-event-tile wk-late" title="Sent late"' in text


def test_project_timeline_uses_the_same_weeks(world):
    _late_week(world)
    db, tz = world["db"], world["app"].state.settings.tz
    people = {ANNA: world["anna"], BRUNO: world["bruno"]}
    cells = {(email, key): state for (email, _sid, key), (state, _sent) in CH.weekly_cells(
        db, world["week"], people, date(2026, 12, 16), tz).items()}
    assert cells == {(ANNA, "2026-W48"): "filled", (BRUNO, "2026-W48"): "filled",
                     (ANNA, "2026-W49"): "filled", (BRUNO, "2026-W49"): "filled",
                     (ANNA, "2026-W50"): "late", (BRUNO, "2026-W50"): "missed",
                     (ANNA, "2026-W51"): "open", (BRUNO, "2026-W51"): "open"}
    timeline = CH.campaign_timeline(db, world["project"], date(2026, 12, 16), tz, "admin",
                                    lambda key, **kw: f"{key} {kw.get('state', '')}", "en")
    rows = [[(c["state"], "wk.trends.late" in c["title"]) for c in row["cells"]]
            for row in timeline["rows"] if len(row["cells"]) == 4]               # the two parents
    assert sorted(rows) == [
        [("filled", False), ("filled", False), ("missed", False), ("open", False)],     # Bruno
        [("filled", False), ("filled", False), ("missed", True), ("open", False)]]      # Anna


# ---------------------------------------------------------------- the other cards

def _second_question(world):
    """"Sleep", answered in the week of 30 Nov only: Anna 4 on one day, Bruno 3 in the summary."""
    db = world["db"]
    category = QuestionCategory(project_id=world["project"].id, position=1,
                                labels={"fr": "Maison", "lt": "Namai", "en": "Home"})
    db.add(category)
    db.flush()
    sleep = _question(db, world["week"], "w4_sleep", "Sleep")
    for question in (world["mood"], sleep):
        question.category_id = category.id
    values = {"2026-12-01": 4, "2026-W49": 3}
    changed = [entry for entry in db.scalars(select(Entry).where(Entry.stage_id == world["week"].id)).all()
               if entry.period_key in values]
    assert len(changed) == 2
    for entry in changed:
        entry.answers = dict(entry.answers, w4_sleep=values[entry.period_key])
    db.commit()
    return category, sleep


def test_category_card_weights_respondents_and_splits_summaries(world):
    category, _sleep = _second_question(world)
    response = world["client"].get(f"/admin/projects/{world['project'].id}/charts", params={
        "lens": "time", "categories": category.id, "period": "all", "weekly": "both"})
    (card,) = [c for c in response.context["dyn"]["timeline_charts"] if c["type"] == "over_time"]
    # 30 Nov: mood 3.33/4 and sleep 4/4 of the days; mood 1/4 and sleep 3/4 of the summary.
    assert _points(card) == {"Parent": {"23–29 Nov": 50.0, "30 Nov–6 Dec": 91.67},
                             "Parent · week summaries": {"30 Nov–6 Dec": 50.0}}


def test_one_chart_card_has_the_switch_and_hollow_lines(world):
    _category, sleep = _second_question(world)
    response = world["client"].get(f"/admin/projects/{world['project'].id}/charts", params={
        "lens": "time", "question": [world["mood"].id, sleep.id], "period": "all", "show_as": "one",
        "weekly": "both"})
    (card,) = response.context["dyn"]["timeline_charts"]
    last = {s["name"]: round(s["points"][-1]["value"], 2) for s in card["series"]}
    assert last == {"Mood at home": 3.33, "Sleep": 4.0,
                    "Mood at home · week summaries": 1.0, "Sleep · week summaries": 3.0}
    assert 'class="wk-seg"' in response.text and 'class="wk-hollow' in response.text


def test_compare_two_periods_uses_the_days(world):
    card = _card(world, weekly="both", a="custom", a_from="2026-11-23", a_to="2026-11-29",
                 b="custom", b_from="2026-11-30", b_to="2026-12-06",
                 **{f"type[{world['mood'].id}]": "before_after"})
    assert card["type"] == "before_after"
    assert [(row["a_label"], row["b_label"]) for row in card["rows"]] == [("2", "3.3")]


def test_a_week_with_late_answers_only_is_one_missed_submission(world):
    from app.routes_trends9 import _missed_submissions
    _late_week(world)
    _send(world["db"], world["week"], world["anna"], "2026-12-10", datetime(2026, 12, 15, 16), {"w4_mood": 3})
    world["db"].commit()
    response = world["client"].get(f"/admin/projects/{world['project'].id}/charts", params={
        "lens": "heatmap", "period": "all", "questionnaires": world["week"].id})
    (chart,) = [c for c in response.context["dyn"]["charts"] if c.get("kind") == "event_heatmap"]
    assert _missed_submissions(chart["rows"]) == 2          # Anna's late week once, Bruno's empty week


@pytest.mark.parametrize("path", ["/admin/projects/{id}/charts?lens=heatmap&period=all",
                                  "/admin/projects/{id}/charts?lens=time&period=all", "/admin/projects/{id}",
                                  "/admin/projects/{id}/fill"])
def test_weekly_pages_do_not_query_per_week(world, path):
    """Calendar and entry queries stay flat when the questionnaire has 3 times more weeks behind it."""
    from sqlalchemy import event
    engine = world["app"].state.sessionmaker.kw["bind"]
    for stage in (world["week"], world["daily"]):
        stage.end_date = date(2027, 3, 26)
    world["db"].commit()

    def count(today):
        world["app"].state.clock = lambda: datetime.combine(today, datetime.min.time()).replace(hour=9)
        seen = []
        listener = lambda *args: seen.append(args[2])          # noqa: E731
        event.listen(engine, "before_cursor_execute", listener)
        try:
            assert world["client"].get(path.format(id=world["project"].id),
                                       follow_redirects=True).status_code == 200
        finally:
            event.remove(engine, "before_cursor_execute", listener)
        return (sum("FROM absences" in q for q in seen), sum("FROM entries" in q for q in seen))

    assert count(date(2027, 3, 24)) == count(date(2026, 12, 16))     # 18 weeks vs 4 weeks


# ---------------------------------------------------------------- texts

def test_texts_exist_in_three_languages(world):
    catalogs = {lang: json.loads((I18N / f"r9wt_{lang}.json").read_text(encoding="utf-8"))
                for lang in ("en", "fr", "lt")}
    assert catalogs["en"].keys() == catalogs["fr"].keys() == catalogs["lt"].keys()
    assert all(key.startswith("wk.trends.") for key in catalogs["en"])
    for lang, words in (("fr", ("Questionnaires hebdomadaires :", "Bilans de semaine", "Les deux, côte à côte")),
                        ("lt", ("Savaitiniai klausimynai:", "Savaitės apžvalgos", "Abu, greta"))):
        world["client"].cookies.set("lang", lang)
        page = _page(world, weekly="both").text
        assert all(word in page for word in words)
        assert "wk.trends." not in page
