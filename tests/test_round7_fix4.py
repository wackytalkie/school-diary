"""Round-7 final independent-review regressions.

Each test in this module fails against the pre-fix4 base.
"""
from __future__ import annotations

from datetime import date, datetime

from baltcore_auth import Account
from sqlalchemy import select

from app import ownership, set_owner, users
from app.db import (Administrator, Campaign, CampaignReader, ProjectMember, SavedChartView,
                    SentMail, Student, make_sessionmaker)
from app.main import create_app
from app.migrate7b import owner_email, set_owner_email
from tests.helpers5 import account


def test_fresh_database_creates_first_configured_owner_and_logs_password_link(
        settings, tmp_path, caplog):
    first = "z-first@example.test"
    second = "a-second@example.test"
    cfg = settings.with_(database_path=str(tmp_path / "fresh-owner.db"),
                         admin_emails=(first, second), site_name="", site_copyright="")
    with caplog.at_level("WARNING"):
        application = create_app(cfg)
    try:
        with application.state.sessionmaker() as db:
            owner = db.scalar(select(Account).where(Account.email == first))
            assert owner_email(db) == first
            assert owner is not None and owner.status == "invited"
            assert db.scalar(select(Account).where(Account.email == second)) is None
        assert "one-time link" in caplog.text and "/auth/invite/" in caplog.text
        assert application.state.auth.config.google_always(first) is True
    finally:
        application.state.sessionmaker.kw["bind"].dispose()


def test_set_owner_creates_missing_account_and_prints_password_link(settings, tmp_path, monkeypatch, capsys):
    path = tmp_path / "recovery.db"
    cfg = settings.with_(database_path=str(path), admin_emails=("bootstrap@example.test",))
    monkeypatch.setattr(set_owner.Settings, "from_env", staticmethod(lambda: cfg))
    assert set_owner.main(["replacement@example.test"]) == 0
    output = capsys.readouterr().out
    assert "owner set to replacement@example.test" in output
    assert "password link:" in output and "/auth/invite/" in output
    sessions = make_sessionmaker(str(path))
    try:
        with sessions() as db:
            replacement = db.scalar(select(Account).where(Account.email == "replacement@example.test"))
            assert replacement is not None and replacement.status == "invited"
            assert owner_email(db) == "replacement@example.test"
    finally:
        sessions.kw["bind"].dispose()


def test_language_catalog_brand_is_kept_when_deployment_overrides_are_empty(settings, tmp_path):
    cfg = settings.with_(database_path=str(tmp_path / "brand.db"), site_name="", site_copyright="",
                         admin_emails=("owner@example.test",))
    application = create_app(cfg)
    try:
        assert application.state.translations.translator("fr")("app.title") == "Journal de suivi"
        assert application.state.translations.translator("lt")("app.title") == "Stebėjimo dienoraštis"
        assert application.state.translations.translator("en")("app.title") == "Follow-up diary"
        for language in ("fr", "lt", "en"):
            footer = application.state.translations.translator(language)("m5.brand_footer")
            assert "testserver" in footer and "example.org" not in footer and "school.demo.edu" not in footer
    finally:
        application.state.sessionmaker.kw["bind"].dispose()


def test_email_change_cascades_every_account_keyed_table(db):
    old, new = "old.key@school.demo.edu", "new.key@school.demo.edu"
    account(db, old, "Old Key")
    owner = db.scalar(select(Account).where(Account.email == old))
    student = Student(name="Cascade Student", class_label="5e")
    db.add(student); db.flush()
    project = Campaign(name={"fr": "Cascade"}, start_date=date(2027, 1, 1), status="draft",
                       final_thanks={}, student_id=student.id)
    db.add(project); db.flush()
    db.add_all([
        ProjectMember(project_id=project.id, email=old, role="reader", added_by=old),
        CampaignReader(campaign_id=project.id, email=old),
        Administrator(email=old, added_by=old),
        SentMail(kind="reminder", campaign_id=project.id, stage_id=0, email=old,
                 period_key="p", sent_at=datetime(2027, 1, 1), ok=True, attempts=1, error=""),
        SavedChartView(project_id=project.id, owner_email=old, name="Mine", shared=False,
                       is_default=False, params={}),
    ])
    db.commit()
    users.edit_account(db, owner, name="New Key", email=new, by_email=owner_email(db))
    db.commit()
    assert db.get(ProjectMember, (project.id, new)).added_by == new
    assert db.get(CampaignReader, (project.id, new)) is not None
    assert db.get(Administrator, new).added_by == new
    assert db.scalar(select(SentMail).where(SentMail.email == new)) is not None
    assert db.scalar(select(SavedChartView).where(SavedChartView.owner_email == new)) is not None


def test_owner_transfer_without_rights_deletes_only_personal_saved_views(db):
    old, new = "old.owner@school.demo.edu", "new.owner@school.demo.edu"
    account(db, old, "Old Owner")
    account(db, new, "New Owner")
    candidate = db.scalar(select(Account).where(Account.email == new))
    candidate.password_hash = "set"
    set_owner_email(db, old)
    student = Student(name="Transfer Student", class_label="5e")
    db.add(student); db.flush()
    project = Campaign(name={"fr": "Transfer"}, start_date=date(2027, 1, 1), status="draft",
                       final_thanks={}, student_id=student.id)
    db.add(project); db.flush()
    personal = SavedChartView(project_id=project.id, owner_email=old, name="Personal", shared=False,
                              is_default=False, params={})
    shared = SavedChartView(project_id=project.id, owner_email=old, name="Shared", shared=True,
                            is_default=False, params={})
    db.add_all([personal, shared]); db.flush()
    personal_id, shared_id = personal.id, shared.id

    class Auth:
        @staticmethod
        def has_password(_db, account_row):
            return bool(account_row.password_hash)

    ownership.transfer_owner(db, Auth(), current_email=old, new_email=new,
                             confirmation=new, keep_admin=False)
    assert db.get(SavedChartView, personal_id) is None
    assert db.get(SavedChartView, shared_id) is not None
