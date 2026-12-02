"""Shared fixtures of the round-6 admin page tests (tests/test_admin6_*.py): the round-5 world plus a parent
respondent, question roles, a holiday series and an absence."""
from datetime import date, datetime

import pytest
from sqlalchemy import select

from app import holidays as H
from app.db import Question
from tests.admin5_fixtures import JAMIE, KID, JORDAN, SAM, NOW, MORGAN, post, world  # noqa: F401
from tests.helpers5 import account, entry

PAR = "taylor.l@gmail.com"          # parent: any domain, password only
PAR2 = "parent@school.demo.edu"            # parent with a school address (can sign in through the mocked OAuth)


@pytest.fixture
def w6(app, db, world):
    account(db, PAR, "Taylor Morgan", role="parent")
    account(db, PAR2, "Robin Parent", role="parent")
    from baltcore_auth import Account
    acc = db.scalar(select(Account).where(Account.email == PAR))
    acc.domain_exempt = True
    s2 = world["s2"]
    from app.db import StageRespondent
    s2.respondents.append(StageRespondent(stage_id=s2.id, email=PAR, added_at=datetime(2026, 12, 1)))
    qs = {q.key: q for q in db.scalars(select(Question).where(Question.stage_id == s2.id)).all()}
    qs["humeur"].roles = ["teacher", "parent"]
    qs["devoirs"].roles = ["teacher", "parent"]
    qs["ambiance"].roles = ["teacher"]
    qs["commentaire"].roles = ["parent"]
    ser, _ = H.create_series(db, "Vacances Lituanie 2026–2027")
    H.add_period(db, ser, {"name": {"fr": "Vacances de Noël", "lt": "Kalėdų atostogos", "en": ""},
                           "start": date(2026, 12, 21), "end": date(2027, 1, 2)})
    ser2, _ = H.create_series(db, "Vacances France 2026–2027")
    world["c"].holiday_series_id = ser.id
    world["c"].public_holidays = "lt"
    db.commit()
    entry(db, PAR, s2, "2027-W01", {"humeur": 5, "devoirs": True}, created=datetime(2027, 1, 8, 20))
    db.execute(__import__("sqlalchemy").text("UPDATE entries SET author_role='parent' WHERE user_id="
                                             "(SELECT id FROM users WHERE email=:e)"), {"e": PAR})
    a = H.add_absence(db, {"start": date(2027, 1, 11), "end": date(2027, 1, 15), "category": "maladie"}, PAR,
                      "parent", now=datetime(2027, 1, 11, 6))
    db.commit()
    return {**world, "ser": ser, "ser2": ser2, "abs": a, "q": qs}


@pytest.fixture
def clients6(new_client, login, w6):
    """Logged-in clients for every non-admin role (+ anonymous)."""
    out = {}
    for name, email in (("teacher", SAM), ("reader", MORGAN), ("student", KID), ("parent", PAR2)):
        c = new_client()
        assert login(c, email).status_code == 303, name
        out[name] = c
    out["anon"] = new_client()
    return out
