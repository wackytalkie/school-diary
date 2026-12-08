"""Round 14 (owner: "the toast floats, but the screen still twitches a little"): after Save the new page is never
painted at another scroll position — every frame Chrome paints after the click shows the page where it was.
Real server (uvicorn) and real redirects; the painted frames come from Chrome's screencast."""
from __future__ import annotations

import os
import socket
import threading
import time

import pytest

from tests.test_r12_weekly_admin import stage  # noqa: F401  (fixture)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize("width, height", [(1280, 700), (390, 760)])
def test_save_never_paints_the_page_at_another_place(app, admin, stage, width, height):
    from tests.conftest import forbid_in_fast_lane
    forbid_in_fast_lane("A browser test")
    sync_api = pytest.importorskip("playwright.sync_api")
    uvicorn = pytest.importorskip("uvicorn")
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    pw = sync_api.sync_playwright().start()
    try:
        try:
            browser = pw.chromium.launch()
        except Exception as exc:  # pragma: no cover - browser not installed
            if os.environ.get("DIARY_REQUIRE_BROWSER") == "1":
                pytest.fail(f"chromium unavailable in the browser CI job: {exc}")
            pytest.skip(f"chromium unavailable: {exc}")
        context = browser.new_context(viewport={"width": width, "height": height})
        context.add_cookies([{"name": c.name, "value": c.value, "url": base} for c in admin.cookies.jar])
        page = context.new_page()
        for _attempt in range(3):                       # painting order varies: every attempt must be still
            page.goto(f"{base}/admin/stages/{stage.id}?section=schedule")
            page.locator('#schedule-form button[type="submit"]').scroll_into_view_if_needed()
            before = page.evaluate("window.scrollY")
            assert before > 100
            cdp = context.new_cdp_session(page)
            frames: list[int] = []

            def frame(event, cdp=cdp, frames=frames):
                frames.append(round(event["metadata"]["scrollOffsetY"]))
                cdp.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]})
            cdp.on("Page.screencastFrame", frame)
            cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 10})
            page.wait_for_timeout(200)
            with page.expect_navigation(wait_until="load"):
                page.evaluate("document.querySelector('#schedule-form').requestSubmit()")
            page.wait_for_selector(".a10-toast.save-flash")
            page.wait_for_timeout(500)
            cdp.send("Page.stopScreencast")
            cdp.detach()
            painted = [y for y in frames[1:]]               # frames[0]: the screencast's own starting frame
            assert painted and all(y == before for y in painted), (before, frames)
            assert page.evaluate("window.scrollY") == before
        browser.close()
    finally:
        pw.stop()
        server.should_exit = True
        thread.join(5)
