"""R5.4 filling: period states, one answer per period, edit window, weekly school days, home cards, fill grid
(numbers of mockup screen 28)."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app import campaigns as C
from app import fill as F
from app.db import Entry, User
from app.roles import set_prefs
from tests.helpers5 import account, campaign, entry

TZ = ZoneInfo("Europe/Vilnius")
T = ["sam@school.demo.edu", "jordan@school.demo.edu", "casey@school.demo.edu", "alex@school.demo.edu", "robin@school.demo.edu"]
NAMES = ["Sam Lee", "Jordan Kim", "Casey Brown", "Alex Rivera", "Robin Taylor"]


def utc(y, m, d, h=12, mi=0):
    return datetime(y, m, d, h, mi)


@pytest.fixture
def camp(db):
    for e, n in zip(T, NAMES):
        account(db, e, n)
    c, stages = campaign(db, "Suivi 2e trimestre", date(2026, 11, 23), [
        {"name": "Observation initiale", "end": date(2026, 12, 13), "per": "once", "resp": T,
         "questions": [{"key": "hum1"}]},
        {"name": "Suivi hebdomadaire", "end": date(2027, 1, 31), "per": "weekly", "resp": T[:4],
         "questions": [{"key": "hum2"}, {"key": "obs", "type": "date"},
                       {"key": "mat", "type": "subject"}]},
        {"name": "Bilan", "end": date(2027, 2, 7), "per": "once", "resp": T, "questions": [{"key": "hum3"}]},
    ])
    return c, stages


def uid(db, email):
    return db.scalar(select(User.id).where(User.email == email))


def test_fill_grid_matches_mockup(db, camp, settings):
    c, (s1, s2, s3) = camp
    w = {"W51": "2026-W51", "W01": "2027-W01", "W02": "2027-W02"}
    fills = [("sam", "W51", utc(2026, 12, 18, 13, 10)), ("jordan", "W51", utc(2026, 12, 18, 15, 2)),
             ("casey", "W51", utc(2026, 12, 17, 17, 45)), ("sam", "W01", utc(2027, 1, 8, 14, 20)),
             ("jordan", "W01", utc(2027, 1, 8, 12, 55)), ("alex", "W01", utc(2027, 1, 10, 19, 3)),
             ("sam", "W02", utc(2027, 1, 12, 15, 20)), ("casey", "W02", utc(2027, 1, 13, 16, 40))]
    for who, k, at in fills:
        entry(db, f"{who}@school.demo.edu", s2, w[k], {"hum2": 4}, created=at)
    t = lambda k, **kw: k
    g = F.fill_grid(db, C.stage_dates(s2), date(2027, 1, 14), TZ, "admin", t, "fr", settings)
    assert [p["key"] for p in g["periods"]] == ["2026-W51", "2026-W52", "2026-W53", "2027-W01", "2027-W02",
                                                "2027-W03", "2027-W04"]
    # Round 12: the current week is due on Friday 15.01 (due day): on Thursday only filled rows count
    assert [(p["done"], p["n"]) for p in g["periods"]][:5] == [(3, 4), (0, 4), (0, 4), (3, 4), (2, 2)]
    assert [p["current"] for p in g["periods"]] == [False, False, False, False, True, False, False]
    rows = {r["name"]: r for r in g["rows"]}
    assert (rows["Sam Lee"]["done"], rows["Sam Lee"]["due"]) == (3, 5)
    assert (rows["Jordan Kim"]["done"], rows["Jordan Kim"]["due"]) == (2, 4)
    assert (rows["Casey Brown"]["done"], rows["Casey Brown"]["due"]) == (2, 5)
    assert (rows["Alex Rivera"]["done"], rows["Alex Rivera"]["due"]) == (1, 4)
    assert (g["done"], g["due"]) == (8, 18)
    jordan = [c["state"] for c in rows["Jordan Kim"]["cells"]]
    assert jordan == ["filled", "missed", "missed", "filled", "upcoming", "upcoming", "upcoming"]
    assert rows["Sam Lee"]["cells"][0]["when"].strftime("%d.%m.%Y %H:%M") == "18.12.2026 15:10"
    assert F.stage_fill_totals(db, C.stage_dates(s2), date(2027, 1, 14)) == (8, 18)


def test_create_rules_once_per_period_and_edit_window(db, camp):
    c, (s1, s2, s3) = camp
    sd = C.stage_dates(s2)
    sam = uid(db, "sam@school.demo.edu")
    qs = F.form_questions(db, s2.id)
    now = utc(2027, 1, 13, 10)                                     # Wednesday
    e = F.create_entry(db, sd, sam, "sam@school.demo.edu", "teacher", {"hum2": 4, "obs": "2027-01-12"}, now, TZ, qs)
    assert e.period_key == "2027-W02" and e.observed_on == date(2027, 1, 12) and e.anonymous is False
    with pytest.raises(F.FillError) as exc:
        F.create_entry(db, sd, sam, "sam@school.demo.edu", "teacher", {"hum2": 2}, now, TZ, qs)
    assert exc.value.code == "already_filled" and exc.value.entry_id == e.id
    # Round 12: a week summary is editable until the end of its catch-up — due Friday 15.01
    # + 3 school days = Wednesday 20.01 23:59, not after
    assert F.can_edit(db, e, sam, "sam@school.demo.edu", "teacher", date(2027, 1, 20)) is True
    assert F.can_edit(db, e, sam, "sam@school.demo.edu", "teacher", date(2027, 1, 21)) is False
    assert F.edit_until(e) == date(2027, 1, 20)
    # others cannot edit; reader / admin never
    assert F.can_edit(db, e, uid(db, "jordan@school.demo.edu"), "jordan@school.demo.edu", "teacher", date(2027, 1, 14)) is False
    F.update_entry(db, e, {"hum2": 5, "obs": "2027-01-13"}, utc(2027, 1, 14), TZ, qs)
    # Round 12: a weekly answer's period is fixed by its key; editing the date answer does not move it
    assert e.answers["hum2"] == 5 and e.observed_on == date(2027, 1, 12)
    # the unique index backs the rule at the DB level
    db.add(Entry(user_id=sam, answers={}, stage_id=s2.id, period_key="2027-W02"))
    with pytest.raises(Exception):
        db.commit()
    db.rollback()


def test_not_respondent_not_running_closed(db, camp):
    c, (s1, s2, s3) = camp
    robin = uid(db, "robin@school.demo.edu")
    with pytest.raises(F.FillError) as exc:                         # Robin does not answer stage 2
        F.check_can_create(db, C.stage_dates(s2), robin, "robin@school.demo.edu", "teacher", date(2027, 1, 14))
    assert exc.value.code == "not_respondent"
    with pytest.raises(F.FillError) as exc:                         # stage 3 not started
        F.check_can_create(db, C.stage_dates(s3), robin, "robin@school.demo.edu", "teacher", date(2027, 1, 14))
    assert exc.value.code == "not_running"
    # weekly + school days: Saturday and Sunday still accept answers (assumption 5, owner change)
    assert F.check_can_create(db, C.stage_dates(s2), uid(db, "sam@school.demo.edu"), "sam@school.demo.edu", "teacher",
                              date(2027, 1, 17)).key == "2027-W02"
    with pytest.raises(F.FillError):                                 # readers never fill
        F.check_can_create(db, C.stage_dates(s2), None, "sam@school.demo.edu", "reader", date(2027, 1, 14))
    c.status = "draft"
    db.flush()
    with pytest.raises(F.FillError) as exc:
        F.check_can_create(db, C.stage_dates(s2), None, "sam@school.demo.edu", "teacher", date(2027, 1, 14))
    assert exc.value.code == "not_running"


def test_period_states_for_home(db, camp):
    c, (s1, s2, s3) = camp
    jordan, sam = uid(db, "jordan@school.demo.edu"), uid(db, "sam@school.demo.edu")
    entry(db, "sam@school.demo.edu", s2, "2027-W02", {"hum2": 4}, created=utc(2027, 1, 12, 15, 20))
    entry(db, "jordan@school.demo.edu", s1, "once", {"hum1": 3}, created=utc(2026, 12, 5, 7, 40))
    today = date(2027, 1, 14)
    ps = F.period_state(db, C.stage_dates(s2), jordan, today, TZ)
    # Round 12: due Friday 15.01, accepted until Wednesday 20.01 (3 school days of catch-up)
    assert ps.state == "due" and ps.period.key == "2027-W02" and ps.deadline == date(2027, 1, 20)
    assert ps.week_state.state == "upcoming" and ps.edit_until == date(2027, 1, 20)
    ps = F.period_state(db, C.stage_dates(s2), sam, today, TZ)
    assert ps.state == "filled" and ps.next_start == date(2027, 1, 18) and ps.edit_until == date(2027, 1, 20)
    ps = F.period_state(db, C.stage_dates(s2), jordan, date(2027, 1, 16), TZ)      # Saturday: catch-up
    assert ps.state == "due" and ps.week_state.state == "overdue" and ps.deadline == date(2027, 1, 20)
    assert F.period_state(db, C.stage_dates(s3), jordan, today, TZ).state == "upcoming"
    assert F.period_state(db, C.stage_dates(s1), jordan, today, TZ).state == "closed"
    home = F.home(db, "jordan@school.demo.edu", jordan, "teacher", today, TZ)
    assert [ps.stage.id for ps in home["active"]][0] == s2.id
    assert home["active"][0].state == "due"
    past = home["past"][0]
    assert past["stage"].id == s1.id and (past["filled"], past["total"]) == (1, 1)
    assert past["first_saved"].strftime("%d.%m.%Y") == "05.12.2026"
    legacy_ids = [ps.stage.id for ps in home["active"] if ps.state == "free"]
    assert legacy_ids == []                                  # jordan is not a respondent of the legacy journal here


def test_legacy_free_stage_and_home(db, camp, app):
    legacy = C.legacy_stage(db)
    C.set_respondents(db, legacy, ["jordan@school.demo.edu"])
    db.commit()
    jordan = uid(db, "jordan@school.demo.edu")
    sd = C.stage_dates(legacy)
    qs = F.form_questions(db, legacy.id)
    e1 = F.create_entry(db, sd, jordan, "jordan@school.demo.edu", "teacher", {"mood": 2, "incident": True},
                        utc(2027, 1, 8, 8), TZ, qs)
    e2 = F.create_entry(db, sd, jordan, "jordan@school.demo.edu", "teacher", {"mood": 3, "incident": False},
                        utc(2027, 1, 8, 9), TZ, qs)
    assert e1.period_key == e2.period_key == "free"
    assert F.can_edit(db, e1, jordan, "jordan@school.demo.edu", "teacher", date(2030, 1, 1)) is True
    home = F.home(db, "jordan@school.demo.edu", jordan, "teacher", date(2027, 1, 14), TZ)
    free = [ps for ps in home["active"] if ps.state == "free"][0]
    assert free.entries_count == 2 and free.last_entry_day == date(2027, 1, 8)
    g = F.fill_grid(db, sd, date(2027, 1, 14), TZ, "admin", lambda k, **kw: k, "fr", app.state.settings)
    assert g["free"] is True and g["rows"][0]["done"] == 2
    week = [p["key"] for p in g["periods"]].index("2027-W01")
    assert g["rows"][0]["cells"][week] == {"state": "count", "count": 2}


def test_daily_student_week_strip_and_defaults(db, settings):
    account(db, "kid@school.demo.edu", "Alex Martin", role="student")
    c, (st,) = campaign(db, "Auto-évaluation", date(2027, 1, 4), [
        {"name": "Mon auto-évaluation", "end": date(2027, 1, 31), "per": "daily", "resp": ["kid@school.demo.edu"],
         "questions": [{"key": "feel"}]}])
    kid = uid(db, "kid@school.demo.edu")
    for d in (11, 12, 13):
        entry(db, "kid@school.demo.edu", st, f"2027-01-{d}", {"feel": 4}, created=utc(2027, 1, d, 17))
    home = F.home(db, "kid@school.demo.edu", kid, "student", date(2027, 1, 14), TZ)
    assert [x["state"] for x in home["week"]] == ["done", "done", "done", "today", "up"]
    assert home["active"][0].state == "due" and home["active"][0].deadline == date(2027, 1, 14)
    e = F.create_entry(db, C.stage_dates(st), kid, "kid@school.demo.edu", "student", {"feel": 5},
                       utc(2027, 1, 14, 17), TZ, F.form_questions(db, st.id))
    assert e.period_key == "2027-01-14"
    assert "anonymous" not in F.new_form_values(db, st.id, "kid@school.demo.edu", "student", date(2027, 1, 14))


def test_new_form_values_prefill_and_no_entry_anonymity(db, camp):
    from app import lists
    c, (s1, s2, s3) = camp
    maths, french = lists.items(db, "subject")[:2]
    set_prefs(db, "sam@school.demo.edu", maths.id, True)
    db.commit()
    v = F.new_form_values(db, s2.id, "sam@school.demo.edu", "teacher", date(2027, 1, 14))
    assert v == {"obs": "2027-01-14"}   # the old default subject is no longer used
    qs = F.form_questions(db, s2.id)
    e = F.create_entry(db, C.stage_dates(s2), uid(db, "sam@school.demo.edu"), "sam@school.demo.edu", "teacher",
                       {"hum2": 3, "mat": french.id}, utc(2027, 1, 14), TZ, qs)
    assert e.anonymous is False and e.subject_id is None               # legacy columns no longer written
