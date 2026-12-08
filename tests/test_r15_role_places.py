"""v9.15.1 (prod case 08.12): a student was ticked in the parents-only "Parent retrospective questionnaire" — their
Today showed it, Manage access did not. A respondent place counts only when the questionnaire asks that person's
role something: no Today card, no form, no mail, no expected answer; the editor refuses new such places and shows
existing ones with a note; launching is blocked while one is there."""
from __future__ import annotations

import html
import re
from datetime import date, datetime

import pytest
from sqlalchemy import select

from app import answering, lifecycle13, scheduler as S
from app.db import ProjectMember, Question, SentMail, StageRespondent
from tests.conftest import csrf
from tests.helpers5 import account, campaign
from tests.helpers_user6 import login_as

PARENT, STUDENT, TEACHER = "parent15@example.org", "student15@example.org", "teacher15@example.org"
D = (date(2026, 12, 8), date(2026, 12, 20))


@pytest.fixture
def world(app, db):
    app.state.clock = lambda: datetime(2026, 12, 8, 9, 30)
    account(db, PARENT, "Dana Parent", role="parent", lang="en")
    account(db, STUDENT, "Sam Student", role="student", lang="en")
    account(db, TEACHER, "Vie Scolaire", role="teacher", lang="en")
    project, (retro, daily) = campaign(db, "Follow-up diary", D[0], [
        {"name": "Parent retrospective questionnaire", "start": D[0], "end": D[1], "per": "daily",
         "resp": [PARENT, STUDENT], "questions": [{"key": "p15"}]},
        {"name": "Student daily questionnaire", "start": D[0], "end": D[1], "per": "daily",
         "resp": [STUDENT], "questions": [{"key": "s15"}]}], status="running")
    for stage in (retro, daily):
        stage.setup_state = "ready"
    db.scalar(select(Question).where(Question.key == "p15")).roles = ["parent"]
    db.scalar(select(Question).where(Question.key == "s15")).roles = ["student"]
    for email, role in ((PARENT, "parent"), (STUDENT, "student"), (TEACHER, "teacher")):
        db.add(ProjectMember(project_id=project.id, email=email, role=role))
    db.commit()
    return project, retro, daily


def test_only_places_that_ask_something_count(db, world):
    _project, retro, daily = world
    assert answering.answering_emails(db, retro) == [PARENT]
    assert answering.silent_places(db, retro) == [STUDENT]
    assert answering.answering_emails(db, daily) == [STUDENT]


def test_the_student_sees_only_his_questionnaire(app, db, new_client, world):
    project, retro, daily = world
    client = login_as(new_client(), db, STUDENT)
    client.cookies.set("lang", "en")
    today = html.unescape(client.get(f"/fill?project={project.id}").text)
    assert "Student daily questionnaire" in today and "Parent retrospective questionnaire" not in today
    assert client.get(f"/fill/{retro.id}").status_code == 404
    assert client.get(f"/fill/{daily.id}").status_code == 200


def test_no_mail_and_no_expected_answer_for_a_silent_place(app, db, world):
    _project, retro, _daily = world
    sent = []
    settings = app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="d@example.org",
                                        base_url="https://diary.example.org")
    env = S.SchedEnv(settings, app.state.translations, lambda _s, m: sent.append(m), lambda: "x")
    S.run_due(db, datetime(2026, 12, 8, 7), env)
    invited = {(row.stage_id, row.email) for row in db.scalars(select(SentMail).where(SentMail.kind == "invite"))}
    assert (retro.id, PARENT) in invited and (retro.id, STUDENT) not in invited
    assert lifecycle13.expected_count(db, retro) == 9 * 1          # 9 school days × the parent only


def test_editor_refuses_new_silent_places_and_marks_existing_ones(app, db, admin, world):
    _project, retro, _daily = world
    admin.cookies.set("lang", "en")
    page = html.unescape(admin.get(f"/admin/stages/{retro.id}?section=respondents").text)
    assert "No questions for teachers in this questionnaire." in page
    assert "No questions for students in this questionnaire." in page
    assert re.search(rf'<input type="checkbox" name="respondents" value="{TEACHER}" disabled', page)
    assert "Has nothing to answer here and does not see it. Untick and save to remove." in page
    refused = admin.post(f"/admin/stages/{retro.id}/manual", data={
        "csrf_token": csrf(admin), "section": "respondents", "respondents": [PARENT, STUDENT, TEACHER],
        "periodicity": "daily"}, follow_redirects=False)
    assert refused.status_code == 422
    db.expire_all()
    assert {row.email for row in db.scalars(select(StageRespondent).where(StageRespondent.stage_id == retro.id))} \
        == {PARENT, STUDENT}                                       # nothing changed
    removed = admin.post(f"/admin/stages/{retro.id}/manual", data={
        "csrf_token": csrf(admin), "section": "respondents", "respondents": [PARENT], "periodicity": "daily"},
        follow_redirects=False)
    assert removed.status_code == 303
    db.expire_all()
    assert {row.email for row in db.scalars(select(StageRespondent).where(StageRespondent.stage_id == retro.id))} \
        == {PARENT}


def test_launch_is_blocked_while_a_silent_place_is_there(db, world):
    _project, retro, _daily = world
    retro.setup_state = "draft"
    db.commit()
    assert lifecycle13.launch_problems(db, retro) == [lifecycle13.SILENT_PLACES]
    db.query(StageRespondent).filter_by(stage_id=retro.id, email=STUDENT).delete()
    db.commit()
    db.expire_all()
    assert lifecycle13.launch_problems(db, retro) == []


def test_manage_access_shows_the_silent_place_to_untick_it(db, admin, world):
    project, retro, _daily = world
    admin.cookies.set("lang", "en")
    page = html.unescape(admin.get(f"/admin/projects/{project.id}/members/{STUDENT}/access").text)
    assert "Parent retrospective questionnaire" in page
    assert "Has nothing to answer here and does not see it. Untick and save to remove." in page


def test_a_questionnaire_without_questions_yet_keeps_every_place(db, world):
    _project, retro, _daily = world
    db.query(Question).filter_by(stage_id=retro.id).delete()
    db.commit()
    db.expire_all()
    assert answering.answering_emails(db, retro) == [PARENT, STUDENT]


def test_completion_expects_nothing_from_a_silent_place(db, world):
    from zoneinfo import ZoneInfo
    from app import charts7 as D
    project, retro, _daily = world
    window = D.Window(date(2026, 12, 8), date(2026, 12, 18), date(2026, 11, 24), date(2026, 12, 7), "day", "")
    units = D.completion_units(db, project, window, ZoneInfo("Europe/Vilnius"), today=date(2026, 12, 18))
    roles = {unit.role for unit in units if unit.stage_id == retro.id}
    assert roles == {"parent"}                                     # no student unit expected for the retrospective


# --- Codex review of v9.15.1: every path that still counted a silent place ------------------------------------
from app.db import Entry, ScheduleVersion  # noqa: E402


def _student_q(db, stage):
    db.add(Question(key=f"st{stage.id}", type="yesno", required=False, position=99, hidden=False,
                    labels={"fr": "Q", "lt": "Q", "en": "Q"}, roles=["student"], stage_id=stage.id))
    db.commit()


def test_a_newly_silent_respondent_cannot_edit_an_old_answer(db, world):
    from app import fill as F
    project, retro, _daily = world
    from app.db import User
    user = db.scalar(select(User).where(User.email == PARENT)) or User(email=PARENT, name="P")
    db.add(user)
    db.flush()
    entry = Entry(user_id=user.id, stage_id=retro.id, period_key="2026-12-08", observed_on=date(2026, 12, 8),
                  author_role="parent", answers={"p15": 3}, created_at=datetime(2026, 12, 8, 8),
                  updated_at=datetime(2026, 12, 8, 8))
    db.add(entry)
    db.commit()
    assert F.can_edit(db, entry, user.id, PARENT, "parent", date(2026, 12, 8))
    db.scalar(select(Question).where(Question.key == "p15")).roles = ["student"]   # parents no longer asked
    db.commit()
    assert not F.can_edit(db, entry, user.id, PARENT, "parent", date(2026, 12, 8))


def test_calendar_has_no_row_for_a_silent_place(app, db, world):
    from zoneinfo import ZoneInfo
    from app import charts
    project, retro, daily = world
    db.query(StageRespondent).filter_by(stage_id=daily.id).delete()            # the student is silent everywhere
    db.commit()
    t = app.state.translations.translator("en")
    timeline = charts.campaign_timeline(db, project, date(2026, 12, 10), ZoneInfo("Europe/Vilnius"), "admin", t, "en")
    names = [row["name"] for row in timeline["rows"]]
    assert len(names) == 1 and "sam" not in " ".join(names).lower(), names


def test_a_duplicate_never_carries_a_silent_place(app, db, world):
    from app import reuse10
    project, retro, _daily = world
    copy, dropped = reuse10.duplicate_stage(db, retro, project, "Copy", "en", app.state.settings)
    db.commit()
    assert {row.email for row in copy.respondents} == {PARENT} and STUDENT in dropped


def test_wizard_step_1_marks_roles_without_questions(app, db, admin, world):
    _project, retro, _daily = world
    admin.cookies.set("lang", "en")
    page = html.unescape(admin.get(f"/admin/stages/{retro.id}/wizard/1").text)
    assert re.search(rf'<input type="checkbox" name="respondents" value="{TEACHER}" disabled', page)
    assert "No questions for teachers in this questionnaire." in page
    assert "Has nothing to answer here and does not see it. Untick and save to remove." in page
    refused = admin.post(f"/admin/stages/{retro.id}/wizard/1", data={
        "csrf_token": csrf(admin), "name": "Parent retrospective questionnaire", "periodicity": "daily",
        "respondents": [PARENT, TEACHER], "action": "continue"}, follow_redirects=False)
    assert refused.status_code == 422
    assert "some of the ticked people have no question for their role" in html.unescape(refused.text)


def test_saving_a_custom_schedule_keeps_a_silent_place(app, db, admin, world):
    _project, retro, _daily = world
    retro.periodicity = "custom"
    db.commit()
    response = admin.post(f"/admin/stages/{retro.id}/manual", data={
        "csrf_token": csrf(admin), "section": "schedule", "schedule_count": "0"}, follow_redirects=False)
    assert response.status_code in (303, 422)
    db.expire_all()
    assert STUDENT in {row.email for row in db.scalars(select(StageRespondent).where(
        StageRespondent.stage_id == retro.id))}                                  # not unticked behind one's back
    forged = admin.post(f"/admin/stages/{retro.id}/manual", data={
        "csrf_token": csrf(admin), "section": "schedule", "schedule_count": "1", "schedule_0_active": "1",
        "schedule_0_email": TEACHER, "schedule_0_weekdays": "0", "schedule_0_time_mode": "evening",
        "schedule_0_reminder_delay": "1", "schedule_0_effective_from": "2026-12-08"}, follow_redirects=False)
    assert forged.status_code == 422                                              # refused, not a server error


def test_trends_roles_come_from_answering_places(db, world):
    from app import trends10
    project, retro, _daily = world
    assert trends10.stage_roles(db, project, [])[retro.id] == ["parent"]


def test_project_readiness_ignores_a_silent_place(db, world):
    from app import core9
    project, retro, daily = world
    project.status = "draft"
    db.query(StageRespondent).filter_by(email=PARENT).delete()
    db.query(StageRespondent).filter_by(stage_id=daily.id).delete()
    db.commit()
    db.expire_all()
    readiness = core9.project_launch_readiness(db.get(type(project), project.id))
    assert readiness["ready"] is False


def test_overview_counts_skip_a_silent_place(db, world):
    from app import campaigns as C
    project, retro, _daily = world
    rows = {row["id"]: row for row in C.stage_rows(db, project, date(2026, 12, 8))}
    assert rows[retro.id]["n_respondents"] == 1


def test_the_answer_is_recomputed_after_a_commit(db, world):
    _project, retro, _daily = world
    assert answering.answering_emails(db, retro) == [PARENT]
    db.scalar(select(Question).where(Question.key == "p15")).roles = ["parent", "student"]
    db.commit()
    assert answering.answering_emails(db, retro) == [PARENT, STUDENT]


def test_reminders_skip_a_silent_place(app, db, world):
    _project, retro, _daily = world
    sent = []
    settings = app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="d@example.org",
                                        base_url="https://diary.example.org")
    env = S.SchedEnv(settings, app.state.translations, lambda _s, m: sent.append(m), lambda: "x")
    for day in (8, 9, 10, 11):
        S.run_due(db, datetime(2026, 12, day, 15), env)
    mailed = {(row.kind, row.stage_id, row.email) for row in db.scalars(select(SentMail))}
    assert not any(email == STUDENT and sid == retro.id for _kind, sid, email in mailed)
    assert any(kind == "reminder" and sid == retro.id and email == PARENT for kind, sid, email in mailed)


def test_manage_access_unticks_a_silent_place(db, admin, world):
    project, retro, daily = world
    response = admin.post(f"/admin/projects/{project.id}/members/{STUDENT}/access", data={
        "csrf_token": csrf(admin), "trends_access": "inherit",
        "questionnaires_shown": [str(retro.id), str(daily.id)], "questionnaires": [str(daily.id)]},
        follow_redirects=False)
    assert response.status_code == 303
    db.expire_all()
    assert {row.stage_id for row in db.scalars(select(StageRespondent).where(StageRespondent.email == STUDENT))} \
        == {daily.id}
