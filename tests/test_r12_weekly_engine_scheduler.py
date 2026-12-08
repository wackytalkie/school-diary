from datetime import date, datetime

from app import scheduler
from app.db import Campaign, Entry, ProjectMember, Stage, StageRespondent
from tests.helpers5 import account

EMAIL = "weekly.reminders@school.demo.edu"


def _world(db):
    user = account(db, EMAIL, "Reminder Parent", role="parent")
    campaign = Campaign(name={"fr": "Suivi"}, start_date=date(2026, 12, 7),
                        status="running", final_thanks={})
    db.add(campaign)
    db.flush()
    db.add(ProjectMember(project_id=campaign.id, email=EMAIL, role="parent"))
    stage = Stage(campaign_id=campaign.id, position=1, name={"fr": "Hebdomadaire"},
                  start_date=date(2026, 12, 7), end_date=date(2026, 12, 18),
                  periodicity="weekly", due_weekday=4, late_days=1, max_reminders=2,
                  max_days_back=14, period_mode="choice", school_days_only=True,
                  reminders_on=True, reminder_time="16:00", instruction={}, thanks={})
    db.add(stage)
    db.flush()
    db.add(StageRespondent(stage_id=stage.id, email=EMAIL))
    db.commit()
    return campaign, stage, user


def _env(app, sent):
    settings = app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="diary@example.org")
    return scheduler.SchedEnv(settings, app.state.translations,
                              lambda _settings, message: sent.append(message), lambda: "Student")


def test_weekly_reminders_due_day_and_school_day_catchup_only(db, app):
    _campaign, stage, _user = _world(db)
    sent = []
    env = _env(app, sent)
    reminder_days = []
    for day in range(7, 16):
        results = scheduler.run_due(db, datetime(2026, 12, day, 14), env)  # 16:00 Vilnius
        if any(result["kind"] == scheduler.REMINDER for result in results):
            reminder_days.append(day)
    assert reminder_days == [11, 14]
    assert len(sent) >= 2
    assert "Semaine du 07.12 au 13.12" in sent[-2].get_body(("plain",)).get_content()

    # A day questionnaire closes the week for reminders.
    db.query(Entry).delete()
    db.query(__import__("app.db", fromlist=["SentMail"]).SentMail).delete()
    db.commit()
    user = account(db, EMAIL, "Reminder Parent", role="parent")
    db.add(Entry(stage_id=stage.id, user_id=user.id, period_key="2026-12-08",
                 observed_on=date(2026, 12, 8), created_at=datetime(2026, 12, 8, 10),
                 updated_at=datetime(2026, 12, 8, 10), answers={}))
    db.commit()
    assert not [result for result in scheduler.run_due(db, datetime(2026, 12, 11, 14), env)
                if result["kind"] == scheduler.REMINDER]

    # The configured cap applies to successful sends.
    db.query(Entry).delete()
    db.query(__import__("app.db", fromlist=["SentMail"]).SentMail).delete()
    stage.max_reminders = 1
    db.commit()
    got = []
    for day in (11, 12, 13, 14):
        results = scheduler.run_due(db, datetime(2026, 12, day, 14), env)
        got.extend(day for result in results if result["kind"] == scheduler.REMINDER)
    assert got == [11]



def test_weekly_reminders_stop_once_the_project_is_no_longer_running(db, app):
    campaign, _stage, _user = _world(db)
    campaign.status = "finished"
    db.commit()
    env = _env(app, [])
    for day in (11, 14):
        assert not [result for result in scheduler.run_due(db, datetime(2026, 12, day, 14), env)
                    if result["kind"] == scheduler.REMINDER]
