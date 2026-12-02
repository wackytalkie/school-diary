"""Round-7e Dynamics QA regressions; these assertions fail on the R7d base."""
from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest
from sqlalchemy import select

from app import charts7 as D
from app.db import (Entry, HolidayPeriod, HolidaySeries, ProjectMember, ProjectTeacherSubject,
                    SavedChartView, Student)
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
        open("app/templates/dyn/_panel.html", encoding="utf-8").read(),
    ]
    assert all("style=" not in source for source in sources)
    assert "dyn-cell {{ cell.state }}" in sources[0]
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


def test_completion_is_scoped_to_the_chart_records():
    slots = [D.Slot("a", date(2027, 1, 2), date(2027, 1, 2), "a", expected=True),
             D.Slot("b", date(2027, 1, 9), date(2027, 1, 9), "b", expected=True)]
    maths = [record(date(2027, 1, 2), 4, series="A")]
    maths_and_french = maths + [replace(record(date(2027, 1, 2), 3, series="B"),
                                       subject_id=2, subject_label="French"),
                                 replace(record(date(2027, 1, 9), 4, series="B"),
                                       subject_id=2, subject_label="French")]
    assert D.completion_for_records(maths, slots, (0, 0)) == (1, 2)
    assert D.completion_for_records(maths_and_french, slots, (0, 0)) == (3, 4)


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
    admin_page = admin.get(f"/admin/campaigns/{cid}/charts?compare=teacher")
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
    assert over.status_code == 200 and "dyn-grid" in over.text and 'style="' not in over.text
    heat = reader.get(f"/reader/charts?project={cid}&view_as=heatmap&period=4_weeks")
    assert heat.status_code == 200 and "dyn-heat-table" in heat.text and "dyn-cell" in heat.text
