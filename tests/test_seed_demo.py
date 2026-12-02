from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

import pytest
from baltcore_auth import Account
from sqlalchemy import func, select

from app import access, charts7, mailer
from app.db import (Absence, Campaign, Entry, HolidaySeries, NotifyLog, ProjectMember, Question,
                    SavedChartView, ScheduleVersion, Stage, Student, User)
from scripts import seed_demo


ROOT = Path(__file__).resolve().parent.parent


def test_seed_script_is_shipped_in_the_app_image():
    assert "!scripts/seed_demo.py" in (ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert "COPY scripts/seed_demo.py ./scripts/seed_demo.py" in (ROOT / "Dockerfile").read_text(encoding="utf-8")


@pytest.mark.parametrize("address", [
    "person@example.com", "person@sub.example.org", "person@example.net",
    "person@school.test", "person@school.example", "person@school.invalid",
    "person@school.localhost", "Name <person@deep.school.test>",
])
def test_reserved_recipient_domains(address):
    assert mailer.reserved_recipient_domain(address)


def test_raw_smtp_sender_never_connects_for_reserved_recipient(settings, monkeypatch):
    class ForbiddenSMTP:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("SMTP must not be opened")

    monkeypatch.setattr(mailer.smtplib, "SMTP", ForbiddenSMTP)
    msg = EmailMessage()
    msg["To"] = "Demo <person@sub.example.net>"
    msg["From"] = "sender@live-mail.edu"
    msg["Subject"] = "Demo"
    msg.set_content("Demo")
    with pytest.raises(mailer.ReservedRecipientError):
        mailer.smtp_send(settings.with_(smtp_user="u", smtp_password="p",
                                        mail_from="sender@live-mail.edu"), msg)


def test_auth_mail_sender_silently_skips_reserved_address(app, db, monkeypatch, caplog):
    calls = []
    caplog.set_level("INFO", logger="app.main")
    monkeypatch.setattr(app.state, "mail_sender", lambda *_args: calls.append(True))
    result = app.state.auth.import_invites(db, "auth.guard@example.net; Guard", "fr",
                                           allow_any_domain=True)
    assert calls == []
    assert [account.email for account in result.sent] == ["auth.guard@example.net"]
    assert "reserved non-deliverable recipient domain" in caplog.text


def test_seed_demo_create_visibility_mail_guard_and_delete(app, db, monkeypatch):
    original_projects = {row.id: dict(row.name or {}) for row in db.scalars(select(Campaign)).all()}
    outbox = []
    monkeypatch.setattr(app.state, "mail_sender", lambda _settings, msg: outbox.append(msg))

    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    project_id = result["project_id"]
    assert project is not None and project.name["fr"] == seed_demo.PROJECT_FR
    assert project.public_holidays == "lt"
    assert db.get(Student, project.student_id).label == "Démo · Élève (5e)"
    assert len(project.stages) == 4
    assert db.scalar(select(func.count(ProjectMember.email)).where(
        ProjectMember.project_id == project.id)) == 9
    assert db.scalar(select(func.count(Question.id)).join(Stage).where(Stage.campaign_id == project.id)) == 14
    assert db.scalar(select(func.count(ScheduleVersion.id)).join(Stage).where(Stage.campaign_id == project.id)) == 7
    assert db.scalar(select(func.count(Absence.id)).where(Absence.student_id == project.student_id)) == 2
    assert result["entries"] >= 150 and result["first_day"] == seed_demo.PROJECT_START
    assert result["last_day"] == seed_demo.TODAY and result["no_lessons"] == 4

    member_by_email = {row.email: row for row in db.scalars(select(ProjectMember).where(
        ProjectMember.project_id == project.id)).all()}
    assert member_by_email[seed_demo.PROJECT_ADMIN].is_admin
    assert member_by_email[seed_demo.PARENTS[0]].read_access
    assert member_by_email[seed_demo.READER].role == "reader"
    for email in seed_demo.EMAILS:
        assert project.id in access.visible_project_ids(db, email)
    assert all(charts7.has_chart_access(db, project.id, email) for email in seed_demo.TEACHERS)
    assert charts7.has_chart_access(db, project.id, seed_demo.PARENTS[0])
    assert not charts7.has_chart_access(db, project.id, seed_demo.PARENTS[1])
    view = db.scalar(select(SavedChartView).where(SavedChartView.project_id == project.id))
    assert view and view.shared and view.is_default and view.name == "Concentration par matière"

    with pytest.raises(seed_demo.DemoError, match="existe déjà"):
        seed_demo.create_demo(app)
    assert db.scalar(select(func.count(Campaign.id)).where(Campaign.id == project.id)) == 1

    demo_entry = db.scalar(select(Entry).join(Stage).where(Stage.campaign_id == project.id).limit(1))
    configured = app.state.settings.with_(smtp_user="u", smtp_password="p",
                                          mail_from="sender@live-mail.edu")
    ok, reason = mailer.deliver(
        db, configured, app.state.mail_sender, seed_demo.TEACHERS[0], demo_entry.id,
        lambda: EmailMessage(), kind="demo")
    assert not ok and reason.startswith(mailer.RESERVED_DOMAIN)
    assert outbox == []
    logs = list(db.scalars(select(NotifyLog).where(NotifyLog.project_id == project.id)).all())
    assert logs and all(not row.ok and row.error.startswith(mailer.RESERVED_DOMAIN) for row in logs)

    deleted = seed_demo.delete_demo(app)
    db.expire_all()
    assert deleted == {"projects": 1, "accounts": 9, "entries": result["entries"], "students": 1}
    assert {row.id: dict(row.name or {}) for row in db.scalars(select(Campaign)).all()} == original_projects
    assert db.scalar(select(Campaign).where(Campaign.id == project_id)) is None
    assert db.scalar(select(Student).where(Student.name == seed_demo.STUDENT_NAME,
                                           Student.class_label == seed_demo.STUDENT_CLASS)) is None
    assert db.scalar(select(HolidaySeries).where(HolidaySeries.name == seed_demo.SERIES_NAME)) is None
    assert not db.scalars(select(Account).where(Account.email.in_(seed_demo.EMAILS))).all()
    assert not db.scalars(select(User).where(User.email.in_(seed_demo.EMAILS))).all()
    assert not db.scalars(select(Question).where(Question.key.like("demo_%"))).all()
    assert not db.scalars(select(NotifyLog).where(NotifyLog.project_id == project_id)).all()
