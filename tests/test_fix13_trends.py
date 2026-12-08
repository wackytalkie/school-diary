"""Fix 13 Trends: filters on every question lens, truthful question counts, per-card
line modes, type-aware tree state, and the final picker ownership decisions.

Every regression in this file was run red against the r10-charts2 starting point.
"""
from __future__ import annotations

import html as _html
import re

import pytest
from sqlalchemy import func, select

from app import charts7 as D
from app.db import Question, QuestionCategory, QuestionGroup, Stage
from app.trends10 import question_type_key
from tests.conftest import ADMIN
from tests.test_fix11_trends import (_box, _form, _hierarchy, _label, _page, _rows,
                                    _submit, _tree)
from tests.test_r10_trends import _browser, _setup, _status, _text


def _lens_page(client, project, lens, params=(), lang="en"):
    client.cookies.set("lang", lang)
    response = client.get(
        f"/admin/projects/{project.id}/charts", params=[("lens", lens), *params])
    assert response.status_code == 200
    return response.text


def _type_bar(page: str) -> str:
    matches = re.findall(r'<div class="r10-types(?: [^"]*)?"[^>]*>(.*?)</div>', page, re.S)
    assert matches
    return matches[-1]


def _card(page: str, ident: str) -> str:
    start = page.index(f'id="chart-{ident}"')
    end = page.find("</figure>", start)
    return page[start:end]


def _active_line(card: str) -> str:
    return re.search(r'name="lines\[[^"]+\]" value="(role|subject|combined)" '
                     r'aria-pressed="true"', card).group(1)


# ------------------------------------------------------------------ 1. answer type on every question lens

@pytest.mark.parametrize(
    ("lens", "answer_type", "not_offered"),
    [("overview", "scale_0_4", "number"),
     ("roles", "change", ""),
     ("heatmap", "number", "choice"),
     ("dose", "scale_0_4", "choice")],
)
def test_answer_type_filter_is_available_and_lens_appropriate(
        app, db, new_client, login, lens, answer_type, not_offered):
    client, project, _keys = _setup(app, db, new_client, login)
    page = _lens_page(client, project, lens, [("type", answer_type), ("period", "all")])
    bar = _type_bar(page)
    assert f"type={answer_type}" in _html.unescape(bar)
    assert 'aria-current="true"' in bar
    if not_offered:
        assert f"type={not_offered}" not in _html.unescape(bar)
    picker = page.split("data-picker-types", 1)[1].split("</div>", 1)[0]
    assert f'data-picker-type="{answer_type}"' in picker


def test_compare_roles_type_filter_narrows_the_charts_and_survives_links(
        app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    page = _lens_page(client, project, "roles", [("type", "change"), ("period", "all")])
    text = _text(page.split("data-chart-results", 1)[1])
    assert _status(page) == 2
    assert "E.2.1" in text and "F.1" in text
    assert "A.1.3" not in text
    assert all("type=change" in _html.unescape(url) for url in
               re.findall(r'<a class="trends9-chip" href="([^"]+)"', page))


# ------------------------------------------------------------------ 2. every count uses card question semantics

def test_group_picker_label_matches_card_meta_and_empty_notice(
        app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    _categories, groups = _hierarchy(db, project)
    group = [row for rows in groups.values() for row in rows][0]
    params = [("groups", group.id), ("role", "teacher"), ("role", "parent"),
              ("role", "student"), ("period", "4_weeks")]
    page = _page(client, project, params)
    count = int(re.match(r"(\d+)", _label(page)).group(1))
    card = _card(page, f"group-{group.id}")
    assert f"{count} questions" in _text(card)
    empty = _page(client, project, params[:-1] + [
        ("period", "custom"), ("from", "2026-08-01"), ("to", "2026-08-31")])
    assert f"None of the {count} selected questions has answers" in _text(empty)


@pytest.mark.parametrize("lang", ["en", "fr", "lt"])
def test_weighted_picker_count_uses_each_language_plural(
        app, db, new_client, login, lang):
    client, project, _keys = _setup(app, db, new_client, login)
    _categories, groups = _hierarchy(db, project)
    group = [row for rows in groups.values() for row in rows][0]
    page = _page(client, project, [("groups", group.id)], lang)
    n = db.scalar(select(func.count(Question.id)).where(
        Question.group_id == group.id, Question.type.in_(D.CHART_TYPES), Question.hidden.is_(False)))
    # This demo group is five linked rows but eleven questionnaire questions.
    expected = {"en": f"{n} questions", "fr": f"{n} questions", "lt": f"{n} klausimų"}[lang]
    assert _label(page) == expected


# ------------------------------------------------------------------ 3. Lines is per card

def test_lines_mode_changes_and_is_remembered_per_card(app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    _categories, groups = _hierarchy(db, project)
    first, second = [row for rows in groups.values() for row in rows][:2]
    params = [("groups", first.id), ("groups", second.id), ("role", "teacher"),
              ("role", "parent"), ("role", "student"), ("period", "4_weeks")]
    changed = _page(client, project, params + [(f"lines[group:{first.id}]", "combined"),
                                                ("open", f"dyn-group-{first.id}")])
    assert _active_line(_card(changed, f"group-{first.id}")) == "combined"
    other = _page(client, project, params + [("open", f"dyn-group-{second.id}")])
    assert _active_line(_card(other, f"group-{second.id}")) == "role"
    remembered = _page(client, project, params + [("open", f"dyn-group-{first.id}")])
    assert _active_line(_card(remembered, f"group-{first.id}")) == "combined"


def test_lines_javascript_replaces_only_its_card(app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    _categories, groups = _hierarchy(db, project)
    first, second = [row for rows in groups.values() for row in rows][:2]
    url = (f"http://app.local/admin/projects/{project.id}/charts?lens=time"
           f"&groups={first.id}&groups={second.id}&role=teacher&role=parent&role=student&period=4_weeks"
           f"&open=dyn-group-{first.id}")
    pw, browser, page = _browser(client, 1280)
    try:
        page.goto(url)
        page.wait_for_load_state("networkidle")
        page.evaluate("document.querySelector('#chart-group-%d').dataset.marker='first'" % first.id)
        page.evaluate("document.querySelector('[data-chart-results]').dataset.marker='results'")
        page.click(f'#chart-group-{first.id} button[name="lines[group:{first.id}]"][value="combined"]')
        page.wait_for_function(
            "id => document.querySelector('#chart-group-' + id + ' button[value=combined]').getAttribute('aria-pressed') === 'true'",
            arg=first.id)
        assert page.get_attribute(f"#chart-group-{first.id}", "data-marker") is None
        assert page.get_attribute("[data-chart-results]", "data-marker") == "results"
    finally:
        browser.close()
        pw.stop()


# ------------------------------------------------------------------ 4. answer-type-aware tri-state tree

def test_zero_match_group_is_unticked_and_excluded_from_parent_state(
        app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    categories, groups = _hierarchy(db, project)
    group = groups[categories[0].id][0]
    page = _page(client, project, [("groups", group.id), ("type", "choice"), ("picker", "1")])
    tree = _tree(page)
    assert " checked" not in _box(tree, "groups", group.id)
    block = tree.split(f'name="groups" value="{group.id}"', 1)[1].split("</details>", 1)[0]
    assert re.search(r"data-tree-count>0</span>", block)
    assert " checked" not in _box(tree, "categories", categories[0].id)


def test_type_filtered_parent_cascades_only_matching_questions_with_javascript(
        app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    questions = list(db.scalars(select(Question).join(Stage).where(
        Stage.campaign_id == project.id)).all())
    category_id = next(question.category_id for question in questions if question.category_id is not None)
    category_questions = [question for question in questions if question.category_id == category_id
                          and question.type == "scale" and not question.hidden]
    category_questions[-1].min, category_questions[-1].max = 1, 5
    category_questions[-1].link_key = None      # its own tree row (a linked set shows the picked wording's type)
    db.commit()
    by_category = {}
    for question in questions:
        if question.category_id is not None and question.type in D.CHART_TYPES and not question.hidden:
            by_category.setdefault(question.category_id, {}).setdefault(question_type_key(question), []).append(question)
    cid, types = next((cid, types) for cid, types in by_category.items() if len(types) > 1)
    chosen_type = next(iter(types))
    picked = types[chosen_type][0]
    url = (f"http://app.local/admin/projects/{project.id}/charts?lens=time&question={picked.id}"
           f"&type={chosen_type}&picker=1")
    pw, browser, page = _browser(client, 1280)
    try:
        page.goto(url)
        page.wait_for_load_state("networkidle")
        category = page.locator(
            f'[data-tree-list] > details:has(> summary input[name=categories][value="{cid}"])')
        before = category.locator('[data-type-off] input[data-tree-leaf]').evaluate_all(
            "rows => rows.map(row => row.checked)")
        assert before and not any(before)
        category.locator(':scope > summary input[name="categories"]').check()
        assert category.locator('[data-atype]:not([data-type-off]) input[data-tree-leaf]').evaluate_all(
            "rows => rows.length > 0 && rows.every(row => row.checked)")
        assert category.locator('[data-type-off] input[data-tree-leaf]').evaluate_all(
            "rows => rows.map(row => row.checked)") == before
    finally:
        browser.close()
        pw.stop()


# ------------------------------------------------------------------ 5. final tree details and legacy identities

@pytest.mark.parametrize(
    ("lang", "hint", "empty"),
    [("en", "Reset selects everything; Show charts builds the charts.", "Tick at least one question"),
     ("fr", "Réinitialiser sélectionne tout ; Afficher les graphiques crée les graphiques.",
      "Cochez au moins une question"),
     ("lt", "Atkurti pažymi viską; Rodyti diagramas sukuria diagramas.",
      "Pažymėkite bent vieną klausimą")],
)
def test_tree_hint_and_empty_selection_message_are_localised(
        app, db, new_client, login, lang, hint, empty):
    client, project, _keys = _setup(app, db, new_client, login)
    page = _lens_page(client, project, "time", [("tree", "1"), ("period", "4_weeks")], lang)
    text = _text(page)
    assert hint in text
    assert empty in text
    assert page.count('class="card dyn-chart-card') == 0
    assert 'data-tree-empty' in page


def test_empty_tree_disables_submit_and_shows_message_with_javascript(
        app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    url = f"http://app.local/admin/projects/{project.id}/charts?lens=time&picker=1"
    pw, browser, page = _browser(client, 390)
    try:
        page.goto(url)
        page.wait_for_load_state("networkidle")
        page.locator("input[data-tree-leaf]").evaluate_all(
            "rows => rows.forEach(row => { row.checked = false; row.dispatchEvent(new Event('change', {bubbles:true})); })")
        assert page.locator("[data-tree-submit]").is_disabled()
        assert page.locator("[data-tree-empty]").is_visible()
        assert page.locator("[data-tree-empty]").inner_text() == "Tick at least one question"
    finally:
        browser.close()
        pw.stop()


def test_old_all_groups_link_stays_one_card_per_group_after_tree_submit(
        app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    categories, groups = _hierarchy(db, project)
    selected = groups[categories[0].id]
    page = _page(client, project, [("groups", row.id) for row in selected])
    assert _status(page) == len(selected)
    submitted = _page(client, project, _submit(_form(page)))
    assert _status(submitted) == len(selected)
    results = submitted.split("data-chart-results", 1)[1]
    assert all(f'id="chart-group-{row.id}"' in results for row in selected)


def test_saved_analysis_reopens_group_and_line_identities_exactly(
        app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    _categories, groups = _hierarchy(db, project)
    first, second = [row for rows in groups.values() for row in rows][:2]
    params = {
        "lens": "time", "period": "4_weeks", "groups": [first.id, second.id],
        "roles": ["teacher", "parent", "student"],
        f"lines[group:{first.id}]": "combined", f"lines[group:{second.id}]": "role",
    }
    view = D.save_view(db, project.id, ADMIN, "Fix 13 saved", params,
                       shared=True, admin=True)
    db.commit()
    first_page = client.get(f"/admin/projects/{project.id}/charts",
                            params={"view": view.id, "open": f"dyn-group-{first.id}"}).text
    assert _active_line(_card(first_page, f"group-{first.id}")) == "combined"
    second_page = client.get(f"/admin/projects/{project.id}/charts",
                             params={"view": view.id, "open": f"dyn-group-{second.id}"}).text
    assert _active_line(_card(second_page, f"group-{second.id}")) == "role"

