"""Security headers, cookie flags, health check, config."""
import pytest

from app.config import Settings


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.text == "ok"


@pytest.mark.parametrize("path", ["/", "/healthz", "/privacy", "/entries"])
def test_security_headers(client, path):
    r = client.get(path)
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["referrer-policy"]
    csp = r.headers["content-security-policy"]
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp


def test_security_headers_on_denied(client, login):
    r = login(client, "x@gmail.com")
    assert r.status_code == 403 and r.headers["x-frame-options"] == "DENY"


def test_session_cookie_flags_dev(client, login):
    r = login(client, "alice@school.demo.edu")
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" not in cookie


def test_session_cookie_secure_in_prod(settings, login):
    from fastapi.testclient import TestClient
    from app.main import create_app
    app2 = create_app(settings.with_(cookie_secure=True, base_url="https://testserver"))
    with TestClient(app2, base_url="https://testserver", follow_redirects=False) as c:
        r = login(c, "alice@school.demo.edu")
        assert r.status_code == 303
        cookie = r.headers["set-cookie"].lower()
        assert "secure" in cookie and "samesite=lax" in cookie
        assert "strict-transport-security" in c.get("/healthz").headers


def test_no_api_docs_exposed(client):
    for p in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(p).status_code == 404


def test_static_mounted(client):
    from app.config import APP_DIR
    files = [p for p in (APP_DIR / "static").glob("*") if p.is_file()]
    if not files:
        pytest.skip("no static files yet")
    assert client.get(f"/static/{files[0].name}").status_code == 200


def test_settings_from_env():
    s = Settings.from_env({
        "SECRET_KEY": "k", "ADMIN_EMAILS": "A@x.com, b@y.com", "COOKIE_SECURE": "false",
        "BASE_URL": "https://diary.example.org/", "ALLOWED_DOMAIN": "SCHOOL.DEMO.EDU",
        "SITE_NAME": "Example School Diary", "SITE_COPYRIGHT": "Example Authors",
        "DEFAULT_LANGUAGE": "en", "STUDENT_LABEL": "Sam Lee · Grade 7",
    })
    assert s.admin_emails == ("a@x.com", "b@y.com")
    assert s.cookie_secure is False and s.allowed_domain == "school.demo.edu"
    assert s.base_url == "https://diary.example.org"
    assert (s.site_name, s.site_copyright, s.default_language, s.student_label) == (
        "Example School Diary", "Example Authors", "en", "Sam Lee · Grade 7"
    )
    d = Settings.from_env({"SECRET_KEY": "k"})
    assert d.cookie_secure is True and d.admin_emails == ("owner@example.org",)
    assert d.database_path == "/data/diary.db" and d.timezone == "Europe/Vilnius"
    assert d.student_label == "Alex Martin · Grade 8"
    assert d.site_name == ""
    assert d.site_copyright == ""
    assert d.default_language == "fr"


def test_invalid_default_language_uses_neutral_default():
    settings = Settings.from_env({"SECRET_KEY": "k", "DEFAULT_LANGUAGE": "de"})
    assert settings.default_language == "fr"


def test_prod_requires_secret_key():
    with pytest.raises(RuntimeError):
        Settings.from_env({"COOKIE_SECURE": "true"})
    assert Settings.from_env({"COOKIE_SECURE": "false"}).secret_key


def test_module_level_app_is_lazy(monkeypatch, tmp_path):
    import app.main as main
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "x.db"))
    monkeypatch.setenv("COOKIE_SECURE", "false")
    monkeypatch.setattr(main, "_app", None)
    from fastapi import FastAPI
    assert isinstance(main.app, FastAPI)
