"""Owner check on prod v9.5 (2026-12-07): a card switched to "Compare two periods" / "Gap" overflowed its
grid column, and the filling heatmap squeezed tiles on long periods (values cut, question rows out of line
with the respondent's status row)."""
import pytest

from tests.test_fix10_trends import _browser
from tests.test_r10_trends import _setup
from tests.test_round9_respondents import respondent_project  # noqa: F401  (fixture)

pytestmark = pytest.mark.slow_lane


@pytest.mark.parametrize("view", ["before_after", "gap"])
def test_wide_card_view_is_a_compact_card_in_the_grid(app, db, new_client, login, view):
    """Owner 2026-12-07: in a grid of charts "Compare two periods" / "Differences between roles" first
    overflowed its column, then (v9.6) spread the full chart over the whole row. It is a card like the
    others: Chart N, the question, a small plot, no period pickers or numbers table, and "Open chart"."""
    client, project, _keys = _setup(app, db, new_client, login)
    pw, browser, page = _browser(client, 1440)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=roles")
        page.locator("select:has(option[value='before_after'])").nth(1).select_option(view)
        page.wait_for_selector(f"[data-card-type='{view}']")
        card = page.locator(f"[data-card-type='{view}']")
        assert card.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert "dyn-chart-compact" in card.get_attribute("class")
        grid = page.locator(".trends9-grid").first.bounding_box()
        assert card.bounding_box()["width"] < grid["width"] / 2
        assert card.locator(".dyn-compact-open a").count() == 1
        assert card.locator("form.r10-periods").count() == 0
        assert not card.locator("details.r10-numbers").evaluate("el => el.open")
        assert card.locator(".kicker").inner_text().upper().startswith("CHART ")
        page.goto("http://app.local" + card.locator(".dyn-compact-open a").get_attribute("href"))
        full = page.locator(f"[data-card-type='{view}']")
        assert "dyn-chart-compact" not in (full.get_attribute("class") or "")
        if view == "before_after":
            assert full.locator("form.r10-periods").count() == 1
    finally:
        browser.close()
        pw.stop()


def test_long_period_heatmap_keeps_tiles_readable_and_rows_aligned(app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    pw, browser, page = _browser(client, 1440)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=heatmap&period=all")
        detail = page.locator("details.dyn-event-detail").first
        detail.evaluate("el => el.open = true")
        tiles = page.locator(".dyn-event-tile")
        assert tiles.count() > 50
        assert page.evaluate("""() => [...document.querySelectorAll(".dyn-event-table .dyn-event-tile")]
            .filter(e => e.offsetParent).every(e => e.scrollWidth <= e.clientWidth + 1
                                                && e.getBoundingClientRect().width >= 24)""")
        status_cells = detail.evaluate("el => [...el.previousElementSibling.querySelectorAll('tbody tr')]"
                                       ".pop().querySelectorAll('td').length")
        lefts = detail.evaluate("""el => {
            const status = [...el.previousElementSibling.querySelectorAll('tbody tr')].pop();
            const row = el.querySelector('tbody tr');
            const x = tr => [...tr.children].map(c => Math.round(c.getBoundingClientRect().left));
            return [x(status), x(row)];
        }""")
        assert status_cells > 4 and lefts[0] == lefts[1]
    finally:
        browser.close()
        pw.stop()


def test_refine_selection_glides_to_the_tree_below_the_header(app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    pw, browser, page = _browser(client, 1440)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=time")
        page.evaluate("""() => { window.__scrolls = [];
            const orig = Element.prototype.scrollIntoView;
            Element.prototype.scrollIntoView = function (opts) { window.__scrolls.push(opts); return orig.call(this, opts); };
            window.scrollTo(0, document.body.scrollHeight); }""")
        page.locator("[data-refine-selection]").first.click()
        page.wait_for_timeout(1200)
        assert page.evaluate("document.querySelector('[data-picker]').open")
        assert page.evaluate("window.__scrolls.map(o => o && o.behavior)") == ["smooth"]
        header = page.evaluate("document.querySelector('header').getBoundingClientRect().bottom")
        top = page.evaluate("document.querySelector('[data-picker]').getBoundingClientRect().top")
        assert top >= header
    finally:
        browser.close()
        pw.stop()


def test_heatmap_value_legend_reads_worse_to_better(app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    page = client.get(f"/admin/projects/{project.id}/charts?lens=heatmap")
    assert page.status_code == 200
    legend = page.text.split('class="dyn-heat-legend dyn-heat-values"', 1)[1].split("</p>", 1)[0]
    # The colours are worse → better bands, not answer values: no digits that look like a 1–5 scale.
    assert "<span>Worse</span>" in legend and "<span>Better</span>" in legend
    assert '<i class="b1">1</i>' not in legend and '<i class="b1"></i>' in legend


def test_matrix_answer_buttons_are_finger_sized_on_a_phone(app, db, respondent_project):
    from tests.test_fix13_scale_labels import _respondent_label_questions
    client, _user, _project, stage = respondent_project
    _respondent_label_questions(db, stage)
    pw, browser, page = _browser(client, 390)
    try:
        page.goto(f"http://app.local/fill/{stage.id}?section=1")
        sizes = page.locator(".r10-matrix-options span").evaluate_all(
            "els => els.map(e => [e.getBoundingClientRect().width, e.getBoundingClientRect().height])")
        assert sizes and all(w >= 44 and h >= 44 for w, h in sizes), sizes
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
    finally:
        browser.close()
        pw.stop()
