"""R5.1/R5.2/R5.6 campaigns and stages: dates, states, transitions, editing rules, readers, indicators."""
from datetime import date

from sqlalchemy import select

from app import campaigns as C
from app.db import Campaign, Question
from app.roles import set_role
from tests.helpers5 import account, campaign, entry


_N = [0]


def _mk(db, status="draft", start=date(2026, 11, 23)):
    for e in ("t1@school.demo.edu", "t2@school.demo.edu"):
        account(db, e)
    _N[0] += 1
    n = "" if _N[0] == 1 else f"_{_N[0]}"
    return campaign(db, "Suivi 2e trimestre", start, [
        {"name": "Observation initiale", "end": date(2026, 12, 13), "per": "once", "resp": ["t1@school.demo.edu", "t2@school.demo.edu"],
         "questions": [{"key": "mood1" + n}]},
        {"name": "Suivi hebdomadaire", "end": date(2027, 1, 31), "per": "weekly", "resp": ["t1@school.demo.edu"],
         "questions": [{"key": "mood2" + n}]},
        {"name": "Bilan", "end": date(2027, 2, 7), "per": "once", "resp": ["t1@school.demo.edu", "t2@school.demo.edu"],
         "questions": [{"key": "mood3" + n}]},
    ], status=status)


def test_schedule_dates_and_states(db):
    c, (s1, s2, s3) = _mk(db, "running")
    sch = C.schedule(c)
    assert [(x.start, x.end) for x in sch] == [(date(2026, 11, 23), date(2026, 12, 13)),
                                               (date(2026, 12, 14), date(2027, 1, 31)),
                                               (date(2027, 2, 1), date(2027, 2, 7))]
    today = date(2027, 1, 14)
    assert [x.state(today) for x in sch] == ["done", "current", "upcoming"]
    assert C.current_stage(c, today).stage.id == s2.id
    assert C.campaign_end(c) == date(2027, 2, 7)
    assert C.stage_title(s2, "fr") == "2. Suivi hebdomadaire"
    assert C.stage_title(s2, "lt") == "2. Suivi hebdomadaire"      # empty LT falls back to FR
    assert len(C.stage_periods(sch[1])) == 7


def test_status_transitions(db):
    c, _ = _mk(db, "scheduled", start=date(2026, 11, 23))
    assert C.refresh_statuses(db, date(2026, 11, 22)) == []
    assert c.status == "scheduled"
    assert [(o, n) for _c, o, n in C.refresh_statuses(db, date(2026, 11, 23))] == [("scheduled", "running")]
    assert C.refresh_statuses(db, date(2027, 2, 7)) == []
    assert [(o, n) for _c, o, n in C.refresh_statuses(db, date(2027, 2, 8))] == [("running", "finished")]
    # drafts never move; scheduled past the end goes straight to finished (catch-up)
    d, _ = _mk(db, "draft")
    C.refresh_statuses(db, date(2027, 3, 1))
    assert d.status == "draft"
    legacy = C.legacy_stage(db).campaign
    assert legacy.status == "running"                 # open-ended: never finished


def test_planifier(db):
    c, (s1, s2, s3) = _mk(db, "draft", start=date(2026, 12, 1))
    c.final_thanks = {}
    s3.respondents.clear()
    db.flush()
    codes = {(p["code"], p["stage_id"]) for p in C.schedule_problems(db, c, date(2026, 11, 30))}
    assert codes == {("no_final_thanks", None), ("no_respondents", s3.id)}
    assert C.schedule_campaign(db, c, date(2026, 11, 30)) != [] and c.status == "draft"
    c.final_thanks = {"fr": "Merci"}
    C.set_respondents(db, s3, ["t1@school.demo.edu"])
    assert C.schedule_campaign(db, c, date(2026, 11, 30)) == []
    assert c.status == "scheduled"
    assert C.schedule_problems(db, c, date(2026, 11, 30)) == [{"code": "not_draft", "stage_id": None}]
    # start today → running at once; start in the past → refused
    d, _ = _mk(db, "draft", start=date(2026, 11, 30))
    assert C.schedule_campaign(db, d, date(2026, 11, 30)) == [] and d.status == "running"
    e, _ = _mk(db, "draft", start=date(2026, 11, 29))
    assert {"code": "past_start", "stage_id": None} in C.schedule_problems(db, e, date(2026, 11, 30))


def test_campaign_form(db):
    today = date(2026, 11, 30)
    v, errors, data = C.validate_campaign_form({"name_fr": [""], "start_date": ["2026-12-01"]}, None, today)
    assert errors == {"name_fr": "error.required"}
    v, errors, data = C.validate_campaign_form({"name_fr": ["Bilan"], "start_date": ["x"]}, None, today)
    assert errors == {"start_date": "error.invalid"}
    v, errors, data = C.validate_campaign_form({"name_fr": ["Bilan"], "start_date": ["2026-11-29"]}, None, today)
    assert errors == {"start_date": "error.past"}
    v, errors, data = C.validate_campaign_form({"name_fr": ["Bilan"], "name_lt": ["Bilanas"],
                                                "start_date": ["2027-06-01"]}, None, today)
    assert errors == {}
    c = C.create_campaign(db, data)
    assert c.status == "draft" and c.name == {"fr": "Bilan", "lt": "Bilanas", "en": ""}
    # editing a running campaign keeps its start
    r, _ = _mk(db, "running")
    v, errors, data = C.validate_campaign_form({"name_fr": ["Nouveau"], "start_date": ["2027-05-01"]}, r, today)
    assert errors == {} and data["start_date"] == date(2026, 11, 23)
    # start after the first stage's end is refused for a draft
    d, _ = _mk(db, "draft", start=date(2026, 12, 1))
    v, errors, data = C.validate_campaign_form({"name_fr": ["X"], "start_date": ["2026-12-20"]}, d, today)
    assert errors == {"start_date": "error.after_first_end"}


def test_stage_form_rules(db, settings):
    c, (s1, s2, s3) = _mk(db, "running")
    today = date(2027, 1, 14)
    base = {"name_fr": ["Suivi"], "end_date": ["2027-01-31"], "periodicity": ["daily"], "respondents": ["t1@school.demo.edu"]}
    # current stage: periodicity/start frozen, end must be ≥ today; questionnaires may overlap
    v, errors, data = C.validate_stage_form(db, base, c, C.stage_dates(s2), today, settings)
    assert errors == {} and data["periodicity"] == "weekly"
    v, errors, _ = C.validate_stage_form(db, {**base, "end_date": ["2027-01-10"]}, c, C.stage_dates(s2), today, settings)
    assert errors == {"end_date": "error.end_past"}
    v, errors, _ = C.validate_stage_form(db, {**base, "end_date": ["2027-02-07"]}, c, C.stage_dates(s2), today, settings)
    assert errors == {}
    # upcoming stage: end before start; no respondents; unknown respondent
    v, errors, _ = C.validate_stage_form(db, {**base, "end_date": ["2027-01-30"], "respondents": []}, c,
                                         C.stage_dates(s3), today, settings)
    assert errors == {"end_date": "error.end_before_start", "respondents": "error.no_respondents"}
    v, errors, _ = C.validate_stage_form(db, {**base, "end_date": ["2027-02-10"], "respondents": ["x@y.z"]}, c,
                                         C.stage_dates(s3), today, settings)
    assert errors == {"respondents": "error.invalid"}
    v, errors, data = C.validate_stage_form(db, {**base, "end_date": ["2027-02-10"]}, c, C.stage_dates(s3), today,
                                            settings)
    assert errors == {} and data["periodicity"] == "daily"
    # finished stage: end frozen
    v, errors, data = C.validate_stage_form(db, {**base, "end_date": ["2026-12-31"]}, c, C.stage_dates(s1), today,
                                            settings)
    assert errors == {} and data["end_date"] == date(2026, 12, 13)
    # readers are not eligible respondents
    set_role(db, "t2@school.demo.edu", "reader", settings)
    db.commit()
    db.expire_all()
    assert "t2@school.demo.edu" not in {r.email for r in s3.respondents}       # role change removed the place
    v, errors, _ = C.validate_stage_form(db, {**base, "end_date": ["2027-02-10"], "respondents": ["t2@school.demo.edu"]}, c,
                                         C.stage_dates(s3), today, settings)
    assert errors == {"respondents": "error.invalid"}


def test_new_stage_and_apply(db, settings):
    c, stages = _mk(db, "draft")
    v = C.new_stage_values(c)
    assert v["start"] == date(2027, 2, 8) and v["end_date"] == "2027-02-14"
    form = {"name_fr": ["Suite"], "end_date": ["2027-02-21"], "periodicity": ["daily"], "school_days_only": ["1"],
            "reminders_on": ["1"], "respondents": ["t1@school.demo.edu", "T2@school.demo.edu"], "instruction_fr": ["Ligne 1\nLigne 2"]}
    values, errors, data = C.validate_stage_form(db, form, c, None, date(2026, 11, 30), settings)
    assert errors == {}
    st = C.create_stage(db, c, data)
    db.commit()
    assert st.position == 4 and {r.email for r in st.respondents} == {"t1@school.demo.edu", "t2@school.demo.edu"}
    assert C.stage_dates(st).start == date(2027, 2, 8)
    assert C.stage_values(C.stage_dates(st))["instruction_fr"] == "Ligne 1\nLigne 2"


def test_move_and_delete_stage(db):
    c, (s1, s2, s3) = _mk(db, "running")
    today = date(2027, 1, 14)
    assert C.move_stage(db, s3, "up", today) is False             # s2 is current
    assert C.delete_stage(db, s2, today) == "error.stage_started"
    # round 7: arrow ordering was removed
    d, (d1, d2, d3) = _mk(db, "draft", start=date(2026, 12, 1))
    assert C.move_stage(db, d3, "up", date(2026, 11, 30)) is False
    rows = C.stage_rows(db, d, date(2026, 11, 30))
    assert all(not row["can_up"] and not row["can_down"] for row in rows)
    # delete: entries block it
    account(db, "t1@school.demo.edu")
    entry(db, "t1@school.demo.edu", d2, "2027-W01", {"mood2": 3})
    assert C.delete_stage(db, d2, date(2026, 11, 30)) == "error.stage_has_entries"
    assert C.delete_stage(db, d3, date(2026, 11, 30)) is None
    db.commit()
    assert [s.position for s in C.ordered_stages(d)] == [1, 2]
    assert db.scalar(select(Question).where(Question.key == "mood3")) is None


def test_readers_grant_revoke(db, settings):
    c, _ = _mk(db, "running")
    account(db, "r@school.demo.edu", role="reader")
    assert C.grant_reader(db, c, "t1@school.demo.edu", settings) == "error.invalid"      # not a reader
    assert C.grant_reader(db, c, "R@school.demo.edu", settings) is None
    assert C.grant_reader(db, c, "r@school.demo.edu", settings) == "error.duplicate"
    assert [r.email for r in C.readers(db, c)] == ["r@school.demo.edu"]
    # becoming a teacher removes the grants
    set_role(db, "r@school.demo.edu", "teacher", settings)
    assert C.readers(db, c) == []
    account(db, "r2@school.demo.edu", role="reader")
    C.grant_reader(db, c, "r2@school.demo.edu", settings)
    assert C.revoke_reader(db, c, "r2@school.demo.edu") is True and C.revoke_reader(db, c, "r2@school.demo.edu") is False


def test_indicator_links(db):
    account(db, "t1@school.demo.edu")
    account(db, "kid@school.demo.edu", role="student")
    c, (s1, s2) = campaign(db, "A", date(2026, 12, 1), [
        {"end": date(2026, 12, 13), "per": "once", "resp": ["t1@school.demo.edu"],
         "questions": [{"key": "a1"}, {"key": "a2"}, {"key": "yn", "type": "yesno"},
                       {"key": "wide", "min": 1, "max": 10}]},
        {"end": date(2026, 12, 31), "per": "weekly", "resp": ["t1@school.demo.edu"], "questions": [{"key": "b1"}]}])
    k, (ks,) = campaign(db, "Auto", date(2026, 12, 1), [
        {"end": date(2026, 12, 31), "per": "daily", "resp": ["kid@school.demo.edu"], "questions": [{"key": "k1"}]}])
    q = {x.key: x for x in db.scalars(select(Question)).all()}
    assert C.incompatibility(q["a1"], q["a2"], db) == "same_stage"
    assert C.incompatibility(q["a1"], q["yn"], db) == "type"
    assert C.incompatibility(q["a1"], q["wide"], db) == "scale"
    assert C.link_indicator(db, q["b1"], q["a1"]) is None
    assert q["a1"].indicator_id == q["a1"].id and q["b1"].indicator_id == q["a1"].id
    # a2 cannot join: the series already has a1 from the same stage
    assert C.link_indicator(db, q["a2"], q["b1"]) == "same_stage"
    assert C.link_indicator(db, q["k1"], q["b1"]) is None                   # across campaigns (student)
    assert {x.key for x in C.indicator_members(db, q["k1"])} == {"a1", "b1", "k1"}
    groups = C.indicator_candidates(db, q["b1"], "fr")
    assert groups[0]["campaign"].id == c.id                                  # own campaign first
    items = {i["question"].key: i for g in groups for i in g["items"]}
    assert items["a1"]["linked"] and items["k1"]["student"] and items["a2"]["compatible"]
    items_a2 = {i["question"].key: i for g in C.indicator_candidates(db, q["a2"], "fr") for i in g["items"]}
    assert items_a2["b1"]["reason"] == "same_stage" and "a1" not in items_a2
    assert items["yn"]["reason_code"] == "other_type" and not items["yn"]["compatible"]
    a1_items = {i["question"].key for g in C.indicator_candidates(db, q["a1"], "fr") for i in g["items"]}
    assert "wide" not in a1_items and "b1" in a1_items                       # assumption 32: same scale only
    C.unlink_indicator(db, q["b1"])
    C.unlink_indicator(db, q["k1"])
    assert q["a1"].indicator_id is None                                       # series of one dissolved
    text_q = Question(key="txt", type="text", labels={"fr": "T"}, stage_id=s2.id, position=9)
    db.add(text_q)
    db.flush()
    assert C.incompatibility(text_q, q["a1"], db) == "not_chartable"


def test_campaign_summaries(db):
    c, (s1, s2, s3) = _mk(db, "running")
    entry(db, "t1@school.demo.edu", s2, "2027-W01", {"mood2": 4})
    rows = {r["name"]: r for r in C.campaign_summaries(db, date(2027, 1, 14), "fr")}
    r = rows["Suivi 2e trimestre"]
    assert r["status"] == "running" and r["n_stages"] == 3 and r["n_respondents"] == 2
    assert r["current_title"] == "2. Suivi hebdomadaire"
    # W51, W52, W53 missed, W01 filled; W02 open and not filled → 1 / 4
    assert r["rate"] == (1, 4)
    legacy = rows["Journal de suivi"]
    assert legacy["open_ended"] and legacy["rate"] is None and legacy["entries"] == 0


def test_delete_stage_fresh_session_unloaded_respondents(app, db):
    """Regression: deleting a freshly loaded stage (respondents collection not loaded) used to fail with
    "Failed to add object to the flush context"."""
    from app.db import Stage, StageRespondent
    d, (d1, d2, d3) = _mk(db, "draft", start=date(2026, 12, 1))
    sid, cid = d3.id, d.id
    fresh = app.state.sessionmaker()
    try:
        st = fresh.get(Stage, sid)
        assert C.delete_stage(fresh, st, date(2026, 11, 30)) is None
        fresh.commit()
        assert fresh.get(Stage, sid) is None
        assert fresh.scalar(select(StageRespondent).where(StageRespondent.stage_id == sid)) is None
        assert [s.position for s in C.ordered_stages(fresh.get(Campaign, cid))] == [1, 2]
    finally:
        fresh.close()
