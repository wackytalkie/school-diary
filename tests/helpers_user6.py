"""Round-6 sample world for the user-page tests (tests/test_user6_*.py): the round-5 world (helpers_user5) plus a
parent (any e-mail, password only) answering the weekly stage with her own questions, Christmas holidays and a
student absence 11.01–15.01.2027 (today = Thursday 14.01.2027)."""
from __future__ import annotations

import base64
import json
from datetime import date, datetime

from itsdangerous import TimestampSigner
from sqlalchemy import select

from baltcore_auth import Account

from app import holidays as H
from app.db import ProjectMember, Question, StageRespondent, Student
from tests.conftest import SECRET
from tests.helpers5 import account, entry, opts
from tests.helpers_user5 import KID, JORDAN, SAM, MORGAN, build as build5
from tests.reader_grants import grant_reader

PARENT = "taylor.l@gmail.com"
PARENT2 = "pavel.l@gmail.com"


def build(app, db, settings, grant: bool = True, absence: bool = True) -> dict:
    w = build5(app, db, settings)
    account(db, PARENT, "Taylor Morgan", role="parent")
    account(db, PARENT2, "Riley Morgan", role="parent")
    for email in (PARENT, PARENT2):
        acc = db.scalar(select(Account).where(Account.email == email))
        acc.domain_exempt = True
    s2 = w["s2"]
    s2.respondents.append(StageRespondent(stage_id=s2.id, email=PARENT, added_at=datetime(2026, 11, 20)))
    db.add(ProjectMember(project_id=w["camp"].id, email=PARENT, role="parent"))
    # Round-7 production migration materialises the student card and current
    # project memberships before these pages run.  Keep the shared fixture at
    # that real data shape rather than relying on the removed global fallback.
    student = Student(name="Alex Martin", class_label="4e")
    db.add(student); db.flush()
    w["camp"].student_id = student.id
    db.add(Question(key="sommeil", type="choice", position=9, labels={"fr": "Sommeil pendant la semaine", "lt": "",
                                                                       "en": ""},
                    options=opts("bien", "moyen", "mal"), stage_id=s2.id, roles=["parent"]))
    q = {x.key: x for x in db.scalars(select(Question).where(Question.stage_id == s2.id)).all()}
    q["humeur"].roles = ["teacher", "parent"]
    q["devoirs"].roles = ["teacher", "parent"]
    q["ambiance"].roles = ["teacher"]
    q["commentaire"].roles = ["teacher", "parent"]
    ser, _ = H.create_series(db, "Vacances Lituanie 2026–2027")
    H.add_period(db, ser, {"name": {"fr": "Vacances de Noël", "lt": "Kalėdų atostogos", "en": "Christmas holidays"},
                           "start": date(2026, 12, 21), "end": date(2027, 1, 2)})
    w["camp"].holiday_series_id = ser.id
    w["auto"].holiday_series_id = ser.id
    db.commit()
    if grant:
        grant_reader(db, w["camp"], PARENT, settings)
    if absence:
        H.add_absence(db, {"start": date(2027, 1, 11), "end": date(2027, 1, 15), "category": "maladie"},
                      PARENT, "parent", datetime(2027, 1, 11, 6, 42), student_id=student.id)
        H.add_absence(db, {"start": date(2026, 12, 16), "end": date(2026, 12, 16), "category": "autre"},
                      "owner@example.org", "admin", datetime(2026, 12, 17, 7, 5), student_id=student.id)
    db.commit()
    w["e"]["parent_w01"] = entry(db, PARENT, s2, "2027-W01", {"humeur": 3, "devoirs": False, "sommeil": "moyen",
                                                              "commentaire": "Fatigué après la rentrée."},
                                 created=datetime(2027, 1, 8, 19, 15))
    from app.db import Entry
    w["e"]["parent_w01"].author_role = "parent"
    db.commit()
    w.update({"ser": ser, "q": q})
    return w


def login_as(client, db, email):
    """Signed session cookie for ``email`` (parents use password login only; no Google mock possible)."""
    acc = db.scalar(select(Account).where(Account.email == email))
    data = base64.b64encode(json.dumps({"auth_uid": acc.id, "auth_ver": acc.session_version}).encode())
    client.cookies.set("session", TimestampSigner(SECRET).sign(data).decode(), domain="testserver.local", path="/")
    r = client.get("/")
    assert r.status_code == 303, r.text
    return client
