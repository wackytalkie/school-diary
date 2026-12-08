"""Round 13 (owner): no "questionnaire N of M", period, frequency, reminder, answer counts or dates in mails."""
from __future__ import annotations

from datetime import date, datetime

import pytest
from sqlalchemy import select

from app import campaigns as C
from app import scheduler as S
from app.db import User
from tests.helpers_round13 import ALICE, PARENT, demo_with_weekly_and_once

FORBIDDEN = ("Questionnaire 5 of", " of 5", "Period", "Frequency", "Reminder", "a single answer",
             "if the questionnaire is not filled in", "expected", "Last questionnaire",
             "Cancelled on", "ended on", "starts today", "started on")


@pytest.fixture
def world(app, db):
    project, weekly, once = demo_with_weekly_and_once(app, db)
    settings = app.state.settings.with_(mail_from="diary@example.org", smtp_user="u", smtp_password="p")
    env = S.SchedEnv(settings, app.state.translations, lambda s_, m: None, lambda: "Émile D. · 5e")
    schedule = C.schedule(project)
    return {"project": project, "env": env, "settings": settings, "schedule": schedule,
            "once": next(sd for sd in schedule if sd.stage.id == once.id),
            "weekly": next(sd for sd in schedule if sd.stage.id == weekly.id)}


def _recipient(db, email, role, name):
    return S.Recipient(email, name, "en", role, db.scalar(select(User.id).where(User.email == email)))


def _text(world, model, to):
    assert not [block for block in model.blocks if block["type"] == "facts"]      # no facts table at all
    return S.render_mail(model, world["settings"], to).get_body(("html",)).get_content()


def _clean(html):
    for phrase in FORBIDDEN:
        assert phrase not in html, phrase


@pytest.mark.parametrize("email,role,name,who", [(ALICE, "teacher", "Alice Mercier", "one of the teachers"),
                                                 (PARENT, "parent", "Camille Martin", "one of the people")])
def test_invitation_says_who_fills_it_in_and_nothing_technical(db, world, email, role, name, who):
    sd, schedule = world["once"], world["schedule"]
    model = S.build_invite(db, world["env"], _recipient(db, email, role, name), world["project"], sd,
                           schedule.index(sd), len(schedule), date(2026, 12, 9))
    html = _text(world, model, email)
    assert f"You are {who} who fill it in." in html and "Please assess the child" in html
    assert "Fill in the questionnaire" in html
    _clean(html)


def test_thanks_with_the_next_questionnaire(db, world):
    sd, nxt, schedule = world["weekly"], world["once"], world["schedule"]
    model = S.build_thanks(db, world["env"], _recipient(db, ALICE, "teacher", "Alice Mercier"), world["project"],
                           sd, schedule.index(sd), len(schedule), (nxt, schedule.index(nxt)), date(2026, 12, 9))
    html = _text(world, model, ALICE)
    assert "Next questionnaire" in html and "Questionnaire completed · Weekly teacher questionnaire" in html
    assert "Retrospective Teacher Questionnaire" in html
    _clean(html)


def test_final_and_cancel_mails(db, world):
    project = world["project"]
    r = _recipient(db, ALICE, "teacher", "Alice Mercier")
    _clean(_text(world, S.build_final(db, world["env"], r, project, date(2026, 12, 21)), ALICE))
    project.status, project.cancelled_at = C.CANCELLED, datetime(2026, 12, 9, 10)
    db.commit()
    html = _text(world, S.build_cancel(db, world["env"], r, project, date(2026, 12, 9)), ALICE)
    assert "is cancelled" in html
    _clean(html)
