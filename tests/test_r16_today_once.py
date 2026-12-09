"""Round 16, backlog item 1: a once questionnaire answered before (or after) a frequency change.

Prod case 09.12 (rebuilt with fictional people): a parent answers the once questionnaire "Parent retrospective
questionnaire" (08.12-20.12) at 08:57 Vilnius; a daily "Parent daily questionnaire" has no answer. Her Today at
09:00 showed the answered once card as "Due today · Your saved progress 0 of N · View submission", next to
"Today (1)" and the fixed sentence "One short task is due today".

Frequency changed after answers (owner decision 09.12): daily -> once, the latest entry inside the once window answers the
once questionnaire; once -> daily, the once entry answers its own day. Entries are never re-keyed.

Mutation evidence (observed 2026-12-09 with ``pytest -q -p no:cacheprovider tests/test_r16_today_once.py
tests/test_r16_today_greeting.py``; to rerun: apply one row, run, restore). Belongs in tests/mutations/ (outside w2's
file list):

| Mutation | Red test | Observed |
|---|---|---|
| app/fill.py, routes_user9.py, today.html back to f8ff066 | every test here except `..._outside_the_once_window...` (a guard) | `Submitted` missing on the once card; `1 == 0` nav count with an absent day; `period_entry` None |
| today.html parent card: progress block without `not card.entry_id` | `test_prod_case_answered_once_card_is_not_due` | `Due today`/saved progress beside View submission |
| `period_entry`: oldest instead of latest match, plus no `sd.start <=` window check | `test_daily_then_once_latest_...`, `test_daily_entry_outside_...` | entry 1 (07.12) instead of 3 (09.12) |
| `stage_entries_by_period`: no fallback | `test_once_then_daily_entry_answers_its_own_day` | KeyError `(1, '2026-12-09')` |
| today.html back to f8ff066 (student) | `test_student_answered_once_card_and_sentence` | fixed "One check-in…" instead of `2 check-ins…` |
| today.html student badge without the `entry_id` branch | `test_student_answered_once_card_and_sentence` | `Ready` badge beside View submission |
| `day_part`: `hour <= 12` for morning | greeting `[12:00]`, `test_day_part_every_hour`, summer-time test | `Good morning` at 12:00 |
"""
from __future__ import annotations

import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app import campaigns as C, fill as F
from app.db import Absence, Campaign, Entry, ProjectMember, Question, Stage, StageRespondent, Student
from tests.helpers5 import account

PARENT = "dana.parent@example.org"
VILNIUS = ZoneInfo("Europe/Vilnius")
ONCE_TITLE = "Parent retrospective questionnaire"
DAILY_TITLE = "Parent daily questionnaire"
QUESTIONS = 4                                     # the prod questionnaires had 73; the count is what matters


def _labels(text):
    return {"en": text, "fr": text, "lt": text}


STUDENT = "sam.student@school.demo.edu"


def _stage(db, project, position, title, periodicity, start, end, email, role, **extra):
    stage = Stage(campaign_id=project.id, position=position, name=_labels(title), start_date=start, end_date=end,
                  periodicity=periodicity, school_days_only=False, reminders_on=True, reminder_time="16:00",
                  late_days=10, max_reminders=2, instruction={}, thanks={}, setup_state="ready", **extra)
    db.add(stage)
    db.flush()
    for index in range(QUESTIONS):
        db.add(Question(key=f"r16_{position}_{index}", type="yesno", required=True, position=index + 1,
                        hidden=False, labels=_labels(f"Question {index + 1}"), roles=[role], stage_id=stage.id))
    db.add(StageRespondent(stage_id=stage.id, email=email))
    return stage


def _build(app, db, new_client, login, email, name, role):
    """Project with stage 21 (once, 08.12-20.12, late 10 days, 16:00, period mode choice) and stage 14 (daily
    from 08.12, 16:00) answered by ``email`` in ``role``. Returns page(utc_datetime) -> response and db objects."""
    user = account(db, email, name=name, role=role, lang="en")
    student = Student(name="Sam Student", class_label="5A")
    db.add(student)
    db.flush()
    project = Campaign(name=_labels("Sam's year"), start_date=date(2026, 12, 1), status="running",
                       final_thanks={}, public_holidays="lt", student_id=student.id)
    db.add(project)
    db.flush()
    db.add(ProjectMember(project_id=project.id, email=email, role=role, is_admin=False, read_access=True))
    daily = _stage(db, project, 1, DAILY_TITLE, "daily", date(2026, 12, 8), date(2027, 1, 31), email, role)
    once = _stage(db, project, 2, ONCE_TITLE, "once", date(2026, 12, 8), date(2026, 12, 20), email, role,
                  period_mode="choice")
    db.commit()
    client = new_client()
    assert login(client, email, name=name).status_code == 303
    assert client.get("/lang/en").status_code == 303

    def page(at_utc):
        app.state.clock = lambda: at_utc
        response = client.get(f"/fill?project={project.id}")
        assert response.status_code == 200
        return response
    return {"page": page, "user": user, "project": project, "daily": daily, "once": once, "client": client}


@pytest.fixture
def world(app, db, new_client, login):
    return _build(app, db, new_client, login, PARENT, "Dana Parent", "parent")


def _entry(db, user, stage, key, created_utc, observed_on, role="parent"):
    entry = Entry(user_id=user.id, stage_id=stage.id, period_key=key, created_at=created_utc,
                  updated_at=created_utc, observed_on=observed_on, author_role=role,
                  answers={f"r16_{stage.position}_{i}": "yes" for i in range(QUESTIONS)})
    db.add(entry)
    db.commit()
    return entry


def _card(text, title):
    """The parent card (``r9-primary-task`` section) of one questionnaire; exactly one must exist."""
    cards = [chunk.split("</section>")[0] for chunk in text.split('<section class="card r9-primary-task')[1:]
             if f"<h2>{title}</h2>" in chunk.split("</section>")[0]]
    assert len(cards) == 1, (title, len(cards))
    return cards[0]


def _nav_count(text):
    found = re.findall(r">Today \((\d+)\)</a>", text)
    return int(found[0]) if found else 0


def _due_cards(text):
    return len(re.findall(r'<span class="badge accent">Due today</span>', text))


# ------------------------------------------------------------------------------- prod case 09.12

def test_prod_case_answered_once_card_is_not_due(world, db):
    entry = _entry(db, world["user"], world["once"], "once", datetime(2026, 12, 9, 6, 57, 38), date(2026, 12, 9))
    text = world["page"](datetime(2026, 12, 9, 7, 0)).text          # 09:00 Vilnius
    once = _card(text, ONCE_TITLE)
    assert '<span class="badge ok">Submitted</span>' in once
    assert f'href="/entries/{entry.id}/view">View submission</a>' in once
    assert "Due today" not in once and "Your saved progress" not in once and f"0 of {QUESTIONS}" not in once
    daily = _card(text, DAILY_TITLE)                                  # unanswered: still due, as before
    assert '<span class="badge accent">Due today</span>' in daily and "Start questionnaire" in daily
    assert f"0 of {QUESTIONS} answered" in daily
    # header count and sentence count exactly the due cards
    assert _due_cards(text) == 1 and _nav_count(text) == 1
    assert "<p>One short task is due today.</p>" in text


def test_sentence_follows_the_number_of_due_cards(world, db):
    text = world["page"](datetime(2026, 12, 9, 7, 0)).text          # nothing answered: two due cards
    assert _due_cards(text) == 2 and _nav_count(text) == 2
    assert "<p>2 short tasks are due today.</p>" in text
    _entry(db, world["user"], world["once"], "once", datetime(2026, 12, 9, 6, 57), date(2026, 12, 9))
    _entry(db, world["user"], world["daily"], "2026-12-09", datetime(2026, 12, 9, 7, 30), date(2026, 12, 9))
    text = world["page"](datetime(2026, 12, 9, 8, 0)).text
    assert _due_cards(text) == 0 and _nav_count(text) == 0
    assert "<p>Everything for today is done. Thank you!</p>" in text


def test_sentence_in_french_and_lithuanian(world, db):
    client = world["client"]
    for lang, two in (("fr", "2 courtes tâches sont à faire aujourd’hui."),
                      ("lt", "Šiandien reikia atlikti 2 trumpas užduotis.")):
        assert client.get(f"/lang/{lang}").status_code == 303
        assert f"<p>{two}</p>" in world["page"](datetime(2026, 12, 9, 7, 0)).text


def test_optional_absent_day_is_not_counted_as_due(world, db):
    db.add(Absence(start=date(2026, 12, 9), end=date(2026, 12, 9), category="autre", note=None,
                   created_by=PARENT, created_by_role="parent", student_id=world["project"].student_id))
    _entry(db, world["user"], world["once"], "once", datetime(2026, 12, 9, 6, 57), date(2026, 12, 9))
    text = world["page"](datetime(2026, 12, 9, 7, 0)).text
    assert "Due today" not in _card(text, DAILY_TITLE)                # the daily card is optional today
    assert _due_cards(text) == 0 and _nav_count(text) == 0
    assert "<p>Everything for today is done. Thank you!</p>" in text


def test_student_answered_once_card_and_sentence(app, db, new_client, login):
    world = _build(app, db, new_client, login, STUDENT, "Sam Student", "student")
    text = world["page"](datetime(2026, 12, 9, 7, 0)).text
    assert "<p>2 check-ins are ready for you today.</p>" in text and _nav_count(text) == 2
    entry = _entry(db, world["user"], world["once"], "once", datetime(2026, 12, 9, 6, 57), date(2026, 12, 9),
                   role="student")
    text = world["page"](datetime(2026, 12, 9, 7, 0)).text
    heroes = [chunk.split("</section>")[0] for chunk in text.split('<section class="card r9-student-hero')[1:]]
    once = next(card for card in heroes if f"<h2>{ONCE_TITLE}</h2>" in card)
    assert '<span class="badge ok">Submitted</span>' in once and f"/entries/{entry.id}/view" in once
    assert "Ready" not in once
    assert "<p>One check-in is ready for you today.</p>" in text and _nav_count(text) == 1


# ------------------------------------------------------------------------------- daily -> once

def test_daily_then_once_latest_entry_inside_the_window_answers_once(world, db):
    once, user = world["once"], world["user"]
    once.periodicity = "daily"
    db.commit()
    before = _entry(db, user, once, "2026-12-07", datetime(2026, 12, 7, 9), date(2026, 12, 7))   # before 08.12
    first = _entry(db, user, once, "2026-12-08", datetime(2026, 12, 8, 9), date(2026, 12, 8))
    latest = _entry(db, user, once, "2026-12-09", datetime(2026, 12, 9, 6, 57), date(2026, 12, 9))
    once.periodicity = "once"                                         # the admin's change after the answers
    db.commit()

    assert F.period_entry(db, once.id, user.id, "once").id == latest.id
    text = world["page"](datetime(2026, 12, 9, 7, 0)).text
    card = _card(text, ONCE_TITLE)
    assert '<span class="badge ok">Submitted</span>' in card and f"/entries/{latest.id}/view" in card
    assert _nav_count(text) == 1                                      # only the daily questionnaire is due
    # no second answer for the once period, and it does not come back as due on later days
    with pytest.raises(F.FillError) as refused:
        F.check_can_create(db, C.stage_dates(once), user.id, PARENT, "parent", date(2026, 12, 9))
    assert refused.value.code == "already_filled" and refused.value.entry_id == latest.id
    later = world["page"](datetime(2026, 12, 15, 7, 0)).text
    assert "Submitted" in _card(later, ONCE_TITLE) and "Due today" not in _card(later, ONCE_TITLE)
    # completion grid / totals read the same match; the edit window is the once window
    assert F.stage_entries_by_period(db, once.id)[(user.id, "once")].id == latest.id
    assert F.edit_until(latest) == date(2026, 12, 20)
    # entries untouched
    db.expire_all()
    stored = {row.id: row.period_key for row in db.scalars(select(Entry).where(Entry.stage_id == once.id))}
    assert stored == {before.id: "2026-12-07", first.id: "2026-12-08", latest.id: "2026-12-09"}


def test_daily_entry_outside_the_once_window_does_not_answer_it(world, db):
    once, user = world["once"], world["user"]
    _entry(db, user, once, "2026-12-07", datetime(2026, 12, 7, 9), date(2026, 12, 7))
    assert F.period_entry(db, once.id, user.id, "once") is None
    card = _card(world["page"](datetime(2026, 12, 9, 7, 0)).text, ONCE_TITLE)
    assert '<span class="badge accent">Due today</span>' in card


# ------------------------------------------------------------------------------- once -> daily

def test_once_then_daily_entry_answers_its_own_day(world, db):
    once, user = world["once"], world["user"]
    entry = _entry(db, user, once, "once", datetime(2026, 12, 9, 6, 57), date(2026, 12, 9))
    once.periodicity = "daily"
    db.commit()
    assert F.period_entry(db, once.id, user.id, "2026-12-09").id == entry.id
    assert F.period_entry(db, once.id, user.id, "2026-12-10") is None
    today = _card(world["page"](datetime(2026, 12, 9, 7, 0)).text, ONCE_TITLE)
    assert '<span class="badge ok">Submitted</span>' in today and f"/entries/{entry.id}/view" in today
    tomorrow = _card(world["page"](datetime(2026, 12, 10, 7, 0)).text, ONCE_TITLE)
    assert '<span class="badge accent">Due today</span>' in tomorrow and "View submission" not in tomorrow
    assert F.stage_entries_by_period(db, once.id)[(user.id, "2026-12-09")].id == entry.id
    assert F.edit_until(entry) == date(2026, 12, 9)
    db.expire_all()
    assert db.get(Entry, entry.id).period_key == "once"
