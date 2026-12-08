"""Shared sample world for the round-5 user-page tests (tests/test_user5_*.py): the mockup data in small.

Today = Thursday 14.01.2027 (Vilnius). Campaign "Suivi 2e trimestre" (23.11.2026 → 07.02.2027): 1. Observation
initiale (once, → 13.12), 2. Suivi hebdomadaire (weekly, → 31.01), 3. Bilan (once, → 07.02). Student campaign
"Auto-évaluation" (daily, school days, 14.12 → 31.01). A draft campaign. Legacy "Journal de suivi" (free).
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import select

from app import campaigns as C
from app import lists
from app.db import ProjectMember, StageRespondent
from app.roles import set_prefs
from tests.helpers5 import account, campaign, entry, opts
from tests.reader_grants import grant_reader

NOW = datetime(2027, 1, 14, 9, 30)          # UTC → 11:30 Vilnius, Thursday
SAM, JORDAN, ROBIN = "sam@school.demo.edu", "jordan@school.demo.edu", "robin@school.demo.edu"
KID, MORGAN, OTHER_READER = "alex@school.demo.edu", "morgan@school.demo.edu", "jamie@school.demo.edu"


def build(app, db, settings) -> dict:
    app.state.clock = lambda: NOW
    account(db, SAM, "Sam Lee")
    account(db, JORDAN, "Jordan Kim")
    account(db, ROBIN, "Robin Taylor")
    account(db, KID, "Alex Martin", role="student")
    account(db, MORGAN, "Morgan Davis", role="reader")
    account(db, OTHER_READER, "Jamie N.", role="reader")
    maths = next(i for i in lists.items(db, "subject") if i.labels.get("fr") == "Mathématiques")
    set_prefs(db, JORDAN, maths.id, True)
    db.commit()
    weekly_qs = [
        {"key": "humeur", "type": "scale", "required": True, "label": "Humeur générale"},
        {"key": "devoirs", "type": "yesno", "required": True, "label": "Devoirs faits ?"},
        {"key": "ambiance", "type": "choice", "label": "Ambiance de la semaine", "options": opts("calme", "agitee")},
        {"key": "commentaire", "type": "text", "label": "Commentaire"},
    ]
    camp, (s1, s2, s3) = campaign(db, "Suivi 2e trimestre", date(2026, 11, 23), [
        {"name": "Observation initiale", "end": date(2026, 12, 13), "per": "once", "resp": [SAM, JORDAN, ROBIN],
         "questions": [{"key": "obs_humeur", "type": "scale", "required": True, "label": "Humeur"}]},
        {"name": "Suivi hebdomadaire", "end": date(2027, 1, 31), "per": "weekly", "resp": [SAM, JORDAN],
         "instruction": "Chaque semaine, notez l'humeur.\n\nUne seule réponse par semaine.", "questions": weekly_qs},
        {"name": "Bilan", "end": date(2027, 2, 7), "per": "once", "resp": [SAM, JORDAN, ROBIN],
         "questions": [{"key": "bilan", "type": "text", "label": "Bilan"}]},
    ])
    auto, (sk,) = campaign(db, "Auto-évaluation 2e trimestre", date(2026, 12, 14), [
        {"name": "Mon auto-évaluation", "end": date(2027, 1, 31), "per": "daily", "school": True, "resp": [KID],
         "instruction": "Chaque jour d'école, dis comment tu te sens.",
         "questions": [{"key": "feel", "type": "scale", "required": True, "label": "Comment je me sens"},
                       {"key": "good", "type": "text", "label": "Ce qui s'est bien passé"}]}])
    draft, (sd,) = campaign(db, "Brouillon secret", date(2027, 3, 1), [
        {"name": "Plus tard", "end": date(2027, 3, 31), "per": "weekly", "resp": [SAM, KID],
         "questions": [{"key": "secret_q", "label": "Secret"}]}], status="draft")
    from app.db import Question
    for q in db.scalars(select(Question).where(Question.type == "text", Question.max_length.is_(None))):
        q.max_length = 2000                       # as the question editor always sets it
    legacy = C.legacy_stage(db)
    for e in (SAM, JORDAN):
        legacy.respondents.append(StageRespondent(stage_id=legacy.id, email=e, added_at=datetime(2026, 9, 1)))
    # Round-9 authorization is membership-backed; mirror the production
    # migration for these older fixture campaigns.
    for project, members in ((camp, ((SAM, "teacher"), (JORDAN, "teacher"), (ROBIN, "teacher"))),
                             (auto, ((KID, "student"),)),
                             (draft, ((SAM, "teacher"), (KID, "student")))):
        for email, role in members:
            db.add(ProjectMember(project_id=project.id, email=email, role=role))
    for project in (camp, auto, draft):
        db.add(ProjectMember(project_id=project.id, email=MORGAN, role="reader"))
    db.flush()
    grant_reader(db, camp, MORGAN, settings)
    grant_reader(db, auto, MORGAN, settings)
    grant_reader(db, draft, MORGAN, settings)
    db.commit()
    e = {
        "sam_s1": entry(db, SAM, s1, "once", {"obs_humeur": 3}, created=datetime(2026, 12, 2, 15, 5)),
        "sam_w02": entry(db, SAM, s2, "2027-W02", {"humeur": 4, "devoirs": True, "ambiance": "calme",
                                                         "commentaire": "Très bonne participation."},
                           created=datetime(2027, 1, 12, 15, 20)),
        "sam_w01": entry(db, SAM, s2, "2027-W01", {"humeur": 4, "devoirs": True},
                           created=datetime(2027, 1, 8, 14, 20)),
        "jordan_w01": entry(db, JORDAN, s2, "2027-W01", {"humeur": 2, "devoirs": False,
                                                         "commentaire": "Dispute pendant la récréation."},
                           created=datetime(2027, 1, 8, 12, 55), anonymous=True, subject_id=maths.id),
        "kid_0113": entry(db, KID, sk, "2027-01-13", {"feel": 5, "good": "J'ai eu 16 en maths."},
                          created=datetime(2027, 1, 13, 17, 44)),
        "kid_0111": entry(db, KID, sk, "2027-01-11", {"feel": 4}, created=datetime(2027, 1, 11, 18, 5)),
    }
    return {"camp": camp, "s1": s1, "s2": s2, "s3": s3, "auto": auto, "sk": sk, "draft": draft, "sd": sd,
            "legacy": legacy, "maths": maths, "e": e}


def client_for(new_client, login, email):
    c = new_client()
    r = login(c, email)
    assert r.status_code == 303, r.text
    return c
