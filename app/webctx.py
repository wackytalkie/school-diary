"""Context handed to the round-5 route modules (``routes_admin5.register(app, ctx)`` /
``routes_user5.register(app, ctx)``), so they can be written in separate files without importing ``app.main``.
See docs/round5/CORE_API.md ("Wiring").
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Callable

from .config import Settings


@dataclass
class RouteContext:
    settings: Settings
    # Rendering: render(request, template_name, context: dict | None = None, status: int = 200) -> HTMLResponse.
    # Adds t, lang, languages, user, csrf_token, logout_csrf, student_label, contact_email, request.
    render: Callable[..., Any]
    translations: Any                         # app.i18n.Translations
    t_for: Callable[..., Any]                 # t_for(request) -> t(key, **fmt) in the request language
    # FastAPI dependencies (use with Depends(...)):
    get_db: Callable                          # -> sqlalchemy Session
    get_user: Callable                        # -> CurrentUser | None
    require_user: Callable                    # -> CurrentUser (anonymous → redirect "/")
    require_admin: Callable                   # -> CurrentUser with role admin (else 403 denied page)
    require_teacher: Callable                 # role teacher
    require_student: Callable                 # role student
    require_reader: Callable                  # role reader
    require_respondent: Callable              # role teacher, student or parent (R6.1)
    require_parent: Callable                  # role parent, or admin "Aussi parent" (returned with role parent)
    require_reading: Callable                 # role reader or parent (reader tabs; check the campaign grant)
    csrf_form: Callable                       # Depends(csrf_form) for plain ``def`` routes -> multi-dict form
    read_form: Callable                       # await read_form(request) in ``async def`` routes -> multi-dict
    # Exceptions handled by the app (raise them):
    Denied: type                              # Denied(reason="forbidden", status=403) → denied.html
    NotFound: type                            # → 404 "Not found"
    LoginRequired: type                       # → 303 "/"
    redirect: Callable[[str], Any]            # 303 redirect
    # Clock (tests replace app.state.clock): now() -> naive UTC datetime; today() -> Vilnius date.
    now: Callable[[], datetime]
    today: Callable[[], date]
    auth: Any                                 # baltcore_auth.Auth service
    send_mail: Callable                       # app.state.mail_sender proxy: send_mail(settings, EmailMessage)
    max_db_id: int = 2**63 - 1
    require_owner: Callable | None = None     # admin who is the owner (ADMIN_EMAILS): manages administrators
