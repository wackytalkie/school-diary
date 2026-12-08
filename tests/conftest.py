"""Shared fixtures. OAuth is always mocked: no call to Google is ever made.
Pages are always rendered with the real ``app/templates``.
"""
from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner

import baltcore_auth.google
from baltcore_auth import Account

from app.config import APP_DIR, PROJECT_ROOT, Settings
from app.db import Entry, User
from app.main import create_app

TESTS_DIR = Path(__file__).resolve().parent
REAL_TEMPLATES = APP_DIR / "templates"

SECRET = "test-secret-key"
TEACHER_A = "alice@school.demo.edu"
TEACHER_B = "bob@school.demo.edu"
ADMIN = "owner@demo.edu"


@pytest.fixture
def templates_dir() -> str:
    return str(REAL_TEMPLATES)


@pytest.fixture
def settings(tmp_path, templates_dir) -> Settings:
    return Settings(
        google_client_id="test-client-id",
        google_client_secret="test-client-secret",
        secret_key=SECRET,
        site_name="Journal de suivi",
        base_url="http://testserver",
        allowed_domain="school.demo.edu",
        admin_emails=frozenset({ADMIN}),
        student_label="Alex Martin, 4ème",
        database_path=str(tmp_path / "diary.db"),
        questions_path=str(PROJECT_ROOT / "questions.yaml"),
        cookie_secure=False,
        timezone="Europe/Vilnius",
        mail_from_name="Journal de suivi",
        templates_dir=templates_dir,
        scheduler_enabled=False,  # round 5: tests call scheduler.run_due with an injected clock
    )


# Every test starts at the same wall-clock moment (Thu 3 Dec 2026, 15:30 UTC; the clock keeps ticking).
# Fixtures and the demo seed use fixed dates, and some code legitimately reads the real date at startup
# (e.g. the legacy journal's start), so the suite must not depend on the day CI happens to run.
WALL_CLOCK = datetime(2026, 12, 3, 15, 30, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _fixed_wall_clock():
    import time_machine
    with time_machine.travel(WALL_CLOCK, tick=True):
        yield


@pytest.fixture
def app(settings):
    application = create_app(settings)
    yield application
    application.state.sessionmaker.kw["bind"].dispose()


@pytest.fixture(autouse=True)
def _dispose_extra_apps(monkeypatch):
    """Tests that build extra apps via create_app() get their DB engines closed too
    (keeps file descriptors low; macOS defaults to 256)."""
    import app.main as main_mod
    original = main_mod.create_app
    made: list = []

    def tracking(*args, **kwargs):
        a = original(*args, **kwargs)
        made.append(a)
        return a

    monkeypatch.setattr(main_mod, "create_app", tracking)
    yield
    for a in made:
        a.state.sessionmaker.kw["bind"].dispose()


@pytest.fixture
def new_client(app):
    clients = []

    def make() -> TestClient:
        c = TestClient(app, follow_redirects=False)
        clients.append(c)
        return c

    yield make
    for c in clients:
        c.close()


@pytest.fixture
def client(new_client) -> TestClient:
    return new_client()


def claims_for(email: str, /, **overrides) -> dict:
    domain = email.split("@", 1)[1]
    claims = {
        "iss": "https://accounts.google.com",
        "sub": "sub-" + email,
        "email": email,
        "email_verified": True,
        "name": email.split("@")[0].title(),
    }
    if domain != "gmail.com":
        claims["hd"] = domain
    claims.update(overrides)
    return {k: v for k, v in claims.items() if v is not None}


@pytest.fixture
def login(monkeypatch):
    """login(client, email, **claim_overrides) -> callback response (OAuth mocked)."""

    def do_login(client: TestClient, email: str, /, **overrides):
        # Most historical tests model a pre-existing school account implicitly.
        # R7b makes production Google sign-in invitation-only, so materialise
        # that fixture account here instead of changing AuthConfig back.
        normalized = email.strip().lower()
        with client.app.state.sessionmaker() as auth_db:
            from app.migrate7b import owner_email
            existing = auth_db.query(Account).filter(Account.email == normalized).first()
            if existing is None and (normalized.endswith("@school.demo.edu") or normalized == owner_email(auth_db)):
                auth_db.add(Account(email=normalized, name=str(overrides.get("name") or ""), lang="fr",
                                    status="active", created_at=datetime(2026, 1, 1)))
                auth_db.commit()
        claims = claims_for(email, **overrides)

        async def fake_fetch_claims(request, oauth):
            return claims

        monkeypatch.setattr(baltcore_auth.google, "fetch_claims", fake_fetch_claims)
        return client.get("/auth/callback", params={"code": "fake", "state": "fake"})

    return do_login


def session_data(client: TestClient) -> dict:
    cookie = client.cookies.get("session")
    if not cookie:
        return {}
    raw = TimestampSigner(SECRET).unsign(cookie.encode())
    return json.loads(base64.b64decode(raw))


def csrf(client: TestClient) -> str:
    """Diary CSRF token (session key "csrf"); created on the first authenticated diary request."""
    token = session_data(client).get("csrf")
    if not token:
        client.get("/privacy")
        token = session_data(client).get("csrf")
    assert token, "no CSRF token in session (not logged in?)"
    return token


def auth_csrf(client: TestClient) -> str:
    """baltcore-auth CSRF token (session key "auth_csrf"), for package forms (/auth/*)."""
    token = session_data(client).get("auth_csrf")
    if not token:
        client.get("/auth/forgot")
        token = session_data(client).get("auth_csrf")
    assert token
    return token


def account_by_email(db, email: str) -> Account | None:
    from sqlalchemy import select
    db.expire_all()
    return db.scalar(select(Account).where(Account.email == email))


def provision_account(db, email: str, name: str) -> None:
    """Legacy UI fixtures predate invitation-only Google sign-in.

    Provision their named account explicitly so the fixtures model an invited
    member without re-enabling application-side Google account auto-creation.
    """
    if db.query(Account).filter(Account.email == email).first() is None:
        db.add(Account(email=email, name=name, lang="fr", status="active",
                       created_at=datetime(2026, 1, 1)))
        db.commit()


@pytest.fixture
def teacher(new_client, login, db):
    provision_account(db, TEACHER_A, "Alice Teacher")
    c = new_client()
    r = login(c, TEACHER_A, name="Alice Teacher")
    assert r.status_code == 303, r.text
    return c


@pytest.fixture
def teacher_b(new_client, login, db):
    provision_account(db, TEACHER_B, "Bob Teacher")
    c = new_client()
    r = login(c, TEACHER_B, name="Bob Teacher")
    assert r.status_code == 303, r.text
    return c


@pytest.fixture
def admin(new_client, login, db):
    provision_account(db, ADMIN, "Alex Morgan")
    c = new_client()
    r = login(c, ADMIN, name="Alex Morgan")
    assert r.status_code == 303, r.text
    return c


@pytest.fixture
def db(app):
    s = app.state.sessionmaker()
    yield s
    s.close()


VALID = {"mood": "4", "incident": "no", "context": "lesson", "notes": "Calme aujourd'hui"}


def legacy_fill_path(client: TestClient) -> str:
    """The live journal form (routes_user9 POST /fill/{id}) of the legacy "Journal de suivi" stage."""
    from app import campaigns as camp
    with client.app.state.sessionmaker() as session:
        return f"/fill/{camp.legacy_stage(session).id}"


def post_entry(client: TestClient, data: dict | None = None, path: str | None = None, token: str | None = "auto"):
    """New journal entry (default: the live one-shot POST /fill/{legacy id}, which redirects to /fill) or an
    edit when ``path`` is ``/entries/{id}``."""
    path = path or legacy_fill_path(client)
    payload = dict(VALID if data is None else data)
    if token == "auto":
        payload["csrf_token"] = csrf(client)
    elif token is not None:
        payload["csrf_token"] = token
    return client.post(path, data=payload)


def add_entry(db, email: str, created_at: datetime, answers: dict, updated_at: datetime | None = None,
              name: str | None = None) -> Entry:
    """Insert an entry directly (created_at naive UTC), creating the user if needed."""
    from sqlalchemy import select
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(email=email, name=name or email.split("@")[0], first_seen=created_at, last_seen=created_at)
        db.add(user)
        db.flush()
    if db.scalar(select(Account).where(Account.email == email)) is None:  # as if the teacher had signed in
        db.add(Account(email=email, name=user.name, lang="fr", status="active", created_at=created_at,
                       last_login_at=created_at))
    e = Entry(user_id=user.id, created_at=created_at, updated_at=updated_at or created_at, answers=answers)
    db.add(e)
    db.commit()
    return e


def user_by_email(db, email: str) -> User | None:
    from sqlalchemy import select
    db.expire_all()
    return db.scalar(select(User).where(User.email == email))


# ---------------------------------------------------------------- CI lanes
# Browser (Playwright) tests and the CPU-time budget test run in their own CI job, in parallel with the rest.
# A test belongs to the slow lane when its body starts a browser or calibrates the CPU; the helpers themselves
# fail loudly if they run in the fast lane (DIARY_TEST_LANE=fast), so a missed test cannot be skipped silently.
_SLOW_LANE_CALLS = ("_browser(", "sync_playwright(", "_cpu_calibration(")


def pytest_configure(config):
    config.addinivalue_line("markers", "slow_lane: browser and CPU-budget tests (separate CI job)")


def pytest_collection_modifyitems(config, items):
    import inspect
    for item in items:
        func = getattr(item, "function", None)
        try:
            source = inspect.getsource(func) if func is not None else ""
        except (OSError, TypeError):
            source = ""
        body = source.split("\n", 1)[1] if "\n" in source else ""
        if any(call in body for call in _SLOW_LANE_CALLS):
            item.add_marker(pytest.mark.slow_lane)


def forbid_in_fast_lane(what: str) -> None:
    if os.environ.get("DIARY_TEST_LANE") == "fast":
        pytest.fail(f"{what} ran in the fast CI lane: the calling test is missing from the slow lane")
