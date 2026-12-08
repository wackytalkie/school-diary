"""QA4 major regressions.  Every test fails on the pre-polish R7 base."""
from __future__ import annotations

from datetime import date
from pathlib import Path

from app import charts7 as D


ROOT = Path(__file__).parents[1]


def source(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def tr(key: str, **values):
    names = {f"weekday.{i}": name for i, name in enumerate(
        ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"))}
    names["r7e.not_their_day"] = "Not their day"
    return names.get(key, key).format(**values)


def record(day: date, value=4, *, role="teacher", series="Alice", kind="scale"):
    return D.AnswerRecord(
        1, day, 1, "Questionnaire", 1, "i:1", "Mood", kind, value, role,
        series.lower(), f"email:{series.lower()}", series, False, 1, "Maths", False,
        None, "Morning", day.weekday(), False, {}, 1, 5)


def test_m1_overview_has_no_competing_reader_management():
    template = source("app/templates/admin5/campaign.html")
    routes = source("app/routes_admin5.py")
    assert 'id="lecteurs"' not in template
    assert '/readers/remove' not in routes
    assert "cp.timeline_card(tl, true)" in template


def test_m2_chart_access_summary_uses_saved_policy():
    route = source("app/routes_admin7.py")
    template = source("app/templates/admin7/project_settings.html")
    assert '"chart_policy_summary":' in route
    assert "{{ chart_policy_summary }}" in template


def test_m3_weekday_has_role_legend_table_percent_axis_and_missing_days():
    rows = [record(date(2027, 1, 4), True, role="teacher", series="Teacher", kind="yesno"),
            record(date(2027, 1, 5), False, role="parent", series="Parent", kind="yesno")]
    chart = D._weekday_chart(rows, D.DynamicsQuery(compare="role"), "Mood", "en", tr)
    assert chart["y_min"] == 0 and chart["y_max"] == 100 and chart["percent"]
    # Fix10 D4: one role vocabulary (Teacher, Parent, Student) for series names.
    assert {item["name"] for item in chart["series"]} == {"r8d.role.teacher", "r8d.role.parent"}
    assert len(chart["data"]) == 5
    assert any(value["value"] == "Not their day"
               for row in chart["data"] for value in row["values"])


def test_m4_completion_omits_optional_and_future_values_but_keeps_axis_dates():
    charts = source("app/charts7.py")
    template = source("app/templates/dyn/_charts.html")
    assert "if due and not slot.future and not slot.optional else None" in charts
    assert "point.value is not none" in template
    assert ">100</text>" in template and "{{ point.period }}" in template


def test_m5_spread_uses_percent_axis_and_colour_swatch_legend():
    rows = [record(date(2027, 1, 4), value) for value in (1, 2, 5, 5)]
    slots = [D.Slot("a", date(2027, 1, 4), date(2027, 1, 4), "04.01")]
    chart = D._time_chart(rows, slots, D.DynamicsQuery(measure="spread"),
                          "Mood", "scale", "en", tr)
    assert chart["kind"] == "spread" and (chart["y_min"], chart["y_max"]) == (0.0, 100.0)
    assert "dyn-spread-legend" in source("app/templates/dyn/_charts.html")


def test_m6_mobile_ranking_is_proportional_and_controls_do_not_overflow():
    template = source("app/templates/dyn/_charts.html")
    css = source("app/static/dyn.css")
    assert "476*row.value/scale" in template
    assert ".dyn-ranking em{grid-column:3;white-space:nowrap}" in css
    assert "repeat(4,minmax(0,1fr))" in css


def test_m7_mobile_member_switches_dates_and_subjects_are_labelled():
    template = source("app/templates/admin7/members.html")
    assert template.count('class="member-switch"') >= 2
    assert "r7c.admin.last_login" in template and "%d.%m.%Y" in template and "%H:%M" not in template
    assert 'class="chip"' in template


def test_m8_domain_policy_copy_placeholders_and_layout_are_unambiguous():
    global_template = source("app/templates/admin_settings.html")
    project_template = source("app/templates/admin7/project_settings.html")
    assert "domain-global-row" in global_template
    assert "admin.domains.any" in global_template
    assert "admin.domains_like_owner" in project_template and "admin.domains.any" in project_template


def test_m9_login_settings_show_password_google_captcha_and_sender():
    template = source("app/templates/admin_settings.html")
    for key in ("login_password", "login_google", "login_captcha", "login_sender"):
        assert key in template
