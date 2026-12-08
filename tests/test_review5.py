"""Round-5 review fixes: profile-only anonymity, reader leak checks, chart range guard, scheduler isolation,
stored observation date on edit, role change impact, self-assessment grants, HEAD /healthz."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app import campaigns as C
from app import charts as V
from app import entryviews as EV
from app import fill as F
from app import lists, mailer, qstore
from app import scheduler as S
from app.anonymity import opaque_key
from app.auth import CurrentUser
from app.db import Entry, NotifyRecipient, Question, SentMail, StageRespondent, User
from app.export import build_csv
from app.questions import validate_answers
from app.roles import role_change_impact, set_prefs, set_role
from tests.conftest import ADMIN
from tests.helpers5 import account, campaign, entry
from tests.reader_grants import grant_reader
from tests.helpers5 import link_questions

TZ = ZoneInfo("Europe/Vilnius")
TODAY = date(2027, 1, 14)


@pytest.fixture
def tr(app):
    return app.state.translations.translator("fr")


@pytest.fixture
def w(db, settings):
    for e, n in (("anna@school.demo.edu", "Anna Zed"), ("zoe@school.demo.edu", "Zoé Alpha"), ("sam@school.demo.edu", "Sam Lee")):
        account(db, e, n)
    account(db, "kid@school.demo.edu", "Alex Martin", role="student")
    account(db, "morgan@school.demo.edu", "Morgan", role="reader")
    maths = lists.items(db, "subject")[0]
    c, (s1,) = campaign(db, "Suivi", date(2026, 12, 14), [
        {"name": "Hebdo", "end": date(2027, 1, 31), "per": "weekly",
         "resp": ["anna@school.demo.edu", "zoe@school.demo.edu", "sam@school.demo.edu"], "questions": [{"key": "hum"}]}])
    k, (sk,) = campaign(db, "Auto", date(2026, 12, 14), [
        {"name": "Moi", "end": date(2027, 1, 31), "per": "daily", "resp": ["kid@school.demo.edu"],
         "questions": [{"key": "feel"}]}])
    q = {x.key: x for x in db.scalars(select(Question)).all()}
    # Round 10 (owner 2026-12-06): links exist only within one project — the separate "Auto" campaign can't be
    # linked any more; tests of the self-assessment series use :func:`self_in_project`.
    assert link_questions(db, q["feel"], q["hum"]) == "other_project"
    grant_reader(db, c, "morgan@school.demo.edu", settings)
    for who in ("anna@school.demo.edu", "zoe@school.demo.edu"):
        set_prefs(db, who, maths.id, True)
    db.commit()
    for who, v in (("anna@school.demo.edu", 2), ("zoe@school.demo.edu", 4), ("sam@school.demo.edu", 3)):
        entry(db, who, s1, "2027-W01", {"hum": v}, created=datetime(2027, 1, 7, 13, 47))
    entry(db, "kid@school.demo.edu", sk, "2027-01-07", {"feel": 5}, created=datetime(2027, 1, 7, 17))
    return {"c": c, "s1": s1, "k": k, "sk": sk, "maths": maths}


def self_in_project(db, w, value=5):
    """The student's self-assessment as a questionnaire of the SAME project, linked to the teachers' "hum"
    (the per-project equivalent of the Round-5 cross-campaign "Même indicateur" self series)."""
    from app.db import Stage
    c = w["c"]
    own = Stage(campaign_id=c.id, position=2, name={"fr": "Moi (projet)", "lt": "", "en": ""},
                start_date=date(2026, 12, 14), end_date=date(2027, 1, 31), periodicity="daily",
                school_days_only=True, reminders_on=True, late_days=3, max_reminders=2,
                instruction={"fr": "", "lt": "", "en": ""}, thanks={"fr": "", "lt": "", "en": ""})
    db.add(own)
    db.flush()
    own.respondents.append(StageRespondent(stage_id=own.id, email="kid@school.demo.edu",
                                           added_at=datetime(2026, 1, 1)))
    feel = Question(key="feel_here", type="scale", required=False, position=1, hidden=False,
                    labels={"fr": "feel", "lt": "", "en": ""}, min=1, max=5, stage_id=own.id)
    db.add(feel)
    db.flush()
    hum = db.scalar(select(Question).where(Question.key == "hum"))
    assert link_questions(db, feel, hum) is None
    db.commit()
    entry(db, "kid@school.demo.edu", own, "2027-01-07", {"feel_here": value}, created=datetime(2027, 1, 7, 17))
    return own


def viewer(db, email, role):
    u = db.scalar(select(User).where(User.email == email))
    return CurrentUser(id=u.id if u else 0, account_id=0, email=email, name="", is_admin=role == "admin", role=role)


# ---- 1. anonymity is a profile setting, evaluated at render time ------------------------------------------

def test_profile_anonymity_applies_to_past_entries(db, w, settings, tr):
    rows = EV.list_entries(db, viewer(db, "morgan@school.demo.edu", "reader"), EV.EntryFilters(), "fr", tr, TZ, settings)
    names = sorted(v.author.name for v in rows)
    assert names == ["Enseignant(e)", "Enseignant(e)", "Sam Lee"]
    assert all(v.author.email is None for v in rows)
    set_prefs(db, "anna@school.demo.edu", None, False)                # profile switched off → name shown again
    db.commit()
    rows = EV.list_entries(db, viewer(db, "morgan@school.demo.edu", "reader"), EV.EntryFilters(), "fr", tr, TZ, settings)
    assert "Anna Zed" in {v.author.name for v in rows}
    admin = EV.list_entries(db, viewer(db, ADMIN, "admin"), EV.EntryFilters(anonymous_only=True), "fr", tr, TZ,
                            settings)
    assert [v.author.name for v in admin] == ["Zoé Alpha"] and admin[0].author.anonymous


def test_export_and_mail_use_profile(app, db, w, settings):
    rows = db.scalars(select(Entry).where(Entry.stage_id == w["s1"].id).order_by(Entry.id)).all()
    csv_text = build_csv(rows, qstore.load_all(db), TZ).decode("utf-8-sig")
    lines = {l.split(",")[1]: l.split(",")[6] for l in csv_text.splitlines()[1:]}
    assert lines == {"anna@school.demo.edu": "yes", "zoe@school.demo.edu": "yes", "sam@school.demo.edu": "no"}
    db.add(NotifyRecipient(email="parent@x.eu", lang="fr"))
    db.commit()
    sent = []
    s = settings.with_(smtp_user="u", smtp_password="p", mail_from="diary@example.org")
    mailer.notify_new_entry(app.state.sessionmaker, s, app.state.translations, lambda _s, m: sent.append(m),
                            qstore.load_all, rows[0].id)
    assert "Enseignant(e)" in sent[0]["Subject"] and "Mathématiques" not in sent[0]["Subject"] \
        and "Anna" not in sent[0].as_string()


def test_reader_fill_table_and_timeline_reveal_nothing(db, w, settings, tr):
    sd = C.stage_dates(w["s1"])
    g = F.fill_grid(db, sd, TODAY, TZ, "reader", tr, "fr", settings)
    anon = [r for r in g["rows"] if r["kind"] == "anon"]
    assert len(anon) == 2 and all(r["name"] == "Enseignant(e)" for r in anon)
    for r in g["rows"]:
        assert r["email"] is None and r["user_id"] is None and "_key" not in r
        for cell in r["cells"]:
            assert cell["when"] is None and cell["entry_id"] is None
            assert cell["when_text"] in ("", "07.01.2027")              # date only, no time
    assert [r["cells"][3]["state"] for r in anon] == ["filled", "filled"]
    # tie-break behind identical labels is an opaque hash, not the name / e-mail order
    assert opaque_key("anna@school.demo.edu") != opaque_key("zoe@school.demo.edu") and len(opaque_key("a@b.c")) == 64
    admin = F.fill_grid(db, sd, TODAY, TZ, "admin", tr, "fr", settings)
    a = next(r for r in admin["rows"] if r["name"] == "Anna Zed")
    assert a["email"] == "anna@school.demo.edu" and a["cells"][3]["when_text"] == "07.01.2027 15:47"
    tl = V.campaign_timeline(db, w["c"], TODAY, TZ, "reader", tr, "fr")
    text = repr(tl)
    assert "Anna" not in text and "Zoé" not in text and "anna@" not in text and "15:47" not in text
    assert "07.01.2027" in text
    tl_admin = repr(V.campaign_timeline(db, w["c"], TODAY, TZ, "admin", tr, "fr"))
    assert "Anna Zed" in tl_admin and "15:47" in tl_admin


def test_reader_chart_filter_and_who_validation(db, w, tr):
    fl = V.chart_filters(db, w["c"], "reader", tr, "fr")
    assert [x["label"] for x in fl["who"]] == ["Sam Lee"]
    anna = db.scalar(select(User).where(User.email == "anna@school.demo.edu"))
    with pytest.raises(ValueError):
        V.indicator_charts(db, w["c"], TODAY, TZ, tr, "fr", viewer_role="reader", viewer_email="morgan@school.demo.edu",
                           who=anna.id)
    assert V.indicator_charts(db, w["c"], TODAY, TZ, tr, "fr", viewer_role="admin", who=anna.id)
    with pytest.raises(TypeError):                               # viewer_role is mandatory
        V.indicator_charts(db, w["c"], TODAY, TZ, tr, "fr")


# ---- 6. self-assessment series only from granted student campaigns -----------------------------------------

def test_self_series_needs_grant_for_readers(db, w, settings, tr):
    """Intent kept: a reader never sees self-assessment answers of a project they were not granted.

    Round 10: links exist only within one project, so the Round-5 case "self series from ANOTHER, separately
    granted campaign" cannot occur any more (the link itself is refused). The student's self-assessment now
    lives in the same project, whose access the reader already has (charts.viewer_series_roles: answers given
    IN the project are visible to everyone with access to it)."""
    def s2(role, email=None):
        ch = V.indicator_charts(db, w["c"], TODAY, TZ, tr, "fr", viewer_role=role, viewer_email=email,
                                stage_ids={w["s1"].id})[0]
        return ch["c"]["s2"]
    # The separate student campaign (not granted to Morgan) is never linked: nothing from it reaches charts.
    assert s2("admin") is None and s2("reader", "morgan@school.demo.edu") is None
    grant_reader(db, w["k"], "morgan@school.demo.edu", settings)
    db.commit()
    assert s2("reader", "morgan@school.demo.edu") is None        # a grant can't create a cross-project link
    self_in_project(db, w)
    admin_series, reader_series = s2("admin"), s2("reader", "morgan@school.demo.edu")
    assert admin_series is not None and reader_series is not None   # same project: visible with project access
    # n is 1, not 2: the other campaign's answer (feel = 5 on 7 Jan) stays out
    assert [p["n"] for p in admin_series["pts"]] == [p["n"] for p in reader_series["pts"]] == [1]


# ---- 2. chart range guard -------------------------------------------------------------------------------------

def test_chart_range_clamped_and_capped(db, tr):
    account(db, "a@school.demo.edu")
    c, (st,) = campaign(db, "J", date(2026, 11, 30), [
        {"end": None, "per": "free", "resp": ["a@school.demo.edu"], "questions": [{"key": "jx"}]}])
    sd = C.stage_dates(st)
    slots = V.slots_for([sd], TODAY, tr, "fr", gran="day", date_from=date(2000, 1, 1), date_to=date(2100, 1, 1))
    assert slots[0]["start"] == date(2026, 11, 30) and slots[-1]["start"] == TODAY      # [start, today]
    d, (long,) = campaign(db, "Long", date(2020, 1, 6), [
        {"end": date(2030, 12, 31), "per": "daily", "school": False, "resp": ["a@school.demo.edu"], "questions": [{"key": "lx"}]}])
    slots = V.slots_for([C.stage_dates(long)], TODAY, tr, "fr", gran="day")
    assert len(slots) == V.MAX_SLOTS and slots[-1]["start"] == date(2030, 12, 31)
    assert V.indicator_charts(db, c, TODAY, TZ, tr, "fr", viewer_role="admin", gran="bogus")[0]["c"]["slots"][0]["key"] \
        == "2026-W49"
    # reversed range is swapped, not an error
    assert V.indicator_charts(db, c, TODAY, TZ, tr, "fr", viewer_role="admin", date_from=date(2026, 12, 20),
                              date_to=date(2026, 12, 1))


# ---- 3. scheduler: one failing mail never stops the others ----------------------------------------------------

def test_scheduler_isolates_a_failing_mail(app, db, monkeypatch):
    for e in ("ok1@school.demo.edu", "bad@school.demo.edu", "ok2@school.demo.edu"):
        account(db, e)
    c, (st,) = campaign(db, "Iso", date(2026, 12, 7), [
        {"end": date(2026, 12, 31), "per": "weekly", "resp": ["ok1@school.demo.edu", "bad@school.demo.edu", "ok2@school.demo.edu"],
         "questions": [{"key": "iso"}]}], status="scheduled")
    real = S.build_invite

    def flaky(db_, env_, r, *a):
        if r.email == "bad@school.demo.edu":
            raise RuntimeError("broken template")
        return real(db_, env_, r, *a)
    monkeypatch.setattr(S, "build_invite", flaky)
    sent = []
    env = S.SchedEnv(app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="d@example.org"),
                     app.state.translations, lambda _s, m: sent.append(m), lambda: "A")
    res = S.run_due(db, datetime(2026, 12, 6, 22, 0), env)
    assert sorted(m["To"] for m in sent) == ["ok1@school.demo.edu", "ok2@school.demo.edu"]
    bad = next(r for r in res if r["email"] == "bad@school.demo.edu")
    assert bad["ok"] is False and "broken template" in bad["error"]
    row = db.scalar(select(SentMail).where(SentMail.email == "bad@school.demo.edu"))
    assert row.attempts == 1 and not row.ok
    # retried later within the limit, then given up
    S.run_due(db, datetime(2026, 12, 6, 22, 15), env)
    S.run_due(db, datetime(2026, 12, 6, 22, 30), env)
    assert S.run_due(db, datetime(2026, 12, 6, 23, 30), env) == []
    db.expire_all()
    assert db.scalar(select(SentMail).where(SentMail.email == "bad@school.demo.edu")).attempts == 3
    assert len(sent) == 2


# ---- 4. stored observation date stays valid on edit -----------------------------------------------------------

def test_unchanged_old_observation_date_valid_on_edit(db):
    account(db, "a@school.demo.edu")
    c, (st,) = campaign(db, "D", date(2026, 12, 1), [
        {"end": None, "per": "free", "resp": ["a@school.demo.edu"],
         "questions": [{"key": "obsd", "type": "date", "required": True}]}])
    stored = {"obsd": "2026-12-01"}                                  # 44 days before TODAY (> 14)
    qs = F.form_questions(db, st.id, stored)
    assert validate_answers(qs, {"obsd": ["2026-12-01"]}, today=TODAY) == ({"obsd": "2026-12-01"}, {})
    assert validate_answers(qs, {"obsd": ["2026-12-02"]}, today=TODAY)[1] == {"obsd": "too_old"}
    assert validate_answers(F.form_questions(db, st.id), {"obsd": ["2026-12-01"]}, today=TODAY)[1] == {
        "obsd": "too_old"}                                           # new entries: limit applies


# ---- 5. role change impact -------------------------------------------------------------------------------------

def test_role_change_teacher_student_removes_places(db, w, settings):
    impact = role_change_impact(db, "sam@school.demo.edu", "student", settings)
    assert [s.id for s in impact["stages"]] == [w["s1"].id] and impact["campaigns"] == []
    assert role_change_impact(db, "sam@school.demo.edu", "teacher", settings) == {"stages": [], "campaigns": []}
    kid = role_change_impact(db, "kid@school.demo.edu", "teacher", settings)
    assert [s.id for s in kid["stages"]] == [w["sk"].id]
    rd = role_change_impact(db, "morgan@school.demo.edu", "teacher", settings)
    assert rd["stages"] == [] and [x.id for x in rd["campaigns"]] == [w["c"].id]
    n_entries = db.scalar(select(Entry.id).where(Entry.stage_id == w["s1"].id).limit(1))
    set_role(db, "sam@school.demo.edu", "student", settings)
    db.commit()
    assert db.get(StageRespondent, (w["s1"].id, "sam@school.demo.edu")) is None
    assert db.get(Entry, n_entries) is not None                      # entries kept
    assert "sam@school.demo.edu" not in {r.email for r in w["s1"].respondents}


# ---- 7. HEAD /healthz ------------------------------------------------------------------------------------------

def test_head_healthz(client):
    assert client.head("/healthz").status_code == 200
    assert client.get("/healthz").text == "ok"


# ---- N1: role at writing time ----------------------------------------------------------------------------------

def test_role_change_never_relabels_past_entries(app, db, w, settings, tr):
    from app import fill as F2
    from app.migrate5 import backfill_author_roles
    # Round 10: the self-assessment linked to "hum" is a questionnaire of the same project (written before
    # the role switch below, like every other entry of this test).
    own = self_in_project(db, w)
    # entries written through the service carry the role
    kid = db.scalar(select(User).where(User.email == "kid@school.demo.edu"))
    e_new = F2.create_entry(db, C.stage_dates(w["sk"]), kid.id, "kid@school.demo.edu", "student", {"feel": 3},
                            datetime(2027, 1, 14, 10), TZ, F2.form_questions(db, w["sk"].id))
    assert e_new.author_role == "student"
    # helper-made entries (pre-column) are backfilled from the current role, idempotently
    assert backfill_author_roles(db, settings) >= 4
    db.commit()
    assert backfill_author_roles(db, settings) == 0
    roles = {e.user.email: e.author_role for e in db.scalars(select(Entry)).all()}
    assert roles["kid@school.demo.edu"] == "student" and roles["sam@school.demo.edu"] == "teacher"
    # switch roles both ways
    set_role(db, "kid@school.demo.edu", "teacher", settings)
    set_role(db, "sam@school.demo.edu", "student", settings)
    db.commit()
    grant_reader(db, w["k"], "morgan@school.demo.edu", settings)
    db.commit()
    rows = EV.list_entries(db, viewer(db, "morgan@school.demo.edu", "reader"), EV.EntryFilters(), "fr", tr, TZ, settings)
    by_author = {v.entry.user.email: v.author for v in rows}
    assert by_author["kid@school.demo.edu"].name == "Auto-évaluation (élève)" and by_author["kid@school.demo.edu"].kind == "student"
    assert all("Alex" not in v.author.name for v in rows)
    assert by_author["sam@school.demo.edu"].name == "Sam Lee" and by_author["sam@school.demo.edu"].kind == "person"
    admin = EV.list_entries(db, viewer(db, ADMIN, "admin"), EV.EntryFilters(), "fr", tr, TZ, settings)
    assert {v.entry.user.email: v.author.kind for v in admin}["kid@school.demo.edu"] == "student"
    # chart series keep their origin: Sam's answer stays in the teachers' series, the student's in s2.
    assert db.scalar(select(Entry).where(Entry.stage_id == own.id)).author_role == "student"
    ch = V.indicator_charts(db, w["c"], TODAY, TZ, tr, "fr", viewer_role="admin", stage_ids={w["s1"].id})[0]
    assert ch["c"]["pts"][0]["n"] == 3 and ch["c"]["s2"]["pts"][0]["n"] == 1
    # notification mail for the (former) student's entry still hides the name
    db.add(NotifyRecipient(email=ADMIN, lang="fr"))   # round-6 review: student entries only to admins / granted
    db.commit()
    sent = []
    s = settings.with_(smtp_user="u", smtp_password="p", mail_from="diary@example.org")
    mailer.notify_new_entry(app.state.sessionmaker, s, app.state.translations, lambda _s, m: sent.append(m),
                            qstore.load_all, e_new.id)
    assert "Auto-évaluation (élève)" in sent[0]["Subject"] and "Alex" not in sent[0].as_string()


def test_migration_adds_and_backfills_author_role(tmp_path, settings):
    import sqlite3
    from tests.test_migration5 import build_old_db
    from app.main import create_app
    path = tmp_path / "old.db"
    build_old_db(path)
    a = create_app(settings.with_(database_path=str(path)))
    a.state.sessionmaker.kw["bind"].dispose()
    con = sqlite3.connect(path)
    assert {r[0] for r in con.execute("SELECT DISTINCT author_role FROM entries")} == {"teacher"}
    con.close()


# ---- N2: truncation note -------------------------------------------------------------------------------------

def test_truncated_chart_flag_and_note(app, db, tr):
    account(db, "a@school.demo.edu")
    d, (long,) = campaign(db, "Long", date(2020, 1, 6), [
        {"end": date(2030, 12, 31), "per": "daily", "school": False, "resp": ["a@school.demo.edu"],
         "questions": [{"key": "lq"}]}])
    ch = V.indicator_charts(db, d, TODAY, TZ, tr, "fr", viewer_role="admin", gran="day")[0]
    assert ch["truncated"] is True and ch["c"]["truncated"] is True
    assert ch["first_shown"] == date(2030, 12, 31) - timedelta(days=V.MAX_SLOTS - 1)
    short = V.indicator_charts(db, d, TODAY, TZ, tr, "fr", viewer_role="admin", date_from=date(2030, 1, 1))[0]
    assert short["truncated"] is False
    env = app.state.templates.env
    html = env.from_string('{% import "_viz.html" as viz with context %}{{ viz.chart(c, "x", "T", "D") }}').render(
        c=ch["c"], t=tr)
    assert "Périodes les plus anciennes non affichées (affichage à partir du " + ch["first_shown"].strftime(
        "%d.%m.%Y") + ")." in html
    assert "Périodes les plus anciennes" not in env.from_string(
        '{% import "_viz.html" as viz with context %}{{ viz.chart(c, "x", "T", "D") }}').render(c=short["c"], t=tr)
