"""Round 2 / SPEC 17-18: student label setting, notification recipients, e-mail notifications."""
import smtplib
from email.message import EmailMessage

import pytest
from sqlalchemy import select

from app import mailer
from app.db import Entry, NotifyLog, NotifyRecipient
from app.mailer import build_message
from tests.conftest import TEACHER_A, VALID, post_entry

MAIL_FROM = "diary@example.org"


@pytest.fixture
def settings(settings):
    return settings.with_(smtp_user="smtp-user", smtp_password="smtp-pass", mail_from=MAIL_FROM)


@pytest.fixture
def outbox(app):
    sent: list[EmailMessage] = []

    def capture(settings, msg):
        sent.append(msg)

    app.state.mail_sender = capture
    return sent


def post(client, path, data=None, token="auto"):
    from tests.conftest import csrf
    payload = dict(data or {})
    if token == "auto":
        payload["csrf_token"] = csrf(client)
    elif token is not None:
        payload["csrf_token"] = token
    return client.post(path, data=payload)


def add_recipient(admin, email, lang="fr"):
    return post(admin, "/admin/settings/recipients", {"email": email, "lang": lang})


def recipients(db):
    db.expire_all()
    return db.scalars(select(NotifyRecipient).order_by(NotifyRecipient.id)).all()


def logs(db):
    db.expire_all()
    return db.scalars(select(NotifyLog).order_by(NotifyLog.id)).all()


def text_part(msg):
    return msg.get_body(("plain",)).get_content()


def html_part(msg):
    return msg.get_body(("html",)).get_content()


# --------------------------------------------------------------------------- access

SETTINGS_POSTS = ["/admin/settings/label", "/admin/settings/recipients", "/admin/settings/recipients/1/delete",
                  "/admin/settings/test-mail"]


@pytest.mark.parametrize("path", SETTINGS_POSTS)
def test_settings_posts_admin_only_and_csrf(path, teacher, admin, db, outbox):
    assert add_recipient(admin, "keep@mail.demo.edu").status_code == 303
    data = {"student_label": "Changed", "email": "new@mail.demo.edu", "lang": "en", "recipient_id": "1"}
    assert post(teacher, path, data).status_code == 403
    assert post(admin, path, data, token=None).status_code == 403
    assert post(admin, path, data, token="wrong").status_code == 403
    assert [r.email for r in recipients(db)] == ["keep@mail.demo.edu"]
    assert outbox == []
    assert "Changed" not in admin.get("/admin/settings").text


def test_settings_page_admin_only(teacher, client):
    assert teacher.get("/admin/settings").status_code == 403
    assert client.get("/admin/settings").status_code == 303


# --------------------------------------------------------------------------- student label

def test_student_label_seeded_and_edited(admin, teacher, client, db):
    r = admin.get("/admin/settings")
    assert r.status_code == 200 and r.context["student_label"] == "Alex Martin, 4ème"
    assert post(admin, "/admin/settings/label", {"student_label": "  Alex  Martin, 3ème  "}).status_code == 303
    for c, path in ((admin, "/admin"), (teacher, "/entries"), (teacher, "/entries/new")):
        r = c.get(path)
        assert r.context["student_label"] == "Alex Martin, 3ème", path
        assert "Alex Martin, 3ème" in r.text
    for path in ("/", "/privacy"):           # R6.7: never on a page reachable without login
        r = client.get(path)
        assert r.context["student_label"] == "" and "Alex" not in r.text, path


@pytest.mark.parametrize("value,error", [("", "error.required"), ("   ", "error.required"),
                                         ("x" * 121, "error.too_long")])
def test_student_label_validation(admin, value, error):
    r = post(admin, "/admin/settings/label", {"student_label": value})
    assert r.status_code == 422 and r.context["errors"] == {"student_label": error}
    assert admin.get("/admin/settings").context["student_label"] == "Alex Martin, 4ème"


def test_student_label_seed_not_overwritten_on_restart(admin, settings):
    from app.main import create_app
    post(admin, "/admin/settings/label", {"student_label": "Nouveau"})
    app2 = create_app(settings.with_(student_label="From env"))
    with app2.state.sessionmaker() as s:
        from app.qstore import get_setting
        assert get_setting(s, "student_label") == "Nouveau"


# --------------------------------------------------------------------------- recipients

def test_recipients_add_dup_invalid_delete(admin, db):
    assert add_recipient(admin, "  Parent@Mail.Demo.EDU ", "lt").status_code == 303
    (r,) = recipients(db)
    assert (r.email, r.lang) == ("parent@mail.demo.edu", "lt")
    rid = r.id
    page = admin.get("/admin/settings")
    assert page.context["recipients"] == [{"id": rid, "email": "parent@mail.demo.edu", "lang": "lt"}]
    assert "parent@mail.demo.edu" in page.text

    res = add_recipient(admin, "PARENT@mail.demo.edu", "fr")
    assert res.status_code == 422 and res.context["errors"] == {"email": "error.duplicate"}
    assert res.context["form"]["email"] == "parent@mail.demo.edu"
    for bad in ("not-an-email", "a@b", "a b@c.de", "a@b.c\nBcc: x@y.z", "<a@b.cd>", "a@b.cd,c@d.ef"):
        res = add_recipient(admin, bad)
        assert res.status_code == 422 and res.context["errors"]["email"] == "error.invalid", bad
    res = add_recipient(admin, "")
    assert res.context["errors"]["email"] == "error.required"
    res = add_recipient(admin, "other@mail.demo.edu", "de")
    assert res.status_code == 422 and res.context["errors"] == {"lang": "error.invalid"}
    assert len(recipients(db)) == 1

    assert post(admin, f"/admin/settings/recipients/{rid}/delete").status_code == 303
    assert recipients(db) == []
    assert post(admin, f"/admin/settings/recipients/{rid}/delete").status_code == 404


# --------------------------------------------------------------------------- notifications

def test_notification_on_create_only(admin, teacher, db, outbox):
    add_recipient(admin, "mum@mail.demo.edu", "fr")
    add_recipient(admin, "dad@mail.demo.edu", "en")
    add_recipient(admin, "gran@mail.demo.edu", "lt")
    assert post_entry(teacher, {**VALID, "notes": "Bonne journée\nDeuxième ligne"}).status_code == 303
    e = db.scalars(select(Entry)).one()
    assert len(outbox) == 3
    by_to = {m["To"]: m for m in outbox}
    assert set(by_to) == {"mum@mail.demo.edu", "dad@mail.demo.edu", "gran@mail.demo.edu"}
    for to, m in by_to.items():
        headers = "\n".join(f"{k}: {v}" for k, v in m.items())
        others = {"mum@mail.demo.edu", "dad@mail.demo.edu", "gran@mail.demo.edu"} - {to}
        assert not any(o in headers for o in others)
        assert m["Cc"] is None and m["Bcc"] is None
        assert MAIL_FROM in m["From"] and "Journal de suivi" in m["From"]
        assert "Alice Teacher" in m["Subject"]
    fr, en, lt = by_to["mum@mail.demo.edu"], by_to["dad@mail.demo.edu"], by_to["gran@mail.demo.edu"]
    # Full answers in the recipient's language.
    body = text_part(fr)
    for s in ("Humeur générale: 4", "Y a-t-il eu un incident ?: Non", "Moment: Pendant le cours",
              "Commentaire: Bonne journée", "    Deuxième ligne", TEACHER_A, "Alice Teacher",
              "http://testserver/admin"):
        assert s in body, s
    assert "Overall mood: 4" in text_part(en) and "When: During the lesson" in text_part(en)
    assert "Bendra nuotaika: 4" in text_part(lt) and "Pamokos metu" in text_part(lt)
    assert "During the lesson" in html_part(en) and 'href="http://testserver/admin"' in html_part(en)
    for label in ("Nouvelle entrée", "Auteur", "Élève", "Questionnaire", "Ouvrir le projet"):
        assert label in body or label in html_part(fr)
    assert "background-color:#F7F8FA" in html_part(fr) and "border-radius:12px" in html_part(fr)
    # Date/time (Vilnius) in subject and body.
    when = mailer.to_local(e.created_at, mailer.Settings().tz).strftime("%d.%m.%Y %H:%M")
    assert when in fr["Subject"]
    assert [(l.recipient, l.entry_id, l.ok, l.error) for l in logs(db)] == [
        ("mum@mail.demo.edu", e.id, True, ""), ("dad@mail.demo.edu", e.id, True, ""), ("gran@mail.demo.edu", e.id, True, "")]

    # Edit and delete send nothing.
    assert post_entry(teacher, {**VALID, "mood": "1"}, path=f"/entries/{e.id}").status_code == 303
    from tests.conftest import csrf
    assert teacher.post(f"/entries/{e.id}/delete", data={"csrf_token": csrf(teacher)}).status_code == 303
    # Invalid create sends nothing either.
    assert post_entry(teacher, {"mood": "9"}).status_code == 422
    assert len(outbox) == 3 and len(logs(db)) == 3


def test_no_recipients_no_mail(teacher, db, outbox):
    assert post_entry(teacher).status_code == 303
    assert outbox == [] and logs(db) == []


def test_html_escapes_teacher_text(admin, teacher, db, outbox, login):
    add_recipient(admin, "mum@mail.demo.edu")
    evil = '<script>alert("x")</script> & <b>bold</b>'
    assert post_entry(teacher, {**VALID, "notes": evil}).status_code == 303
    html = html_part(outbox[0])
    assert "<script>" not in html and "<b>bold</b>" not in html
    assert "&lt;script&gt;" in html and "&amp;" in html
    assert evil in text_part(outbox[0])


def test_teacher_name_with_markup_and_newline(admin, new_client, login, db, outbox):
    add_recipient(admin, "mum@mail.demo.edu")
    c = new_client()
    login(c, TEACHER_A, name="<i>Eve</i>\nBcc: spy@mail.demo.edu")
    assert post_entry(c).status_code == 303
    (m,) = outbox
    assert "\n" not in m["Subject"] and m["Bcc"] is None
    assert "<i>Eve</i>" not in html_part(m) and "&lt;i&gt;Eve&lt;/i&gt;" in html_part(m)


def test_smtp_failure_entry_still_created_and_logged(admin, teacher, db, app):
    add_recipient(admin, "mum@mail.demo.edu")
    add_recipient(admin, "dad@mail.demo.edu")
    calls = []

    def failing(settings, msg):
        calls.append(msg["To"])
        if msg["To"] == "mum@mail.demo.edu":
            raise smtplib.SMTPAuthenticationError(535, b"bad credentials")

    app.state.mail_sender = failing
    assert post_entry(teacher).status_code == 303
    e = db.scalars(select(Entry)).one()
    assert calls == ["mum@mail.demo.edu", "dad@mail.demo.edu"]
    l1, l2 = logs(db)
    assert (l1.recipient, l1.ok, l1.entry_id) == ("mum@mail.demo.edu", False, e.id)
    assert "SMTPAuthenticationError" in l1.error and "bad credentials" in l1.error
    assert (l2.recipient, l2.ok) == ("dad@mail.demo.edu", True)
    page = admin.get("/admin/settings")
    assert page.context["log"][0]["recipient"] == "dad@mail.demo.edu"  # newest first
    assert page.context["log"][1]["ok"] is False
    assert "bad credentials" in page.text and "error-row" in page.text


def test_network_error_logged(admin, teacher, db, app):
    add_recipient(admin, "mum@mail.demo.edu")

    def down(settings, msg):
        raise OSError("connection refused")

    app.state.mail_sender = down
    assert post_entry(teacher).status_code == 303
    (l,) = logs(db)
    assert not l.ok and "connection refused" in l.error


def test_log_shows_last_20(admin, db):
    from app.db import utcnow
    for i in range(25):
        db.add(NotifyLog(at=utcnow(), recipient=f"r{i}@mail.demo.edu", entry_id=i, ok=True, error=""))
    db.commit()
    log = admin.get("/admin/settings").context["log"]
    assert len(log) == 20 and log[0]["recipient"] == "r24@mail.demo.edu"
    assert log[0]["at"].tzinfo is not None


# --------------------------------------------------------------------------- smtp not configured

class TestNotConfigured:
    @pytest.fixture
    def settings(self, settings):
        return settings.with_(smtp_user="", smtp_password="", mail_from="")

    def test_logged_as_error_and_page_says_so(self, admin, teacher, db, outbox):
        assert admin.get("/admin/settings").context["smtp_configured"] is False
        add_recipient(admin, "mum@mail.demo.edu")
        assert post_entry(teacher).status_code == 303
        assert len(db.scalars(select(Entry)).all()) == 1
        (l,) = logs(db)
        assert (l.ok, l.error, l.recipient) == (False, "smtp not configured", "mum@mail.demo.edu")
        assert outbox == []
        page = admin.get("/admin/settings")
        assert "smtp not configured" in page.text
        r = post(admin, "/admin/settings/test-mail", {"recipient_id": str(recipients(db)[0].id)})
        assert r.status_code == 200
        assert r.context["test_result"] == {"ok": False, "message": "smtp not configured"}
        assert outbox == []


def test_smtp_configured_flag(settings):
    assert settings.smtp_configured is True
    assert settings.with_(smtp_password="").smtp_configured is False
    assert settings.with_(mail_from="").smtp_configured is False


def test_settings_from_env_smtp():
    from app.config import Settings
    s = Settings.from_env({"COOKIE_SECURE": "false", "SECRET_KEY": "x"})
    assert (s.smtp_host, s.smtp_port, s.mail_from_name, s.smtp_configured) == (
        "smtp-relay.brevo.com", 587, "Student Support Diary", False)
    s = Settings.from_env({"COOKIE_SECURE": "false", "SECRET_KEY": "x", "SMTP_HOST": "h", "SMTP_PORT": "2525",
                           "SMTP_USER": "u", "SMTP_PASSWORD": "p", "MAIL_FROM": "a@b.cd", "MAIL_FROM_NAME": "N"})
    assert (s.smtp_host, s.smtp_port, s.smtp_user, s.smtp_password, s.mail_from, s.mail_from_name) == (
        "h", 2525, "u", "p", "a@b.cd", "N")
    assert s.smtp_configured


# --------------------------------------------------------------------------- test mail

def test_test_mail_ok_and_error(admin, db, app, outbox):
    add_recipient(admin, "dad@mail.demo.edu", "en")
    rid = recipients(db)[0].id
    r = post(admin, "/admin/settings/test-mail", {"recipient_id": str(rid)})
    assert r.status_code == 200
    assert r.context["test_result"] == {"ok": True, "message": "dad@mail.demo.edu"}
    (m,) = outbox
    assert m["To"] == "dad@mail.demo.edu" and MAIL_FROM in m["From"]
    assert m.get_body(("plain",)).get_content().strip()
    (l,) = logs(db)
    assert l.ok and l.entry_id is None and l.recipient == "dad@mail.demo.edu"

    def failing(settings, msg):
        raise smtplib.SMTPRecipientsRefused({"dad@mail.demo.edu": (550, b"no such user")})

    app.state.mail_sender = failing
    r = post(admin, "/admin/settings/test-mail", {"recipient_id": str(rid)})
    assert r.status_code == 200 and r.context["test_result"]["ok"] is False
    assert "SMTPRecipientsRefused" in r.context["test_result"]["message"]
    assert "SMTPRecipientsRefused" in r.text
    r = post(admin, "/admin/settings/test-mail", {"recipient_id": "9999"})
    assert r.status_code == 422 and r.context["errors"] == {"recipient_id": "error.invalid"}
    r = post(admin, "/admin/settings/test-mail", {"recipient_id": "abc"})
    assert r.status_code == 422


# --------------------------------------------------------------------------- smtp transport

def test_smtp_send_uses_starttls_and_login(monkeypatch, settings):
    events = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            events.append(("connect", host, port, timeout))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            events.append(("quit",))

        def starttls(self, context=None):
            events.append(("starttls", context is not None))

        def login(self, user, password):
            events.append(("login", user, password))

        def send_message(self, msg):
            events.append(("send", msg["To"]))

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    msg = EmailMessage()
    msg["To"] = "x@mail.demo.edu"
    msg.set_content("hi")
    mailer.smtp_send(settings, msg)
    assert events == [("connect", "smtp-relay.brevo.com", 587, 15), ("starttls", True),
                      ("login", "smtp-user", "smtp-pass"), ("send", "x@mail.demo.edu"), ("quit",)]


def test_build_message_unit(app, db, settings):
    from datetime import datetime
    from app.qstore import load_all
    from tests.conftest import add_entry
    e = add_entry(db, TEACHER_A, datetime(2026, 1, 14, 22, 30), {"mood": 2, "incident": True, "old_q": "legacy"},
                  name="Alice")
    t = app.state.translations.translator("en")
    m = build_message(e, e.user, load_all(db), "en", t, settings, to="x@mail.demo.edu")
    assert "15.01.2026 00:30" in m["Subject"] and "Alice" in m["Subject"]
    body = text_part(m)
    assert "Overall mood: 2" in body and "Was there an incident?: Yes" in body
    assert "Archived question: legacy" in body and "old_q" not in body
    assert m["To"] == "x@mail.demo.edu" and m["Message-ID"].endswith("@example.org>")


def test_settings_page_renders(admin, db):
    add_recipient(admin, "mum@mail.demo.edu", "lt")
    r = admin.get("/admin/settings")
    assert r.status_code == 200
    assert r.context["smtp_configured"] is True and r.context["test_result"] is None
    assert r.context["errors"] == {} and r.context["form"] == {}
    assert "mum@mail.demo.edu" in r.text and 'name="recipient_id"' in r.text


def test_mail_has_date_and_message_id_headers(admin, teacher, outbox):
    add_recipient(admin, "parent@mail.demo.edu")
    assert post_entry(teacher).status_code == 303
    (msg,) = outbox
    assert msg["Date"] and not msg["Date"].endswith("-0000")
    assert msg["Message-ID"] and msg["Message-ID"].endswith("@example.org>")


@pytest.mark.parametrize("lang,word", [("fr", "e-mail"), ("lt", "el. paš"), ("en", "email")])
def test_privacy_and_login_mention_email_notifications(client, lang, word):
    client.cookies.set("lang", lang)
    privacy = client.get("/privacy").text
    assert word in privacy.lower() and "Brevo" in privacy
    assert word in client.get("/").text.lower()


def test_admin_nav_links(admin):
    page = admin.get("/admin").text
    for href in ('href="/admin"', 'href="/admin/teachers"', 'href="/admin/projects"', 'href="/admin/settings"'):
        assert href in page
    assert page.count('href="/admin/teachers"') == 1
    assert 'href="/admin/questions"' not in page   # round 5: Questionnaire tab removed (R5.6)
