"""Round-7e core regressions from the second visual and Dynamics QA passes.

Each behavior in this module differs from the pre-round-7e worker base.
"""
from datetime import date, datetime
from types import SimpleNamespace

from baltcore_auth import Account
from sqlalchemy import select

from app import (access, anonymity, campaigns as C, charts7, fill, lists, nav,
                 ownership, projects, roles, schedules)
from app.db import (AccountPref, Campaign, Entry, ProjectMember, Stage,
                    StageRespondent, Student)
from tests.conftest import ADMIN
from tests.helpers5 import account, campaign
from tests.helpers_user5 import client_for


def _student(db, name: str) -> Student:
    row = Student(name=name, class_label="5e")
    db.add(row)
    db.flush()
    return row


def _project(db, student: Student, name: str = "Project") -> Campaign:
    row = Campaign(name={"fr": name}, start_date=date(2027, 1, 1), status="draft",
                   final_thanks={}, student_id=student.id)
    db.add(row)
    db.flush()
    return row


def test_project_respondent_vm_and_save_validation_reject_non_members(db, settings):
    member_email = "member@example.test"
    outsider_email = "outsider@example.test"
    account(db, member_email, "Member")
    account(db, outsider_email, "Outsider")
    project, (stage,) = campaign(db, "Scoped", date(2027, 1, 4), [{
        "start": date(2027, 1, 4), "end": date(2027, 1, 31),
        "resp": [member_email], "questions": [{"key": "r7e_scope"}],
    }], status="draft")
    db.add(ProjectMember(project_id=project.id, email=member_email, role="teacher"))
    db.commit()

    vm = C.stage_form_vm(db, project, C.stage_dates(stage), date(2027, 1, 2), settings)
    assert vm["respondent_emails"] == {member_email}
    assert [a.email for a, _role in roles.eligible_respondents(db, settings, project.id)] == [member_email]

    form = {
        "name_fr": ["Questionnaire"], "name_lt": [""], "name_en": [""],
        "instruction_fr": [""], "instruction_lt": [""], "instruction_en": [""],
        "thanks_fr": [""], "thanks_lt": [""], "thanks_en": [""],
        "start_date": ["2027-01-04"], "end_date": ["2027-01-31"],
        "periodicity": ["weekly"], "school_days_only": ["1"],
        "reminders_on": ["1"], "late_days": ["3"], "max_reminders": ["2"],
        "respondents": [member_email, outsider_email],
    }
    _values, errors, _data = C.validate_stage_form(
        db, form, project, C.stage_dates(stage), date(2027, 1, 2), settings)
    assert errors["respondents"] == "error.invalid"

    # A crafted custom-schedule post cannot revive a legacy/stale respondent
    # row after that account was removed from the project.
    db.add(StageRespondent(stage_id=stage.id, email=outsider_email))
    db.flush()
    saved, schedule_errors = schedules.save_schedule(
        db, stage, outsider_email, None,
        {"weekdays": [0], "time_mode": "morning", "reminder_delay": 1},
        date(2027, 1, 2), role="teacher")
    assert saved is None and schedule_errors == {"row": "error.not_project_member"}


def test_new_questionnaire_start_is_editable_and_overlap_is_valid(db, settings):
    email = "teacher@example.test"
    account(db, email, "Teacher")
    project, (first,) = campaign(db, "Overlap", date(2027, 1, 1), [{
        "start": date(2027, 1, 1), "end": date(2027, 1, 31),
        "resp": [email], "questions": [{"key": "r7e_first"}],
    }], status="draft")
    db.add(ProjectMember(project_id=project.id, email=email, role="teacher"))
    db.commit()
    vm = C.stage_form_vm(db, project, None, date(2027, 1, 10), settings)
    assert vm["editable"]["start_date"] is True

    form = {
        "name_fr": ["Overlapping"], "name_lt": [""], "name_en": [""],
        "instruction_fr": [""], "instruction_lt": [""], "instruction_en": [""],
        "thanks_fr": [""], "thanks_lt": [""], "thanks_en": [""],
        "start_date": ["2027-01-15"], "end_date": ["2027-02-05"],
        "periodicity": ["weekly"], "school_days_only": ["1"],
        "reminders_on": ["1"], "late_days": ["3"], "max_reminders": ["2"],
        "respondents": [email],
    }
    values, errors, data = C.validate_stage_form(db, form, project, None, date(2027, 1, 10), settings)
    assert not errors and values["start_date"] == "2027-01-15"
    assert data["start_date"] <= first.end_date


def test_owner_create_and_copy_do_not_create_membership_nonowner_still_does(db):
    owner = ADMIN
    admin_email = "project.admin@example.test"
    account(db, owner, "Owner")
    account(db, admin_email, "Project Admin")
    first_student, second_student = _student(db, "Alex"), _student(db, "Blair")
    seed = _project(db, first_student, "Seed")
    db.add(ProjectMember(project_id=seed.id, email=admin_email, role="teacher", is_admin=True))
    db.commit()

    owned = projects.create_project(db, names={"fr": "Owned"}, student_id=first_student.id,
                                    by_email=owner, start_date=date(2027, 2, 1))
    assert access.membership(db, owned.id, owner) is None
    copied = projects.copy_project(db, seed, names={"fr": "Owned copy"}, student_id=second_student.id,
                                   by_email=owner, start_date=date(2027, 3, 1))
    assert access.membership(db, copied.id, owner) is None

    created = projects.create_project(db, names={"fr": "Admin-created"}, student_id=first_student.id,
                                      by_email=admin_email, start_date=date(2027, 4, 1))
    member = access.membership(db, created.id, admin_email)
    assert member is not None and member.is_admin and member.role == "reader"


def test_no_project_account_lands_on_projects_without_student_identity(
        new_client, login, db, settings):
    email = "nobody@example.test"
    account(db, email, "Nobody")
    student = _student(db, "Observed Student")
    _project(db, student, "Modern project")
    db.commit()
    client = client_for(new_client, login, email)
    response = client.get("/")
    assert response.status_code == 303 and response.headers["location"] == "/projects"
    page = client.get("/projects")
    assert page.status_code == 200 and page.context["student_label"] == ""
    assert settings.student_label not in page.text
    assert "Mes projets" in page.text


def test_eligible_owner_candidates_exclude_owner_and_ineligible_accounts(db):
    owner = db.scalar(select(Account).where(Account.email == ADMIN))
    if owner is None:
        owner = Account(email=ADMIN, name="Owner", status="active", password_hash="owner-password",
                        created_at=datetime(2026, 1, 1))
        db.add(owner)
    else:
        owner.status, owner.blocked, owner.password_hash = "active", False, "owner-password"
    good = Account(email="good@example.test", name="Good", status="active", password_hash="password",
                   created_at=datetime(2026, 1, 1))
    no_password = Account(email="google@example.test", name="Google", status="active",
                          created_at=datetime(2026, 1, 1))
    blocked = Account(email="blocked@example.test", name="Blocked", status="active", blocked=True,
                      password_hash="password", created_at=datetime(2026, 1, 1))
    invited = Account(email="invited@example.test", name="Invited", status="invited",
                      password_hash="password", created_at=datetime(2026, 1, 1))
    db.add_all([good, no_password, blocked, invited])
    db.flush()
    auth_service = SimpleNamespace(has_password=lambda _db, account_: bool(account_.password_hash))
    assert [a.email for a in ownership.eligible_new_owners(db, auth_service)] == [good.email]


def test_profile_is_single_anonymity_source_and_admin_gets_mark(db, app):
    email = "private.teacher@example.test"
    user = account(db, email, "Private Teacher")
    project, (stage,) = campaign(db, "Anonymous", date(2027, 1, 1), [{
        "start": date(2027, 1, 1), "end": date(2027, 1, 7),
        "resp": [email], "questions": [{"key": "r7e_anon"}],
    }])
    entry = Entry(user_id=user.id, stage_id=stage.id, period_key="2027-W01", answers={"r7e_anon": 4},
                  observed_on=date(2027, 1, 2), anonymous=False, author_role="teacher")
    db.add_all([entry, AccountPref(email=email, anonymous_default=True)])
    db.flush()
    t = app.state.translations.translator("en")

    reader = anonymity.author_display(db, entry, "reader", role="teacher",
                                      subject_id=7, subject_label="Maths", t=t, lang="en")
    admin = anonymity.author_display(db, entry, "admin", role="teacher",
                                     subject_id=7, subject_label="Maths", t=t, lang="en")
    assert reader.key.startswith("anonymous:7:") and reader.label == "Teacher · Maths"
    assert "Private Teacher" not in reader.label and reader.email is None
    assert admin.label == "Private Teacher · anonymous" and admin.email == email

    db.get(AccountPref, email).anonymous_default = False
    entry.anonymous = True
    db.flush()
    public = anonymity.author_display(db, entry, "reader", role="teacher",
                                      subject_id=7, subject_label="Maths", t=t, lang="en")
    assert public.label == "Private Teacher" and public.anonymous is False


def test_teacher_chart_access_keeps_entries_and_dynamics_without_management_label(db, settings):
    email = "chart.teacher@example.test"
    account(db, email, "Chart Teacher")
    project, (stage,) = campaign(db, "Charts", date(2027, 1, 1), [{
        "start": date(2027, 1, 1), "end": date(2027, 1, 7),
        "resp": [email], "questions": [{"key": "r7e_chart"}],
    }])
    db.add(ProjectMember(project_id=project.id, email=email, role="teacher"))
    charts7.set_chart_policy(db, project.id, readers=False, teachers=True,
                             parents=False, student=False)
    db.commit()
    model = nav.nav_context(db, email=email, role="teacher", today=date(2027, 1, 2),
                            tz=settings.tz, project_id=project.id)
    assert [(tab["id"], tab["label_key"]) for tab in model["management_tabs"]] == [
        ("today", "r9c.nav.today"),
        ("my_submissions", "r9c.nav.my_submissions"),
        ("trends", "r9c.nav.trends")]
    assert model["zone_split"] is False


def test_fill_vm_orders_custom_before_free_and_hides_single_project_header(db, settings):
    email = "fill.teacher@example.test"
    account(db, email, "Fill Teacher")
    subject = lists.items(db, lists.SUBJECT, include_hidden=False)[0]
    project, stages = campaign(db, "One project", date(2027, 2, 1), [
        {"name": "Free", "start": date(2027, 2, 1), "end": None, "per": "free",
         "resp": [email], "questions": [{"key": "r7e_free"}]},
        {"name": "Custom", "start": date(2027, 2, 1), "end": date(2027, 2, 28), "per": "custom",
         "resp": [email], "questions": [{"key": "r7e_custom"}]},
    ])
    db.add(ProjectMember(project_id=project.id, email=email, role="teacher"))
    db.flush()
    access.set_teacher_subjects(db, project.id, email, [subject.id], ADMIN)
    saved, errors = schedules.save_schedule(
        db, stages[1], email, subject.id,
        {"weekdays": [0, 1, 2, 3, 4], "time_mode": "morning", "reminder_delay": 1},
        date(2027, 2, 1), existing_stage=False)
    assert saved is not None and not errors
    db.commit()

    model = fill.fill_overview(db, email, "teacher", date(2027, 2, 2), settings.tz)
    assert [card["kind"] for card in model["cards"]] == ["custom", "free"]
    assert len(model["groups"]) == 1 and model["show_project_headers"] is False


def test_participant_area_never_sets_management_separator(db, settings):
    email = "admin.teacher@example.test"
    account(db, email, "Admin Teacher")
    project, _stages = campaign(db, "Admin", date(2027, 1, 1), [{
        "start": date(2027, 1, 1), "end": date(2027, 1, 7),
        "resp": [email], "questions": [{"key": "r7e_nav"}],
    }])
    db.add(ProjectMember(project_id=project.id, email=email, role="teacher", is_admin=True))
    db.commit()
    outside = nav.nav_context(db, email=email, role="teacher", is_admin=True,
                              today=date(2027, 1, 2), tz=settings.tz)
    inside = nav.nav_context(db, email=email, role="teacher", is_admin=True,
                             today=date(2027, 1, 2), tz=settings.tz, project_id=project.id)
    assert outside["zone_split"] is False
    assert inside["zone_split"] is True
