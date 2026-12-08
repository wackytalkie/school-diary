from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from sqlalchemy import delete, update

from app import charts7 as D
from app.db import (Campaign, Question, QuestionCategory, QuestionGroup,
                    StageCategory, StageGroup)
from scripts import seed_demo
from tests.conftest import ADMIN
from tests.helpers_round9 import only_round9_scripts


# The default guided page is deliberately bounded well above its current output while still
# catching accidental eager rendering of the full demo chart set.
DEFAULT_HTML_BYTE_BUDGET = 256 * 1024
DEFAULT_ELEMENT_BUDGET = 5_000


ROOT = Path(__file__).resolve().parents[1]
# The mockups' clock (Thursday 3 Dec 2026, 17:30 Vilnius), the day after the demo data ends.
CLOCK = datetime(2026, 12, 3, 15, 30)


def _create_demo(app):
    app.state.clock = lambda: CLOCK
    return seed_demo.create_demo(app)


def _admin_page(app, db, new_client, login):
    result = _create_demo(app)
    client = new_client()
    assert login(client, ADMIN, name="Owner").status_code == 303
    client.cookies.set("lang", "en")
    return client, db.get(Campaign, result["project_id"])


def _re_open(html: str) -> list[str]:
    """URLs of the compact cards' "Open chart" links."""
    return [url.replace("&amp;", "&") for url in re.findall(r'href="([^"]+)">Open chart<', html)]


def _element_count(html: str) -> int:
    return len(re.findall(r"<[a-zA-Z][^!/?\s>]*\b", html))


def test_default_trends_is_guided_and_within_the_declared_page_budget(
        app, db, new_client, login):
    client, project = _admin_page(app, db, new_client, login)

    response = client.get(f"/admin/projects/{project.id}/charts")

    assert response.status_code == 200
    assert response.text.count('class="card dyn-chart-card trends9-view-card"') == 5
    assert len(re.findall(r'<a[^>]+class="trends9-lens(?: active)?"', response.text)) == 5
    assert "Showing 5 charts ·" in response.text
    assert len(response.content) <= DEFAULT_HTML_BYTE_BUDGET
    assert _element_count(response.text) <= DEFAULT_ELEMENT_BUDGET
    assert response.text.count('class="card dyn-chart-card') <= D.CHART_PAGE_SIZE
    assert only_round9_scripts(response.text)


def test_server_round_trip_closes_picker_and_preserves_multi_chart_layout(
        app, db, new_client, login):
    """Fails on the old form round trip that reopened menus and collapsed to one chart."""
    client, project = _admin_page(app, db, new_client, login)

    response = client.get(
        f"/admin/projects/{project.id}/charts",
        params={"lens": "roles", "period": "4_weeks"},
    )

    assert response.status_code == 200
    # Round 4: the picker carries data-picker (Explorer "Refine selection" hook); still closed.
    assert '<details class="trends9-picker" name="popup" data-picker>' in response.text
    assert '<details class="trends9-picker" name="popup" open' not in response.text
    assert 'class="trends9-lenses card"' in response.text
    assert 'data-chart-results' in response.text
    assert response.text.count('class="card dyn-chart-card') > 1
    assert "Showing " in response.text and " charts ·" in response.text


def test_dateless_draft_project_opens_every_trends_lens_without_crashing(
        app, db, new_client, login):
    """Fails on the old max(today, project.start_date) path when start_date is None."""
    client, project = _admin_page(app, db, new_client, login)
    project.start_date = None
    project.status = "draft"
    for stage in project.stages:
        stage.start_date = None
        stage.end_date = None
    db.commit()

    base = f"/admin/projects/{project.id}/charts"
    for lens in ("overview", "roles", "time", "heatmap", "dose"):
        response = client.get(base, params={"lens": lens})
        assert response.status_code == 200, lens
        assert f"lens={lens}" in response.text
        assert "Showing " in response.text


def test_reader_charts_explain_sources_roles_answers_and_direction(
        app, db, new_client, login):
    result = _create_demo(app)
    client = new_client()
    assert login(client, seed_demo.READER, name="Reader Demo").status_code == 303
    client.cookies.set("lang", "en")

    response = client.get(
        "/reader/charts", params={"project": result["project_id"], "lens": "overview"}
    )

    assert response.status_code == 200
    # Round 9 readers get the curated signal summary, not the administrator's
    # five-lens workbench and repeated full chart cards.
    signal_count = response.text.count('class="card trends9-signal')
    assert 0 < signal_count <= 3
    assert 'class="trends9-lenses card"' not in response.text
    assert 'class="card trends9-reader-scope"' in response.text
    assert "What is included" in response.text
    assert response.text.count("Open details") == signal_count
    # Fix10 T8 adds the neutral "changed" state for number series without a direction.
    assert sum(response.text.count(f"state-{state}") for state in
               ("steady", "improving", "watch", "changed")) == signal_count
    assert 'class="dyn-event-questionnaire"' in response.text
    assert '<details class="dyn-event-detail" open' not in response.text   # question rows collapsed
    expanded = client.get("/reader/charts", params={
        "project": result["project_id"], "lens": "heatmap", "heatmap_rows": "all"})
    assert expanded.status_code == 200
    assert '<details class="dyn-event-detail" open' in expanded.text
    for label in ("Sources:", "Roles:", "Answer count:", "Direction rule:"):
        assert response.text.count(label) >= signal_count
    filters = client.get(
        "/reader/charts", params={"project": result["project_id"], "filters": "1"})
    assert filters.status_code == 200
    assert 'id="reader-filters"' in filters.text
    assert 'name="questionnaires"' in filters.text
    assert 'name="roles"' in filters.text and 'name="period"' in filters.text


def test_each_guided_lens_has_its_own_result_and_binding_filter_bar(
        app, db, new_client, login):
    client, project = _admin_page(app, db, new_client, login)
    base = f"/admin/projects/{project.id}/charts"

    entry = client.get(base)
    overview = client.get(base, params={"lens": "overview"})
    roles = client.get(base, params={"lens": "roles"})
    over_time = client.get(base, params={"lens": "time"})
    heatmap = client.get(base, params={"lens": "heatmap"})
    dose = client.get(base, params={"lens": "dose"})

    # Fix10 (mockup dyn-13): the entry page is the Overview lens, highlighted as selected.
    assert entry.text.count('class="trends9-lens active"') == 1
    assert 'class="trends9-lens active" aria-current="page"><strong>Overview' in entry.text
    assert 'class="trends9-overview-grid"' in overview.text
    # Fix10: the multi-chart result is compact cards; the value switch lives in the opened chart.
    assert "Normalised" in roles.text
    opened = [client.get(url).text for url in _re_open(roles.text)[:4]]
    assert any("Average (raw)" in text and "Normalised" in text for text in opened)
    assert 'class="dyn-event-table' in heatmap.text
    assert "Respondent / row" in heatmap.text
    assert "Trend direction only; no shared unit axis." in dose.text
    assert 'name="dose_mode" value="direction"' in dose.text
    assert 'name="dose_mode" value="actual"' in dose.text
    assert 'name="dose_mode" value="wellbeing"' in dose.text
    actual_dose = client.get(base, params={"lens": "dose", "dose_mode": "actual"})
    actual_chart = actual_dose.context["dyn"]["charts"][0]
    assert actual_dose.status_code == 200
    assert actual_chart["dose_mode"] == "actual"
    # Fix10: the dose line is its number question (stable colour across pages), not a mix.
    assert len(actual_chart["series"]) == 1 and actual_chart["series"][0]["key"].startswith("q:")
    wellbeing = client.get(base, params={"lens": "dose", "dose_mode": "wellbeing"})
    wellbeing_chart = wellbeing.context["dyn"]["charts"][0]
    assert wellbeing_chart["dose_mode"] == "wellbeing"
    assert len(wellbeing_chart["series"]) == 1 and wellbeing_chart["series"][0]["key"] == "wellbeing"
    assert over_time.text != roles.text
    for page in (roles, over_time, heatmap, dose):
        assert page.status_code == 200
        assert 'class="dyn-form card trends9-filterbar"' in page.text
        assert 'name="value_mode"' not in page.text.split('class="dyn-form card trends9-filterbar"', 1)[1].split('</form>', 1)[0]
        assert 'class="trends9-respondent"' not in page.text
        assert "last 4 weeks" in page.text


def test_over_time_switch_restores_subject_lines_without_javascript_and_in_saved_views(
        app, db, new_client, login):
    """Fails when Round 9 forces the Over time lens back to role comparison."""
    client, project = _admin_page(app, db, new_client, login)
    base = f"/admin/projects/{project.id}/charts"

    roles = client.get(base, params={"lens": "time", "period": "4_weeks"})
    assert roles.status_code == 200 and roles.context["dq"].compare == "role"
    # Fix10: chart forms are marked data-chart-form (changed in place by trends9.js).
    # R10: the Lines switch is an r10-toggle group on the card (sheet 20).
    assert re.search(r'<form class="r10-toggle" role="group" aria-label="Lines:" data-chart-form method="get"',
                     roles.text)
    assert re.search(r'name="lines\[[^"]+\]" value="role"', roles.text)
    assert re.search(r'name="lines\[[^"]+\]" value="subject"', roles.text)
    assert "Lines:" in roles.text and "Roles" in roles.text and "Subjects" in roles.text

    subjects = client.get(base, params={
        "lens": "time", "compare": "subject", "period": "4_weeks"})
    assert subjects.status_code == 200 and subjects.context["dq"].compare == "subject"
    assert any(chart.get("compare_toggle") or (chart.get("lines") or {}).get("subjects")
               for chart in subjects.context["dyn"]["charts"])
    series_keys = {series["key"] for chart in subjects.context["dyn"]["charts"]
                   for series in chart.get("series", ())}
    assert series_keys and all(key.startswith("subject:") for key in series_keys)
    assert any(item["value"] == 0 for item in subjects.context["filter_options"]["subjects"])

    params = D.DynamicsQuery(compare="subject", period="all").params()
    params["lens"] = "time"
    saved = D.save_view(db, project.id, ADMIN, "Subjects over time", params)
    db.commit()
    restored = client.get(base, params={"view": saved.id})
    assert restored.status_code == 200
    assert restored.context["dq"].compare == "subject"
    assert restored.context["dq"].period == "all"

    for language, labels in (
        ("fr", ("Courbes :", "Rôles", "Matières")),
        ("lt", ("Linijos:", "Vaidmenys", "Dalykai")),
        ("en", ("Lines:", "Roles", "Subjects")),
    ):
        client.cookies.set("lang", language)
        localized = client.get(base, params={"lens": "time", "period": "4_weeks"})
        assert all(label in localized.text for label in labels)


def test_reader_scope_uses_four_weeks_selected_counts_chips_and_round9_breadcrumbs(
        app, db, new_client, login):
    """Fails when the curated all-history default leaks into the reader landing summary."""
    result = _create_demo(app)
    project = db.get(Campaign, result["project_id"])
    client = new_client()
    assert login(client, seed_demo.READER, name="Reader Demo").status_code == 303
    client.cookies.set("lang", "en")

    default = client.get("/reader/charts", params={"project": project.id})
    all_dates = client.get("/reader/charts", params={"project": project.id, "period": "all"})
    assert default.status_code == all_dates.status_code == 200
    assert default.context["dq"].period == "4_weeks"
    assert all_dates.context["dq"].period == "all"
    summary = default.context["reader_summary"]
    all_summary = all_dates.context["reader_summary"]
    assert summary["period"] in default.text
    assert summary["answers"] < all_summary["answers"]
    assert summary["missing"] <= all_summary["missing"]
    assert 'class="card trends9-reader-scope"' in default.text
    assert 'class="trends9-chip" href=' in default.text and "×" in default.text
    # G11: readers cannot open the Projects list; their crumbs start with the project.
    assert (f'<nav class="crumbs"><a href="/projects?project={project.id}">Demo — term monitoring</a>'
            in default.text)

    student_only = client.get("/reader/charts", params={
        "project": project.id, "period": "4_weeks", "roles": "student"})
    assert student_only.status_code == 200
    assert student_only.context["reader_summary"]["roles"] == ["student"]
    assert student_only.context["reader_summary"]["answers"] < summary["answers"]
    assert student_only.context["reader_summary"]["missing"] <= summary["missing"]

    admin = new_client()
    assert login(admin, ADMIN, name="Owner").status_code == 303
    admin.cookies.set("lang", "en")
    admin_page = admin.get(f"/admin/projects/{project.id}/charts", params={"lens": "time"})
    assert (f'<a href="/admin/projects">Project</a><span aria-hidden="true">›</span>'
            f'<a href="/admin/projects/{project.id}">Demo — term monitoring</a>' in admin_page.text)


def test_save_cancel_is_a_no_js_link_and_pin_is_persisted_in_saved_params(
        app, db, new_client, login):
    client, project = _admin_page(app, db, new_client, login)
    page = client.get(f"/admin/projects/{project.id}/charts", params={"lens": "roles"})
    assert '<a class="btn text sm" href="http://testserver/' in page.text
    save_form = page.text.split(f'action="/projects/{project.id}/dynamics/views?', 1)[1]
    token = re.search(r'name="csrf_token" value="([^"]+)"', save_form).group(1)
    saved = client.post(
        f"/projects/{project.id}/dynamics/views?lens=roles&period=4_weeks",
        data={"csrf_token": token, "name": "Pinned roles", "scope": "personal", "pinned": "1"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    manage = client.get(f"/admin/projects/{project.id}/charts", params={"manage": "1"})
    assert "Pinned roles" in manage.text and "Pinned" in manage.text
    assert "Overwrite" in manage.text
    assert "last 4 weeks" in manage.text
    entry = client.get(f"/admin/projects/{project.id}/charts")
    assert "roles" in entry.context["pinned_lenses"]
    assert "Pinned" in entry.text


def test_full_period_questionnaires_use_a_quiet_line_instead_of_bands():
    """Fails on the former thick, full-width questionnaire bars."""
    slots = [object(), object(), object(), object()]
    full = [{"start_slot": 0, "end_slot": 3}, {"start_slot": 0, "end_slot": 3}]
    partial = [{"start_slot": 0, "end_slot": 2}, {"start_slot": 0, "end_slot": 3}]
    assert D._questionnaires_cover_window(full, slots) is True
    assert D._questionnaires_cover_window(partial, slots) is False
    template = (ROOT / "app/templates/dyn/_charts.html").read_text(encoding="utf-8")
    assert "questionnaires_full_period" in template
    # Fix10 QA11 N9: the full-period case shows nothing at all (the quiet line was noise).
    assert "dyn-qband-full" not in template


def test_plain_list_questionnaires_use_round9_instead_of_the_legacy_page(
        app, db, new_client, login):
    """Fails on the former hierarchy-gated fallback for production projects."""
    client, project = _admin_page(app, db, new_client, login)
    stage_ids = [stage.id for stage in project.stages]
    category_ids = list(db.scalars(
        QuestionCategory.__table__.select().with_only_columns(QuestionCategory.id).where(
            QuestionCategory.project_id == project.id)).all())
    group_ids = list(db.scalars(
        QuestionGroup.__table__.select().with_only_columns(QuestionGroup.id).where(
            QuestionGroup.category_id.in_(category_ids))).all())
    db.execute(update(Question).where(Question.stage_id.in_(stage_ids)).values(
        category_id=None, group_id=None))
    db.execute(delete(StageGroup).where(StageGroup.stage_id.in_(stage_ids)))
    db.execute(delete(StageCategory).where(StageCategory.stage_id.in_(stage_ids)))
    if group_ids:
        db.execute(delete(QuestionGroup).where(QuestionGroup.id.in_(group_ids)))
    if category_ids:
        db.execute(delete(QuestionCategory).where(QuestionCategory.id.in_(category_ids)))
    db.commit()

    response = client.get(
        f"/admin/projects/{project.id}/charts", params={"lens": "roles"})

    assert response.status_code == 200
    assert 'id="trends9-workspace"' in response.text
    assert "Questionnaires" in response.text
    assert 'class="dyn-form card trends9-filterbar"' in response.text


def test_saved_analysis_period_overrides_the_four_week_lens_default(
        app, db, new_client, login):
    client, project = _admin_page(app, db, new_client, login)
    params = D.DynamicsQuery(period="all", compare="role").params()
    params["lens"] = "roles"
    saved = D.save_view(db, project.id, ADMIN, "All-history roles", params)
    db.commit()

    response = client.get(
        f"/admin/projects/{project.id}/charts", params={"view": saved.id})

    assert response.status_code == 200
    assert "all dates" in response.text
    assert 'class="trends9-lens active"' in response.text


def test_explorer_has_a_lazy_script_and_a_working_no_js_next_page_link(
        app, db, new_client, login):
    client, project = _admin_page(app, db, new_client, login)

    first = client.get(
        f"/admin/projects/{project.id}/charts", params={"period": "all"}
    )

    assert first.status_code == 200
    assert first.text.count('class="card dyn-chart-card') == D.CHART_PAGE_SIZE
    next_href = re.search(r'href="([^"]*chart_page=2[^"]*)"[^>]*data-next-charts', first.text)
    assert next_href is not None
    second = client.get(next_href.group(1).replace("&amp;", "&"))
    assert second.status_code == 200
    assert second.text.count('class="card dyn-chart-card') <= D.CHART_PAGE_SIZE
    assert "Showing charts 13–" in second.text
    assert '/static/js/trends9.js' in first.text


def test_saved_analysis_lists_every_unrestorable_item_on_load(
        app, db, new_client, login):
    client, project = _admin_page(app, db, new_client, login)
    query = D.DynamicsQuery(
        categories=(900001,), groups=(900002,), questions=(900003,),
        roles=("retired-role",), authors=("gone@example.org",),
    )
    saved = D.save_view(db, project.id, ADMIN, "Historical analysis", query.params())
    db.commit()

    response = client.get(
        f"/admin/projects/{project.id}/charts", params={"view": saved.id}
    )

    assert response.status_code == 200
    assert "Some saved items could not be restored" in response.text
    for value in ("900001", "900002", "900003", "retired-role", "gone@example.org"):
        assert value in response.text


def test_dose_view_and_csv_keep_separate_units_and_direction_rule(
        app, db, new_client, login):
    client, project = _admin_page(app, db, new_client, login)

    page = client.get(f"/admin/projects/{project.id}/charts", params={"lens": "dose"})
    export = client.get(f"/projects/{project.id}/dynamics.csv", params={"lens": "dose"})

    assert page.status_code == export.status_code == 200
    assert "Trend direction only; no shared unit axis." in page.text
    assert "Role and aggregation period are matched" in page.text
    header = export.text.splitlines()[0]
    assert header.endswith("unit,direction_rule")
    assert "Role and aggregation period are matched" in export.text
    assert "normalised %" in export.text


def test_mobile_question_picker_is_full_screen_and_has_apply_and_reset():
    css = (ROOT / "app/static/dyn.css").read_text(encoding="utf-8")
    template = (ROOT / "app/templates/trends9/page.html").read_text(encoding="utf-8")

    assert "@media(max-width:720px)" in css
    assert ".trends9-picker[open] .trends9-tree-panel{position:fixed;inset:0" in css
    positions = re.findall(
        r"\.trends9-picker\[open\] \.trends9-tree-panel\{position:([^;}]+)", css
    )
    assert positions == ["fixed"]
    assert "t('r9t.reset')" in template
    # Fix 11: the tree's main button is "Show charts" on every screen size.
    assert "data-tree-submit>{{ t('r9t.use_selection') }}</button>" in template


def test_collapsed_heatmap_rows_still_show_event_tiles(app, db, new_client, login):
    """Fails on visual6, where collapsed respondent rows hid every tile (empty default heatmap)."""
    client, project = _admin_page(app, db, new_client, login)
    page = client.get(f"/admin/projects/{project.id}/charts", params={"lens": "heatmap"}).text
    assert 'class="dyn-event-questionnaire"' in page
    summaries = page.split('class="dyn-event-questionnaire"')[1:]
    assert summaries
    for chunk in summaries:
        visible = chunk[:chunk.find('<details class="dyn-event-detail"') if '<details class="dyn-event-detail"' in chunk else len(chunk)]
        assert 'class="dyn-event-tile' in visible
    assert '<details class="dyn-event-detail">' in page            # question rows collapsed by default


def test_reader_number_signal_shows_value_with_unit_not_percent(app, db, new_client, login):
    result = _create_demo(app)
    client = new_client()
    assert login(client, seed_demo.READER, name="Reader Demo").status_code == 303
    client.cookies.set("lang", "en")
    response = client.get("/reader/charts", params={"project": result["project_id"]})
    signals = response.context["reader_summary"]["signals"]
    numbers = [signal for signal in signals if signal["number"]]
    assert numbers, "the demo reader default includes the dose number chart"
    for signal in numbers:
        assert signal["unit"] == "mg"
        # Fix10 T8: a neutral number signal that moved shows "first → last mg" ("Changed").
        shown = (f'{signal["first"]} → {signal["last"]} mg</strong>' if signal["state"] == "changed"
                 else f'{signal["latest"]} mg</strong>')
        assert shown in response.text and "%</strong>" not in shown
