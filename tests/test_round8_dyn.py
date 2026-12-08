from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from time import process_time

from sqlalchemy import event, select

from app import analytics8 as A8
from app import charts7 as D
from app import hierarchy as H
from app.db import (AccountPref, Campaign, ProjectMember, Question, QuestionCategory,
                    Entry, QuestionGroup, Stage, StageRespondent, User)
from scripts import seed_demo
from tests.conftest import ADMIN
from tests.test_round7e_dyn_regressions import record

ROOT = Path(__file__).resolve().parents[1]
# The mockups' clock (Thursday 3 Dec 2026, 17:30 Vilnius), the day after the demo data ends.
CLOCK = datetime(2026, 12, 3, 15, 30)


def _cpu_calibration() -> float:
    """CPU seconds of a fixed pure-Python workload on this worker (speed reference for CPU budgets)."""
    from tests.conftest import forbid_in_fast_lane
    forbid_in_fast_lane("The CPU-budget test")
    # A longer workload (≈10× the original 300 000 steps, scaled back) makes the reference far less
    # sensitive to scheduler noise when several pytest workers share the CPU; the unit is unchanged.
    started = process_time()
    sum(i * i for i in range(3_000_000))
    return (process_time() - started) / 10


def test_fix11_event_tiles_use_their_semantic_palette_and_css_classes():
    assert [D._event_tile_level("scale", value, 1, 5, "better")
            for value in range(1, 6)] == [1, 2, 3, 4, 5]
    assert [D._event_tile_level("scale", value, 1, 5, "worse")
            for value in range(1, 6)] == [5, 4, 3, 2, 1]
    assert [D._event_tile_level("change", value, None, None, "worse")
            for value in range(-2, 3)] == [5, 4, 3, 2, 1]
    assert D._event_tile_level("yesno", False, None, None, "better") == 1
    assert D._event_tile_level("yesno", True, None, None, "better") == 5
    assert D._event_tile_level("yesno", False, None, None, "worse") == 5
    assert D._event_tile_level("yesno", True, None, None, "worse") == 1
    assert D._event_tile_level("number", 10, 0, 20, "better") == 3
    assert D._event_tile_level("number", 10, 0, None, "better") is None
    assert D._event_tile_level("scale", "na", 1, 5, "better") is None
    assert D._event_tile_level("scale", 4, 1, 5, "none") is None
    current = [replace(record(date(2026, 12, 1), 2), direction="lower")]
    previous = [replace(record(date(2026, 11, 24), 4), direction="lower")]
    assert D._kpi(current, previous, (1, 1), "en", False,
                  lambda key, **_values: key)[1]["tone"] == "up"
    neutral = [replace(current[0], direction="none")]
    assert D._kpi(neutral, previous, (1, 1), "en", False,
                  lambda key, **_values: key)[1]["tone"] == ""

    css = (ROOT / "app/static/dyn.css").read_text(encoding="utf-8")
    for level in range(1, 6):
        assert f".dyn-event-tile.b{level}" in css
    template = (ROOT / "app/templates/dyn/_charts.html").read_text(encoding="utf-8")
    assert "tile.neutral_value" in template
    assert "dyn-event-palette" in template
    assert "t('r8d.not_expected') }}</span>" not in template


def test_fix11_daily_week_headers_are_localized_once_per_slot(app, db, new_client, login):
    app.state.clock = lambda: CLOCK
    result = seed_demo.create_demo(app)
    client = new_client()
    login(client, ADMIN, name="Owner")
    expected = {
        "en": ("Mon", "Sun"),
        "fr": ("Lun", "Dim"),
        "lt": ("Pir", "Sek"),
    }
    for language, (monday, sunday) in expected.items():
        client.cookies.set("lang", language)
        page = client.get(
            f"/admin/projects/{result['project_id']}/charts",
            params={"view_as": "heatmap", "compare": "role"},
        )
        assert page.status_code == 200
        # Fix10 T5: one shared header table; weekday spans carry their day-count class.
        table = page.text.split('<table class="dyn-event-table dyn-event-head">', 1)[1].split("</table>", 1)[0]
        head = table.split("</thead>", 1)[0]
        # Fix10 QA11 N7: each weekday carries its full label and a one-letter phone label.
        week_headers = re.split(r'<span class="dyn-event-weekdays days-\d">', head)[1:]
        assert len(week_headers) == 4
        assert all(f'<i title="{monday}"><span class="wd-long">{monday}</span>' in header
                   for header in week_headers)
        assert f'<i title="{sunday}"><span class="wd-long">{sunday}</span>' in week_headers[0]


def test_fix11_default_heatmap_is_four_calendar_weeks_ending_today(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    query = D.parse_query({"view_as": "heatmap", "compare": "role"}, project)
    window = D.resolve_window(project, query, seed_demo.TODAY)
    assert window.end == seed_demo.TODAY
    assert window.start == seed_demo.TODAY - timedelta(days=seed_demo.TODAY.weekday() + 21)
    translator = app.state.translations.translator("en")
    assert len(D.slots_for(db, project, window, "en", translator, seed_demo.TODAY)) == 4


def test_round8_query_state_round_trips_in_saved_view_shape(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    category = db.scalar(select(QuestionCategory).where(
        QuestionCategory.project_id == project.id, QuestionCategory.code == "A"))
    group = db.scalar(select(QuestionGroup).where(
        QuestionGroup.category_id == category.id, QuestionGroup.code == "A.1"))
    query = D.parse_query({
        "compare": "group", "categories": [str(category.id)], "groups": [str(group.id)],
        "value_mode": "raw", "schedule_times": ["afternoon"], "time_of_day": ["0"],
        f"atype[group:{group.id}]": "bars",
    }, project)
    assert query.categories == (category.id,) and query.groups == (group.id,)
    assert query.value_mode == "raw" and query.schedule_times == ("afternoon",)
    assert query.time_of_day == (0,)
    assert query.aggregate_chart_type_for(f"group:{group.id}") == "bars"
    assert D.parse_query(query.params(), project) == query
    saved = D.save_view(db, project.id, seed_demo.PROJECT_ADMIN, "Round 8 state", query.params())
    loaded, selected, modified = D.query_from_saved_view({"view": str(saved.id)}, project, [saved])
    assert loaded == query and selected is saved and modified is False


def test_saved_view_presents_question_text_instead_of_internal_key(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    question = db.scalar(select(Question).join(Stage).where(
        Stage.campaign_id == project.id, Question.key.like("%actual_dose")))
    saved = D.save_view(db, project.id, seed_demo.PROJECT_ADMIN,
                        f"Dose · {question.key}", D.DynamicsQuery().params())
    visible = D.visible_views(db, project.id, seed_demo.PROJECT_ADMIN, "en")
    shown = next(view for view in visible if view.id == saved.id).display_name
    assert question.key not in shown
    assert "Dose actually taken" in shown


def test_round8_demo_dynamics_category_change_and_event_heatmap(app, db, new_client, login):
    client = new_client()
    login(client, ADMIN, name="Owner")
    client.cookies.set("lang", "en")
    app.state.clock = lambda: CLOCK
    result = seed_demo.create_demo(app)
    project_id = result["project_id"]
    category = db.scalar(select(QuestionCategory).where(
        QuestionCategory.project_id == project_id, QuestionCategory.code == "A"))
    group = db.scalar(select(QuestionGroup).where(
        QuestionGroup.category_id == category.id, QuestionGroup.code == "A.1"))
    linked_groups = list(db.scalars(select(QuestionGroup).join(QuestionCategory).where(
        QuestionCategory.project_id == project_id, QuestionGroup.code.in_(("A.3", "C.3"))).order_by(
        QuestionGroup.code)).all())
    base = f"/admin/projects/{project_id}/charts"

    category_page = client.get(base, params={"compare": "category", "period": "4_weeks"})
    assert category_page.status_code == 200
    assert "Normalised (%)" in category_page.text
    assert "Complete linked questions" in category_page.text
    assert 'name="atype[category:compare]"' in category_page.text

    group_page = client.get(base, params={"groups": str(group.id), "compare": "role",
                                          "value_mode": "raw", "period": "4_weeks"})
    assert group_page.status_code == 200
    assert "Average (raw)" in group_page.text
    assert "Raw axis" in group_page.text

    linked_page = client.get(base, params=[("groups", str(item.id)) for item in linked_groups] + [
        ("compare", "role"), ("value_mode", "raw"), ("period", "4_weeks")])
    assert linked_page.status_code == 200
    # Round 9 explorer: compatible selected groups remain independent cards;
    # they are no longer averaged into one synthetic 0.0–3.5 axis.
    assert linked_page.text.count('class="card dyn-chart-card') == 2
    assert "A.3" in linked_page.text and "C.3" in linked_page.text
    assert linked_page.text.count("Raw axis") >= 2
    assert "Complete linked questions" in linked_page.text

    change_page = client.get(base, params={"compare": "question", "period": "4_weeks"})
    assert change_page.status_code == 200
    assert "Change since the reference point" in change_page.text
    assert "Axis −2…+2" in change_page.text and "No change" in change_page.text
    assert 'name="atype[change:selected]"' in change_page.text

    statements = []
    engine = app.state.sessionmaker.kw["bind"]
    listener = lambda *_args: statements.append(_args[2])
    event.listen(engine, "before_cursor_execute", listener)
    started = process_time()
    try:
        heatmap_page = client.get(base, params={"view_as": "heatmap", "groups": str(group.id),
                                                "compare": "question", "period": "4_weeks",
                                                "step": "week", "schedule_times": "morning"})
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    elapsed = process_time() - started
    # CPU-time budget: process time measures the work performed by this worker
    # without charging it for descheduling by parallel pytest workers. The SQL
    # statement count above remains the strict N+1 guard.
    heatmap_params = {"view_as": "heatmap", "groups": str(group.id), "compare": "question",
                      "period": "4_weeks", "step": "week", "schedule_times": "morning"}
    # Paired measurements: each heatmap render is timed right next to a calibration run, so both see the
    # same CPU contention (parallel pytest workers); the best pair's ratio is the guard.
    ratios = []
    for _ in range(4):
        calibration_run = _cpu_calibration()
        started = process_time()
        client.get(base, params=heatmap_params)
        render = process_time() - started
        elapsed = min(elapsed, render)
        ratios.append((render / calibration_run, render, calibration_run))
    assert heatmap_page.status_code == 200
    assert "Filling events" in heatmap_page.text
    assert "Respondent / row" in heatmap_page.text
    assert "Not expected" in heatmap_page.text and "Missed" in heatmap_page.text
    # Round 9 binding layout B moved refinements into the single Questions
    # picker; the former standalone Schedule/Time selects and AND note are gone.
    assert 'class="trends9-tree-respondents"' in heatmap_page.text
    assert 'class="trends9-respondent"' not in heatmap_page.text
    # v9.15.1: +3 fixed statements per page (questions / members / places of app/answering.py, once per request) —
    # a constant, not per row; the guard still catches any N+1.
    assert len(statements) < 125, Counter(statements).most_common(8)
    # Machine-independent budget: compare with a fixed pure-Python workload timed on the same worker, so a
    # slower CI runner does not fail the guard while a real slowdown of the heatmap still does
    # (measured ratio ≈ 15; the former 300 ms absolute budget was ≈ 20× on the reference machine).
    ratio, render, calibration = min(ratios)
    assert ratio < 20, (
        f"seeded heatmap used {render * 1000:.1f} ms CPU = {ratio:.1f}× the calibration "
        f"workload ({calibration * 1000:.1f} ms); budget 20×")

    for language, expected, forbidden in (
        ("fr", "Normalisée (%)", "Normalised (%)"),
        ("lt", "Normalizuota (%)", "Normalised (%)"),
        ("en", "Normalised (%)", "Normalisée (%)"),
    ):
        client.cookies.set("lang", language)
        localized = client.get(base, params={"groups": str(group.id), "period": "4_weeks"})
        assert localized.status_code == 200 and f'<html lang="{language}">' in localized.text
        assert expected in localized.text and forbidden not in localized.text


def test_compare_roles_uses_one_group_concept_card_with_all_role_series_and_kpis(
        app, db, new_client, login):
    """Fails on the per-question Compare-roles result (136 demo cards)."""
    app.state.clock = lambda: CLOCK
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    category = db.scalar(select(QuestionCategory).where(
        QuestionCategory.project_id == project.id, QuestionCategory.code == "A"))
    group = db.scalar(select(QuestionGroup).where(
        QuestionGroup.category_id == category.id, QuestionGroup.code == "A.1"))
    client = new_client()
    login(client, ADMIN, name="Owner")
    client.cookies.set("lang", "en")
    base = f"/admin/projects/{project.id}/charts"

    broad = client.get(base, params={"lens": "roles", "period": "4_weeks"})
    assert broad.status_code == 200
    assert broad.context["status_count"] < 50
    attention = [chart for chart in broad.context["dyn"]["charts"]
                 if chart["title"] == "Attention and concentration by role"]
    assert len(attention) == 1
    assert {series["key"] for series in attention[0]["series"]} == {
        "role:teacher", "role:parent", "role:student"}
    assert len(attention[0]["kpi"]) == 4

    focused = client.get(base, params={
        "lens": "roles", "groups": str(group.id), "period": "4_weeks"})
    assert focused.status_code == 200
    assert focused.context["status_count"] == 1
    (chart,) = focused.context["dyn"]["charts"]
    assert chart["title"] == "Attention and concentration by role"
    assert {series["key"] for series in chart["series"]} == {
        "role:teacher", "role:parent", "role:student"}
    assert len(chart["kpi"]) == 4
    assert "Showing 1 chart" in focused.text


def test_reader_heatmap_is_compact_by_default_and_expands_on_request(
        app, db, new_client, login):
    """Fails on the reader page that eagerly rendered every question row."""
    result = seed_demo.create_demo(app)
    client = new_client()
    login(client, seed_demo.READER, name="Reader Demo")
    client.cookies.set("lang", "en")
    params = {"project": result["project_id"]}

    compact = client.get("/reader/charts", params=params)
    assert compact.status_code == 200
    heatmap = compact.text.split('id="reader-heatmap"', 1)[1].split('<div class="dyn-heat-legend">', 1)[0]
    visible = heatmap.split('<details class="dyn-event-detail"', 1)[0]
    assert visible.count('class="dyn-event-subrow ') == 1          # one compact visible row
    assert "Show all rows (" in heatmap
    assert len(compact.content) <= 256 * 1024

    expanded = client.get("/reader/charts", params={**params, "heatmap_rows": "all"})
    assert expanded.status_code == 200
    heatmap = expanded.text.split('id="reader-heatmap"', 1)[1].split("</section>", 1)[0]
    assert heatmap.count('class="dyn-event-subrow ') > 1
    assert "Show compact view" in heatmap


def test_heatmap_defaults_to_four_week_event_rows_for_every_question_type(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    query = D.parse_query({"view_as": "heatmap", "compare": "role"}, project)
    assert (query.period, query.step) == ("4_weeks", "week")
    switched = D.parse_query({"view_as": "heatmap", "current_view_as": "over_time",
                              "current_period": "all", "step": "auto"}, project)
    assert (switched.period, switched.step) == ("4_weeks", "week")

    translator = app.state.translations.translator("en")
    rows = D.answer_records(
        db, project, query, app.state.settings.tz, "en", translator,
        viewer_email=seed_demo.PROJECT_ADMIN, viewer_role="admin", viewer_is_admin=True)
    model = D.build_charts(
        db, project, query, rows, seed_demo.TODAY, app.state.settings.tz, "en", translator,
        viewer_email=seed_demo.PROJECT_ADMIN, viewer_role="admin", viewer_is_admin=True)

    assert [chart["kind"] for chart in model["charts"]] == ["event_heatmap"]
    heatmap = model["charts"][0]
    assert len(heatmap["slots"]) == 4
    assert {row["row_kind"] for row in heatmap["rows"]} == {"question"}
    labels = {row["label"] for row in heatmap["rows"]}
    assert any("A.1.1" in label for label in labels)
    assert any("E.2.1" in label or "F.1" in label for label in labels)
    assert any("mg" in label for label in labels)
    daily_rows = [row for row in heatmap["rows"] if row["fixed_weekdays"]]
    expected_counts = {
        slot["key"]: sum(
            (slot["start"] + timedelta(days=offset)).weekday() < 5
            for offset in range((slot["end"] - slot["start"]).days + 1)
        )
        for slot in heatmap["slots"]
    }
    assert daily_rows and all(
        len(tiles) == expected_counts[slot_key]
        for row in daily_rows for slot_key, tiles in row["cells"].items()
    )
    assert not any(chart["kind"] == "heatmap" for chart in model["charts"])


def test_default_heatmap_renders_four_fitted_week_columns_without_scroll_wrapper(
        app, db, new_client, login):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    query = D.parse_query({"view_as": "heatmap", "compare": "role"}, project)
    assert (query.period, query.step) == ("4_weeks", "week")

    client = new_client()
    login(client, ADMIN, name="Owner")
    client.cookies.set("lang", "en")
    page = client.get(f"/admin/projects/{project.id}/charts",
                      params={"view_as": "heatmap", "compare": "role"})
    assert page.status_code == 200
    # Fix10 T5: one shared header table above every respondent block.
    assert '<table class="dyn-event-table dyn-event-head">' in page.text
    event_table = page.text.split('<table class="dyn-event-table dyn-event-head">', 1)[1].split("</table>", 1)[0]
    header = event_table.split("</thead>", 1)[0]
    assert header.count("<th>") + header.count('<th class="') == 5
    assert '<div class="dyn-event-fit">' in page.text
    assert '<div class="dyn-event-scroll">' not in page.text


def test_daily_heatmap_uses_only_fixed_expected_weekday_columns_and_never_overflows():
    monday = date(2026, 11, 2)
    slot = {"key": "week", "start": monday, "end": monday + timedelta(days=6),
            "label": "02.11"}
    group = {"respondent_id": "student@example.test", "stage_id": 1,
             "role": "student", "label": "Student", "questionnaire_label": "Daily",
             "fixed_weekdays": True, "daily_layout": True,
             "expected_weekdays": (0, 1, 2, 3, 4),
             "questions": [{"id": "mood", "label": "Mood"}]}
    expected = [
        {"respondent_id": group["respondent_id"], "stage_id": 1,
         "period_key": f"daily:{monday + timedelta(days=offset)}", "subject_id": None,
         "event_date": monday + timedelta(days=offset)}
        for offset in range(5)
    ]
    completed = [
        {**expected[0], "entry_id": 1, "at": datetime(2026, 11, 2, 18, 0),
         "answers": {"mood": 3}},
        # A weekend entry is outside this questionnaire's expected weekdays.
        {"respondent_id": group["respondent_id"], "stage_id": 1,
         "period_key": "daily:2026-11-07", "subject_id": None,
         "event_date": monday + timedelta(days=5),
         "entry_id": 2, "at": datetime(2026, 11, 7, 18, 0),
         "answers": {"mood": 4}},
    ]
    row = A8.build_heatmap([slot], [group], expected, completed)["rows"][0]
    tiles = row["cells"]["week"]
    assert row["daily_layout"] is True
    assert row["expected_weekdays"] == (0, 1, 2, 3, 4)
    assert [tile["event_date"].weekday() for tile in tiles] == [0, 1, 2, 3, 4]
    assert [tile["state"] for tile in tiles] == ["completed", "missed", "missed", "missed", "missed"]

    template = (ROOT / "app/templates/dyn/_charts.html").read_text(encoding="utf-8")
    assert "not row.daily_layout" in template


def test_heatmap_question_subrows_follow_questionnaire_hierarchy_order(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    query = D.parse_query({"view_as": "heatmap", "compare": "question"}, project)
    translator = app.state.translations.translator("en")
    records = D.answer_records(
        db, project, query, app.state.settings.tz, "en", translator,
        viewer_email=ADMIN, viewer_role="admin", viewer_is_admin=True)
    chart = D.build_charts(
        db, project, query, records, seed_demo.TODAY, app.state.settings.tz, "en", translator,
        viewer_email=ADMIN, viewer_role="admin", viewer_is_admin=True)["charts"][0]

    stage = next(stage for stage in project.stages if stage.periodicity == "daily"
                 and stage.school_days_only)
    respondent = next(row["respondent_id"] for row in chart["rows"] if row["stage_id"] == stage.id)
    actual = [row["question_id"] for row in chart["rows"]
              if row["stage_id"] == stage.id and row["respondent_id"] == respondent]
    expected = [question.key for question in H.ordered_questions(db, stage.id)
                if question.type in D.EVENT_HEATMAP_TYPES]
    assert actual == expected


def test_event_heatmap_contains_only_scale_change_number_and_yesno_rows(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    query = D.parse_query({"view_as": "heatmap", "compare": "question"}, project)
    translator = app.state.translations.translator("en")
    records = D.answer_records(
        db, project, query, app.state.settings.tz, "en", translator,
        viewer_email=ADMIN, viewer_role="admin", viewer_is_admin=True)
    chart = D.build_charts(
        db, project, query, records, seed_demo.TODAY, app.state.settings.tz, "en", translator,
        viewer_email=ADMIN, viewer_role="admin", viewer_is_admin=True)["charts"][0]
    questions = {question.key: question for question in D.project_questions(project)}
    shown_types = {questions[row["question_id"]].type for row in chart["rows"]
                   if row["question_id"] is not None}
    shown_labels = {row["label"] for row in chart["rows"]}
    assert shown_types <= set(D.EVENT_HEATMAP_TYPES) == {"scale", "change", "number", "duration", "yesno"}
    assert not any("Day type" in label for label in shown_labels)


def test_event_heatmap_badge_reports_real_scale_ranges_and_number_units(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    expected = {
        "en": "Scales 0–3 / 0–4 · Unit · mg",
        "fr": "Échelles 0–3 / 0–4 · Unité · mg",
        "lt": "Skalės 0–3 / 0–4 · Matavimo vienetas · mg",
    }
    for language, badge in expected.items():
        translator = app.state.translations.translator(language)
        query = D.parse_query({"view_as": "heatmap", "compare": "question"}, project)
        records = D.answer_records(
            db, project, query, app.state.settings.tz, language, translator,
            viewer_email=ADMIN, viewer_role="admin", viewer_is_admin=True)
        chart = D.build_charts(
            db, project, query, records, seed_demo.TODAY, app.state.settings.tz,
            language, translator, viewer_email=ADMIN, viewer_role="admin",
            viewer_is_admin=True)["charts"][0]
        assert chart["value_badge"] == badge
        assert "1–5" not in chart["value_badge"]


def test_demo_parent_daily_seed_covers_weekends_with_explicit_realistic_misses(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    stage = next(stage for stage in project.stages
                 if stage.periodicity == "daily" and not stage.school_days_only)
    entries = list(db.scalars(select(Entry).where(Entry.stage_id == stage.id)).all())
    by_day = {entry.observed_on: entry for entry in entries}
    calendar = D.calendar_for(db, project)
    expected_days = set()
    day = stage.start_date
    while day <= min(stage.end_date, seed_demo.TODAY):
        if not calendar.day_off(day, school_days_only=False):
            expected_days.add(day)
        day += timedelta(days=1)

    assert expected_days - set(by_day) == set(seed_demo.PARENT_MISSED_DAYS)
    day_type = next(question for question in D.project_questions(project)
                    if question.stage_id == stage.id and question.key.endswith("day_type"))
    weekend_entries = [entry for entry in entries if entry.observed_on.weekday() >= 5]
    assert weekend_entries
    assert all(entry.answers[day_type.key] == "weekend" for entry in weekend_entries)


def test_round8_demo_lines_never_cross_optional_periods(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    query = D.DynamicsQuery(compare="category", period="questionnaire", step="week")
    translator = app.state.translations.translator("en")
    rows = D.answer_records(
        db, project, query, app.state.settings.tz, "en", translator,
        viewer_email=seed_demo.PROJECT_ADMIN, viewer_role="admin", viewer_is_admin=True)
    model = D.build_charts(
        db, project, query, rows, seed_demo.TODAY, app.state.settings.tz, "en", translator)

    checked = set()
    for chart in model["charts"]:
        chart_type = ("category" if chart.get("r8_aggregate") else
                      "number" if chart.get("number_chart") else
                      "change" if chart.get("fixed_change_axis") else None)
        if chart_type is None or chart["kind"] != "lines":
            continue
        checked.add(chart_type)
        slots = chart["slots"]
        for series in chart["series"]:
            for segment in series["segments"]:
                left, right = segment["from"]["slot"], segment["to"]["slot"]
                assert not any(slot.optional for slot in slots[left:right + 1])
    assert checked == {"category", "number", "change"}


def test_change_chart_keeps_fixed_axis_for_fitted_saved_view(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    query = D.DynamicsQuery(compare="question", period="4_weeks", y_axis="fitted")
    saved = D.save_view(db, project.id, seed_demo.PROJECT_ADMIN, "Fitted change", query.params())
    loaded, _selected, _modified = D.query_from_saved_view({"view": str(saved.id)}, project, [saved])
    translator = app.state.translations.translator("en")
    rows = D.answer_records(
        db, project, loaded, app.state.settings.tz, "en", translator,
        viewer_email=seed_demo.PROJECT_ADMIN, viewer_role="admin", viewer_is_admin=True)
    model = D.build_charts(
        db, project, loaded, rows, seed_demo.TODAY, app.state.settings.tz, "en", translator)
    chart = next(item for item in model["charts"] if item.get("fixed_change_axis"))
    assert (chart["y_min"], chart["y_max"]) == (-2.0, 2.0)


def test_higher_is_worse_falling_value_is_green_down_arrow(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    group = db.scalar(select(QuestionGroup).join(Question).where(
        QuestionGroup.direction == "worse", Question.type == "scale").order_by(QuestionGroup.id))
    question = db.scalar(select(Question).where(
        Question.group_id == group.id, Question.type == "scale").order_by(Question.id))
    category = db.get(QuestionCategory, group.category_id)
    slots = [
        D.Slot("one", date(2026, 11, 2), date(2026, 11, 8), "one"),
        D.Slot("two", date(2026, 11, 9), date(2026, 11, 15), "two"),
    ]
    rows = [
        replace(record(date(2026, 11, 3), 4, stage=question.stage_id),
                question_id=question.id, question_key=question.key,
                scale_min=question.min, scale_max=question.max,
                category_id=category.id, group_id=group.id),
        replace(record(date(2026, 11, 10), 2, stage=question.stage_id),
                question_id=question.id, question_key=question.key,
                scale_min=question.min, scale_max=question.max,
                category_id=category.id, group_id=group.id),
    ]
    charts = D._r8_aggregate_charts(
        db, project, D.DynamicsQuery(groups=(group.id,), compare="role"), rows, slots,
        "en", app.state.translations.translator("en"))
    series = charts[0]["series"][0]
    assert series["trend_sign"] == 1
    assert series["delta_sign"] == -1
    template = (ROOT / "app/templates/dyn/_charts.html").read_text(encoding="utf-8")
    assert "series.delta_sign" in template


def test_event_heatmap_applies_viewer_privacy_to_assignment_only_rows(app, db, new_client, login):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    teacher_stage = db.scalar(select(Stage).where(
        Stage.campaign_id == project.id, Stage.periodicity == "custom"))
    for email, name, anonymous in (
        ("no-entry@school.demo.edu", "No Entry Teacher", False),
        ("hidden-no-entry@school.demo.edu", "Hidden No Entry Teacher", True),
    ):
        db.add(User(email=email, name=name))
        db.add(ProjectMember(project_id=project.id, email=email, role="teacher"))
        db.add(StageRespondent(stage_id=teacher_stage.id, email=email))
        if anonymous:
            db.add(AccountPref(email=email, anonymous_default=True))
    db.commit()

    clients = {}
    people = {email: name for email, name, _role in seed_demo.PEOPLE}
    for role, email in (("teacher", seed_demo.TEACHERS[0]),
                        ("reader", seed_demo.READER), ("parent", seed_demo.PARENTS[0])):
        client = new_client()
        assert login(client, email, name=people[email]).status_code == 303
        client.cookies.set("lang", "en")
        clients[role] = client

    params = {"project": project.id, "view_as": "heatmap", "compare": "category",
              "period": "4_weeks", "step": "week", "heatmap_rows": "all"}
    pages = {role: client.get("/reader/charts", params=params) for role, client in clients.items()}
    assert all(page.status_code == 200 for page in pages.values())
    assert seed_demo.STUDENT not in pages["teacher"].text
    assert "Self-assessment (student)" in pages["reader"].text
    assert "Self-assessment (student)" in pages["parent"].text
    for page in pages.values():
        assert "No Entry Teacher" in page.text
        assert "no-entry@school.demo.edu" not in page.text
        assert "hidden-no-entry@school.demo.edu" not in page.text
        assert "Hidden No Entry Teacher" not in page.text
        assert seed_demo.ANONYMOUS_TEACHER not in page.text


def test_time_of_day_filter_lists_configured_values_without_answers(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    configured = D.qstore.list_options(db)["moment"]
    options = D.filter_options([], project, "en", app.state.translations.translator("en"))
    assert [row["value"] for row in options["time_of_day"]] == [
        *(int(row["id"]) for row in configured), 0]
    assert options["time_of_day"][-1]["label"] == "No time of day"


def test_event_heatmap_has_details_overflow_and_axis_bands(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    query = D.DynamicsQuery(view_as="heatmap", compare="category", period="all", step="week")
    translator = app.state.translations.translator("en")
    rows = D.answer_records(
        db, project, query, app.state.settings.tz, "en", translator,
        viewer_email=seed_demo.PROJECT_ADMIN, viewer_role="admin", viewer_is_admin=True)
    model = D.build_charts(
        db, project, query, rows, seed_demo.TODAY, app.state.settings.tz, "en", translator,
        viewer_email=seed_demo.PROJECT_ADMIN, viewer_role="admin", viewer_is_admin=True)
    heatmap = next(item for item in model["charts"] if item["kind"] == "event_heatmap")
    assert heatmap["optional_bands"]
    assert heatmap["questionnaire_bands"]
    template = (ROOT / "app/templates/dyn/_charts.html").read_text(encoding="utf-8")
    assert '<details class="dyn-event-overflow">' in template
    assert "tiles[6:]" in template


def test_round8_dynamics_keys_are_complete_and_scoped():
    root = Path(__file__).resolve().parents[1] / "app" / "i18n"
    catalogs = {lang: json.loads((root / f"{lang}.json").read_text(encoding="utf-8"))
                for lang in ("fr", "lt", "en")}
    keys = {key for key in catalogs["en"] if key.startswith("r8d.")}
    assert keys and all({key for key in catalog if key.startswith("r8d.")} == keys
                        for catalog in catalogs.values())
    templates = "\n".join(path.read_text(encoding="utf-8") for path in (
        (ROOT / "app/templates/dyn/_charts.html"),))
    assert "r8a." not in templates and "r8f." not in templates



def test_heatmap_aggregate_tiles_are_rounded_percentages_and_na_has_no_percent(app, db, new_client, login):
    import re as _re
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    from app.db import QuestionCategory
    category = db.scalars(select(QuestionCategory).where(
        QuestionCategory.project_id == project.id)).first()
    client = new_client()
    login(client, ADMIN, name="Owner")
    client.cookies.set("lang", "en")
    params = {"view_as": "heatmap", "compare": "role", "value_mode": "normalised"}
    params["categories"] = str(category.id)
    page = client.get(f"/admin/projects/{project.id}/charts", params=params)
    assert page.status_code == 200
    tiles = _re.findall(r'<span class="dyn-event-tile[^"]*"[^>]*>([^<]*)<', page.text)
    assert tiles
    for text in tiles:
        assert "N/A%" not in text, text
        if text.endswith("%"):
            assert text[:-1].isdigit(), text


def test_selecting_every_option_equals_the_default_page(app, db, new_client, login):
    """Owner 2026-12-03: clicking a period button submitted every checked box and the page
    collapsed into one aggregate chart with teachers only."""
    import re as _re
    app.state.clock = lambda: CLOCK
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    translator = app.state.translations.translator("en")
    broad = D.DynamicsQuery(period="4_weeks")
    records = D.answer_records(
        db, project, broad, app.state.settings.tz, "en", translator,
        viewer_email=ADMIN, viewer_role="admin", viewer_is_admin=True,
    )
    options = D.filter_options(records, project, "en", translator)
    filter_fields = ("subjects", "roles", "questionnaires", "authors", "moments",
                     "weekdays", "categories", "groups", "questions")
    full = replace(broad, **{
        field: tuple(item["value"] for item in options[field]) for field in filter_fields
    })
    normalised = D.normalize_full_selection(full, options)
    assert all(not getattr(normalised, field) for field in filter_fields)
    client = new_client()
    login(client, ADMIN, name="Owner")
    client.cookies.set("lang", "en")
    url = f"/admin/projects/{project.id}/charts"
    default = client.get(url, params={"period": "4_weeks"}).text
    form = default[default.find('class="dyn-form'):]
    form = form[:form.find("</form>")]
    fields = []
    for tag in _re.findall(r"<input[^>]*>", form):
        name, value = _re.search(r'name="([^"]+)"', tag), _re.search(r'value="([^"]*)"', tag)
        kind = (_re.search(r'type="([^"]+)"', tag) or [None, "text"])[1]
        if not name or kind == "submit" or (kind in ("checkbox", "radio") and " checked" not in tag):
            continue
        fields.append((name.group(1), value.group(1) if value else ""))
    fields = [f for f in fields if f[0] != "period"] + [("period", "4_weeks")]
    after = client.get(url, params=fields).text
    count = lambda html: html.count('class="card dyn-chart-card')
    assert count(after) == count(client.get(url, params={"period": "4_weeks"}).text)
    assert count(after) > 1
    # Fix10 D4: role labels read Teacher, Parent, Student.
    assert ">Parent<" in after and ">Student<" in after


def test_dynamics_renders_charts_in_pages_of_twelve(app, db, new_client, login):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    client = new_client()
    login(client, ADMIN, name="Owner")
    client.cookies.set("lang", "en")
    url = f"/admin/projects/{project.id}/charts"
    first = client.get(url, params={"period": "all"}).text
    assert first.count('class="card dyn-chart-card') == D.CHART_PAGE_SIZE
    assert 'id="chart-more"' in first and "chart_page=2" in first and "period=all" in first
    second = client.get(url, params={"period": "all", "chart_page": "2"}).text
    assert second.count('class="card dyn-chart-card') == D.CHART_PAGE_SIZE
    assert "Showing charts 13–24" in second
