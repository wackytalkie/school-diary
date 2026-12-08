"""Round 13 test world: the demo project (scripts/seed_demo.py) plus, for teacher Alice, a weekly questionnaire
(7–18 Dec, due Friday) and a one-time one (9–20 Dec) — the data of the approved Round 13 mockups."""
from __future__ import annotations

from datetime import date

from sqlalchemy import select

from app.db import Campaign, Question, Stage, StageRespondent
from scripts import seed_demo

ALICE, PARENT = "alice.maths@example.org", "parent.demo@example.org"


def demo_with_weekly_and_once(app, db):
    seed_demo.create_demo(app)
    db.expire_all()
    project = db.scalar(select(Campaign).where(Campaign.name["en"].as_string() == "Demo — term monitoring"))

    def stage(position, name, periodicity, start, end, **extra):
        row = Stage(campaign_id=project.id, position=position, name={"fr": name, "lt": name, "en": name},
                    start_date=start, end_date=end, periodicity=periodicity, school_days_only=True,
                    reminders_on=True, reminder_time="16:00", late_days=1, max_reminders=2,
                    instruction={"en": "Please assess the child's typical condition.", "fr": "Évaluez.", "lt": "Įvertinkite."},
                    thanks={}, setup_state="ready", **extra)
        db.add(row)
        db.flush()
        for index in range(3):
            db.add(Question(key=f"r13_{periodicity}_{index}", type="scale", required=True, position=index + 1,
                            hidden=False, labels={"en": f"Question {index + 1}", "fr": "Q", "lt": "Q"},
                            min=0, max=4, stage_id=row.id, roles=["teacher", "parent"]))
        for email in (ALICE, PARENT):
            db.add(StageRespondent(stage_id=row.id, email=email))
        return row

    weekly = stage(10, "Weekly teacher questionnaire", "weekly", date(2026, 12, 7), date(2026, 12, 18),
                   due_weekday=4, period_mode="choice", max_days_back=14)
    once = stage(11, "Retrospective Teacher Questionnaire (Sept–Nov 2026)", "once",
                 date(2026, 12, 9), date(2026, 12, 20))
    db.commit()
    return project, weekly, once
