"""Round-11 universal invitation links: security, lifecycle and application."""
from __future__ import annotations

import re
import mimetypes
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from baltcore_auth import Account, altcha
from sqlalchemy import select

from app import access, join_links, projects
from app.db import (AccountPref, GlobalDomainRule, InvitationLink, ListItem, PendingJoin, ProjectDomainRule,
                    ProjectMember, ProjectTeacherSubject, Student)
from tests.conftest import ADMIN, auth_csrf, csrf, session_data

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"


@pytest.fixture
def settings(settings):
    return settings.with_(smtp_user="smtp-user", smtp_password="smtp-pass",
                          mail_from="diary@example.org")


@pytest.fixture
def outbox(app):
    sent = []
    app.state.mail_sender = lambda _settings, msg: sent.append(msg)
    return sent


@pytest.fixture
def link_world(db):
    student = Student(name="Hidden Learner", class_label="5e")
    subject = ListItem(kind="subject", labels={"en": "Physics", "fr": "Physique"}, position=99)
    db.add_all([student, subject])
    db.flush()
    project = projects.create_project(db, names={"en": "Term support", "fr": "Suivi du trimestre"},
                                      student_id=student.id, by_email=ADMIN, start_date=None)
    db.add(ProjectDomainRule(project_id=project.id, role="teacher", domains=["school.demo.edu"]))
    db.commit()
    return project, subject


def captcha(client):
    challenge = client.get("/auth/altcha/challenge").json()
    return altcha.encode_payload(challenge, altcha.solve(challenge))


def join_csrf(client, path):
    response = client.get(path)
    assert response.status_code == 200
    return response, session_data(client)["csrf"]


def form(token, subject_id, *, email="daniel@school.demo.edu"):
    return {
        "email": email, "first_name": "Daniel", "last_name": "Rossi",
        "subjects": str(subject_id), "anonymous": "1",
        "password": "Correct-Horse-72", "confirm": "Correct-Horse-72",
    }


def verify_link(outbox, email):
    message = next(msg for msg in reversed(outbox) if msg["To"] == email)
    return verify_link_from_message(message)


def verify_link_from_message(message):
    text = message.get_body(("plain",)).get_content()
    match = re.search(r"http://testserver/auth/verify/[A-Za-z0-9_-]+", text)
    assert match, text
    return match.group(0).replace("http://testserver", "")


def second_link_project(db, *, name="Other support"):
    student = Student(name="Other Hidden Learner", class_label="6e")
    db.add(student)
    db.flush()
    project = projects.create_project(db, names={"en": name}, student_id=student.id,
                                      by_email=ADMIN, start_date=None)
    db.add(ProjectDomainRule(project_id=project.id, role="teacher", domains=["school.demo.edu"]))
    db.flush()
    return project


def test_link_creation_default_custom_copy_and_revoke(admin, db, link_world):
    project, _subject = link_world
    admin.cookies.set("lang", "en")
    page = admin.get(f"/admin/projects/{project.id}/members/invite?mode=link")
    assert page.status_code == 200 and "Share a link" in page.text
    created = admin.post(f"/admin/projects/{project.id}/members/invite", data={
        "csrf_token": csrf(admin), "mode": "link", "role": "teacher",
        "valid_mode": "seven", "read_access": "1", "trends": "1",
    })
    assert created.status_code == 200 and "Link created" in created.text
    link = db.scalar(select(InvitationLink).where(InvitationLink.project_id == project.id))
    assert len(link.token) >= 22 and link.valid_until - link.created_at == timedelta(days=7)
    assert link.read_access and link.trends_access
    assert "is_admin" not in created.text
    members = admin.get(f"/admin/projects/{project.id}/members")
    assert link.token in members.text and "Invitation links" in members.text
    revoked = admin.post(f"/admin/projects/{project.id}/invitation-links/{link.id}/revoke",
                         data={"csrf_token": csrf(admin)})
    assert revoked.status_code == 303
    db.expire_all()
    assert db.get(InvitationLink, link.id).revoked_at is not None

    custom = join_links.create_link(
        db, project_id=project.id, role="parent", created_by=ADMIN,
        valid_until=datetime(2027, 1, 15, 23, 59, 59),
    )
    db.commit()
    assert custom.valid_until.date().isoformat() == "2027-01-15"


def test_sheets_01_to_09_match_binding_copy_structure_and_local_dates(
        admin, client, db, link_world, outbox):
    project, subject = link_world
    admin.cookies.set("lang", "en")
    client.cookies.set("lang", "en")

    sheet1 = admin.get(f"/admin/projects/{project.id}/members/invite?mode=link")
    assert "7 days · until Thu 10 Dec 2026" in sheet1.text
    assert "until 2026-12-10" not in sheet1.text
    assert 'class="a9-valid-choice"' in sheet1.text and 'class="a9-date-row"' in sheet1.text
    assert "join this project as a teacher" in sheet1.text
    assert "What people who join can do" in sheet1.text
    assert "Fill the questionnaires assigned to their role" in sheet1.text
    assert "A link never gives project management. Access can be changed for each person later in Members." in sheet1.text

    sheet2 = admin.post(f"/admin/projects/{project.id}/members/invite", data={
        "csrf_token": csrf(admin), "mode": "link", "role": "teacher", "valid_mode": "seven",
    })
    assert "Link created" in sheet2.text and "Copy link" in sheet2.text
    assert "Teacher · valid until Thu 10 Dec 2026 · only @school.demo.edu addresses." in sheet2.text
    assert "You will get an e-mail each time someone joins." in sheet2.text
    assert "Back to members" in sheet2.text and "Revoke link" in sheet2.text
    assert 'class="card a9-form-card"' not in sheet2.text
    active = db.scalars(select(InvitationLink).where(
        InvitationLink.project_id == project.id).order_by(InvitationLink.id.desc())).first()

    expired = join_links.create_link(db, project_id=project.id, role="parent", created_by=ADMIN,
                                     now=datetime(2026, 11, 20), valid_until=datetime(2026, 11, 27))
    revoked = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN,
                                     now=datetime(2026, 12, 2), valid_until=datetime(2026, 12, 9))
    join_links.revoke_link(db, revoked, ADMIN, now=datetime(2026, 12, 3))
    joined_email = "joined@school.demo.edu"
    db.add(Account(email=joined_email, name="Daniel Rossi", lang="en", status="active",
                   created_at=datetime(2026, 12, 7)))
    access.add_member_from_link(db, project.id, joined_email, "teacher", link_id=active.id,
                                read_access=False, trends_access=False,
                                joined_at=datetime(2026, 12, 7))
    db.commit()
    sheet3 = admin.get(f"/admin/projects/{project.id}/members")
    assert "Anyone with an active link can join this project in the link&#39;s role." in sheet3.text
    assert "people who already joined stay." in sheet3.text and "Create a link" in sheet3.text
    assert sheet3.text.count('class="a9-link-row"') == 3
    assert "Created Thu 3 Dec by" in sheet3.text
    assert "Valid until Thu 10 Dec 2026" in sheet3.text and "7 days left" in sheet3.text
    assert "1 joined" in sheet3.text and "Daniel Rossi" in sheet3.text
    assert "Expired Fri 27 Nov" in sheet3.text and ">7 days<" in sheet3.text
    assert "Revoked Thu 3 Dec" in sheet3.text and f"by {ADMIN}" in sheet3.text
    assert 'badge ok">Active' in sheet3.text
    assert 'badge neutral">Expired' in sheet3.text
    assert 'badge rouge">Revoked' in sheet3.text
    assert "Joined with a link · Mon 7 Dec" in sheet3.text
    assert sheet3.text.index("Valid until Thu 10 Dec") < sheet3.text.index("Revoked Thu 3 Dec")
    assert sheet3.text.index("Revoked Thu 3 Dec") < sheet3.text.index("Expired Fri 27 Nov")
    links_markup = sheet3.text.split('class="card a9-links-card"', 1)[1].split(
        'class="card a9-advanced-card"', 1)[0]
    assert "Read submissions and calendar" not in links_markup
    assert links_markup.count(">Copy link<") == 1 and links_markup.count(">Revoke<") == 1

    path = f"/join/{active.token}"
    sheet4, token = join_csrf(client, path)
    assert "or create an account with your e-mail" in sheet4.text
    assert ">E-mail<" in sheet4.text and 'placeholder="you@school.demo.edu"' in sheet4.text
    assert 'name="first_name" type="text"' in sheet4.text
    assert 'name="last_name" type="text"' in sheet4.text
    assert "We send a confirmation link to this address." in sheet4.text
    assert "you join the project after signing in." in sheet4.text
    assert "In each project, its administrators keep your name" in sheet4.text
    assert 'href="/privacy">More information</a>' in sheet4.text
    assert 'class="join-subjects"' in sheet4.text and '<svg class="icon"' in sheet4.text

    refused = client.post(path, data={
        **form(token, subject.id, email="daniel.rossi@gmail.com"),
        "csrf_token": token, "altcha": captcha(client),
    })
    assert "This project accepts only @school.demo.edu addresses." in refused.text
    assert 'value="daniel.rossi@gmail.com"' in refused.text
    assert 'value="Daniel"' in refused.text and 'value="Rossi"' in refused.text
    assert 'type="email" value="daniel.rossi@gmail.com" placeholder="you@school.demo.edu" autocomplete="email" required aria-invalid="true"' in refused.text
    assert f'value="{subject.id}" checked' in refused.text

    sheet4, token = join_csrf(client, path)
    sheet6 = client.post(path, data={
        **form(token, subject.id, email="mockup@school.demo.edu"),
        "csrf_token": token, "altcha": captcha(client),
    })
    assert "We sent a link to" in sheet6.text and "<strong>mockup@school.demo.edu</strong>" in sheet6.text
    assert "Open it within 24 hours and enter your password" in sheet6.text
    assert "No e-mail? Check your spam folder." in sheet6.text

    expired_page = client.get(f"/join/{expired.token}")
    revoked_page = client.get(f"/join/{revoked.token}")
    assert "This invitation link has expired" in expired_page.text
    assert "It was valid until Fri 27 Nov 2026." in expired_page.text
    assert "This invitation link is no longer active" in revoked_page.text
    assert "The project&#39;s administrator has withdrawn it." in revoked_page.text
    assert "← Back to sign in" in expired_page.text and "← Back to sign in" in revoked_page.text

    verify_message = next(msg for msg in outbox if msg["To"] == "mockup@school.demo.edu")
    verify_text = verify_message.get_body(("plain",)).get_content()
    assert "join Term support as a teacher" in verify_text
    assert "Confirm and join" in verify_text


def test_verifying_one_signup_does_not_apply_an_attackers_other_pending_join(
        client, db, link_world, outbox):
    project1, subject = link_world
    project2 = second_link_project(db, name="Attacker project")
    link1 = join_links.create_link(db, project_id=project1.id, role="teacher", created_by=ADMIN)
    link2 = join_links.create_link(db, project_id=project2.id, role="teacher", created_by=ADMIN)
    db.commit()
    email = "target@school.demo.edu"

    _page, csrf2 = join_csrf(client, f"/join/{link2.token}")
    client.post(f"/join/{link2.token}", data={
        **form(csrf2, subject.id, email=email), "password": "Attack-Pass-72",
        "confirm": "Attack-Pass-72", "csrf_token": csrf2, "altcha": captcha(client),
    })
    _page, csrf1 = join_csrf(client, f"/join/{link1.token}")
    client.post(f"/join/{link1.token}", data={
        **form(csrf1, subject.id, email=email), "csrf_token": csrf1, "altcha": captcha(client),
    })
    pending = list(db.scalars(select(PendingJoin).where(PendingJoin.email == email)).all())
    # Round 14: issued token identities and the token that actually proved the
    # address are distinct. Neither pending join is proven before confirmation.
    assert len(pending) == 2 and all(len(row.verify_token_ids) == 1 for row in pending)
    assert all(row.verify_token_id is None for row in pending)

    own_message = [msg for msg in outbox if msg["To"] == email][-1]
    verify = verify_link_from_message(own_message)
    assert client.get(verify).status_code == 303
    assert client.post("/auth/verify", data={
        "csrf_token": auth_csrf(client), "password": "Correct-Horse-72",
    }).status_code == 200
    db.expire_all()
    assert db.get(ProjectMember, (project1.id, email)) is not None
    assert db.get(ProjectMember, (project2.id, email)) is None


def test_two_own_signups_apply_only_the_join_bound_to_the_confirmed_email(
        client, db, link_world, outbox):
    project1, subject = link_world
    project2 = second_link_project(db, name="Second own project")
    link1 = join_links.create_link(db, project_id=project1.id, role="teacher", created_by=ADMIN)
    link2 = join_links.create_link(db, project_id=project2.id, role="teacher", created_by=ADMIN)
    db.commit()
    email = "two-links@school.demo.edu"
    for link in (link1, link2):
        _page, token = join_csrf(client, f"/join/{link.token}")
        assert client.post(f"/join/{link.token}", data={
            **form(token, subject.id, email=email), "csrf_token": token, "altcha": captcha(client),
        }).status_code == 200

    first_message = [msg for msg in outbox if msg["To"] == email][0]
    verify = verify_link_from_message(first_message)
    client.get(verify)
    client.post("/auth/verify", data={
        "csrf_token": auth_csrf(client), "password": "Correct-Horse-72",
    })
    db.expire_all()
    assert db.get(ProjectMember, (project1.id, email)) is not None
    assert db.get(ProjectMember, (project2.id, email)) is None


def test_public_pages_hide_student_and_distinguish_expired_revoked(client, db, link_world):
    project, _subject = link_world
    client.cookies.set("lang", "en")
    active = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
    expired = join_links.create_link(db, project_id=project.id, role="reader", created_by=ADMIN,
                                     now=datetime(2026, 11, 1),
                                     valid_until=datetime(2026, 11, 2))
    revoked = join_links.create_link(db, project_id=project.id, role="parent", created_by=ADMIN)
    join_links.revoke_link(db, revoked, ADMIN)
    db.commit()
    page = client.get(f"/join/{active.token}")
    assert page.status_code == 200 and "Join Term support" in page.text
    assert "Hidden Learner" not in page.text and "5e" not in page.text
    assert 'name="first_name"' in page.text and 'name="last_name"' in page.text
    assert 'name="subjects"' in page.text and 'name="anonymous"' in page.text
    assert client.get(f"/join/{expired.token}").status_code == 410
    assert "expired" in client.get(f"/join/{expired.token}").text.lower()
    assert client.get(f"/join/{revoked.token}").status_code == 410
    assert "no longer active" in client.get(f"/join/{revoked.token}").text.lower()


def test_join_rejects_csrf_altcha_and_domain_but_keeps_values(client, db, link_world):
    project, subject = link_world
    client.cookies.set("lang", "en")
    link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
    db.commit()
    path = f"/join/{link.token}"
    _page, token = join_csrf(client, path)
    payload = form(token, subject.id)
    assert client.post(path, data={**payload, "csrf_token": "wrong", "altcha": captcha(client)}).status_code == 403
    _page, token = join_csrf(client, path)
    no_captcha = client.post(path, data={**payload, "csrf_token": token, "altcha": ""})
    assert no_captcha.status_code == 400
    _page, token = join_csrf(client, path)
    refused = client.post(path, data={**form(token, subject.id, email="daniel@outside.org"),
                                     "csrf_token": token, "altcha": captcha(client)})
    assert refused.status_code == 400
    assert 'value="daniel@outside.org"' in refused.text
    assert 'value="Daniel"' in refused.text and 'value="Rossi"' in refused.text
    assert db.scalar(select(PendingJoin)) is None


def test_password_verification_applies_join_once_with_profile_and_subjects(
        client, db, link_world, outbox):
    project, subject = link_world
    manager = "project.manager@school.demo.edu"
    db.add(Account(email=manager, name="Project Manager", lang="en", status="active",
                   created_at=datetime(2026, 1, 1)))
    access.add_member(db, project.id, manager, "teacher", ADMIN, is_admin=True)
    client.cookies.set("lang", "en")
    link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN,
                                  read_access=True, trends_access=True)
    db.commit()
    path = f"/join/{link.token}"
    _page, token = join_csrf(client, path)
    payload = form(token, subject.id)
    submitted = client.post(path, data={**payload, "csrf_token": token, "altcha": captcha(client)})
    assert submitted.status_code == 200 and "Check your e-mail" in submitted.text
    assert db.get(ProjectMember, (project.id, payload["email"])) is None
    pending = db.scalar(select(PendingJoin).where(PendingJoin.email == payload["email"]))
    assert pending is not None and pending.applied_at is None

    verify = verify_link(outbox, payload["email"])
    recipient_message = next(msg for msg in outbox if msg["To"] == payload["email"])
    assert "Hidden Learner" not in recipient_message.as_string() and "5e" not in recipient_message.as_string()
    assert client.get(verify).status_code == 303
    confirmed = client.post("/auth/verify", data={
        "csrf_token": auth_csrf(client), "password": payload["password"],
    })
    assert confirmed.status_code == 200
    db.expire_all()
    member = db.get(ProjectMember, (project.id, payload["email"]))
    assert member and member.role == "teacher" and member.read_access and member.trends_access
    assert member.is_admin is False and member.joined_link_id == link.id and member.joined_at
    assert db.get(AccountPref, payload["email"]).anonymous_default is True
    subjects = db.scalars(select(ProjectTeacherSubject).where(
        ProjectTeacherSubject.project_id == project.id,
        ProjectTeacherSubject.email == payload["email"])).all()
    assert [row.subject_id for row in subjects] == [subject.id]
    account = db.scalar(select(Account).where(Account.email == payload["email"]))
    assert account.name == "Daniel Rossi" and account.domain_exempt is False
    assert db.get(PendingJoin, pending.id).applied_at is not None
    admin_messages = [msg for msg in outbox if msg["To"] == ADMIN]
    assert len(admin_messages) == 1 and "Daniel Rossi" in admin_messages[0]["Subject"]
    manager_messages = [msg for msg in outbox if msg["To"] == manager]
    assert len(manager_messages) == 1
    admin_text = manager_messages[0].get_body(("plain",)).get_content()
    assert "joined Term support as a teacher" in admin_text
    assert "Link: Teacher · valid until Thu 10 Dec 2026" in admin_text


def test_repeated_submission_is_one_pending_join_and_one_admin_notice(
        client, db, link_world, outbox):
    project, subject = link_world
    link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
    db.commit()
    path = f"/join/{link.token}"
    payload = form("", subject.id, email="repeat@school.demo.edu")
    for _ in range(2):
        _page, token = join_csrf(client, path)
        assert client.post(path, data={**payload, "csrf_token": token,
                                      "altcha": captcha(client)}).status_code == 200
    assert len(db.scalars(select(PendingJoin).where(
        PendingJoin.email == payload["email"])).all()) == 1

    verify = verify_link(outbox, payload["email"])
    client.get(verify)
    client.post("/auth/verify", data={"csrf_token": auth_csrf(client),
                                      "password": payload["password"]})
    db.expire_all()
    assert db.get(ProjectMember, (project.id, payload["email"])) is not None
    assert len([msg for msg in outbox if msg["To"] == ADMIN]) == 1


def test_revocation_before_confirmation_blocks_pending_but_expiry_does_not(
        client, db, link_world, outbox):
    project, subject = link_world
    for local, revoke in (("revoked", True), ("expired", False)):
        email = f"{local}@school.demo.edu"
        link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
        db.commit()
        path = f"/join/{link.token}"
        _page, token = join_csrf(client, path)
        assert client.post(path, data={**form(token, subject.id, email=email),
                                      "csrf_token": token, "altcha": captcha(client)}).status_code == 200
        if revoke:
            join_links.revoke_link(db, link, ADMIN)
        else:
            pending = db.scalar(select(PendingJoin).where(PendingJoin.email == email))
            link.valid_until = pending.submitted_at + timedelta(microseconds=1)
        db.commit()
        verify = verify_link(outbox, email)
        client.get(verify)
        client.post("/auth/verify", data={"csrf_token": auth_csrf(client),
                                           "password": "Correct-Horse-72"})
        db.expire_all()
        assert (db.get(ProjectMember, (project.id, email)) is not None) is (not revoke)


def test_existing_account_gets_same_page_then_signs_in_and_confirms(
        client, new_client, login, db, link_world, outbox):
    project, subject = link_world
    email = "existing@school.demo.edu"
    db.add(Account(email=email, name="Existing Person", lang="en", status="active",
                   created_at=datetime(2026, 1, 1)))
    link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
    db.commit()
    path = f"/join/{link.token}"
    client.cookies.set("lang", "en")
    _page, token = join_csrf(client, path)
    response = client.post(path, data={**form(token, subject.id, email=email),
                                      "csrf_token": token, "altcha": captcha(client)})
    assert response.status_code == 200 and "Check your e-mail" in response.text
    assert db.get(ProjectMember, (project.id, email)) is None
    assert db.scalar(select(PendingJoin).where(PendingJoin.email == email)).verify_token_id is None
    message = next(msg for msg in outbox if msg["To"] == email)
    assert "already have an account" in message["Subject"]
    existing_text = message.get_body(("plain",)).get_content()
    assert f"/join/{link.token}" in existing_text
    assert "Someone used an invitation link to join Term support with this address" in existing_text
    assert "If it wasn't you, ignore this e-mail — nothing changes in your account." in existing_text

    signed = new_client()
    signed.cookies.set("lang", "en")
    assert login(signed, email, name="Existing Person").status_code == 303
    db.expire_all()
    assert db.get(ProjectMember, (project.id, email)) is None
    confirmation = signed.get(path)
    assert confirmation.status_code == 200 and "Join Term support as a teacher?" in confirmation.text
    joined = signed.post(path, data={"csrf_token": csrf(signed), "confirm_email": email})
    assert joined.status_code == 303
    db.expire_all()
    assert db.get(ProjectMember, (project.id, email)).is_admin is False


def test_google_join_uses_project_domain_and_creates_domain_exempt_account(
        client, login, db, link_world):
    project, subject = link_world
    link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
    db.commit()
    path = f"/join/{link.token}"
    email = "google.person@outside.org"
    _page, token = join_csrf(client, path)
    refused = client.post(path + "/google", data={
        **form(token, subject.id, email=email), "csrf_token": token, "altcha": captcha(client),
    })
    assert refused.status_code == 400
    assert db.scalar(select(PendingJoin).where(PendingJoin.email == email)) is None

    global_rule = db.get(GlobalDomainRule, "teacher")
    if global_rule:
        global_rule.domains = ["outside.org"]
    db.get(ProjectDomainRule, (project.id, "teacher")).domains = ["outside.org"]
    db.commit()
    _page, token = join_csrf(client, path)
    started = client.post(path + "/google", data={
        **form(token, subject.id, email=email), "csrf_token": token, "altcha": captcha(client),
    })
    assert started.status_code == 303 and started.headers["location"] == "/auth/google"
    assert db.get(ProjectMember, (project.id, email)) is None
    callback = login(client, email, name="Google Person")
    assert callback.status_code == 303
    db.expire_all()
    account = db.scalar(select(Account).where(Account.email == email))
    assert account and account.google_sub and account.domain_exempt is True
    member = db.get(ProjectMember, (project.id, email))
    assert member and member.is_admin is False and member.joined_link_id == link.id


def test_google_pending_is_refused_when_link_was_revoked(client, login, db, link_world):
    project, subject = link_world
    global_rule = db.get(GlobalDomainRule, "teacher")
    if global_rule:
        global_rule.domains = ["outside.org"]
    db.get(ProjectDomainRule, (project.id, "teacher")).domains = ["outside.org"]
    link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
    db.commit()
    path = f"/join/{link.token}"
    email = "revoked.google@outside.org"
    _page, token = join_csrf(client, path)
    assert client.post(path + "/google", data={
        **form(token, subject.id, email=email), "csrf_token": token, "altcha": captcha(client),
    }).status_code == 303
    join_links.revoke_link(db, link, ADMIN)
    db.commit()
    assert login(client, email).status_code == 403
    db.expire_all()
    assert db.scalar(select(Account).where(Account.email == email)) is None
    assert db.get(ProjectMember, (project.id, email)) is None


def test_link_isolation_and_admin_guard(admin, new_client, login, db, link_world):
    project, _subject = link_world
    other_student = Student(name="Other Learner", class_label="6e")
    db.add(other_student)
    db.flush()
    other = projects.create_project(db, names={"en": "Other project"}, student_id=other_student.id,
                                    by_email=ADMIN, start_date=None)
    link = join_links.create_link(db, project_id=project.id, role="reader", created_by=ADMIN)
    db.commit()
    outsider_email = "manager@school.demo.edu"
    db.add(Account(email=outsider_email, name="Manager", lang="en", status="active",
                   created_at=datetime(2026, 1, 1)))
    access.add_member(db, other.id, outsider_email, "teacher", ADMIN, is_admin=True)
    db.commit()
    outsider = new_client()
    assert login(outsider, outsider_email).status_code == 303
    assert outsider.get(f"/admin/projects/{project.id}/members/invite?mode=link").status_code == 403
    assert outsider.post(f"/admin/projects/{project.id}/invitation-links/{link.id}/revoke",
                         data={"csrf_token": csrf(outsider)}).status_code == 403
    db.expire_all()
    assert db.get(InvitationLink, link.id).revoked_at is None


def test_join_rate_limit_and_pending_purge_follow_auth_limits(client, db, link_world):
    project, subject = link_world
    link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
    stale = PendingJoin(link_id=link.id, email="stale@school.demo.edu", first_name="Stale",
                        last_name="Person", subject_ids=[subject.id], anonymous=False, lang="en",
                        submitted_at=datetime(2026, 11, 20))
    db.add(stale)
    for _ in range(client.app.state.auth.config.ip_limit):
        client.app.state.auth.ip_record(db, "testclient")
    db.commit()
    path = f"/join/{link.token}"
    _page, token = join_csrf(client, path)
    limited = client.post(path, data={**form(token, subject.id), "csrf_token": token,
                                      "altcha": captcha(client)})
    assert limited.status_code == 429
    assert join_links.purge_pending(
        db, client.app.state.auth.now() - client.app.state.auth.config.unverified_purge_after) == 1
    db.commit()
    assert db.get(PendingJoin, stale.id) is None


def _browser(pages, width):
    from tests.conftest import forbid_in_fast_lane
    forbid_in_fast_lane("A browser test")
    sync_api = pytest.importorskip("playwright.sync_api")

    def route(rt, req):
        path = req.url.split("app.local", 1)[1].split("?", 1)[0]
        if path.startswith("/static/"):
            file = STATIC / path[8:]
            if file.is_file():
                rt.fulfill(status=200, body=file.read_bytes(),
                           content_type=mimetypes.guess_type(str(file))[0] or "text/plain")
                return
        if path.startswith("/auth/static/"):
            from baltcore_auth import Auth
            file = Path(Auth.static_dir) / path[len("/auth/static/"):]
            if file.is_file():
                rt.fulfill(status=200, body=file.read_bytes(),
                           content_type=mimetypes.guess_type(str(file))[0] or "text/plain")
                return
        response = pages.get(path)
        rt.fulfill(status=response.status_code if response else 404,
                   body=response.content if response else b"",
                   content_type="text/html")

    pw = sync_api.sync_playwright().start()
    try:
        browser = pw.chromium.launch()
    except Exception as exc:  # pragma: no cover - Chromium is optional locally
        pw.stop()
        if os.environ.get("DIARY_REQUIRE_BROWSER") == "1":
            pytest.fail(f"chromium unavailable in the browser CI job: {exc}")
        pytest.skip(f"chromium unavailable: {exc}")
    context = browser.new_context(viewport={"width": width, "height": 900})
    context.route("**/*", route)
    return pw, browser, context.new_page()


@pytest.mark.parametrize("width", [1280, 390])
def test_sheets_01_to_06_have_mockup_structure_and_no_horizontal_overflow(
        admin, client, db, link_world, outbox, width):
    admin.cookies.set("lang", "en")
    client.cookies.set("lang", "en")
    project, subject = link_world
    sheet1 = admin.get(f"/admin/projects/{project.id}/members/invite?mode=link")
    sheet2 = admin.post(f"/admin/projects/{project.id}/members/invite", data={
        "csrf_token": csrf(admin), "mode": "link", "role": "teacher", "valid_mode": "seven",
    })
    link = db.scalars(select(InvitationLink).where(
        InvitationLink.project_id == project.id).order_by(InvitationLink.id.desc())).first()
    sheet3 = admin.get(f"/admin/projects/{project.id}/members")
    sheet4, token = join_csrf(client, f"/join/{link.token}")
    sheet5 = client.post(f"/join/{link.token}", data={
        **form(token, subject.id, email="kept@outside.org"),
        "csrf_token": token, "altcha": captcha(client),
    })
    sheet4, token = join_csrf(client, f"/join/{link.token}")
    sheet6 = client.post(f"/join/{link.token}", data={
        **form(token, subject.id, email="layout@school.demo.edu"),
        "csrf_token": token, "altcha": captcha(client),
    })
    pages = {f"/sheet/{n}": response for n, response in enumerate(
        (sheet1, sheet2, sheet3, sheet4, sheet5, sheet6), start=1)}
    pw, browser, page = _browser(pages, width)
    try:
        selectors = (".a9-invite-tabs", ".a9-link-result", ".a9-links-card",
                     ".join-for", ".alert.danger", ".confirm-icon")
        for number, selector in enumerate(selectors, start=1):
            page.goto(f"http://app.local/sheet/{number}")
            assert page.locator(selector).count() >= 1, (number, selector)
            assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
            if number == 3:
                assert page.eval_on_selector_all(
                    ".a9-link-row", "els => els.length > 0 && els.every(el => el.children.length === 5)")
            if number == 4:
                heights = page.eval_on_selector_all(
                    "#j-email, #j-first, #j-last", "els => els.map(el => el.getBoundingClientRect().height)")
                assert len(heights) == 3 and max(heights) == min(heights)
    finally:
        browser.close()
        pw.stop()


def test_google_pending_typed_for_someone_else_never_joins_them_on_their_own_login(
        client, new_client, login, db, link_world):
    """Review fix: the Google path stored its pending join as "apply at the next login" before Google proved
    the address, so typing a colleague's e-mail and leaving made that colleague join on their own next sign-in.
    It now applies only after Google proved that address in the browser session that started it."""
    project, subject = link_world
    victim = "colleague@school.demo.edu"
    db.add(Account(email=victim, name="Colleague", lang="en", status="active",
                   created_at=datetime(2026, 1, 1)))
    link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
    db.commit()
    path = f"/join/{link.token}"
    _page, token = join_csrf(client, path)
    started = client.post(path + "/google", data={
        **form(token, subject.id, email=victim), "csrf_token": token, "altcha": captcha(client)})
    assert started.status_code == 303       # the attacker never completes Google as the colleague
    own = new_client()
    assert login(own, victim, name="Colleague").status_code == 303   # the colleague's own sign-in
    db.expire_all()
    assert db.get(ProjectMember, (project.id, victim)) is None


def test_signed_in_confirmation_returns_to_the_home_page(client, new_client, login, db, link_world):
    project, _subject = link_world
    email = "parent.join@school.demo.edu"
    link = join_links.create_link(db, project_id=project.id, role="parent", created_by=ADMIN)
    db.commit()
    signed = new_client()
    assert login(signed, email, name="Parent Join").status_code == 303
    path = f"/join/{link.token}"
    signed.get(path)
    joined = signed.post(path, data={"csrf_token": csrf(signed), "confirm_email": email})
    assert joined.status_code == 303 and joined.headers["location"] == "/"
    db.expire_all()
    assert db.get(ProjectMember, (project.id, email)) is not None
