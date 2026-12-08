"""Fix10 Trends: mockup layout (lens tabs, status strip, compact chart pages, heatmap legend)
and the explorer bugs found by the parity pass.  Every test here fails on the pre-fix10 code."""
from __future__ import annotations

import html as _html
import mimetypes
import os
import re
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from app import charts7 as D
from app.db import Campaign, QuestionCategory, QuestionGroup
from scripts import seed_demo
from tests.conftest import ADMIN

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"
# The mockups' clock (Thursday 3 Dec 2026, 17:30 Vilnius), the day after the demo data ends.
CLOCK = datetime(2026, 12, 3, 15, 30)
DYN_CSS = (STATIC / "dyn.css").read_text(encoding="utf-8")


def _setup(app, db, new_client, login):
    app.state.clock = lambda: CLOCK
    result = seed_demo.create_demo(app)
    client = new_client()
    assert login(client, ADMIN, name="Owner").status_code == 303
    client.cookies.set("lang", "en")
    project = db.get(Campaign, result["project_id"])
    categories = list(db.scalars(select(QuestionCategory).where(
        QuestionCategory.project_id == project.id).order_by(QuestionCategory.position,
                                                              QuestionCategory.id)))
    groups = {category.id: [group.id for group in db.scalars(select(QuestionGroup).where(
        QuestionGroup.category_id == category.id).order_by(QuestionGroup.position, QuestionGroup.id))]
        for category in categories}
    return client, project, categories, groups


def _page(client, project, params):
    response = client.get(f"/admin/projects/{project.id}/charts", params=params)
    assert response.status_code == 200
    return response.text


def _cards(text: str) -> int:
    return text.count('class="card dyn-chart-card')


def _status_count(text: str) -> int:
    return int(re.search(r'class="trends9-status-line"><strong>Showing (\d+) chart', text).group(1))


def _chips(text: str) -> list[str]:
    return [_html.unescape(label) for label in
            re.findall(r'class="trends9-chip"[^>]*><span>([^<]*)</span>', text)]


# ---------------------------------------------------------------- explorer bugs

def test_over_time_category_only_selection_charts_that_category(app, db, new_client, login):
    """Old: the lens injected the first group of another category → 0 charts."""
    client, project, categories, _groups = _setup(app, db, new_client, login)
    text = _page(client, project, [("lens", "time"), ("cat", categories[1].id)])
    assert _status_count(text) == 1 and _cards(text) == 1
    assert "Psycho-emotional state and engagement" in text.split('data-chart-results')[1]


def test_over_time_groups_plus_category_are_separate_cards(app, db, new_client, login):
    """Old: groups ∩ category gave 0 charts; the mockup shows one card per selection."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    a1, a2 = groups[categories[0].id][:2]
    text = _page(client, project, [("lens", "time"), ("grp", a1), ("grp", a2),
                                   ("cat", categories[1].id)])
    assert _status_count(text) == 3 and _cards(text) == 3
    results = text.split("data-chart-results")[1]
    for title in ("Attention and concentration", "Executive functions", "Psycho-emotional"):
        assert title in results
    assert "A.1 · Attention and concentration" in _chips(text)  # short group chip


def test_over_time_every_group_selected_is_one_card_per_group(app, db, new_client, login):
    """Old: an explicit 'all groups' was normalised to 'no filter' → a single chart."""
    client, project, _categories, groups = _setup(app, db, new_client, login)
    every = [gid for values in groups.values() for gid in values]
    text = _page(client, project, [("lens", "time")] + [("grp", gid) for gid in every])
    assert _status_count(text) == len(every)
    assert _cards(text) == D.CHART_PAGE_SIZE
    # A long selection is one summary chip, not one chip per group.
    assert f"{len(every)} selected questions/groups" in _chips(text)
    # The tree reflects exactly that selection: each group checked, and (Fix 11 tri-state rule) each
    # category whose questions are then all ticked shows ticked.
    assert len(re.findall(r'name="groups" value="\d+" checked', text)) == len(every)
    assert len(re.findall(r'name="categories" value="\d+" checked', text)) == sum(1 for v in groups.values() if v)


def test_over_time_default_tree_does_not_check_every_category(app, db, new_client, login):
    client, project, _categories, groups = _setup(app, db, new_client, login)
    text = _page(client, project, [("lens", "time")])
    assert _cards(text) == 1
    assert len(re.findall(r'name="groups" value="\d+" checked', text)) == 1
    assert not re.findall(r'name="categories" value="\d+" checked', text)


def _dose_numbers(text: str) -> str:
    return text.split('id="dyn-dose-wellbeing"')[1].split('class="dyn-data"')[1].split("</details>")[0]


def test_dose_lens_applies_the_category_refinement(app, db, new_client, login):
    """Old: the Dose lens dropped categories/groups/questions; every refinement gave the same line."""
    client, project, categories, _groups = _setup(app, db, new_client, login)
    broad = _page(client, project, [("lens", "dose")])
    refined = {category.code: _page(client, project, [("lens", "dose"), ("cat", category.id)])
               for category in categories}
    charted = {code: text for code, text in refined.items() if 'id="dyn-dose-wellbeing"' in text}
    assert len(charted) >= 2
    numbers = {code: _dose_numbers(text) for code, text in charted.items()}
    assert len(set(numbers.values())) > 1
    assert any(value != _dose_numbers(broad) for value in numbers.values())
    code, text = next(iter(charted.items()))
    assert any(label.startswith(f"{code} · ") for label in _chips(text))
    # The role chip names only the matched role (status strip says the same).
    assert [chip for chip in _chips(text) if chip in ("Parent", "Student", "Teacher")] == ["Parent"]


def test_heatmap_single_respondent_shows_its_chip(app, db, new_client, login):
    """Old: a respondent that was the only offered teacher was normalised away (no chip)."""
    client, project, _categories, _groups = _setup(app, db, new_client, login)
    base = _page(client, project, [("lens", "heatmap")])
    authors = re.findall(r'name="authors" value="([^"]+)"', base)
    assert authors
    # The tree does not pre-check respondents (unchecked = every respondent).
    assert not re.findall(r'name="authors" value="[^"]+" checked', base)
    author = _html.unescape(authors[0])
    text = _page(client, project, [("lens", "heatmap"), ("au", author)])
    chips = _chips(text)
    label = _html.unescape(re.search(
        r'name="authors" value="%s" checked>([^<]+)' % re.escape(authors[0]), text).group(1))
    assert label in chips
    assert not {"Parent", "Parents", "Student"} & set(chips)
    assert label in re.search(r'class="trends9-status-line"><strong>([^<]+)', text).group(1)
    assert "respondent refinement" in text
    # When the chosen respondents are every offered one (the parity project has a single
    # teacher), the refinement used to be normalised away and the chip disappeared.
    every = _page(client, project, [("lens", "heatmap")] + [("au", _html.unescape(a)) for a in authors])
    assert len([chip for chip in _chips(every) if chip not in ("last 4 weeks",)]) == len(authors)


# ---------------------------------------------------------------- layout model

def test_entry_highlights_overview_and_has_no_chart_pager(app, db, new_client, login):
    client, project, _c, _g = _setup(app, db, new_client, login)
    text = _page(client, project, {})
    assert re.search(r'class="trends9-lens active" aria-current="page"><strong>Overview', text)
    assert 'class="eyebrow kicker trends9-kicker"' in text
    assert "Showing charts" not in text and 'id="chart-more"' not in text
    assert text.count("trends9-soft-btn") == 5


def test_status_strip_names_one_chart_in_the_singular(app, db, new_client, login):
    client, project, categories, groups = _setup(app, db, new_client, login)
    text = _page(client, project, [("lens", "roles"), ("grp", groups[categories[0].id][0])])
    assert "Showing 1 chart ·" in text and "Showing 1 charts" not in text
    # Owner 2026-12-07: the lens explanation continues the status sentence (grey), no separate blue note.
    assert 'class="trends9-lens-note"> — ' in text


def test_multi_chart_results_are_compact_pages_with_prev_next(app, db, new_client, login):
    client, project, _c, _g = _setup(app, db, new_client, login)
    first = _page(client, project, [("lens", "roles")])
    total = _status_count(first)
    assert total > D.CHART_PAGE_SIZE
    assert first.count("dyn-chart-compact") == D.CHART_PAGE_SIZE
    assert 'class="trends9-results trends9-grid cols-3"' in first
    assert "dyn-kpis" not in first.split("data-chart-results")[1]  # KPI tiles live in the opened chart
    assert f"Showing charts 1–12 of {total}." in first
    assert "CHART 1" not in first and ">Chart 1<" in first
    pager = first.split('id="chart-more"')[1].split("</nav>")[0]
    assert "data-next-charts" in pager and "Previous" not in pager
    second_url = _html.unescape(re.search(r'href="([^"]+)"[^>]*data-next-charts', pager).group(1))
    second = client.get(second_url).text
    assert f"Showing charts 13–" in second and ">Chart 13<" in second
    pager2 = second.split('id="chart-more"')[1].split("</nav>")[0]
    assert "Previous 12" in pager2


def test_open_chart_shows_one_full_card_with_a_way_back(app, db, new_client, login):
    client, project, _c, _g = _setup(app, db, new_client, login)
    first = _page(client, project, [("lens", "roles")])
    open_url = _html.unescape(re.findall(r'href="([^"]+)">Open chart<', first)[2])
    opened = client.get(open_url).text
    assert _cards(opened) == 1 and "dyn-chart-compact" not in opened
    assert "dyn-kpis" in opened
    assert "Chart 3 of" in opened and "Back to all" in opened
    back = _html.unescape(re.search(r'href="([^"]+)">← Back to all', opened).group(1))
    assert "open=" not in back and _cards(client.get(back.split("#")[0]).text) > 1


def test_time_charts_use_week_ranges_and_whole_percent_ticks(app, db, new_client, login):
    client, project, categories, groups = _setup(app, db, new_client, login)
    text = _page(client, project, [("lens", "roles"), ("grp", groups[categories[0].id][0])])
    svg = text.split('class="dyn-svg dyn-data-plot"')[1].split("</svg>")[0]
    assert re.search(r'>\d{1,2}–\d{1,2} [A-Z][a-z]{2}<|>\d{1,2} [A-Z][a-z]{2}–\d{1,2} [A-Z][a-z]{2}<', svg)
    assert ">100%<" in svg and ">100.0 %<" not in svg
    assert 'viewBox="0 0 800 ' in text
    # Legend chips sit below the plot (mockup), not above it.
    card = text.split('class="card dyn-chart-card"')[1]
    assert card.index("dyn-data-plot") < card.index("dyn-series-legend")


def test_heatmap_main_legend_is_submitted_missed_not_expected(app, db, new_client, login):
    client, project, _c, _g = _setup(app, db, new_client, login)
    text = _page(client, project, [("lens", "heatmap")])
    key = text.split('class="dyn-heat-key"')[1].split("</ul>")[0]
    # Owner: legend wording "Submitted / Missed / Not expected".
    assert "Submitted" in key and "</span>Missed</li>" in key and "Not expected" in key
    assert 'dyn-event-tile missed' in key and 'dyn-event-tile done-state' in key
    # The 1–5 value scale appears only inside opened question rows.
    positions = [m.start() for m in re.finditer('class="dyn-event-palette"', text)]
    assert positions
    for position in positions:
        before = text[:position]
        assert before.rfind('<details class="dyn-event-detail"') > before.rfind("</details>")
    assert '<div class="dyn-heat-legend"><span class="dyn-event-palette">' not in text
    # Heatmap columns are week ranges, like the charts.
    assert re.search(r"<th[^>]*>\d{1,2}(?: [A-Z][a-z]{2})?–\d{1,2} [A-Z][a-z]{2}", text)


def test_dyn_css_matches_the_mockup_rules():
    # Chips wrap (no one-line scroller), header actions wrap on phones.
    assert re.search(r"\.trends9-chips\{[^}]*flex-wrap:wrap", DYN_CSS)
    assert "flex-wrap:nowrap;overflow-x:auto}" not in DYN_CSS.split(".trends9-chips{")[1].split("}")[0] + "}"
    assert ".trends9-actions{display:flex;max-width:100%;flex-wrap:nowrap" not in DYN_CSS
    # Selected lens: blue tint + underline; kicker small blue uppercase; status note blue/bold.
    assert re.search(r"\.trends9-lens\.active[^{]*\{[^}]*background:var\(--accent-soft\);"
                     r"box-shadow:inset 0 -2px var\(--accent\)", DYN_CSS)
    # Kicker type is the global G7 rule (.kicker/.eyebrow); Trends only sets the accent colour.
    assert re.search(r"\.trends9-kicker,\.trends9-entry-intro \.eyebrow\{display:block;padding:0;"
                     r"color:var\(--accent\)\}", DYN_CSS)
    assert re.search(r"\.trends9-status \.trends9-why\{color:var\(--accent\);font-size:13px;"
                     r"font-weight:700", DYN_CSS)  # pager / opened-chart note
    assert ".trends9-lens-note{color:var(--text-2);font-weight:400}" in DYN_CSS
    # Missed tiles and the legend share one colour; no orange dashed legend.
    assert ".dyn-event-tile.missed{border:1px solid var(--rouge-line);background:var(--rouge-soft)" in DYN_CSS
    # A heatmap that does not fit scrolls inside its card.
    assert re.search(r"\.dyn-event-fit\{[^}]*overflow-x:auto", DYN_CSS)


# ---------------------------------------------------------------- browser layout (390 / 1280)

def _browser(client, width, scale=1):
    from tests.conftest import forbid_in_fast_lane
    forbid_in_fast_lane("A browser test")
    sync_api = pytest.importorskip("playwright.sync_api")

    def route(rt, req):
        url = req.url.split("app.local", 1)[1]
        if url.startswith("/static/"):
            path = STATIC / url[8:].split("?")[0]
            if path.is_file():
                rt.fulfill(status=200, body=path.read_bytes(),
                           content_type=mimetypes.guess_type(str(path))[0] or "text/plain")
                return
            rt.fulfill(status=404, body="")
            return
        headers = {k: v for k, v in req.headers.items()
                   if k.lower() in ("x-requested-with", "accept", "x-app9-fragment", "content-type")}
        if req.method == "POST":
            # Forms really post (a test that submits must reach the POST handler, not a GET of the page).
            response = client.post(url, content=req.post_data_buffer or b"", headers=headers,
                                   follow_redirects=True)
        else:
            headers.pop("content-type", None)
            response = client.get(url, follow_redirects=True, headers=headers)
        rt.fulfill(status=response.status_code, body=response.content,
                   content_type=response.headers.get("content-type", "text/html"))

    pw = sync_api.sync_playwright().start()
    try:
        browser = pw.chromium.launch()
    except Exception as exc:  # pragma: no cover - browser not installed
        pw.stop()
        if os.environ.get("DIARY_REQUIRE_BROWSER") == "1":
            pytest.fail(f"chromium unavailable in the browser CI job: {exc}")
        pytest.skip(f"chromium unavailable: {exc}")
    try:
        context = browser.new_context(viewport={"width": width, "height": 900}, device_scale_factor=scale)
        context.route("**/*", route)
        return pw, browser, context.new_page()
    except BaseException:
        try:
            browser.close()
        finally:
            pw.stop()
        raise


CLIPPED_JS = """() => {
  const vw = document.documentElement.clientWidth, out = [];
  for (const el of document.querySelectorAll(
      '.trends9-actions .btn, .trends9-chip, .trends9-apply, .trends9-pager .btn, .dyn-series-chip')) {
    const r = el.getBoundingClientRect();
    if (r.width && (r.left < -0.5 || r.right > vw + 0.5)) out.push(el.textContent.trim());
  }
  return out;
}"""


def test_mobile_trends_nothing_clipped_and_three_charts_per_page(app, db, new_client, login):
    client, project, _c, _g = _setup(app, db, new_client, login)
    pw, browser, page = _browser(client, 390)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=roles")
        page.wait_for_timeout(200)
        assert page.evaluate(CLIPPED_JS) == []
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        visible = page.evaluate("""() => [...document.querySelectorAll('[data-chart-results] > .trends9-chart-wrap')]
            .filter(el => getComputedStyle(el).display !== 'none' && el.getBoundingClientRect().height > 0).length""")
        assert visible == 3
        assert "Showing charts 1–3 of" in page.inner_text(".trends9-mobile-pager")
        # First page: no "Previous" (it used to pick up the secondary-styled Next link).
        assert page.evaluate("getComputedStyle(document.querySelector('.trends9-mobile-pager .btn.secondary:not(.trends9-next)')).display") == "none"
        page.click(".trends9-mobile-pager .trends9-next")
        assert "Showing charts 4–6 of" in page.inner_text(".trends9-mobile-pager")
        # Filter chips wrap onto several lines instead of a one-line scroller.
        tops = page.evaluate("[...document.querySelectorAll('.trends9-chip')].map(c => Math.round(c.getBoundingClientRect().top))")
        assert len(set(tops)) > 1
        # The heatmap scrolls inside its card instead of being cut by overflow:hidden.
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=heatmap")
        page.wait_for_timeout(200)
        scroller = page.evaluate("""() => { const box = document.querySelector('.dyn-event-fit, .dyn-event-scroll');
            const s = getComputedStyle(box); return [s.overflowX, box.scrollWidth > box.clientWidth]; }""")
        assert scroller[0] == "auto" and scroller[1]
        assert page.evaluate(CLIPPED_JS) == []
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


def test_desktop_chart_end_labels_fit_inside_the_plot(app, db, new_client, login):
    client, project, categories, groups = _setup(app, db, new_client, login)
    pw, browser, page = _browser(client, 1280)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=roles&grp={groups[categories[0].id][0]}")
        page.wait_for_timeout(150)
        drawn = page.evaluate("document.querySelectorAll('svg.dyn-data-plot text').length")
        assert drawn > 0, "no end labels drawn: the check below would pass vacuously"
        cut = page.evaluate("""() => [...document.querySelectorAll('svg.dyn-data-plot text')].filter(t => {
            const s = t.ownerSVGElement.getBoundingClientRect(), r = t.getBoundingClientRect();
            return r.right > s.right + 0.5 || r.left < s.left - 0.5; }).map(t => t.textContent)""")
        assert cut == []
        assert page.evaluate(CLIPPED_JS) == []
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


def test_roles_lens_tree_narrowing_keeps_category_and_group_intersection(app, db, new_client, login):
    """CR1: categories and groups are separate cards only in the Over-time lens.  Elsewhere the
    tree narrows (category AND group): unticking category B and group A.1 gives the 15 charts of
    the pre-fix10 app (the union version charted 23, including category B)."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    a1 = groups[categories[0].id][0]
    params = [("lens", "roles")] + [("cat", c.id) for c in categories if c.id != categories[1].id]
    params += [("grp", gid) for c in categories for gid in groups[c.id] if gid != a1]
    text = _page(client, project, params)
    assert _status_count(text) == 15
    titles = re.findall(r"<h2>([^<]+)</h2>", text.split("data-chart-results")[1])
    assert "Attention and concentration by role" not in titles
    # Over time keeps every ticked group/category as its own card.
    union = _page(client, project, [("lens", "time")] + params[1:])
    assert _status_count(union) == len(params) - 1


# ---------------------------------------------------------------- QA10 round 2

def test_end_labels_keep_the_vertical_order_of_their_lines():
    """D3: the blue 70.8 label sat above green 81.3; labels must stack in value order."""
    series = [{"last": {"slot": 3, "value": value}} for value in (70.8, 81.3, 79.2)]
    D._label_offsets(series, 0.0, 100.0)
    tops = {item["last"]["value"]: 245 - item["last"]["value"] * 2.15 - 7 + item["last"]["label_dy"]
            for item in series}
    assert tops[81.3] < tops[79.2] < tops[70.8]
    assert all(item["last"]["show_label"] for item in series)
    assert tops[79.2] - tops[81.3] >= 13 and tops[70.8] - tops[79.2] >= 13


def test_roles_read_teacher_parent_student_everywhere(app, db, new_client, login):
    """D4: no mix of "Parents, Student, Teacher" / "Teachers"."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    text = _page(client, project, [("lens", "roles"), ("grp", groups[categories[0].id][0])])
    assert "Showing 1 chart · Teacher, Parent, Student ·" in text
    assert [chip for chip in _chips(text) if chip in ("Teacher", "Parent", "Student")] == [
        "Teacher", "Parent", "Student"]
    card = text.split("data-chart-results")[1]
    assert "Teachers" not in card and "Parents" not in card
    legend = re.findall(r'class="dyn-series-chip[^"]*"><span[^>]*></span>([^<]+)<', card)
    assert legend == ["Teacher", "Parent", "Student"]


def test_trends_counts_use_singular_forms(app, db, new_client, login):
    """D6: "1 refinements"."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    params = D.DynamicsQuery(roles=("parent",), period="4_weeks").params()
    params["lens"] = "roles"
    D.save_view(db, project.id, ADMIN, "One refinement", params)
    db.commit()
    text = client.get(f"/admin/projects/{project.id}/charts", params={"manage": "1"}).text
    assert "1 refinement" in text and "1 refinements" not in text


def test_question_tree_merges_linked_questions_and_mirrors_the_filter(app, db, new_client, login):
    """D11/N6: A.1.1/A.1.2 appeared once per questionnaire with identical labels, and categories
    B/C stayed ticked while none of their groups was included."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    a1 = groups[categories[0].id][0]
    text = _page(client, project, [("lens", "roles"), ("grp", a1)])
    tree = text.split("data-tree-list")[1].split("trends9-tree-respondents")[0]
    for block in tree.split('class="trends9-tree-group')[1:]:
        rows = re.findall(r'class="trends9-tree-question"[^>]*><input[^>]*><span>([^<]+?)'
                          r'(?: <small class="trends9-tree-source">· ([^<]+)</small>)?</span>', block.split("</details>")[0])
        assert rows
        assert len(rows) == len(set(rows))  # no indistinguishable duplicates
    # Category A: indeterminate (only A.1), not ticked (Fix 11 tri-state rule); the other categories
    # and A.1's siblings are not ticked.
    cats = dict(re.findall(r'name="categories" value="(\d+)"([^>]*)>', tree))
    assert "checked" not in cats[str(categories[0].id)] and "data-indeterminate" in cats[str(categories[0].id)]
    assert all("checked" not in cats[str(c.id)] for c in categories[1:])
    grps = dict(re.findall(r'name="groups" value="(\d+)"([^>]*)>', tree))
    assert "checked" in grps[str(a1)] and "checked" not in grps[str(groups[categories[0].id][1])]
    sibling = tree.split('value="%d"' % groups[categories[0].id][1])[1].split("</details>")[0]
    assert ' checked' not in "".join(re.findall(r'name="questions"[^>]*>', sibling))
    # Submitting the ticked boxes changes nothing: implied parents/questions are dropped.
    checked = [(name, value) for name, value in re.findall(
        r'<input type="checkbox" name="(categories|groups|questions)" value="(\d+)"[^>]* checked', tree)]
    again = _page(client, project, [("lens", "roles")] + checked)
    assert _status_count(again) == _status_count(text) == 1
    assert _chips(again) == _chips(text)

def test_single_group_heatmap_has_no_duplicate_row_button_or_scale_chip(app, db, new_client, login):
    """D16: "Show all rows (14)" beside "Show 14 question rows", and a stray "Scale 0–4" chip."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    authors = re.findall(r'name="authors" value="([^"]+)"', _page(client, project, [("lens", "heatmap")]))
    stage = project.stages[0].id
    text = None
    for author in authors:
        for stage_obj in project.stages:
            candidate = _page(client, project, [("lens", "heatmap"), ("au", _html.unescape(author)),
                                                ("q", stage_obj.id)])
            if candidate.count('class="dyn-event-questionnaire"') == 1:
                text = candidate
                break
        if text:
            break
    assert text is not None and stage
    assert 'class="dyn-event-actions"' not in text
    figure = text.split('class="card dyn-chart-card"')[1].split("</figure>")[0]
    assert 'class="badge neutral"' not in figure.split('class="chart-head"')[1].split("</div>")[0]
    # Several row groups keep the "Show all rows" shortcut.
    broad = _page(client, project, [("lens", "heatmap")])
    assert broad.count('class="dyn-event-questionnaire"') > 1 and 'class="dyn-event-actions"' in broad


def test_chart_types_have_no_show_button_and_entry_reason_is_overview(app, db, new_client, login):
    """D22 (no "Show" button on the chart types) and D23 (entry status hint was the Compare-roles one).
    The chart-type Apply button is a no-script fallback now; test_r10_trends covers it."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    text = _page(client, project, [("lens", "roles"), ("grp", groups[categories[0].id][0])])
    types = text.split('class="dyn-card-types"')[1].split("</nav>")[0]
    assert ">Show</button>" not in types
    entry = _page(client, project, {})
    why = re.search(r'class="trends9-lens-note"> — ([^<]+)<', entry).group(1)
    assert why.startswith("overview starts broad")


def test_reader_heatmap_main_row_is_filling_status(app, db, new_client, login):
    """D1: the collapsed reader row packed value tiles ("63%68%…"); it shows ✓ / × / not expected."""
    app.state.clock = lambda: CLOCK
    result = seed_demo.create_demo(app)
    client = new_client()
    assert login(client, seed_demo.READER, name="Reader Demo").status_code == 303
    client.cookies.set("lang", "en")
    text = client.get("/reader/charts", params={"project": result["project_id"]}).text
    heat = text.split('id="reader-heatmap"')[1].split("</section>")[0]
    main = heat.split('class="dyn-event-subrow aggregate"')[1].split("</tr>")[0]
    assert "done-state" in main
    assert not re.search(r'class="dyn-event-tile b[1-5]"', main)
    assert 'class="dyn-heat-key"' in heat
    assert "Showing all rows (1)" not in heat and heat.count("trends9-reader-heat-actions") <= 1
    # D35: the default landing does not announce "Previewing saved analysis".
    assert "Previewing saved analysis" not in text


def test_saved_menu_and_phone_header_labels(app, db, new_client, login):
    """D42 bordered ⋯ menu; D44 short header labels for phones (full text stays the accessible name)."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    D.save_view(db, project.id, ADMIN, "Mine", {"lens": "roles", **D.DynamicsQuery().params()})
    db.commit()
    manage = client.get(f"/admin/projects/{project.id}/charts", params={"manage": "1"}).text
    assert 'class="btn secondary sm trends9-more-btn"' in manage
    text = _page(client, project, [("lens", "roles")])
    head = text.split('class="trends9-actions"')[1].split('class="trends9-lenses')[0]
    assert head.count('class="trends9-short"') == 3 and 'aria-label="Export CSV"' in head
    assert re.search(r"@media\(max-width:720px\)\{[^}]*\.trends9-actions \.trends9-long\{display:none\}", DYN_CSS)


def test_mobile_full_chart_fits_with_its_axis_and_latest_week(app, db, new_client, login):
    """D9/N5: on 390 the full chart scrolled sideways without its y-axis; it now fits like d21."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    pw, browser, page = _browser(client, 390)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=roles&grp={groups[categories[0].id][0]}")
        page.wait_for_timeout(200)
        state = page.evaluate("""() => { const plots = [...document.querySelectorAll('.dyn-chart-card .dyn-plot-scroll')]
                .filter(b => b.getBoundingClientRect().width > 0);
            const b = plots[0], svg = b.querySelector('svg'), texts = [...svg.querySelectorAll('text.dyn-axis')];
            return [plots.length, b.scrollWidth <= b.clientWidth + 1, svg.getBoundingClientRect().width <= 360,
                    texts.some(t => t.textContent.trim() === '100%'), texts.some(t => /Dec/.test(t.textContent))]; }""")
        assert state == [1, True, True, True, True]
        assert page.evaluate(CLIPPED_JS) == []
        tops = page.evaluate("[...document.querySelectorAll('.trends9-actions > .btn, .trends9-actions summary')].map(e => Math.round(e.getBoundingClientRect().top))")
        assert len(set(tops)) == 1  # one row of header buttons
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


def test_phone_weekday_letters_stay_inside_their_tile_columns():
    """D1 (390): weekday labels ran together ("MOTUEWE…"); each label clips to its own column."""
    phone = DYN_CSS.split("@media(max-width:720px){.dyn-event-weekdays i{")[1].split("}")[0]
    assert "overflow:hidden" in phone and "white-space:nowrap" in phone and "text-overflow:clip" in phone


def test_trends_dates_use_the_shared_short_date_family(app, db, new_client, login):
    """D30: KPI tiles showed "09.11.2026–03.12.2026" and "30.11"; reader scope the same."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    text = _page(client, project, [("lens", "roles"), ("grp", groups[categories[0].id][0])])
    kpis = text.split('class="dyn-kpis"')[1].split("</ul>")[0]
    assert not re.search(r"\d{2}\.\d{2}\.\d{4}", kpis)
    # A window ending today reads "9 Nov – today" (the axis marks that week TODAY).
    assert re.search(r"\d{1,2} [A-Z][a-z]{2} – today", kpis)
    assert re.search(r"week of \d{1,2} [A-Z][a-z]{2}", kpis)
    reader_client = new_client()
    assert login(reader_client, seed_demo.READER, name="Reader Demo").status_code == 303
    reader_client.cookies.set("lang", "en")
    page = reader_client.get("/reader/charts", params={"project": project.id}).text
    scope = page.split('class="card trends9-reader-scope"')[1].split("</h2>")[0]
    assert not re.search(r"\d{2}\.\d{2}\.\d{4}", scope)
    assert re.search(r"\d{1,2} [A-Z][a-z]{2}.*\d{4}", scope)


# ---------------------------------------------------------------- QA11 round 3

def _reader_page(app, db, new_client, login):
    app.state.clock = lambda: CLOCK
    result = seed_demo.create_demo(app)
    client = new_client()
    assert login(client, seed_demo.READER, name="Reader Demo").status_code == 303
    client.cookies.set("lang", "en")
    return client, result["project_id"]


def test_reader_included_roles_and_missing_count_match_the_scope(app, db, new_client, login):
    """N4: "What is included" listed fewer roles than the chips, and counted one missed lesson
    once per question sub-row."""
    from app.routes_trends9 import _missed_submissions
    missed = {"state": "missed"}
    rows = [{"respondent_id": 1, "stage_id": 2, "row_kind": "aggregate", "cells": {"w1": [missed]}},
            *({"respondent_id": 1, "stage_id": 2, "row_kind": "question", "cells": {"w1": [missed]}}
              for _ in range(14))]
    assert _missed_submissions(rows) == 1
    client, project_id = _reader_page(app, db, new_client, login)
    text = client.get("/reader/charts", params={"project": project_id}).text
    chips = re.findall(r'class="trends9-chip"[^>]*><span>([^<]+)', text.split("trends9-reader-chips")[1])
    roles = text.split('class="card trends9-reader-included"')[1].split("</div>")[1]
    assert chips and all(chip in roles for chip in chips)


def test_reader_signal_meta_is_one_short_line(app, db, new_client, login):
    """N8: four technical facts under every signal; the mockup has one short line."""
    client, project_id = _reader_page(app, db, new_client, login)
    text = client.get("/reader/charts", params={"project": project_id}).text
    metas = re.findall(r'<p class="trends9-signal-meta">([^<]*)</p>', text)
    assert metas and all(re.fullmatch(r".+ · \d+ answers? this period", meta) for meta in metas)
    # The technical facts stay available inside "Open details".
    assert text.count('class="trends9-signal-tech"') == len(metas)


def test_single_respondent_heatmap_is_named_and_has_no_full_period_line(app, db, new_client, login):
    """N9: generic "Filling events" title for one chosen person; meaningless "All questionnaires
    active for the whole period" line."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    base = _page(client, project, [("lens", "heatmap")])
    author = _html.unescape(re.findall(r'name="authors" value="([^"]+)"', base)[0])
    text = _page(client, project, [("lens", "heatmap"), ("au", author)])
    title = re.search(r'<figure class="card dyn-chart-card"[^>]*>\s*<div class="chart-head"><div><h2>([^<]+)', text).group(1)
    assert title.endswith(" · filling heatmap") and " · " in title and "Mathematics" not in title
    assert "active for the whole period" not in text and "active for the whole period" not in base


def test_breadcrumb_current_item_and_reader_chip_sizes_are_shared(app, db, new_client, login):
    """C1 current breadcrumb item 600; C3 reader chips use the admin chip size and the
    "Change filters" action is a chip, not a full button."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    text = _page(client, project, [("lens", "roles")])
    assert '<strong aria-current="page">Trends</strong></nav>' in text
    assert ".trends9-head .crumbs strong{color:var(--text-2);font-weight:600}" in DYN_CSS
    reader_rule = DYN_CSS.split(".trends9-reader-chips .trends9-chip{")[1].split("}")[0]
    assert "font-size" not in reader_rule and "padding" not in reader_rule
    reader = new_client()
    assert login(reader, seed_demo.READER, name="Reader Demo").status_code == 303
    reader.cookies.set("lang", "en")
    page = reader.get("/reader/charts", params={"project": project.id}).text
    assert 'class="trends9-chip trends9-chip-action"' in page
    # d20: compact titles reserve two lines so plots in a row line up.
    assert ".dyn-chart-compact .chart-head h2{min-height:2.6em" in DYN_CSS


# ---------------------------------------------------------------- Round 4

def test_explorer_selection_panel_names_the_selection_and_refines_without_js(app, db, new_client, login):
    """Decision 4 (dyn-19/21): the Over-time result explains the selection; "Refine selection"
    reopens the question tree with plain links."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    a1, a2 = groups[categories[0].id][:2]
    params = [("lens", "time"), ("grp", a1), ("grp", a2), ("cat", categories[1].id)]
    text = _page(client, project, params)
    # R10 (sheets 20–25): the panel keeps its class and gains the r10 layout classes.
    panel = text.split('class="card trends9-selection')[1].split("</section>")[0]
    assert "Explorer selection" in panel and "2 groups, 1 category" in panel
    assert "A.1 · Attention and concentration" in panel and "B · " in panel
    refine = _html.unescape(re.search(r'href="([^"]+)" data-refine-selection', panel).group(1))
    assert "picker=1" in refine and "#dyn-panel" in refine
    reopened = client.get(refine.split("#")[0]).text
    assert '<details class="trends9-picker" name="popup" open data-picker>' in reopened
    assert _status_count(reopened) == 3
    cancel = _html.unescape(re.search(r'class="btn text sm trends9-tree-close" href="([^"]+)"', reopened).group(1))
    assert "picker" not in cancel
    # Other lenses and an unrefined Over time have no panel; the picker stays closed.
    assert "trends9-selection" not in _page(client, project, [("lens", "roles"), ("grp", a1)])
    assert '<details class="trends9-picker" name="popup" data-picker>' in text


def test_dose_direction_chart_gives_each_unit_its_own_axis(app, db, new_client, login):
    """Decision 4 (dyn-16): the direction-only dose chart had no y-axis; now mg left, % right."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    text = _page(client, project, [("lens", "dose")])
    svg = text.split('id="dyn-dose-wellbeing"')[1].split("</svg>")[0]
    left = re.findall(r'class="dyn-axis dyn-axis-series c\d+"[^>]*text-anchor="end">([^<]+)<', svg)
    right = re.findall(r'class="dyn-axis dyn-axis-series c\d+"[^>]*text-anchor="start">([^<]+)<', svg)
    assert right == ["0%", "25%", "50%", "75%", "100%"]
    assert left and all(label.endswith(" mg") for label in left)
    values = [float(label.split()[0].replace(",", ".")) for label in left]
    assert values == sorted(values) or values == sorted(values, reverse=True)
    axis = D._dose_dual_axis(10.0, 20.0, True, "mg", "en")
    assert [tick["left"] for tick in axis["ticks"]] == ["20 mg", "17.5 mg", "15 mg", "12.5 mg", "10 mg"]


def test_phone_lenses_all_visible_and_heatmap_has_room(app, db, new_client, login):
    """F2: the last visible lens tab was cut; F1: heatmap headers touched the Today border and
    the phone table was squeezed."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    pw, browser, page = _browser(client, 390)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=heatmap")
        page.wait_for_timeout(200)
        lenses = page.evaluate("""() => [...document.querySelectorAll('.trends9-lens')].map(a => {
            const r = a.getBoundingClientRect(); return [r.left >= 0, r.right <= document.documentElement.clientWidth,
            a.scrollWidth <= a.clientWidth + 1]; })""")
        assert len(lenses) == 5 and all(all(item) for item in lenses)
        heat = page.evaluate("""() => { const box = document.querySelector('.dyn-event-fit, .dyn-event-scroll');
            const today = document.querySelector('.dyn-event-table thead th.today');
            const cs = getComputedStyle(today);
            return [box.scrollWidth > box.clientWidth, Math.round(box.scrollLeft + box.clientWidth) >= box.scrollWidth - 1,
                    parseFloat(cs.paddingLeft) >= 10,
                    document.querySelector('.dyn-event-table thead th:first-child').getBoundingClientRect().width >= 120]; }""")
        assert heat == [True, True, True, True]
        assert page.evaluate(CLIPPED_JS) == []
    finally:
        try:
            browser.close()
        finally:
            pw.stop()
    pw, browser, page = _browser(client, 1280)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=heatmap")
        page.wait_for_timeout(150)
        first = page.evaluate("""() => { const th = document.querySelector('.dyn-event-table thead th:first-child');
            return [th.getBoundingClientRect().height, parseFloat(getComputedStyle(th).lineHeight) || 16,
                    parseFloat(getComputedStyle(document.querySelector('.dyn-event-table thead th.today')).paddingLeft)]; }""")
        assert first[2] >= 12
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


def test_dose_axes_wear_their_series_colours(app, db, new_client, login):
    client, project, _c, _g = _setup(app, db, new_client, login)
    text = _page(client, project, [("lens", "dose")])
    card = text.split('id="dyn-dose-wellbeing"')[1].split("</figure>")[0]
    series = re.findall(r'<line class="dyn-line c(\d+) ', card)
    axes = re.findall(r'class="dyn-axis dyn-axis-series c(\d+)"[^>]*text-anchor="(end|start)"', card)
    left = {c for c, side in axes if side == "end"}
    right = {c for c, side in axes if side == "start"}
    assert len(left) == 1 and len(right) == 1 and left != right
    assert left | right <= set(series)


def test_trends_section_titles_use_the_shared_token(app, db, new_client, login):
    """Decision 10 / G8: one section-title size across pages."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    assert '<h2 id="trends9-entry-title" class="section-title">' in _page(client, project, {})
    a1, a2 = groups[categories[0].id][:2]
    assert 'class="section-title">Explorer selection' in _page(
        client, project, [("lens", "time"), ("grp", a1), ("grp", a2)])
    assert "h2.section-title{font-size:var(--fs-section)" in DYN_CSS.replace(",.trends9-manage .section-head9 h2", "").replace(
        ".trends9-entry-intro h2.section-title,.trends9-selection h2.section-title,.trends9-reader-included ", "")


COMPACT_FIT_JS = """() => {
  const bad = [], cards = [...document.querySelectorAll('.dyn-chart-compact')]
      .filter(c => c.getBoundingClientRect().height > 0);
  cards.forEach((card, i) => {
    const box = card.getBoundingClientRect();
    card.querySelectorAll('select, button, .btn, svg, h2, .dyn-series-chip').forEach(el => {
      const r = el.getBoundingClientRect();
      if (r.width && (r.left < box.left - 0.5 || r.right > box.right + 0.5)) bad.push([i, el.tagName, el.textContent.trim().slice(0, 20)]);
    });
    card.querySelectorAll('svg text').forEach(t => {
      const s = t.ownerSVGElement.getBoundingClientRect(), r = t.getBoundingClientRect();
      if (r.right > s.right + 0.5 || r.left < s.left - 0.5) bad.push([i, 'text', t.textContent]);
    });
    cards.slice(i + 1).forEach((other, j) => {
      const o = other.getBoundingClientRect();
      if (box.left < o.right - 1 && o.left < box.right - 1 && box.top < o.bottom - 1 && o.top < box.bottom - 1)
        bad.push([i, 'overlaps', i + j + 1]);
    });
  });
  return [cards.length, bad];
}"""


@pytest.mark.parametrize("width", [1280, 390])
def test_compact_chart_cards_keep_controls_and_labels_inside(app, db, new_client, login, width):
    """Demo data (long titles, 30 charts): the chart-type select/Apply and the last axis label
    overflowed the third-width cards, which then overlapped their neighbours."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    pw, browser, page = _browser(client, width)
    try:
        for url in (f"/admin/projects/{project.id}/charts?lens=roles",
                    f"/admin/projects/{project.id}/charts?lens=roles&chart_page=2"):
            page.goto("http://app.local" + url)
            page.wait_for_timeout(200)
            count, bad = page.evaluate(COMPACT_FIT_JS)
            assert count >= 3 and bad == []
            assert page.evaluate("document.documentElement.scrollWidth") <= width
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


# ---------------------------------------------------------------- Demo-data QA (DEFECTS3 T1–T9)

def test_reader_status_counts_signals_and_offers_the_rest(app, db, new_client, login):
    """T1: "Showing 30 charts" above three signal cards with no way to the rest."""
    client, project_id = _reader_page(app, db, new_client, login)
    text = client.get("/reader/charts", params={"project": project_id}).text
    scope = text.split('class="card trends9-reader-scope"')[1].split("</span>")[0]
    m = re.search(r"Showing 3 of (\d+) signals", scope)
    assert m and "charts" not in scope
    total = int(m.group(1))
    more = _html.unescape(re.search(r'class="trends9-signals-more"><a class="btn secondary" href="([^"]+)">Show all (\d+) signals', text).group(1))
    full = client.get(more.split("#")[0]).text
    assert full.count('class="card trends9-signal ') == total
    assert f"Showing {total} signals" in full and "Show the 3 main signals" in full


def test_trends_ignore_unfinished_draft_questionnaires(app, db, new_client, login):
    """T2: draft ("Untitled") questionnaires were listed in the reader's "What is included"."""
    from app.db import Stage
    client, project_id = _reader_page(app, db, new_client, login)
    project = db.get(Campaign, project_id)
    draft = Stage(campaign_id=project.id, position=9, name={"en": "Untitled questionnaire"},
                  setup_state="draft")
    db.add(draft)
    db.commit()
    text = client.get("/reader/charts", params={"project": project_id}).text
    included = text.split('class="card trends9-reader-included"')[1].split("</section>")[0]
    assert "Untitled questionnaire" not in included
    assert "Daily parent questionnaire" in included  # answered questionnaires stay
    assert [s.id for s in D.live_stages(project)] and draft.id not in [s.id for s in D.live_stages(project)]


def test_normalised_role_chart_keeps_the_percent_axis_with_unanswered_rows(app, db, new_client, login):
    """T3: a non-numeric first row kept the raw 0–4 axis while points were 0–100 (empty chart)."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    response = client.get(f"/admin/projects/{project.id}/charts", params={"lens": "roles"})
    checked = 0
    for chart in response.context["dyn"]["charts"]:
        if chart.get("value_mode") == "normalised" and chart.get("question_kind") == "scale":
            values = [p["value"] for s in chart["series"] for p in s["points"]]
            assert (chart["y_min"], chart["y_max"]) == (0.0, 100.0)
            assert values and all(chart["y_min"] <= v <= chart["y_max"] for v in values)
            checked += 1
    assert checked, "no normalised scale chart on the roles lens: nothing was checked"


def test_reader_heatmap_has_no_weekday_columns_label_and_one_header(app, db, new_client, login):
    """T4 (stale "Fixed weekday columns") and T5 (header repeated for every block, TODAY over
    Monday, events not in their day column, "Missed expected")."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    text = _page(client, project, [("lens", "heatmap")])
    assert text.count("<thead>") == 1 and 'class="dyn-event-table dyn-event-head"' in text
    today_th = text.split('class="dyn-event-table dyn-event-head"')[1].split("</thead>")[0]
    today_cell = re.search(r'<th class="today[^"]*">(.*?)</th>', today_th).group(1)
    assert re.search(r'<i title="[^"]+" class="is-today">.*?<b>Today</b></i>', today_cell)
    assert today_cell.index('class="is-today"') > today_cell.index("<i ")
    assert re.search(r'class="dyn-tile-cell col-\d"', text) and 'style="' not in text.split("dyn-event-head")[1].split("dyn-heat-key")[0]
    key = text.split('class="dyn-heat-key"')[1].split("</ul>")[0]
    assert "</span>Missed</li>" in key
    reader = new_client()
    assert login(reader, seed_demo.READER, name="Reader Demo").status_code == 303
    reader.cookies.set("lang", "en")
    page = reader.get("/reader/charts", params={"project": project.id}).text
    assert "Fixed weekday columns" not in page


def test_role_kpis_follow_the_value_mode_and_the_last_period(app, db, new_client, login):
    """T7: raw "Average · now 3.2" under Normalised (%); change against a far window; arrows
    from first to last point."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    response = client.get(f"/admin/projects/{project.id}/charts",
                          params=[("lens", "roles"), ("grp", groups[categories[0].id][0])])
    chart = response.context["dyn"]["charts"][0]
    assert chart["value_mode"] == "normalised"
    assert chart["kpi"][0]["value"].endswith(" %") and float(chart["kpi"][0]["value"][:-2]) > 5
    assert chart["kpi"][1]["caption"].startswith("vs week of ")
    assert chart["kpi"][2]["caption"].endswith("– today")
    for series in chart["series"]:
        points = series["points"]
        if len(points) >= 2:
            delta = points[-1]["value"] - points[-2]["value"]
            assert series["delta_sign"] == (1 if delta > 0 else -1 if delta < 0 else 0)


def test_reader_number_signal_is_honest(app, db, new_client, login):
    """T8: mg drawn as % bars, "All 3 roles" for a parent-only question, "Steady" while it moved."""
    client, project_id = _reader_page(app, db, new_client, login)
    text = client.get("/reader/charts", params={"project": project_id, "signals": "all"}).text
    cards = [card for card in text.split('<article class="card trends9-signal ')[1:]
             if re.search(r'class="trends9-signal-value">[^<]* mg<', card)]
    assert cards
    for card in cards:
        meta = re.search(r'<p class="trends9-signal-meta">([^<]+)', card).group(1)
        assert not meta.startswith("All 3 roles")
        heights = [float(h) for h in re.findall(r'width="48" height="([^"]+)"', card)]
        assert heights and max(heights) == 100
        state = re.search(r'^state-(\w+)', card).group(1)
        value = re.search(r'class="trends9-signal-value">([^<]+)<', card).group(1)
        numbers = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", value)]
        if state == "steady":
            assert len(numbers) == 1
        else:
            assert state in ("changed", "improving", "watch")

def test_saved_rows_use_plain_wording_and_pager_is_secondary(app, db, new_client, login):
    """T9: "Lens: Overview; visible refinements … 0 refinements"; primary "Show the next 12"."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    D.save_view(db, project.id, ADMIN, "Plain", {"lens": "overview", **D.DynamicsQuery(period="all").params()})
    db.commit()
    manage = client.get(f"/admin/projects/{project.id}/charts", params={"manage": "1"}).text
    assert "Overview · all dates · no refinements" in manage and "Lens:" not in manage
    roles = _page(client, project, [("lens", "roles")])
    pager = roles.split('id="chart-more"')[1].split("</nav>")[0]
    assert 'class="btn secondary trends9-next"' in pager and "btn primary" not in pager
    assert ".dyn-chart-compact .dyn-axis,.dyn-plot-narrow .dyn-axis{font-size:13px}" in DYN_CSS


# ---------------------------------------------------------------- demo leftovers

def test_reader_breadcrumb_starts_with_the_project_and_neutral_changed_signal(app, db, new_client, login):
    """G11: readers can't open the Projects list, so their crumbs start with the project name;
    a number signal without direction is neutral, not green; the signal pager is centred."""
    client, project_id = _reader_page(app, db, new_client, login)
    text = client.get("/reader/charts", params={"project": project_id}).text
    crumbs = text.split('<nav class="crumbs">')[1].split("</nav>")[0]
    assert crumbs.startswith(f'<a href="/projects?project={project_id}">') and ">Project<" not in crumbs
    assert ".trends9-signal.state-changed .trends9-signal-value{color:var(--text)}" in DYN_CSS
    assert ".trends9-signals-more{display:flex;justify-content:center;margin:16px 0 0}" in DYN_CSS


def test_dose_series_keeps_one_colour_across_pages(app, db, new_client, login):
    """"Dose actually taken" had one colour in Compare roles and another in the Dose lens."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    roles = client.get(f"/admin/projects/{project.id}/charts", params={"lens": "roles"}).context["dyn"]
    number = next(chart for chart in roles["charts"] if chart.get("number_chart"))
    dose = client.get(f"/admin/projects/{project.id}/charts", params={"lens": "dose"}).context["dyn"]["charts"][0]
    dose_series = dose["series"][0]
    assert dose_series["key"].startswith("q:")
    same = next(series for series in number["series"] if series["key"] == dose_series["key"])
    assert same["colour"] == dose_series["colour"]
    assert dose["series"][1]["colour"] != dose_series["colour"]


def test_phone_heatmap_opens_on_a_whole_week(app, db, new_client, login):
    """The 390 heatmap opened mid-week: the leftmost visible tile was cut."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    pw, browser, page = _browser(client, 390)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=heatmap")
        page.wait_for_timeout(250)
        state = page.evaluate("""() => { const box = document.querySelector('.dyn-event-fit, .dyn-event-scroll');
            const head = box.querySelector('.dyn-event-head'), name = head.querySelector('thead th:first-child');
            const starts = [...head.querySelectorAll('thead th')].slice(1).map(th => th.offsetLeft - name.offsetWidth);
            const week = head.querySelector('thead th.today');
            return [starts.some(edge => Math.abs(edge - box.scrollLeft) <= 1) || box.scrollLeft === 0,
                    week.offsetLeft - box.scrollLeft >= name.offsetWidth - 1,
                    week.offsetLeft + week.offsetWidth - box.scrollLeft <= box.clientWidth + 1]; }""")
        assert state == [True, True, True]
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


def test_reader_signal_roles_name_the_roles_behind_each_signal(app, db, new_client, login):
    """A by-role signal with answers from all three roles reads "All 3 roles"; a parent-only
    number signal reads "Parent" (the roles of that signal, not the page scope)."""
    client, project_id = _reader_page(app, db, new_client, login)
    response = client.get("/reader/charts", params={"project": project_id})
    signals = response.context["reader_summary"]["signals"]
    by_role = [s for s in signals if s["chart_roles"] == {"teacher", "parent", "student"}]
    assert by_role and all(s["roles_short"] == "All 3 roles" for s in by_role)
    number = [s for s in signals if s["number"]]
    assert number and all(s["roles_short"] == "Parent" for s in number)
    for signal in signals:
        assert re.search(re.escape(signal["roles_short"]) + r" · \d+ answers? this period", response.text)


# ---------------------------------------------------------------- chart settings in place + session

def _chart_form(html: str, anchor: str, marker: str) -> tuple[str, list[tuple[str, str]]]:
    """(action, fields) of the per-chart form for ``anchor`` whose markup contains ``marker``."""
    for form in re.findall(r'<form[^>]*data-chart-form[^>]*>.*?</form>', html, re.S):
        if f'action="#{anchor}"' in form and marker in form:
            action = re.search(r'action="([^"]*)"', form).group(1)
            fields = [(_html.unescape(n), _html.unescape(v)) for n, v in
                      re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form)]
            return action, fields
    raise AssertionError(f"no chart form for {anchor} with {marker}")


def test_chart_setting_keeps_the_opened_chart_page_and_anchor_without_js(app, db, new_client, login):
    """Apply on an opened chart (or a grid page) used to drop `open`/`chart_page` and land on the
    Trends start."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    base = f"/admin/projects/{project.id}/charts"
    page2 = client.get(base, params={"lens": "roles", "chart_page": "2"})
    chart = page2.context["dyn"]["charts"][0]
    anchor = f"chart-{chart['question_id']}" if chart.get("question_id") else chart["id"]
    action, fields = _chart_form(page2.text, anchor, "<select")
    assert action == f"#{anchor}" and ("chart_page", "2") in fields and ("lens", "roles") in fields
    opened_url = _html.unescape(re.search(r'href="([^"]+)">Open chart<', page2.text).group(1))
    opened = client.get(opened_url)
    oc = opened.context["dyn"]["charts"][0]
    oanchor = f"chart-{oc['question_id']}" if oc.get("question_id") else oc["id"]
    action, fields = _chart_form(opened.text, oanchor, 'name="value_mode"')
    names = dict(fields)
    assert names.get("open") == oc["id"] and names.get("lens") == "roles" and "value_mode" not in names
    after = client.get(base, params=fields + [("value_mode", "raw")])
    assert after.context["opened"] is not None and after.context["dyn"]["charts"][0]["id"] == oc["id"]
    assert after.context["dyn"]["charts"][0]["value_mode"] == "raw"
    assert "chart_page=2" in after.context["opened"]["back_url"]  # "Back to all" returns to page 2


def test_chart_settings_persist_for_the_session_only(app, db, new_client, login):
    """A chosen chart type stays after navigating elsewhere and back in the same session;
    a new session starts with the defaults."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    base = f"/admin/projects/{project.id}/charts"
    params = [("lens", "roles"), ("grp", groups[categories[0].id][0])]
    first = client.get(base, params=params)
    chart = first.context["dyn"]["charts"][0]
    key = (f"atype[{chart['aggregate_chart_id']}]" if chart.get("aggregate_chart_id")
           else f"type[{chart['question_id']}]")
    choice = next(link["value"] for link in chart["type_links"] if link["value"] != chart["selected_type"])
    client.get(base, params=params + [(key, choice), ("value_mode", "raw")])
    client.get(base, params={"lens": "heatmap"})  # elsewhere
    back = client.get(base, params=params).context["dyn"]["charts"][0]
    assert back["selected_type"] == choice and back["value_mode"] == "raw"
    fresh = new_client()
    assert login(fresh, ADMIN, name="Owner").status_code == 303
    fresh.cookies.set("lang", "en")
    default = fresh.get(base, params=params).context["dyn"]["charts"][0]
    assert default["selected_type"] == chart["selected_type"] and default["value_mode"] == "normalised"


def test_chart_setting_changes_in_place_without_jumping(app, db, new_client, login):
    """With JS the card is swapped in place: same scroll position, other cards untouched."""
    client, project, _c, _g = _setup(app, db, new_client, login)
    pw, browser, page = _browser(client, 1280)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=roles&chart_page=2")
        page.wait_for_timeout(200)
        page.evaluate("document.querySelectorAll('.dyn-chart-compact')[4].scrollIntoView({block: 'center'})")
        card_id = page.evaluate("document.querySelectorAll('.dyn-chart-compact')[4].id")
        y0 = page.evaluate("window.scrollY")
        top0 = page.evaluate(f"document.getElementById('{card_id}').getBoundingClientRect().top")
        select = page.locator(f"#{card_id} .dyn-compact-type select")
        options = select.locator("option").all_inner_texts()
        current = select.input_value()
        values = page.evaluate(f"[...document.querySelectorAll('#{card_id} .dyn-compact-type option')].map(o => o.value)")
        # R10 decision: the chart type applies on selection (the Apply button lives in <noscript>).
        select.select_option(next(v for v in values if v != current))
        page.wait_for_timeout(400)
        assert "chart_page=2" in page.url and "lens=roles" in page.url
        assert abs(page.evaluate(f"document.getElementById('{card_id}').getBoundingClientRect().top") - top0) <= 2
        assert page.evaluate("window.scrollY") > 0 and abs(page.evaluate("window.scrollY") - y0) < 400
        assert page.locator(f"#{card_id} .dyn-compact-type select").input_value() != current
        assert options
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


AXIS_JS = """() => {
  const out = {overlaps: [], todayMissing: 0, plots: 0, lineWidths: [], markerSizes: []};
  for (const svg of document.querySelectorAll('svg.dyn-data-plot')) {
    const box = svg.getBoundingClientRect();
    if (!box.width) continue;
    out.plots += 1;
    const labels = [...svg.querySelectorAll('text.dyn-axis:not(.dyn-sub)')]
      .filter(t => Math.abs(t.getBoundingClientRect().top - [...svg.querySelectorAll('text.dyn-axis:not(.dyn-sub)')].pop().getBoundingClientRect().top) < 2)
      .map(t => [t.textContent, t.getBoundingClientRect()]);
    labels.sort((a, b) => a[1].left - b[1].left);
    for (let i = 1; i < labels.length; i++)
      if (labels[i][1].left < labels[i - 1][1].right + 1) out.overlaps.push([labels[i - 1][0], labels[i][0]]);
    for (const l of svg.querySelectorAll('.dyn-line')) out.lineWidths.push(parseFloat(getComputedStyle(l).strokeWidth));
    // A dot is a zero-length round-capped stroke: its on-screen diameter is the non-scaling stroke width.
    for (const m of svg.querySelectorAll('.dyn-point.dot')) { const cs = getComputedStyle(m);
      out.markerSizes.push(cs.vectorEffect === 'non-scaling-stroke' ? parseFloat(cs.strokeWidth) : 99); }
    for (const l of svg.querySelectorAll('.dyn-line')) if (getComputedStyle(l).vectorEffect !== 'non-scaling-stroke') out.lineWidths.push(99);
  }
  return out;
}"""


@pytest.mark.parametrize("width", [1280, 390])
def test_long_period_axis_labels_never_overlap_and_strokes_are_screen_sized(app, db, new_client, login, width):
    """Prod v9.1: on a long weekly period "23–29 Nov", the bold today label and "7–13 Dec" printed on
    top of each other, and lines/markers grew with the chart width."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    pw, browser, page = _browser(client, width)
    try:
        for url in (f"/admin/campaigns/{project.id}/charts?lens=roles&grp={groups[categories[0].id][0]}&period=all&value_mode=raw",
                    f"/admin/campaigns/{project.id}/charts?lens=roles&period=all"):
            page.goto("http://app.local" + url)
            page.wait_for_timeout(250)
            result = page.evaluate(AXIS_JS)
            assert result["plots"] >= 1 and result["overlaps"] == []
            assert result["lineWidths"] and all(1.5 <= w <= 2.5 for w in result["lineWidths"])
            assert result["markerSizes"] and all(5 <= s <= 9.5 for s in result["markerSizes"])
        today = page.evaluate("[...document.querySelectorAll('svg.dyn-data-plot text.dyn-axis.today')].filter(t => t.getBoundingClientRect().width).length")
        assert today >= 1
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


@pytest.mark.parametrize("width", [1280, 390])
def test_chart_axis_text_stays_readable_on_screen(app, db, new_client, login, width):
    """Axis text must not balloon in wide 2-column cards nor shrink below ~10px on phones."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    pw, browser, page = _browser(client, width)
    try:
        a1, a2 = groups[categories[0].id][:2]
        for url in (f"/admin/campaigns/{project.id}/charts?lens=time&grp={a1}&grp={a2}",
                    f"/admin/campaigns/{project.id}/charts?lens=roles"):
            page.goto("http://app.local" + url)
            page.wait_for_timeout(250)
            sizes = page.evaluate("""() => [...document.querySelectorAll('svg.dyn-data-plot text.dyn-axis')]
                .filter(t => t.getBoundingClientRect().height).map(t => t.getBoundingClientRect().height)""")
            assert sizes and 9 <= min(sizes) and max(sizes) <= 17
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


def _marker_mask(page, figure: str, kind: str) -> list[list[bool]]:
    """Painted pixels in a 12×12 CSS-px box (sampled at 4×) around the most isolated visible
    ``kind`` marker of ``figure``."""
    import io
    from PIL import Image
    box = page.evaluate("""([fig, kind]) => {
        const all = [...document.querySelectorAll('#' + fig + ' svg.dyn-data-plot .dyn-point')]
          .filter(m => m.ownerSVGElement.getBoundingClientRect().width > 0)
          .map(m => { const r = m.getBoundingClientRect(); return [m, r.left + r.width / 2, r.top + r.height / 2]; });
        let best = null, far = -1;
        for (const [m, x, y] of all) {
          if (!m.classList.contains(kind)) continue;
          const d = Math.min(...all.filter(o => o[0] !== m).map(o => Math.hypot(o[1] - x, o[2] - y)), 1e9);
          if (d > far) { far = d; best = m; }
        }
        for (const [m] of all) if (m !== best) m.style.visibility = 'hidden';  // measure it alone
        best.scrollIntoView({block: 'center'});
        const r = best.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2, far]; }""",
        [figure, kind])
    png = page.screenshot(clip={"x": box[0] - 6, "y": box[1] - 6, "width": 12, "height": 12})
    page.evaluate("() => document.querySelectorAll('.dyn-point').forEach(m => m.style.visibility = '')")
    image = Image.open(io.BytesIO(png)).convert("RGB").resize((48, 48))
    return [[sum(image.getpixel((x, y))) < 600 for x in range(48)] for y in range(48)]


@pytest.mark.parametrize("width", [1280, 390])
def test_role_series_keep_their_shapes_and_dashes(app, db, new_client, login, width):
    """Regression: every role drew round dots and the Parent line lost its dash; roles must stay
    distinguishable without colour (Teacher ● solid, Parent ▲ dashed, Student ■), also in legends."""
    client, project, categories, groups = _setup(app, db, new_client, login)
    pw, browser, page = _browser(client, width, scale=4)
    try:
        for url in (f"/admin/campaigns/{project.id}/charts?lens=time&grp={groups[categories[0].id][0]}",
                    f"/admin/campaigns/{project.id}/charts?lens=roles"):
            page.goto("http://app.local" + url)
            page.wait_for_timeout(250)
            # R10: spread whiskers/bands are drawn too; hide them so each marker is measured alone.
            page.add_style_tag(content=".dyn-line,.dyn-grid,.dyn-last,.dyn-trend,.r10-whisker,.r10-band"
                                       "{display:none!important}.dyn-off{fill:none!important}")
            figure = page.evaluate("""() => { const f = [...document.querySelectorAll('figure.dyn-chart-card')]
                .find(f => f.getBoundingClientRect().height && f.querySelector('.dyn-point.tri') && f.querySelector('.dyn-point.sq'));
                return f && f.id; }""")
            assert figure, url
            sq = _marker_mask(page, figure, "sq")
            dot = _marker_mask(page, figure, "dot")
            tri = _marker_mask(page, figure, "tri")
            # Fill ratio of the painted bounding box: square ≈ 1, disc ≈ π/4, triangle ≈ 1/2.
            def fill(mask):
                cells = [(x, y) for y, row in enumerate(mask) for x, v in enumerate(row) if v]
                xs, ys = [c[0] for c in cells], [c[1] for c in cells]
                return len(cells) / ((max(xs) - min(xs) + 1) * (max(ys) - min(ys) + 1)), max(xs) - min(xs) + 1
            (fsq, wsq), (fdot, wdot), (ftri, wtri) = fill(sq), fill(dot), fill(tri)
            assert fsq > 0.93 and 0.68 < fdot < 0.88 and ftri < 0.66, (fsq, fdot, ftri)
            assert all(20 <= w <= 40 for w in (wsq, wdot, wtri))  # 5–10 CSS px on screen
            rows = [sum(row) for row in tri if sum(row)]
            assert rows[0] * 2 < rows[-1]  # triangle: narrow top, wide base
            styles = page.evaluate(f"""() => {{ const f = document.getElementById('{figure}');
                const tri = f.querySelector('.dyn-point.tri'); const cls = [...tri.classList].find(c => /^s\\d+$/.test(c));
                return [...f.querySelectorAll('.dyn-line.' + cls)].map(l => getComputedStyle(l).strokeDasharray); }}""")
            assert styles and all(style not in ("none", "") for style in styles)
            chips = page.evaluate(f"""() => [...document.querySelectorAll('#{figure} .dyn-series-chip > span')].map(s =>
                [s.parentElement.textContent.trim(), getComputedStyle(s).clipPath !== 'none' ? 'triangle'
                 : parseFloat(getComputedStyle(s).borderTopLeftRadius) < 4 ? 'square' : 'circle'])""")
            # R10 legend glyph (sheet 20): line + the role's marker drawn as a small SVG; Parent's line dashed.
            chips += page.evaluate(f"""() => [...document.querySelectorAll('#{figure} .dyn-series-chip > svg.r10-glyph')].map(g =>
                [g.parentElement.textContent.trim(), g.querySelector('path') ? 'triangle'
                 : g.querySelector('rect') ? 'square' : 'circle', g.querySelector('line[stroke-dasharray]') ? 'dashed' : 'solid'])""")
            assert {c[0]: c[1] for c in chips} == {"Teacher": "circle", "Parent": "triangle", "Student": "square"}
            assert all(c[2] == ("dashed" if c[0] == "Parent" else "solid") for c in chips if len(c) == 3)
    finally:
        try:
            browser.close()
        finally:
            pw.stop()
