"""Round 13: every Save says what happened.

``saved(request)`` is called by a Save handler right before its redirect; the next page shows one green
"Saved at HH:MM" toast (base.html pops it). A POST that comes back as a form with errors (400 / 422) is
"not saved": ``main.render`` marks it and base.html shows the red banner above the marked fields.
"""
from __future__ import annotations

from fastapi import Request

from .views import to_local

SESSION_KEY = "save_flash"


def saved(request: Request) -> None:
    """Remember a successful Save for the next page (local time of the save)."""
    state = request.app.state
    at = to_local(state.ctx.now(), state.settings.tz)
    request.session[SESSION_KEY] = {"kind": "saved", "at": at.strftime("%H:%M")}


def take(request: Request) -> dict | None:
    """The pending confirmation, removed from the session once per request (a page may render templates twice)."""
    if not hasattr(request.state, "save_flash"):
        request.state.save_flash = request.session.pop(SESSION_KEY, None)
    return request.state.save_flash
