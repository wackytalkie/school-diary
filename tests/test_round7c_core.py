"""Round-7c core regressions.

Every test in this module fails on the round-7b base: the migration replayed,
owner identity/domain rules were absent, navigation did not derive project
scope, and custom questionnaires had no two-week person-by-subject model.
"""
from datetime import date, datetime
from zoneinfo import ZoneInfo

from baltcore_auth import Account
from sqlalchemy import select

from app import access, charts, fill, lists, migrate7b, nav, projects, schedules as S, users
from app.db import (Campaign, GlobalDomainRule, ProjectMember, ProjectTeacherSubject,
                    Question, Role, Setting, Stage, Student, User)
from tests.conftest import ADMIN
from tests.helpers5 import account, campaign, entry
from tests.helpers_user5 import client_for


def _legacy_account(db, email: str, role: str = "teacher"):
    account_row = db.scalar(select(Account).where(Account.email == email))
    if account_row is None:
        db.add(Account(email=email, name=email.split("@", 1)[0], lang="fr", status="active",
                       created_at=datetime(2026, 1, 1)))
    else:
        account_row.status = "active"
    if db.scalar(select(User).where(User.email == email)) is None:
        db.add(User(email=email, name=email, first_seen=datetime(2026, 1, 1),
                    last_seen=datetime(2026, 1, 1)))
    if role != "teacher":
        db.add(Role(email=email, role=role))


def test_migration_marker_prevents_replay_and_preserves_owner_identity_and_domains(db, settings):
    marker = db.get(Setting, migrate7b.MIGRATION_KEY)
    assert marker is not None
    db.delete(marker)
    for row in db.scalars(select(GlobalDomainRule)).all():
        db.delete(row)
    owner = migrate7b.owner_email(db)
    _legacy_account(db, "teacher@school.demo.edu")
    student = Student(name="Alex", class_label="5e")
    db.add(student)
    db.flush()
    old = Campaign(name={"fr": "Ancien"}, start_date=date(2027, 1, 1), status="draft",
                   final_thanks={}, student_id=None)
    db.add(old)
    db.commit()

    first = migrate7b.migrate(db, settings)
    db.commit()
    assert first["members"] >= 1
    assert access.membership(db, old.id, "teacher@school.demo.edu") is not None
    assert access.membership(db, old.id, owner) is None
    assert db.get(GlobalDomainRule, "teacher").domains == ["school.demo.edu"]
    assert db.get(GlobalDomainRule, "student").domains == ["school.demo.edu"]
    assert db.get(Setting, migrate7b.MIGRATION_KEY).value == "1"

    fresh = Campaign(name={"fr": "Nouveau"}, start_date=date(2027, 2, 1), status="draft",
                     final_thanks={}, student_id=student.id)
    db.add(fresh)
    db.flush()
    creator = ProjectMember(project_id=fresh.id, email="creator@school.demo.edu", role="reader",
                            is_admin=True, added_by="creator@school.demo.edu")
    removed = access.membership(db, old.id, "teacher@school.demo.edu")
    db.add(creator)
    db.delete(removed)
    db.commit()

    assert sum(migrate7b.migrate(db, settings).values()) == 0
    db.commit()
    assert sum(migrate7b.migrate(db, settings).values()) == 0
    db.commit()
    fresh_members = db.scalars(select(ProjectMember).where(
        ProjectMember.project_id == fresh.id).order_by(ProjectMember.email)).all()
    assert [m.email for m in fresh_members] == ["creator@school.demo.edu"]
    assert access.membership(db, old.id, "teacher@school.demo.edu") is None


def test_owner_can_also_have_a_real_admin_created_membership(db, new_client, login):
    owner = migrate7b.owner_email(db)
    _legacy_account(db, owner)
    student = Student(name="Alex", class_label="5e")
    db.add(student)
    db.flush()
    project = Campaign(name={"fr": "Projet"}, start_date=date(2027, 1, 1), status="draft",
                       final_thanks={}, student_id=student.id)
    db.add(project)
    db.flush()
    db.add(ProjectMember(project_id=project.id, email=owner, role="parent", is_admin=True,
                         added_by="other.admin@school.demo.edu"))
    db.commit()
    assert access.membership(db, project.id, owner).role == "parent"

    cards = client_for(new_client, login, owner).get("/projects").context["cards"]     # live project switcher
    card = next(item for item in cards if item["project"].id == project.id)
    # Ownership is the displayed role even if a historical membership row
    # still exists; never render "Owner · Parent/Reader".
    assert card["owner"] is True and card["role"] == "owner"
    row = next(item for item in users.directory(db, owner) if item["account"].email == owner)
    assert row["owner"] is True
    owner_project = next(item for item in row["projects"] if item["project_id"] == project.id)
    assert owner_project["owner"] is True and owner_project["role"] == "parent"


def test_nav_derives_project_from_stage_and_question_and_hides_fill_for_reader(db, settings):
    teacher = account(db, "teacher@school.demo.edu", "Teacher")
    account(db, "reader@school.demo.edu", "Reader", role="reader")
    project, (stage,) = campaign(db, "Projet", date(2027, 1, 4), [{
        "start": date(2027, 1, 4), "end": date(2027, 1, 8),
        "resp": ["teacher@school.demo.edu"], "questions": [{"key": "r7c_nav"}],
    }])
    db.add_all([
        ProjectMember(project_id=project.id, email="teacher@school.demo.edu", role="teacher", added_by=ADMIN),
        ProjectMember(project_id=project.id, email="reader@school.demo.edu", role="reader",
                      read_access=True, added_by=ADMIN),
    ])
    db.commit()
    question = db.scalar(select(Question).where(Question.stage_id == stage.id))

    by_stage = nav.nav_context(db, email=ADMIN, is_admin=True, today=date(2027, 1, 5),
                               tz=settings.tz, sid=stage.id)
    by_question = nav.nav_context(db, email=ADMIN, is_admin=True, today=date(2027, 1, 5),
                                  tz=settings.tz, qid=question.id)
    assert by_stage["project_id"] == by_question["project_id"] == project.id
    assert {tab["id"] for tab in by_stage["management_tabs"]} == {
        "project", "questionnaire", "members", "project_absences",
        "submissions", "completion", "trends"}
    reader = nav.nav_context(db, email="reader@school.demo.edu", role="reader",
                             today=date(2027, 1, 5), tz=settings.tz, project_id=project.id)
    assert reader["show_fill"] is False
    assert [tab["id"] for tab in reader["management_tabs"]] == [
        "submissions", "completion", "trends"]


def test_custom_fill_grid_is_two_school_weeks_person_by_subject_and_timeline_has_lesson_cells(db, app, settings):
    email = "teacher@school.demo.edu"
    account(db, email, "Sam")
    subject = lists.items(db, lists.SUBJECT)[0]
    S.set_teacher_subjects(db, email, [subject.id], admin=True)
    project, (stage,) = campaign(db, "Personnalisé", date(2027, 2, 15), [{
        "start": date(2027, 2, 15), "end": date(2027, 3, 5), "per": "custom",
        "late_days": 1, "resp": [email], "questions": [{"key": "r7c_custom"}],
    }])
    db.add(ProjectMember(project_id=project.id, email=email, role="teacher", added_by=ADMIN))
    db.add(ProjectTeacherSubject(project_id=project.id, email=email,
                                 subject_id=subject.id, position=1))
    db.flush()
    version, errors = S.save_schedule(
        db, stage, email, subject.id,
        {"weekdays": [0, 2], "time_mode": "morning", "reminder_delay": 1},
        date(2027, 2, 1), existing_stage=False, role="teacher")
    assert version and not errors
    entry(db, email, stage, f"2027-02-15#{subject.id}", {"r7c_custom": 4},
          observed=date(2027, 2, 15), subject_id=subject.id)

    t = app.state.translations.translator("fr")
    grid = fill.fill_grid(db, __import__("app.campaigns", fromlist=["stage_dates"]).stage_dates(stage),
                          date(2027, 2, 25), settings.tz, "teacher", t, "fr", settings)
    assert grid["custom"] and len(grid["periods"]) == 10 and len(grid["rows"]) == 1
    row = grid["rows"][0]
    assert row["subject_id"] == subject.id and len(row["cells"]) == 10
    assert [row["cells"][i]["state"] for i in (0, 2, 5, 7)] == [
        "filled", "missed", "missed", "late"]
    assert row["done"] == 1 and row["due"] == 4
    assert grid["window"] == {"key": "2027-02-15", "start": date(2027, 2, 15),
                              "end": date(2027, 2, 26)}

    timeline = charts.campaign_timeline(db, project, date(2027, 2, 25),
                                        ZoneInfo("Europe/Vilnius"), "teacher", t, "fr")
    assert len(timeline["rows"]) == 1
    # Fix10 A2: one cell per lesson day (it was one outline over the whole stage, hiding missed lessons).
    cells = timeline["rows"][0]["cells"]
    assert len(cells) > 1 and all(cell["custom"] is True for cell in cells)
    assert len({cell["x"] for cell in cells}) == len(cells)
    assert {"filled", "missed"} <= {cell["state"] for cell in cells} or len({cell["state"] for cell in cells}) > 1
    assert len(timeline["mobile_stages"]) == 1


def test_project_cards_put_open_work_first_and_admin_can_create(db, app, new_client, login):
    email = "teacher@school.demo.edu"
    account(db, email, "Teacher")
    closed, _ = campaign(db, "Sans action", date(2027, 1, 1), [], status="draft")
    opened, _ = campaign(db, "À remplir", date(2027, 2, 1), [{
        "start": date(2027, 2, 1), "end": date(2027, 2, 7), "per": "weekly", "due": 2,  # R12: due Wed 3.02
        "resp": [email], "questions": [{"key": "r7c_open"}],
    }])
    db.add_all([
        ProjectMember(project_id=closed.id, email=email, role="reader", is_admin=True,
                      added_by=ADMIN),
        ProjectMember(project_id=opened.id, email=email, role="teacher", added_by=ADMIN),
    ])
    db.commit()

    app.state.clock = lambda: datetime(2027, 2, 3, 9)
    page = client_for(new_client, login, email).get("/projects")            # live project switcher
    cards = page.context["cards"]
    assert [card["project"].id for card in cards] == [opened.id, closed.id]
    assert cards[0]["open_count"] == 1
    assert page.context["can_create"] is True and projects.can_create_project(db, email)


def test_root_redirects_owner_and_project_member_to_their_catalog_landings(new_client, login, db):
    student = Student(name="Alex", class_label="5e")
    db.add(student)
    db.flush()
    project = Campaign(name={"fr": "Projet"}, start_date=date(2027, 1, 1), status="draft",
                       final_thanks={}, student_id=student.id)
    db.add(project)
    db.flush()
    _legacy_account(db, "project.admin@school.demo.edu", "reader")
    db.add(ProjectMember(project_id=project.id, email="project.admin@school.demo.edu", role="reader",
                         is_admin=True, read_access=True, added_by=ADMIN))
    db.commit()

    owner_client = client_for(new_client, login, ADMIN)
    assert owner_client.get("/").headers["location"] == "/admin/projects"
    member_client = client_for(new_client, login, "project.admin@school.demo.edu")
    assert member_client.get("/").headers["location"] == "/projects"


def test_parent_project_admin_keeps_parent_absences_landing(new_client, login, db):
    student = Student(name="Alex", class_label="5e")
    db.add(student)
    db.flush()
    project = Campaign(name={"fr": "Projet"}, start_date=date(2027, 1, 1), status="draft",
                       final_thanks={}, student_id=student.id)
    db.add(project)
    db.flush()
    _legacy_account(db, "parent.admin@gmail.com", "parent")
    db.add(ProjectMember(project_id=project.id, email="parent.admin@gmail.com", role="parent",
                         is_admin=True, added_by=ADMIN))
    db.commit()

    parent = client_for(new_client, login, "parent.admin@gmail.com")
    response = parent.get(f"/absences?project={project.id}")
    assert response.status_code == 200
    assert "Absences" in response.text

