"""Shared fixtures of the round-5 admin page tests (tests/test_admin5_*.py)."""
from datetime import date, datetime

import pytest

from tests.conftest import csrf
from tests.helpers5 import account, campaign, entry, opts
from tests.reader_grants import grant_reader

NOW = datetime(2027, 1, 14, 10, 0)      # naive UTC = 12:00 Vilnius, Thursday 14.01.2027
SAM, JORDAN, KID, MORGAN, JAMIE = ("sam@school.demo.edu", "jordan@school.demo.edu", "kid@school.demo.edu", "morgan@school.demo.edu",
                                    "jamie@school.demo.edu")


def post(client, path, data=None, token="auto"):
    payload = dict(data or {})
    if token == "auto":
        payload["csrf_token"] = csrf(client)
    elif token is not None:
        payload["csrf_token"] = token
    return client.post(path, data=payload)


@pytest.fixture
def world(app, db):
    """Running campaign "Suivi" (once → weekly (current) → once upcoming), a draft, a student campaign linked by
    indicator, readers, entries (one anonymous)."""
    app.state.clock = lambda: NOW
    account(db, SAM, "Sam Lee")
    account(db, JORDAN, "Jordan Kim")
    account(db, KID, "Alex Martin", role="student")
    account(db, MORGAN, "Morgan V.", role="reader")
    account(db, JAMIE, "Jamie N.", role="reader")
    from app import lists
    maths = lists.items(db, "subject")[0]
    c, (s1, s2, s3) = campaign(db, "Suivi 2e trimestre", date(2026, 11, 23), [
        {"name": "Observation initiale", "end": date(2026, 12, 13), "per": "once", "resp": [SAM, JORDAN],
         "questions": [{"key": "humeur_init", "required": True}]},
        {"name": "Suivi hebdomadaire", "end": date(2027, 1, 31), "per": "weekly", "resp": [SAM, JORDAN],
         "questions": [{"key": "humeur", "required": True}, {"key": "devoirs", "type": "yesno"},
                       {"key": "ambiance", "type": "choice", "options": opts("calm", "agit")},
                       {"key": "commentaire", "type": "text"}]},
        {"name": "Bilan", "end": date(2027, 2, 7), "per": "once", "resp": [SAM, JORDAN],
         "questions": [{"key": "bilan_hum"}]},
    ])
    d, (d1, d2) = campaign(db, "Suivi 3e trimestre", date(2027, 4, 6), [
        {"name": "A", "end": date(2027, 4, 30), "per": "once", "resp": [SAM], "questions": [{"key": "da"}]},
        {"name": "B", "end": date(2027, 5, 31), "per": "weekly", "resp": [SAM], "questions": [{"key": "db"}]},
    ], status="draft")
    k, (ks,) = campaign(db, "Auto-évaluation", date(2026, 12, 14), [
        {"name": "Mon auto-évaluation", "end": date(2027, 1, 31), "per": "daily", "resp": [KID],
         "questions": [{"key": "feel", "required": True}]}])
    grant_reader(db, c, MORGAN, app.state.settings)
    db.commit()
    entry(db, SAM, s1, "once", {"humeur_init": 3}, created=datetime(2026, 12, 2, 14))
    entry(db, SAM, s2, "2027-W02", {"humeur": 4, "devoirs": True, "ambiance": "calm"},
          created=datetime(2027, 1, 12, 15))
    entry(db, JORDAN, s2, "2027-W01", {"humeur": 2, "devoirs": False, "ambiance": "agit",
                                       "commentaire": "Dispute pendant la récréation"},
          created=datetime(2027, 1, 8, 12))
    from app.roles import set_prefs
    set_prefs(db, JORDAN, maths.id, True)          # anonymity = profile setting (owner decision, R5.7)
    db.commit()
    entry(db, KID, ks, "2027-01-13", {"feel": 5}, created=datetime(2027, 1, 13, 17))
    return {"c": c, "s1": s1, "s2": s2, "s3": s3, "d": d, "d1": d1, "d2": d2, "k": k, "ks": ks, "maths": maths}


@pytest.fixture
def role_clients(new_client, login, world):
    """Logged-in clients for every non-admin role (+ anonymous)."""
    out = {}
    for name, email in (("teacher", SAM), ("reader", MORGAN), ("student", KID)):
        c = new_client()
        assert login(c, email).status_code == 303
        out[name] = c
    out["anon"] = new_client()
    return out
