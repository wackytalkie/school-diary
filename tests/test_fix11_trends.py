"""Fix 11 Trends (owner's production report on the demo "Demo — term monitoring", Over time):
tri-state question tree, the picker label counts questions, Reset / Show charts with and without
JavaScript, one compact notice for items without answers in the period, readable numbers tables
and the question tree in code order.  Every test here fails on the v9.2 code."""
from __future__ import annotations

import html as _html
import re
from html.parser import HTMLParser

import pytest
from sqlalchemy import func, select

from app.db import Question, QuestionCategory, QuestionGroup
from app.qorder import CODE_RE, code_key
from tests.test_r10_trends import _browser, _setup, _status, _text

ALL_OCT_WEEKEND = [("period", "custom"), ("from", "2026-10-03"), ("to", "2026-10-04")]
BEFORE_PROJECT = [("period", "custom"), ("from", "2026-08-01"), ("to", "2026-08-31")]


def _page(client, project, params, lang="en"):
    client.cookies.set("lang", lang)
    response = client.get(f"/admin/projects/{project.id}/charts", params=[("lens", "time")] + params)
    assert response.status_code == 200
    return response.text


def _hierarchy(db, project):
    categories = list(db.scalars(select(QuestionCategory).where(
        QuestionCategory.project_id == project.id).order_by(QuestionCategory.position, QuestionCategory.id)))
    groups = {c.id: list(db.scalars(select(QuestionGroup).where(QuestionGroup.category_id == c.id)
                                    .order_by(QuestionGroup.position, QuestionGroup.id))) for c in categories}
    return categories, groups


class _Form(HTMLParser):
    """The inputs of the Trends filter form (#dyn-panel) as a browser without JavaScript sees them."""

    def __init__(self):
        super().__init__()
        self.inside = False
        self.inputs: list[dict] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form" and attrs.get("id") == "dyn-panel":
            self.inside = True
        elif tag == "input" and self.inside:
            self.inputs.append(attrs)

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False


def _form(page: str) -> list[dict]:
    parser = _Form()
    parser.feed(page)
    return parser.inputs


def _submit(inputs: list[dict], *, flip: dict[tuple[str, str], bool] | None = None) -> list[tuple[str, str]]:
    """What a no-JS browser submits: hidden inputs, ticked boxes and radios (``flip`` changes boxes)."""
    flip = flip or {}
    out = []
    for attrs in inputs:
        if "disabled" in attrs or not attrs.get("name"):
            continue
        kind = attrs.get("type", "text")
        key = (attrs["name"], attrs.get("value", ""))
        if kind in ("checkbox", "radio"):
            on = flip.get(key, "checked" in attrs)
            if not on:
                continue
        elif kind == "search":
            continue
        out.append((attrs["name"], attrs.get("value", "")))
    return out


def _tree(page: str) -> str:
    return page.split("data-tree-list")[1].split('class="trends9-tree-respondents"')[0]


def _box(tree: str, name: str, value) -> str:
    return re.search(r'<input type="checkbox" name="%s" value="%s"[^>]*>' % (name, value), tree).group(0)


def _rows(tree: str) -> list[str]:
    return re.findall(r'<input type="checkbox" name="questions"[^>]*>', tree)


def _label(page: str) -> str:
    return _html.unescape(re.search(r"data-picker-label[^>]*>([^<]*)<", page).group(1))


# ---------------------------------------------------------------- 4. tri-state tree, server render

def test_tree_initial_render_is_tri_state(app, db, new_client, login):
    """Old: every question of every group rendered ticked under one ticked group, and the
    category of a partly ticked group showed ticked."""
    client, project, _keys = _setup(app, db, new_client, login)
    categories, groups = _hierarchy(db, project)
    a, a1, a2 = categories[0], groups[categories[0].id][0], groups[categories[0].id][1]
    tree = _tree(_page(client, project, []))          # default Over time: A.1
    a_box = _box(tree, "categories", a.id)
    assert " checked" not in a_box and "data-indeterminate" in a_box
    assert " checked" in _box(tree, "groups", a1.id) and " checked" not in _box(tree, "groups", a2.id)
    a1_block = tree.split('name="groups" value="%d"' % a1.id)[1].split("</details>")[0]
    a2_block = tree.split('name="groups" value="%d"' % a2.id)[1].split("</details>")[0]
    assert _rows(a1_block) and all(" checked" in row for row in _rows(a1_block))
    assert _rows(a2_block) and not any(" checked" in row for row in _rows(a2_block))
    assert sum(" checked" in row for row in _rows(tree)) == len(_rows(a1_block))
    # Every group of A selected: A shows ticked (all its questions are), not indeterminate.
    tree = _tree(_page(client, project, [("grp", g.id) for g in groups[a.id]]))
    assert " checked" in _box(tree, "categories", a.id) and "data-indeterminate" not in _box(tree, "categories", a.id)


def test_tree_parent_markers_and_no_js_parent_untick(app, db, new_client, login):
    """Without JavaScript, unticking a ticked parent unticks its questions and ticking a parent
    ticks them (old: the parent box was ignored and every ticked row became its own card)."""
    client, project, _keys = _setup(app, db, new_client, login)
    categories, groups = _hierarchy(db, project)
    a, b = categories[0], categories[1]
    page = _page(client, project, [("cat", a.id), ("cat", b.id)])
    assert _status(page) == 2
    inputs = _form(page)
    assert any(i.get("name") == "tree_was" and i.get("value") == f"c{a.id}" for i in inputs)
    # Untick A (its questions stay ticked in a browser without JavaScript): only B is left.
    data = _submit(inputs, flip={("categories", str(a.id)): False})
    after = _page(client, project, data)
    assert _status(after) == 1
    results = _text(after.split("data-chart-results")[1])
    assert "Psycho-emotional state and engagement" in results and "Learning and daily functioning" not in results
    tree = _tree(after)
    assert " checked" not in _box(tree, "categories", a.id) and "data-indeterminate" not in _box(tree, "categories", a.id)
    assert " checked" in _box(tree, "categories", b.id)
    # From the default (A.1), tick group A.2 without touching its questions: A.1 and A.2.
    a2 = groups[a.id][1]
    page = _page(client, project, [])
    after = _page(client, project, _submit(_form(page), flip={("groups", str(a2.id)): True}))
    assert _status(after) == 2
    tree = _tree(after)
    assert " checked" in _box(tree, "groups", a2.id) and "data-indeterminate" in _box(tree, "categories", a.id)
    # A question ticks only itself: untick one A.1 question → the other A.1 questions, one card each.
    a1 = groups[a.id][0]
    page = _page(client, project, [])
    a1_rows = [re.search(r'value="(\d+)"', row).group(1) for row in
               _rows(_tree(page).split('name="groups" value="%d"' % a1.id)[1].split("</details>")[0])]
    after = _page(client, project, _submit(_form(page), flip={("questions", a1_rows[0]): False}))
    assert _status(after) == len(a1_rows) - 1
    assert "data-indeterminate" in _box(_tree(after), "groups", a1.id)


def test_tree_submission_never_turns_every_ticked_row_into_a_card(app, db, new_client, login):
    """Old: submitting the default tree (all rows rendered ticked) gave 89 cards."""
    client, project, _keys = _setup(app, db, new_client, login)
    page = _page(client, project, [])
    again = _page(client, project, _submit(_form(page)))
    assert _status(again) == _status(page) == 1
    a1 = _hierarchy(db, project)[1][_hierarchy(db, project)[0][0].id][0]
    count = db.scalar(select(func.count(Question.id)).where(
        Question.group_id == a1.id, Question.hidden.is_(False)))
    assert _label(again) == _label(page) == f"{count} questions"


# ---------------------------------------------------------------- 7. label, Reset, Show charts

def test_picker_label_counts_questions_with_plurals(app, db, new_client, login):
    """Old: "1 selected" for a whole group of questions."""
    client, project, keys = _setup(app, db, new_client, login)
    categories, groups = _hierarchy(db, project)
    group_count = db.scalar(select(func.count(Question.id)).where(
        Question.group_id == groups[categories[0].id][0].id, Question.hidden.is_(False)))
    category_count = db.scalar(select(func.count(Question.id)).where(
        Question.category_id == categories[0].id, Question.hidden.is_(False)))
    assert _label(_page(client, project, [])) == f"{group_count} questions"
    one = [("question", keys["demo_teacher_a_1_3"])]
    assert _label(_page(client, project, one)) == "1 question"
    assert _label(_page(client, project, one, "fr")) == "1 question"
    assert _label(_page(client, project, [], "fr")) == f"{group_count} questions"
    assert _label(_page(client, project, one, "lt")) == "1 klausimas"
    assert _label(_page(client, project, [], "lt")) == f"{group_count} klausimų"
    a = categories[0]
    lt_word = ("klausimas" if category_count % 10 == 1 and category_count % 100 != 11 else
               "klausimai" if 2 <= category_count % 10 <= 9 and not 11 <= category_count % 100 <= 19 else
               "klausimų")
    assert _label(_page(client, project, [("cat", a.id)], "lt")) == f"{category_count} {lt_word}"
    # Everything ticked: "All questions" (and the plural templates for JavaScript are there).
    page = _page(client, project, [])
    everything = _submit(_form(page), flip={(i["name"], i["value"]): True for i in _form(page)
                                              if i.get("name") in ("questions",)})
    full = _page(client, project, everything)
    assert _label(full) == "All questions"
    assert 'data-one="%1 question"' in full and 'data-many="%1 questions"' in full
    assert "Toutes les questions" in _page(client, project, everything, "fr")


def test_reset_without_javascript_ticks_everything_and_show_charts_applies_it(app, db, new_client, login):
    """Old: Reset was a link back to the default page (A.1 again: "does nothing")."""
    client, project, _keys = _setup(app, db, new_client, login)
    page = _page(client, project, [("period", "all")])
    reset_url = _html.unescape(re.search(r'href="([^"]+)" data-tree-reset', page).group(1))
    assert "tree_reset=1" in reset_url and "picker=1" in reset_url
    response = client.get(reset_url)
    reset = response.text
    # The charts stay as they were; the tree is open with every question ticked and the defaults.
    assert _status(reset) == _status(page) == 1
    assert 'class="trends9-picker" name="popup" open' in reset
    tree = _tree(reset)
    assert _rows(tree) and all(" checked" in row for row in _rows(tree))
    assert _label(reset) == "All questions"
    assert re.search(r'name="period" value="4_weeks"[^>]* checked', reset)
    # "Show charts" (the main button) applies it: every category is a card, plus the questions
    # outside categories.
    applied = _page(client, project, _submit(_form(reset)))
    assert _label(applied) == "All questions" and _status(applied) > 1
    assert "last 4 weeks" in _text(applied)
    assert ">Show charts<" in reset and ">Use selection<" not in reset


# ---------------------------------------------------------------- 6. one compact notice

def test_items_without_answers_in_the_period_are_one_compact_notice(app, db, new_client, login):
    """Old: one block per question ("No answers to X in …" + two buttons), 11 times, after the charts."""
    client, project, keys = _setup(app, db, new_client, login)
    every = [("question", qid) for qid in sorted(keys.values())]
    page = _page(client, project, every + ALL_OCT_WEEKEND)
    text = _text(page)
    assert text.count("11 of 56 selected questions have no answers in 3–4 Oct 2026") == 1
    assert "No answers to" not in text and "give no chart" not in text
    assert page.count('class="card r10-period-notice"') == 1
    notice = page.split('class="card r10-period-notice"')[1].split("</section>")[0]
    assert notice.count(">Show all dates<") == 1 and notice.count(">Show questionnaire period<") == 1
    assert '<details class="r10-which">' in notice and "<summary>Which questions</summary>" in notice
    assert notice.count("<li>") == 11 and "The last answer was on 2 Oct 2026." in notice
    # Charts follow directly below the notice.
    assert page.index('class="card r10-period-notice"') < page.index("data-chart-results")
    assert _status(page) == 45
    fr = _text(_page(client, project, every + ALL_OCT_WEEKEND, "fr"))
    assert "11 questions sélectionnées sur 56 n’ont aucune réponse" in fr and "Quelles questions" in fr
    lt = _text(_page(client, project, every + ALL_OCT_WEEKEND, "lt"))
    assert "11 iš 56 pasirinktų klausimų neturi atsakymų" in lt and "Kurie klausimai" in lt


def test_no_selected_item_with_answers_keeps_the_compact_empty_state(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    every = [("question", qid) for qid in sorted(keys.values())]
    page = _page(client, project, every + BEFORE_PROJECT)
    text = _text(page)
    assert _status(page) == 0 and page.count('class="card r10-period-notice"') == 1
    assert "None of the 56 selected questions has answers in" in text
    assert "No answers to" not in text and text.count("Show all dates") == 1
    # A single question keeps its own empty card.
    one = _page(client, project, [("question", keys["demo_teacher_a_1_3"])] + BEFORE_PROJECT)
    assert "r10-period-notice" not in one and "No answers to A.1.3" in _text(one)


# ---------------------------------------------------------------- order

def test_question_tree_lists_questions_in_code_order(app, db, new_client, login):
    """Old: per questionnaire (A.1.1, A.1.2, A.1.3, then the Student A.1.2 …)."""
    client, project, _keys = _setup(app, db, new_client, login)
    tree = _tree(_page(client, project, [("period", "all")]))
    for block in tree.split('class="trends9-tree-group')[1:]:
        labels = re.findall(r'class="trends9-tree-question"[^>]*><input[^>]*><span>([^<]+)', block.split("</details>")[0])
        codes = [CODE_RE.match(_html.unescape(label)) for label in labels]
        keys = [code_key(match.group(1)) for match in codes if match]
        assert keys == sorted(keys), labels
        # Coded questions first, uncoded after.
        assert [bool(m) for m in codes] == sorted((bool(m) for m in codes), reverse=True)


# ---------------------------------------------------------------- browser

def _close(pw, browser):
    try:
        browser.close()
    finally:
        pw.stop()


STATE_JS = """(sel) => { const d = document.querySelector(sel); const box = d.querySelector(':scope > summary input');
  const rows = [...d.querySelectorAll('input[data-tree-leaf]')];
  return {checked: box.checked, ind: box.indeterminate, on: rows.filter(r => r.checked).length, rows: rows.length,
          groups: [...d.querySelectorAll('details input[name=groups]')].map(g => [g.checked, g.indeterminate])}; }"""


def test_tree_cascades_with_javascript_and_reset_show_charts(app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    categories, groups = _hierarchy(db, project)
    a = categories[0]
    group_count = db.scalar(select(func.count(Question.id)).where(
        Question.group_id == groups[a.id][0].id, Question.hidden.is_(False)))
    category_count = db.scalar(select(func.count(Question.id)).where(
        Question.category_id == a.id, Question.hidden.is_(False)))
    sel = "[data-tree-list] > details:has(> summary input[name=categories][value='%d'])" % a.id
    url = f"http://app.local/admin/projects/{project.id}/charts?lens=time"
    for width in (1280, 390):
        pw, browser, page = _browser(client, width)
        try:
            page.goto(url)
            page.wait_for_load_state("networkidle")
            page.evaluate("window.__marker = 1")
            assert page.inner_text("[data-picker-label]") == f"{group_count} questions"
            page.click("[data-picker] > summary")
            state = page.evaluate(STATE_JS, sel)
            assert not state["checked"] and state["ind"] and state["on"] == 5
            box = page.locator(sel + " > summary input[name=categories]")
            box.click()                                   # tick A: every question of A
            state = page.evaluate(STATE_JS, sel)
            assert state["checked"] and not state["ind"] and state["on"] == state["rows"] == 17
            assert all(g == [True, False] for g in state["groups"])
            assert page.inner_text("[data-picker-label]") == f"{category_count} questions"
            box.click()                                   # untick A: none (the owner's bug)
            state = page.evaluate(STATE_JS, sel)
            assert not state["checked"] and not state["ind"] and state["on"] == 0
            assert all(g == [False, False] for g in state["groups"])
            assert page.locator("[data-tree-submit]").is_disabled()
            # A question ticks only itself; its parents become indeterminate.
            page.locator(sel + " input[data-tree-leaf]").first.check()
            state = page.evaluate(STATE_JS, sel)
            assert state["on"] == 1 and state["ind"] and [True, False] not in state["groups"]
            assert [False, True] in state["groups"]
            assert page.inner_text("[data-picker-label]") == "1 question"
            # Search: the parent ticks only the questions the search shows.
            page.fill("[data-tree-search]", "concentration")
            box.click()
            visible = page.evaluate("""(sel) => [...document.querySelector(sel).querySelectorAll('input[data-tree-leaf]')]
                .map(r => [r.checked, r.closest('[hidden]') === null])""", sel)
            assert any(v for _c, v in visible) and any(not v for _c, v in visible)
            assert all(c == v for c, v in visible if v) and not any(c for c, v in visible if not v and c)
            assert page.evaluate(STATE_JS, sel)["ind"]
            # Reset: everything (search cleared), applied with "Show charts".
            page.click("[data-tree-reset]")
            assert page.inner_text("[data-picker-label]") == "All questions"
            assert page.evaluate("[...document.querySelectorAll('input[data-tree-leaf]')].every(r => r.checked)")
            assert page.input_value("[data-tree-search]") == ""
            assert page.evaluate("[...document.querySelectorAll('input[data-tree-was]')].every(i => i.disabled)")
            page.click("[data-tree-submit]")
            page.wait_for_function("() => /tree=1/.test(location.href)", timeout=10_000)
            page.wait_for_function("() => !document.querySelector('[data-picker]').open", timeout=10_000)
            assert page.evaluate("window.__marker") == 1                  # rebuilt in place
            assert page.inner_text("[data-picker-label]") == "All questions"
            assert int(re.search(r"Showing (\d+) chart", page.inner_text(".trends9-status")).group(1)) > 1
        finally:
            _close(pw, browser)


TABLE_JS = """() => { const out = [];
  document.querySelectorAll('.r10-numbers table.data').forEach(t => { if (!t.offsetParent) return;
    t.querySelectorAll('tr').forEach(tr => [...tr.children].forEach(c => {
      const r = c.getBoundingClientRect();
      if (c.scrollWidth > c.clientWidth + 1) out.push(['cell', c.textContent.trim().slice(0, 40)]);
      c.querySelectorAll('*').forEach(el => { const e = el.getBoundingClientRect();
        if (e.width && (e.right > r.right + 0.5 || e.left < r.left - 0.5)) out.push(['child', el.textContent.trim().slice(0, 40)]); });
    })); });
  document.querySelectorAll('.r10-mobile-numbers p').forEach(p => { if (!p.offsetParent) return;
    const r = p.getBoundingClientRect(), kids = [...p.children].map(k => k.getBoundingClientRect());
    kids.forEach(k => { if (k.right > r.right + 0.5) out.push(['mobile', p.textContent.trim().slice(0, 40)]); });
    if (kids.length === 2 && kids[0].right > kids[1].left + 0.5 && Math.abs(kids[0].top - kids[1].top) < 4)
      out.push(['mobile-overlap', p.textContent.trim().slice(0, 40)]); });
  return out; }"""


@pytest.mark.parametrize("width", [1280, 390])
def test_numbers_table_row_names_never_run_over_the_values(app, db, new_client, login, width):
    """Old: "History and geography" ran over the first value column (1280)."""
    client, project, keys = _setup(app, db, new_client, login)
    qid = keys["demo_teacher_a_1_3"]
    base = f"http://app.local/admin/projects/{project.id}/charts?lens=time&compare=subject&value_mode=raw&period=4_weeks"
    for url in (base + f"&question={qid}",
                base + "".join(f"&question={keys[k]}" for k in ("demo_teacher_a_1_1", "demo_teacher_a_1_2",
                                                                 "demo_teacher_a_1_3"))):
        pw, browser, page = _browser(client, width)
        try:
            page.goto(url)
            page.wait_for_timeout(200)
            page.evaluate("document.querySelectorAll('.r10-numbers').forEach(d => d.open = true)")
            assert "History and geography" in page.inner_text(".r10-numbers")
            assert page.evaluate(TABLE_JS) == []
            assert page.evaluate("document.documentElement.scrollWidth") <= width
        finally:
            _close(pw, browser)


# ---------------------------------------------------------------- per-card settings (owner, 2026-12-07)

def _card_scale(page, ident):
    """The value caption of one card: "% of the scale" (normalised) or the raw scale ("Scale 0–4")."""
    start = page.index(f'id="chart-{ident}"')
    nxt = page.find('id="chart-', start + 10)
    text = _text(page[start:nxt if nxt > 0 else len(page)])
    return "normalised" if "% of the scale" in text else "raw" if "Scale 0–4" in text else None


def test_average_or_normalised_changes_only_the_card_it_was_set_on(app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    _categories, groups = _hierarchy(db, project)
    first, second = [group for rows in groups.values() for group in rows][:2]
    params = [("groups", str(first.id)), ("groups", str(second.id)), ("role", "teacher"), ("role", "parent"),
              ("role", "student"), ("period", "4_weeks")]
    page = _page(client, project, params)
    assert (_card_scale(page, f"group-{first.id}"), _card_scale(page, f"group-{second.id}")) == \
        ("normalised", "normalised")
    page = _page(client, project, params + [(f"vmode[group:{first.id}]", "raw")])
    assert (_card_scale(page, f"group-{first.id}"), _card_scale(page, f"group-{second.id}")) == ("raw", "normalised")
    # Remembered for the session per card: the next page keeps it on the first card only.
    page = _page(client, project, params)
    assert (_card_scale(page, f"group-{first.id}"), _card_scale(page, f"group-{second.id}")) == ("raw", "normalised")


def test_lines_combined_stays_combined(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    params = [("question", str(keys["demo_teacher_a_1_3"])), ("role", "teacher"), ("role", "parent"),
              ("role", "student"), ("period", "4_weeks")]
    page = _page(client, project, params + [("compare", "combined")])
    assert re.findall(r'name="lines\[[^"]+\]" value="(\w+)" aria-pressed="true"', page)[:1] == ["combined"]


def test_cards_side_by_side_keep_opened_tables_and_periods_inside_the_card(app, db, new_client, login):
    """Owner: an opened Compare-two-periods card and its numbers ran into the next card (3 cards per row)."""
    client, project, _keys = _setup(app, db, new_client, login)
    _categories, groups = _hierarchy(db, project)
    ids = [group.id for rows in groups.values() for group in rows][:5]
    query = "&".join(f"groups={gid}" for gid in ids) + f"&aview[group:{ids[3]}]=before_after"
    url = (f"http://app.local/admin/projects/{project.id}/charts?lens=time&{query}"
           "&role=teacher&role=parent&role=student&period=4_weeks")
    pw, browser, page = _browser(client, 1280)
    try:
        page.goto(url)
        page.wait_for_load_state("networkidle")
        page.evaluate("document.querySelectorAll('.trends9-results details').forEach(d => d.open = true)")
        spill = page.evaluate("""() => {
          const out = [];
          for (const card of document.querySelectorAll('.trends9-grid .dyn-chart-card')) {
            const box = card.getBoundingClientRect();
            for (const el of card.querySelectorAll('*')) {
              if (el.closest('.table-wrap') && !el.classList.contains('table-wrap')) continue;
              const r = el.getBoundingClientRect();
              if (r.width && (r.right > box.right + 1 || r.left < box.left - 1)) out.push(el.tagName + '.' + el.className);
            }
          }
          for (const cell of document.querySelectorAll('.trends9-grid .dyn-chart-card td, .trends9-grid .dyn-chart-card th')) {
            if (cell.offsetParent && cell.scrollWidth > cell.clientWidth + 1) out.push('overlap:' + cell.textContent.trim().slice(0, 20));
          }
          return out.slice(0, 5);
        }""")
        assert page.locator(".trends9-grid .dyn-chart-card").count() == 5
        assert spill == []
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


def test_items_of_another_answer_type_are_one_compact_notice(app, db, new_client, login):
    """Owner: "42 selected items give no chart" listed every item with its own pair of buttons."""
    client, project, _keys = _setup(app, db, new_client, login)
    categories, _groups = _hierarchy(db, project)
    params = [("categories", str(c.id)) for c in categories] + [
        ("type", "choice"), ("role", "teacher"), ("role", "parent"), ("role", "student"), ("period", "4_weeks")]
    page = _page(client, project, params)
    text = _text(page)
    assert "selected items give no chart" not in text
    start = page.rindex("<section", 0, page.index('id="r10-notice-type"'))
    notice = page[start:page.index("</section>", start)]
    assert re.search(r"(\d+) of (\d+) selected questions are not Choice questions|"
                     r"None of the \d+ selected questions is a Choice question", _text(notice))
    assert notice.count("Show all answer types") == 1 and "Which items" in notice
    assert page.count("Show Scale 0–4") == 0
