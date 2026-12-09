from __future__ import annotations

from sqlalchemy import select

from app.db import AuditEvent
from tests.conftest import ADMIN, TEACHER_A, account_by_email, csrf, post_entry, provision_account


def _events(app, action):
    with app.state.sessionmaker() as db:
        return list(db.scalars(select(AuditEvent).where(AuditEvent.action == action)
                               .order_by(AuditEvent.id)).all())


def test_google_login_and_failed_login_survive_the_request(client, login, app):
    assert login(client, "unknown.person@example.org").status_code == 403
    failed = _events(app, "auth.login_failed")[-1]
    assert failed.actor_email == "unknown.person@example.org"
    assert failed.result == "denied" and failed.meta == {"method": "google"}

    assert login(client, TEACHER_A, name="Dana Teacher").status_code == 303
    success = _events(app, "auth.login")[-1]
    assert success.actor_email == TEACHER_A and success.result == "ok"
    assert success.meta == {"method": "google"}


def test_answer_submit_edit_delete_never_logs_answer_content(teacher, app, db):
    assert post_entry(teacher, {"mood": "4", "incident": "no", "context": "lesson",
                                "notes": "Private response"}).status_code == 303
    submitted = _events(app, "answer.submitted")[-1]
    assert submitted.actor_email == TEACHER_A and submitted.project_id is not None
    assert set(submitted.meta) == {"questionnaire_id", "period_key"} and submitted.changes is None
    assert "Private response" not in str(submitted.meta)

    entry = db.scalars(select(__import__("app.db", fromlist=["Entry"]).Entry)
                       .order_by(__import__("app.db", fromlist=["Entry"]).Entry.id.desc())).first()
    assert post_entry(teacher, {"mood": "3", "incident": "no", "context": "lesson", "notes": "Changed"},
                      path=f"/entries/{entry.id}").status_code == 303
    edited = _events(app, "answer.edited")[-1]
    assert edited.object_id == str(entry.id) and "Changed" not in str(edited.meta) + str(edited.changes)

    response = teacher.post(f"/entries/{entry.id}/delete", data={"csrf_token": csrf(teacher)})
    assert response.status_code == 303
    deleted = _events(app, "answer.deleted")[-1]
    assert deleted.object_id == str(entry.id) and deleted.result == "ok"


def test_people_block_and_data_export_events(admin, app, db):
    provision_account(db, "sam.student@school.demo.edu", "Sam Student")
    account = account_by_email(db, "sam.student@school.demo.edu")
    response = admin.post(f"/admin/users/{account.id}/block", data={"csrf_token": csrf(admin)})
    assert response.status_code == 303
    blocked = _events(app, "access.account_blocked")[-1]
    assert blocked.actor_email == ADMIN and blocked.object_type == "account" and blocked.result == "ok"

    response = admin.get("/admin/export.csv")
    assert response.status_code == 200
    exported = _events(app, "data.export_csv")[-1]
    assert exported.actor_email == ADMIN and exported.object_type == "export" and exported.ip is None


def test_denied_mutation_is_recorded_in_independent_transaction(teacher, app):
    response = teacher.post("/admin/settings/domains", data={"csrf_token": csrf(teacher)})
    assert response.status_code == 403
    event = _events(app, "settings.domain_rules_changed")[-1]
    assert event.actor_email == TEACHER_A and event.result == "denied" and event.project_id is None
