from __future__ import annotations

import gzip
import hashlib
from datetime import datetime

import pytest
from sqlalchemy import create_engine, func, inspect, select, text

from app import audit, migrate16
from app.db import AuditEvent, Campaign, ProjectMember


def test_record_is_append_only_ip_limited_and_rejects_answer_content(db):
    login = audit.record(db, "auth.login", actor_email="dana.parent@example.org",
                         ip="203.0.113.8", meta={"method": "password"})
    change = audit.record(db, "settings.global_changed", actor_email="dana.parent@example.org",
                          ip="203.0.113.9", changes={"timezone": ["UTC", "Europe/Vilnius"]})
    db.commit()
    assert login.ip == "203.0.113.8"
    assert change.ip is None
    with pytest.raises(ValueError, match="answer content"):
        audit.record(db, "answer.edited", actor_email="dana.parent@example.org",
                     meta={"answers": {"private": "must not be logged"}})
    db.rollback()

    login.result = "error"
    with pytest.raises(ValueError, match="append-only"):
        db.flush()
    db.rollback()
    db.delete(db.get(AuditEvent, login.id))
    with pytest.raises(ValueError, match="append-only"):
        db.flush()
    db.rollback()

    transient = audit.record(db, "project.changed", actor_email="dana.parent@example.org",
                             object_type="project", object_id=999)
    db.flush()
    transient_id = transient.id
    db.rollback()
    assert db.get(AuditEvent, transient_id) is None  # ordinary events join the caller transaction


def test_visibility_owner_all_project_admin_scoped_and_projectless_hidden(db, settings):
    owner = next(iter(settings.admin_emails))
    first = db.scalar(select(Campaign).order_by(Campaign.id))
    second = Campaign(name={"en": "Second project", "fr": "Deuxième projet", "lt": "Antras projektas"},
                      start_date=datetime(2026, 1, 1).date(), status="running")
    db.add(second)
    db.flush()
    db.add(ProjectMember(project_id=first.id, email="sam.admin@school.demo.edu", role="reader",
                         is_admin=True, read_access=True, added_by=owner))
    audit.record(db, "project.changed", actor_email=owner, project_id=first.id,
                 object_type="project", object_id=first.id, object_label="First project")
    audit.record(db, "project.changed", actor_email=owner, project_id=second.id,
                 object_type="project", object_id=second.id, object_label="Second project")
    audit.record(db, "settings.global_changed", actor_email=owner,
                 object_type="settings")
    db.commit()

    owner_rows, owner_total = audit.query(db, owner, settings, {"per_page": 200}, 1)
    admin_rows, admin_total = audit.query(db, "sam.admin@school.demo.edu", settings, {"per_page": 200}, 1)
    assert owner_total >= 3
    assert {row["object_label"] for row in admin_rows} == {"First project"}
    assert admin_total == 1 and admin_rows[0]["project"]["id"] == first.id
    assert audit.visible_projects(db, owner, settings) is None
    assert audit.visible_projects(db, "sam.admin@school.demo.edu", settings) == {first.id}


def test_action_groups_and_query_filters(db, settings):
    owner = next(iter(settings.admin_emails))
    audit.record(db, "data.export_csv", actor_email=owner, object_type="export")
    audit.record(db, "system.mail_run", actor_kind="system", object_type="scheduler",
                 meta={"attempted": 3, "sent": 2, "failed": 1})
    db.commit()
    rows, total = audit.query(db, owner, settings, {"group": "exports"}, 1)
    assert total == 1 and rows[0]["action"] == "data.export_csv" and rows[0]["group"] == "exports"
    assert audit.ACTION_GROUPS["answer.submitted"] == "answers"


# w6 (review 14): the former record()-then-read-back test of "what changed" was circular. Its replacements drive the
# real code: tests/test_r16_w6_audit.py (questionnaire changes through the editor POSTs, with a stale last_seen;
# schedule, respondents and question labels) and the scheduler run below.

def test_scheduler_run_that_sends_records_one_system_event(app, db, new_client, login):
    from app import scheduler as scheduler_service
    from tests.test_r16_today_once import PARENT, _build
    _build(app, db, new_client, login, PARENT, "Dana Parent", "parent")
    sent = []
    settings = app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="diary@example.org")
    env = scheduler_service.SchedEnv(settings, app.state.translations,
                                     lambda _settings, message: sent.append(message), lambda: "Learner")
    before = db.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.action == "system.mail_run"))
    results = scheduler_service.run_due(db, datetime(2026, 12, 9, 14, 0), env)       # 16:00 Vilnius
    assert results and len(sent) == sum(1 for row in results if row["ok"])
    rows = list(db.scalars(select(AuditEvent).where(AuditEvent.action == "system.mail_run")
                           .order_by(AuditEvent.id)).all())[before:]
    assert len(rows) == 1 and rows[0].actor_kind == "system" and audit.ACTION_GROUPS[rows[0].action] == "system"
    kinds: dict[str, int] = {}
    for row in results:
        kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
    # v9.16.1: PARENT is @example.org, a reserved domain the mailer refuses on purpose: "skipped", not "failed".
    assert rows[0].meta == {"planned": rows[0].meta["planned"], "attempted": len(results), "sent": len(sent),
                            "skipped": len(results) - len(sent), "failed": 0, "by_kind": kinds}
    assert rows[0].result == "ok"


def test_migration_is_idempotent_and_builds_filter_indexes(tmp_path):
    path = tmp_path / "old.db"
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE campaigns (id INTEGER PRIMARY KEY)"))
    first = migrate16.migrate(engine)
    second = migrate16.migrate(engine)
    assert "audit_events" in first and second == []
    names = {row["name"] for row in inspect(engine).get_indexes("audit_events")}
    assert {"ix_audit_occurred_id", "ix_audit_project_occurred", "ix_audit_action_occurred"} <= names


def test_startup_event_has_version_and_applied_migrations(app):
    with app.state.sessionmaker() as db:
        row = db.scalars(select(AuditEvent).where(AuditEvent.action == "system.startup")
                         .order_by(AuditEvent.id.desc())).first()
        assert row is not None and row.actor_kind == "system" and row.result == "ok"
        assert set(row.meta) == {"version", "migrations_applied"}
