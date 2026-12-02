"""Role-specific invitation mails (R5.1/R5.8, baltcore-auth v0.1.1): reader / student wording, FR/LT/EN,
explicit kwargs for the admin invite form and the mail_override hook for every other invitation mail."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from baltcore_auth import Account

from app import invites5
from app.db import Role


@pytest.fixture
def outbox(app, settings):
    sent = []
    app.state.mail_sender = lambda s, msg: sent.append(msg)
    object.__setattr__(settings, "smtp_user", "u")
    object.__setattr__(settings, "smtp_password", "p")
    object.__setattr__(settings, "mail_from", "diary@example.org")
    return sent


def body(msg):
    return msg.get_body(("plain",)).get_content(), msg.get_body(("html",)).get_content()


def test_kwargs():
    assert invites5.invite_mail_kwargs("teacher") == {}
    assert invites5.invite_mail_kwargs(None) == {}
    assert invites5.invite_mail_kwargs("reader") == {"mail_template": "auth/mail/invite_reader",
                                                     "mail_subject_key": "c5u.mail.invite_reader.subject"}
    assert invites5.invite_mail_kwargs("student")["mail_template"] == "auth/mail/invite_student"


@pytest.mark.parametrize("lang,subject,needle", [
    ("fr", "Votre accès en lecture au journal de suivi", "accès en lecture"),
    ("lt", "Jūsų prieiga peržiūrėti stebėjimo dienoraštį", "prieigą peržiūrėti"),
    ("en", "Your read-only access to the follow-up diary", "read-only access"),
])
def test_reader_invite_mail(app, db, outbox, lang, subject, needle):
    res = app.state.auth.import_invites(db, "morgan@school.demo.edu; Morgan V.", lang, **invites5.invite_mail_kwargs("reader"))
    assert [a.email for a in res.sent] == ["morgan@school.demo.edu"]
    (msg,) = outbox
    text, html = body(msg)
    assert msg["Subject"] == subject and needle in text and needle in html
    assert "Alex Martin, 4ème" in text and "<strong>Alex Martin, 4ème</strong>" in html
    assert "/auth/invite/" in text


@pytest.mark.parametrize("lang,subject,needle", [
    ("fr", "Ton accès au journal de suivi", "Clique sur le bouton pour créer ton mot de passe"),
    ("lt", "Tavo prieiga prie stebėjimo dienoraščio", "Spustelėk mygtuką"),
    ("en", "Your access to the follow-up diary", "self-assessment"),
])
def test_student_invite_mail_tu(app, db, outbox, lang, subject, needle):
    app.state.auth.import_invites(db, "alex@school.demo.edu; Alex Martin", lang, **invites5.invite_mail_kwargs("student"))
    (msg,) = outbox
    text, html = body(msg)
    assert msg["Subject"] == subject and needle in text
    hello = {"fr": "Bonjour Alex Martin,", "lt": "Labas, Alex Martin,", "en": "Hi Alex Martin,"}[lang]
    assert text.startswith(hello) and hello in html
    if lang == "fr":
        assert "vous" not in text.lower().split("--")[0] and "Ton identifiant : alex@school.demo.edu" in text


def test_teacher_invite_unchanged(app, db, outbox):
    app.state.auth.import_invites(db, "sam@school.demo.edu; Sam", "fr", **invites5.invite_mail_kwargs("teacher"))
    (msg,) = outbox
    assert msg["Subject"] == "Votre accès au journal de suivi"
    assert "remplir le journal de suivi" in body(msg)[0]


def test_hook_resend_and_other_invites_use_role_wording(app, db, outbox):
    auth = app.state.auth
    auth.import_invites(db, "morgan@school.demo.edu; Morgan", "fr", **invites5.invite_mail_kwargs("reader"))
    db.add(Role(email="morgan@school.demo.edu", role="reader"))
    db.commit()
    acc = db.scalar(select(Account).where(Account.email == "morgan@school.demo.edu"))
    assert auth.resend_invite(db, acc.id)                     # no kwargs: the hook looks the role up
    assert outbox[-1]["Subject"] == "Votre accès en lecture au journal de suivi"
    # every other invitation mail of the package (e.g. forgot-password of an invited account) goes through the hook
    hook = invites5.mail_override_hook(app.state.sessionmaker, app.state.settings)
    assert hook("invite", acc)["template"] == "auth/mail/invite_reader"
    assert hook("reset", acc) is None
    db.add(Role(email="kid@school.demo.edu", role="student"))
    db.commit()
    kid = Account(email="kid@school.demo.edu", name="K", lang="fr", status="invited")
    assert hook("invite", kid)["subject_key"] == "c5u.mail.invite_student.subject"
    teacher = Account(email="sam@school.demo.edu", name="M", lang="fr", status="invited")
    assert hook("invite", teacher) is None
