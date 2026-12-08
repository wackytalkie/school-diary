"""An existing account added to a project, or made its administrator, gets a mail.

Production 2026-12-07: an active account added to a second project as admin got
nothing (import_invites only mails NEW accounts).  Every test here fails on the
code before this change.
"""
from __future__ import annotations

from datetime import datetime

from baltcore_auth import Account
from sqlalchemy import select

from app import access
from tests.admin5_fixtures import post, world  # noqa: F401
from tests.conftest import ADMIN
from tests.test_round7b_admin import modern  # noqa: F401
from tests.test_round7b_invite_mail import outbox  # noqa: F401

KNOWN = "known.teacher@school.demo.edu"


def _account(db, email=KNOWN, status="active", lang="en", name="Known Teacher"):
    row = db.scalar(select(Account).where(Account.email == email))
    if row is None:
        row = Account(email=email, name=name, lang=lang, status=status, created_at=datetime(2026, 1, 1))
        db.add(row)
    db.commit()
    return row


def _to(outbox, email=KNOWN):
    return [m for m in outbox if m["To"] == email]


def _plain(msg):
    return msg.get_body(("plain",)).get_content()


def test_existing_account_added_as_project_admin_gets_project_mail(admin, db, modern, outbox):
    c = modern["c"]
    _account(db)
    r = post(admin, f"/admin/projects/{c.id}/members/invite",
             {"mode": "one", "email": KNOWN, "role": "teacher", "lang": "fr", "is_admin": "1"})
    assert r.status_code == 200
    msgs = _to(outbox)
    assert len(msgs) == 1
    name = c.name.get("en") or c.name["fr"]
    assert msgs[0]["Subject"] == f"You are now part of project “{name}” (Teacher · Project admin)"
    body = _plain(msgs[0])
    assert "Alex Morgan added your account to project" in body
    assert "Role: Teacher · Project admin" in body
    assert f"Student: {modern['student'].label}" in body
    assert "Open the project" in msgs[0].get_body(("html",)).get_content()
    assert f"/admin/projects/{c.id}" in body


def test_existing_respondent_added_gets_mail_in_own_language_with_fill_link(admin, db, modern, outbox):
    c = modern["c"]
    _account(db, lang="lt")
    post(admin, f"/admin/projects/{c.id}/members/invite",
         {"mode": "one", "email": KNOWN, "role": "teacher", "lang": "fr"})
    msgs = _to(outbox)
    assert len(msgs) == 1 and "Dabar dalyvaujate projekte" in msgs[0]["Subject"]
    body = _plain(msgs[0])
    assert f"/fill?project={c.id}" in body
    assert "Gausite laišką klausimyno pradžioje." in body


def test_new_account_still_gets_only_the_invitation(admin, db, modern, outbox):
    c = modern["c"]
    post(admin, f"/admin/projects/{c.id}/members/invite",
         {"mode": "one", "email": "brand.new@school.demo.edu", "role": "teacher", "lang": "fr"})
    msgs = _to(outbox, "brand.new@school.demo.edu")
    assert len(msgs) == 1 and "Invitation au projet" in msgs[0]["Subject"]


def test_re_adding_a_member_without_new_rights_sends_nothing(admin, db, modern, outbox):
    c = modern["c"]
    _account(db)
    access.add_member(db, c.id, KNOWN, "teacher", ADMIN)
    db.commit()
    post(admin, f"/admin/projects/{c.id}/members/invite",
         {"mode": "one", "email": KNOWN, "role": "teacher", "lang": "fr"})
    assert _to(outbox) == []


def test_member_made_admin_gets_admin_mail_once(admin, db, modern, outbox):
    c = modern["c"]
    _account(db)
    access.add_member(db, c.id, KNOWN, "teacher", ADMIN)
    db.commit()
    r = post(admin, f"/admin/projects/{c.id}/members/{KNOWN}/access", {"is_admin": "1"})
    assert r.status_code == 303
    msgs = _to(outbox)
    assert len(msgs) == 1
    assert msgs[0]["Subject"].startswith("You are now an administrator of project")
    body = _plain(msgs[0])
    assert "Alex Morgan made you an administrator of project" in body
    assert "when the questionnaire starts" not in body
    # saving again while already admin: no second mail
    post(admin, f"/admin/projects/{c.id}/members/{KNOWN}/access", {"is_admin": "1"})
    assert len(_to(outbox)) == 1


def test_bulk_access_form_mails_only_newly_granted_admins(admin, db, modern, outbox):
    c = modern["c"]
    _account(db)
    access.add_member(db, c.id, KNOWN, "teacher", ADMIN)
    db.commit()
    r = post(admin, f"/admin/projects/{c.id}/members/access",
             {"member_email": [KNOWN], "is_admin": [KNOWN]})
    assert r.status_code == 303
    assert len(_to(outbox)) == 1


def test_still_invited_account_gets_a_fresh_project_invitation(admin, db, modern, outbox):
    c = modern["c"]
    _account(db, status="invited")
    post(admin, f"/admin/projects/{c.id}/members/invite",
         {"mode": "one", "email": KNOWN, "role": "teacher", "lang": "fr"})
    msgs = _to(outbox)
    assert len(msgs) == 1 and "Invitation to project" in msgs[0]["Subject"]
