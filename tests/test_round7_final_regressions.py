"""Final visual-QA regressions.  Each behavior failed on the merged round-7 base."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from sqlalchemy import select

from app import charts7 as D, scheduler, schedules as S
from app.db import (Absence, Entry, ListItem, NoLesson, ProjectMember, ProjectTeacherSubject, SentMail, Stage,
                    StageRespondent, Student, User)
from tests.test_round7b_core import TEACHER, account, project


def _text(message):
    return message.get_body(("plain",)).get_content()


def test_daily_aggregate_includes_later_due_project_and_respects_custom_max(db, app):
    """B1: 11:00 custom + 16:00 daily become one mail at 11:00 on every local day."""
    account(db, TEACHER, "Test Person")
    student = Student(name="Test Student", class_label="5e")
    subject = ListItem(kind="subject", labels={"fr": "Mathématiques"}, position=1)
    db.add_all([student, subject]); db.flush()

    custom_project = project(db, student, "Projet cours")
    custom_project.start_date = date(2027, 1, 4)
    custom_project.status = "running"
    custom = Stage(campaign_id=custom_project.id, position=1, name={"fr": "Par cours"},
                   start_date=date(2027, 1, 4), end_date=date(2027, 1, 8),
                   periodicity="custom", reminders_on=True, late_days=5, max_reminders=2,
                   instruction={}, thanks={})
    db.add_all([ProjectMember(project_id=custom_project.id, email=TEACHER, role="teacher"),
                ProjectTeacherSubject(project_id=custom_project.id, email=TEACHER,
                                      subject_id=subject.id, position=1), custom])
    db.flush(); db.add(StageRespondent(stage_id=custom.id, email=TEACHER)); db.flush()
    version, errors = S.save_schedule(
        db, custom, TEACHER, subject.id,
        {"weekdays": [0], "time_mode": "exact", "exact_time": "11:00", "reminder_delay": 1},
        date(2027, 1, 1), existing_stage=False, role="teacher")
    assert version and not errors

    daily_project = project(db, student, "Projet quotidien")
    daily_project.start_date = date(2027, 1, 4)
    daily_project.status = "running"
    daily = Stage(campaign_id=daily_project.id, position=1, name={"fr": "Chaque jour"},
                  start_date=date(2027, 1, 4), end_date=date(2027, 1, 8), periodicity="daily",
                  reminders_on=True, school_days_only=True, instruction={}, thanks={})
    db.add_all([ProjectMember(project_id=daily_project.id, email=TEACHER, role="teacher"), daily])
    db.flush(); db.add(StageRespondent(stage_id=daily.id, email=TEACHER)); db.flush()
    teacher_user = db.scalar(select(User).where(User.email == TEACHER))
    db.add(Entry(user_id=teacher_user.id, stage_id=daily.id, period_key="2027-01-04",
                 answers={}, created_at=datetime(2027, 1, 4, 12), updated_at=datetime(2027, 1, 4, 12)))
    db.commit()

    sent = []
    env = scheduler.SchedEnv(
        app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="diary@example.test"),
        app.state.translations, lambda _settings, message: sent.append(message), lambda: "Test Student")
    reminder_results = []
    for day in (5, 6, 7):
        all_results = scheduler.run_due(db, datetime(2027, 1, day, 9, 0), env)
        early = [result for result in all_results if result["kind"] == scheduler.REMINDER]
        later = [result for result in scheduler.run_due(
            db, datetime(2027, 1, day, 14, 5), env) if result["kind"] == scheduler.REMINDER]
        reminder_results.append(early + later)
        assert not (early and later)

    assert [len(results) for results in reminder_results] == [1, 1, 1]
    reminder_messages = [message for message in sent if message["Subject"].startswith("Rappel")]
    assert len(reminder_messages) == 3
    assert all("Projet quotidien" in _text(message) for message in reminder_messages)
    assert all("Projet cours" in _text(message) for message in reminder_messages[:2])
    assert "Projet cours" not in _text(reminder_messages[2])
    custom_markers = list(db.scalars(select(SentMail).where(
        SentMail.kind == scheduler.REMINDER, SentMail.stage_id == custom.id,
        SentMail.period_key.like("r7:%"))).all())
    assert len(custom_markers) == custom.max_reminders


def test_weekday_role_bar_colours_are_the_legend_colours():
    """Q7: the stable role palette is used by both bars and legend."""
    rows = []
    for index, role in enumerate(("teacher", "parent", "student"), 1):
        rows.append(D.AnswerRecord(
            index, date(2027, 1, 4), 1, "Questionnaire", 1, "indicator", "Mood", "scale",
            index + 1, role, role, f"email:{role}", role.title(), False, None, "", False,
            None, "Morning", 0, False, {}, 1, 5))
    chart = D._weekday_chart(rows, D.DynamicsQuery(compare="role"), "Mood", "en", lambda key: key)
    legend = {series["name"]: series["colour"] for series in chart["series"]}
    assert all(bar["colour"] == legend[bar["series"]] for bar in chart["bars"])


def test_weekday_choice_draws_per_option_shares():
    options = {"calm": "Calm", "busy": "Busy"}
    rows = []
    for index, (day, value) in enumerate(((4, "calm"), (4, "calm"), (4, "busy"), (5, "busy")), 1):
        observed = date(2027, 1, day)
        rows.append(D.AnswerRecord(
            index, observed, 1, "Questionnaire", 1, "indicator", "Atmosphere", "choice",
            value, "teacher", "teacher", "email:teacher", "Teacher", False, None, "", False,
            None, "Morning", observed.weekday(), False, options, 1, 5))
    chart = D._weekday_chart(rows, D.DynamicsQuery(compare="role"), "Atmosphere", "en", lambda key: key)
    shares = {(bar["series"], bar["weekday"]): round(bar["value"], 1) for bar in chart["bars"]}
    assert chart["percent"] is True
    assert shares[("Calm", 0)] == 66.7 and shares[("Busy", 0)] == 33.3
    assert shares[("Calm", 1)] == 0.0 and shares[("Busy", 1)] == 100.0


def test_completion_uses_real_custom_and_ordinary_schedules(db, app):
    first, second = "schedule.one@school.demo.edu", "schedule.two@school.demo.edu"
    account(db, first, "Schedule One")
    account(db, second, "Schedule Two")
    student = Student(name="Scheduled Student", class_label="5e")
    subject = ListItem(kind="subject", labels={"fr": "Mathématiques"}, position=1)
    db.add_all([student, subject]); db.flush()
    project_row = project(db, student, "Scheduled Project")
    project_row.start_date = date(2027, 1, 4)
    project_row.status = "running"
    custom = Stage(campaign_id=project_row.id, position=1, name={"fr": "Custom"},
                   start_date=date(2027, 1, 4), end_date=date(2027, 1, 8), periodicity="custom",
                   reminders_on=True, instruction={}, thanks={})
    weekly = Stage(campaign_id=project_row.id, position=2, name={"fr": "Weekly"},
                   start_date=date(2027, 1, 4), end_date=date(2027, 1, 10), periodicity="weekly",
                   reminders_on=True, instruction={}, thanks={})
    db.add_all([
        ProjectMember(project_id=project_row.id, email=first, role="teacher"),
        ProjectMember(project_id=project_row.id, email=second, role="teacher"),
        ProjectTeacherSubject(project_id=project_row.id, email=first, subject_id=subject.id, position=1),
        ProjectTeacherSubject(project_id=project_row.id, email=second, subject_id=subject.id, position=1),
        custom, weekly,
    ])
    db.flush()
    db.add_all([StageRespondent(stage_id=custom.id, email=first),
                StageRespondent(stage_id=custom.id, email=second),
                StageRespondent(stage_id=weekly.id, email=first),
                StageRespondent(stage_id=weekly.id, email=second)])
    db.flush()
    assert S.save_schedule(db, custom, first, subject.id,
                           {"weekdays": [0, 2, 4], "time_mode": "morning", "reminder_delay": 1},
                           date(2027, 1, 1), existing_stage=False, role="teacher")[0]
    assert S.save_schedule(db, custom, second, subject.id,
                           {"weekdays": [1], "time_mode": "morning", "reminder_delay": 1},
                           date(2027, 1, 1), existing_stage=False, role="teacher")[0]
    db.add(Absence(start=date(2027, 1, 6), end=date(2027, 1, 6), category="maladie",
                   created_by=first, created_by_role="teacher", student_id=student.id,
                   created_at=datetime(2027, 1, 1, 8)))
    db.add(NoLesson(stage_id=custom.id, email=second, day=date(2027, 1, 5),
                    subject_id=subject.id, created_at=datetime(2027, 1, 1, 8)))
    first_user = db.scalar(select(User).where(User.email == first))
    db.add_all([
        Entry(user_id=first_user.id, stage_id=custom.id,
              period_key=S.period_key(date(2027, 1, 4), subject.id), subject_id=subject.id,
              answers={}, observed_on=date(2027, 1, 4), created_at=datetime(2027, 1, 4, 12),
              updated_at=datetime(2027, 1, 4, 12)),
        Entry(user_id=first_user.id, stage_id=weekly.id, period_key="2027-W01", answers={},
              observed_on=date(2027, 1, 8), created_at=datetime(2027, 1, 8, 12),
              updated_at=datetime(2027, 1, 8, 12)),
    ])
    db.commit()
    window = D.Window(date(2027, 1, 4), date(2027, 1, 10), date(2026, 12, 28),
                      date(2027, 1, 3), "week", "04.01–10.01")
    done, expected = D.completion_for_window(
        db, project_row, window, app.state.settings.tz, date(2027, 1, 10))
    assert (done, expected) == (2, 4)
    assert D.completion_for_window(
        db, project_row, window, app.state.settings.tz, date(2027, 1, 10),
        stage_ids={custom.id}) == (1, 2)


def test_final_mail_templates_use_shared_layout_and_structured_blocks(app, settings):
    """ML2/ML3: project and ownership messages are never unstyled one-off HTML."""
    from app import project_mails
    t = app.state.translations.translator("en")
    member = project_mails.project_member(
        settings, t, to="recipient@example.test", name="Test Person", project="Test project",
        role="Teacher", student="Test Student", dates="01.01.2027 – 31.01.2027",
        actor="Project admin", url="http://testserver/projects", subjects=["Mathematics"], lang="en")
    owner = project_mails.owner_transfer(
        settings, t, to="recipient@example.test", name="Test Person", other_name="Previous owner",
        new_owner=True, kept_admin=True, actor="Previous owner", at="01.01.2027 10:00",
        url="http://testserver/admin/settings", lang="en", project_count=6)
    old_owner = project_mails.owner_transfer(
        settings, t, to="old@example.test", name="Old Owner",
        other_name="New Owner (new@example.test)", new_owner=False, kept_admin=True,
        actor="Old Owner", at="01.01.2027 10:00", url="http://testserver/projects",
        lang="en", project_count=6)
    for message in (member, owner):
        html = message.get_body(("html",)).get_content()
        assert "background-color:#F7F8FA" in html
        assert "border-radius:12px" in html
        assert "background:#2346D6" in html
    assert "questionnaire starts" in member.get_body(("plain",)).get_content()
    old_text = old_owner.get_body(("plain",)).get_content()
    assert "You transferred ownership to New Owner (new@example.test)" in old_text
    assert "Administrator of all 6 projects" in old_text


def test_more_options_use_segmented_controls_and_one_line_custom_dates():
    """03/43: approved controls replace the old select/radio field layouts."""
    root = Path(__file__).parents[1]
    template = (root / "app/templates/dyn/_panel.html").read_text()
    css = (root / "app/static/dyn.css").read_text()
    for control in ("segments('measure'", "segments('y_axis'", "segments('step'", "dyn-chart-type"):
        assert control in template
    assert "dyn-date-range" in template
    assert ".dyn-segmented" in css and ".dyn-date-range{display:flex" in css


def test_custom_schedule_cards_stack_inside_a_mobile_viewport():
    """#49: the custom respondent table must not retain its desktop minimum width."""
    css = (Path(__file__).parents[1] / "app/static/r5-admin.css").read_text()
    assert ".schedule-table thead { display: none; }" in css
    assert ".schedule-table, .schedule-table tbody, .schedule-table tr:not(.schedule-group), .schedule-table td" in css


def test_login_settings_use_members_copy_and_noninteractive_captcha_row(app):
    """M9: sign-in summary/copy and CAPTCHA presentation match the approved settings card."""
    root = Path(__file__).parents[1]
    template = (root / "app/templates/admin_settings.html").read_text()
    assert "r7e.admin.login_password_text" in template
    assert 'class="toggle-row info-row"' in template
    assert "name=\"captcha" not in template
    t = app.state.translations.translator("fr")
    assert "page Membres" in t("r7e.admin.login_password_text")
    assert t("r7.admin.login_state", google="activé").startswith("Mot de passe : toujours")
