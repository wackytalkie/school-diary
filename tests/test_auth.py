"""Sign-in rules, sessions, roles — through the baltcore-auth package (Google mocked, no network)."""
from urllib.parse import parse_qs, urlparse

import baltcore_auth.google
import pytest

from tests.conftest import (ADMIN, TEACHER_A, account_by_email, auth_csrf, csrf, session_data,
                            user_by_email)


def denied_reason(resp):
    """Package denial page (Google login refused) -> short reason; diary denial -> 'forbidden'."""
    assert resp.status_code == 403, resp.status_code
    reason = resp.context["reason"]
    return reason.removeprefix("auth.denied.")


# ---- domain gate (Google) -------------------------------------------------------

def test_teacher_from_allowed_domain_signs_in(client, login, db):
    r = login(client, TEACHER_A, name="Alice")
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert session_data(client)["auth_uid"]
    u = user_by_email(db, TEACHER_A)
    assert u.name == "Alice"
    acc = account_by_email(db, TEACHER_A)
    assert acc.status == "active" and acc.google_sub == "sub-" + TEACHER_A and not acc.blocked
    r = client.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/entries"
    assert client.get("/entries").status_code == 200


def test_gmail_account_rejected(client, login, db):
    r = login(client, "someone@gmail.com")
    assert denied_reason(r) == "no_account"
    assert "auth_uid" not in session_data(client)
    assert user_by_email(db, "someone@gmail.com") is None
    assert account_by_email(db, "someone@gmail.com") is None
    assert client.get("/entries").status_code == 303


def test_hd_mismatch_does_not_override_an_invited_account(client, login):
    assert login(client, TEACHER_A, hd="other.lt").status_code == 303


def test_hd_missing_does_not_override_an_invited_account(client, login):
    assert login(client, TEACHER_A, hd=None).status_code == 303


def test_lookalike_domain_rejected(client, login):
    assert denied_reason(login(client, "x@evil-school.demo.edu", hd="school.demo.edu")) == "no_account"
    assert denied_reason(login(client, "x@school.demo.edu.evil.com", hd="school.demo.edu")) == "no_account"


def test_unverified_email_rejected(client, login):
    assert denied_reason(login(client, TEACHER_A, email_verified=False)) == "unverified"
    assert denied_reason(login(client, TEACHER_A, email_verified=None)) == "unverified"
    assert denied_reason(login(client, ADMIN, email_verified="false")) == "unverified"


def test_email_verified_string_true_accepted(client, login):
    assert login(client, TEACHER_A, email_verified="true").status_code == 303


def test_email_case_normalized(client, login, db):
    assert login(client, "Alice@SCHOOL.DEMO.EDU").status_code == 303
    assert user_by_email(db, "alice@school.demo.edu") is not None


def test_missing_email_is_oauth_error(client, login):
    assert denied_reason(login(client, TEACHER_A, email="")) == "oauth_error"


def test_oauth_failure_is_oauth_error(client, monkeypatch):
    async def boom(request, oauth):
        raise RuntimeError("state mismatch")
    monkeypatch.setattr(baltcore_auth.google, "fetch_claims", boom)
    r = client.get("/auth/callback?code=x&state=y")
    assert r.status_code == 400 and r.context["reason"] == "auth.denied.oauth_error"


def test_real_callback_without_state_is_oauth_error(client):
    # Unpatched fetch_claims: Authlib finds no state in session -> error, no network call.
    for url in ("/auth/callback?code=x&state=forged", "/auth/callback?error=access_denied"):
        r = client.get(url)
        assert r.status_code == 400 and r.context["reason"] == "auth.denied.oauth_error"


def test_denied_page_is_diary_layout_in_three_languages(client, login):
    for code in ("fr", "lt", "en"):
        client.cookies.set("lang", code)
        r = login(client, "x@gmail.com")
        assert r.template.name == "auth/denied.html"
        assert f'lang="{code}"' in r.text and "Alex" not in r.text      # R6.7: no student label in public
        text = r.context["t"]("auth.denied.no_account")
        assert text != "auth.denied.no_account" and text.replace("'", "&#39;") in r.text


# ---- admin ----------------------------------------------------------------------

def test_admin_signs_in_from_gmail(client, login, db):
    r = login(client, ADMIN)
    assert r.status_code == 303
    r = client.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/admin/projects"
    assert client.get("/admin").status_code == 200
    assert client.get("/admin/teachers").status_code == 200
    assert user_by_email(db, ADMIN) is not None


def test_admin_in_teacher_domain_is_admin_only(settings, login):
    from fastapi.testclient import TestClient
    from app.main import create_app
    app2 = create_app(settings.with_(admin_emails=frozenset({"boss@school.demo.edu"})))
    with TestClient(app2, follow_redirects=False) as c:
        assert login(c, "boss@school.demo.edu").status_code == 303
        assert c.get("/").headers["location"] == "/admin/projects"
        r = c.get("/entries")
        assert r.status_code == 403 and r.context["reason"] == "forbidden"
        assert c.get("/admin").status_code == 200


def test_teacher_cannot_open_admin(teacher):
    for path in ("/admin", "/admin/teachers", "/admin/export.csv", "/admin/export.xlsx", "/admin/settings"):
        r = teacher.get(path)
        assert r.status_code == 403, path
    assert teacher.get("/admin").context["reason"] == "forbidden"


def test_teacher_cannot_use_teacher_admin_actions(teacher, db):
    acc = account_by_email(db, TEACHER_A)
    token = csrf(teacher)
    for action in ("block", "unblock", "resend", "link"):
        r = teacher.post(f"/admin/teachers/{acc.id}/{action}", data={"csrf_token": token})
        assert r.status_code == 403, action
    assert teacher.post("/admin/teachers/invite", data={"csrf_token": token, "list": "z@school.demo.edu",
                                                        "lang": "fr"}).status_code == 403
    assert teacher.post("/admin/settings/login", data={"csrf_token": token}).status_code == 403
    assert not account_by_email(db, TEACHER_A).blocked
    assert account_by_email(db, "z@school.demo.edu") is None


def test_admin_cannot_open_teacher_pages(admin):
    assert admin.get("/entries").status_code == 403
    assert admin.get("/entries/new").status_code == 403


# ---- anonymous ------------------------------------------------------------------

# the /admin* pages: tests/test_admin5_access_misc.py::test_anonymous_redirected_to_login
@pytest.mark.parametrize("path", ["/entries", "/entries/new", "/entries/1/edit"])
def test_anonymous_redirected_home(client, path):
    r = client.get(path)
    assert r.status_code == 303 and r.headers["location"] == "/"


@pytest.mark.parametrize("path", ["/fill/1", "/entries/1", "/entries/1/delete", "/admin/teachers/1/block",
                                  "/admin/teachers/invite", "/admin/teachers/1/link", "/admin/settings/login"])
def test_anonymous_post_redirected_home(client, path):
    r = client.post(path, data={"csrf_token": "x"})
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_account_page_anonymous_redirects_to_login(client):
    r = client.get("/auth/account")
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_forged_session_cookie_ignored(client):
    client.cookies.set("session", "eyJ1aWQiOiAxfQ==.forged.sig")
    r = client.get("/entries")
    assert r.status_code == 303


# ---- blocking (state lives in the package account) -------------------------------

def test_blocked_user_rejected_on_next_request_and_at_login(teacher, admin, login, db, new_client):
    acc = account_by_email(db, TEACHER_A)
    assert teacher.get("/entries").status_code == 200
    r = admin.post(f"/admin/teachers/{acc.id}/block", data={"csrf_token": csrf(admin)})
    assert r.status_code == 303 and r.headers["location"] == "/admin/teachers"
    assert account_by_email(db, TEACHER_A).blocked
    assert user_by_email(db, TEACHER_A).blocked is False      # users.blocked is no longer written

    r = teacher.get("/entries")
    assert r.status_code == 303 and r.headers["location"] == "/"   # session rejected
    assert "auth_uid" not in session_data(teacher)
    assert teacher.get("/").template.name == "auth/login.html"

    fresh = new_client()
    assert denied_reason(login(fresh, TEACHER_A)) == "blocked"
    assert "auth_uid" not in session_data(fresh)

    r = admin.post(f"/admin/teachers/{acc.id}/unblock", data={"csrf_token": csrf(admin)})
    assert r.status_code == 303
    assert login(fresh, TEACHER_A).status_code == 303
    assert fresh.get("/entries").status_code == 200


def test_blocked_user_post_rejected(teacher, admin, db):
    acc = account_by_email(db, TEACHER_A)
    token = csrf(teacher)
    admin.post(f"/admin/teachers/{acc.id}/block", data={"csrf_token": csrf(admin)})
    from tests.conftest import legacy_fill_path
    path = legacy_fill_path(teacher)
    r = teacher.post(path, data={"mood": "3", "incident": "no", "csrf_token": token})
    assert r.status_code == 303 and r.headers["location"] == "/"
    db.expire_all()
    from app.db import Entry
    assert db.query(Entry).count() == 0


def test_legacy_users_blocked_column_is_ignored(teacher, db):
    u = user_by_email(db, TEACHER_A)
    u.blocked = True
    db.commit()
    assert teacher.get("/entries").status_code == 200


def test_deleted_account_session_becomes_anonymous(teacher, db):
    acc = account_by_email(db, TEACHER_A)
    db.delete(acc)
    db.commit()
    assert teacher.get("/entries").status_code == 303


def test_missing_diary_user_is_recreated_from_account(teacher, db):
    from app.db import User
    db.delete(user_by_email(db, TEACHER_A))
    db.commit()
    assert teacher.get("/entries").status_code == 200
    assert isinstance(user_by_email(db, TEACHER_A), User)


# ---- on_login: diary users row ---------------------------------------------------

def test_on_login_upserts_diary_user(client, login, db):
    login(client, TEACHER_A, name="A1")
    u1 = user_by_email(db, TEACHER_A)
    assert u1.name == "A1"
    first_seen, last_seen = u1.first_seen, u1.last_seen
    acc = account_by_email(db, TEACHER_A)
    acc.name = "A2"
    db.commit()
    login(client, TEACHER_A, name="ignored")
    u2 = user_by_email(db, TEACHER_A)
    assert u2.id == u1.id and u2.name == "A2" and u2.first_seen == first_seen and u2.last_seen >= last_seen


# ---- logout / redirects ----------------------------------------------------------

def test_logout_requires_csrf_and_clears_session(teacher):
    assert teacher.post("/auth/logout", data={}).status_code == 403
    assert teacher.post("/auth/logout", data={"csrf_token": "wrong"}).status_code == 403
    assert teacher.post("/auth/logout", data={"csrf_token": csrf(teacher)}).status_code == 403  # diary token
    assert teacher.get("/entries").status_code == 200
    r = teacher.post("/auth/logout", data={"csrf_token": auth_csrf(teacher)})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert teacher.get("/entries").status_code == 303


def test_old_logout_route_removed(teacher):
    assert teacher.post("/logout", data={"csrf_token": csrf(teacher)}).status_code in (404, 405)


def test_logout_form_in_app_bar_posts_to_package(teacher):
    r = teacher.get("/entries")
    token = session_data(teacher)["auth_csrf"]
    assert 'action="/auth/logout"' in r.text and f'value="{token}"' in r.text


def test_diary_and_package_csrf_tokens_do_not_mix(teacher):
    teacher.get("/entries")
    sess = session_data(teacher)
    assert sess["csrf"] and sess["auth_csrf"] and sess["csrf"] != sess["auth_csrf"]
    from tests.conftest import post_entry
    assert post_entry(teacher, token=sess["auth_csrf"]).status_code == 403   # package token on a diary form
    assert post_entry(teacher).status_code == 303


def test_old_login_url_redirects_to_google_start(client, teacher):
    for c in (client, teacher):
        r = c.get("/login")
        assert r.status_code == 302 and r.headers["location"] == "/auth/google"


def test_google_start_redirects_with_state_nonce_and_registered_callback(app, client):
    # Pre-seed provider metadata so Authlib does not fetch it from the network.
    app.state.auth.oauth.google.server_metadata.update({
        "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_endpoint": "https://oauth2.googleapis.com/token",
        "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
        "issuer": "https://accounts.google.com",
        "_loaded_at": 1,
    })
    r = client.get("/auth/google")
    assert r.status_code == 302
    loc = urlparse(r.headers["location"])
    assert loc.netloc == "accounts.google.com"
    q = parse_qs(loc.query)
    assert q["redirect_uri"] == ["http://testserver/auth/callback"]
    assert q["client_id"] == ["test-client-id"]
    assert "openid" in q["scope"][0] and "email" in q["scope"][0]
    assert q["state"][0] and q["nonce"][0]
    assert any(k.startswith("_state_google_") for k in session_data(client))


def test_session_fixation_prevented(client, login):
    client.get("/auth/forgot")
    before = session_data(client)["auth_csrf"]
    login(client, TEACHER_A)
    assert "auth_csrf" not in session_data(client) or session_data(client)["auth_csrf"] != before
    t1 = csrf(client)
    client.post("/auth/logout", data={"csrf_token": auth_csrf(client)})
    login(client, TEACHER_A)
    assert csrf(client) != t1


def test_logout_revokes_copied_session_cookie(teacher):
    teacher.get("/entries")
    cookie = teacher.cookies.get("session")
    assert cookie
    teacher.post("/auth/logout", data={"csrf_token": auth_csrf(teacher)})
    teacher.cookies.set("session", cookie)  # replay the pre-logout cookie
    r = teacher.get("/entries", follow_redirects=False)
    assert r.status_code in (302, 303, 307)
