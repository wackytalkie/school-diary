"""FastAPI application: routes per SPEC.md."""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

import re
from email.utils import formataddr

from jinja2 import ChoiceLoader, FileSystemLoader

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles


class RevalidatedStaticFiles(StaticFiles):
    """CSS/JS/fonts: the browser keeps them but asks again on every page (ETag → 304), so a new release
    is used at once instead of a stale stylesheet from the browser cache."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from baltcore_auth import Account, Auth, AuthConfig
from baltcore_auth import csrf as auth_csrf

from . import audit, flash
from . import admins, auth, join_links, mailer, ownership, qstore
from . import campaigns as camp5
from . import fill as fill5
from . import (invites5, migrate5, migrate9, migrate10, migrate13, migrate16, periods as periods5, routes_admin5, routes_admin7,
               routes_admin9, routes_q9, routes_trends9, routes_user5, routes_user9, scheduler)
from .auth import CurrentUser
from .webctx import RouteContext
from .config import Settings
from .db import Entry, NotifyRecipient, Question, make_sessionmaker, utcnow
from .i18n import COOKIE_NAME as LANG_COOKIE, LANG_CODES, LANGUAGES, Translations, normalize_lang, request_lang
from .questions import YAML_TYPES
from .security import CSP, CSRF_FIELD, SecurityHeadersMiddleware, csrf_valid, get_csrf_token
from .views import entry_view

log = logging.getLogger(__name__)

GOOGLE_CALLBACK_PATH = "/auth/callback"


class Denied(Exception):
    def __init__(self, reason: str, status: int = 403):
        self.reason = reason
        self.status = status


class LoginRequired(Exception):
    pass


class NotFound(Exception):
    pass


MAX_DB_ID = 2**63 - 1  # SQLite INTEGER limit; larger ids are simply not found

def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


# --------------------------------------------------------------------------- deps

def get_db(request: Request) -> Iterator[Session]:
    db = request.app.state.sessionmaker()
    try:
        yield db
    finally:
        db.close()


def get_user(request: Request, db: Session = Depends(get_db)) -> CurrentUser | None:
    user = auth.current_user(request, db, request.app.state.auth, request.app.state.settings)
    request.state.user = user
    if user is not None:
        get_csrf_token(request.session)  # diary forms' token (session key "csrf"; the package uses "auth_csrf")
    return user


def require_user(user: CurrentUser | None = Depends(get_user)) -> CurrentUser:
    if user is None:
        raise LoginRequired()
    return user


def require_teacher(user: CurrentUser = Depends(require_user)) -> CurrentUser:
    if user.role != "teacher":
        raise Denied(auth.FORBIDDEN)
    return user


def require_student(user: CurrentUser = Depends(require_user)) -> CurrentUser:
    if user.role != "student":
        raise Denied(auth.FORBIDDEN)
    return user


def require_reader(user: CurrentUser = Depends(require_user)) -> CurrentUser:
    if user.role != "reader":
        raise Denied(auth.FORBIDDEN)
    return user


def require_respondent(user: CurrentUser = Depends(require_user), db: Session = Depends(get_db)) -> CurrentUser:
    """Teacher, student or parent (R6.1: parents fill their own questionnaires); an administrator "Aussi parent"
    passes as a parent (``user.as_respondent()``: role ``parent``, ``is_admin`` kept)."""
    user = user.as_respondent()
    from . import access
    if user.role not in ("teacher", "student", "parent") and not any(
            m.role in access.RESPONDENT_ROLES for m in access.memberships(db, user.email)):
        raise Denied(auth.FORBIDDEN)
    return user


def require_parent(user: CurrentUser = Depends(require_user), db: Session | None = Depends(get_db)) -> CurrentUser:
    """Parent pages follow the project role, even for a project administrator."""
    user = user.as_respondent()
    from . import access
    if user.role == "parent":
        if isinstance(db, Session) and any(
                member.role == "parent" for member in access.memberships(db, user.email)):
            return replace(user, is_admin=False)
        return user
    if isinstance(db, Session) and any(
            member.role == "parent" for member in access.memberships(db, user.email)):
        return replace(user, role="parent", is_admin=False, also_parent=False)
    else:
        raise Denied(auth.FORBIDDEN)


def require_owner(user: CurrentUser = Depends(require_user)) -> CurrentUser:
    """Managing administrators (sheet 33): the owner (ADMIN_EMAILS) only."""
    if not (user.is_admin and user.is_owner):
        raise Denied(auth.FORBIDDEN)
    return user


def require_reading(user: CurrentUser = Depends(require_user), db: Session = Depends(get_db)) -> CurrentUser:
    """Reader tabs: readers and parents (a parent sees them only for campaigns granted to her — R6.3; pages check
    ``access.can_read_project`` / ``roles.read_campaign_ids``)."""
    from . import access
    if user.role not in ("reader", "parent") and not access.readable_project_ids(db, user.email):
        raise Denied(auth.FORBIDDEN)
    return user


def require_admin(request: Request, user: CurrentUser = Depends(require_user),
                  db: Session = Depends(get_db)) -> CurrentUser:
    # One central route guard: any legacy admin URL that identifies a project,
    # stage or question is restricted to that project's admins. Owner bypass is
    # inside access.can_manage_project.
    from . import access
    from .db import Question, Stage
    if not (user.is_admin or user.is_owner or access.managed_project_ids(db, user.email)):
        raise Denied(auth.FORBIDDEN)
    path = request.url.path
    if path.startswith("/admin/settings") and not user.is_owner:
        raise Denied(auth.FORBIDDEN)
    if path.startswith("/admin/teachers") and not (user.is_owner or admins.is_legacy_global_admin(db, user.email)):
        # The legacy account pages list every account of the instance: the owner and the owner-added global
        # administrators of the pre-project model only, never a project admin.
        raise Denied(auth.FORBIDDEN)
    pid = request.path_params.get("cid")
    if pid is None and request.path_params.get("sid") is not None:
        st = db.get(Stage, request.path_params["sid"])
        pid = st.campaign_id if st else None
    if pid is None and request.path_params.get("qid") is not None:
        q = db.get(Question, request.path_params["qid"])
        st = db.get(Stage, q.stage_id) if q and q.stage_id else None
        pid = st.campaign_id if st else None
    if (path.startswith("/admin/questions") and request.path_params.get("qid") is None
            and request.path_params.get("question_id") is None):
        # Legacy questionnaire endpoints (no identifier in the path) act on the legacy journal stage.
        legacy = camp5.legacy_stage(db)
        if legacy is None or not (access.can_manage_project(db, legacy.campaign_id, user.email)
                                  or admins.is_legacy_global_admin(db, user.email)):
            raise Denied(auth.FORBIDDEN)
    if pid is not None and not access.can_manage_project(db, int(pid), user.email):
        raise Denied(auth.FORBIDDEN)
    elevated = user if user.is_admin else replace(user, is_admin=True)
    request.state.user = elevated
    return elevated


async def csrf_form(request: Request) -> dict[str, list]:
    """Dependency form of :func:`read_form` for plain ``def`` routes (they run in the threadpool: routes that call
    the baltcore-auth service API or ``auth.login_page`` must not block the event loop)."""
    return await read_form(request)


async def read_form(request: Request) -> dict[str, list]:
    """Parse the POST body and enforce the CSRF token; returns the multi-dict without the token."""
    form = await request.form()
    if not csrf_valid(request.session, form.get(CSRF_FIELD)):
        raise Denied(auth.FORBIDDEN)
    return {k: form.getlist(k) for k in form.keys() if k != CSRF_FIELD}


# --------------------------------------------------------------------------- app

def app_version() -> str:
    """The release tag ("v9.3") baked into the image, or "" (local runs, malformed values)."""
    import re as _re
    value = os.environ.get("APP_VERSION", "").strip()
    return value if _re.fullmatch(r"v[0-9]{1,4}(\.[0-9]{1,4}){1,2}", value) else ""


ARCHIVE_WRITE_EXEMPT = ("/restore", "/archive", "/copy")


def archived_write_guard(request: Request) -> None:
    """Archived projects and questionnaires are read-only on every write path, except their restore actions."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    path = request.url.path
    if path.endswith(ARCHIVE_WRITE_EXEMPT):
        return
    from . import lifecycle10
    from .db import Campaign, Stage
    with request.app.state.sessionmaker() as db:
        pid = lifecycle10.project_id_for_request(db, request.path_params, request.query_params, path)
        if pid is None:
            return
        project = db.get(Campaign, pid)
        if project is not None and project.archived_at is not None:
            raise Denied("archived")
        sid = request.path_params.get("sid")
        if sid is not None and (stage := db.get(Stage, sid)) is not None and stage.archived_at is not None:
            raise Denied("archived")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    @asynccontextmanager
    async def _lifespan(app_: FastAPI):
        # Round 5 scheduler (R5.5): one loop per process (uvicorn runs a single worker).
        sched = getattr(app_.state, "scheduler", None)
        if sched is not None and settings.scheduler_enabled:
            sched.start()
        try:
            yield
        finally:
            if sched is not None:
                await sched.stop()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan,
                  dependencies=[Depends(archived_write_guard)])
    app.state.settings = settings
    app.state.sessionmaker = make_sessionmaker(settings.database_path)
    migration16 = migrate16.migrate(app.state.sessionmaker.kw["bind"])
    app.state.mail_sender = mailer.smtp_send  # tests replace this to capture messages
    # Package catalogs underneath the diary's own (diary keys win).
    # Empty branding settings mean "use the language catalog".  Build the
    # effective values per language before applying deployment overrides.
    catalog_translations = Translations(
        settings.i18n_dir,
        fallback=Auth.i18n_catalogs(LANG_CODES),
        default_lang=settings.default_language,
    )
    site_host = urlparse(settings.base_url).netloc or settings.base_url
    translation_overrides = {}
    for code in LANG_CODES:
        catalog_t = catalog_translations.translator(code)
        name = settings.site_name or catalog_t("app.title")
        copyright_text = settings.site_copyright or catalog_t("app.copyright")
        translation_overrides[code] = {
            "app.title": name,
            "auth.footer.copyright": f"© {copyright_text}",
            "m5.brand_footer": f"{name} · {site_host} · © {copyright_text}",
        }
    app.state.translations = Translations(
        settings.i18n_dir,
        fallback=Auth.i18n_catalogs(LANG_CODES),
        default_lang=settings.default_language,
        overrides=translation_overrides,
    )
    templates = Jinja2Templates(directory=settings.templates_dir)
    # Diary templates first (overrides such as auth/_brand.html), then the package templates.
    templates.env.loader = ChoiceLoader([templates.env.loader, FileSystemLoader(str(Auth.template_dir))])
    app.state.templates = templates
    templates.env.globals["save_flash"] = flash.take   # Round 13: one Save confirmation per request
    tz = settings.tz

    def current_student_label() -> str:
        with app.state.sessionmaker() as db:
            return qstore.get_setting(db, qstore.STUDENT_LABEL_KEY, settings.student_label)
    app.state.student_label = current_student_label   # background mails (e.g. parent-absence notice)

    def is_current_owner(email: str) -> bool:
        with app.state.sessionmaker() as db:
            return admins.is_owner(email, settings, db)

    def google_enabled() -> bool:
        with app.state.sessionmaker() as db:
            return auth.google_login_enabled(db)

    def send_auth_mail(msg) -> None:
        """Invitation/reset mail through the diary sender.

        Reserved recipients are silently skipped; missing SMTP still raises so
        the auth package can report an ordinary delivery failure.
        """
        recipient = str(msg.get("To") or "").strip().lower()
        reserved = mailer.reserved_recipient_error(recipient)
        if reserved:
            log.info("auth mail to %s skipped: %s", recipient, reserved)
            return
        if not settings.smtp_configured:
            log.warning("auth mail to %s not sent: %s", msg.get("To"), mailer.NOT_CONFIGURED)
            raise RuntimeError(mailer.NOT_CONFIGURED)
        # The auth package builds a correct MIME message but only knows the
        # configured default sender name.  Match every other diary mail by
        # localising that display name to the recipient account language.
        with app.state.sessionmaker() as mail_db:
            account = mail_db.scalar(select(Account).where(Account.email == recipient))
            lang = account.lang if account is not None and account.lang in LANG_CODES else settings.default_language
        display = app.state.translations.translator(lang)("app.title")
        if msg.get("From"):
            msg.replace_header("From", formataddr((display, settings.mail_from)))
        else:
            msg["From"] = formataddr((display, settings.mail_from))
        app.state.mail_sender(settings, msg)

    def on_login(db: Session, account) -> None:
        from . import member_mails
        join_links.apply_pending(app, db, account, login_only=True)
        is_new = auth.user_by_email(db, account.email) is None
        auth.upsert_user(db, account)
        member_mails.notify_first_login(app, db, account)
        if is_new and migrate5.add_to_legacy_stage(db, account.email, settings):
            db.commit()  # R5.2: a new teacher can write in the legacy "Journal de suivi" like before

    def on_verified(db: Session, account) -> None:
        from baltcore_auth.models import PURPOSE_VERIFY, Token
        from sqlalchemy import select as _select
        # The token just consumed is the one whose stored password hash became the account's (complete_verify
        # copies it as is; every sign-up gets its own salt, so no other token carries the same string).
        consumed_ids = set(db.scalars(_select(Token.id).where(
            Token.account_id == account.id, Token.purpose == PURPOSE_VERIFY, Token.used_at.is_not(None),
            Token.password_hash.is_not(None), Token.password_hash == account.password_hash)).all()) \
            if account.password_hash else set()
        join_links.apply_pending(app, db, account, verified_only=True,
                                 verified_token_ids=consumed_ids)

    def render(request: Request, name: str, context: dict[str, Any] | None = None, status: int = 200) -> HTMLResponse:
        lang = request_lang(request)
        user = getattr(request.state, "user", None)
        student_label = ""
        if user is not None:
            from . import access
            with app.state.sessionmaker() as label_db:
                if (not access.has_modern_projects(label_db) or
                        access.visible_project_ids(label_db, user.email)):
                    student_label = current_student_label()
        ctx = {
            "t": app.state.translations.translator(lang),
            "lang": lang,
            "languages": LANGUAGES,
            "user": user,
            "csrf_token": get_csrf_token(request.session) if user else None,
            # logout form posts to the package (/auth/logout) with the package's own CSRF token
            "logout_csrf": auth_csrf.get_token(request.session) if user else None,
            # R6.7: the student label is never rendered on a page reachable without login
            "student_label": student_label,
            "show_student": user is not None,
            "contact_email": settings.contact_email,
            "site_name": app.state.translations.translator(lang)("app.title"),
            "site_copyright": (settings.site_copyright or
                               app.state.translations.translator(lang)("app.copyright")),
            "site_host": site_host,
            # Round 10: release tag baked into the image (Dockerfile ARG APP_VERSION, set by release.yml).
            "app_version": app_version(),
            "allowed_domain": settings.allowed_domain,
            "request": request,
        }
        ctx.update(context or {})
        # Round 13: a form sent back with errors after a POST was not saved -> red banner (base.html).
        if request.method == "POST" and status in (400, 422):
            ctx.setdefault("save_failed", True)
        return app.state.templates.TemplateResponse(request, name, ctx, status_code=status)

    def render_auth(request: Request, name: str, context: dict, status: int = 200) -> HTMLResponse:
        """Renderer for package pages: resolves the diary user (app bar of in-app pages such as Mon compte)."""
        if not hasattr(request.state, "user"):
            with app.state.sessionmaker() as db:
                request.state.user = auth.current_user(request, db, app.state.auth, settings)
        return render(request, name, context, status)

    legacy_mail_override = invites5.mail_override_hook(app.state.sessionmaker, settings)
    auth_config = AuthConfig(
        site_name=app.state.translations.translator(settings.default_language)("app.title"),
        base_url=settings.base_url,
        secret_key=settings.secret_key,
        send_mail=send_auth_mail,
        mail_from=formataddr((settings.mail_from_name, settings.mail_from)) if settings.mail_from else "",
        render=render_auth,
        lang_of=request_lang,
        allowed_domains=(settings.allowed_domain,),
        enforce_domains=False,                              # project rules are enforced by app.access
        privileged_emails=lambda _email: False,             # no Google-only/global privileged accounts
        google_always=is_current_owner,                      # owner: password + Google, dynamic after transfer
        google_client_id=settings.google_client_id,
        google_client_secret=settings.google_client_secret,
        google_enabled=google_enabled,
        google_hosted_domain="",                            # invited accounts may use any exact project domain
        google_creates_accounts=False,                         # project invitation creates the account first
        google_callback_path=GOOGLE_CALLBACK_PATH,
        signup_enabled=False,
        base_template="base.html",
        login_path="/",
        after_login_url="/",
        after_logout_url="/",
        on_login=on_login,
        on_verified=on_verified,
        google_signup_allowed=lambda request, email: join_links.google_signup_allowed(app, request, email),
        languages=LANG_CODES,
        mail_template_dirs=(settings.templates_dir,),
        mail_translator=app.state.translations.translator,
        mail_context=lambda: {"student_label": current_student_label()},
        # R5.1: reader / student accounts get their own invitation wording (baltcore-auth v0.1.1 hook)
        mail_override=join_links.mail_override(app, legacy_mail_override),
    )
    app.state.auth = auth_service = Auth(auth_config, app.state.sessionmaker)
    audit.instrument_auth(auth_service)
    Auth.create_tables(app.state.sessionmaker.kw["bind"])
    with app.state.sessionmaker() as _db:
        qstore.seed(_db, settings.resolved_questions_path(), settings.student_label)
        startup_migrations = {"schema_r16": migration16}
        startup_migrations["auth_users"] = auth.migrate_users(_db)
        startup_migrations["r5"] = migrate5.migrate(_db, settings)
        startup_migrations["r9"] = migrate9.migrate(_db)
        startup_migrations["r10"] = migrate10.migrate(_db)
        startup_migrations["r13"] = migrate13.migrate(_db)
        _db.commit()
        _owner_account, owner_link = ownership.ensure_owner_account(
            _db, auth_service, settings)
        if owner_link:
            log.warning("Initial owner account created. Set its password with this one-time link: %s",
                        owner_link)
        auth_service.purge(_db)
        join_links.purge_pending(_db, utcnow() - auth_config.unverified_purge_after)
        _db.commit()
        # r16 w6 (review 12): the startup event never stops the app; an oversized migration report is shortened
        # by audit.record, any other failure is logged and a minimal event tried once more.
        try:
            audit.record(_db, "system.startup", actor_kind="system", object_type="application",
                         object_label=app_version() or "local", meta={"version": app_version(),
                                                                      "migrations_applied": startup_migrations})
            _db.commit()
        except Exception:  # noqa: BLE001
            log.exception("audit: startup event not recorded")
            _db.rollback()
            try:
                audit.record(_db, "system.startup", actor_kind="system", object_type="application",
                             object_label=app_version() or "local", meta={"version": app_version()})
                _db.commit()
            except Exception:  # noqa: BLE001
                log.exception("audit: shortened startup event not recorded either")
                _db.rollback()
    app.state.clock = None  # tests may set a callable returning a naive-UTC "now"

    def now() -> datetime:
        return app.state.clock() if app.state.clock is not None else utcnow()

    def today() -> date:
        return periods5.local_today(now(), tz)

    audit.install_http_audit(app)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie="session",
        max_age=settings.session_max_age,
        same_site="lax",
        https_only=settings.cookie_secure,
    )
    from .legacy_paths import LegacyProjectPathMiddleware
    app.add_middleware(LegacyProjectPathMiddleware)          # old project URLs → /admin/projects (legacy_paths.py)
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.cookie_secure)
    if Path(settings.static_dir).is_dir():
        app.mount("/static", RevalidatedStaticFiles(directory=settings.static_dir), name="static")
    # Round-9 routers precede every legacy/application router. Starlette uses
    # declaration order for equal method/path matches, so phase-2 replacements
    # override old handlers without changing their public URLs.
    app.include_router(routes_admin9.router)
    app.include_router(routes_q9.router)
    app.include_router(routes_trends9.router)
    app.include_router(routes_user9.router)
    app.include_router(join_links.router)
    from . import routes_audit16          # Round 16: Activity log (/admin/activity)
    app.include_router(routes_audit16.router)
    # Package routes; "/" (login page for anonymous visitors) stays a diary route.
    app.include_router(auth_service.make_router(login_page=False))

    def t_for(request: Request):
        return app.state.translations.translator(request_lang(request))

    # ---- exception handlers (Fix10 R4 decision 11: one Round-9 error page for 403 / 404 / 500)
    def _error_user(request: Request, load: bool):
        """The signed-in user for the error page, or None; never fails (the error page must render)."""
        user = getattr(request.state, "user", None)
        if user is not None or not load:
            return user
        try:
            with app.state.sessionmaker() as db:
                user = auth.current_user(request, db, app.state.auth, settings)
        except Exception:  # noqa: BLE001 — an error page never raises
            return None
        request.state.user = user
        return user

    def _edit_closed_context(request: Request, reason: str) -> str:
        """A closed edit window on /entries/<id>/edit gets its own wording and keeps the project in the nav."""
        import re as _re
        match = _re.fullmatch(r"/entries/(\d+)/edit", request.url.path)
        if reason != "closed" or match is None or int(match.group(1)) > MAX_DB_ID:
            return reason
        try:
            with app.state.sessionmaker() as db:
                from .db import Entry, Stage
                entry = db.get(Entry, int(match.group(1)))
                stage = db.get(Stage, entry.stage_id) if entry is not None and entry.stage_id else None
                if stage is not None:
                    request.scope.setdefault("path_params", {})["project_id"] = str(stage.campaign_id)
        except Exception:  # noqa: BLE001 — the error page must render
            pass
        return "edit_closed"

    def error_page(request: Request, status: int, reason: str = "", *, load_user: bool = True):
        user = _error_user(request, load_user)
        reason = _edit_closed_context(request, reason)
        if reason == "login_required" or user is None:
            next_url, label = "/", ("r9a.err.action_signin_again" if reason == "login_required"
                                    else "r9a.err.action_signin")
        else:
            from . import access
            manages = False
            try:
                with app.state.sessionmaker() as db:
                    manages = bool(access.managed_project_ids(db, user.email))
            except Exception:  # noqa: BLE001
                manages = False
            next_url, label = (("/admin/projects", "r9a.err.action_projects") if manages
                               else ("/", "r9a.err.action_mine"))
            if reason == "edit_closed":
                next_url, label = "/entries", "r9a.err.action_my_submissions"
        if status >= 500:
            next_url, label = "/", "r9a.err.action_home"
        if user is None:
            request.state.user = None
        response = render(request, "denied.html" if status == 403 else "error.html",
                          {"status": status, "reason": reason, "next_url": next_url,
                           "next_label_key": label}, status=status)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(Denied)
    async def _denied(request: Request, exc: Denied):
        return error_page(request, exc.status, exc.reason)

    from .access import AccessError

    @app.exception_handler(AccessError)
    async def _project_denied(request: Request, exc: AccessError):
        return error_page(request, 403, exc.code)

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        return _redirect("/")

    @app.exception_handler(NotFound)
    async def _not_found(request: Request, exc: NotFound):
        return error_page(request, 404)

    @app.exception_handler(StarletteHTTPException)
    async def _http_exc(request: Request, exc: StarletteHTTPException):
        if exc.status_code in (403, 404):
            return error_page(request, exc.status_code)
        return PlainTextResponse(str(exc.detail), status_code=exc.status_code, headers=getattr(exc, "headers", None))

    @app.exception_handler(Exception)
    async def _server_error(request: Request, exc: Exception):
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        # Do not touch the database or the session here: they may be what failed.
        request.state.user = None
        try:
            response = error_page(request, 500, load_user=False)
        except Exception:  # noqa: BLE001 — last resort without templates
            response = PlainTextResponse("Internal Server Error", status_code=500)
        # Starlette answers unhandled errors from ServerErrorMiddleware, outside SecurityHeadersMiddleware:
        # add the same headers here (same table, same HSTS rule).
        from .security import SECURITY_HEADERS
        for key, value in SECURITY_HEADERS:
            response.headers.setdefault(key.decode("latin-1"), value.decode("latin-1"))
        if settings.cookie_secure:
            response.headers.setdefault("strict-transport-security", "max-age=31536000")
        return response

    # ---- round 5: route modules of the UI agents (docs/round5/CORE_API.md "Wiring"). Registered BEFORE the
    # core routes: a round-5 route with the same method + path as a core one replaces it (first match wins).
    ctx = RouteContext(
        settings=settings, render=render, translations=app.state.translations, t_for=t_for,
        get_db=get_db, get_user=get_user, require_user=require_user, require_admin=require_admin,
        require_teacher=require_teacher, require_student=require_student, require_reader=require_reader,
        require_respondent=require_respondent, require_parent=require_parent, require_reading=require_reading,
        csrf_form=csrf_form, read_form=read_form,
        Denied=Denied, NotFound=NotFound, LoginRequired=LoginRequired, redirect=_redirect,
        now=now, today=today, auth=auth_service,
        send_mail=lambda s_, msg: mailer.send_guarded(s_, app.state.mail_sender, msg), max_db_id=MAX_DB_ID,
        require_owner=require_owner,
    )
    app.state.ctx = ctx
    # Round 7b owns the multi-project paths and selected replacements.  It is
    # registered first because Starlette resolves equal method/path routes in
    # declaration order; round-5 remains the compatibility implementation for
    # all screens not replaced by round 7b.
    routes_admin7.register(app, ctx)
    routes_admin5.register(app, ctx)
    routes_user5.register(app, ctx)

    def r7_nav_context(request: Request, user: CurrentUser) -> dict[str, Any]:
        """Request-aware shared nav, including questionnaire/question URLs.

        Built once per request: base.html and the page layouts both ask for it.
        """
        cached = getattr(request.state, "r7_nav_model", None)
        if cached is not None and cached[0] == user.email:
            return cached[1]
        model = _r7_nav_context(request, user)
        request.state.r7_nav_model = (user.email, model)
        return model

    def _r7_nav_context(request: Request, user: CurrentUser) -> dict[str, Any]:
        from . import access, nav, roles

        def identifier(name: str) -> int | None:
            raw = request.path_params.get(name)
            if raw is None and name == "project_id":
                raw = (request.query_params.get("project") or request.query_params.get("campaign")
                       or request.path_params.get("cid"))
            try:
                value = int(raw)
            except (TypeError, ValueError):
                return None
            return value if 0 < value <= MAX_DB_ID else None

        with app.state.sessionmaker() as nav_db:
            project_id = identifier("project_id")
            sid = identifier("sid")
            qid = identifier("qid")
            model = nav.nav_context(
                nav_db, account=user, role=user.answer_role, is_admin=user.is_admin,
                is_reader=bool(access.readable_project_ids(nav_db, user.email) or
                               roles.reader_campaign_ids(nav_db, user.email)),
                today=today(), tz=tz, project_id=project_id,
                sid=sid, qid=qid,
            )
            lang = request_lang(request)
            t = app.state.translations.translator(lang)
            for item in model.get("projects", []):
                item["name"] = camp5.campaign_name(item["project"], lang)
                item["role_label"] = t(f"r7b.role.{item['role']}")
                if access.can_manage_project(nav_db, item["id"], user.email):
                    item["url"] = f"/admin/projects/{item['id']}"
                elif access.can_read_project(nav_db, item["id"], user.email):
                    item["url"] = f"/reader/entries?project={item['id']}"
                else:
                    item["url"] = f"/fill?project={item['id']}"
            model["multi_project"] = any(
                not item["project"].is_legacy for item in model.get("projects", []))
            model["manages_any"] = bool(access.managed_project_ids(nav_db, user.email))
            return model

    # routes_user5 installs the first-generation helper; the complete helper
    # must be installed after every route module has registered.
    app.state.templates.env.globals["r7_nav_context"] = r7_nav_context
    from .nav import active_tab as r9_active_tab
    app.state.templates.env.globals["r9_active_tab"] = r9_active_tab
    from . import datefmt
    datefmt.install(app.state.templates.env)
    def _after_crumbs(html, banner):
        """Insert the archived-project banner right after the page's breadcrumb nav (else at the top)."""
        from markupsafe import Markup
        html, banner = str(html), str(banner)
        match = re.search(r'<nav\b[^>]*class="[^"]*crumbs[^"]*"[^>]*>.*?</nav>', html, re.S)
        header = html.find("<header")
        # A breadcrumb inside the page header (respondent pages) would put the banner inside the header: top.
        at = match.end() if match and (header < 0 or match.start() < header) else 0
        return Markup(html[:at] + banner + html[at:])
    app.state.templates.env.filters["a10_after_crumbs"] = _after_crumbs

    # ---- public
    @app.api_route("/healthz", methods=["GET", "HEAD"], response_class=PlainTextResponse)
    async def healthz():
        return "ok"

    @app.get("/privacy")
    async def privacy(request: Request, user: CurrentUser | None = Depends(get_user)):
        return render(request, "privacy.html")

    @app.get("/lang/{code}")
    async def set_lang(request: Request, code: str):
        target = "/"
        referer = request.headers.get("referer")
        if referer:
            ref = urlparse(referer)
            hosts = {request.url.netloc, urlparse(settings.base_url).netloc}
            if ref.netloc in hosts and ref.scheme in ("http", "https") and ref.path.startswith("/") \
                    and not ref.path.startswith("//") and not ref.path.startswith("/lang/"):
                target = ref.path + (f"?{ref.query}" if ref.query else "")
        resp = _redirect(target)
        if code.lower() in dict(LANGUAGES):
            resp.set_cookie(LANG_COOKIE, normalize_lang(code), max_age=365 * 24 * 3600,
                            samesite="lax", secure=settings.cookie_secure, httponly=True)
        return resp

    # ---- auth: everything else is served by the package (/auth/*)
    @app.get("/login")
    async def login():
        """Old bookmarks of the Google-only era."""
        return RedirectResponse("/auth/google", status_code=302)

    # ---- teacher: the pre-round-5 diary pages, now backed by the legacy "Journal de suivi" free stage
    # (R5.2 / assumption 16). Round-5 pages (home with stage cards, /fill/{stage_id}) live in routes_user5.
    def owned_entry(db: Session, entry_id: int, user: CurrentUser) -> Entry:
        entry = db.get(Entry, entry_id) if 0 < entry_id <= MAX_DB_ID else None
        if entry is None or entry.user_id != user.id:
            raise NotFound()
        return entry

    def editable_entry(db: Session, entry_id: int, user: CurrentUser) -> Entry:
        """Own entry whose period is still open (R5.4); closed → 403."""
        entry = owned_entry(db, entry_id, user)
        if not fill5.can_edit(db, entry, user.id, user.email, user.role, today()):
            raise Denied(auth.FORBIDDEN)
        return entry

    def legacy_sd(db: Session) -> camp5.StageDates:
        st = camp5.legacy_stage(db)
        if st is None:  # pragma: no cover - created by the startup migration
            raise NotFound()
        return camp5.stage_dates(st)

    @app.get("/entries/{entry_id}/delete")
    async def entry_delete_confirm(request: Request, entry_id: int, user: CurrentUser = Depends(require_teacher),
                                   db: Session = Depends(get_db)):
        entry = editable_entry(db, entry_id, user)
        view = entry_view(entry, qstore.load_all(db), request_lang(request), t_for(request), tz)
        return render(request, "entry_delete.html", {"entry": view})

    @app.post("/entries/{entry_id}/delete")
    async def entry_delete(request: Request, entry_id: int, user: CurrentUser = Depends(require_teacher),
                           db: Session = Depends(get_db)):
        entry = editable_entry(db, entry_id, user)
        await read_form(request)
        audit.record(db, "answer.deleted", actor_email=user.email, object_type="answer", object_id=entry.id,
                     object_label=camp5.tr(entry.stage.name, "en") if entry.stage else None,
                     project_id=entry.stage.campaign_id if entry.stage else None,
                     meta={"questionnaire_id": entry.stage_id, "period_key": entry.period_key})
        db.delete(entry)
        db.commit()
        return _redirect("/entries")

    # ---- admin

    def target_account(db: Session, account_id: int):
        acc = db.get(Account, account_id) if 0 < account_id <= MAX_DB_ID else None
        if acc is None:
            raise NotFound()
        if admins.is_admin(db, acc.email, settings):
            raise Denied(auth.FORBIDDEN)  # admins: no actions (Google-only, cannot be blocked)
        return acc

    @app.post("/admin/teachers/{account_id}/block")
    def block(request: Request, account_id: int, user: CurrentUser = Depends(require_admin),
             form: dict = Depends(csrf_form), db: Session = Depends(get_db)):
        acc = target_account(db, account_id)
        auth_service.block(db, acc.id)
        return _redirect("/admin/teachers")

    @app.post("/admin/teachers/{account_id}/unblock")
    def unblock(request: Request, account_id: int, user: CurrentUser = Depends(require_admin),
             form: dict = Depends(csrf_form), db: Session = Depends(get_db)):
        acc = target_account(db, account_id)
        auth_service.unblock(db, acc.id)
        return _redirect("/admin/teachers")

    # ---- admin: questionnaire (SPEC 16)

    def question_form_page(request: Request, mode: str, qtype: str, values: dict, options: list[dict],
                           errors: dict, question_id: int | None = None, status: int = 200) -> HTMLResponse:
        return render(request, "admin_question_form.html", {
            "mode": mode, "qtype": qtype, "question_id": question_id, "values": values,
            "options": options, "errors": errors,
        }, status=status)

    def legacy_type(raw: str | None) -> str | None:
        """The pre-round-5 editor (/admin/questions, legacy stage) offers the four original types only; the new
        types are created in the stage editor (routes_admin5)."""
        return raw if raw in YAML_TYPES else None

    @app.get("/admin/questions/preview/frame")
    async def admin_questions_preview_frame(request: Request, user: CurrentUser = Depends(require_admin),
                                            db: Session = Depends(get_db)):
        return _redirect(f"/admin/stages/{legacy_sd(db).stage.id}/preview/frame")

    @app.post("/admin/questions/preview/frame")
    async def admin_questions_preview_check(request: Request, user: CurrentUser = Depends(require_admin),
                                            db: Session = Depends(get_db)):
        await read_form(request)
        return _redirect(f"/admin/stages/{legacy_sd(db).stage.id}/preview/frame")

    @app.post("/admin/questions")
    async def admin_question_create(request: Request, user: CurrentUser = Depends(require_admin),
                                    db: Session = Depends(get_db)):
        form = await read_form(request)
        raw_type = (form.get("type") or form.get("qtype") or [""])[0]
        qtype = legacy_type(raw_type if isinstance(raw_type, str) else None)
        if qtype is None:
            return question_form_page(request, "new", "scale", qstore.empty_values("scale"), [],
                                      {"type": "error.invalid"}, status=422)
        taken = set(db.scalars(select(Question.key)).all())
        values, options, errors, data = qstore.parse_question_form(form, qtype, None, taken)
        if errors:
            if qtype == "choice":
                options = options + qstore.blank_option_rows(max(0, 3 - len(options)))
            return question_form_page(request, "new", qtype, values, options, errors, status=422)
        camp5.create_question(db, legacy_sd(db).stage, qtype, data)
        db.commit()
        return _redirect("/admin/questions")

    # ---- admin: settings (SPEC 17, 18)

    def first(form: dict, name: str) -> str:
        v = (form.get(name) or [""])[0]
        return v.strip() if isinstance(v, str) else ""

    @app.post("/admin/settings/login")
    async def admin_settings_login(request: Request, user: CurrentUser = Depends(require_admin),
                                   db: Session = Depends(get_db)):
        """R4.6: Google sign-in toggle (checkbox styled as a switch; unchecked = field absent)."""
        form = await read_form(request)
        auth.set_google_login_enabled(db, first(form, "google_login_enabled") == "1")
        db.commit()
        flash.saved(request)  # Round 13: "Saved at HH:MM" on the next page
        return _redirect("/admin/settings")

    @app.post("/admin/settings/recipients/{recipient_id}/delete")
    async def admin_recipient_delete(request: Request, recipient_id: int,
                                     user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)):
        await read_form(request)
        r = db.get(NotifyRecipient, recipient_id) if 0 < recipient_id <= MAX_DB_ID else None
        if r is None:
            raise NotFound()
        db.delete(r)
        db.commit()
        return _redirect("/admin/settings")

    # ---- round 5: scheduler (R5.5) — one loop per process (uvicorn runs a single worker)
    app.state.scheduler = scheduler.Scheduler(app.state.sessionmaker, settings, app.state.translations,
                                              lambda s_, msg: app.state.mail_sender(s_, msg), clock=now,
                                              student_label=current_student_label)

    return app


_app: FastAPI | None = None


def __getattr__(name: str):
    """Lazy module-level ``app`` (``uvicorn app.main:app``) so importing doesn't need prod env."""
    global _app
    if name == "app":
        if _app is None:
            _app = create_app()
        return _app
    raise AttributeError(name)
