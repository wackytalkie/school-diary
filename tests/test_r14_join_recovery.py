"""Round 14: a link submission keeps every verification-token identity it issued."""
from __future__ import annotations

from datetime import datetime

from baltcore_auth import Account, passwords
from baltcore_auth.models import PURPOSE_VERIFY, Token
from sqlalchemy import select

from app import access, join_links, migrate14
from app.db import AccountPref, PendingJoin, ProjectMember, ProjectTeacherSubject
from tests.conftest import ADMIN, auth_csrf
from tests.test_r11_join_links import (captcha, form, join_csrf, link_world, outbox,  # noqa: F401
                                      settings, verify_link_from_message)


def test_round14_token_identity_migration_is_backward_compatible_and_idempotent(tmp_path):
    from sqlalchemy import create_engine, inspect, text

    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE pending_joins (id INTEGER PRIMARY KEY, verify_token_id INTEGER NULL)"
        ))
        connection.execute(text("INSERT INTO pending_joins (id, verify_token_id) VALUES (1, 9)"))
    assert migrate14.migrate(engine) == ["pending_joins.verify_token_ids"]
    assert migrate14.migrate(engine) == []
    assert "verify_token_ids" in {column["name"] for column in inspect(engine).get_columns("pending_joins")}
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT verify_token_ids FROM pending_joins WHERE id = 1"
        )).scalar_one() == "[]"
    engine.dispose()


def _password_login(client, email: str, password: str):
    return client.post("/auth/login", data={
        "csrf_token": auth_csrf(client), "email": email, "password": password,
        "altcha": captcha(client),
    })


def test_first_verification_mail_survives_resubmit_and_applies_latest_join_form(
        client, new_client, db, link_world, outbox):
    project, subject = link_world
    manager = "project.manager@school.demo.edu"
    db.add(Account(email=manager, name="Project Manager", lang="en", status="active",
                   created_at=datetime(2026, 1, 1)))
    access.add_member(db, project.id, manager, "teacher", ADMIN, is_admin=True)
    link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
    db.commit()
    path = f"/join/{link.token}"
    email = "recovered@school.demo.edu"

    _page, csrf_token = join_csrf(client, path)
    first = form(csrf_token, subject.id, email=email)
    first["password"] = first["confirm"] = "First-Horse-72"
    assert client.post(path, data={**first, "csrf_token": csrf_token,
                                   "altcha": captcha(client)}).status_code == 200
    first_mail = next(msg for msg in outbox if msg["To"] == email)
    first_verify = verify_link_from_message(first_mail)

    _page, csrf_token = join_csrf(client, path)
    second = form(csrf_token, subject.id, email=email)
    second.update({"first_name": "Sandra", "last_name": "Davydenko",
                   "password": "Second-Horse-73", "confirm": "Second-Horse-73"})
    assert client.post(path, data={**second, "csrf_token": csrf_token,
                                   "altcha": captcha(client)}).status_code == 200

    pending = db.scalar(select(PendingJoin).where(PendingJoin.email == email))
    assert len(pending.verify_token_ids) == 2
    assert pending.verify_token_ids[0] != pending.verify_token_ids[1]

    # Production sequence: use token A after submission B. Consuming A also
    # invalidates B, but A still belongs to this pending join by identity.
    assert client.get(first_verify).status_code == 303
    assert client.post("/auth/verify", data={
        "csrf_token": auth_csrf(client), "password": "First-Horse-72",
    }).status_code == 200
    signed = new_client()
    assert _password_login(signed, email, "First-Horse-72").status_code == 303

    db.expire_all()
    member = db.get(ProjectMember, (project.id, email))
    assert member is not None and member.role == "teacher" and member.joined_link_id == link.id
    assert db.get(AccountPref, email).anonymous_default is True
    assert db.scalar(select(Account).where(Account.email == email)).name == "Sandra Davydenko"
    assert [row.subject_id for row in db.scalars(select(ProjectTeacherSubject).where(
        ProjectTeacherSubject.project_id == project.id,
        ProjectTeacherSubject.email == email)).all()] == [subject.id]
    assert len([msg for msg in outbox if msg["To"] in (ADMIN, manager)]) == 2


def test_later_password_sign_in_recovers_a_proven_but_unapplied_pending_join(
        client, db, link_world):
    project, subject = link_world
    email, password = "late-recovery@school.demo.edu", "Correct-Horse-72"
    account = Account(email=email, name="Late Recovery", lang="en", status="active",
                      password_hash=passwords.hash_password(password),
                      email_verified_at=datetime(2026, 12, 3, 14),
                      created_at=datetime(2026, 12, 3, 13))
    db.add(account)
    db.flush()
    token = Token(account_id=account.id, purpose=PURPOSE_VERIFY, token_hash="a" * 64,
                  created_at=datetime(2026, 12, 3, 13), expires_at=datetime(2026, 12, 4),
                  used_at=datetime(2026, 12, 3, 14), password_hash=account.password_hash)
    db.add(token)
    db.flush()
    link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
    pending = PendingJoin(
        link_id=link.id, email=email, first_name="Late", last_name="Recovery",
        subject_ids=[subject.id], anonymous=True, lang="en",
        submitted_at=datetime(2026, 12, 3, 13, 30),
        verify_token_ids=[token.id], verify_token_id=token.id,
    )
    db.add(pending)
    db.commit()

    assert _password_login(client, email, password).status_code == 303
    db.expire_all()
    assert db.get(ProjectMember, (project.id, email)) is not None
    assert db.get(PendingJoin, pending.id).applied_at is not None


def test_sign_in_cannot_apply_a_pending_join_without_its_own_used_token(
        client, db, link_world):
    project, subject = link_world
    email, password = "victim@school.demo.edu", "Victim-Horse-72"
    db.add(Account(email=email, name="Address Owner", lang="en", status="active",
                   password_hash=passwords.hash_password(password),
                   email_verified_at=datetime(2026, 1, 1), created_at=datetime(2026, 1, 1)))
    link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
    db.add(PendingJoin(
        link_id=link.id, email=email, first_name="Attacker", last_name="Chosen Name",
        subject_ids=[subject.id], anonymous=True, lang="en",
        submitted_at=datetime(2026, 12, 3, 14), verify_token_ids=[], verify_token_id=None,
    ))
    db.commit()

    assert _password_login(client, email, password).status_code == 303
    db.expire_all()
    assert db.get(ProjectMember, (project.id, email)) is None
    assert db.scalar(select(Account).where(Account.email == email)).name == "Address Owner"


def test_new_anonymous_form_data_cannot_reuse_an_older_proof(
        client, new_client, db, link_world, outbox):
    project, subject = link_world
    email, password = "proved-victim@school.demo.edu", "Victim-Horse-72"
    account = Account(email=email, name="Address Owner", lang="en", status="active",
                      password_hash=passwords.hash_password(password),
                      email_verified_at=datetime(2026, 1, 1), created_at=datetime(2026, 1, 1))
    db.add(account)
    db.flush()
    old_token = Token(account_id=account.id, purpose=PURPOSE_VERIFY, token_hash="b" * 64,
                      created_at=datetime(2026, 12, 3, 12), expires_at=datetime(2026, 12, 4),
                      used_at=datetime(2026, 12, 3, 13), password_hash=account.password_hash)
    db.add(old_token)
    db.flush()
    link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
    pending = PendingJoin(
        link_id=link.id, email=email, first_name="Original", last_name="Proof",
        subject_ids=[subject.id], anonymous=False, lang="en",
        submitted_at=datetime(2026, 12, 3, 12, 30),
        verify_token_ids=[old_token.id], verify_token_id=old_token.id,
    )
    db.add(pending)
    db.commit()

    path = f"/join/{link.token}"
    _page, token = join_csrf(client, path)
    payload = form(token, subject.id, email=email)
    payload.update({"first_name": "Attacker", "last_name": "Overwrite"})
    assert client.post(path, data={**payload, "csrf_token": token,
                                   "altcha": captcha(client)}).status_code == 200
    db.expire_all()
    assert db.get(PendingJoin, pending.id).verify_token_id is None

    owner = new_client()
    assert _password_login(owner, email, password).status_code == 303
    db.expire_all()
    assert db.get(ProjectMember, (project.id, email)) is None
    assert db.scalar(select(Account).where(Account.email == email)).name == "Address Owner"


def test_only_the_consumed_token_proves_its_pending_join_whatever_the_session_holds(app, db, link_world):
    """Two pending joins of one address (two links), each with its own token. Consuming A while B is loaded in the
    same session (and invalidated by the consumption) must apply A's pending join only."""
    project, subject = link_world
    email = "two-links@school.demo.edu"
    account = Account(email=email, name="Two Links", lang="en", status="pending",
                      created_at=datetime(2026, 12, 3, 13))
    db.add(account)
    db.flush()
    made = []
    for letter, password in (("a", "First-Horse-72"), ("b", "Second-Horse-73")):
        token = Token(account_id=account.id, purpose=PURPOSE_VERIFY, token_hash=letter * 64,
                      created_at=datetime(2026, 12, 3, 13), expires_at=datetime(2099, 1, 1),
                      password_hash=passwords.hash_password(password), name="Two Links", lang="en")
        db.add(token)
        db.flush()
        link = join_links.create_link(db, project_id=project.id, role="teacher", created_by=ADMIN)
        other = project if letter == "a" else None
        pending = PendingJoin(link_id=link.id, email=email, first_name="Two", last_name="Links",
                              subject_ids=[subject.id], anonymous=False, lang="en",
                              submitted_at=datetime.now(), verify_token_ids=[token.id])
        db.add(pending)
        db.flush()
        made.append((token, pending, other))
    db.commit()
    (token_a, pending_a, _), (token_b, pending_b, _) = made
    loaded_b = db.get(Token, token_b.id)            # B sits in the session when A is consumed
    assert loaded_b is not None
    app.state.auth.complete_verify(db, db.get(Token, token_a.id), db.get(Account, account.id))
    db.expire_all()
    assert db.get(PendingJoin, pending_a.id).applied_at is not None
    assert db.get(PendingJoin, pending_b.id).verify_token_id is None
