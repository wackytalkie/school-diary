"""Dev only: a local diary with the round-5 mockup sample data (docs/round5/src/render*.py) for visual checks.

    python scripts/dev_seed5.py /tmp/r5dev        # creates /tmp/r5dev/diary.db (replaces it)
    DEV_TODAY=2027-01-14 python scripts/dev_seed5.py /tmp/r5dev --serve 8770

``--serve`` runs uvicorn with the clock frozen at DEV_TODAY 12:00 Vilnius and a dev-only sign-in
``/__dev/login?email=…`` (mocked Google claims). Never used in production: nothing here is imported by the app.
"""
from __future__ import annotations

import os
import random
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from baltcore_auth import Account  # noqa: E402

from app import campaigns as C, fill as F, periods as P, qstore  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import AccountPref, Campaign, CampaignReader, Entry, ListItem, Question, Role, Stage, \
    StageRespondent, User  # noqa: E402
from app.main import create_app  # noqa: E402

ADMIN = "owner@example.org"
TEACHERS = ["Sam Lee", "Jordan Kim", "Casey Brown", "Alex Rivera", "Robin Taylor"]
EMAIL = {n: n.lower().replace(" ", ".").replace("ė", "e") + "@school.example" for n in TEACHERS}
TZ = None


def settings_for(base: Path) -> Settings:
    return Settings(google_client_id="dev", google_client_secret="dev", secret_key="dev-secret-" + "x" * 40,
                    base_url="http://localhost", allowed_domain="school.example", admin_emails=frozenset({ADMIN}),
                    student_label="Alex Martin · 4ème", database_path=str(base / "diary.db"),
                    questions_path=str(ROOT / "questions.yaml"), cookie_secure=False, timezone="Europe/Vilnius",
                    scheduler_enabled=False)


def utc(day: date, hm: str) -> datetime:
    h, m = map(int, hm.split(":"))
    return P.at_local(day, __import__("datetime").time(h, m), TZ)


def person(db, name, email, role="teacher", status="active", last=None, created=datetime(2026, 9, 1)):
    acc = Account(email=email, name=name, lang="fr", status=status, blocked=False, created_at=created,
                  last_login_at=last, password_hash="x" if status == "active" else None)
    db.add(acc)
    if role != "teacher":
        db.add(Role(email=email, role=role))
    u = None
    if status == "active":
        u = User(email=email, name=name, first_seen=datetime(2026, 9, 1), last_seen=last or datetime(2026, 9, 1))
        db.add(u)
    db.flush()
    return u


def q(stage, key, qtype, label, pos, required=False, roles=None, **kw):
    lab = label if isinstance(label, dict) else {"fr": label, "lt": "", "en": ""}
    obj = Question(key=key, type=qtype, required=required, position=pos, hidden=False, labels=lab,
                   stage_id=stage.id, created_at=datetime(2026, 11, 1), **kw)
    obj.roles = list(roles or ["teacher"])      # R6.2 "Qui répond"
    return obj


def opts(*pairs):
    return [{"id": i, "label": {"fr": fr, "lt": lt, "en": ""}, "hidden": False} for i, fr, lt in pairs]


def stage(c, pos, name, end, per, resp, school=True, ins=None, thanks=None):
    st = Stage(position=pos, name=name, end_date=end, periodicity=per, school_days_only=school, reminders_on=True,
               instruction=ins or {"fr": "", "lt": "", "en": ""}, thanks=thanks or {"fr": "", "lt": "", "en": ""},
               created_at=datetime(2026, 11, 1))
    c.stages.append(st)
    for e in resp:
        st.respondents.append(StageRespondent(email=e, added_at=datetime(2026, 11, 1)))
    return st


def add(db, sd, user, email, role, answers, when, anonymous=False):
    """``anonymous`` is ignored: anonymity is the teacher's profile setting (assumption 41)."""
    qs = F.form_questions(db, sd.stage.id, role=role)
    return F.create_entry(db, sd, user.id, email, role, answers, when, TZ, qs)


def seed(base: Path, admins: bool = False) -> None:
    global TZ
    base.mkdir(parents=True, exist_ok=True)
    dbp = base / "diary.db"
    if dbp.exists():
        dbp.unlink()
    st_ = settings_for(base)
    TZ = st_.tz
    app = create_app(st_)
    db = app.state.sessionmaker()
    users = {}
    users["admin"] = person(db, "Alex Morgan", ADMIN, last=datetime(2027, 1, 14, 7, 12))
    lasts = {"Sam Lee": datetime(2027, 1, 12, 15, 18), "Jordan Kim": datetime(2027, 1, 8, 12, 50),
             "Casey Brown": datetime(2027, 1, 13, 16, 38), "Alex Rivera": datetime(2027, 1, 10, 19, 1),
             "Robin Taylor": datetime(2026, 12, 13, 18, 29)}
    for n in TEACHERS:
        users[n] = person(db, n, EMAIL[n], last=lasts[n])
    users["Avery"] = person(db, "Avery Chen", "avery.chen@school.example", last=datetime(2026, 11, 20, 9, 0))
    person(db, "Morgan Davis", "morgan.davis@school.example", role="reader", last=datetime(2027, 1, 13, 16, 2))
    person(db, "Jamie Wilson", "jamie.wilson@school.example", role="reader", status="invited", last=None,
           created=datetime(2027, 1, 14, 8, 0))
    users["Alex"] = person(db, "Alex Martin", "alex.l@school.example", role="student", last=datetime(2027, 1, 13, 17, 44))
    db.commit()
    subj = {i.labels["fr"]: i.id for i in db.scalars(select(ListItem).where(ListItem.kind == "subject"))}
    mom = {i.labels["fr"]: i.id for i in db.scalars(select(ListItem).where(ListItem.kind == "moment"))}
    db.add(AccountPref(email=EMAIL["Jordan Kim"], default_subject_id=subj["Mathématiques"], anonymous_default=True))
    db.add(AccountPref(email=EMAIL["Sam Lee"], default_subject_id=subj["Français"], anonymous_default=False))

    # ---- legacy "Journal de suivi" (migration): extra round-5 questions + entries
    leg = C.legacy_stage(db)
    lc = leg.campaign
    lc.start_date = date(2026, 9, 2)
    leg.respondents.clear()
    db.flush()
    for n in TEACHERS:
        leg.respondents.append(StageRespondent(email=EMAIL[n], added_at=datetime(2026, 9, 2)))
    leg.respondents.append(StageRespondent(email="avery.chen@school.example", added_at=datetime(2026, 9, 2)))
    for oq in db.scalars(select(Question).where(Question.stage_id == leg.id)):
        oq.position += 10
    db.add_all([
        q(leg, "date_observation", "date", {"fr": "Date d'observation", "lt": "Stebėjimo data", "en": "Observation date"}, 1,
          required=True, max_days_back=14),
        q(leg, "heure", "time", {"fr": "Heure", "lt": "Laikas", "en": "Time"}, 2),
        q(leg, "moment", "moment", {"fr": "Moment de la journée", "lt": "Dienos metas", "en": "Time of day"}, 3),
        q(leg, "matiere", "subject", {"fr": "Matière", "lt": "Dalykas", "en": "Subject"}, 4, required=True),
        q(leg, "comportements", "checks", {"fr": "Comportements observés", "lt": "Pastebėtas elgesys", "en": ""}, 5,
          options=opts(("bav", "Bavardage", "Plepėjimas"), ("oubli", "Oubli de matériel", "Pamiršo priemones"),
                       ("retard", "Retard", "Vėlavimas"), ("part", "Participation active", "Aktyvus dalyvavimas"),
                       ("aide", "Aide un camarade", "Padeda draugui"))),
    ])
    db.commit()
    lsd = C.stage_dates(leg)
    rnd = random.Random(5)
    who = TEACHERS + []
    d = date(2026, 11, 30)
    while d < date(2027, 1, 14):
        if d.weekday() < 5 and not (date(2026, 12, 21) <= d <= date(2027, 1, 1)) and rnd.random() < 0.55:
            n = rnd.choice(who)
            checks = sorted(rnd.sample(["bav", "oubli", "retard", "part", "aide"], rnd.choice([1, 1, 2, 3])))
            add(db, lsd, users[n], EMAIL[n], "teacher",
                {"date_observation": d.isoformat(), "heure": f"{rnd.choice([9, 10, 11, 13, 14])}:{rnd.choice(['05', '20', '40'])}",
                 "moment": rnd.choice(list(mom.values())), "matiere": rnd.choice(list(subj.values())[:6]),
                 "comportements": checks, "mood": rnd.choice([2, 3, 3, 4, 4]), "incident": rnd.random() < 0.3},
                utc(d, "17:30"), anonymous=(n == "Jordan Kim"))
        d += timedelta(days=1)
    add(db, lsd, users["Jordan Kim"], EMAIL["Jordan Kim"], "teacher",
        {"date_observation": "2027-01-14", "heure": "10:40", "moment": mom["Récréation"], "matiere": subj["Mathématiques"],
         "mood": 2, "incident": True, "comportements": ["bav", "oubli"],
         "notes": "Dispute avec un camarade pendant la récréation, réglée avec le surveillant."},
        utc(date(2027, 1, 14), "12:05"), anonymous=True)

    # ---- "Suivi 2e trimestre" (the main sample)
    ins = {"fr": "Chaque semaine, notez en quelques clics l'humeur et la concentration d'Alex pendant vos cours, et si les "
                 "devoirs ont été faits. Pensez à remplir le vendredi, après votre dernier cours avec lui.\n\nUne seule "
                 "réponse par semaine ; vous pouvez la modifier jusqu'à dimanche soir.",
           "lt": "Kiekvieną savaitę keliais paspaudimais pažymėkite Alexo nuotaiką ir dėmesį per jūsų pamokas bei ar buvo "
                 "atlikti namų darbai. Geriausia pildyti penktadienį, po paskutinės pamokos su juo.", "en": ""}
    c = Campaign(name={"fr": "Suivi 2e trimestre", "lt": "Antrojo trimestro stebėsena", "en": ""},
                 start_date=date(2026, 11, 23), status="running", created_at=datetime(2026, 11, 20),
                 final_thanks={"fr": "Merci à toutes et à tous pour votre participation au suivi du 2e trimestre. Vos "
                                     "observations nous aident beaucoup à accompagner Alex.",
                               "lt": "Dėkojame visiems už dalyvavimą antrojo trimestro stebėsenoje. Jūsų pastebėjimai "
                                     "labai padeda palaikyti Alexą.", "en": ""})
    db.add(c)
    s1 = stage(c, 1, {"fr": "Observation initiale", "lt": "Pradinis stebėjimas", "en": ""}, date(2026, 12, 13), "once",
               [EMAIL[n] for n in TEACHERS])
    s2 = stage(c, 2, {"fr": "Suivi hebdomadaire", "lt": "Savaitinė stebėsena", "en": "Weekly follow-up"},
               date(2027, 1, 31), "weekly", [EMAIL[n] for n in TEACHERS[:4]], ins=ins,
               thanks={"fr": "Merci pour votre suivi hebdomadaire pendant ces sept semaines !",
                       "lt": "Ačiū už savaitinę stebėseną per šias septynias savaites!", "en": ""})
    s3 = stage(c, 3, {"fr": "Bilan", "lt": "Apibendrinimas", "en": ""}, date(2027, 2, 7), "once",
               [EMAIL[n] for n in TEACHERS])
    db.flush()
    scale = dict(min=1, max=5)
    ml = {"fr": "Très mauvaise", "lt": "", "en": ""}
    mx = {"fr": "Très bonne", "lt": "", "en": ""}
    h1 = q(s1, "humeur_init", "scale", "Humeur générale", 1, True, min_label=ml, max_label=mx, **scale)
    db.add_all([h1, q(s1, "relations", "scale", "Relations avec les camarades", 2, True, **scale),
                q(s1, "remarques_init", "text", "Remarques", 3, max_length=2000)])
    db.flush()
    h1.indicator_id = h1.id
    tp = ["teacher", "parent"]
    h2 = q(s2, "humeur", "scale", "Humeur générale", 1, True, min_label=ml, max_label=mx, indicator_id=h1.id,
           roles=tp, **scale)
    db.add_all([h2, q(s2, "concentration", "scale", "Concentration en classe", 2, True, **scale),
                (dev := q(s2, "devoirs", "yesno", "Devoirs faits ?", 3, True, roles=tp)),
                q(s2, "ambiance", "choice", "Ambiance de la semaine", 4,
                  options=opts(("calm", "Calme", "Rami"), ("var", "Variable", "Permaininga"), ("agit", "Agitée", "Nerami"))),
                q(s2, "sommeil", "choice", "Sommeil pendant la semaine", 5, roles=["parent"],
                  options=opts(("bien", "Bien dormi", "Gerai miegojo"), ("moyen", "Moyen", "Vidutiniškai"),
                               ("mal", "Mal dormi", "Blogai miegojo"))),
                q(s2, "commentaire", "text", "Commentaire", 6, max_length=2000, roles=tp)])
    h3 = q(s3, "humeur_bilan", "scale", "Humeur générale", 1, True, indicator_id=h1.id, **scale)
    db.add_all([h3, q(s3, "progres", "yesno", "Progrès constatés ?", 2, True),
                q(s3, "concentration_bilan", "scale", "Concentration en classe", 3, True, **scale),
                q(s3, "bilan", "text", "Bilan", 4, max_length=2000)])
    db.add(CampaignReader(campaign_id=c.id, email="morgan.davis@school.example", granted_at=datetime(2026, 11, 25, 9)))
    db.commit()
    sd1, sd2 = C.stage_dates(s1), C.stage_dates(s2)
    once = {"Sam Lee": ("2026-12-02", "16:05", 3), "Jordan Kim": ("2026-12-05", "09:40", 4),
            "Casey Brown": ("2026-12-11", "18:12", 2), "Robin Taylor": ("2026-12-13", "20:31", 4)}
    for n, (dd, hm, v) in once.items():
        add(db, sd1, users[n], EMAIL[n], "teacher", {"humeur_init": v, "relations": 3}, utc(date.fromisoformat(dd), hm))
    weekly = [("Sam Lee", "2026-12-18", "15:10", 3, 2, True, "agit"), ("Jordan Kim", "2026-12-18", "17:02", 4, 3, True, "calm"),
              ("Casey Brown", "2026-12-17", "19:45", 3, 3, False, "var"),
              ("Sam Lee", "2027-01-08", "16:20", 4, 3, True, "calm"), ("Jordan Kim", "2027-01-08", "14:55", 3, 3, True, "var"),
              ("Alex Rivera", "2027-01-10", "21:03", 4, 4, True, "calm"),
              ("Sam Lee", "2027-01-12", "17:20", 4, 4, True, "calm"), ("Casey Brown", "2027-01-13", "18:40", 5, 3, False, "agit")]
    for n, dd, hm, hu, co, dv, am in weekly:
        a = {"humeur": hu, "concentration": co, "devoirs": dv, "ambiance": am}
        if n == "Sam Lee" and dd == "2027-01-12":
            a["commentaire"] = "Très bonne participation au débat sur la lecture ; il a aidé un camarade."
        add(db, sd2, users[n], EMAIL[n], "teacher", a, utc(date.fromisoformat(dd), hm))

    # ---- student self-assessment (daily), linked to "Humeur générale"
    sa = Campaign(name={"fr": "Auto-évaluation 2e trimestre", "lt": "Antrojo trimestro įsivertinimas", "en": ""},
                  start_date=date(2026, 12, 14), status="running", created_at=datetime(2026, 12, 1),
                  final_thanks={"fr": "Merci Alex !", "lt": "Ačiū, Alexai!", "en": ""})
    db.add(sa)
    ss = stage(sa, 1, {"fr": "Mon auto-évaluation", "lt": "Mano įsivertinimas", "en": ""}, date(2027, 1, 31), "daily",
               ["alex.l@school.example"])
    db.flush()
    sq = q(ss, "je_me_sens", "scale", "Comment je me sens aujourd'hui", 1, True, indicator_id=h1.id, roles=["student"],
           min_label={"fr": "Pas bien", "lt": "", "en": ""}, max_label={"fr": "Très bien", "lt": "", "en": ""}, **scale)
    db.add_all([sq, q(ss, "ma_concentration", "scale", "Ma concentration en classe", 2, True, roles=["student"], **scale),
                q(ss, "mes_devoirs", "yesno", "J'ai fait mes devoirs", 3, True, roles=["student"])])
    db.flush()
    dev.indicator_id = dev.id          # mockup 102: the student's "J'ai fait mes devoirs" on the same chart
    db.flush()
    db.scalar(select(Question).where(Question.key == "mes_devoirs")).indicator_id = dev.id
    db.commit()
    ssd = C.stage_dates(ss)
    d = date(2026, 12, 14)
    while d < date(2027, 1, 14):
        if d.weekday() < 5 and not (date(2026, 12, 21) <= d <= date(2027, 1, 1)) and d != date(2027, 1, 6):
            add(db, ssd, users["Alex"], "alex.l@school.example", "student",
                {"je_me_sens": rnd.choice([3, 4, 4, 5]), "ma_concentration": rnd.choice([3, 4]), "mes_devoirs": True},
                utc(d, "18:20"))
        d += timedelta(days=1)

    # ---- other statuses (list page)
    def simple(name, start, status, ends, resp):
        cc = Campaign(name={"fr": name, "lt": "", "en": ""}, start_date=start, status=status,
                      created_at=datetime(2026, 9, 1), final_thanks={"fr": "Merci !", "lt": "", "en": ""})
        db.add(cc)
        sts = [stage(cc, i + 1, {"fr": f"Étape {i + 1}", "lt": "", "en": ""}, e, "once", resp) for i, e in enumerate(ends)]
        db.flush()
        for st in sts:
            db.add(q(st, f"k{st.id}", "scale", "Humeur générale", 1, True, **scale))
        db.commit()
        return cc, sts
    six = [EMAIL[n] for n in TEACHERS] + ["avery.chen@school.example"]
    simple("Bilan de fin d'année", date(2027, 6, 1), "scheduled", [date(2027, 6, 10), date(2027, 6, 20)], six)
    simple("Suivi 3e trimestre", date(2027, 4, 6), "draft", [date(2027, 5, 9), date(2027, 6, 13)],
           [EMAIL[n] for n in TEACHERS[:4]])
    ess, (es1,) = simple("Essai rentrée", date(2026, 9, 7), "running", [date(2026, 9, 20)],
                         [EMAIL["Sam Lee"], EMAIL["Jordan Kim"], EMAIL["Casey Brown"], EMAIL["Robin Taylor"]])
    esd = C.stage_dates(es1)
    for i, n in enumerate(["Sam Lee", "Jordan Kim", "Casey Brown", "Robin Taylor"]):
        add(db, esd, users[n], EMAIL[n], "teacher", {f"k{es1.id}": 3 + i % 2}, utc(date(2026, 9, 10 + i), "16:00"))
    ess.status = "finished"
    db.commit()
    seed6(db, users, c, s2)
    if admins:      # sheet 33 (mockups 162–173): Taylor is an added administrator, "Aussi parent"
        from app import admins as A
        A.add_admin(db, PARENT, ADMIN, st_, also_parent_flag=True)
        db.commit()
    db.close()
    app.state.sessionmaker.kw["bind"].dispose()
    print("seeded", dbp)


PARENT, PARENT_NAME = "taylor.l@gmail.com", "Taylor Morgan"


def seed6(db, users, c2, s2) -> None:
    """Round-6 sample (docs/round6/src/serve6.py): a parent in the weekly stage, holiday series LT/FR, absences,
    a cancelled campaign, the parent granted reader access to "Suivi 2e trimestre"."""
    from app import holidays as H
    taylor = person(db, PARENT_NAME, PARENT, role="parent", last=datetime(2027, 1, 13, 19, 30))
    db.scalar(select(Account).where(Account.email == PARENT)).domain_exempt = True
    s2.respondents.append(StageRespondent(email=PARENT, added_at=datetime(2026, 12, 10, 9)))
    s2.instruction = {"fr": "Chaque semaine, notez en quelques clics l'humeur d'Alex et si les devoirs ont été faits. "
                            "Enseignants : pendant vos cours, à remplir de préférence le vendredi après votre dernier "
                            "cours avec lui. Parents : à la maison, sur l'ensemble de la semaine.\n\nUne seule réponse "
                            "par semaine ; vous pouvez la modifier jusqu'à dimanche soir. Pendant les vacances, remplir "
                            "est facultatif.", "lt": s2.instruction.get("lt", ""), "en": ""}
    db.commit()
    sd2 = C.stage_dates(s2)
    for dd, hu, dv, sl, rem in (("2026-12-18", 4, True, "bien", "Content de son contrôle de maths."),
                                ("2026-12-27", 5, True, "bien", "Vacances : très détendu, beaucoup de lecture."),
                                ("2027-01-08", 3, False, "moyen", "Fatigué après la rentrée, devoirs de lituanien oubliés.")):
        add(db, sd2, taylor, PARENT, "parent", {"humeur": hu, "devoirs": dv, "sommeil": sl, "commentaire": rem},
            utc(date.fromisoformat(dd), "20:15"))
    db.add(CampaignReader(campaign_id=c2.id, email=PARENT, granted_at=datetime(2026, 12, 15, 9, 40)))
    # holiday series (sample dates — the admin enters the real ones, assumption 50)
    lt, _ = H.create_series(db, "Vacances Lituanie 2026–2027")
    fr, _ = H.create_series(db, "Vacances France 2026–2027")
    for ser, rows in ((lt, [("Vacances d'automne", "Rudens atostogos", "Autumn holidays", date(2026, 10, 26), date(2026, 10, 30)),
                            ("Vacances de Noël", "Žiemos (Kalėdų) atostogos", "Christmas holidays", date(2026, 12, 21), date(2027, 1, 2)),
                            ("Vacances d'hiver", "Žiemos atostogos", "Winter holidays", date(2027, 2, 15), date(2027, 2, 19)),
                            ("Vacances de Pâques", "Pavasario (Velykų) atostogos", "Easter holidays", date(2027, 3, 29), date(2027, 4, 2)),
                            ("Vacances d'été", "Vasaros atostogos", "Summer holidays", date(2027, 6, 21), date(2027, 8, 31))]),
                      (fr, [("Vacances de la Toussaint", "Visų šventųjų atostogos", "All Saints' holidays", date(2026, 10, 17), date(2026, 11, 1)),
                            ("Vacances de Noël", "Kalėdų atostogos", "Christmas holidays", date(2026, 12, 19), date(2027, 1, 3)),
                            ("Vacances d'hiver", "Žiemos atostogos", "Winter holidays", date(2027, 2, 13), date(2027, 2, 28)),
                            ("Vacances de printemps", "Pavasario atostogos", "Spring holidays", date(2027, 4, 10), date(2027, 4, 25)),
                            ("Vacances d'été", "Vasaros atostogos", "Summer holidays", date(2027, 7, 3), date(2027, 8, 31))])):
        for fr_, lt_, en_, a, b in rows:
            H.add_period(db, ser, {"name": {"fr": fr_, "lt": lt_, "en": en_}, "start": a, "end": b})
    # a cancelled campaign (mockups 109, 112)
    cc = Campaign(name={"fr": "Atelier lecture", "lt": "", "en": ""}, start_date=date(2026, 12, 7), status="running",
                  created_at=datetime(2026, 11, 2), final_thanks={"fr": "Merci !", "lt": "", "en": ""})
    db.add(cc)
    cs = stage(cc, 1, {"fr": "Lecture suivie", "lt": "", "en": ""}, date(2027, 1, 24), "weekly",
               [EMAIL["Sam Lee"], EMAIL["Robin Taylor"]])
    db.flush()
    db.add(q(cs, f"k{cs.id}", "scale", "Plaisir de lire", 1, True, min=1, max=5))
    db.flush()
    for camp in db.scalars(select(Campaign)).all():
        camp.public_holidays = "lt"
        camp.holiday_series_id = lt.id
    C.cancel_campaign(db, cc, {}, True, utc(date(2027, 1, 11), "10:00").replace(tzinfo=None))
    # absences (mockups 151, 155)
    H.add_absence(db, {"start": date(2027, 1, 11), "end": date(2027, 1, 15), "category": "maladie"}, PARENT, "parent",
                  now=datetime(2027, 1, 11, 5, 42))
    H.add_absence(db, {"start": date(2027, 2, 4), "end": date(2027, 2, 5), "category": "famille"}, PARENT, "parent",
                  now=datetime(2027, 1, 13, 17, 35))
    H.add_absence(db, {"start": date(2026, 12, 16), "end": date(2026, 12, 16), "category": "autre"}, ADMIN, "admin",
                  now=datetime(2026, 12, 17, 6, 5))
    db.commit()


def serve(base: Path, port: int) -> None:
    import uvicorn
    import baltcore_auth.google as g
    from fastapi.responses import RedirectResponse
    today = date.fromisoformat(os.environ.get("DEV_TODAY", "2027-01-14"))
    st_ = settings_for(base)
    app = create_app(st_)
    app.state.clock = lambda: P.at_local(today, __import__("datetime").time(12, 0), st_.tz)
    state = {"email": ADMIN}

    async def fake_claims(request, oauth):
        e = state["email"]
        c = {"iss": "https://accounts.google.com", "sub": "sub-" + e, "email": e, "email_verified": True,
             "name": e.split("@")[0]}
        if not e.endswith("@gmail.com"):
            c["hd"] = e.split("@")[1]
        return c
    g.fetch_claims = fake_claims

    @app.get("/__dev/login")
    def dev_login(email: str = ADMIN):
        state["email"] = email
        return RedirectResponse("/auth/callback?code=x&state=x", status_code=303)
    app.router.routes.insert(0, app.router.routes.pop())
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    base = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/r5dev")
    if "--serve" in sys.argv:
        serve(base, int(sys.argv[sys.argv.index("--serve") + 1]))
    else:
        seed(base, admins="--admins" in sys.argv)
