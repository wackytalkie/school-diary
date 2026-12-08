"""Round 6 core (R6.1–R6.7): parent role, any-domain invites, question roles, per-role forms and charts,
campaign cancel, public holidays, holiday series, absences, off-day engine, privacy, migration of a round-5 DB."""
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from baltcore_auth import Account

from app import periods as P
from app import campaigns as C
from app import charts as V
from app import fill as F
from app import holidays as H
from app import invites5, qstore
from app import scheduler as S
from app.anonymity import READER_VIEW, ADMIN_VIEW, author_view, respondent_label
from app.db import Absence, Campaign, Entry, HolidaySeries, Question, SentMail, StageRespondent, User
from app.offdays import calendar_for, OffCalendar
from app.questions import validate_answers
from app.roles import (PARENT, get_role, read_campaign_ids, role_change_impact,
                       role_domain_error, set_role)
from tests.conftest import ADMIN, csrf
from tests.helpers5 import account, campaign, entry, opts
from tests.reader_grants import grant_reader
from tests.helpers5 import copy_all_questions
from tests.helpers5 import link_questions

TZ = ZoneInfo("Europe/Vilnius")
PAR = "taylor.l@gmail.com"
SCHEMA5 = Path(__file__).parent / "fixtures" / "round5_schema.sql"


@pytest.fixture
def tr(app):
    return app.state.translations.translator("fr")


def series(db, name="Vacances Lituanie 2026–2027", periods=(("Vacances de Noël", date(2026, 12, 21), date(2027, 1, 2)),)):
    s, _ = H.create_series(db, name)
    for n, a, b in periods:
        H.add_period(db, s, {"name": {"fr": n, "lt": n + " LT", "en": ""}, "start": a, "end": b})
    db.commit()
    return s


@pytest.fixture
def w(db, settings):
    """Weekly stage answered by teachers + a parent (mixed roles), daily student stage, Christmas holidays."""
    account(db, "sam@school.demo.edu", "Sam Lee")
    account(db, "jordan@school.demo.edu", "Jordan Kim")
    account(db, PAR, "Taylor Morgan", role="parent")
    account(db, "kid@school.demo.edu", "Alex Martin", role="student")
    account(db, "morgan@school.demo.edu", "Morgan", role="reader")
    ser = series(db)
    c, (s1,) = campaign(db, "Suivi", date(2026, 12, 7), [
        {"name": "Hebdo", "end": date(2027, 1, 31), "per": "weekly",
         "resp": ["sam@school.demo.edu", "jordan@school.demo.edu", PAR],
         "questions": [{"key": "hum"}, {"key": "conc"}, {"key": "dev", "type": "yesno"},
                       {"key": "som", "type": "choice", "options": opts("bien", "mal")},
                       {"key": "amb", "type": "choice", "options": opts("calme", "agite")}]}])
    q = {x.key: x for x in db.scalars(select(Question)).all()}
    q["hum"].roles = ["teacher", "parent"]
    q["conc"].roles = ["teacher"]
    q["dev"].roles = ["teacher", "parent"]
    q["som"].roles = ["parent"]
    q["amb"].roles = ["teacher", "parent"]
    c.holiday_series_id = ser.id
    k, (sk,) = campaign(db, "Auto", date(2026, 12, 7), [
        {"name": "Moi", "end": date(2027, 1, 31), "per": "daily", "resp": ["kid@school.demo.edu"],
         "questions": [{"key": "feel"}]}])
    q2 = db.scalar(select(Question).where(Question.key == "feel"))
    q2.roles = ["student"]
    k.holiday_series_id = ser.id
    db.commit()
    # Round 10 (owner 2026-12-06): links exist only within one project — "Auto" can't be linked any more.
    assert link_questions(db, q2, q["hum"]) == "other_project"
    grant_reader(db, c, "morgan@school.demo.edu", settings)
    db.commit()
    return {"c": c, "s1": s1, "k": k, "sk": sk, "q": q, "ser": ser}


def uid(db, email):
    return db.scalar(select(User.id).where(User.email == email))


# ---- R6.1 role parent, any-domain invites ----------------------------------------------------------------------

def test_parent_and_reader_invites_any_domain(app, db, settings):
    auth = app.state.auth
    res = invites5.import_invites(auth, db, f"{PAR}; Taylor L.", "fr", "parent")
    assert [a.email for a in res.sent + res.mail_failed] == [PAR]
    acc = db.scalar(select(Account).where(Account.email == PAR))
    assert acc.domain_exempt is False       # project domains, not auth exemptions, govern R7b membership
    res = invites5.import_invites(auth, db, "x@gmail.com; X", "fr", "teacher")
    assert [a.email for a in res.sent + res.mail_failed] == ["x@gmail.com"]
    assert not res.rejected
    res = invites5.import_invites(auth, db, "r@outlook.com; R", "lt", "reader")
    assert db.scalar(select(Account).where(Account.email == "r@outlook.com")).domain_exempt is False
    assert invites5.import_kwargs("parent")["mail_template"] == "auth/mail/invite_parent"
    assert "allow_any_domain" not in invites5.import_kwargs("student")
    assert role_domain_error(PAR, "teacher", settings) == "error.domain_role"
    assert role_domain_error(PAR, "parent", settings) is None
    assert role_domain_error("a@school.demo.edu", "student", settings) is None


def test_parent_invitation_mail(app):
    from baltcore_auth import mail as pmail
    kw = invites5.invite_mail_kwargs("parent")
    msg = pmail.build(app.state.auth.config, "invite", PAR, "Taylor L.", "fr", link="https://x/l",
                      ttl=timedelta(days=7), template=kw["mail_template"], subject_key=kw["mail_subject_key"])
    text = msg.get_body(("plain",)).get_content()
    assert msg["Subject"].startswith("Invitation au journal de suivi")
    assert "parent" in text and "https://x/l" in text


def test_roles_access_parent(db, w, settings):
    c, s1 = w["c"], w["s1"]
    assert get_role(db, PAR, settings) == PARENT
    assert read_campaign_ids(db, PAR) == set()                       # no reader tabs before a grant
    grant_reader(db, c, PAR, settings)                              # read access accepts parents
    db.commit()
    assert read_campaign_ids(db, PAR) == {c.id}                     # granted campaign only, not w["k"]
    e_p = entry(db, PAR, s1, "2026-W50", {"hum": 4}, created=datetime(2026, 12, 9, 19))
    e_p.author_role = PARENT
    db.commit()
    t = lambda k, **kw: {"role.parent_row": "{name} · Parent"}.get(k, k).format(**kw)
    av = author_view(db, e_p, PARENT, READER_VIEW, t, "fr")
    assert (av.name, av.kind, av.email) == ("Taylor Morgan · Parent", "parent", None)
    assert author_view(db, e_p, PARENT, ADMIN_VIEW, t, "fr").email == PAR
    assert respondent_label(db, "Taylor Morgan", PAR, PARENT, "admin", t, "fr") == (
        "Taylor Morgan · Parent", "parent")


def test_role_change_parent_reader_keeps_grants(db, w, settings):
    grant_reader(db, w["c"], PAR, settings)
    db.commit()
    imp = role_change_impact(db, PAR, "reader", settings)
    assert [s.id for s in imp["stages"]] == [w["s1"].id] and imp["campaigns"] == []
    imp = role_change_impact(db, PAR, "teacher", settings)            # parent → teacher: places + grants lost
    assert [s.id for s in imp["stages"]] == [w["s1"].id] and [x.id for x in imp["campaigns"]] == [w["c"].id]
    set_role(db, PAR, "reader", settings)
    db.commit()
    assert w["c"].id in read_campaign_ids(db, PAR)
    assert db.get(StageRespondent, (w["s1"].id, PAR)) is None


# ---- R6.2 question roles -------------------------------------------------------------------------------------

def test_form_questions_per_role_and_validation(db, w):
    sid = w["s1"].id
    keys = lambda role: [q["id"] for q in F.form_questions(db, sid, role=role)]  # noqa: E731
    assert keys("teacher") == ["hum", "conc", "dev", "amb"]
    assert keys("parent") == ["hum", "dev", "som", "amb"]
    assert keys(None) == ["hum", "conc", "dev", "som", "amb"]
    qs = F.form_questions(db, sid, role="teacher")
    _a, errors = validate_answers(qs, {"hum": ["3"], "som": ["bien"]}, today=date(2027, 1, 13))
    assert errors == {"som": "invalid"}                                # teachers never answer parents-only
    sd = C.stage_dates(w["s1"])
    with pytest.raises(F.FillError) as exc:
        F.create_entry(db, sd, uid(db, "sam@school.demo.edu"), "sam@school.demo.edu", "teacher", {"som": "bien"},
                       datetime(2027, 1, 13, 10), TZ, qs)
    assert exc.value.code == "invalid"
    pq = F.form_questions(db, sid, role="parent")
    e = F.create_entry(db, sd, uid(db, PAR), PAR, "parent", {"hum": 4, "som": "bien"}, datetime(2027, 1, 13, 19),
                       TZ, pq)
    assert e.author_role == "parent" and e.period_key == "2027-W02"


def test_question_form_roles(db, w):
    def f(**kw):
        d = {"label_fr": ["X"], "min": ["1"], "max": ["5"]}
        d.update({k: v if isinstance(v, list) else [v] for k, v in kw.items()})
        return d
    _v, _o, err, data = qstore.parse_question_form(f(roles=["parent", "teacher"]), "scale", None, set())
    assert err == {} and data["roles"] == ["teacher", "parent"]
    assert qstore.parse_question_form(f(roles_shown="1"), "scale", None, set())[2] == {"roles": "error.no_roles"}
    assert qstore.parse_question_form(f(roles=["boss"]), "scale", None, set())[2] == {"roles": "error.invalid"}
    assert "roles" not in qstore.parse_question_form(f(), "scale", None, set())[3]       # untouched without marker
    st = w["s1"]
    q = C.create_question(db, st, "yesno", {"key": "newq", "required": False, "labels": {"fr": "N"}})
    assert q.roles == ["teacher", "parent"]                           # default = stage respondent roles
    probs = C.schedule_problems(db, w["k"], date(2026, 12, 1))
    assert all(p["code"] != "no_questions_role" for p in probs)
    # a role without its own question is reported
    for x in db.scalars(select(Question).where(Question.stage_id == st.id)).all():
        x.roles = ["teacher"]
    w["c"].status = "draft"
    db.flush()
    codes = {(p["code"], p.get("role")) for p in C.schedule_problems(db, w["c"], date(2026, 12, 1))}
    assert ("no_questions_role", "parent") in codes
    copied = copy_all_questions(db, st, w["sk"])
    assert copied and all(q.roles == ["teacher"] for q in qstore.ordered(db, w["sk"].id) if q.key.endswith("_2"))


# ---- R6.6 public holidays, series, absences, off days ----------------------------------------------------------

def test_public_holidays_rules():
    assert H.easter(2026) == date(2026, 4, 5) and H.easter(2027) == date(2027, 3, 28) and H.easter(2024) == date(2024, 3, 31)
    lt = dict(H.lt_holidays(2027))
    assert len(lt) == 16 and date(2027, 5, 2) in lt and date(2027, 6, 6) in lt and date(2027, 3, 29) in lt
    assert lt[date(2027, 2, 16)]["fr"] == "Rétablissement de l'État lituanien"
    fr = dict(H.fr_holidays(2027))
    assert len(fr) == 11 and date(2027, 5, 6) in fr and date(2027, 5, 17) in fr and date(2027, 3, 29) in fr
    assert date(2027, 3, 28) not in fr                                 # Easter Sunday not listed (national list)
    assert set(H.public_holidays("fr", date(2026, 12, 20), date(2027, 1, 5))) == {date(2026, 12, 25), date(2027, 1, 1)}
    assert H.school_year(date(2027, 1, 14)) == (date(2026, 9, 1), date(2027, 8, 31))
    assert H.school_year(date(2026, 9, 1)) == (date(2026, 9, 1), date(2027, 8, 31))


def test_holiday_series_crud(db, w):
    ser = w["ser"]
    assert H.default_series(db).id == ser.id
    assert H.create_series(db, "")[1] == {"name": "error.required"}
    assert H.delete_series(db, ser) == "error.series_used"
    s2, _ = H.create_series(db, "Vacances France 2026–2027")
    vals, errs, data = H.validate_period_form({"name_fr": [""], "start": ["2027-02-20"], "end": ["2027-02-13"]})
    assert errs == {"name_fr": "error.required", "end": "error.end_before_start"}
    vals, errs, data = H.validate_period_form({"name_fr": ["Hiver"], "start": ["2027-02-13"], "end": ["2027-02-28"]})
    p = H.add_period(db, s2, data)
    assert H.vacation_on(s2, date(2027, 2, 20)).id == p.id
    H.update_period(db, p, {**data, "end": date(2027, 2, 21)})
    assert H.vacation_on(s2, date(2027, 2, 25)) is None
    assert H.rename_series(db, s2, "  France   2027 ") == {} and s2.name == "France 2027"
    H.delete_period(db, p)
    assert H.delete_series(db, s2) is None
    db.commit()
    assert db.get(HolidaySeries, s2.id) is None
    lst = H.public_holiday_list(db, "lt", date(2027, 1, 14), "fr")
    noel = next(r for r in lst["rows"] if r["date"] == date(2026, 12, 25))
    assert noel["vacation"] == "Vacances de Noël" and lst["campaigns"] >= 2
    assert any(r["weekend"] for r in lst["rows"])
    assert H.school_days(date(2026, 12, 21), date(2027, 1, 2), H.public_holidays("lt", date(2026, 12, 1), date(2027, 1, 31))) == 7


def test_campaign_form_holiday_fields(db, w):
    today = date(2026, 11, 30)
    base = {"name_fr": ["Nouvelle"], "start_date": ["2027-02-01"]}
    v, errors, data = C.validate_campaign_form(base, None, today, db)
    assert errors == {} and data["public_holidays"] == "lt" and data["holiday_series_id"] == w["ser"].id
    v, errors, data = C.validate_campaign_form({**base, "public_holidays": ["fr"], "holiday_series": [""]}, None,
                                               today, db)
    assert errors == {} and data["public_holidays"] == "fr" and data["holiday_series_id"] is None
    v, errors, _ = C.validate_campaign_form({**base, "public_holidays": ["de"], "holiday_series": ["999"]}, None,
                                            today, db)
    assert errors == {"public_holidays": "error.invalid", "holiday_series": "error.invalid"}
    c = C.create_campaign(db, data)
    assert c.public_holidays == "fr" and c.holiday_series_id is None


def test_absences(db):
    today = date(2027, 1, 14)
    v, errs, data = H.validate_absence_form({"start": ["2026-12-30"], "end": ["2027-01-02"], "category": ["maladie"]},
                                            "parent", today)
    assert errs == {"start": "error.absence_too_old"}
    v, errs, data = H.validate_absence_form({"start": ["2026-12-31"], "end": ["2027-01-15"], "category": ["maladie"]},
                                            "parent", today)
    assert errs == {}
    a = H.add_absence(db, data, PAR, "parent")
    v, errs, data2 = H.validate_absence_form({"start": ["2026-09-01"], "end": ["2026-09-02"], "category": ["famille"]},
                                             "admin", today)
    assert errs == {}
    b = H.add_absence(db, data2, ADMIN, "admin")
    v, errs, _ = H.validate_absence_form({"start": ["2027-01-20"], "end": ["2027-01-19"], "category": ["x"]},
                                         "parent", today)
    assert errs == {"end": "error.end_before_start", "category": "error.invalid"}
    assert [x.id for x in H.list_absences(db)] == [a.id, b.id]
    assert H.can_delete_absence(b, "parent") and H.can_delete_absence(a, "admin")
    assert not H.can_delete_absence(a, "teacher")
    H.delete_absence(db, b)
    db.commit()
    assert db.get(Absence, b.id) is None


def test_off_day_engine_precedence():
    from app.db import HolidayPeriod
    vac = HolidayPeriod(name={"fr": "Vacances de Noël"}, start=date(2026, 12, 21), end=date(2027, 1, 2))
    absn = Absence(start=date(2027, 1, 11), end=date(2027, 1, 15), category="maladie", created_by=PAR,
                   created_by_role="parent")
    absn2 = Absence(start=date(2026, 12, 28), end=date(2026, 12, 29), category="autre", created_by=PAR,
                    created_by_role="parent")
    cal = OffCalendar(public=H.public_holidays("lt", date(2026, 1, 1), date(2027, 12, 31)), vacations=[vac],
                      absences=[absn, absn2])
    t = lambda k, **kw: {"off.ferie_named": "Férié — {name}", "off.absent": "Élève absent",  # noqa: E731
                         "off.absent_cat": "Élève absent — {category}", "abs.cat.maladie": "Maladie"}.get(k, k).format(**kw)
    # single public holiday inside the vacation → Férié (assumption 46)
    assert cal.period_kind(date(2026, 12, 24), date(2026, 12, 24)) == "ferie"
    assert cal.period_title(date(2026, 12, 24), date(2026, 12, 24), t, "fr", False) == "Férié — Réveillon de Noël"
    # holiday week (incl. weekend for a school-days stage) → Vacances; holiday + absence → Vacances (82)
    assert cal.period_kind(date(2026, 12, 21), date(2026, 12, 27)) == "vac"
    assert cal.period_kind(date(2026, 12, 28), date(2027, 1, 3)) == "vac"
    # absence week → Absent; category only when allowed
    assert cal.period_kind(date(2027, 1, 11), date(2027, 1, 17)) == "absent"
    assert cal.period_title(date(2027, 1, 11), date(2027, 1, 17), t, "fr", True) == "Élève absent — Maladie"
    assert cal.period_title(date(2027, 1, 11), date(2027, 1, 17), t, "fr", False) == "Élève absent"
    # weekly stage NOT school-days: the weekend of the absence week is a normal day → not optional
    assert cal.period_kind(date(2027, 1, 11), date(2027, 1, 17), school_days_only=False) is None
    # a normal week with one public holiday is not optional (only fully-off periods are, 46/81)
    assert cal.period_kind(date(2027, 2, 15), date(2027, 2, 21)) is None
    assert cal.period_kind(date(2027, 2, 16), date(2027, 2, 16)) == "ferie"
    assert cal.period_kind(date(2027, 1, 12), date(2027, 1, 13)) == "absent"
    bands = cal.bands(date(2026, 12, 1), date(2027, 1, 31), t, "fr", False)
    assert [b["kind"] for b in bands] == ["vac", "absent", "absent"]                # Christmas Eve inside vacation


# ---- off periods in fill, scheduler, charts, timeline ----------------------------------------------------------

def test_fill_grid_and_totals_exclude_holidays(db, w, settings, tr):
    sd = C.stage_dates(w["s1"])
    entry(db, "sam@school.demo.edu", w["s1"], "2026-W52", {"hum": 4}, created=datetime(2026, 12, 23, 10))
    entry(db, "sam@school.demo.edu", w["s1"], "2026-W50", {"hum": 4}, created=datetime(2026, 12, 9, 10))
    g = F.fill_grid(db, sd, date(2027, 1, 14), TZ, "admin", tr, "fr", settings)
    per = {p["key"]: p for p in g["periods"]}
    assert per["2026-W52"]["off"] == "vac" and per["2026-W53"]["off"] == "vac" and per["2026-W51"]["off"] is None
    assert per["2026-W52"]["off_title"] == "Vacances de Noël"
    sam = next(r for r in g["rows"] if r["name"] == "Sam Lee")
    states = [c["state"] for c in sam["cells"]][:6]
    assert states == ["filled", "missed", "filled", "vac", "missed", "upcoming"]   # R12: W02 due Fri 15.01
    assert (sam["done"], sam["due"], sam["opt"]) == (1, 3, 1)       # W49 W50 W51 W01 due; W52 optional
    taylor = next(r for r in g["rows"] if r["role"] == PARENT)
    assert taylor["name"] == "Taylor Morgan · Parent"
    assert F.respondent_totals(db, sd, uid(db, "sam@school.demo.edu"), date(2027, 1, 14), TZ, with_optional=True) == (1, 3, 1)
    # Round 12: during the break the week of 14.12 is still in its catch-up (school days only), so
    # it leads the home card; the current holiday week is listed as optional
    ps = F.period_state(db, sd, uid(db, "jordan@school.demo.edu"), date(2026, 12, 22), TZ)
    assert ps.state == F.DUE and ps.week_state.state == "overdue" and ps.optional is None
    holiday = ps.weekly_states[-1]
    assert holiday.state == "off" and holiday.off == "vac"
    assert F.off_title(db, F.PeriodState(ps.stage, ps.dates, F.DUE, optional=holiday.off,
                       period=P.Period("2026-W52", holiday.monday, holiday.sunday)),
                       tr, "fr", False) == "Vacances de Noël"


def test_student_week_strip_absence(db, w):
    H.add_absence(db, {"start": date(2027, 1, 12), "end": date(2027, 1, 13), "category": "maladie"}, PAR, "parent")
    db.commit()
    entry(db, "kid@school.demo.edu", w["sk"], "2027-01-11", {"feel": 4}, created=datetime(2027, 1, 11, 17))
    h = F.home(db, "kid@school.demo.edu", uid(db, "kid@school.demo.edu"), "student", date(2027, 1, 13), TZ)
    assert [d["state"] for d in h["week"]] == ["done", "abs", "abs-today", "up", "up"]


def test_scheduler_skips_optional_periods_and_cancel_mail(app, db, w, settings):
    sent = []
    env = S.SchedEnv(settings.with_(smtp_user="u", smtp_password="p", mail_from="d@example.org",
                                    base_url="https://diary.example.org"),
                     app.state.translations, lambda _s, m: sent.append(m), lambda: "A")
    for e_ in ("sam@school.demo.edu", "jordan@school.demo.edu", PAR, "kid@school.demo.edu"):
        account(db, e_, lang={"jordan@school.demo.edu": "lt", PAR: "en"}.get(e_, "fr"))
    # Friday 25.12 16:00 (holiday week): no reminder; Monday 28.12 08:00: no missed mail for W52
    res = S.run_due(db, datetime(2026, 12, 25, 14, 0), env)
    assert not [r for r in res if r["kind"] == "reminder" and r["markers"][0][2] == w["s1"].id]
    res = S.run_due(db, datetime(2026, 12, 28, 6, 0), env)
    assert not [r for r in res if r["kind"] == "missed" and r["markers"][0][2] == w["s1"].id]
    # an ordinary week does send them
    res = S.run_due(db, datetime(2027, 1, 8, 14, 0), env)
    assert {r["email"] for r in res if r["kind"] == "reminder" and r["markers"][0][2] == w["s1"].id} == {
        "sam@school.demo.edu", "jordan@school.demo.edu", PAR}
    # absence days: the student's daily stage gets no reminder
    H.add_absence(db, {"start": date(2027, 1, 11), "end": date(2027, 1, 11), "category": "maladie"}, ADMIN, "admin")
    db.commit()
    res = S.run_due(db, datetime(2027, 1, 11, 14, 0), env)
    assert not [r for r in res if r["email"] == "kid@school.demo.edu" and r["kind"] == "reminder"]
    # cancel: one mail per respondent (tone + message), nothing else afterwards, filling stops
    errs = C.cancel_campaign(db, w["c"], {"message_fr": ["Nouveau questionnaire après les vacances."]}, True,
                             datetime(2027, 1, 12, 9))
    db.commit()
    assert errs == {} and w["c"].status == "cancelled"
    sent.clear()
    res = S.run_due(db, datetime(2027, 1, 12, 9, 1), env)
    cancels = sorted(r["email"] for r in res if r["kind"] == "cancel")
    assert cancels == sorted(["sam@school.demo.edu", "jordan@school.demo.edu", PAR])
    by = {m["To"]: m for m in sent}
    assert by["sam@school.demo.edu"]["Subject"] == "Suivi — projet annulé"
    text = by["sam@school.demo.edu"].get_body(("plain",)).get_content()
    assert "Nouveau questionnaire après les vacances." in text and "Annulé le" not in text
    assert by[PAR]["Subject"] == "Suivi — project cancelled"
    assert by["jordan@school.demo.edu"]["Subject"] == "Suivi LT — projektas atšauktas"
    assert not [r for r in S.run_due(db, datetime(2027, 1, 12, 9, 2), env) if r["kind"] == "cancel"]   # once only
    res = S.run_due(db, datetime(2027, 1, 15, 14, 0), env)
    assert not [r for r in res if r["markers"][0][1] == w["c"].id]
    with pytest.raises(F.FillError):
        F.check_can_create(db, C.stage_dates(w["s1"]), uid(db, "sam@school.demo.edu"), "sam@school.demo.edu", "teacher",
                           date(2027, 1, 14))
    h = F.home(db, "sam@school.demo.edu", uid(db, "sam@school.demo.edu"), "teacher", date(2027, 1, 14), TZ)
    assert all(ps.stage.campaign_id != w["c"].id for ps in h["active"]) and not h["past"]


def test_cancel_rules_and_views(db, w, settings, tr):
    c = w["c"]
    assert C.cancel_campaign(db, c, {}, False, datetime(2027, 1, 12, 9)) == {"ack": "error.ack_required"}
    d, _ = campaign(db, "Brouillon", date(2027, 3, 1), [{"end": date(2027, 3, 31), "per": "once", "resp": []}],
                    status="draft")
    assert C.cancel_campaign(db, d, {}, True, datetime(2027, 1, 12, 9)) == {"form": "error.not_cancellable"}
    entry(db, "sam@school.demo.edu", w["s1"], "2027-W01", {"hum": 3}, created=datetime(2027, 1, 6, 9))
    assert C.cancel_campaign(db, c, {}, True, datetime(2027, 1, 11, 10)) == {}
    db.commit()
    assert c.cancel_message is None and C.cancelled_on(c, TZ) == date(2027, 1, 11)
    assert C.delete_stage(db, w["s1"], date(2027, 1, 14)) == "error.cancelled"
    assert C.validate_campaign_form({"name_fr": ["X"]}, c, date(2027, 1, 14), db)[1]["form"] == "error.cancelled"
    rows = C.stage_rows(db, c, date(2027, 1, 14))
    assert rows[0]["state"] == "cancelled"
    g = F.fill_grid(db, C.stage_dates(w["s1"]), date(2027, 1, 14), TZ, "admin", tr, "fr", settings)
    sam = next(r for r in g["rows"] if r["name"] == "Sam Lee")
    st = {p["key"]: c_["state"] for p, c_ in zip(g["periods"], sam["cells"])}
    assert st["2027-W01"] == "filled" and st["2027-W02"] == "cancel" and st["2027-W03"] == "cancel"
    tl = V.campaign_timeline(db, c, date(2027, 1, 14), TZ, "admin", tr, "fr")
    assert tl["cancel"]["label"] == "Annulée le 11.01.2027" and tl["today_x"] is None
    assert tl["stages"][0]["state"] == "cancelled"
    assert any(b["kind"] == "vac" for b in tl["holidays"])
    summ = next(x for x in C.campaign_summaries(db, date(2027, 1, 14), "fr") if x["id"] == c.id)
    assert summ["status"] == "cancelled" and summ["role_counts"] == {"teacher": 2, "parent": 1, "student": 0}


def _self_in_project(db, w):
    """The student's daily self-assessment as a questionnaire of the SAME project, linked to "hum"
    (Round 10: the per-project equivalent of the Round-5 cross-campaign self series)."""
    from app.db import Stage
    c = w["c"]
    own = Stage(campaign_id=c.id, position=2, name={"fr": "Moi", "lt": "", "en": ""},
                start_date=date(2026, 12, 7), end_date=date(2027, 1, 31), periodicity="daily",
                school_days_only=True, reminders_on=True, late_days=3, max_reminders=2,
                instruction={"fr": "", "lt": "", "en": ""}, thanks={"fr": "", "lt": "", "en": ""})
    db.add(own)
    db.flush()
    own.respondents.append(StageRespondent(stage_id=own.id, email="kid@school.demo.edu",
                                           added_at=datetime(2026, 1, 1)))
    feel = Question(key="feel_here", type="scale", required=False, position=1, hidden=False,
                    labels={"fr": "feel", "lt": "", "en": ""}, min=1, max=5, stage_id=own.id, roles=["student"])
    db.add(feel)
    db.flush()
    assert link_questions(db, feel, w["q"]["hum"]) is None
    db.commit()
    return own


def test_charts_series_per_role(db, w, settings, tr):
    s1 = w["s1"]
    # Round 10: the self-assessment is a questionnaire of this project; the charts are drawn for the weekly
    # questionnaire (questionnaire filter), so the student's answers come as the linked self series.
    sk = _self_in_project(db, w)
    for who, v, dv in (("sam@school.demo.edu", 3, True), ("jordan@school.demo.edu", 4, False)):
        entry(db, who, s1, "2027-W01", {"hum": v, "dev": dv, "amb": "calme"}, created=datetime(2027, 1, 6, 10))
    e = entry(db, PAR, s1, "2027-W01", {"hum": 5, "dev": True, "som": "bien", "amb": "agite"},
              created=datetime(2027, 1, 6, 19))
    e.author_role = PARENT
    for d_, v in ((4, 2), (5, 3)):
        entry(db, "kid@school.demo.edu", sk, f"2027-01-0{d_}", {"feel_here": v}, created=datetime(2027, 1, d_, 17))
    # an answer in the separate (unlinkable) student campaign never reaches this project's charts
    entry(db, "kid@school.demo.edu", w["sk"], "2027-01-06", {"feel": 5}, created=datetime(2027, 1, 6, 17))
    db.commit()
    one = {s1.id}
    ch = {x["title"]: x for x in V.indicator_charts(db, w["c"], date(2027, 1, 14), TZ, tr, "fr", viewer_role="admin",
                                                     stage_ids=one)}
    hum = ch["hum"]
    pt = next(p for p in hum["c"]["pts"] if p["n"])
    assert (pt["mean"], pt["n"]) == ("3,5", 2)                          # teachers only
    assert [p["mean"] for p in hum["c"]["s3"]["pts"]] == ["5"]           # parents
    assert [p["mean"] for p in hum["c"]["s2"]["pts"]] == ["2,5"]         # student (own questionnaire, linked)
    assert hum["roles"] == ["teacher", "parent", "student"]
    assert [l["cls"] for l in hum["legend"]] == ["line", "line3", "line2"]
    assert hum["thead"][3] == "Parents (moy.)" and hum["meta"][0] == "Même question : Enseignants + Parents"
    assert hum["meta"][1] == "Même indicateur : « Suivi » (élève)"            # mockup 100: now this project
    assert [l["label"] for l in hum["legend"]][2] == "Élève (auto-évaluation)" and hum["thead"][5] == "Élève (moy.)"
    assert any(r[0].endswith("(vacances)") for r in hum["rows"])
    assert ch["dev"]["kind"] == "gbar" and [b["cls"] for b in ch["dev"]["c"]["gbars"]] == ["r-t", "r-p"]
    assert ch["dev"]["rows"][4][1:] == ["50 % (1/2)", "100 % (1/1)"]
    som = ch["som"]
    assert som["main_role"] == "parent" and som["meta"][0] == "Parents uniquement"
    assert "amb — Parents" in ch and ch["amb"]["main_role"] == "teacher"
    # role filter (Appliquer) and holiday bands
    only_t = {x["title"]: x for x in V.indicator_charts(db, w["c"], date(2027, 1, 14), TZ, tr, "fr",
                                                         viewer_role="admin", roles={"teacher"}, stage_ids=one)}
    assert "s3" not in only_t["hum"]["c"] and only_t["hum"]["c"]["s2"] is None
    assert only_t["dev"]["kind"] == "bar"
    hol = hum["c"]["holidays"]
    assert hol and hol[0]["label"] == "Vacances de Noël" and hol[0]["kind"] == "vac"
    assert [sl["off"] for sl in hum["c"]["slots"] if sl["key"] in ("2026-W52", "2026-W53")] == ["vac", "vac"]
    # reader: never sees self-assessment answers of a project they weren't granted. Round 10: the Round-5
    # case "granted separately" can't occur (no cross-project link); the student's questionnaire in the same
    # project is visible with the project access (viewer_series_roles), and granting the other campaign adds
    # nothing to this project's charts.
    def reader_hum():
        return {x["title"]: x for x in V.indicator_charts(db, w["c"], date(2027, 1, 14), TZ, tr, "fr",
                                                          viewer_role="reader", viewer_email="morgan@school.demo.edu",
                                                          stage_ids=one)}["hum"]
    before = reader_hum()
    assert before["c"]["s3"]["pts"] and [p["mean"] for p in before["c"]["s2"]["pts"]] == ["2,5"]
    grant_reader(db, w["k"], "morgan@school.demo.edu", settings)
    db.commit()
    assert [p["mean"] for p in reader_hum()["c"]["s2"]["pts"]] == ["2,5"]


def test_timeline_reader_absence_category_hidden(db, w, tr):
    H.add_absence(db, {"start": date(2027, 1, 11), "end": date(2027, 1, 15), "category": "maladie"}, PAR, "parent")
    db.commit()
    rd = V.campaign_timeline(db, w["c"], date(2027, 1, 14), TZ, "reader", tr, "fr")
    ab = [b for b in rd["holidays"] if b["kind"] == "absent"]
    assert ab and ab[0]["label"] == "Élève absent" and "Maladie" not in repr(rd)
    ad = V.campaign_timeline(db, w["c"], date(2027, 1, 14), TZ, "admin", tr, "fr")
    assert [b["label"] for b in ad["holidays"] if b["kind"] == "absent"] == ["Élève absent — Maladie"]
    par = V.campaign_timeline(db, w["c"], date(2027, 1, 14), TZ, "parent", tr, "fr")
    assert "Maladie" in repr(par)
    jordan = next(r for r in ad["rows"] if r["name"] == "Jordan Kim")
    assert any(c["state"] == "absent" for c in jordan["cells"])


# ---- R6.7 privacy -----------------------------------------------------------------------------------------------

def test_student_label_never_on_public_pages(client, teacher):
    for path in ("/", "/privacy", "/auth/forgot"):
        r = client.get(path)
        assert "Alex" not in r.text, path
    r = client.get("/admin")          # → login redirect
    assert r.status_code == 303
    assert "Alex Martin, 4ème" in teacher.get("/entries").text


# ---- migration of a round-5 database --------------------------------------------------------------------------

def test_migration_from_round5_schema(tmp_path, settings):
    from app.main import create_app
    path = tmp_path / "r5.db"
    con = sqlite3.connect(path)
    con.executescript(SCHEMA5.read_text())
    acc = "INSERT INTO auth_accounts (email, name, lang, status, blocked, session_version, created_at) VALUES " \
          "(?, ?, 'fr', 'active', 0, 0, '2026-09-01 08:00:00')"
    for e_ in ("t@school.demo.edu", "kid@school.demo.edu"):
        con.execute(acc, (e_, e_))
    con.execute("INSERT INTO roles (email, role, updated_at) VALUES ('kid@school.demo.edu', 'student', '2026-11-30')")
    con.execute("INSERT INTO campaigns (id, name, start_date, status, final_thanks, is_legacy, created_at) VALUES "
                "(7, '{\"fr\": \"Auto\"}', '2026-12-01', 'running', '{}', 0, '2026-11-30')")
    con.execute("INSERT INTO stages (id, campaign_id, position, name, end_date, periodicity, school_days_only, "
                "reminders_on, instruction, thanks, created_at) VALUES (9, 7, 1, '{\"fr\": \"Moi\"}', '2027-01-31', "
                "'daily', 1, 1, '{}', '{}', '2026-11-30')")
    con.execute("INSERT INTO stage_respondents (stage_id, email, added_at) VALUES (9, 'kid@school.demo.edu', '2026-11-30')")
    con.execute("INSERT INTO questions (key, type, required, position, hidden, labels, created_at, stage_id) VALUES "
                "('feel', 'scale', 1, 1, 0, '{\"fr\": \"Feel\"}', '2026-11-30', 9)")
    con.execute("INSERT INTO questions (key, type, required, position, hidden, labels, created_at) VALUES "
                "('legacy', 'scale', 1, 1, 0, '{\"fr\": \"L\"}', '2026-09-01')")
    con.commit()
    con.close()
    for _ in range(2):                                                # idempotent
        a = create_app(settings.with_(database_path=str(path)))
        db = a.state.sessionmaker()
        try:
            c = db.get(Campaign, 7)
            assert c.public_holidays == "lt" and c.holiday_series_id is None and c.cancelled_at is None
            q = db.scalar(select(Question).where(Question.key == "feel"))
            assert q.roles == ["student"]
            legacy_qs = [x for x in db.scalars(select(Question)).all() if x.key != "feel"]
            assert legacy_qs and all(x.roles == ["teacher"] for x in legacy_qs)
            assert db.scalar(select(Account).where(Account.email == "t@school.demo.edu")).domain_exempt is False
            assert db.scalars(select(HolidaySeries)).all() == []
            assert db.scalars(select(Absence)).all() == []
        finally:
            db.close()
            a.state.sessionmaker.kw["bind"].dispose()
