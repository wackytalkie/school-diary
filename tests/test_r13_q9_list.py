"""Round 13 (tasks 4 and 7): the questionnaire list — status from launch + dates, long names stay in their column."""
from __future__ import annotations

import html
import re
from datetime import date, datetime

import pytest

from tests.helpers5 import account, campaign, entry
from tests.test_fix10_trends import _browser

T = "teach13l@school.demo.edu"
LONG = "Retrospective Teacher Questionnaire (Sept–Nov 2026)"
WEEK = (date(2026, 12, 7), date(2026, 12, 18))
LATER = (date(2026, 12, 10), date(2026, 12, 20))
PAST = (date(2026, 11, 2), date(2026, 11, 27))


@pytest.fixture
def build(app, db, admin):
    app.state.clock = lambda: datetime(2026, 12, 8, 9, 30)
    admin.cookies.set("lang", "en")
    account(db, T, "Bénédicte Vandenberghe-Lefebvre")

    def make(*specs, status="running"):
        """specs: (name, (start, end), setup_state)"""
        project, stages = campaign(db, "Projet liste", date(2026, 11, 2), [
            {"name": name, "start": dates[0], "end": dates[1], "per": "daily", "resp": [T],
             "questions": [{"key": f"r13l{index}"}]} for index, (name, dates, _setup) in enumerate(specs)],
            status=status)
        for stage, spec in zip(stages, specs):
            stage.setup_state = spec[2]
        db.commit()
        return project, stages
    return make


def _list(client, project, lang="en"):
    client.cookies.set("lang", lang)
    response = client.get(f"/admin/projects/{project.id}/questionnaires")
    assert response.status_code == 200
    return html.unescape(response.text)


def _rows(text):
    """[(id, article class, badge class, badge text)] in page order."""
    return [(int(sid), css.strip(), badge, label) for sid, css, badge, label in re.findall(
        r'<article id="dup-(\d+)" class="([^"]*)">.*?<span class="badge (\w+)">([^<]*)</span>', text, re.S)]


def _counts(text):
    return re.search(r'q10-page-head"><div><h1>[^<]*</h1><p>[^<]*?( · [^<]*)</p>', text).group(1)


def test_badges_rows_and_header_counts(build, admin):
    project, (a, b, c, d, e) = build(("A", WEEK, "ready"), ("B", WEEK, "ready"), ("C", LATER, "ready"),
                                     ("D", WEEK, "draft"), ("E", PAST, "ready"))
    text = _list(admin, project)
    assert _rows(text) == [(d.id, "is-draft", "warn", "Draft"), (a.id, "", "ok", "Active"),
                           (b.id, "", "ok", "Active"), (c.id, "", "neutral", "Scheduled · from 10 Dec"),
                           (e.id, "", "neutral", "Finished")]
    assert _counts(text) == " · 2 active · 1 scheduled · 1 draft · 1 finished"
    assert "Opens 10 Dec" not in text                              # the badge already says it


@pytest.mark.parametrize("lang, counts", [
    ("fr", " · 2 actifs · 1 programmé · 1 brouillon"),
    ("lt", " · 2 vykdomi · 1 suplanuotas · 1 juodraštis"),
])
def test_header_count_plurals(build, admin, lang, counts):
    project, _stages = build(("A", WEEK, "ready"), ("B", WEEK, "ready"), ("C", LATER, "ready"), ("D", WEEK, "draft"))
    assert _counts(_list(admin, project, lang)) == counts


def test_lithuanian_genitive_plural(build, admin):
    project, _stages = build(*[(f"Q{n}", WEEK, "ready") for n in range(10)])
    assert _counts(_list(admin, project, "lt")) == " · 10 vykdomų"


def test_answers_do_not_change_the_status(build, admin, db):
    """Old code showed a draft with an answer as "In progress"."""
    project, (draft,) = build(("Draft with an answer", WEEK, "draft"))
    entry(db, T, draft, "2026-12-07", {"r13l0": 3}, created=datetime(2026, 12, 7, 12))
    text = _list(admin, project)
    assert _rows(text) == [(draft.id, "is-draft", "warn", "Draft")]
    assert _counts(text) == " · 1 draft" and "Continue setup" in text


# Every line of text and every badge of the name cell, against its own column and the "Who answers" cell.
OVERLAP_JS = """sid => {
  const row = document.querySelector('#dup-' + sid), [name, who] = row.children, rects = cell => {
    const out = [], walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) { if (!walker.currentNode.textContent.trim()) continue;
      const range = document.createRange(); range.selectNodeContents(walker.currentNode);
      out.push(...range.getClientRects()); }
    cell.querySelectorAll('.badge').forEach(el => out.push(el.getBoundingClientRect()));
    return out.filter(r => r.width > 0); };
  const column = name.getBoundingClientRect(), mine = rects(name), next = rects(who);
  return {mine: mine.length, next: next.length, title: row.querySelector('.q10-q-title strong').textContent,
    outside: mine.filter(r => r.right > column.right + .5 || r.left < column.left - .5).length,
    crossing: mine.filter(a => next.some(b => a.left < b.right - .5 && b.left < a.right - .5 &&
                                              a.top < b.bottom - .5 && b.top < a.bottom - .5)).length}; }"""


def test_name_cell_css_lets_text_wrap():
    """Fast-lane guard only (source text, not layout): the browser test below measures the real page."""
    from tests.test_fix10_q9 import _rule
    assert _rule(".q10-q-title") and "nowrap" not in _rule(".q10-q-title")
    assert "white-space:normal" in _rule(".q10-q-title .badge")


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.parametrize("lang", ["en", "fr"])
def test_long_name_and_badge_stay_inside_their_column(build, admin, width, lang):
    project, stages = build((LONG, WEEK, "draft"), (LONG, LATER, "ready"), (LONG, WEEK, "ready"))
    admin.cookies.set("lang", lang)
    pw, browser, page = _browser(admin, width)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/questionnaires")
        for stage in stages:
            seen = page.evaluate(OVERLAP_JS, stage.id)
            assert seen["title"] == LONG and seen["mine"] >= 3 and seen["next"] >= 1      # something was measured
            assert (seen["outside"], seen["crossing"]) == (0, 0), seen
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


def test_a_draft_without_respondents_still_shows_its_schedule(app, db, admin):
    """Round 13 (owner, task 8): dates and frequency are set -> the list shows them even with nobody assigned."""
    from datetime import date as _date
    from tests.helpers5 import campaign as _campaign
    project, (stage,) = _campaign(db, "Projet 8", _date(2026, 12, 7), [
        {"start": _date(2026, 12, 8), "end": _date(2027, 3, 31), "per": "daily", "resp": [],
         "questions": [{"key": "t8_q"}]}], status="draft")
    stage.setup_state = "draft"
    db.commit()
    admin.cookies.set("lang", "en")
    text = admin.get(f"/admin/projects/{project.id}/questionnaires").text
    assert "Not set yet" not in text and "Daily" in text and "31 Mar 2027" in text
