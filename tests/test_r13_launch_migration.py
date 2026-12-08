"""Round 13 migration recovers only legacy questionnaires proven live."""
from datetime import date, datetime

from app import migrate13
from app.db import Campaign, Entry, SentMail, Setting, Stage, User, make_sessionmaker


def _stage(project, position, state="draft", archived=False):
    return Stage(campaign=project, position=position,
                 name={"fr": f"Questionnaire {position}", "lt": "", "en": ""},
                 start_date=date(2026, 11, 1), end_date=date(2026, 12, 31),
                 periodicity="once", school_days_only=False, reminders_on=True,
                 instruction={}, thanks={}, setup_state=state,
                 archived_at=datetime(2026, 12, 1) if archived else None)


def test_old_database_launches_answered_or_invited_drafts_once(tmp_path):
    sessions = make_sessionmaker(str(tmp_path / "old-r12.db"))
    with sessions() as db:
        running = Campaign(name={"fr": "TEST", "lt": "", "en": ""},
                           start_date=date(2026, 11, 1), status="running", final_thanks={})
        answered = _stage(running, 1)
        invited = _stage(running, 2)
        later = _stage(running, 3)
        never_used = _stage(running, 4)
        failed_invite = _stage(running, 6)        # the invitation was attempted but never delivered
        draft_project = Campaign(name={"fr": "Draft", "lt": "", "en": ""},
                                 start_date=date(2026, 11, 1), status="draft", final_thanks={})
        draft_answered = _stage(draft_project, 1)
        archived = _stage(running, 5, archived=True)
        db.add_all([running, draft_project])
        user = User(email="legacy@example.org", name="Legacy",
                    first_seen=datetime(2026, 1, 1), last_seen=datetime(2026, 1, 1))
        db.add(user)
        db.flush()
        for stage in (answered, draft_answered, archived):
            db.add(Entry(user_id=user.id, stage_id=stage.id, period_key="once", answers={"q": 1},
                         created_at=datetime(2026, 11, 5), updated_at=datetime(2026, 11, 5)))
        db.add(SentMail(kind="invite", campaign_id=running.id, stage_id=invited.id,
                        email="legacy@example.org", period_key="", sent_at=datetime(2026, 11, 1),
                        ok=True, attempts=1, error=""))
        db.add(SentMail(kind="invite", campaign_id=running.id, stage_id=failed_invite.id,
                        email="legacy@example.org", period_key="", sent_at=datetime(2026, 11, 1),
                        ok=False, attempts=3, error="smtp down"))
        db.commit()

        result = migrate13.migrate(db)
        db.commit()
        assert result == {"launched": 2, "marker": 1}
        assert [stage.setup_state for stage in (answered, invited, later, never_used)] == [
            "ready", "ready", "draft", "draft"]
        assert draft_answered.setup_state == "draft"
        assert failed_invite.setup_state == "draft"
        assert archived.setup_state == "draft"
        assert db.get(Setting, migrate13.MIGRATION_KEY).value == "1"

        answered.setup_state = "draft"
        assert migrate13.migrate(db) == {"launched": 0, "marker": 0}
        assert answered.setup_state == "draft"
    sessions.kw["bind"].dispose()
