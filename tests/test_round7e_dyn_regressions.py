"""Round-7e Dynamics QA regressions; these assertions fail on the R7d base."""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from html.parser import HTMLParser
import colorsys
import re

import pytest
from sqlalchemy import event, select

from app import charts7 as D
from app.db import (Entry, HolidayPeriod, HolidaySeries, ProjectMember, ProjectTeacherSubject,
                    Role, SavedChartView, StageRespondent, Student)
from tests.admin5_fixtures import KID, JORDAN, SAM, MORGAN, post, role_clients, world  # noqa: F401
from tests.conftest import ADMIN


def tr(key, **values):
    names = {
        "r7d.holidays": "Holidays", "r7d.public_holiday": "Public holiday",
        "r7d.absent": "Absent", "r7d.weekend": "Weekend",
        "r7e.before_named": "Before {name}", "r7e.after_named": "After {name}",
        "r7e.custom_range": "Custom dates",
        **{f"weekday.{i}": name for i, name in enumerate(
            ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"))},
        **{f"month.{i}": str(i) for i in range(1, 13)},
    }
    return names.get(key, key).format(**values)


def record(day, value=4, *, role="teacher", series="Alice", kind="scale",
           options=None, stage=1, question="i:1"):
    return D.AnswerRecord(
        1, day, stage, f"Q{stage}", 1, question, "Mood", kind, value, role,
        series.lower(), f"email:{series.lower()}", series, False, 1, "Maths", False,
        None, "Morning", day.weekday(), False, options or {}, 1, 5)


class _DynamicsForm(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_form = False
        self.hidden = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form" and "dyn-form" in attrs.get("class", "").split():
            self.in_form = True
        elif self.in_form and tag == "input" and attrs.get("type") == "hidden":
            self.hidden[attrs.get("name")] = attrs.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form" and self.in_form:
            self.in_form = False


@pytest.fixture
def modern(db, world):
    student = Student(name="Example Student", class_label="4e")
    db.add(student); db.flush()
    world["c"].student_id = student.id
    db.add_all([
        ProjectMember(project_id=world["c"].id, email=SAM, role="teacher"),
        ProjectMember(project_id=world["c"].id, email=JORDAN, role="teacher"),
        ProjectMember(project_id=world["c"].id, email=MORGAN, role="reader", read_access=True),
        ProjectMember(project_id=world["c"].id, email=KID, role="student"),
        ProjectTeacherSubject(project_id=world["c"].id, email=SAM,
                              subject_id=world["maths"].id, position=1),
        ProjectTeacherSubject(project_id=world["c"].id, email=JORDAN,
                              subject_id=world["maths"].id, position=1),
    ])
    for entry in db.scalars(select(Entry).where(
            Entry.stage_id.in_([stage.id for stage in world["c"].stages]))):
        entry.subject_id = world["maths"].id
    db.commit()
    return world


def test_csp_safe_templates_have_no_inline_styles_and_use_buckets():
    sources = [
        open("app/templates/dyn/_charts.html", encoding="utf-8").read(),
        open("app/templates/trends9/page.html", encoding="utf-8").read(),     # admin + reader trends page
        open("app/templates/trends10/_cards.html", encoding="utf-8").read(),
    ]
    assert all("style=" not in source for source in sources)
    assert "dyn-cell {{ cell.css_class }} {{ cell.state }}" in sources[0]
    assert "b{{ cell.blue }}" in sources[0]
    assert '<rect class="dyn-rank-bar' in sources[0]
    assert 'width="{{' in sources[0]  # SVG geometry attributes are CSP-safe.


def test_week_slot_is_optional_when_all_school_days_are_holiday_or_absent(db):
    from tests.helpers5 import campaign
    project, _ = campaign(db, "Optional weeks", date(2027, 1, 1), [])
    series = HolidaySeries(name="Winter")
    series.periods.append(HolidayPeriod(
        name={"en": "Winter holidays", "fr": "Vacances", "lt": "Atostogos"},
        start=date(2027, 1, 4), end=date(2027, 1, 8)))
    db.add(series); db.flush(); project.holiday_series_id = series.id; db.flush()
    window = D.Window(date(2027, 1, 4), date(2027, 1, 10),
                      date(2026, 12, 28), date(2027, 1, 3), "week", "week")
    slots = D.slots_for(db, project, window, "en", tr, date(2027, 1, 15))
    # Weekend days do not turn a school-holiday week into a mixed, missed slot.
    assert len(slots) == 1 and slots[0].optional == "vac"
    assert not slots[0].expected
    assert D._segments([{"slot": 0}, {"slot": 2}], [slots[0], D.Slot(
        "x", date(2027, 1, 11), date(2027, 1, 17), "x", optional="vac"), D.Slot(
        "y", date(2027, 1, 18), date(2027, 1, 24), "y")]) == []


def test_time_chart_draw_models_cover_axis_band_spread_labels_stacking_and_collisions():
    slots = [D.Slot(str(i), date(2027, 1, 4 + i), date(2027, 1, 4 + i), str(i), expected=True)
             for i in range(3)]
    scale = [record(slots[0].start, 2, series="A"), record(slots[0].start, 5, series="A"),
             record(slots[1].start, 4, series="A"), record(slots[2].start, 4, series="A"),
             record(slots[2].start, 4, series="B")]
    fitted = D._time_chart(scale, slots, D.DynamicsQuery(compare="teacher", band=True, y_axis="fitted"),
                           "Mood", "scale", "en", tr)
    assert fitted["y_min"] > 1 and fitted["y_max"] <= 5
    assert fitted["series"][0]["band"][0] == {"slot": 0, "min": 2.0, "max": 5.0}
    offsets = [series["last"]["label_dy"] for series in fitted["series"]]
    assert len(set(offsets)) == 2
    spread = D._time_chart(scale, slots, D.DynamicsQuery(measure="spread"),
                           "Mood", "scale", "en", tr)
    assert spread["kind"] == "spread" and sum(
        part["percent"] for part in spread["spread"][0]["values"]) == pytest.approx(100)

    choices = [record(slots[0].start, "calm", role="parent", series="Parent", kind="choice",
                      options={"calm": "Calm", "agit": "Agitated"}),
               record(slots[1].start, "agit", role="parent", series="Parent", kind="choice",
                      options={"calm": "Calm", "agit": "Agitated"})]
    stacked = D._time_chart(choices, slots, D.DynamicsQuery(chart_choice="stacked"),
                            "Evening", "choice", "en", tr)
    assert stacked["kind"] == "stacked" and stacked["stack_group_count"] == 1
    assert {series["name"] for series in stacked["series"]} == {"Calm", "Agitated"}
    assert all("Parent" not in series["name"] for series in stacked["series"])
    assert all("stack_bottom" in point for series in stacked["series"] for point in series["points"])


def test_weekdays_move_windows_today_and_csv_special_columns(db):
    rows = [record(date(2027, 1, 4), 3), record(date(2027, 1, 5), 4)]
    weekday = D._weekday_chart(rows, D.DynamicsQuery(compare="weekday"), "Mood", "en", tr)
    assert [bar["weekday_label"] for bar in weekday["bars"]] == ["Monday", "Tuesday"]
    query = D.DynamicsQuery(period="this_week", move=-3)
    assert query.params()["move"] == "-3" and "move=-3" in query.query_string()

    time = D._time_chart(rows, [D.Slot("a", date(2027, 1, 4), date(2027, 1, 4), "04.01")],
                         D.DynamicsQuery(), "Mood", "scale", "en", tr)
    time["range_label"] = "04.01–10.01"
    rank = D._ranking_chart(rows, [], D.DynamicsQuery(), "Mood", "en", tr)
    rank.update(range_label="04.01–10.01")
    before = {"kind": "before_after", "title": "Mood", "rows": [{
        "name": "Maths", "a_label": "3", "b_label": "4", "difference_label": "1"}]}
    gap = {"kind": "gap", "title": "Gap", "rows": [{
        "name": "Mood", "values": {"student": 4, "teacher": 3.5, "parent": 3.8}, "gap": .5}]}
    csv = D.csv_rows({"charts": [weekday, rank, before, gap]})
    assert csv[0][4] == "weekday" and "Monday" in csv[1]
    assert any(row[7:10] == ["3", "4", "1"] for row in csv)
    assert any(row[10:14] == ["4", "3.5", "3.8", "0.5"] for row in csv)
    assert any(row[14] != "" for row in csv if row[1] == "ranking")


def test_adaptive_kpis_for_yes_choice_weekday_before_after_and_gap():
    window = D.Window(date(2027, 1, 4), date(2027, 1, 10),
                      date(2026, 12, 28), date(2027, 1, 3), "week", "04.01–10.01")
    yes = [record(date(2027, 1, 4), True, kind="yesno"),
           record(date(2027, 1, 5), False, kind="yesno")]
    kpis = D._view_kpis({"kind": "lines"}, yes, [], (1, 2), window, "en", False, tr)
    assert kpis[0]["label"] == "r7e.yes_now" and kpis[0]["value"] == "50 %"
    choice = [record(date(2027, 1, 4), "calm", kind="choice", options={"calm": "Calm"})]
    kpis = D._view_kpis({"kind": "stacked"}, choice, [], (1, 1), window, "en", False, tr)
    assert kpis[0]["label"] == "r7e.most_frequent_now" and kpis[0]["value"] == "Calm"
    weekday = {"kind": "weekday", "bars": [
        {"weekday": 0, "value": 2}, {"weekday": 1, "value": 4}]}
    kpis = D._view_kpis(weekday, yes, [], (1, 2), window, "en", False, tr)
    assert kpis[0]["label"] == "r7e.lowest_day" and kpis[1]["label"] == "r7e.highest_day"
    before = {"kind": "before_after", "b_label": "After", "rows": [
        {"a": 3, "b": 4, "difference": 1}]}
    assert D._view_kpis(before, yes, [], (1, 2), window, "en", False, tr)[0]["value"] == "4"
    gap = {"kind": "gap", "rows": [{"name": "Mood", "gap": .7,
                                       "values": {"student": 4, "teacher": 3.3, "parent": 3.5}}]}
    assert D._view_kpis(gap, yes, [], (1, 2), window, "en", False, tr)[0]["value"] == "0.7"


def test_today_is_not_no_answers_and_questionnaire_bands_follow_dates(db, modern):
    project = modern["c"]
    query = D.DynamicsQuery(period="all")
    window = D.resolve_window(project, query, date(2027, 1, 14))
    slots = D.slots_for(db, project, window, "en", tr, date(2027, 1, 14))
    current = next(slot for slot in slots if slot.start <= date(2027, 1, 14) <= slot.end)
    assert current.today and not current.expected
    rows = [record(date(2026, 11, 23), 3, stage=modern["s1"].id),
            record(date(2027, 1, 12), 4, stage=modern["s2"].id)]
    rows[0] = replace(rows[0], stage_name="Observation initiale")
    rows[1] = replace(rows[1], stage_name="Suivi hebdomadaire")
    model = D.build_charts(db, project, query, rows, date(2027, 1, 14),
                           __import__("zoneinfo").ZoneInfo("Europe/Vilnius"), "en", tr)
    bands = model["charts"][0]["questionnaire_bands"]
    assert bands[0]["once"] and bands[0]["start_slot"] == bands[0]["end_slot"]
    assert bands[1]["start_slot"] > bands[0]["start_slot"]


def test_fix4_subject_zero_survives_default_filter_submit():
    with_subject = record(date(2027, 1, 4), 4, series="Alice")
    without_subject = replace(record(date(2027, 1, 4), 3, series="Bob"),
                              subject_id=None, subject_label="No subject")
    rows = [with_subject, without_subject]
    options = D.filter_options(rows, type("Project", (), {"stages": []})(), "en", tr)
    submitted = D.parse_query({"subjects": [str(item["value"])
                                             for item in options["subjects"]]})
    assert set(submitted.subjects) == {0, 1}
    assert D._filter_records(rows, submitted) == D._filter_records(rows, D.DynamicsQuery())


def test_completion_total_keeps_ordinary_rows_when_filtering_subjects():
    units = [D.CompletionUnit(1, "teacher", None, 2, 3),
             D.CompletionUnit(2, "teacher", 10, 4, 5),
             D.CompletionUnit(2, "teacher", 20, 6, 7)]
    # Subject filtering applies to custom subject rows; ordinary questionnaire
    # completion has no subject dimension and must remain in the total.
    assert D.completion_total(units, subject_ids={10}) == (6, 8)


def test_before_after_supports_holidays_custom_ranges_and_localized_labels(db, modern):
    project = modern["c"]
    series = HolidaySeries(name="Winter")
    holiday = HolidayPeriod(name={"en": "Winter holidays", "fr": "Vacances", "lt": "Atostogos"},
                            start=date(2026, 12, 21), end=date(2027, 1, 3))
    series.periods.append(holiday); db.add(series); db.flush(); project.holiday_series_id = series.id; db.flush()
    options = D.before_after_options(db, project, "en", tr)
    assert {item["value"] for item in options} >= {f"before:{holiday.id}", f"after:{holiday.id}", "custom"}
    query = D.DynamicsQuery(a=f"before:{holiday.id}", b=f"after:{holiday.id}")
    ar, br, al, bl = D._ab_ranges(db, project, query, date(2027, 1, 14), "en", tr)
    assert ar[1] == date(2026, 12, 20) and br[0] == date(2027, 1, 4)
    assert "Winter holidays" in al and "Winter holidays" in bl
    custom = replace(query, a="custom", a_from=date(2027, 1, 1), a_to=date(2027, 1, 2))
    assert D._ab_ranges(db, project, custom, date(2027, 1, 14), "en", tr)[0] == (
        date(2027, 1, 1), date(2027, 1, 2))


def test_profile_anonymity_protects_reader_page_filters_and_csv(admin, role_clients, db, modern):
    cid = modern["c"].id
    reader = role_clients["reader"]
    page = reader.get(f"/reader/charts?project={cid}&compare=teacher")
    assert page.status_code == 200
    assert "Jordan Kim" not in page.text
    assert "Enseignant(e) · Mathématiques" in page.text
    assert "Alex Martin" not in page.text
    export = reader.get(f"/projects/{cid}/dynamics.csv?compare=teacher")
    assert export.status_code == 200 and "Jordan Kim" not in export.text
    admin_page = admin.get(f"/admin/projects/{cid}/charts?compare=teacher")
    assert "Jordan Kim" in admin_page.text and "anonyme" in admin_page.text


def test_saved_view_conflicts_forbidden_actions_and_default_delete_are_friendly(
        admin, role_clients, db, modern):
    cid = modern["c"].id
    reader = role_clients["reader"]
    mine = D.save_view(db, cid, MORGAN, "Mine", {})
    shared = D.save_view(db, cid, ADMIN, "Shared", {}, shared=True, admin=True)
    default = D.save_view(db, cid, ADMIN, "Default", {}, shared=True, is_default=True, admin=True)
    db.commit()
    duplicate = post(reader, f"/projects/{cid}/dynamics/views", {"name": "Mine", "scope": "personal"})
    assert duplicate.status_code == 303 and "view_error=name_exists" in duplicate.headers["location"]
    blank = post(reader, f"/projects/{cid}/dynamics/views/{mine.id}/rename", {"name": "   "})
    assert blank.status_code == 303 and "view_error=name_required" in blank.headers["location"]
    forbidden = post(reader, f"/projects/{cid}/dynamics/views/{shared.id}/delete")
    assert forbidden.status_code == 303 and "view_error=view_forbidden" in forbidden.headers["location"]
    protected = post(admin, f"/projects/{cid}/dynamics/views/{default.id}/delete")
    assert protected.status_code == 303 and "view_error=default_view" in protected.headers["location"]
    assert db.get(SavedChartView, default.id) is not None


def test_rendered_views_have_svg_axes_heatmap_table_and_no_inline_style(role_clients, modern):
    cid = modern["c"].id
    reader = role_clients["reader"]
    over = reader.get(f"/reader/charts?project={cid}&period=this_week")
    assert over.status_code == 200 and "trends9-reader-signals" in over.text and 'style="' not in over.text
    assert 'class="card trends9-reader-included"' in over.text
    heat = reader.get(f"/reader/charts?project={cid}&view_as=heatmap&period=4_weeks")
    assert heat.status_code == 200 and "dyn-event-table" in heat.text and "dyn-event-tile" in heat.text
    assert "dyn-heat-table" not in heat.text


def test_legacy_chart_page_keeps_the_fill_counter(role_clients, db, world):
    db.get(Role, MORGAN).role = "parent"
    db.add(StageRespondent(stage_id=world["s2"].id, email=MORGAN))
    from tests.admin5_fixtures import NOW
    world["s2"].due_weekday = NOW.weekday()          # R12: the weekly questionnaire is due today
    db.commit()
    page = role_clients["reader"].get(f"/reader/charts?campaign={world['c'].id}")
    assert page.status_code == 200
    assert re.search(r"Aujourd’hui \([1-9][0-9]*\)", page.text)


def test_per_chart_type_override_round_trips_and_rejects_invalid_type(db, modern):
    project = modern["c"]
    stage_ids = [stage.id for stage in project.stages]
    scale = db.scalar(select(D.Question).where(D.Question.stage_id.in_(stage_ids), D.Question.type == "scale"))
    choice = db.scalar(select(D.Question).where(D.Question.stage_id.in_(stage_ids), D.Question.type == "choice"))
    parsed = D.parse_query({
        "view_as": "weekday",
        f"type[{scale.id}]": "heatmap",
        f"type[{choice.id}]": "gap",  # gap is not meaningful for an unlinked choice question
    }, project)
    assert parsed.chart_type_for(scale.id) == "heatmap"
    assert parsed.chart_type_for(choice.id) is None
    assert D.parse_query(parsed.params(), project).chart_types == parsed.chart_types


def test_per_chart_override_survives_a_later_filter_submit(admin, role_clients, db, modern):
    project = modern["c"]
    scale = db.scalar(select(D.Question).where(
        D.Question.stage_id.in_([stage.id for stage in project.stages]), D.Question.type == "scale"))
    # The reader is now a curated signal summary; exercise the same persisted
    # chart override through the admin explorer that owns per-chart controls.
    reader = admin
    page = reader.get(
        f"/admin/projects/{project.id}/charts?lens=roles&type[{scale.id}]=heatmap")
    parser = _DynamicsForm()
    parser.feed(page.text)
    assert parser.hidden[f"type[{scale.id}]"] == "heatmap"
    submitted = reader.get(f"/admin/projects/{project.id}/charts", params={
        "lens": "roles", "compare": "subject", **parser.hidden,
    })
    assert submitted.status_code == 200
    assert f'name="type[{scale.id}]" value="heatmap"' in submitted.text


def test_saved_view_params_cover_full_chart_setup_and_chart_overrides(db, modern):
    project = modern["c"]
    scale = db.scalar(select(D.Question).where(
        D.Question.stage_id.in_([stage.id for stage in project.stages]), D.Question.type == "scale"))
    raw = {
        "view_as": "weekday", "compare": "subject", "period": "4_weeks",
        "step": "day", "measure": "median", "band": "1", "answers_count": "1",
        "chart_scale": "bars", "chart_yesno": "lines", "chart_choice": "lines",
        "small": "1", "y_axis": "fitted", "include_optional": "0",
        "trend": "1", "completion": "1", "move": "-2",
        f"type[{scale.id}]": "heatmap",
    }
    query = D.parse_query(raw, project)
    row = D.save_view(db, project.id, ADMIN, "Full setup", query.params(), admin=True)
    db.flush()
    restored = D.parse_query(row.params, project)
    assert restored == query


def test_weekday_zero_labels_are_suppressed_and_dense_labels_are_skipped():
    rows = [
        record(date(2027, 1, 4), "calm", kind="choice", options={"calm": "Calm", "other": "Other"}),
        record(date(2027, 1, 4), "calm", kind="choice", series="B",
               options={"calm": "Calm", "other": "Other"}),
    ]
    chart = D._weekday_chart(rows, D.DynamicsQuery(compare="teacher"), "Mood", "en", tr)
    assert all(not bar["show_label"] for bar in chart["bars"] if bar["value"] == 0)
    assert len({bar["label_x"] for bar in chart["bars"] if bar["show_label"]}) == sum(
        bar["show_label"] for bar in chart["bars"])


def test_choice_series_colours_are_option_stable_and_empty_options_are_omitted():
    slots = [D.Slot("mon", date(2027, 1, 4), date(2027, 1, 4), "04.01", expected=True)]
    options = {"calm": "Calm", "hard": "Difficult"}
    rows = [
        record(slots[0].start, "calm", role="parent", series="Parent", kind="choice", options=options),
        record(slots[0].start, "calm", role="student", series="Student", kind="choice", options=options),
    ]
    chart = D._time_chart(rows, slots, D.DynamicsQuery(compare="role"), "Mood", "choice", "en", tr)
    assert {series["key"] for series in chart["series"]} == {
        "role:parent|calm", "role:student|calm",
    }
    assert len({series["colour"] for series in chart["series"]}) == 1


def test_gap_legend_contains_only_roles_with_data_and_uses_chart_colours():
    chart = D._gap_chart([
        record(date(2027, 1, 4), 4, role="student", series="Student"),
        record(date(2027, 1, 4), 3, role="teacher", series="Teacher"),
    ], tr)
    D.annotate_chart_series(chart, tr)
    assert [series["key"] for series in chart["series"]] == ["student", "teacher"]
    assert all("colour" in series and "css_class" in series for series in chart["series"])


def test_questionnaire_bands_are_laned_and_have_short_display_labels(db, modern):
    project = modern["c"]
    window = D.resolve_window(project, D.DynamicsQuery(period="all"), date(2027, 1, 14))
    slots = D.slots_for(db, project, window, "en", tr, date(2027, 1, 14))
    bands = D._questionnaire_bands(project, slots, window, "en")
    assert all("lane" in band and "display_label" in band for band in bands)
    assert all(len(band["display_label"]) <= 28 for band in bands)


def test_weekday_kpis_need_two_populated_days_and_use_specific_captions():
    window = D.Window(date(2027, 1, 4), date(2027, 1, 10),
                      date(2026, 12, 28), date(2027, 1, 3), "week", "week")
    one_day = {"kind": "weekday", "bars": [{"weekday": 0, "value": 3}]}
    items = D._view_kpis(one_day, [record(date(2027, 1, 4))], [], (1, 1),
                         window, "en", False, tr)
    assert items[0]["value"] == items[1]["value"] == "—"
    assert items[0]["caption"] == items[1]["caption"] == "r7e.need_two_weekdays"
    two_days = {"kind": "weekday", "bars": [
        {"weekday": 0, "value": 3}, {"weekday": 1, "value": 4},
    ]}
    items = D._view_kpis(two_days, [record(date(2027, 1, 4))], [], (1, 1),
                         window, "en", False, tr)
    assert items[0]["caption"] == "r7e.lowest_day_caption"
    assert items[1]["caption"] == "r7e.highest_day_caption"


def test_weekday_choice_bars_have_centered_readable_geometry():
    options = {"calm": "Calm", "hard": "Difficult", "variable": "Variable"}
    rows = [record(date(2027, 1, 4), value, role=role, series=role,
                   kind="choice", options=options)
            for role, value in (("parent", "calm"), ("student", "variable"))]
    chart = D._weekday_chart(rows, D.DynamicsQuery(compare="role"), "Mood", "en", tr)
    monday = [bar for bar in chart["bars"] if bar["weekday"] == 0]
    assert monday and all(bar["width"] >= 8 for bar in monday)
    assert min(bar["x"] for bar in monday) >= 70
    assert max(bar["x"] + bar["width"] for bar in monday) <= 210
    assert all(not bar["show_label"] for bar in monday if not bar["value"])


def test_empty_view_models_never_render_an_empty_chart_svg():
    empty_models = [
        {"kind": "lines", "series": []},
        {"kind": "heatmap", "cells": [{"value": None}]},
        {"kind": "weekday", "bars": []},
        {"kind": "ranking", "rows": []},
        {"kind": "before_after", "rows": [{"a": None, "b": None}]},
        {"kind": "gap", "rows": [{"values": {"student": None, "teacher": None}}]},
    ]
    assert all(not D.chart_has_data(chart) for chart in empty_models)
    template = open("app/templates/dyn/_charts.html", encoding="utf-8").read()
    assert "{% if chart.empty %}" in template
    assert "{{ t('dyn.no_data_view') }}" in template


def test_every_rendered_series_has_css_toggle_and_full_width_small_multiples(admin, role_clients, modern):
    cid = modern["c"].id
    page = admin.get(
        f"/admin/projects/{cid}/charts?lens=time&view_as=weekday&compare=subject&period=all")
    assert page.status_code == 200
    assert 'class="dyn-series-toggle toggle-s1"' in page.text
    assert 'class="dyn-series-toggle toggle-s1" type="checkbox"' in page.text
    assert 'id="dyn-q' in page.text and " checked" in page.text
    assert 'class="dyn-series-chip' in page.text
    css = open("app/static/dyn.css", encoding="utf-8").read()
    assert ".toggle-s1:not(:checked) ~ .dyn-chart-body .s1" in css
    assert ".dyn-minis{display:grid;grid-template-columns:minmax(0,1fr)" in css


def test_legend_layout_and_focus_rules_do_not_hide_small_legends():
    template = open("app/templates/dyn/_charts.html", encoding="utf-8").read()
    css = open("app/static/dyn.css", encoding="utf-8").read()
    assert "chart.legend_collapsed" in template
    assert "dyn-legend-flat" in template
    assert ".toggle-s1:focus-visible ~ .dyn-series-legend .chip-s1" in css
    assert ".dyn-series-toggle:focus-visible ~ .dyn-series-legend .dyn-series-chip" not in css
    assert ".dyn-card-types{display:flex;flex-wrap:nowrap" in css


def test_missed_periods_use_bridges_or_markers_not_loose_axis_text():
    template = open("app/templates/dyn/_charts.html", encoding="utf-8").read()
    assert "dyn-missed-marker" in template
    assert 'class="dyn-no-answers" x="{{ x }}"' not in template


def test_dyn3_palette_has_twelve_distinct_hues_and_page_stable_assignments():
    assert len(D.SERIES_PALETTE) >= 10
    def lab(colour):
        rgb = [int(colour[index:index + 2], 16) / 255 for index in (1, 3, 5)]
        r, g, b = [((c + 0.055) / 1.055) ** 2.4 if c > 0.04045 else c / 12.92 for c in rgb]
        x = (r * .4124 + g * .3576 + b * .1805) / .95047
        y = r * .2126 + g * .7152 + b * .0722
        z = (r * .0193 + g * .1192 + b * .9505) / 1.08883
        f = lambda v: v ** (1 / 3) if v > 0.008856 else 7.787 * v + 16 / 116
        return 116 * f(y) - 16, 500 * (f(x) - f(y)), 200 * (f(y) - f(z))
    labs = [lab(colour) for colour in D.SERIES_PALETTE]
    distances = [sum((p - q) ** 2 for p, q in zip(left, right)) ** .5
                 for index, left in enumerate(labs) for right in labs[index + 1:]]
    # CIE76 delta E: every pair must be clearly distinguishable
    assert min(distances) >= 25

    charts = [
        {"series": [{"key": "subject:1", "name": "French"},
                    {"key": "subject:2", "name": "History & geography"}]},
        {"series": [{"key": "subject:1", "name": "French"},
                    {"key": "subject:3", "name": "Mathematics"}]},
    ]
    for chart in charts:
        D.annotate_chart_series(chart)
    D._assign_page_colours(charts)
    assert charts[0]["series"][0]["colour"] == charts[1]["series"][0]["colour"]
    assert all(len({item["colour"] for item in chart["series"]}) == len(chart["series"])
               for chart in charts)
    css = open("app/static/dyn.css", encoding="utf-8").read()
    assert all(f".c{index}" in css and colour in css
               for index, colour in enumerate(D.SERIES_PALETTE, 1))


def test_fix4_questionnaire_provenance_uses_captions_and_two_lane_segments(db, modern):
    project = modern["c"]
    query = D.DynamicsQuery(period="all")
    window = D.resolve_window(project, query, date(2027, 1, 14))
    slots = D.slots_for(db, project, window, "en", tr, date(2027, 1, 14))
    only_weekly = D._questionnaire_bands(
        project, slots, window, "en", {modern["s2"].id})
    assert [band["label"] for band in only_weekly] == ["Suivi hebdomadaire"]
    assert only_weekly[0]["date_label"] in only_weekly[0]["title"]

    all_bands = D._questionnaire_bands(
        project, slots, window, "en", {stage.id for stage in project.stages})
    assert max((band["lane"] for band in all_bands), default=0) <= 1

    template = open("app/templates/dyn/_charts.html", encoding="utf-8").read()
    strip = template.index('class="dyn-qband-strip"')
    plot = template.index('class="dyn-svg dyn-data-plot"')
    assert strip < plot
    assert "dyn.from_questionnaire" in template
    assert '<title>{{ band.title }}</title>' in template
    assert "band.number" not in template


def test_fix4_recurring_charts_precede_axis_free_snapshots(db, modern, role_clients):
    project = modern["c"]
    questions = {question.key: question for question in D.project_questions(project)}
    initial = replace(record(date(2026, 11, 23), 3, stage=modern["s1"].id,
                             question=f"q:{questions['humeur_init'].id}"),
                      question_id=questions["humeur_init"].id, title="Initial mood")
    weekly = replace(record(date(2027, 1, 12), 4, stage=modern["s2"].id,
                            question=f"q:{questions['humeur'].id}"),
                     question_id=questions["humeur"].id, title="Weekly mood")
    model = D.build_charts(
        db, project, D.DynamicsQuery(period="all"), [initial, weekly],
        date(2027, 1, 14), __import__("zoneinfo").ZoneInfo("Europe/Vilnius"), "en", tr)
    assert [chart["title"] for chart in model["charts"]] == ["Weekly mood", "Initial mood"]
    assert [chart["snapshot"] for chart in model["charts"]] == [False, True]
    assert model["snapshot_charts"][0]["kind"] == "snapshot"
    assert len(model["snapshot_charts"][0]["series"]) == 1
    # Fix10 D30: the snapshot date uses the shared date family (app/datefmt.py).
    from app import datefmt
    assert model["snapshot_charts"][0]["series"][0]["date"] == datefmt.day(date(2026, 11, 23), tr, year=True)

    template = open("app/templates/dyn/_charts.html", encoding="utf-8").read()
    trends_page = open("app/templates/trends9/page.html", encoding="utf-8").read()   # admin and reader trends
    assert 'class="dyn-snapshot-row"' in template
    assert "dyn-data-plot" not in template[template.index("macro snapshot_card"):]
    assert "{% for chart in dyn.snapshot_charts %}" in trends_page and "dc.snapshot_card(chart)" in trends_page
    rendered = role_clients["reader"].get(
        f"/reader/charts?project={project.id}&period=all")
    assert rendered.status_code == 200
    assert 'class="trends9-reader-signals"' in rendered.text
    assert 'class="card trends9-reader-included"' in rendered.text


def test_fix4_admin_tables_have_no_desktop_min_width_and_remove_is_accessible_icon():
    css = open("app/static/r5-admin.css", encoding="utf-8").read()
    members = open("app/templates/admin7/members.html", encoding="utf-8").read()
    assert ".schedule-table { min-width: 0; table-layout: fixed; }" in css
    assert ".members7 { min-width: 0; table-layout: fixed; }" in css
    assert ".schedule-delay input { width: 4.5ch; min-width: 4.5ch" in css
    assert 'class="btn danger sm icon-only member-remove"' in members
    assert 'aria-label="{{ t(r7key(\'admin.members.remove\')) }}"' in members
    assert 'title="{{ t(r7key(\'admin.members.remove\')) }}"' in members


def test_dyn3_legend_packs_rendered_lines_and_reports_hidden_series():
    chart = {"kind": "weekday", "series": []}
    subjects = ("French", "History & geography", "Mathematics", "No subject",
                "Physics & chemistry")
    for subject_index, subject in enumerate(subjects, 1):
        for option in ("Calm", "Difficult", "Variable"):
            chart["series"].append({
                "key": f"subject:{subject_index}|{option.lower()}",
                "name": f"{subject} · {option}",
            })
    D.annotate_chart_series(chart)
    assert len(chart["legend_preview_lines"]) == 2
    assert chart["legend_collapsed"]
    assert sum(len(group["series"]) for line in chart["legend_preview_lines"] for group in line) == 12
    assert chart["legend_hidden_count"] == 3

    for index in range(6, 10):
        chart["series"].append({"key": f"subject:{index}|calm",
                                "name": f"A very long additional subject {index} · Calm"})
    D.annotate_chart_series(chart)
    assert chart["legend_collapsed"]
    assert chart["legend_hidden_count"] == sum(
        len(group["series"]) for line in chart["legend_more_lines"] for group in line)
    flat = {"kind": "weekday", "series": [
        {"key": f"subject:{index}", "name": f"Subject {index}"} for index in range(20)]}
    D.annotate_chart_series(flat)
    assert len(flat["legend_preview_lines"]) == 2 and flat["legend_hidden_count"] > 0
    template = open("app/templates/dyn/_charts.html", encoding="utf-8").read()
    assert "dyn.legend.show_hidden" in template and "legend_hidden_count" in template


def test_dyn3_colliding_point_labels_are_separated_or_dropped():
    slot = D.Slot("mon", date(2027, 1, 4), date(2027, 1, 4), "04.01", expected=True)
    rows = [record(slot.start, 3, series=name) for name in ("Alice", "Bob", "Cara")]
    chart = D._time_chart(rows, [slot], D.DynamicsQuery(compare="teacher"),
                          "Mood", "scale", "en", tr)
    visible = [series["last"] for series in chart["series"] if series["last"]["show_label"]]
    rendered_y = [220 - (point["value"] - chart["y_min"]) * 180 /
                  (chart["y_max"] - chart["y_min"]) - 7 + point["label_dy"]
                  for point in visible]
    assert all(abs(left - right) >= 16 for index, left in enumerate(rendered_y)
               for right in rendered_y[index + 1:])


def test_dyn3_weekday_series_keep_fixed_centered_slots_inside_day_band():
    rows = [record(date(2027, 1, 4), (index % 5) + 1, series=f"Teacher {index}")
            for index in range(15)]
    chart = D._weekday_chart(rows, D.DynamicsQuery(compare="teacher"), "Mood", "en", tr)
    monday = chart["bars"]
    assert len(monday) == 15
    assert min(bar["x"] for bar in monday) >= 70
    assert max(bar["x"] + bar["width"] for bar in monday) <= 210
    assert len({bar["x"] for bar in monday}) == 15


def test_dyn3_chart_controls_are_uniform_and_heatmap_fills_card():
    template = open("app/templates/dyn/_charts.html", encoding="utf-8").read()
    css = open("app/static/dyn.css", encoding="utf-8").read()
    assert "chart.type_links|length > 4" not in template
    assert '<select name="type[{{ chart.question_id }}]"' in template
    assert "dyn-card-types" in template and "<button class=\"btn secondary sm\"" in template
    assert ".dyn-heat-table{border-collapse:separate;border-spacing:3px;width:max-content;min-width:100%}" in css
    assert ".dyn-heat-name{position:sticky;left:0" in css


def test_saved_view_overwrite_permissions_and_modified_state(db, modern):
    project = modern["c"]
    mine = D.save_view(db, project.id, MORGAN, "Mine", {"compare": "role"})
    db.add(ProjectMember(project_id=project.id, email="other@example.test",
                         role="reader", read_access=True))
    db.flush()
    other = D.save_view(db, project.id, "other@example.test", "Other", {"compare": "role"})
    shared = D.save_view(db, project.id, ADMIN, "Shared", {"compare": "role"},
                         shared=True, admin=True)
    D.overwrite_view(db, mine, MORGAN, {"compare": "subject"}, admin=False)
    assert mine.params["compare"] == "subject"
    with pytest.raises(PermissionError):
        D.overwrite_view(db, other, MORGAN, {"compare": "subject"}, admin=False)
    with pytest.raises(PermissionError):
        D.overwrite_view(db, shared, MORGAN, {"compare": "subject"}, admin=False)
    D.overwrite_view(db, shared, ADMIN, {"compare": "subject"}, admin=True)
    assert shared.params["compare"] == "subject"


def test_saved_view_overwrite_save_as_new_and_modified_marker(
        admin, role_clients, db, modern):
    project = modern["c"]
    view = D.save_view(db, project.id, MORGAN, "Mine", {"compare": "role"})
    db.commit()
    reader = role_clients["reader"]
    loaded = reader.get(f"/reader/charts?project={project.id}&view={view.id}")
    assert "dyn-view-modified" not in loaded.text
    modified = reader.get(
        f"/reader/charts?project={project.id}&view={view.id}&compare=subject&period=all")
    assert "dyn-view-modified" in modified.text
    overwritten = post(
        reader,
        f"/projects/{project.id}/dynamics/views/{view.id}/overwrite?compare=subject&period=all")
    assert overwritten.status_code == 303
    assert f"confirm_overwrite={view.id}" in overwritten.headers["location"]
    assert "compare=subject" in overwritten.headers["location"]
    assert "period=all" in overwritten.headers["location"]
    confirmation = reader.get(overwritten.headers["location"])
    assert "Confirmer l’écrasement" in confirmation.text
    overwritten = post(
        reader,
        f"/projects/{project.id}/dynamics/views/{view.id}/overwrite?compare=subject&period=all",
        {"confirm": "1"})
    assert overwritten.status_code == 303
    db.expire_all()
    assert db.get(SavedChartView, view.id).params["compare"] == "subject"
    copied = post(
        reader,
        f"/projects/{project.id}/dynamics/views?compare=subject&period=all",
        {"name": "Mine copy", "scope": "personal"})
    assert copied.status_code == 303
    assert db.scalar(select(SavedChartView).where(
        SavedChartView.project_id == project.id,
        SavedChartView.owner_email == MORGAN,
        SavedChartView.name == "Mine copy")) is not None


def test_saved_view_overwrite_route_denies_other_personal_and_non_admin_shared(
        role_clients, db, modern):
    project = modern["c"]
    db.add(ProjectMember(project_id=project.id, email="other@example.test",
                         role="reader", read_access=True))
    db.flush()
    other = D.save_view(db, project.id, "other@example.test", "Other", {"compare": "role"})
    shared = D.save_view(db, project.id, ADMIN, "Shared", {"compare": "role"},
                         shared=True, admin=True)
    db.commit()
    reader = role_clients["reader"]
    personal_denied = post(
        reader,
        f"/projects/{project.id}/dynamics/views/{other.id}/overwrite?compare=subject")
    shared_denied = post(
        reader,
        f"/projects/{project.id}/dynamics/views/{shared.id}/overwrite?compare=subject")
    assert "view_error=view_forbidden" in personal_denied.headers["location"]
    assert "view_error=project_admin_required" in shared_denied.headers["location"]
    db.expire_all()
    assert db.get(SavedChartView, other.id).params["compare"] == "role"
    assert db.get(SavedChartView, shared.id).params["compare"] == "role"


def test_manage_views_is_lightweight_and_dynamics_query_count_is_bounded(
        role_clients, modern):
    cid = modern["c"].id
    reader = role_clients["reader"]
    engine = reader.app.state.sessionmaker.kw["bind"]
    statements = []

    def count(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        response = reader.get(
            f"/reader/charts?project={cid}&view_as=weekday&compare=subject&period=all")
        chart_queries = len(statements)
        statements.clear()
        manage = reader.get(f"/reader/charts?project={cid}&manage=1")
        manage_queries = len(statements)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert response.status_code == 200 and chart_queries < 120
    assert manage.status_code == 200 and manage_queries < 80
    assert "dyn-chart-card" not in manage.text


@pytest.mark.parametrize("step", ["day", "week"])
def test_completion_mode_uses_one_request_snapshot(role_clients, modern, step, monkeypatch):
    cid = modern["c"].id
    reader = role_clients["reader"]
    engine = reader.app.state.sessionmaker.kw["bind"]
    statements = []
    calls = 0
    original = D.completion_units

    def completion_units(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(D, "completion_units", completion_units)

    def count(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        response = reader.get(
            f"/reader/charts?project={cid}&period=all&step={step}&completion=1")
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert response.status_code == 200
    assert calls == 1
    assert len(statements) < 180
