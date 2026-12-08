"""Round 13 (owner): every Save says what happened — green "Saved at HH:MM" after it, red "Not saved" when the
form comes back with errors. Saving never takes a launched questionnaire back to draft."""
from __future__ import annotations

import inspect
from datetime import date, datetime

import pytest
from fastapi.routing import APIRoute

from app.db import Stage
from tests.conftest import csrf
from tests.test_r12_weekly_admin import _page, _schedule, stage  # noqa: F401  (fixture)

SAVED = '<div class="a10-toast save-flash" role="status"><span aria-hidden="true">✓</span><div><strong>Saved at 11:30</strong>'
NOT_SAVED = '<div class="alert danger save-flash" role="alert"><div><p class="alert-title">Not saved</p>'

# Every form whose button is a Save (inventory of round 13); each must leave the green confirmation.
SAVE_ROUTES = [
    "/admin/settings/login", "/admin/settings/label", "/admin/settings/lists/{kind}", "/admin/settings/domains",
    "/admin/settings/holidays/{sid}/rename", "/admin/settings/holidays/{sid}/periods/{pid}",
    "/admin/teachers/{email}/subjects", "/admin/teachers/{account_id}/admin", "/admin/users/{account_id}",
    "/admin/projects/{cid}", "/admin/projects/{cid}/final-thanks", "/admin/projects/{cid}/stages",
    "/admin/stages/{sid}", "/admin/projects/{cid}/settings", "/admin/projects/{cid}/members/access",
    "/admin/projects/{cid}/members/{email}/subjects", "/admin/projects/{cid}/members/{email}/access",
    "/admin/projects/{cid}/absences", "/admin/projects/{cid}/absences/{aid}/edit",
    "/admin/stages/{sid}/manual", "/admin/stages/{sid}/heading", "/admin/stages/{sid}/setup/{step}",
    "/admin/stages/{sid}/launch",
    "/admin/stages/{sid}/questions", "/admin/questions/{qid}",
    "/admin/projects/{cid}/questionnaire-structure/{kind}/{item_id}",
    "/projects/{cid}/dynamics/views", "/projects/{cid}/dynamics/views/{vid}/overwrite",
    "/projects/{cid}/dynamics/views/{vid}/rename", "/absences", "/absences/{aid}",
]


@pytest.fixture(autouse=True)
def _clock(app):
    app.state.clock = lambda: datetime(2026, 12, 8, 9, 30)          # 11:30 in Vilnius


def _source(endpoint) -> str:
    source = inspect.getsource(endpoint)
    for name in ("question_create", "question_update"):            # admin9 guards delegate to routes_q9
        if f"routes_q9.{name}(" in source:
            from app import routes_q9
            source += inspect.getsource(getattr(routes_q9, name))
    return source


def test_every_save_form_leaves_the_confirmation(app):
    posts = {}

    def walk(routes):
        for route in routes:
            if isinstance(route, APIRoute):
                if "POST" in route.methods:
                    posts.setdefault(route.path, []).append(route.endpoint)
            elif getattr(route, "original_router", None) is not None:   # FastAPI keeps included routers nested
                walk(route.original_router.routes)
            elif getattr(route, "routes", None):
                walk(route.routes)
    walk(app.routes)
    for path in SAVE_ROUTES:
        assert path in posts, path
        assert any("flash.saved(request)" in _source(e) or "_saved(request" in _source(e) for e in posts[path]), path


def test_saved_once_on_the_next_page(admin, stage):
    assert _schedule(admin, stage).status_code == 303
    assert SAVED in _page(admin, stage)
    assert "save-flash" not in _page(admin, stage)                 # shown once


def test_not_saved_when_the_form_comes_back(admin, stage):
    response = _schedule(admin, stage, late_days="-1")
    assert response.status_code == 422 and NOT_SAVED in response.text
    assert "Fix what is marked below and save again." in response.text


def test_a_refused_subject_choice_is_not_reported_as_saved(admin, stage):
    from tests.test_r12_weekly_admin import PARENT
    response = admin.post(f"/admin/projects/{stage.campaign_id}/members/{PARENT}/subjects",
                          data={"csrf_token": csrf(admin), "subject_ids": "not-a-subject"}, follow_redirects=False)
    assert response.status_code == 422 and NOT_SAVED in response.text
    assert "Saved at" not in admin.get(f"/admin/projects/{stage.campaign_id}/members").text


def test_saving_keeps_a_launched_questionnaire_launched(admin, stage, db):
    stage.setup_state = "ready"
    db.commit()
    assert _schedule(admin, stage, max_reminders="3").status_code == 303
    db.expire_all()
    assert db.get(Stage, stage.id).setup_state == "ready"
    stage = db.get(Stage, stage.id)
    stage.setup_state = "draft"
    db.commit()
    assert _schedule(admin, stage).status_code == 303
    db.expire_all()
    assert db.get(Stage, stage.id).setup_state == "draft"


def test_heading_save_and_admin_absence(admin, stage, db):
    response = admin.post(f"/admin/stages/{stage.id}/heading", data={
        "csrf_token": csrf(admin), "name": "Weekly parent (renamed)", "comment": "", "back": "schedule"})
    assert response.status_code == 303
    assert SAVED in _page(admin, stage)
    response = admin.post(f"/admin/projects/{stage.campaign_id}/absences", data={
        "csrf_token": csrf(admin), "start": "2026-12-10", "end": "2026-12-10", "category": "maladie", "note": ""})
    assert response.status_code == 303
    assert SAVED in admin.get(response.headers["location"]).text


def test_french_and_lithuanian_texts(app):
    for lang, saved, not_saved in (("fr", "Enregistré à 11:30", "Non enregistré"), ("lt", "Išsaugota 11:30", "Neišsaugota")):
        t = app.state.translations.translator(lang)
        assert t("r9s.saved_at", time="11:30") == saved and t("r9s.not_saved") == not_saved


def test_browser_save_keeps_the_place_and_the_toast_floats_then_fades(admin, stage):
    """Round 13 (owner: "the page jerks on Save"): back at the same scroll position, the toast over the page."""
    import mimetypes
    import os
    from tests.conftest import forbid_in_fast_lane
    from tests.test_fix10_trends import STATIC
    forbid_in_fast_lane("A browser test")
    sync_api = pytest.importorskip("playwright.sync_api")

    def route(rt, req):
        url = req.url.split("app.local", 1)[1]
        if url.startswith("/static/"):
            path = STATIC / url[8:].split("?")[0]
            rt.fulfill(status=200, body=path.read_bytes(), content_type=mimetypes.guess_type(str(path))[0] or "text/plain")
            return
        headers = {k: v for k, v in req.headers.items() if k.lower() in ("accept", "content-type")}
        if req.method == "POST":
            response = admin.post(url, content=req.post_data_buffer or b"", headers=headers, follow_redirects=False)
        else:
            headers.pop("content-type", None)
            response = admin.get(url, headers=headers, follow_redirects=False)
        if response.status_code in (302, 303):          # the browser's own redirect, kept inside the route
            target = response.headers["location"]
            rt.fulfill(status=200, content_type="text/html",
                       body=f'<!doctype html><script>location.replace("http://app.local{target}")</script>')
            return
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
        page = browser.new_context(viewport={"width": 1280, "height": 700}).new_page()
        page.route("**/*", route)
        page.goto(f"http://app.local/admin/stages/{stage.id}?section=schedule")
        save = page.locator('#schedule-form button[type="submit"]')
        save.scroll_into_view_if_needed()
        before = page.evaluate("window.scrollY")
        assert before > 100
        with page.expect_navigation(url="**/admin/stages/*?section=schedule", wait_until="load"):
            save.click()
        page.wait_for_selector(".a10-toast.save-flash")
        page.wait_for_timeout(300)
        assert abs(page.evaluate("window.scrollY") - before) < 40            # same place, not the top
        assert page.evaluate("getComputedStyle(document.querySelector('.a10-toast.save-flash')).position") == "fixed"
        page.wait_for_timeout(4400)
        assert "is-hidden" in page.locator(".a10-toast.save-flash").get_attribute("class")
    finally:
        browser.close()
        pw.stop()
