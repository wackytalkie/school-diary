"""Round 13: Trends completion expects answers only from launched questionnaires (a draft is never "missed")."""
from __future__ import annotations

from datetime import date
from zoneinfo import ZoneInfo

from app import charts7 as D
from tests.helpers5 import account, campaign, entry

T = "trend13@school.demo.edu"


def test_a_draft_questionnaire_expects_nothing(db):
    account(db, T, "Teacher Trends")
    project, (launched, draft) = campaign(db, "Projet 13", date(2026, 11, 30), [
        {"start": date(2026, 11, 30), "end": date(2026, 12, 11), "per": "daily", "resp": [T],
         "questions": [{"key": "t13_a"}]},
        {"start": date(2026, 11, 30), "end": date(2026, 12, 11), "per": "daily", "resp": [T],
         "questions": [{"key": "t13_b"}]}])
    launched.setup_state, draft.setup_state = "ready", "draft"
    db.commit()
    window = D.Window(date(2026, 11, 30), date(2026, 12, 11), date(2026, 11, 16), date(2026, 11, 29), "day", "")
    units = D.completion_units(db, project, window, ZoneInfo("Europe/Vilnius"), today=date(2026, 12, 11))
    assert units and {unit.stage_id for unit in units} == {launched.id}


def _answered_draft_world(db):
    account(db, T, "Teacher Trends")
    project, (launched, draft) = campaign(db, "Projet 13b", date(2026, 11, 30), [
        {"start": date(2026, 11, 30), "end": date(2026, 12, 11), "per": "daily", "resp": [T],
         "questions": [{"key": "t13_c", "type": "scale"}]},
        {"start": date(2026, 11, 30), "end": date(2026, 12, 11), "per": "daily", "resp": [T],
         "questions": [{"key": "t13_d", "type": "scale"}]}])
    launched.setup_state, draft.setup_state = "ready", "draft"
    db.commit()
    entry(db, T, launched, "2026-12-01", {"t13_c": 3})
    entry(db, T, draft, "2026-12-01", {"t13_d": 4})      # an answer must not make a draft "live"
    db.commit()
    return project, launched, draft


def test_an_answered_draft_stays_out_of_trends(db):
    project, launched, draft = _answered_draft_world(db)
    assert [stage.id for stage in D.live_stages(project)] == [launched.id]
    records = D.answer_records(db, project, D.DynamicsQuery(period="all"), ZoneInfo("Europe/Vilnius"), "en",
                               lambda key, **kw: key, viewer_email="admin@demo.edu", viewer_role="admin",
                               viewer_is_admin=True)
    assert records and {record.stage_id for record in records} == {launched.id}
    options = D.filter_options(records, project, "en", lambda key, **kw: key)
    assert [row["value"] for row in options["questionnaires"]] == [launched.id]


def test_draft_questions_are_not_offered_in_trends(db):
    project, launched, draft = _answered_draft_world(db)
    assert {question.stage_id for question in D.project_questions(project)} == {launched.id}
