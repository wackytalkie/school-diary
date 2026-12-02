"""Dev only: the round-5 sample of scripts/dev_seed5.py plus what the user-page mockups show (agent C):
reader access to three campaigns (switcher, "Toutes mes campagnes (3)"), the Journal de suivi form of mockup 58
(question order, instruction), the student's 4-question form with instruction (74) and a few free-text answers.

    python scripts/dev_seed5_user.py /tmp/r5user               # seed
    DEV_TODAY=2027-01-14 python scripts/dev_seed5_user.py /tmp/r5user --serve 8771

Never used in production: nothing here is imported by the app.
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from sqlalchemy import select  # noqa: E402

import dev_seed5 as base_seed  # noqa: E402
from app import campaigns as C  # noqa: E402
from app.db import Campaign, CampaignReader, Entry, Question, Stage, User  # noqa: E402
from app.main import create_app  # noqa: E402

READER = "morgan.davis@school.example"




def extend(base: Path) -> None:
    app = create_app(base_seed.settings_for(base))
    db = app.state.sessionmaker()
    leg = C.legacy_stage(db)
    leg.instruction = {"fr": "Notez un événement marquant dès qu'il se produit, en classe ou pendant la récréation.",
                       "lt": "Pažymėkite svarbų įvykį vos jam įvykus — per pamoką ar per pertrauką.", "en": ""}
    order = ["date_observation", "heure", "moment", "matiere", "mood", "comportements", "notes"]
    for qq in db.scalars(select(Question).where(Question.stage_id == leg.id)):
        if qq.key in order:
            qq.position = order.index(qq.key) + 1
        else:  # incident / context: hidden in the sample form (mockup 58), answers stay displayed
            qq.hidden = True
            qq.position = 20 + qq.id
    auto = db.scalar(select(Campaign).where(Campaign.name["fr"].as_string() == "Auto-évaluation 2e trimestre"))
    ss = auto.stages[0]
    ss.instruction = {"fr": "Chaque jour d'école, dis en quelques clics comment tu te sens et comment s'est passée ta "
                            "journée. Il n'y a pas de bonne ou de mauvaise réponse.",
                      "lt": "Kiekvieną mokslo dieną keliais paspaudimais papasakok, kaip jautiesi ir kaip praėjo diena. "
                            "Nėra gerų ar blogų atsakymų.", "en": ""}
    labels = {"je_me_sens": ("Comment je me sens aujourd'hui", "Pas bien", "Très bien"),
              "ma_concentration": ("Ma concentration en classe", "Très difficile", "Très facile")}
    for qq in db.scalars(select(Question).where(Question.stage_id == ss.id)):
        if qq.key in labels:
            fr, lo, hi = labels[qq.key]
            qq.labels = {"fr": fr, "lt": "", "en": ""}
            qq.min_label, qq.max_label = {"fr": lo, "lt": "", "en": ""}, {"fr": hi, "lt": "", "en": ""}
    db.add(Question(key="bien_passe", type="text", required=False, position=4, hidden=False, max_length=500,
                    labels={"fr": "Ce qui s'est bien passé aujourd'hui", "lt": "Kas šiandien pavyko", "en": ""},
                    stage_id=ss.id, created_at=datetime(2026, 12, 1)))
    texts = {"2027-01-13": "J'ai eu 16 au contrôle de maths et j'ai joué au foot à la récré.",
             "2027-01-11": "Le cours de musique."}
    for e in db.scalars(select(Entry).where(Entry.stage_id == ss.id)):
        if e.period_key in texts:
            e.answers = {**e.answers, "bien_passe": texts[e.period_key]}
    eg = db.scalar(select(User).where(User.email == base_seed.EMAIL["Casey Brown"]))
    for e in db.scalars(select(Entry).where(Entry.user_id == eg.id, Entry.period_key == "2027-W02")):
        e.answers = {**e.answers, "commentaire": "Très bavard cette semaine, mais de bonnes idées à l'oral. "
                                                 "Devoir de lituanien non rendu."}
    # a campaign finished last week: final thanks on the home pages (teacher + student)
    from datetime import date
    from app.db import Stage, StageRespondent
    fin = Campaign(name={"fr": "Bilan du 1er trimestre", "lt": "Pirmojo trimestro apibendrinimas", "en": ""},
                   start_date=date(2026, 12, 14), status="finished", created_at=datetime(2026, 12, 1),
                   final_thanks={"fr": "Merci à toutes et à tous pour vos bilans du 1er trimestre. Ils ont été lus "
                                       "attentivement et serviront à préparer la rencontre avec l'école.",
                                 "lt": "Dėkojame visiems už pirmojo trimestro apibendrinimus.", "en": ""})
    db.add(fin)
    fst = Stage(position=1, name={"fr": "Bilan", "lt": "", "en": ""}, end_date=date(2027, 1, 8), periodicity="once",
                school_days_only=False, reminders_on=False, instruction={"fr": "", "lt": "", "en": ""},
                thanks={"fr": "", "lt": "", "en": ""}, created_at=datetime(2026, 12, 1))
    fin.stages.append(fst)
    for e in (base_seed.EMAIL["Sam Lee"], base_seed.EMAIL["Jordan Kim"], "alex.l@school.example"):
        fst.respondents.append(StageRespondent(email=e, added_at=datetime(2026, 12, 1)))
    for c in (leg.campaign, auto):
        if db.get(CampaignReader, (c.id, READER)) is None:
            db.add(CampaignReader(campaign_id=c.id, email=READER, granted_at=datetime(2026, 12, 1, 9)))
    db.commit()
    db.close()
    app.state.sessionmaker.kw["bind"].dispose()
    print("extended for the user pages")


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/r5user")
    if "--serve" in sys.argv:
        base_seed.serve(target, int(sys.argv[sys.argv.index("--serve") + 1]))
    else:
        base_seed.seed(target)
        extend(target)
