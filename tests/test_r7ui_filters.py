"""Submitting the Dynamics form must not silently drop data that every visible option covers.

Regression (2026-12-03): unchecking "No subject" left only two subjects on the
Concentration chart, because the time-of-day options listed only Morning/Afternoon and the
form's default submit then filtered out every other time of day; ids 0 ("No subject",
"No time of day") were also discarded by the parser.
"""
import importlib.util
import re
import sys

from tests.conftest import ADMIN

SUBJECTS = ("English", "French", "History &amp; geography", "Mathematics", "Physics &amp; chemistry")


def _seed(app):
    spec = importlib.util.spec_from_file_location("seed_demo_r7ui", "scripts/seed_demo.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["seed_demo_r7ui"] = module
    spec.loader.exec_module(module)
    module.create_demo(app)


def _form_fields(page: str) -> list[tuple[str, str]]:
    start = page.find('class="dyn-form')
    form = page[start:page.find("</form>", start)]
    fields = []
    for tag in re.findall(r"<input[^>]*>", form):
        name, value, kind = (re.search(r'name="([^"]+)"', tag), re.search(r'value="([^"]*)"', tag),
                             re.search(r'type="([^"]+)"', tag))
        kind = kind.group(1) if kind else "text"
        if not name or kind == "submit" or (kind in ("checkbox", "radio") and " checked" not in tag):
            continue
        fields.append((name.group(1), value.group(1) if value else ""))
    for name, body in re.findall(r'<select[^>]*name="([^"]+)"[^>]*>(.*?)</select>', form, re.S):
        option = (re.search(r'<option value="([^"]*)"[^>]*selected', body)
                  or re.search(r'<option value="([^"]*)"', body))
        fields.append((name, option.group(1) if option else ""))
    return fields


def _concentration_subjects(page: str) -> set[str]:
    start = page.find(">Concentration<")
    return {name for name in SUBJECTS if name in page[start:start + 6000]}


def test_unchecking_no_subject_keeps_all_real_subjects(app, new_client, login):
    client = new_client()
    login(client, ADMIN, name="Owner")
    _seed(app)
    client.get("/lang/en")
    url = "/admin/campaigns/2/charts"
    page = client.get(url + "?compare=subject").text
    fields = _form_fields(page)
    assert ("subjects", "0") in fields and ("moments", "0") in fields
    assert _concentration_subjects(page) == set(SUBJECTS)
    same = client.get(url, params=fields).text
    assert _concentration_subjects(same) == set(SUBJECTS)
    without_none = [f for f in fields if f != ("subjects", "0")]
    assert _concentration_subjects(client.get(url, params=without_none).text) == set(SUBJECTS)


def test_show_keeps_the_scroll_position_on_the_chart(app, new_client, login):
    client = new_client()
    login(client, ADMIN, name="Owner")
    _seed(app)
    page = client.get("/admin/campaigns/2/charts").text
    ids = re.findall(r'<figure class="card dyn-chart-card" id="chart-(\d+)"', page)
    assert ids
    for qid in ids:
        assert f'<form method="get" action="#chart-{qid}">' in page
    assert 'id="dyn-panel"' in page and 'class="dyn-form" method="get" action="#dyn-panel"' in page


def test_tiny_change_is_shown_as_zero_without_arrow():
    from app import charts7 as D
    from types import SimpleNamespace as NS
    t = lambda key, **kw: key
    now = [NS(kind="scale", value=3.73)]
    before = [NS(kind="scale", value=3.76)]
    import unittest.mock as um
    with um.patch.object(D, "_numeric", lambda r: r.value):
        items = D._kpi(now, before, (1, 1), "en", False, t)
    assert items[1]["value"] == "0" and items[1]["tone"] == ""
