"""Round 4 (SPEC R4.1–R4.9): baltcore-auth wiring, migration, Google toggle, Enseignants page, invitation mail,
settings card, account link, privacy texts. Google is mocked; mails are captured; no network."""
from __future__ import annotations

import json
import re
from datetime import datetime

import pytest
from baltcore_auth import Account, altcha
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import APP_DIR
from app.db import User
from tests.conftest import (ADMIN, TEACHER_A, TEACHER_B, account_by_email, add_entry, auth_csrf, csrf,
                            session_data, user_by_email)

MAIL_FROM = "diary@example.org"


def catalog(code):
    with open(APP_DIR / "i18n" / f"{code}.json", encoding="utf-8") as fh:
        out = json.load(fh)
    for path in sorted((APP_DIR / "i18n").glob(f"r7*_{code}.json")):
        out.update(json.loads(path.read_text(encoding="utf-8")))
    return out


def html(text: str) -> str:
    return text.replace("'", "&#39;")


@pytest.fixture
def settings(settings):
    return settings.with_(smtp_user="smtp-user", smtp_password="smtp-pass", mail_from=MAIL_FROM)


@pytest.fixture
def outbox(app):
    sent = []

    def capture(settings, msg):
        sent.append(msg)

    app.state.mail_sender = capture
    return sent


def mail_parts(msg):
    text = msg.get_body(("plain",)).get_content()
    body = msg.get_body(("html",)).get_content()
    return text, body


def captcha(client: TestClient) -> str:
    ch = client.get("/auth/altcha/challenge").json()
    return altcha.encode_payload(ch, altcha.solve(ch))


def invite(admin, text: str, lang: str = "fr"):
    return admin.post("/admin/teachers/invite", data={"csrf_token": csrf(admin), "list": text, "lang": lang})


def open_link(client: TestClient, link: str):
    """One-time link: GET /auth/<purpose>/<token> keeps the token in the session and 303s to the token-less form."""
    path = link.replace("http://testserver", "")
    r = client.get(path)
    if r.status_code != 303:
        return r
    purpose = path.split("/")[2]
    assert r.headers["location"] == f"/auth/{purpose}" and r.headers["cache-control"] == "no-store"
    assert "auth_link" in session_data(client)
    return client.get(r.headers["location"])


def link_in(text: str) -> str:
    m = re.search(r"http://testserver/auth/(?:invite|reset)/[A-Za-z0-9_\-]+", text)
    assert m, text
    return m.group(0)


# ---------------------------------------------------------------- R4.1 wiring

def test_auth_config_per_spec(app, settings):
    cfg = app.state.auth.config
    assert cfg.allowed_domains == ("school.demo.edu",)
    assert cfg.enforce_domains is False
    assert not cfg.privileged_emails(ADMIN) and not cfg.privileged_emails(TEACHER_A)
    assert cfg.google_always_allowed(ADMIN) and not cfg.google_always_allowed(TEACHER_A)
    assert cfg.google_hosted_domain == "" and cfg.google_creates_accounts is False
    assert cfg.signup_enabled is False and cfg.google_callback_path == "/auth/callback"
    assert cfg.base_template == "base.html" and cfg.login_path == "/"
    assert cfg.base_url == "http://testserver"
    assert not hasattr(cfg, "cookie_secure")                  # removed from the package; diary keeps its own
    assert cfg.mail_from == f"Journal de suivi <{MAIL_FROM}>"
    assert cfg.google_enabled() is True                       # default "1"


def test_signup_disabled(client):
    assert client.get("/auth/signup").status_code == 404


def test_send_mail_without_smtp_logs_and_reports_failure(settings, admin_factory):
    """SMTP not configured: invitations are created, the mail failure is reported, nothing crashes."""
    admin, app = admin_factory(settings.with_(smtp_user="", smtp_password="", mail_from=""))
    r = invite(admin, "new@school.demo.edu; New Teacher")
    assert r.status_code == 200
    res = r.context["result"]
    assert res["sent"] == [] and res["mail_failed"] == ["new@school.demo.edu"]
    assert "new@school.demo.edu" in r.text and html(catalog("fr")["teachers.result_mail_failed"].split("{")[0]) in r.text
    with app.state.sessionmaker() as db:
        assert db.scalar(select(Account).where(Account.email == "new@school.demo.edu")).status == "invited"


@pytest.fixture
def admin_factory(login):
    """Admin client on a separately configured app."""
    made = []

    def make(cfg_settings):
        from app.main import create_app
        a = create_app(cfg_settings)
        c = TestClient(a, follow_redirects=False)
        made.append(c)
        assert login(c, ADMIN, name="Alex Morgan").status_code == 303
        return c, a

    yield make
    for c in made:
        c.close()


# ---------------------------------------------------------------- R4.2 login page

def test_login_page_for_anonymous(client):
    r = client.get("/")
    assert r.status_code == 200 and r.template.name == "auth/login.html"
    assert r.context["user"] is None
    fr = catalog("fr")
    for key in ("auth.login.intro", "auth.login.or_email", "login.fact_account", "login.tagline",
                "r7c.user.login_notice"):
        assert html(fr[key]) in r.text, key
    assert 'placeholder="vous@exemple.com"' in r.text               # R6.7: parents / readers use any address
    assert 'href="/auth/google"' in r.text                       # Google button (toggle on)
    assert "Alex" not in r.text and 'href="/privacy"' in r.text      # R6.7: label only after login
    assert 'href="/lang/lt"' in r.text                           # diary language switcher
    assert '<link rel="stylesheet" href="/auth/static/auth.css">' in r.text   # head_extra block
    assert '<script src="/auth/static/altcha.js" defer></script>' in r.text
    assert 'action="/auth/login"' in r.text and "data-altcha-form" in r.text


@pytest.mark.parametrize("code", ["fr", "lt", "en"])
def test_login_page_languages(client, code):
    client.cookies.set("lang", code)
    r = client.get("/")
    cat = catalog(code)
    assert f'lang="{code}"' in r.text
    for key in ("auth.login.intro", "auth.login.or_email", "login.fact_account"):
        assert html(cat[key]) in r.text, (code, key)


def test_brand_fact_reads_school_account_in_three_languages():
    # R6.7: all roles (school or personal account)
    assert catalog("fr")["login.fact_account"] == "Connexion avec votre compte de l'école ou personnel"
    assert "Google" not in catalog("lt")["login.fact_account"] + catalog("en")["login.fact_account"]


def test_auth_pages_use_diary_texts(client):
    fr = catalog("fr")
    r = client.get("/auth/forgot")
    assert r.status_code == 200 and html(fr["auth.forgot.intro"]) in r.text
    assert "is-login" in r.text and "Alex" not in r.text             # R6.7


def test_static_assets_and_csp_unchanged(client):
    assert client.get("/auth/static/altcha.js").status_code == 200
    assert client.get("/auth/static/auth.css").status_code == 200
    csp = client.get("/").headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp


def test_password_login_end_to_end(client, app, db):
    """An active teacher with a password signs in with e-mail + password + ALTCHA."""
    svc = app.state.auth
    acc = Account(email=TEACHER_A, name="Alice Martin", lang="fr", status="active", created_at=datetime(2026, 1, 1))
    db.add(acc)
    db.commit()
    svc.set_password(db, acc, "correct horse battery 9")
    db.commit()
    r = client.post("/auth/login", data={"csrf_token": auth_csrf(client), "email": TEACHER_A,
                                         "password": "wrong password 123", "altcha": captcha(client)})
    assert r.status_code == 401 and "E-mail ou mot de passe incorrect." in r.text
    r = client.post("/auth/login", data={"csrf_token": auth_csrf(client), "email": TEACHER_A,
                                         "password": "correct horse battery 9", "altcha": captcha(client)})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert client.get("/").headers["location"] == "/entries"
    assert client.get("/entries").status_code == 200
    u = user_by_email(db, TEACHER_A)
    assert u is not None and u.name == "Alice Martin"            # on_login upsert


def test_admin_with_a_password_can_sign_in(client, app, db):
    """Administrators may use a password (owner: password + Google, app/main.py AuthConfig google_always)."""
    svc = app.state.auth
    acc = db.scalar(select(Account).where(Account.email == ADMIN))
    assert acc is not None                                   # created at start-up (ownership.ensure_owner_account)
    acc.status = "active"                                    # as after the one-time set-password link
    svc.set_password(db, acc, "owner horse battery 7")
    db.commit()
    r = client.post("/auth/login", data={"csrf_token": auth_csrf(client), "email": ADMIN,
                                         "password": "wrong password 123", "altcha": captcha(client)})
    assert r.status_code == 401
    r = client.post("/auth/login", data={"csrf_token": auth_csrf(client), "email": ADMIN,
                                         "password": "owner horse battery 7", "altcha": captcha(client)})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert client.get("/admin/projects").status_code == 200


# ---------------------------------------------------------------- Google toggle (R4.1, R4.2, R4.6)

def set_toggle(admin, on: bool):
    data = {"csrf_token": csrf(admin)}
    if on:
        data["google_login_enabled"] = "1"
    return admin.post("/admin/settings/login", data=data)


def test_toggle_off_hides_button_refuses_teachers_admin_still_works(admin, client, login, new_client, db):
    r = set_toggle(admin, False)
    assert r.status_code == 303 and r.headers["location"] == "/admin/settings"
    page = client.get("/")
    assert 'href="/auth/google"' not in page.text
    assert html(catalog("fr")["auth.login.or_email"]) not in page.text
    assert page.context["auth"]["google_available"] is False

    t = new_client()
    r = login(t, TEACHER_A)
    assert r.status_code == 403 and r.context["reason"] == "auth.denied.google_disabled"
    assert account_by_email(db, TEACHER_A) is not None

    a2 = new_client()
    assert login(a2, ADMIN).status_code == 303                   # admin bookmark /auth/google keeps working
    assert a2.get("/").headers["location"] == "/admin/projects"

    set_toggle(admin, True)
    assert 'href="/auth/google"' in client.get("/").text
    assert login(new_client(), TEACHER_A).status_code == 303


def test_toggle_requires_csrf(admin, db):
    from app import auth as diary_auth
    assert admin.post("/admin/settings/login", data={}).status_code == 403
    assert admin.post("/admin/settings/login", data={"csrf_token": auth_csrf(admin)}).status_code == 403
    assert diary_auth.google_login_enabled(db) is True


def test_settings_card_mockup_12(admin, db):
    fr = catalog("fr")
    r = admin.get("/admin/settings")
    text = r.text
    assert text.index("Connexion") < text.index(html(fr["settings.label_h"]))   # first card
    for key in ("settings.login_password", "settings.login_always",
                "settings.login_google", "settings.login_on"):
        assert html(fr[key]) in text, key
    assert "Chaque compte invité depuis la page Membres" in text
    assert "Les comptes de l’école peuvent utiliser Google sur le domaine @school.demo.edu" in text
    assert "Protection anti-robot" in text
    assert 'class="switch on locked" aria-hidden="true"' in text
    assert re.search(r'<input type="checkbox" class="switch" role="switch" name="google_login_enabled" '
                     r'value="1"[^>]*checked>', text)
    assert "<script" not in text.split("</head>")[1]          # no JS on the page
    set_toggle(admin, False)
    text = admin.get("/admin/settings").text
    assert html(fr["settings.login_off"]) in text
    assert not re.search(r'name="google_login_enabled" value="1"[^>]*checked', text)
    from app.db import Setting
    db.expire_all()
    assert db.get(Setting, "google_login_enabled").value == "0"


# ---------------------------------------------------------------- R4.4 migration

def test_startup_migration_creates_accounts(settings, login):
    from app.main import create_app
    from app.db import make_sessionmaker
    sm = make_sessionmaker(settings.database_path)
    with sm() as db:
        db.add_all([
            User(email=TEACHER_A, name="Alice Old", first_seen=datetime(2026, 1, 1), last_seen=datetime(2026, 1, 5)),
            User(email=TEACHER_B, name="Bob Old", first_seen=datetime(2026, 1, 2), last_seen=datetime(2026, 1, 3),
                 blocked=True),
            User(email=ADMIN, name="Alex Morgan", first_seen=datetime(2026, 1, 1), last_seen=datetime(2026, 1, 1)),
        ])
        db.commit()
    sm.kw["bind"].dispose()

    app = create_app(settings)
    with app.state.sessionmaker() as db:
        accs = {a.email: a for a in db.scalars(select(Account)).all()}
        assert set(accs) == {TEACHER_A, TEACHER_B, ADMIN}
        a = accs[TEACHER_A]
        assert (a.status, a.blocked, a.name, a.lang, a.password_hash, a.google_sub) == \
            ("active", False, "Alice Old", "fr", None, None)
        assert accs[TEACHER_B].blocked is True and accs[TEACHER_B].name == "Bob Old"
    app.state.sessionmaker.kw["bind"].dispose()

    app2 = create_app(settings)                               # idempotent: nothing duplicated
    with app2.state.sessionmaker() as db:
        assert len(db.scalars(select(Account)).all()) == 3
    with TestClient(app2, follow_redirects=False) as c:
        # migrated active teacher signs in with Google: sub linked to the migrated account
        assert login(c, TEACHER_A).status_code == 303
        assert c.get("/entries").status_code == 200
        with app2.state.sessionmaker() as db:
            assert db.scalar(select(Account).where(Account.email == TEACHER_A)).google_sub == "sub-" + TEACHER_A
        # migrated blocked teacher is refused
        c2 = TestClient(app2, follow_redirects=False)
        r = login(c2, TEACHER_B)
        assert r.status_code == 403 and r.context["reason"] == "auth.denied.blocked"
        c2.close()


def test_startup_migration_lowercases_and_merges_case_duplicates(settings, login):
    """Legacy users rows whose e-mails differ only by case are merged into one lower-case row (entries repointed,
    duplicate deleted); single mixed-case rows are lower-cased; one account each; idempotent."""
    from app.main import create_app
    from app.db import Entry, make_sessionmaker
    sm = make_sessionmaker(settings.database_path)
    with sm() as db:
        a_mixed = User(email="Alice@SCHOOL.DEMO.EDU", name="Alice M", first_seen=datetime(2026, 1, 3),
                       last_seen=datetime(2026, 2, 1))
        a_lower = User(email=TEACHER_A, name="", first_seen=datetime(2026, 1, 5), last_seen=datetime(2026, 1, 6))
        c_upper = User(email="CAROL@school.demo.edu", name="Carol", first_seen=datetime(2026, 1, 2),
                       last_seen=datetime(2026, 1, 2), blocked=True)
        c_mixed = User(email="Carol@school.demo.edu", name="Carol 2", first_seen=datetime(2026, 1, 4),
                       last_seen=datetime(2026, 3, 1))
        b_upper = User(email="BOB@SCHOOL.DEMO.EDU", name="Bob", first_seen=datetime(2026, 1, 1),
                       last_seen=datetime(2026, 1, 1))
        db.add_all([a_mixed, a_lower, c_upper, c_mixed, b_upper])
        db.flush()
        for u, n in ((a_mixed, 2), (a_lower, 1), (c_upper, 1), (c_mixed, 1), (b_upper, 1)):
            for i in range(n):
                db.add(Entry(user_id=u.id, created_at=datetime(2026, 1, 10, 10, i),
                             updated_at=datetime(2026, 1, 10, 10, i), answers={}))
        db.commit()
        a_lower_id, c_upper_id, b_id = a_lower.id, c_upper.id, b_upper.id
    sm.kw["bind"].dispose()

    for _ in range(2):                                        # second start: nothing changes
        app = create_app(settings)
        with app.state.sessionmaker() as db:
            users = {u.email: u for u in db.scalars(select(User)).all()}
            assert set(users) == {TEACHER_A, "carol@school.demo.edu", "bob@school.demo.edu"}
            alice, carol, bob = users[TEACHER_A], users["carol@school.demo.edu"], users["bob@school.demo.edu"]
            assert alice.id == a_lower_id                     # the row already in lower case survives
            assert alice.name == "Alice M"                    # empty name filled from the duplicate
            assert (alice.first_seen, alice.last_seen) == (datetime(2026, 1, 3), datetime(2026, 2, 1))
            assert carol.id == c_upper_id and carol.blocked   # none lower-case: oldest row survives
            assert carol.last_seen == datetime(2026, 3, 1)
            assert bob.id == b_id
            counts = dict(db.execute(select(Entry.user_id, func.count(Entry.id)).group_by(Entry.user_id)).all())
            assert counts == {alice.id: 3, carol.id: 2, bob.id: 1}
            accs = {a.email: a for a in db.scalars(select(Account)).all()}
            assert set(accs) == set(users) | {ADMIN}
            assert accs["carol@school.demo.edu"].blocked is True and accs["bob@school.demo.edu"].name == "Bob"
        app.state.sessionmaker.kw["bind"].dispose()

    with TestClient(app, follow_redirects=False) as c:       # mixed-case Google e-mail finds the merged user
        assert login(c, "ALICE@school.demo.edu").status_code == 303
        r = c.get("/entries")
        assert r.status_code == 200
        assert len(r.context["rows"]) == 3
        assert "Mes réponses" in r.text


DIARY_DENIALS = {
    "fr": {
        "domain": "Ce compte Google n'est pas un compte de l'école. Connectez-vous avec votre adresse de l'école.",
        "unverified": "L'adresse e-mail de ce compte Google n'est pas vérifiée.",
        "blocked": "Ce compte est bloqué. Contactez l'administrateur.",
        "oauth_error": "La connexion avec Google a échoué. Veuillez réessayer.",
    },
    "lt": {
        "domain": "Ši „Google“ paskyra nėra mokyklos paskyra. Prisijunkite naudodami mokyklos el. pašto adresą.",
        "unverified": "Šios „Google“ paskyros el. pašto adresas nepatvirtintas.",
        "blocked": "Ši paskyra užblokuota. Kreipkitės į administratorių.",
        "oauth_error": "Nepavyko prisijungti per „Google“. Bandykite dar kartą.",
    },
    "en": {
        "domain": "This Google account is not a school account. Sign in with your school address.",
        "unverified": "The email address of this Google account is not verified.",
        "blocked": "This account is blocked. Contact the administrator.",
        "oauth_error": "Signing in with Google failed. Please try again.",
    },
}


@pytest.mark.parametrize("code", ["fr", "lt", "en"])
def test_google_denials_keep_diary_wording(code):
    """The diary overrides the package denial texts with its pre-round-4 wording (and own texts for the new
    reasons google_disabled / no_account)."""
    from baltcore_auth import Auth
    cat, pkg = catalog(code), Auth.i18n_catalogs()[code]
    for reason, text in DIARY_DENIALS[code].items():
        assert cat[f"auth.denied.{reason}"] == text
    for reason in ("google_disabled", "no_account"):
        key = f"auth.denied.{reason}"
        assert cat[key] and cat[key] != pkg[key]
    assert pkg["auth.denied.domain"] != cat["auth.denied.domain"]   # really an override


@pytest.mark.parametrize("code", ["fr", "lt", "en"])
def test_denial_pages_render_diary_wording(client, login, admin, new_client, code):
    c = new_client()
    c.cookies.set("lang", code)
    r = login(c, "x@gmail.com")
    assert r.context["reason"] == "auth.denied.no_account"
    assert html(catalog(code)["auth.denied.no_account"]) in r.text
    set_toggle(admin, False)
    c2 = new_client()
    c2.cookies.set("lang", code)
    r = login(c2, TEACHER_A)
    assert r.context["reason"] == "auth.denied.google_disabled"
    assert html(catalog(code)["auth.denied.google_disabled"]) in r.text


def test_old_sessions_are_invalidated(client, teacher):
    """Pre-round-4 session keys (uid / sv) no longer sign anyone in."""
    from itsdangerous import TimestampSigner
    import base64
    from tests.conftest import SECRET
    payload = base64.b64encode(json.dumps({"uid": 1, "sv": 0, "csrf": "x"}).encode())
    client.cookies.set("session", TimestampSigner(SECRET).sign(payload).decode())
    r = client.get("/entries")
    assert r.status_code == 303 and r.headers["location"] == "/"


# ---------------------------------------------------------------- R4.5 Enseignants

def test_invite_import_result(admin, outbox, db):
    add_entry(db, "alex.rivera@school.demo.edu", datetime(2026, 1, 1, 10), {}, name="Alex Rivera")
    text = ("sam.lee@school.demo.edu; Sam Lee\n"
            "alex.rivera@school.demo.edu, Alex Rivera\n"
            "\n"
            "casey.brown@school.demo.edu\tCasey Brown\n"
            "anna.k@gmail.com; Anna K\n"
            "not-an-email\n"
            f"{ADMIN}\n"
            "SAM.LEE@school.demo.edu; dup\n"
            "jordan@school.demo.edu")
    r = invite(admin, text, "lt")
    assert r.status_code == 200 and r.template.name == "admin_teachers.html"
    res = r.context["result"]
    assert res["sent"] == ["sam.lee@school.demo.edu", "casey.brown@school.demo.edu",
                           "anna.k@gmail.com", "jordan@school.demo.edu"]
    assert res["existing"] == ["alex.rivera@school.demo.edu", ADMIN]
    assert res["rejected"] == [{"line": 6, "value": "not-an-email", "reason": "invalid_email"}]
    assert res["mail_failed"] == []
    # rendered like mockup 11 (FR UI)
    assert '<div class="alert ok import-result" role="status">' in r.text
    assert "4 invitations envoyées." in r.text
    assert "alex.rivera@school.demo.edu" in r.text and ADMIN in r.text
    assert "Ligne 6 ignorée : « not-an-email »" in r.text
    assert '<textarea id="invite-list" name="list"' in r.text and "sam.lee@school.demo.edu; Sam Lee</textarea>" \
        not in r.text                                            # list cleared after import
    assert re.search(r'<option value="lt" selected>', r.text)  # chosen mail language kept
    # mails: one per new account, in the chosen language
    assert sorted(m["To"] for m in outbox) == sorted(res["sent"])
    casey = account_by_email(db, "casey.brown@school.demo.edu")
    assert (casey.status, casey.name, casey.lang) == ("invited", "Casey Brown", "lt")
    rows = {t["email"]: t for t in r.context["teachers"]}
    assert rows["casey.brown@school.demo.edu"]["status"] == "invited"
    until = rows["casey.brown@school.demo.edu"]["invite_expires"].strftime("%d.%m")
    assert f"Invité · jusqu&#39;au {until}" in r.text and f'title="Lien valable jusqu&#39;au {until}"' in r.text


@pytest.mark.parametrize("n,expected", [(1, "1 invitation envoyée."), (2, "2 invitations envoyées.")])
def test_import_result_title_plural(admin, outbox, n, expected):
    r = invite(admin, "\n".join(f"t{i}@school.demo.edu" for i in range(n)))
    assert expected in r.text


def test_import_result_title_plural_lt(admin, outbox):
    admin.cookies.set("lang", "lt")
    assert "Išsiųsti 2 kvietimai." in invite(admin, "a1@school.demo.edu\na2@school.demo.edu").text
    assert "Išsiųsta 10 kvietimų." in invite(admin, "\n".join(f"b{i}@school.demo.edu" for i in range(10))).text
    assert "Išsiųstas 1 kvietimas." in invite(admin, "c1@school.demo.edu").text


def test_import_nothing_sent_is_warning(admin, outbox):
    r = invite(admin, "anna.k@gmail.com")
    assert '<div class="alert ok import-result" role="status">' in r.text
    assert "1 invitation envoyée." in r.text
    assert [m["To"] for m in outbox] == ["anna.k@gmail.com"]


def test_invite_validation(admin, outbox, db):
    r = invite(admin, "   \n ")
    assert r.status_code == 422 and r.context["errors"] == {"list": "error.required"}
    r = invite(admin, "x@school.demo.edu", lang="de")
    assert r.status_code == 422 and r.context["errors"] == {"lang": "error.invalid"}
    assert account_by_email(db, "x@school.demo.edu") is None
    r = admin.post("/admin/teachers/invite", data={"list": "x@school.demo.edu", "lang": "fr"})
    assert r.status_code == 403
    assert outbox == []


def test_invite_mail_matches_mockup_5(admin, outbox, db):
    invite(admin, "sam.lee@school.demo.edu; Sam Lee")
    (msg,) = outbox
    assert msg["Subject"] == "Votre accès au journal de suivi"
    assert msg["From"] == f"Journal de suivi <{MAIL_FROM}>"
    text, body = mail_parts(msg)
    assert "Votre accès au journal de suivi</div>" in body
    assert "Bonjour Sam Lee," in body
    assert ("L&#39;administrateur vous invite à remplir le journal de suivi du comportement de "
            "<strong>Alex Martin, 4ème</strong>. Cliquez sur le bouton pour créer votre mot de passe. "
            "Le lien est valable 7 jours et ne fonctionne qu&#39;une fois.") in body
    assert ">Créer mon mot de passe</a>" in body
    assert "Votre identifiant : sam.lee@school.demo.edu<br>Adresse du journal : http://testserver" in body
    assert "Si vous ne connaissez pas ce journal, ignorez ce message." in body
    assert "Journal de suivi &middot; testserver &middot; © 2026 Baltcore" in body
    assert "Alex Martin, 4ème. Cliquez sur le bouton" in text and "Adresse du journal : http://testserver" in text
    link = link_in(body)
    assert link.startswith("http://testserver/auth/invite/") and link in text


def test_invite_mail_uses_current_student_label_and_language(admin, outbox, db):
    from app import qstore
    qstore.set_setting(db, qstore.STUDENT_LABEL_KEY, "Alex P., 5ème")
    db.commit()
    invite(admin, "a@school.demo.edu; A B", lang="lt")
    invite(admin, "b@school.demo.edu; B C", lang="en")
    lt, en = outbox
    assert lt["Subject"] == catalog("lt")["auth.mail.invite.subject"]
    assert "<strong>Alex P., 5ème</strong>" in mail_parts(lt)[1] and "7 dienas" in mail_parts(lt)[1]
    assert en["Subject"] == "Your access to the follow-up diary"
    assert "<strong>Alex P., 5ème</strong>" in mail_parts(en)[1] and "7 days" in mail_parts(en)[1]


def test_invitation_flow_to_first_entry(admin, outbox, new_client, db):
    invite(admin, "sam.lee@school.demo.edu; Sam Lee")
    link = link_in(mail_parts(outbox[0])[1]).replace("http://testserver", "")
    t = new_client()
    r = open_link(t, link)
    fr = catalog("fr")
    assert r.status_code == 200 and html(fr["auth.invite.intro"]) in r.text and "Sam Lee" in r.text
    assert link.split("/")[-1] not in r.text                   # token never in the form page
    r = t.post("/auth/invite", data={"csrf_token": auth_csrf(t), "password": "Tilleul-Vilnius-2026",
                           "confirm": "Tilleul-Vilnius-2026"})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert t.get("/").headers["location"] == "/entries"
    from tests.conftest import post_entry
    assert post_entry(t).status_code == 303
    u = user_by_email(db, "sam.lee@school.demo.edu")
    assert u.name == "Sam Lee"
    rows = {x["email"]: x for x in admin.get("/admin/teachers").context["teachers"]}
    assert rows["sam.lee@school.demo.edu"]["status"] == "active"
    assert rows["sam.lee@school.demo.edu"]["methods"] == {"password"} and rows["sam.lee@school.demo.edu"]["entry_count"] == 1
    assert open_link(t, link).status_code == 410               # one-time
    assert t.get("/auth/invite").status_code == 410


def test_new_link_shown_once_and_old_link_dies(admin, outbox, new_client, db):
    invite(admin, "alex.rivera@school.demo.edu; Alex Rivera")
    old = link_in(mail_parts(outbox[0])[1]).replace("http://testserver", "")
    acc = account_by_email(db, "alex.rivera@school.demo.edu")
    r = admin.post(f"/admin/teachers/{acc.id}/link", data={"csrf_token": csrf(admin)})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    url = r.context["link"]["url"]
    assert url.startswith("http://testserver/auth/invite/") and f'value="{url}"' in r.text
    assert "Nouveau lien pour Alex Rivera</span> — valable 7 jours. Il ne sera plus affiché : copiez-le " \
           "maintenant. L&#39;ancien lien ne fonctionne plus." in r.text
    assert '<div class="alert warn" role="status">' in r.text
    assert len(outbox) == 1                                    # no mail for a hand-over link
    # shown once: never stored, not on the next page view
    page = admin.get("/admin/teachers")
    assert url not in page.text and page.context["link"] is None
    t = new_client()
    assert open_link(t, old).status_code == 410
    assert open_link(t, url).status_code == 200


def test_new_link_for_active_password_account_is_reset_link(admin, app, db, new_client):
    acc = Account(email=TEACHER_A, name="Alice", lang="fr", status="active", created_at=datetime(2026, 1, 1))
    db.add(acc)
    db.commit()
    r = admin.post(f"/admin/teachers/{acc.id}/link", data={"csrf_token": csrf(admin)})
    url = r.context["link"]["url"]
    assert url.startswith("http://testserver/auth/reset/")
    r = open_link(new_client(), url)
    assert r.status_code == 200 and r.context["mode"] == "reset"


def test_resend_invite(admin, outbox, db, new_client):
    invite(admin, "casey@school.demo.edu; Casey K")
    first = link_in(mail_parts(outbox[0])[1]).replace("http://testserver", "")
    acc = account_by_email(db, "casey@school.demo.edu")
    r = admin.post(f"/admin/teachers/{acc.id}/resend", data={"csrf_token": csrf(admin)})
    assert r.status_code == 303 and r.headers["location"] == "/admin/teachers"
    assert len(outbox) == 2
    second = link_in(mail_parts(outbox[1])[1]).replace("http://testserver", "")
    t = new_client()
    assert open_link(t, first).status_code == 410 and open_link(t, second).status_code == 200


def test_resend_failure_is_shown(admin, app, outbox, db):
    invite(admin, "casey@school.demo.edu; Casey K")
    acc = account_by_email(db, "casey@school.demo.edu")

    def down(settings, msg):
        raise OSError("smtp down")

    app.state.mail_sender = down
    r = admin.post(f"/admin/teachers/{acc.id}/resend", data={"csrf_token": csrf(admin)})
    assert r.status_code == 200 and r.context["notice"] == {"kind": "mail_failed", "email": "casey@school.demo.edu"}
    assert '<div class="alert danger" role="alert">' in r.text and "casey@school.demo.edu" in r.text


def test_resend_refused_for_active_and_blocked(admin, db, teacher):
    acc = account_by_email(db, TEACHER_A)
    assert admin.post(f"/admin/teachers/{acc.id}/resend", data={"csrf_token": csrf(admin)}).status_code == 403
    admin.post(f"/admin/teachers/{acc.id}/block", data={"csrf_token": csrf(admin)})
    for action in ("resend", "link"):
        assert admin.post(f"/admin/teachers/{acc.id}/{action}",
                          data={"csrf_token": csrf(admin)}).status_code == 403, action


def test_teachers_actions_require_csrf(admin, outbox, db):
    invite(admin, "casey@school.demo.edu")
    acc = account_by_email(db, "casey@school.demo.edu")
    for action in ("resend", "link", "block", "unblock"):
        assert admin.post(f"/admin/teachers/{acc.id}/{action}", data={}).status_code == 403
        assert admin.post(f"/admin/teachers/{acc.id}/{action}",
                          data={"csrf_token": auth_csrf(admin)}).status_code == 403
    assert len(outbox) == 1 and not account_by_email(db, "casey@school.demo.edu").blocked


def test_teachers_table_statuses_methods_and_actions(admin, outbox, db, login, new_client):
    """Rows per mockup 11: admin / active (Google, password) / invited / expired / blocked, with their actions."""
    login(new_client(), "jordan.kim@school.demo.edu", name="Jordan Kim")              # Google
    add_entry(db, "jordan.kim@school.demo.edu", datetime(2026, 11, 28, 9, 5), {})
    invite(admin, "casey@school.demo.edu; Casey Brown\nalex@school.demo.edu; Alex Rivera\nrobin@school.demo.edu; Robin Taylor")
    alex = account_by_email(db, "alex@school.demo.edu")
    for tok in alex.tokens:
        tok.expires_at = datetime(2026, 1, 1)                  # invitation expired
    db.commit()
    robin = account_by_email(db, "robin@school.demo.edu")
    robin.status, robin.password_hash = "active", "x"
    db.commit()
    admin.post(f"/admin/teachers/{robin.id}/block", data={"csrf_token": csrf(admin)})
    r = admin.get("/admin/teachers")
    rows = {t["email"]: t for t in r.context["teachers"]}
    assert [rows[e]["status"] for e in (ADMIN, "jordan.kim@school.demo.edu", "casey@school.demo.edu", "alex@school.demo.edu",
                                        "robin@school.demo.edu")] == ["admin", "active", "invited", "invite_expired",
                                                             "blocked"]
    assert [t["status"] for t in r.context["teachers"]] == ["admin", "active", "invited", "invite_expired",
                                                            "blocked"]
    assert rows["jordan.kim@school.demo.edu"]["methods"] == {"google"} and rows["jordan.kim@school.demo.edu"]["entry_count"] == 1
    assert rows["casey@school.demo.edu"]["methods"] == set() and rows["casey@school.demo.edu"]["last_seen"] is None
    text = r.text
    for label in ("Enseignant", "Connexion", "Dernière<br>connexion", "Réponses", "Statut", "Administrateur", "Actif",
                  "Lien expiré", "Bloqué", "Renvoyer", "Nouveau lien", "Bloquer", "Débloquer", "Inviter",
                  "Langue de l&#39;e-mail",
                  # round 6 (R6.1): teachers / student @school.demo.edu, readers and parents any address
                  "Enseignant et élève : adresse @school.demo.edu."):
        assert label in text, label
    assert "Une ligne par personne : « e-mail; nom ». Lien valable 7 jours." in text

    def actions(acc_id):
        return sorted(set(re.findall(rf'action="/admin/teachers/{acc_id}/(\w+)"', text)))

    assert actions(account_by_email(db, ADMIN).id) == []
    assert actions(account_by_email(db, "jordan.kim@school.demo.edu").id) == ["block", "link"]
    assert actions(account_by_email(db, "casey@school.demo.edu").id) == ["block", "link", "resend"]
    assert actions(alex.id) == ["block", "link", "resend"]
    assert actions(robin.id) == ["unblock"]
    assert '<tr class="blocked">' in text


@pytest.mark.parametrize("code", ["lt", "en"])
def test_teachers_page_labels_translated(admin, outbox, code):
    invite(admin, "casey@school.demo.edu; Casey K")
    admin.cookies.set("lang", code)
    text = admin.get("/admin/teachers").text
    cat = admin.app.state.translations.catalogs[code]
    for key in ("r7.admin.invite", "teachers.method", "teachers.resend", "teachers.new_link", "teachers.admin",
                "teachers.invite_lang", "teachers.invite_submit"):
        assert html(cat[key]) in text, key


# ---------------------------------------------------------------- R4.7 account link

def test_app_bar_links_to_account_page(teacher, admin):
    for c, path in ((teacher, "/entries"), (admin, "/admin")):
        r = c.get(path)
        assert re.search(r'<a href="/auth/account" class="account-link"[^>]*>\s*<span class="avatar"', r.text)


def test_account_page_teacher_and_admin(teacher, admin, db):
    r = teacher.get("/auth/account")
    assert r.status_code == 200 and r.template.name == "auth/account.html"
    assert r.context["user"].email == TEACHER_A                # app bar of the diary
    assert "is-teacher" in r.text and 'href="/entries"' in r.text
    assert 'aria-current="page"' in r.text.split('class="account-link"')[1].split(">")[0]
    assert "Mon compte" in r.text and "Google" in r.text
    r = admin.get("/auth/account")
    assert r.status_code == 200 and "is-admin" in r.text and 'href="/admin/teachers"' in r.text


def test_account_password_change(client, app, db):
    svc = app.state.auth
    acc = Account(email=TEACHER_A, name="Alice", lang="fr", status="active", created_at=datetime(2026, 1, 1))
    db.add(acc)
    db.commit()
    svc.set_password(db, acc, "correct horse battery 9")
    db.commit()
    client.post("/auth/login", data={"csrf_token": auth_csrf(client), "email": TEACHER_A,
                                     "password": "correct horse battery 9", "altcha": captcha(client)})
    r = client.post("/auth/account", data={"csrf_token": auth_csrf(client), "current": "correct horse battery 9",
                                           "password": "Nouveau-Tilleul-42", "confirm": "Nouveau-Tilleul-42"})
    assert r.status_code == 303 and r.headers["location"] == "/auth/account?saved=1"
    r = client.get("/auth/account?saved=1")
    assert "Mot de passe modifié." in r.text
    assert client.get("/entries").status_code == 200


# ---------------------------------------------------------------- R4.8 privacy

@pytest.mark.parametrize("code", ["fr", "lt", "en"])
def test_privacy_mentions_password_hash_altcha_brevo_google_optional(client, code):
    client.cookies.set("lang", code)
    r = client.get("/privacy")
    cat = client.app.state.translations.catalogs[code]
    assert html(cat["r7e.privacy.signin"]) in r.text and html(cat["privacy.signin_h"]) in r.text
    text = cat["r7e.privacy.signin"]
    assert "argon2" in text and "Brevo" in text and "Google" in text
    assert html(cat["r7e.privacy.data"]) in r.text


def test_privacy_texts_wording_fr():
    s = catalog("fr")["r7e.privacy.signin"]                   # the text privacy.html shows
    assert "empreinte à sens unique" in s and "sans service tiers" in s and "facultative" in s
    assert "invitation" in s and "réinitialisation" in s


# ---------------------------------------------------------------- R4.9 base template

def test_base_template_has_head_extra_block():
    text = (APP_DIR / "templates" / "base.html").read_text(encoding="utf-8")
    head = text.split("</head>")[0]
    assert "{% block head_extra %}{% endblock %}" in head


def test_dead_google_only_code_removed():
    import app.auth as diary_auth
    for name in ("make_oauth", "fetch_claims", "resolve_login", "session_user_check"):
        assert not hasattr(diary_auth, name), name
    assert not (APP_DIR / "templates" / "login.html").exists()


def test_routes_calling_the_auth_package_do_not_block_the_event_loop(app):
    """Routes that call auth.login_page() or the service API (argon2 / DB / SMTP) are plain ``def`` routes
    (FastAPI runs them in the threadpool), including the SMTP test mail."""
    import inspect
    from tests.routes_inventory import route_inventory
    sync_rows = {"GET /", "GET /admin/teachers", "POST /admin/teachers/invite",
                 "POST /admin/teachers/{account_id}/resend", "POST /admin/teachers/{account_id}/link",
                 "POST /admin/teachers/{account_id}/block", "POST /admin/teachers/{account_id}/unblock",
                 "POST /admin/settings/test-mail"}      # SMTP delivery: a plain def route (threadpool)
    # The handler that serves the request (first match, included routers expanded), not a
    # shadowed later registration of the same method + path.
    served = route_inventory(app).by_row()
    assert sync_rows <= set(served), sorted(sync_rows - set(served))
    for row in sorted(sync_rows):
        assert not inspect.iscoroutinefunction(served[row].endpoint), (row, served[row].handler)
