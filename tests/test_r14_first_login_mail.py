"""Round 14: project administrators hear when an e-mail invite is first accepted."""
from __future__ import annotations

import re

from baltcore_auth import Account
from sqlalchemy import select

from app import join_links
from app.db import SentMail
from tests.admin5_fixtures import SAM, post, world  # noqa: F401
from tests.conftest import ADMIN, auth_csrf
from tests.test_round7b_admin import modern  # noqa: F401
from tests.test_round7b_invite_mail import outbox  # noqa: F401
from tests.test_r11_join_links import (captcha, form, join_csrf, link_world,  # noqa: F401
                                      settings, verify_link)


def _admin_active_mails(outbox, invited):
    return [msg for msg in outbox if msg["To"] != invited and
            any(text in msg["Subject"] for text in
                ("is now active", "Première connexion", "prisijungė pirmą kartą"))]


def test_password_first_sign_in_mails_each_admin_once_per_invited_project(
        admin, new_client, db, modern, outbox):
    email = "first.signin@school.demo.edu"
    db.scalar(select(Account).where(Account.email == ADMIN)).lang = "en"
    db.scalar(select(Account).where(Account.email == SAM)).lang = "en"
    db.commit()
    for project in (modern["c"], modern["d"]):
        response = post(admin, f"/admin/projects/{project.id}/members/invite", {
            "mode": "one", "email": email, "name": "First Signin",
            "role": "teacher", "lang": "en",
        })
        assert response.status_code == 200

    invitation = next(msg for msg in reversed(outbox) if msg["To"] == email)
    match = re.search(r"http://testserver/auth/invite/[A-Za-z0-9_-]+",
                      invitation.get_body(("plain",)).get_content())
    assert match
    person = new_client()
    assert person.get(match.group(0).replace("http://testserver", "")).status_code == 303
    assert person.post("/auth/invite", data={
        "csrf_token": auth_csrf(person), "password": "Correct-Horse-72",
        "confirm": "Correct-Horse-72",
    }).status_code == 303

    mails = _admin_active_mails(outbox, email)
    # Owner administers both projects; Sam explicitly administers modern["c"].
    assert sorted((msg["To"], msg["Subject"]) for msg in mails) == sorted([
        (ADMIN, f"First Signin signed in and is now active in {modern['c'].name['fr']}"),
        (SAM, f"First Signin signed in and is now active in {modern['c'].name['fr']}"),
        (ADMIN, f"First Signin signed in and is now active in {modern['d'].name['fr']}"),
    ])
    assert all(f"/admin/projects/" in msg.get_body(("plain",)).get_content() for msg in mails)
    assert all("Role: Teacher" in msg.get_body(("plain",)).get_content() for msg in mails)

    # A later password sign-in is not another first sign-in.
    before = len(outbox)
    later = new_client()
    assert later.post("/auth/login", data={
        "csrf_token": auth_csrf(later), "email": email, "password": "Correct-Horse-72",
        "altcha": captcha(later),
    }).status_code == 303
    assert len(outbox) == before


def test_google_first_sign_in_counts_and_never_mails_the_invited_person(
        admin, new_client, login, db, modern, outbox):
    email = "google.first@school.demo.edu"
    db.scalar(select(Account).where(Account.email == ADMIN)).lang = "fr"
    db.scalar(select(Account).where(Account.email == SAM)).lang = "lt"
    db.commit()
    response = post(admin, f"/admin/projects/{modern['c'].id}/members/invite", {
        "mode": "one", "email": email, "name": "Google First",
        "role": "teacher", "lang": "en", "is_admin": "1",
    })
    assert response.status_code == 200
    person = new_client()
    assert login(person, email, name="Google First").status_code == 303

    mails = _admin_active_mails(outbox, email)
    assert {msg["To"] for msg in mails} == {ADMIN, SAM}
    by_recipient = {msg["To"]: msg for msg in mails}
    assert by_recipient[ADMIN]["Subject"].startswith("Première connexion de Google First")
    assert by_recipient[SAM]["Subject"].startswith("Google First prisijungė pirmą kartą")
    assert all(msg["To"] != email for msg in mails)
    assert len(db.scalars(select(SentMail).where(
        SentMail.kind == "first_login", SentMail.period_key == email)).all()) == 2


def test_link_joiner_keeps_only_the_link_join_mail(
        client, new_client, db, link_world, outbox):
    project, subject = link_world
    email = "link.only@school.demo.edu"
    link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
    db.commit()
    path = f"/join/{link.token}"
    _page, token = join_csrf(client, path)
    assert client.post(path, data={**form(token, subject.id, email=email),
                                  "csrf_token": token, "altcha": captcha(client)}).status_code == 200
    verify = verify_link(outbox, email)
    assert client.get(verify).status_code == 303
    assert client.post("/auth/verify", data={
        "csrf_token": auth_csrf(client), "password": "Correct-Horse-72",
    }).status_code == 200
    # Verification sends the existing link-join notice. A later sign-in must
    # not add the first-login invitation notice.
    before = len([msg for msg in outbox if msg["To"] == ADMIN])
    signed = new_client()
    assert signed.post("/auth/login", data={
        "csrf_token": auth_csrf(signed), "email": email, "password": "Correct-Horse-72",
        "altcha": captcha(signed),
    }).status_code == 303
    assert len([msg for msg in outbox if msg["To"] == ADMIN]) == before == 1
    assert _admin_active_mails(outbox, email) == []
