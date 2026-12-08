"""Round 15 (prod 08.12): Review said "unanswered" for answered Number questions (draft 18.0 on a 0-decimal question).
A real answer that does not pass any more is shown as "to correct", not as "unanswered"."""
from __future__ import annotations

import html
import re
from app.db import Question
from tests.conftest import csrf
from tests.test_round9_respondents import respondent_project  # noqa: F401


def _number(db, stage, key="dose", required=True, **extra):
    db.add(Question(key=key, type="number", required=required, position=50, hidden=False,
                    labels={"fr": "Dose", "lt": "Dozė", "en": "Please specify the dosage."}, roles=["parent"],
                    stage_id=stage.id, decimals=0, unit_key="mg", unit_labels={"fr": "mg", "lt": "mg", "en": "mg"},
                    **extra))
    db.commit()


def _save(client, stage, **values):
    """Save every section with the same values (each section keeps its own questions)."""
    for section in ("1", "2"):
        client.post(f"/fill/{stage.id}", data={"csrf_token": csrf(client), "section": section, **values,
                                               "action": "save"})


def _review(client, stage):
    return client.post(f"/fill/{stage.id}", data={"csrf_token": csrf(client), "action": "review"})


def test_an_answered_number_question_passes_review(respondent_project, db):
    client, _user, _project, stage = respondent_project
    _number(db, stage)
    _number(db, stage, key="awake", required=False)
    _save(client, stage, r9_ready="yes", dose="18", awake="1")
    from app.db import FillDraft
    assert db.query(FillDraft).one().answers["dose"] == 18.0           # the draft keeps a float, as on prod
    review = _review(client, stage)
    assert review.status_code == 200
    assert "Ready to submit" in review.text and "unanswered" not in review.text


def test_an_answer_that_no_longer_passes_is_to_correct_not_unanswered(respondent_project, db):
    client, _user, _project, stage = respondent_project
    _number(db, stage, max=100.0)
    _save(client, stage, r9_ready="yes", dose="90")
    question = db.query(Question).filter_by(stage_id=stage.id, key="dose").one()
    question.max = 50.0                                   # the admin narrowed the range after the draft was saved
    db.commit()
    review = _review(client, stage)
    text = html.unescape(review.text)
    assert review.status_code == 422
    assert "1 to correct" in text and "unanswered" not in text
    assert "Some answers need a correction." in text
    assert "#q-dose" in text


def test_missing_and_to_correct_are_counted_apart(respondent_project, db):
    client, _user, _project, stage = respondent_project
    _number(db, stage, max=100.0)
    _save(client, stage, dose="90")
    question = db.query(Question).filter_by(stage_id=stage.id, key="dose").one()
    question.max = 50.0
    db.commit()
    text = html.unescape(_review(client, stage).text)
    rows = re.findall(r'<strong>[^<]*</strong><small>([^<]*)</small>', text)
    assert "1 unanswered" in rows and "1 to correct" in rows                # two sections, one problem each
    assert "Some answers are missing or need a correction." in text
