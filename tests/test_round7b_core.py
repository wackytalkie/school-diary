from __future__ import annotations

import sqlite3
from datetime import date, datetime
from pathlib import Path

import pytest
from baltcore_auth import Account
from sqlalchemy import select

from app import access, holidays, ownership, projects, scheduler, schedules as S
from app.db import (Absence, Campaign, Entry, GlobalDomainRule, ListItem, ProjectMember,
                    ProjectTeacherSubject, Question, ScheduleVersion, Stage,
                    StageRespondent, Student, User)


OWNER = "owner@example.test"
ADMIN_A = "admin.a@example.test"
TEACHER = "teacher@demo.edu"
MIXED = "mixed@example.test"


def account(db, email, name="Person", password=False):
    row = Account(email=email, name=name, lang="fr", status="active", created_at=datetime(2026, 1, 1))
    if password:
        row.password_hash = "persisted-password-marker"
    db.add(row)
    db.add(User(email=email, name=name, first_seen=datetime(2026, 1, 1), last_seen=datetime(2026, 1, 1)))
    db.flush()
    return row


def project(db, student, name):
    row = Campaign(name={"fr": name, "lt": "", "en": ""}, start_date=date(2027, 1, 1),
                   status="draft", final_thanks={}, student_id=student.id)
    db.add(row)
    db.flush()
    return row


def test_project_access_matrix_and_mixed_roles(db):
    from app.migrate7b import set_owner_email
    set_owner_email(db, OWNER)
    student = Student(name="Alex Example", class_label="5e")
    db.add(student); db.flush()
    a, b, c = (project(db, student, x) for x in ("A", "B", "C"))
    db.add_all([
        ProjectMember(project_id=a.id, email=MIXED, role="teacher"),
        ProjectMember(project_id=b.id, email=MIXED, role="parent"),
        ProjectMember(project_id=c.id, email=MIXED, role="reader", is_admin=True, read_access=True),
        ProjectMember(project_id=a.id, email=ADMIN_A, role="reader", is_admin=True),
    ])
    db.flush()
    assert access.visible_project_ids(db, MIXED) == {a.id, b.id, c.id}
    assert access.role_for(db, a.id, MIXED) == "teacher"
    assert access.role_for(db, b.id, MIXED) == "parent"
    assert access.can_manage_project(db, c.id, MIXED)
    assert not access.can_manage_project(db, b.id, MIXED)
    assert {a.id, b.id, c.id} <= access.visible_project_ids(db, OWNER)
    assert not access.can_manage_project(db, b.id, ADMIN_A)


def test_domain_rules_exact_subset_partial_and_flag(db):
    from app.migrate7b import set_owner_email
    set_owner_email(db, OWNER)
    student = Student(name="Alex Example", class_label="5e")
    db.add(student); db.flush()
    p = project(db, student, "A")
    db.add(ProjectMember(project_id=p.id, email=ADMIN_A, role="teacher", is_admin=True))
    db.flush()
    access.set_global_domains(db, "teacher", "school.test, staff.test", OWNER)
    access.set_project_domains(db, p.id, "teacher", "school.test", ADMIN_A)
    assert access.domain_error(db, p.id, "a@school.test", "teacher") is None
    assert access.domain_error(db, p.id, "a@sub.school.test", "teacher") == "domain_not_allowed"
    with pytest.raises(ValueError, match="domain_not_subset"):
        access.set_project_domains(db, p.id, "teacher", "outside.test", ADMIN_A)
    result = access.validate_invite_lines(db, p.id, "ok@school.test; Ok\nbad@outside.test; Bad", "teacher")
    assert [(r.email, r.error) for r in result] == [
        ("ok@school.test", None), ("bad@outside.test", "domain_not_allowed")]
    existing = ProjectMember(project_id=p.id, email="old@outside.test", role="teacher")
    db.add(existing); db.flush()
    assert access.member_outside_domains(db, existing)


def test_last_admin_and_student_account_protection(db):
    from app.migrate7b import set_owner_email
    set_owner_email(db, OWNER)
    s = Student(name="Alex Example", class_label="5e")
    db.add(s); db.flush()
    p = project(db, s, "A")
    admin = ProjectMember(project_id=p.id, email=ADMIN_A, role="teacher", is_admin=True)
    pupil = ProjectMember(project_id=p.id, email="student@school.demo.edu", role="student")
    db.add_all([admin, pupil]); db.flush()
    with pytest.raises(ValueError, match="last_admin"):
        access.set_member_access(db, admin, ADMIN_A, is_admin=False, read_access=False)
    with pytest.raises(ValueError, match="student_exists"):
        access.add_member(db, p.id, "other@school.demo.edu", "student", ADMIN_A)


def test_project_subjects_do_not_leak_and_removed_subject_stops_rows(db):
    from app.migrate7b import set_owner_email
    set_owner_email(db, OWNER)
    s = Student(name="Alex Example", class_label="5e")
    db.add(s); db.flush()
    a, b = project(db, s, "A"), project(db, s, "B")
    subject = ListItem(kind="subject", labels={"fr": "Maths"}, position=1)
    db.add(subject); db.flush()
    for p in (a, b):
        db.add(ProjectMember(project_id=p.id, email=TEACHER, role="teacher", is_admin=False))
        db.add(ProjectMember(project_id=p.id, email=ADMIN_A, role="reader", is_admin=True))
    db.flush()
    access.set_teacher_subjects(db, a.id, TEACHER, [subject.id], ADMIN_A)
    assert [x.id for x in access.teacher_subjects(db, a.id, TEACHER)] == [subject.id]
    assert access.teacher_subjects(db, b.id, TEACHER) == []
    stage = Stage(campaign_id=a.id, position=1, name={"fr": "Cours"}, start_date=date(2027, 1, 4),
                  end_date=date(2027, 1, 8), periodicity="custom", instruction={}, thanks={})
    db.add(stage); db.flush()
    db.add(StageRespondent(stage_id=stage.id, email=TEACHER)); db.flush()
    version, errors = S.save_schedule(db, stage, TEACHER, subject.id,
        {"weekdays": [0], "time_mode": "morning", "exact_time": "", "reminder_delay": 1},
        date(2027, 1, 1), existing_stage=False, role="teacher")
    assert version and not errors
    assert S.expected_days(db, stage, TEACHER, date(2027, 1, 4), date(2027, 1, 4), subject.id)
    access.set_teacher_subjects(db, a.id, TEACHER, [], ADMIN_A)
    assert db.scalars(select(ProjectTeacherSubject).where(
        ProjectTeacherSubject.project_id == a.id, ProjectTeacherSubject.email == TEACHER)).all() == []
    assert S.expected_days(db, stage, TEACHER, date(2027, 1, 4), date(2027, 1, 4), subject.id) == []
    assert db.scalars(select(ScheduleVersion).where(ScheduleVersion.stage_id == stage.id)).all() == [version]


def test_student_absence_excludes_only_that_cards_custom_days(db):
    from app.migrate7b import set_owner_email
    set_owner_email(db, OWNER)
    s1 = Student(name="Alex Example", class_label="5e")
    s2 = Student(name="Blair Example", class_label="6e")
    db.add_all([s1, s2]); db.flush()
    subject = ListItem(kind="subject", labels={"fr": "Maths"}, position=1)
    db.add(subject); db.flush()
    stages = []
    for student, name in ((s1, "A"), (s2, "B")):
        p = project(db, student, name)
        p.status = "running"
        db.add_all([ProjectMember(project_id=p.id, email=TEACHER, role="teacher"),
                    ProjectTeacherSubject(project_id=p.id, email=TEACHER,
                                          subject_id=subject.id, position=1)])
        st = Stage(campaign_id=p.id, position=1, name={"fr": "Cours"}, start_date=date(2027, 1, 11),
                   end_date=date(2027, 1, 15), periodicity="custom", instruction={}, thanks={})
        db.add(st); db.flush()
        db.add(StageRespondent(stage_id=st.id, email=TEACHER)); db.flush()
        version, errors = S.save_schedule(db, st, TEACHER, subject.id,
            {"weekdays": [0], "time_mode": "morning", "exact_time": "", "reminder_delay": 1},
            date(2027, 1, 1), existing_stage=False, role="teacher")
        assert version and not errors
        stages.append(st)
    holidays.add_absence(db, {"start": date(2027, 1, 11), "end": date(2027, 1, 11), "category": "maladie"},
                         "parent@example.test", "parent", student_id=s1.id)
    db.flush()
    assert S.expected_days(db, stages[0], TEACHER, date(2027, 1, 11), date(2027, 1, 11), subject.id) == []
    assert [x.day for x in S.expected_days(
        db, stages[1], TEACHER, date(2027, 1, 11), date(2027, 1, 11), subject.id)] == [date(2027, 1, 11)]


def test_custom_reminder_moves_from_public_holiday_to_next_school_day(db, app):
    from app.migrate7b import set_owner_email
    set_owner_email(db, OWNER)
    account(db, TEACHER, "Teacher")
    student = Student(name="Alex Example", class_label="5e")
    subject = ListItem(kind="subject", labels={"fr": "Maths"}, position=1)
    db.add_all([student, subject]); db.flush()
    p = project(db, student, "A")
    p.status = "running"
    p.public_holidays = "lt"
    db.add_all([ProjectMember(project_id=p.id, email=TEACHER, role="teacher"),
                ProjectTeacherSubject(project_id=p.id, email=TEACHER, subject_id=subject.id, position=1)])
    st = Stage(campaign_id=p.id, position=1, name={"fr": "Cours"}, start_date=date(2026, 12, 21),
               end_date=date(2026, 12, 31), periodicity="custom", late_days=5, max_reminders=2,
               instruction={}, thanks={})
    db.add(st); db.flush()
    db.add(StageRespondent(stage_id=st.id, email=TEACHER)); db.flush()
    version, errors = S.save_schedule(db, st, TEACHER, subject.id,
        {"weekdays": [2], "time_mode": "morning", "exact_time": "", "reminder_delay": 1},
        date(2026, 12, 1), existing_stage=False, role="teacher")
    assert version and not errors
    db.commit()
    sent = []
    env = scheduler.SchedEnv(app.state.settings.with_(smtp_user="u", smtp_password="p",
        mail_from="diary@example.test"), app.state.translations, lambda _s, msg: sent.append(msg), lambda: "Alex")
    assert not [x for x in scheduler.run_due(db, datetime(2026, 12, 24, 10), env)
                if x["kind"] == scheduler.REMINDER]
    result = scheduler.run_due(db, datetime(2026, 12, 28, 10), env)
    assert [(x["kind"], x["email"]) for x in result if x["kind"] == scheduler.REMINDER] == [
        (scheduler.REMINDER, TEACHER)]


def test_one_daily_reminder_aggregates_two_projects(db, app):
    account(db, TEACHER, "Teacher")
    student = Student(name="Alex Example", class_label="5e")
    db.add(student); db.flush()
    stage_ids = []
    for name in ("A", "B"):
        p = project(db, student, name)
        p.start_date = date(2026, 12, 7)
        p.status = "running"
        db.add(ProjectMember(project_id=p.id, email=TEACHER, role="teacher"))
        st = Stage(campaign_id=p.id, position=1, name={"fr": "Semaine"}, start_date=date(2026, 12, 7),
                   end_date=date(2026, 12, 13), periodicity="weekly", reminders_on=True,
                   instruction={}, thanks={})
        db.add(st); db.flush()
        db.add(StageRespondent(stage_id=st.id, email=TEACHER))
        stage_ids.append(st.id)
    db.commit()
    sent = []
    env = scheduler.SchedEnv(app.state.settings.with_(smtp_user="u", smtp_password="p",
        mail_from="diary@example.test"), app.state.translations, lambda _s, msg: sent.append(msg), lambda: "Alex")
    results = [x for x in scheduler.run_due(db, datetime(2026, 12, 11, 14), env)
               if x["kind"] == scheduler.REMINDER]
    assert len(results) == 1 and results[0]["email"] == TEACHER
    assert {marker[2] for marker in results[0]["markers"] if marker[2]} == set(stage_ids)


def test_digest_contains_admins_nonempty_projects_only(db, app):
    account(db, ADMIN_A, "Admin A")
    account(db, TEACHER, "Teacher")
    student = Student(name="Alex Example", class_label="5e")
    db.add(student); db.flush()
    projects_ = []
    for name in ("Reported", "Empty"):
        p = project(db, student, name)
        p.start_date = date(2027, 1, 11)
        p.status = "running"
        db.add(ProjectMember(project_id=p.id, email=ADMIN_A, role="reader", is_admin=True))
        st = Stage(campaign_id=p.id, position=1, name={"fr": name}, start_date=date(2027, 1, 11),
                   end_date=date(2027, 1, 17), periodicity="weekly", instruction={}, thanks={})
        db.add(st); db.flush()
        if name == "Reported":
            db.add(ProjectMember(project_id=p.id, email=TEACHER, role="teacher"))
            db.add(StageRespondent(stage_id=st.id, email=TEACHER))
        projects_.append(p)
    db.flush()
    env = scheduler.SchedEnv(app.state.settings, app.state.translations, lambda *_: None, lambda: "Alex")
    model = scheduler.build_digest(db, env, ADMIN_A, "Admin A", "fr", date(2027, 1, 18),
                                   app.state.settings.tz)
    assert model is not None
    cards = next(block["cards"] for block in model.blocks if block["type"] == "digest")
    assert len(cards) == 1 and cards[0]["name"] == "Reported" and "Empty" not in repr(cards)
    assert model.kicker == "Résumé hebdomadaire · 1 projet"
    digest = next(block for block in model.blocks if block["type"] == "digest")
    assert digest["projects"][0]["student"].startswith("Élève : ")
    assert cards[0]["link"] == "Ouvrir le projet →"


def test_copy_project_copies_structure_only(db):
    from app.migrate7b import set_owner_email
    set_owner_email(db, OWNER)
    s1 = Student(name="Alex Example", class_label="5e")
    s2 = Student(name="Blair Example", class_label="6e")
    db.add_all([s1, s2]); db.flush()
    source = project(db, s1, "Source")
    db.add(ProjectMember(project_id=source.id, email=ADMIN_A, role="teacher", is_admin=True))
    stage = Stage(campaign_id=source.id, position=1, name={"fr": "Q"}, start_date=date(2027, 1, 2),
                  end_date=date(2027, 1, 30), periodicity="custom", late_days=4, max_reminders=3,
                  reminder_time="15:25", instruction={}, thanks={})
    db.add(stage); db.flush()
    q = Question(key="mood_copy_source", type="scale", labels={"fr": "Mood"}, min=1, max=5,
                 position=1, stage_id=stage.id, indicator_id=999, link_key="mood_link",
                 chart_direction="none",
                 yes_no_labels={"yes": {"fr": "Oui personnalisé", "lt": "Taip", "en": "Custom yes"},
                                "no": {"fr": "Non personnalisé", "lt": "Ne", "en": "Custom no"}})
    db.add(q)
    db.add(StageRespondent(stage_id=stage.id, email=TEACHER))
    db.add(ScheduleVersion(stage_id=stage.id, email=TEACHER, subject_id=None, row_key="person",
                           effective_from=date(2027, 1, 2), weekdays=[0], time_mode="morning"))
    db.flush()
    copied = projects.copy_project(db, source, names={"fr": "Copy"}, student_id=s2.id,
                                   by_email=ADMIN_A, start_date=date(2027, 2, 1))
    assert copied.status == "draft" and copied.student_id == s2.id
    assert len(copied.stages) == 1 and copied.stages[0].start_date is None and copied.stages[0].end_date is None
    assert copied.stages[0].late_days == 4 and copied.stages[0].max_reminders == 3
    assert copied.stages[0].reminder_time == "15:25"
    copied_q = db.scalar(select(Question).where(Question.stage_id == copied.stages[0].id))
    assert copied_q.indicator_id is None
    # Round 10: independent copy — no link back to the source project.
    assert copied_q.link_key is None and q.link_key == "mood_link" and copied_q.chart_direction == "none"
    assert copied_q.yes_no_labels == q.yes_no_labels
    assert copied.stages[0].respondents == []
    assert db.scalars(select(ScheduleVersion).where(ScheduleVersion.stage_id == copied.stages[0].id)).all() == []
    members = db.scalars(select(ProjectMember).where(ProjectMember.project_id == copied.id)).all()
    assert [(m.email, m.is_admin) for m in members] == [(ADMIN_A, True)]


def test_absences_are_student_scoped(db):
    from app import holidays
    s1 = Student(name="Alex Example", class_label="5e")
    s2 = Student(name="Blair Example", class_label="6e")
    db.add_all([s1, s2]); db.flush()
    a = holidays.add_absence(db, {"start": date(2027, 1, 4), "end": date(2027, 1, 4), "category": "autre"},
                             "parent@example.test", "parent", student_id=s1.id)
    db.flush()
    assert holidays.list_absences(db, s1.id) == [a]
    assert holidays.list_absences(db, s2.id) == []


def test_owner_transfer_requires_password_and_is_immediate(db):
    from app.migrate7b import set_owner_email
    set_owner_email(db, OWNER)
    old = account(db, OWNER, "Old Owner")
    candidate = account(db, "new.owner@example.test", "New Owner")
    student = Student(name="Alex Example", class_label="5e")
    db.add(student); db.flush()
    p = project(db, student, "A")
    db.flush()

    class Auth:
        @staticmethod
        def has_password(_db, acc):
            return bool(acc.password_hash)

    with pytest.raises(ownership.OwnerTransferError, match="password_required"):
        ownership.transfer_owner(db, Auth(), current_email=OWNER, new_email=candidate.email,
                                 confirmation=candidate.email)
    candidate.password_hash = "set"
    result = ownership.transfer_owner(db, Auth(), current_email=OWNER, new_email=candidate.email,
                                      confirmation=candidate.email, keep_admin=True)
    assert result["new_owner"] == candidate.email
    assert access.is_owner(db, candidate.email) and not access.is_owner(db, OWNER)
    assert access.membership(db, p.id, OWNER).is_admin


def test_round7b_migration_is_idempotent_and_preserves_reader_grants(app, db, settings):
    from app import migrate7b
    from app.db import AccountSubject, Administrator, CampaignReader, NotifyRecipient, Role, Setting
    # Models created after startup emulate rows present in a production round-6 DB.
    s = db.scalars(select(Student).order_by(Student.id)).first()
    a, b = project(db, s, "Old A"), project(db, s, "Old B")
    teacher = account(db, "legacy.teacher@example.test")
    reader = account(db, "legacy.reader@example.test")
    admin = account(db, "legacy.admin@example.test")
    db.add_all([Role(email=teacher.email, role="teacher"), Role(email=reader.email, role="reader"),
                Role(email=admin.email, role="teacher"),
                CampaignReader(campaign_id=a.id, email=reader.email),
                Administrator(email=admin.email, added_by=OWNER),
                NotifyRecipient(email="notify@example.test", lang="fr")])
    subject = ListItem(kind="subject", labels={"fr": "Maths"}, position=1)
    db.add(subject); db.flush()
    db.add(AccountSubject(email=teacher.email, subject_id=subject.id, position=1))
    # Startup already marked the empty test database. Recreate the pre-migration
    # state this test is specifically exercising.
    db.delete(db.get(Setting, migrate7b.MIGRATION_KEY))
    a.student_id = b.student_id = None
    db.commit()
    first = migrate7b.migrate(db, settings)
    db.commit()
    assert access.membership(db, a.id, teacher.email) is not None
    assert access.membership(db, b.id, teacher.email) is not None
    assert access.membership(db, a.id, reader.email) is not None
    assert access.membership(db, b.id, reader.email) is None
    assert access.membership(db, a.id, admin.email).is_admin
    assert access.membership(db, b.id, admin.email).is_admin
    assert db.get(ProjectTeacherSubject, (a.id, teacher.email, subject.id)) is not None
    second = migrate7b.migrate(db, settings)
    db.commit()
    assert sum(second.values()) == 0


def test_project_admin_route_is_scoped(new_client, login, db):
    student = Student(name="Alex Example", class_label="5e")
    db.add(student); db.flush()
    a, b = project(db, student, "A"), project(db, student, "B")
    acc = account(db, ADMIN_A, "Admin A")
    db.add(ProjectMember(project_id=a.id, email=ADMIN_A, role="teacher", is_admin=True))
    db.commit()
    client = new_client()
    assert login(client, ADMIN_A).status_code == 303
    assert client.get(f"/admin/projects/{a.id}").status_code == 200
    assert client.get(f"/admin/projects/{b.id}").status_code == 403
    assert client.get(f"/admin/projects/{b.id}/charts").status_code == 403
    assert client.get(f"/admin/projects/{b.id}/fill").status_code == 403
    assert client.get(f"/admin?project={b.id}").status_code == 403
    assert client.get(f"/admin/absences?project={b.id}").status_code == 403


def test_teacher_cannot_open_another_projects_reader_or_admin_data(new_client, login, db):
    student = Student(name="Alex Example", class_label="5e")
    db.add(student); db.flush()
    a, b = project(db, student, "A"), project(db, student, "B")
    account(db, TEACHER, "Teacher")
    db.add(ProjectMember(project_id=a.id, email=TEACHER, role="teacher"))
    stage = Stage(campaign_id=b.id, position=1, name={"fr": "B"}, start_date=date(2027, 1, 1),
                  end_date=date(2027, 1, 7), periodicity="weekly", instruction={}, thanks={})
    db.add(stage); db.commit()
    client = new_client()
    assert login(client, TEACHER).status_code == 303
    assert client.get(f"/reader/entries?campaign={b.id}").status_code == 403
    assert client.get(f"/reader/calendar?campaign={b.id}").status_code == 403
    assert client.get(f"/reader/charts?campaign={b.id}").status_code == 403
    assert client.get(f"/fill/{stage.id}").status_code == 404
    assert client.get(f"/admin/projects/{b.id}").status_code == 403


def test_startup_migrates_a_raw_round6_database_twice(tmp_path, settings):
    """Exercise startup against tables/columns that really existed at R6, not current metadata."""
    from app.main import create_app
    from app.db import Administrator, CampaignReader, ProjectNotifyRecipient

    path = tmp_path / "round6.db"
    con = sqlite3.connect(path)
    con.executescript((Path(__file__).parent / "fixtures" / "round5_schema.sql").read_text())
    con.executescript("""
        ALTER TABLE campaigns ADD COLUMN public_holidays VARCHAR(2) NOT NULL DEFAULT 'lt';
        ALTER TABLE campaigns ADD COLUMN holiday_series_id INTEGER REFERENCES holiday_series(id);
        ALTER TABLE campaigns ADD COLUMN cancelled_at DATETIME;
        ALTER TABLE campaigns ADD COLUMN cancel_message JSON;
        ALTER TABLE questions ADD COLUMN roles JSON;
        CREATE TABLE holiday_series (
            id INTEGER PRIMARY KEY, name VARCHAR(80) NOT NULL, created_at DATETIME NOT NULL
        );
        CREATE TABLE holiday_periods (
            id INTEGER PRIMARY KEY, series_id INTEGER NOT NULL REFERENCES holiday_series(id) ON DELETE CASCADE,
            name JSON NOT NULL, start DATE NOT NULL, end DATE NOT NULL
        );
        CREATE TABLE absences (
            id INTEGER PRIMARY KEY, start DATE NOT NULL, end DATE NOT NULL, category VARCHAR(16) NOT NULL,
            created_by VARCHAR(320) NOT NULL, created_by_role VARCHAR(16) NOT NULL, created_at DATETIME NOT NULL
        );
        CREATE TABLE administrators (
            email VARCHAR(320) PRIMARY KEY, added_by VARCHAR(320), added_at DATETIME NOT NULL,
            also_parent BOOLEAN NOT NULL DEFAULT 0
        );
    """)
    insert_account = ("INSERT INTO auth_accounts "
        "(email,name,lang,status,blocked,session_version,created_at) VALUES (?,?,'fr','active',0,0,'2026-09-01')")
    for email in (OWNER, TEACHER, "reader@example.test", "parent@example.test", ADMIN_A):
        con.execute(insert_account, (email, email))
    con.execute("INSERT INTO settings (key,value) VALUES ('student_label','Alex Example · 5e')")
    for cid, name in ((7, "A"), (8, "B")):
        con.execute("INSERT INTO campaigns "
            "(id,name,start_date,status,final_thanks,is_legacy,created_at,public_holidays) "
            "VALUES (?,?,'2027-01-01','running','{}',0,'2026-12-01','lt')", (cid, '{"fr":"' + name + '"}'))
    con.executemany("INSERT INTO roles (email,role,updated_at) VALUES (?,?,'2026-12-01')", [
        (TEACHER, "teacher"), ("reader@example.test", "reader"),
        ("parent@example.test", "parent"), (ADMIN_A, "teacher")])
    con.execute("INSERT INTO campaign_readers (campaign_id,email,granted_at) "
                "VALUES (7,'reader@example.test','2026-12-01')")
    con.execute("INSERT INTO campaign_readers (campaign_id,email,granted_at) "
                "VALUES (8,'parent@example.test','2026-12-01')")
    con.execute("INSERT INTO administrators (email,added_by,added_at,also_parent) "
                "VALUES (? ,? ,'2026-12-01',0)", (ADMIN_A, OWNER))
    con.execute("INSERT INTO notify_recipients (email,lang) VALUES ('notify@example.test','fr')")
    con.execute("INSERT INTO absences "
                "(start,end,category,created_by,created_by_role,created_at) "
                "VALUES ('2027-01-04','2027-01-05','maladie','parent@example.test','parent','2027-01-01')")
    con.commit(); con.close()

    cfg = settings.with_(database_path=str(path), admin_emails=frozenset({OWNER}))
    for _ in range(2):
        application = create_app(cfg)
        migrated = application.state.sessionmaker()
        try:
            cards = migrated.scalars(select(Student)).all()
            assert len(cards) == 1
            assert all(c.student_id == cards[0].id for c in migrated.scalars(select(Campaign)).all())
            assert access.membership(migrated, 7, TEACHER) and access.membership(migrated, 8, TEACHER)
            assert access.membership(migrated, 7, "reader@example.test")
            assert access.membership(migrated, 8, "reader@example.test") is None
            assert access.membership(migrated, 8, "parent@example.test").read_access
            assert access.membership(migrated, 7, ADMIN_A).is_admin
            assert access.membership(migrated, 8, ADMIN_A).is_admin
            assert migrated.scalar(select(Absence)).student_id == cards[0].id
            assert len(migrated.scalars(select(ProjectNotifyRecipient)).all()) == len(
                migrated.scalars(select(Campaign)).all())
        finally:
            migrated.close()
            application.state.sessionmaker.kw["bind"].dispose()
