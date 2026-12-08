from __future__ import annotations

from datetime import date, datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app import charts7, core9, migrate9, periods, scheduler
from app.db import (Absence, Campaign, Entry, FillDraft, ProjectChartAccess,
                    ProjectMember, Question, QuestionCategory, QuestionGroup,
                    Setting, Stage, Student, User)
from tests.test_scheduler5 import env, world  # noqa: F401  (shared fixed-clock fixtures)


def labels(value: str) -> dict[str, str]:
    return {"fr": value, "lt": value, "en": value}


def project_with_stage(db: Session) -> tuple[Campaign, Stage]:
    student = Student(name="Demo Student", class_label="5e")
    db.add(student)
    db.flush()
    project = Campaign(name=labels("Demo Project"), start_date=date(2027, 1, 4),
                       status="draft", final_thanks={}, public_holidays="lt",
                       student_id=student.id)
    db.add(project)
    db.flush()
    stage = Stage(campaign_id=project.id, position=1, name=labels("Check-in"),
                  start_date=date(2027, 1, 4), end_date=date(2027, 2, 5),
                  periodicity="weekly", school_days_only=True, reminders_on=True,
                  instruction={}, thanks={})
    db.add(stage)
    db.flush()
    return project, stage


def test_round8_database_gets_round9b_columns_marker_and_noop_rerun(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'round8-r9b.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE settings (key VARCHAR(64) PRIMARY KEY, value TEXT NOT NULL)")
        conn.exec_driver_sql("INSERT INTO settings VALUES ('migration_r9_complete', '1')")
        conn.exec_driver_sql(
            "CREATE TABLE campaigns (id INTEGER PRIMARY KEY, start_date DATE NOT NULL)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE stages (id INTEGER PRIMARY KEY, campaign_id INTEGER REFERENCES campaigns(id))"
        )
        conn.exec_driver_sql(
            "CREATE TABLE questions (id INTEGER PRIMARY KEY, stage_id INTEGER REFERENCES stages(id))"
        )
        conn.exec_driver_sql(
            "CREATE TABLE question_categories (id INTEGER PRIMARY KEY, labels JSON NOT NULL)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE question_groups (id INTEGER PRIMARY KEY, labels JSON NOT NULL)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE project_members (project_id INTEGER NOT NULL, email VARCHAR(320) NOT NULL, "
            "PRIMARY KEY (project_id, email))"
        )
        conn.exec_driver_sql(
            "CREATE TABLE absences (id INTEGER PRIMARY KEY, category VARCHAR(16) NOT NULL)"
        )
        conn.exec_driver_sql("INSERT INTO campaigns VALUES (1, '2027-01-04')")
        conn.exec_driver_sql("INSERT INTO stages VALUES (2, 1)")
        conn.exec_driver_sql("INSERT INTO questions VALUES (3, 2)")
        conn.exec_driver_sql("INSERT INTO question_categories VALUES (4, '{}')")
        conn.exec_driver_sql("INSERT INTO question_groups VALUES (5, '{}')")
        conn.exec_driver_sql("INSERT INTO project_members VALUES (1, 'teacher@example.org')")
        conn.exec_driver_sql("INSERT INTO absences VALUES (6, 'autre')")

    changed = set(migrate9.add_columns(engine))
    assert changed >= {
        "campaigns.start_date", "campaigns.end_date", "absences.note",
        "stages.setup_state", "stages.wizard_step", "stages.reminder_time",
        "questions.link_key", "questions.chart_direction", "questions.yes_no_labels",
        "question_categories.description", "question_groups.description",
        "project_members.trends_access",
    }
    maker = sessionmaker(bind=engine, expire_on_commit=False)
    with maker() as db:
        assert migrate9.migrate(db) == {"stages": 0, "marker": 1}
        db.commit()
        assert db.get(Setting, migrate9.MIGRATION_B_KEY).value == "1"
        assert db.execute(text(
            "SELECT end_date FROM campaigns WHERE id=1"
        )).scalar_one_or_none() is None
        assert db.execute(text(
            "SELECT reminder_time FROM stages WHERE id=2"
        )).scalar_one_or_none() is None
        assert db.execute(text(
            "SELECT chart_direction FROM questions WHERE id=3"
        )).scalar_one_or_none() is None
        assert db.execute(text(
            "SELECT trends_access FROM project_members WHERE project_id=1"
        )).scalar_one_or_none() is None
        assert migrate9.migrate(db) == {"stages": 0, "marker": 0}
    assert migrate9.add_columns(engine) == []
    engine.dispose()


def test_project_dates_explicit_derived_and_validation(db):
    project, _stage = project_with_stage(db)
    assert core9.project_dates(project) == (
        date(2027, 1, 4), date(2027, 2, 5), "questionnaires")
    project.end_date = date(2027, 3, 1)
    assert core9.project_dates(project) == (
        date(2027, 1, 4), date(2027, 3, 1), "project")
    assert core9.validate_project_dates(project.start_date, project.end_date)
    assert core9.validate_project_dates(None, None)
    assert not core9.validate_project_dates(date(2027, 3, 2), date(2027, 3, 1))
    project.start_date = date(2027, 3, 2)
    with pytest.raises(ValueError, match="project_end_before_start"):
        core9.project_dates(project)


def test_round9b_nullable_data_defaults_and_user_typed_absence_note(db):
    project, stage = project_with_stage(db)
    category = QuestionCategory(project_id=project.id, code="W", labels=labels("Well-being"),
                                description=labels("How the week felt"), direction="worse")
    db.add(category)
    db.flush()
    group = QuestionGroup(category_id=category.id, code="W.1", labels=labels("Energy"),
                          description=labels("Think about lessons"), direction="better")
    db.add(group)
    db.flush()
    inherited = Question(key="energy", type="yesno", required=False, position=1,
                         hidden=False, labels=labels("Enough energy?"), stage_id=stage.id,
                         category_id=category.id, group_id=group.id)
    custom = Question(key="recovery", type="yesno", required=False, position=2,
                      hidden=False, labels=labels("Recovered?"), stage_id=stage.id,
                      category_id=category.id, chart_direction="none",
                      yes_no_labels={
                          "yes": {"fr": "D'accord", "lt": "Sutinku", "en": "Agreed"},
                          "no": {"fr": "Pas encore", "lt": "Dar ne", "en": "Not yet"},
                      })
    db.add_all([inherited, custom])
    note = "  Keep my spacing\nand punctuation!  "
    absence = Absence(start=date(2027, 1, 8), end=date(2027, 1, 8), category="autre",
                      note=note, created_by="parent@example.org", created_by_role="parent",
                      student_id=project.student_id)
    db.add(absence)
    db.commit()

    assert db.get(Absence, absence.id).note == note
    assert db.get(QuestionCategory, category.id).description == labels("How the week felt")
    assert db.get(QuestionGroup, group.id).description == labels("Think about lessons")
    assert core9.effective_direction(inherited) == "higher"
    assert core9.effective_direction(custom) == "none"
    assert core9.yes_no_labels(inherited, "fr") == ("Oui", "Non")
    assert core9.yes_no_labels(inherited, "lt") == ("Taip", "Ne")
    assert core9.yes_no_labels(custom, "en") == ("Agreed", "Not yet")
    assert stage.reminder_time is None
    assert periods.effective_reminder_time(stage) == periods.REMINDER_TIME
    with pytest.raises(ValueError, match="absence_note_too_long"):
        Absence(start=date(2027, 1, 8), end=date(2027, 1, 8), category="autre",
                note="x" * 301, created_by="parent@example.org", created_by_role="parent")


def test_effective_direction_precedence_and_validation(db):
    project, stage = project_with_stage(db)
    category = QuestionCategory(project_id=project.id, labels=labels("Category"), direction="worse")
    db.add(category)
    db.flush()
    group = QuestionGroup(category_id=category.id, labels=labels("Group"), direction="better")
    db.add(group)
    db.flush()
    category_question = Question(key="category-q", type="scale", required=False, position=1,
                                 hidden=False, labels=labels("Category Q"), stage_id=stage.id,
                                 category_id=category.id)
    group_question = Question(key="group-q", type="scale", required=False, position=2,
                              hidden=False, labels=labels("Group Q"), stage_id=stage.id,
                              category_id=category.id, group_id=group.id)
    explicit = Question(key="explicit-q", type="scale", required=False, position=3,
                        hidden=False, labels=labels("Explicit Q"), stage_id=stage.id,
                        category_id=category.id, group_id=group.id, chart_direction="lower")
    plain = Question(key="plain-q", type="scale", required=False, position=4,
                     hidden=False, labels=labels("Plain Q"), stage_id=stage.id)
    db.add_all([category_question, group_question, explicit, plain])
    db.flush()
    assert core9.effective_direction(category_question) == "lower"
    assert core9.effective_direction(group_question) == "higher"
    assert core9.effective_direction(explicit) == "lower"
    assert core9.effective_direction(plain) == "higher"
    with pytest.raises(ValueError, match="invalid_chart_direction"):
        plain.chart_direction = "sideways"


def test_scheduler_uses_questionnaire_reminder_time_with_fixed_clock(db, env, world):
    _project, _first, weekly, _student_project, _student_stage = world
    weekly.reminder_time = "15:30"
    db.commit()
    early = scheduler.run_due(db, datetime(2026, 12, 18, 13, 29), env)
    assert not [row for row in early if row["kind"] == scheduler.REMINDER]
    due = scheduler.run_due(db, datetime(2026, 12, 18, 13, 30), env)
    reminders = [row for row in due if row["kind"] == scheduler.REMINDER]
    assert sorted(row["email"] for row in reminders) == [
        "jordan@school.demo.edu", "sam@school.demo.edu"]
    assert all(any(marker[2] == weekly.id for marker in row["markers"])
               for row in reminders)


def test_per_member_trends_grant_and_denial_override_role_policy(db):
    project, _stage = project_with_stage(db)
    granted = ProjectMember(project_id=project.id, email="granted@example.org", role="teacher",
                            is_admin=False, read_access=False, trends_access=True)
    inherited = ProjectMember(project_id=project.id, email="inherited@example.org", role="teacher",
                              is_admin=False, read_access=False)
    denied = ProjectMember(project_id=project.id, email="denied@example.org", role="teacher",
                           is_admin=False, read_access=False, trends_access=False)
    db.add_all([granted, inherited, denied])
    db.flush()
    assert charts7.has_chart_access(db, project.id, granted.email) is True
    assert charts7.has_chart_access(db, project.id, inherited.email) is False
    assert core9.member_capabilities(project, granted.email)["trends"] is True
    db.add(ProjectChartAccess(project_id=project.id, readers=True, teachers=True,
                              parents=False, student=False))
    db.flush()
    assert charts7.has_chart_access(db, project.id, inherited.email) is True
    assert charts7.has_chart_access(db, project.id, denied.email) is False


def test_choice_multiple_toggle_refuses_submitted_and_draft_answers(db):
    project, stage = project_with_stage(db)
    question = Question(key="support", type="choice", required=False, position=1,
                        hidden=False, labels=labels("Support format"), stage_id=stage.id,
                        options=[])
    draft_question = Question(key="activities", type="choice", required=False, position=2,
                              hidden=False, labels=labels("Activities"), stage_id=stage.id,
                              options=[])
    user = User(email="teacher@example.org", name="Demo Teacher")
    db.add_all([question, draft_question, user])
    db.flush()
    assert core9.can_toggle_multiple(question) is True
    assert core9.toggle_multiple(question).type == "checks"
    db.add(Entry(user_id=user.id, stage_id=stage.id, period_key="2027-W01",
                 observed_on=date(2027, 1, 8), answers={question.key: ["small-group"]},
                 author_role="teacher"))
    db.add(FillDraft(account_email=user.email, stage_id=stage.id, slot_key="2027-01-08",
                     answers={draft_question.key: "whole-class"}))
    db.flush()
    assert core9.can_toggle_multiple(question) is False
    assert core9.can_toggle_multiple(draft_question) is False
    with pytest.raises(ValueError, match="question_has_answers"):
        core9.toggle_multiple(question)
    with pytest.raises(ValueError, match="question_has_answers"):
        core9.toggle_multiple(draft_question)

