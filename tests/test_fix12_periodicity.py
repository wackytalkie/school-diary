"""Fix 12: a started questionnaire's schedule locks on its first answer, not its start date."""
from datetime import date, datetime

import pytest
from sqlalchemy import delete, select

from app import campaigns as C
from app import fill as F
from app import periods as P
from app import scheduler as scheduler_service
from app import schedules as custom_schedules
from app.db import Entry, ScheduleVersion, SentMail, Stage
from tests.admin5_fixtures import JORDAN, KID, SAM, post, world  # noqa: F401
from tests.helpers5 import account, campaign, entry


def _delete_answers(db, stage: Stage) -> None:
    db.execute(delete(Entry).where(Entry.stage_id == stage.id))
    db.commit()


def _save_frequency(client, stage: Stage, periodicity: str, respondents: list[str]):
    return post(client, f"/admin/stages/{stage.id}/manual", {
        "section": "respondents",
        "periodicity": periodicity,
        "respondents": respondents,
    })


def _save_dates(client, stage: Stage, start: date):
    return post(client, f"/admin/stages/{stage.id}/manual", {
        "section": "schedule",
        "start_date": start.isoformat(),
        "end_date": stage.end_date.isoformat(),
        "school_breaks": "include",
        "reminders_on": "1",
        "reminder_time": "16:00",
        "late_days": str(stage.late_days),
        "max_reminders": str(stage.max_reminders),
    })


def _legacy_update(client, stage: Stage, *, periodicity: str, start: date):
    return post(client, f"/admin/stages/{stage.id}", {
        "name_fr": stage.name.get("fr", "Questionnaire"),
        "name_lt": stage.name.get("lt", ""),
        "name_en": stage.name.get("en", ""),
        "instruction_fr": stage.instruction.get("fr", ""),
        "instruction_lt": stage.instruction.get("lt", ""),
        "instruction_en": stage.instruction.get("en", ""),
        "thanks_fr": stage.thanks.get("fr", ""),
        "thanks_lt": stage.thanks.get("lt", ""),
        "thanks_en": stage.thanks.get("en", ""),
        "start_date": start.isoformat(),
        "end_date": stage.end_date.isoformat(),
        "periodicity": periodicity,
        "reminders_on": "1",
        "late_days": str(stage.late_days),
        "max_reminders": str(stage.max_reminders),
        "respondents": [row.email for row in stage.respondents],
    })


def test_started_unanswered_stage_keeps_frequency_and_start_editable(admin, world, db):
    stage = world["s2"]
    _delete_answers(db, stage)
    stage.periodicity = "daily"
    db.commit()
    admin.cookies.set("lang", "en")

    respondents = admin.get(f"/admin/stages/{stage.id}?section=respondents")
    assert respondents.status_code == 200
    assert 'name="periodicity" value="daily" checked disabled' not in respondents.text
    # r16: the frequency no longer locks on the first answer, so no "until the first answer" hint for it
    assert "The frequency cannot change" not in respondents.text

    moved = date(2026, 12, 21)
    changed = _legacy_update(admin, stage, periodicity="weekly", start=moved)
    assert changed.status_code == 303
    db.expire_all()
    saved = db.get(Stage, stage.id)
    assert saved.periodicity == "weekly"
    assert saved.start_date == moved
    assert saved.school_days_only is False

    schedule = admin.get(f"/admin/stages/{stage.id}?section=schedule")
    assert f'name="start_date" value="{moved.isoformat()}" disabled' not in schedule.text
    assert "You can change this until the first answer arrives." in schedule.text


def test_first_answer_locks_frequency_and_start_and_forged_posts_are_ignored(admin, world, db):
    """r16 (owner decision 09.12, review 9): after the first answer a weekly questionnaire keeps its frequency (only
    daily <-> once may still change); a forged editor POST is refused, the legacy settings form ignores it."""
    stage = world["s2"]
    admin.cookies.set("lang", "en")
    original_start = stage.start_date
    effective_start = C.stage_dates(stage).start
    original_periodicity = stage.periodicity

    respondents = admin.get(f"/admin/stages/{stage.id}?section=respondents")
    assert 'name="periodicity" value="weekly" checked disabled' in respondents.text
    assert "The frequency cannot change: the questionnaire already has answers." in respondents.text
    schedule = admin.get(f"/admin/stages/{stage.id}?section=schedule")
    assert f'name="start_date" value="{effective_start.isoformat()}" disabled' in schedule.text
    assert "The start date cannot change: the questionnaire already has answers." in schedule.text

    refused = _save_frequency(admin, stage, "daily", [SAM, JORDAN])
    assert refused.status_code == 422 and 'id="err-periodicity"' in refused.text
    assert _save_dates(admin, stage, date(2026, 12, 22)).status_code == 303
    assert _legacy_update(admin, stage, periodicity="once", start=date(2026, 12, 23)).status_code == 303
    db.expire_all()
    saved = db.get(Stage, stage.id)
    assert saved.periodicity == original_periodicity
    assert saved.start_date in (original_start, effective_start)
    assert saved.start_date != date(2026, 12, 23)
    assert saved.school_days_only is True


@pytest.fixture
def custom_stage(db, app):
    app.state.clock = lambda: datetime(2027, 1, 14, 10, 0)
    account(db, KID, "Alex Martin", role="student", lang="en")
    project, (stage,) = campaign(db, "Changing schedule", date(2026, 12, 14), [{
        "name": "Daily check-in",
        "start": date(2026, 12, 14),
        "end": date(2027, 1, 31),
        "per": "custom",
        "resp": [KID],
        "questions": [{"key": "fix12_custom_question"}],
    }])
    db.add(ScheduleVersion(stage_id=stage.id, email=KID, subject_id=None, row_key="person",
                           effective_from=stage.start_date, weekdays=[0, 1, 2, 3, 4],
                           time_mode="morning", exact_time=None, reminder_delay=1,
                           created_at=datetime(2026, 12, 1)))
    db.commit()
    return project, stage


def test_expected_submissions_and_completion_use_new_frequency(admin, db, custom_stage):
    _project, stage = custom_stage
    today = date(2027, 1, 14)
    custom_expected = len(custom_schedules.expected_days(
        db, stage, KID, stage.start_date, stage.end_date))
    assert custom_expected > 0

    assert _save_frequency(admin, stage, "weekly", [KID]).status_code == 303
    db.expire_all()
    stage = db.get(Stage, stage.id)
    weekly_expected = len(P.stage_periods(stage.start_date, stage.end_date, "weekly", True))
    assert weekly_expected != custom_expected
    admin.cookies.set("lang", "en")
    schedule = admin.get(f"/admin/stages/{stage.id}?section=schedule")
    assert schedule.context["expected_count"] == weekly_expected
    # Round 12: the weekly Schedule tab states the weekly rule instead of a raw count (sheet 1)
    assert "expected submissions" not in schedule.text
    assert "One questionnaire expected each week, due" in schedule.text
    assert F.stage_fill_totals(db, C.stage_dates(stage), today) == (
        0, len([period for period in P.stage_periods(stage.start_date, stage.end_date, "weekly", True,
                                                     until=today) if period.end < today]))


def test_scheduler_ignores_old_frequency_markers_and_does_not_duplicate(admin, db, app, custom_stage):
    project, stage = custom_stage
    stage.periodicity = "daily"
    db.add(SentMail(kind="reminder", campaign_id=project.id, stage_id=stage.id, email=KID,
                    period_key="2027-01-15", sent_at=datetime(2027, 1, 15, 10), ok=True,
                    attempts=1, error=""))
    db.commit()

    assert _save_frequency(admin, stage, "weekly", [KID]).status_code == 303
    db.expire_all()
    assert db.get(Stage, stage.id).periodicity == "weekly"

    sent = []
    settings = app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="diary@example.org")
    env = scheduler_service.SchedEnv(settings, app.state.translations,
                                     lambda _settings, message: sent.append(message), lambda: "Learner")
    now = datetime(2027, 1, 15, 14, 0)  # Friday 16:00 in Vilnius
    first = scheduler_service.run_due(db, now, env)
    stage_reminders = [row for row in first if row["kind"] == "reminder" and
                       any(marker[2] == stage.id for marker in row["markers"])]
    assert len(stage_reminders) == 1
    concrete = [marker for marker in stage_reminders[0]["markers"] if marker[2] == stage.id]
    assert [marker[4] for marker in concrete] == ["wk:2027-W02@2027-01-15"]   # R12: one marker per reminder day
    sent_after_first = len(sent)
    assert scheduler_service.run_due(db, now, env) == []
    assert len(sent) == sent_after_first
    old = db.scalars(select(SentMail).where(SentMail.stage_id == stage.id,
                                             SentMail.period_key == "2027-01-15")).all()
    assert len(old) == 1


def test_upcoming_stage_editability_is_unchanged_guard(admin, world):
    """Pure guard: the new answer-based rule must not regress upcoming questionnaires."""
    stage = world["s3"]
    respondents = admin.get(f"/admin/stages/{stage.id}?section=respondents")
    schedule = admin.get(f"/admin/stages/{stage.id}?section=schedule")
    assert respondents.context["editable"]["periodicity"] is True
    assert schedule.context["editable"]["start_date"] is True
    assert 'name="periodicity" value="once" checked disabled' not in respondents.text
    assert 'name="start_date" disabled' not in schedule.text
