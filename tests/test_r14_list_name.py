"""Round 14 (item 5): in the questionnaire list the name opens the same page as the row's main button."""
from __future__ import annotations

import re
from datetime import date, datetime

import pytest

from app import campaigns as C
from app.db import Setting
from app.routes_q9 import MARKER_PREFIX
from tests.helpers5 import account, campaign
from tests.test_fix10_trends import _browser

T = "teach14n@school.demo.edu"
DATES = {"start": date(2026, 12, 7), "end": date(2026, 12, 18), "per": "daily", "resp": [T]}


@pytest.fixture
def project(app, db, admin):
    app.state.clock = lambda: datetime(2026, 12, 8, 9, 30)
    admin.cookies.set("lang", "en")
    account(db, T, "Teacher Fourteen")
    project, stages = campaign(db, "Projet noms", date(2026, 12, 1), [
        {**DATES, "name": name, "questions": [{"key": f"r14n{index}"}]}
        for index, name in enumerate(("Running", "Manual draft", "Guided draft", "Archived"))])
    stages[1].setup_state = stages[2].setup_state = "draft"
    stages[2].wizard_step = 3
    db.add(Setting(key=f"{MARKER_PREFIX}{stages[2].id}", value="guided"))
    stages[3].archived_at, stages[3].archived_by = datetime(2026, 12, 7), T
    db.commit()
    project.ids = [stage.id for stage in stages]
    return project


def _links(client, project, query=""):
    """{stage id: (name href, name, main button href, main button text)}"""
    response = client.get(f"/admin/projects/{project.id}/questionnaires{query}")
    assert response.status_code == 200
    found = {}
    for sid, row in re.findall(r'<article id="dup-(\d+)".*?>(.*?)</article>', response.text, re.S):
        name = re.search(r'<div class="q10-q-title"><strong><a class="q10-q-name" href="([^"]+)">([^<]+)</a></strong>', row)
        button = re.search(r'<div class="q10-q-actions"><a class="btn \w+ sm" href="([^"]+)">([^<]+)</a>', row)
        assert name and button, row
        found[int(sid)] = (*name.groups(), *button.groups())
    return found


def test_name_opens_what_the_main_button_opens(admin, project):
    running, manual, guided, archived = project.ids
    assert _links(admin, project) == {
        running: (f"/admin/stages/{running}", "Running", f"/admin/stages/{running}", "Open"),
        manual: (f"/admin/stages/{manual}", "Manual draft", f"/admin/stages/{manual}", "Continue setup"),
        guided: (f"/admin/stages/{guided}/setup/3", "Guided draft", f"/admin/stages/{guided}/setup/3", "Continue setup")}
    assert _links(admin, project, "?tab=archived") == {
        archived: (f"/admin/stages/{archived}", "Archived", f"/admin/stages/{archived}", "Open")}


def test_read_only_project_opens_the_draft_instead_of_its_setup(admin, db, project):
    guided = project.ids[2]
    project.status = C.CANCELLED
    db.commit()
    assert _links(admin, project)[guided] == (
        f"/admin/stages/{guided}", "Guided draft", f"/admin/stages/{guided}", "Open")


STYLE_JS = """el => { const s = getComputedStyle(el), p = getComputedStyle(el.closest('article').querySelector('.q10-q-title'));
  return {plain: s.color === p.color, weight: +s.fontWeight, line: s.textDecorationLine, cursor: s.cursor,
          outline: s.outlineStyle, ring: parseFloat(s.outlineWidth)}; }"""


@pytest.mark.parametrize("width", [1280, 390])
def test_name_reads_as_text_and_shows_keyboard_focus(admin, project, width):
    pw, browser, page = _browser(admin, width)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/questionnaires")
        name = page.locator(f"#dup-{project.ids[0]} .q10-q-title a")
        rest = name.evaluate(STYLE_JS)
        name.hover()
        hover = name.evaluate(STYLE_JS)
        page.mouse.move(0, 0)
        for _ in range(60):                                  # reached with Tab, as a keyboard user does
            page.keyboard.press("Tab")
            if name.evaluate("el => el === document.activeElement"):
                break
        focus = name.evaluate(STYLE_JS)
        focused = name.evaluate("el => el === document.activeElement")
        page.keyboard.press("Enter")
        page.wait_for_url(f"**/admin/stages/{project.ids[0]}")
    finally:
        try:
            browser.close()
        finally:
            pw.stop()
    for seen in (rest, hover):
        assert seen["plain"] and seen["weight"] >= 600 and seen["line"] == "none" and seen["cursor"] == "pointer", seen
    assert rest["outline"] == "none"
    assert focused and focus["outline"] == "solid" and focus["ring"] >= 2, focus
