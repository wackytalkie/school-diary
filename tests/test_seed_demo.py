from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path
import re

import pytest
from baltcore_auth import Account
from sqlalchemy import func, select

from app import access, charts7, mailer
from app.db import (Absence, Campaign, Entry, HolidaySeries, NotifyLog, ProjectMember, ProjectTeacherSubject, Question,
                    QuestionCategory, QuestionGroup, SavedChartView, ScheduleVersion, Stage,
                    StageCategory, StageGroup, Student, User)
from scripts import seed_demo


ROOT = Path(__file__).resolve().parent.parent


def test_seed_script_is_shipped_in_the_app_image():
    assert "!scripts/seed_demo.py" in (ROOT / ".dockerignore").read_text(encoding="utf-8")
    copies = [line.split()[1:-1] for line in (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
              if line.startswith("COPY ") and line.rstrip().endswith("./scripts/")]
    assert any("scripts/seed_demo.py" in sources for sources in copies)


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
    assert db.get(Student, project.student_id).label == "Émile D. · 5e"
    assert len(project.stages) == 3
    assert db.scalar(select(func.count(ProjectMember.email)).where(
        ProjectMember.project_id == project.id)) == 6
    questions = list(db.scalars(select(Question).join(Stage).where(Stage.campaign_id == project.id)).all())
    assert len(questions) == 150
    assert db.scalar(select(func.count(QuestionCategory.id)).where(
        QuestionCategory.project_id == project.id)) == 4
    assert db.scalar(select(func.count(QuestionGroup.id)).join(QuestionCategory).where(
        QuestionCategory.project_id == project.id)) == 21
    assert all(all((row.labels or {}).get(lang) for lang in ("fr", "lt", "en")) for row in questions)
    assert all(row.allow_na for row in questions if row.type in ("scale", "change"))
    assert {row.type for row in questions} >= {"scale", "change", "date", "time", "subject", "text", "choice"}
    assert len([row for row in questions if row.type == "change"]) == 6
    assert all(row.min is None and row.max is None for row in questions if row.type == "change")
    by_key = {row.key: row for row in questions}
    linked_a11 = [by_key["demo_teacher_a_1_1"], by_key["demo_parent_a_1_1"], by_key["demo_student_a_1_4"]]
    assert len({row.link_key for row in linked_a11}) == 1 and linked_a11[0].link_key
    assert by_key["demo_student_a_1_1"].link_key != linked_a11[0].link_key  # linked by meaning, not code
    assert all(row.indicator_id is None for row in questions)
    stage_by_periodicity = {stage.periodicity: stage for stage in project.stages}
    assert set(stage_by_periodicity) == {"daily", "custom"}
    assert sum(stage.periodicity == "daily" for stage in project.stages) == 2
    assert all(stage.show_categories and stage.show_groups for stage in project.stages)
    assert db.scalar(select(func.count(StageCategory.stage_id)).where(
        StageCategory.stage_id.in_([stage.id for stage in project.stages]))) > 0
    assert db.scalar(select(func.count(StageGroup.stage_id)).where(
        StageGroup.stage_id.in_([stage.id for stage in project.stages]))) > 0
    assert db.scalar(select(func.count(ScheduleVersion.id)).join(Stage).where(Stage.campaign_id == project.id)) == 3
    assert db.scalar(select(func.count(Absence.id)).where(Absence.student_id == project.student_id)) == 1
    assert result["entries"] >= 150 and result["first_day"] == seed_demo.PROJECT_START
    assert result["last_day"] == seed_demo.TODAY and result["no_lessons"] == 3
    entries = list(db.scalars(select(Entry).join(Stage).where(Stage.campaign_id == project.id)).all())
    assert any("na" in (entry.answers or {}).values() for entry in entries)
    teacher_stage = next(stage for stage in project.stages if stage.periodicity == "custom")
    expected_lessons = sum(len(__import__("app.schedules", fromlist=["expected_days"]).expected_days(
        db, teacher_stage, email, seed_demo.PROJECT_START, seed_demo.TODAY,
        db.scalar(select(ProjectTeacherSubject.subject_id).where(
            ProjectTeacherSubject.project_id == project.id,
            ProjectTeacherSubject.email == email)))) for email in seed_demo.TEACHERS)
    teacher_entries = sum(entry.stage_id == teacher_stage.id for entry in entries)
    assert teacher_entries < expected_lessons  # deliberate misses and no-lesson events

    member_by_email = {row.email: row for row in db.scalars(select(ProjectMember).where(
        ProjectMember.project_id == project.id)).all()}
    assert member_by_email[seed_demo.PROJECT_ADMIN].is_admin
    assert member_by_email[seed_demo.PARENTS[0]].read_access
    assert member_by_email[seed_demo.READER].role == "reader"
    for email in seed_demo.EMAILS:
        assert project.id in access.visible_project_ids(db, email)
    assert all(charts7.has_chart_access(db, project.id, email) for email in seed_demo.TEACHERS)
    assert charts7.has_chart_access(db, project.id, seed_demo.PARENTS[0])
    view = db.scalar(select(SavedChartView).where(SavedChartView.project_id == project.id))
    assert view and view.shared and view.is_default and view.name == "Attention — comparaison des rôles"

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
    assert deleted == {"projects": 1, "accounts": 6, "entries": result["entries"], "students": 1}
    assert {row.id: dict(row.name or {}) for row in db.scalars(select(Campaign)).all()} == original_projects
    assert db.scalar(select(Campaign).where(Campaign.id == project_id)) is None
    assert db.scalar(select(Student).where(Student.name == seed_demo.STUDENT_NAME,
                                           Student.class_label == seed_demo.STUDENT_CLASS)) is None
    assert db.scalar(select(HolidaySeries).where(HolidaySeries.name == seed_demo.SERIES_NAME)) is None
    assert not db.scalars(select(Account).where(Account.email.in_(seed_demo.EMAILS))).all()
    assert not db.scalars(select(User).where(User.email.in_(seed_demo.EMAILS))).all()
    assert not db.scalars(select(Question).where(Question.key.like("demo_%"))).all()
    assert not db.scalars(select(NotifyLog).where(NotifyLog.project_id == project_id)).all()


def test_round8_demo_sources_contain_no_cyrillic():
    text = (ROOT / "scripts" / "seed_demo.py").read_text(encoding="utf-8")
    text += (ROOT / "scripts" / "demo_r8_catalog.py").read_text(encoding="utf-8")
    assert re.search(r"[А-Яа-яЁё]", text) is None
