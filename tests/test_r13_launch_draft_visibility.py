"""Draft questionnaires never become respondent-visible merely because data exists."""
from datetime import date, datetime

from app import campaigns, scheduler
from app.db import Campaign, Entry, ProjectMember, Question, Stage, StageRespondent
from tests.conftest import TEACHER_A
from tests.helpers5 import account


def _draft_world(db):
    user = account(db, TEACHER_A, "Alice Teacher")
    project = Campaign(name={"fr": "Projet actif", "lt": "", "en": "Active project"},
                       start_date=date(2026, 12, 1), status="running", final_thanks={"fr": "Merci"})
    stage = Stage(campaign=project, position=1,
                  name={"fr": "Ajouté plus tard", "lt": "", "en": "Added later"},
                  start_date=date(2026, 12, 1), end_date=date(2026, 12, 10),
                  periodicity="daily", school_days_only=False, reminders_on=True,
                  reminder_time="16:00", late_days=1, max_reminders=2,
                  instruction={}, thanks={}, setup_state="draft")
    db.add(project)
    db.flush()
    db.add_all([
        ProjectMember(project_id=project.id, email=TEACHER_A, role="teacher", is_admin=False),
        StageRespondent(stage_id=stage.id, email=TEACHER_A),
        Question(key="later_draft", type="scale", required=False, position=1, hidden=False,
                 labels={"fr": "Question", "lt": "", "en": "Question"}, min=1, max=5,
                 roles=["teacher"], stage_id=stage.id),
    ])
    db.flush()
    db.add(Entry(user_id=user.id, stage_id=stage.id, period_key="2026-12-03", answers={"later_draft": 3},
                 observed_on=date(2026, 12, 3), created_at=datetime(2026, 12, 3, 10),
                 updated_at=datetime(2026, 12, 3, 10), author_role="teacher"))
    db.commit()
    return project, stage


def test_draft_with_answer_is_not_live_today_or_openable(teacher, db):
    project, stage = _draft_world(db)
    assert campaigns.live_stage_ids(db, project.stages) == set()

    overview = teacher.get("/fill")
    assert overview.status_code == 200
    assert stage.id not in {card["stage"].id for group in overview.context["groups"]
                            for card in group["cards"]}
    assert teacher.get(f"/fill/{stage.id}").status_code == 404


def test_draft_sends_no_invitation_or_reminder(app, db):
    project, stage = _draft_world(db)
    sent = []
    settings = app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="diary@example.org")
    env = scheduler.SchedEnv(settings, app.state.translations, lambda _s, msg: sent.append(msg),
                             lambda: "Student")
    result = scheduler.run_due(db, datetime(2026, 12, 3, 14, 30), env)
    assert not [row for row in result if row["markers"] and row["markers"][0][2] == stage.id]
    assert sent == []
