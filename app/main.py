"""FastAPI application: routes per SPEC.md."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlencode, urlparse

import re
from email.utils import formataddr

from jinja2 import ChoiceLoader, FileSystemLoader

from starlette.concurrency import run_in_threadpool
from fastapi import BackgroundTasks, Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from baltcore_auth import Account, AccountNotFound, AccountStatus, Auth, AuthConfig, NotEligible
from baltcore_auth import csrf as auth_csrf
from baltcore_auth.mail import plural_form, ttl_text

from . import admins, auth, mailer, ownership, qstore
from . import campaigns as camp5
from . import fill as fill5
from . import invites5, migrate5, periods as periods5, routes_admin5, routes_admin7, routes_user5, scheduler
from .auth import CurrentUser
from .webctx import RouteContext
from .config import Settings
from .db import Entry, NotifyRecipient, Question, User, make_sessionmaker, utcnow
from .export import build_csv, build_xlsx
from .i18n import COOKIE_NAME as LANG_COOKIE, LANG_CODES, LANGUAGES, Translations, normalize_lang, request_lang
from .questions import YAML_TYPES, answers_to_form_values, localize, validate_answers
from .security import CSP, CSRF_FIELD, SecurityHeadersMiddleware, csrf_valid, get_csrf_token
from .views import day_bounds_utc, entry_view, group_by_day, group_by_teacher_day, to_local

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
    ``roles.can_read_campaign`` / ``read_campaign_ids``)."""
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
    if (path.startswith("/admin/settings") or path.startswith("/admin/teachers")) and not user.is_owner:
        from .db import Campaign
        legacy_admin = path.startswith("/admin/teachers") and any(
            access.is_unmigrated_legacy(db, cid) for cid in db.scalars(select(Campaign.id)).all())
        if not legacy_admin:
            raise Denied(auth.FORBIDDEN)
    pid = request.path_params.get("cid")
    if pid is None and request.path_params.get("sid") is not None:
        st = db.get(Stage, request.path_params["sid"])
        pid = st.campaign_id if st else None
    if pid is None and request.path_params.get("qid") is not None:
        q = db.get(Question, request.path_params["qid"])
        st = db.get(Stage, q.stage_id) if q and q.stage_id else None
        pid = st.campaign_id if st else None
    if not user.is_owner and request.path_params.get("account_id") is not None:
        from baltcore_auth import Account
        try:
            account_id = int(request.path_params["account_id"])
        except (TypeError, ValueError):
            account_id = 0
        target = db.get(Account, account_id) if 0 < account_id <= MAX_DB_ID else None
        target_projects = set() if target is None else {
            member.project_id for member in access.memberships(db, target.email)}
        from .db import Campaign
        legacy_exists = any(access.is_unmigrated_legacy(db, cid)
                            for cid in db.scalars(select(Campaign.id)).all())
        shared = target_projects & access.managed_project_ids(db, user.email)
        if (target_projects and not shared) or (not target_projects and not legacy_exists):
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

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)
    app.state.settings = settings
    app.state.sessionmaker = make_sessionmaker(settings.database_path)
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
        is_new = auth.user_by_email(db, account.email) is None
        auth.upsert_user(db, account)
        if is_new and migrate5.add_to_legacy_stage(db, account.email, settings):
            db.commit()  # R5.2: a new teacher can write in the legacy "Journal de suivi" like before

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
            "allowed_domain": settings.allowed_domain,
            "request": request,
        }
        ctx.update(context or {})
        return app.state.templates.TemplateResponse(request, name, ctx, status_code=status)

    def render_auth(request: Request, name: str, context: dict, status: int = 200) -> HTMLResponse:
        """Renderer for package pages: resolves the diary user (app bar of in-app pages such as Mon compte)."""
        if not hasattr(request.state, "user"):
            with app.state.sessionmaker() as db:
                request.state.user = auth.current_user(request, db, app.state.auth, settings)
        return render(request, name, context, status)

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
        languages=LANG_CODES,
        mail_template_dirs=(settings.templates_dir,),
        mail_translator=app.state.translations.translator,
        mail_context=lambda: {"student_label": current_student_label()},
        # R5.1: reader / student accounts get their own invitation wording (baltcore-auth v0.1.1 hook)
        mail_override=invites5.mail_override_hook(app.state.sessionmaker, settings),
    )
    app.state.auth = auth_service = Auth(auth_config, app.state.sessionmaker)
    Auth.create_tables(app.state.sessionmaker.kw["bind"])
    with app.state.sessionmaker() as _db:
        qstore.seed(_db, settings.resolved_questions_path(), settings.student_label)
        auth.migrate_users(_db)
        migrate5.migrate(_db, settings)
        _owner_account, owner_link = ownership.ensure_owner_account(
            _db, auth_service, settings)
        if owner_link:
            log.warning("Initial owner account created. Set its password with this one-time link: %s",
                        owner_link)
        auth_service.purge(_db)
    app.state.clock = None  # tests may set a callable returning a naive-UTC "now"

    def now() -> datetime:
        return app.state.clock() if app.state.clock is not None else utcnow()

    def today() -> date:
        return periods5.local_today(now(), tz)

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie="session",
        max_age=settings.session_max_age,
        same_site="lax",
        https_only=settings.cookie_secure,
    )
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.cookie_secure)
    if Path(settings.static_dir).is_dir():
        app.mount("/static", StaticFiles(directory=settings.static_dir), name="static")
    # Package routes; "/" (login page for anonymous visitors) stays a diary route.
    app.include_router(auth_service.make_router(login_page=False))

    def t_for(request: Request):
        return app.state.translations.translator(request_lang(request))

    # ---- exception handlers
    @app.exception_handler(Denied)
    async def _denied(request: Request, exc: Denied):
        return render(request, "denied.html", {"reason": exc.reason}, status=exc.status)

    from .access import AccessError

    @app.exception_handler(AccessError)
    async def _project_denied(request: Request, exc: AccessError):
        return render(request, "denied.html", {"reason": exc.code}, status=403)

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        return _redirect("/")

    @app.exception_handler(NotFound)
    async def _not_found(request: Request, exc: NotFound):
        return PlainTextResponse("Not found", status_code=404)

    @app.exception_handler(StarletteHTTPException)
    async def _http_exc(request: Request, exc: StarletteHTTPException):
        return PlainTextResponse(str(exc.detail), status_code=exc.status_code, headers=getattr(exc, "headers", None))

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
        """Request-aware shared nav, including questionnaire/question URLs."""
        from . import access, nav, roles
        from .db import Campaign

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
            if project_id is not None and access.is_unmigrated_legacy(nav_db, project_id):
                project_id = None
            derived_id = nav.project_id_for(nav_db, sid=sid, qid=qid)
            if derived_id is not None and access.is_unmigrated_legacy(nav_db, derived_id):
                sid = qid = None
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
                    item["url"] = f"/admin/campaigns/{item['id']}"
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

    # ---- public
    @app.api_route("/healthz", methods=["GET", "HEAD"], response_class=PlainTextResponse)
    async def healthz():
        return "ok"

    @app.get("/")
    def index(request: Request, user: CurrentUser | None = Depends(get_user),
              db: Session = Depends(get_db)):
        if user is None:
            return auth_service.login_page(request)
        from . import access
        if access.is_owner(db, user.email):
            return _redirect("/admin/campaigns")
        if (access.memberships(db, user.email) or
                (access.has_modern_projects(db) and
                 not access.current_answer_project_ids(db, user.email))):
            return _redirect("/projects")
        # Compatibility below is only for pre-migration single-project test
        # data. Modern databases use /projects as the intentional empty state.
        home = "/admin" if user.is_admin else {
            "reader": "/reader", "student": "/student", "parent": "/parent"}.get(user.role, "/entries")
        return _redirect(home)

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

    def entry_questions(db: Session, entry: Entry | None = None) -> list[dict]:
        """Form questions of the entry's stage (the legacy stage for new entries)."""
        sid = entry.stage_id if entry is not None and entry.stage_id else legacy_sd(db).stage.id
        return fill5.form_questions(db, sid, entry.answers if entry is not None else None, role="teacher")

    def form_questions(db: Session, stored: dict | None = None) -> list[dict]:
        """Visible questions/options of the legacy stage; on edit also the hidden option currently stored."""
        return fill5.form_questions(db, legacy_sd(db).stage.id, stored, role="teacher")

    def form_page(request: Request, db: Session, mode: str, values: dict, errors: dict,
                  entry_id: int | None = None, status: int = 200, stored: dict | None = None,
                  questions: list[dict] | None = None) -> HTMLResponse:
        return render(request, "entry_form.html", {
            "mode": mode,
            "entry_id": entry_id,
            "questions": localize(questions if questions is not None else form_questions(db, stored),
                                  request_lang(request)),
            "values": values,
            "errors": errors,
        }, status=status)

    def submitted_values(form: dict[str, list]) -> dict[str, str]:
        return {k: v[0] for k, v in form.items() if v and isinstance(v[0], str)}

    @app.get("/entries")
    async def entries(request: Request, user: CurrentUser = Depends(require_teacher), db: Session = Depends(get_db)):
        rows = db.scalars(select(Entry).where(Entry.user_id == user.id)).all()
        lang, t = request_lang(request), t_for(request)
        qs = qstore.load_all(db)
        views = [entry_view(e, qs, lang, t, tz) for e in rows]
        return render(request, "entries.html", {"days": group_by_day(views)})

    @app.get("/entries/new")
    async def entry_new(request: Request, user: CurrentUser = Depends(require_teacher),
                        db: Session = Depends(get_db)):
        return form_page(request, db, "new", {}, {})

    @app.post("/entries")
    async def entry_create(request: Request, background: BackgroundTasks,
                           user: CurrentUser = Depends(require_teacher), db: Session = Depends(get_db)):
        form = await read_form(request)
        form.pop("anonymous", None)  # old per-entry flag: ignored (anonymity is a profile setting, R5.7)
        qs = form_questions(db)
        answers, errors = validate_answers(qs, form, today=today())
        if errors:
            return form_page(request, db, "new", submitted_values(form), errors, status=422)
        try:
            entry = fill5.create_entry(db, legacy_sd(db), user.id, user.email, user.role, answers, now(), tz, qs)
        except fill5.FillError:
            raise Denied(auth.FORBIDDEN)
        # SPEC 18: notification only for NEW entries, after commit, in the background.
        background.add_task(mailer.notify_new_entry, app.state.sessionmaker, settings, app.state.translations,
                            app.state.mail_sender, qstore.load_all, entry.id)
        return _redirect("/entries")

    @app.get("/entries/{entry_id}/edit")
    async def entry_edit(request: Request, entry_id: int, user: CurrentUser = Depends(require_teacher),
                         db: Session = Depends(get_db)):
        entry = editable_entry(db, entry_id, user)
        return form_page(request, db, "edit", answers_to_form_values(entry.answers), {}, entry_id=entry.id,
                         questions=entry_questions(db, entry))

    @app.post("/entries/{entry_id}")
    async def entry_update(request: Request, entry_id: int, user: CurrentUser = Depends(require_teacher),
                           db: Session = Depends(get_db)):
        entry = editable_entry(db, entry_id, user)
        form = await read_form(request)
        form.pop("anonymous", None)  # old per-entry flag: ignored
        qs = entry_questions(db, entry)
        answers, errors = validate_answers(qs, form, today=today())
        if errors:
            return form_page(request, db, "edit", submitted_values(form), errors, entry_id=entry.id, status=422,
                             questions=qs)
        # Keep answers to hidden questions and to keys that no longer exist (SPEC 16).
        fill5.update_entry(db, entry, answers, now(), tz, qs)
        return _redirect("/entries")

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
        db.delete(entry)
        db.commit()
        return _redirect("/entries")

    # ---- admin
    def parse_filters(request: Request) -> dict[str, Any]:
        qp = request.query_params
        teacher_id: int | None = None
        raw_tid = (qp.get("teacher_id") or "").strip()
        if raw_tid.isdigit() and 0 < int(raw_tid) <= MAX_DB_ID:
            teacher_id = int(raw_tid)

        def _date(name: str) -> date | None:
            try:
                return date.fromisoformat((qp.get(name) or "").strip())
            except ValueError:
                return None

        return {"teacher_id": teacher_id, "date_from": _date("date_from"), "date_to": _date("date_to")}

    def filtered_entries(db: Session, f: dict[str, Any], newest_first: bool = True) -> list[Entry]:
        q = select(Entry).join(User).options(selectinload(Entry.user))
        if f["teacher_id"] is not None:
            q = q.where(Entry.user_id == f["teacher_id"])
        start, end = day_bounds_utc(f["date_from"], f["date_to"], tz)
        if start is not None:
            q = q.where(Entry.created_at >= start)
        if end is not None:
            q = q.where(Entry.created_at < end)
        order = Entry.created_at.desc() if newest_first else Entry.created_at.asc()
        q = q.order_by(order, Entry.id.desc() if newest_first else Entry.id.asc())
        return list(db.scalars(q).all())

    def filter_strings(f: dict[str, Any]) -> dict[str, str]:
        return {
            "teacher_id": str(f["teacher_id"]) if f["teacher_id"] is not None else "",
            "date_from": f["date_from"].isoformat() if f["date_from"] else "",
            "date_to": f["date_to"].isoformat() if f["date_to"] else "",
        }

    @app.get("/admin")
    async def admin(request: Request, user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)):
        f = parse_filters(request)
        rows = filtered_entries(db, f)
        lang, t = request_lang(request), t_for(request)
        qs = qstore.load_all(db)
        views = [entry_view(e, qs, lang, t, tz, with_teacher=True) for e in rows]
        authors = db.scalars(
            select(User).where(User.id.in_(select(Entry.user_id).distinct())).order_by(User.email)
        ).all()
        fs = filter_strings(f)
        return render(request, "admin.html", {
            "teachers": [(u.id, u.email, u.name) for u in authors],
            "filters": fs,
            "groups": group_by_teacher_day(views),
            "export_query": urlencode({k: v for k, v in fs.items() if v}),
            "total": len(rows),
        })

    # ---- admin: teachers (R4.5) — accounts of the baltcore-auth package joined with diary users
    STATUS_RANK = {"admin": 0, "active": 1, "invited": 2, "invite_expired": 3, "pending": 3, "blocked": 4}

    def teacher_rows(db: Session) -> list[dict[str, Any]]:
        counts = dict(db.execute(select(Entry.user_id, func.count(Entry.id)).group_by(Entry.user_id)).all())
        users = {u.email.lower(): u for u in db.scalars(select(User)).all()}
        rows = []
        for acc in auth_service.list_accounts(db):
            st = auth_service.status(acc)
            is_admin = admins.is_admin(db, acc.email, settings)
            u = users.get(acc.email)
            last = u.last_seen if u is not None else acc.last_login_at
            if st.status == AccountStatus.INVITED or st.status == AccountStatus.INVITE_EXPIRED \
                    or st.status == AccountStatus.PENDING:
                last = acc.last_login_at  # never signed in yet: no diary activity either
            status = "admin" if is_admin else str(st.status)
            rows.append({
                "id": acc.id,
                "email": acc.email,
                "name": acc.name or (u.name if u is not None else ""),
                "methods": st.methods,
                "last_seen": to_local(last, tz),
                "entry_count": counts.get(u.id, 0) if u is not None else 0,
                "status": status,
                "invite_expires": to_local(st.invite_expires_at, tz),
                "is_admin": is_admin,
            })
        rows.sort(key=lambda r: (STATUS_RANK.get(r["status"], 9),
                                 -(r["last_seen"].timestamp() if r["last_seen"] else 0), r["email"]))
        return rows

    def teachers_page(request: Request, db: Session, result: dict | None = None, link: dict | None = None,
                      notice: dict | None = None, form: dict | None = None, errors: dict | None = None,
                      status: int = 200) -> HTMLResponse:
        lang = request_lang(request)
        t = t_for(request)
        return render(request, "admin_teachers.html", {
            "teachers": teacher_rows(db),
            "result": result,
            "link": link,
            "notice": notice,
            "form": form or {"list": "", "lang": lang},
            "errors": errors or {},
            "invite_ttl": ttl_text(auth_service.config.invite_ttl, lang, t),
            "allowed_domain": settings.allowed_domain,
        }, status=status)

    def target_account(db: Session, account_id: int):
        acc = db.get(Account, account_id) if 0 < account_id <= MAX_DB_ID else None
        if acc is None:
            raise NotFound()
        if admins.is_admin(db, acc.email, settings):
            raise Denied(auth.FORBIDDEN)  # admins: no actions (Google-only, cannot be blocked)
        return acc

    @app.get("/admin/teachers")
    def admin_teachers(request: Request, user: CurrentUser = Depends(require_admin),
                       db: Session = Depends(get_db)):
        return teachers_page(request, db)

    @app.post("/admin/teachers/invite")
    def admin_teachers_invite(request: Request, user: CurrentUser = Depends(require_admin),
                              form: dict = Depends(csrf_form), db: Session = Depends(get_db)):
        raw = (form.get("list") or [""])[0]
        raw = raw if isinstance(raw, str) else ""
        lang = first(form, "lang").lower()
        errors = {}
        if lang not in LANG_CODES:
            errors["lang"] = "error.invalid"
        if not raw.strip():
            errors["list"] = "error.required"
        elif len(raw) > INVITE_LIST_MAX:
            errors["list"] = "error.too_long"
        if errors:
            return teachers_page(request, db, form={"list": raw, "lang": lang}, errors=errors, status=422)
        res = auth_service.import_invites(db, raw, lang)
        result = {
            "sent": [a.email for a in res.sent],
            "existing": list(res.existing),
            "rejected": [{"line": n, "value": _first_field(line), "reason": reason}
                         for n, line, reason in res.rejected],
            "mail_failed": [a.email for a in res.mail_failed],
            "title_key": "teachers.result_none" if not res.sent
            else "teachers.result_" + plural_form(request_lang(request), len(res.sent)),
        }
        return teachers_page(request, db, result=result, form={"list": "", "lang": lang})

    @app.post("/admin/teachers/{account_id}/resend")
    def admin_teachers_resend(request: Request, account_id: int, user: CurrentUser = Depends(require_admin),
             form: dict = Depends(csrf_form), db: Session = Depends(get_db)):
        acc = target_account(db, account_id)
        if acc.blocked or acc.status != "invited":
            raise Denied(auth.FORBIDDEN)
        ok = auth_service.resend_invite(db, acc.id)
        if ok:
            return _redirect("/admin/teachers")
        return teachers_page(request, db, notice={"kind": "mail_failed", "email": acc.email})

    @app.post("/admin/teachers/{account_id}/link")
    def admin_teachers_link(request: Request, account_id: int, user: CurrentUser = Depends(require_admin),
             form: dict = Depends(csrf_form), db: Session = Depends(get_db)):
        acc = target_account(db, account_id)
        try:
            url = auth_service.new_link(db, acc.id)
        except (NotEligible, AccountNotFound):
            raise Denied(auth.FORBIDDEN)
        # Shown once, in this response only (never stored, never in a redirect URL).
        resp = teachers_page(request, db, link={"name": acc.name or acc.email, "url": url})
        resp.headers["Cache-Control"] = "no-store"
        return resp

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

    def _export_name(ext: str) -> str:
        return f"student-support-diary-{datetime.now(tz).strftime('%Y%m%d-%H%M')}.{ext}"

    @app.get("/admin/export.csv")
    async def export_csv(request: Request, user: CurrentUser = Depends(require_admin),
                         db: Session = Depends(get_db)):
        rows = filtered_entries(db, parse_filters(request), newest_first=False)
        return Response(build_csv(rows, qstore.load_all(db), tz), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{_export_name("csv")}"'})

    @app.get("/admin/export.xlsx")
    async def export_xlsx(request: Request, user: CurrentUser = Depends(require_admin),
                          db: Session = Depends(get_db)):
        rows = filtered_entries(db, parse_filters(request), newest_first=False)
        data = build_xlsx(rows, qstore.load_all(db), tz, app.state.translations.translator("fr"))
        return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{_export_name("xlsx")}"'})

    # ---- admin: questionnaire (SPEC 16)
    def get_question(db: Session, question_id: int) -> Question:
        q = db.get(Question, question_id) if 0 < question_id <= MAX_DB_ID else None
        if q is None:
            raise NotFound()
        return q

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

    @app.get("/admin/questions")
    async def admin_questions(request: Request, user: CurrentUser = Depends(require_admin),
                              db: Session = Depends(get_db)):
        counts = qstore.answer_counts(db)
        rows = []
        for q in qstore.ordered(db, legacy_sd(db).stage.id):
            d = qstore.to_dict(q)
            rows.append(QuestionRow(
                id=q.id, key=q.key, type=q.type, required=bool(q.required), hidden=bool(q.hidden),
                label_fr=d["label"]["fr"], label=d["label"][request_lang(request)],
                options=qstore.option_rows(q.options) if q.type == "choice" else [],
                answers=counts.get(q.key, 0), min=q.min, max=q.max, max_length=q.max_length,
            ))
        return render(request, "admin_questions.html", {"questions": rows, "types": list(YAML_TYPES)})

    # ---- questionnaire preview (what teachers see), desktop / mobile, never saved
    PREVIEW_VIEWS = ("desktop", "mobile")
    PREVIEW_CSP = CSP.replace("frame-ancestors 'none'", "frame-ancestors 'self'")

    @app.get("/admin/questions/preview")
    async def admin_questions_preview(request: Request, user: CurrentUser = Depends(require_admin)):
        view = request.query_params.get("view", "desktop")
        if view not in PREVIEW_VIEWS:
            view = "desktop"
        return render(request, "admin_preview.html", {"view": view})

    def preview_frame(request: Request, db: Session, values: dict, errors: dict, status: int = 200,
                      valid: bool = False) -> HTMLResponse:
        resp = render(request, "entry_form.html", {
            "mode": "preview",
            "entry_id": None,
            "preview_frame": True,
            "preview_valid": valid,
            "questions": localize(form_questions(db), request_lang(request)),
            "values": values,
            "errors": errors,
        }, status=status)
        # Only this page may be framed, and only by our own pages (the preview screen).
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        resp.headers["Content-Security-Policy"] = PREVIEW_CSP
        return resp

    @app.get("/admin/questions/preview/frame")
    async def admin_questions_preview_frame(request: Request, user: CurrentUser = Depends(require_admin),
                                            db: Session = Depends(get_db)):
        return preview_frame(request, db, {}, {})

    @app.post("/admin/questions/preview/frame")
    async def admin_questions_preview_check(request: Request, user: CurrentUser = Depends(require_admin),
                                            db: Session = Depends(get_db)):
        """Validate like a real submission, but store nothing and notify no one."""
        form = await read_form(request)
        _answers, errors = validate_answers(form_questions(db), form, today=today())
        return preview_frame(request, db, submitted_values(form), errors,
                             status=422 if errors else 200, valid=not errors)

    @app.get("/admin/questions/new")
    async def admin_question_new(request: Request, user: CurrentUser = Depends(require_admin)):
        qtype = legacy_type(request.query_params.get("type")) or "scale"
        options = qstore.blank_option_rows(3) if qtype == "choice" else []
        return question_form_page(request, "new", qtype, qstore.empty_values(qtype), options, {})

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

    @app.get("/admin/questions/{question_id}/edit")
    async def admin_question_edit(request: Request, question_id: int, user: CurrentUser = Depends(require_admin),
                                  db: Session = Depends(get_db)):
        q = get_question(db, question_id)
        options = qstore.option_rows(q.options) + qstore.blank_option_rows(2) if q.type == "choice" else []
        return question_form_page(request, "edit", q.type, qstore.question_values(q), options, {},
                                  question_id=q.id)

    @app.post("/admin/questions/{question_id}")
    async def admin_question_update(request: Request, question_id: int,
                                    user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)):
        q = get_question(db, question_id)
        form = await read_form(request)
        values, options, errors, data = qstore.parse_question_form(form, q.type, q, set())
        if errors:
            if q.type == "choice":
                options = options + qstore.blank_option_rows(2)
            return question_form_page(request, "edit", q.type, values, options, errors, question_id=q.id,
                                      status=422)
        qstore.apply(q, data)
        db.commit()
        return _redirect("/admin/questions")

    @app.post("/admin/questions/{question_id}/move")
    async def admin_question_move(request: Request, question_id: int, user: CurrentUser = Depends(require_admin),
                                  db: Session = Depends(get_db)):
        q = get_question(db, question_id)
        form = await read_form(request)
        direction = (form.get("direction") or [""])[0]
        if direction not in ("up", "down"):
            return PlainTextResponse("Bad direction", status_code=400)
        qstore.move(db, q, direction)
        db.commit()
        return _redirect("/admin/questions")

    @app.post("/admin/questions/{question_id}/visibility")
    async def admin_question_visibility(request: Request, question_id: int,
                                        user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)):
        q = get_question(db, question_id)
        await read_form(request)
        q.hidden = not q.hidden
        db.commit()
        return _redirect("/admin/questions")

    # ---- admin: settings (SPEC 17, 18)
    def settings_page(request: Request, db: Session, errors: dict | None = None, form: dict | None = None,
                      test_result: dict | None = None, status: int = 200) -> HTMLResponse:
        recipients = db.scalars(select(NotifyRecipient).order_by(NotifyRecipient.email)).all()
        return render(request, "admin_settings.html", {
            "student_label": qstore.get_setting(db, qstore.STUDENT_LABEL_KEY, settings.student_label),
            "recipients": [{"id": r.id, "email": r.email, "lang": r.lang} for r in recipients],
            "log": mailer.log_rows(db, tz),
            "smtp_configured": settings.smtp_configured,
            "google_enabled": auth.google_login_enabled(db),
            "mail_sender": settings.mail_from,
            "allowed_domain": settings.allowed_domain,
            "test_result": test_result,
            "errors": errors or {},
            "form": form or {},
        }, status=status)

    def first(form: dict, name: str) -> str:
        v = (form.get(name) or [""])[0]
        return v.strip() if isinstance(v, str) else ""

    @app.get("/admin/settings")
    async def admin_settings(request: Request, user: CurrentUser = Depends(require_admin),
                             db: Session = Depends(get_db)):
        return settings_page(request, db)

    @app.post("/admin/settings/login")
    async def admin_settings_login(request: Request, user: CurrentUser = Depends(require_admin),
                                   db: Session = Depends(get_db)):
        """R4.6: Google sign-in toggle (checkbox styled as a switch; unchecked = field absent)."""
        form = await read_form(request)
        auth.set_google_login_enabled(db, first(form, "google_login_enabled") == "1")
        db.commit()
        return _redirect("/admin/settings")

    @app.post("/admin/settings/label")
    async def admin_settings_label(request: Request, user: CurrentUser = Depends(require_admin),
                                   db: Session = Depends(get_db)):
        form = await read_form(request)
        label = " ".join(first(form, "student_label").split())
        if not label:
            err = "error.required"
        elif len(label) > qstore.STUDENT_LABEL_MAX:
            err = "error.too_long"
        else:
            qstore.set_setting(db, qstore.STUDENT_LABEL_KEY, label)
            db.commit()
            return _redirect("/admin/settings")
        return settings_page(request, db, errors={"student_label": err}, form={"student_label": label}, status=422)

    @app.post("/admin/settings/recipients")
    async def admin_recipient_add(request: Request, user: CurrentUser = Depends(require_admin),
                                  db: Session = Depends(get_db)):
        form = await read_form(request)
        email, lang = first(form, "email").lower(), first(form, "lang").lower()
        errors: dict[str, str] = {}
        if not email:
            errors["email"] = "error.required"
        elif len(email) > 254 or not EMAIL_RE.match(email):
            errors["email"] = "error.invalid"
        elif db.scalar(select(NotifyRecipient).where(NotifyRecipient.email == email)) is not None:
            errors["email"] = "error.duplicate"
        if lang not in LANG_CODES:
            errors["lang"] = "error.invalid"
        if errors:
            return settings_page(request, db, errors=errors, form={"email": email, "lang": lang}, status=422)
        db.add(NotifyRecipient(email=email, lang=lang))
        db.commit()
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

    @app.post("/admin/settings/test-mail")
    async def admin_test_mail(request: Request, user: CurrentUser = Depends(require_admin),
                              db: Session = Depends(get_db)):
        form = await read_form(request)
        raw = first(form, "recipient_id")
        r = db.get(NotifyRecipient, int(raw)) if raw.isdigit() and 0 < int(raw) <= MAX_DB_ID else None
        if r is None:
            return settings_page(request, db, errors={"recipient_id": "error.invalid"},
                                 form={"recipient_id": raw}, status=422)
        email, lang = r.email, r.lang
        ok, err = await run_in_threadpool(
            mailer.deliver, db, settings, app.state.mail_sender, email, None,
            lambda: mailer.build_test_message(lang, app.state.translations.translator(lang), settings, to=email))
        return settings_page(request, db, form={"recipient_id": raw},
                             test_result={"ok": ok, "message": email if ok else err})

    # ---- round 5: scheduler (R5.5) — one loop per process (uvicorn runs a single worker)
    app.state.scheduler = scheduler.Scheduler(app.state.sessionmaker, settings, app.state.translations,
                                              lambda s_, msg: app.state.mail_sender(s_, msg), clock=now,
                                              student_label=current_student_label)

    return app


INVITE_LIST_MAX = 100_000  # characters of a pasted invitation list


def _first_field(line: str) -> str:
    """The e-mail part of a pasted line "e-mail; name" (shown in the import result)."""
    return re.split(r"[;,\t]", line.strip(), maxsplit=1)[0].strip()


EMAIL_RE = re.compile(r"^[^@\s<>,;\"]+@[^@\s<>,;\"]+\.[^@\s<>,;\"]+$")


@dataclass
class QuestionRow:
    id: int
    key: str
    type: str
    required: bool
    hidden: bool
    label_fr: str
    label: str
    options: list
    answers: int
    min: int | None = None
    max: int | None = None
    max_length: int | None = None


_app: FastAPI | None = None


def __getattr__(name: str):
    """Lazy module-level ``app`` (``uvicorn app.main:app``) so importing doesn't need prod env."""
    global _app
    if name == "app":
        if _app is None:
            _app = create_app()
        return _app
    raise AttributeError(name)
