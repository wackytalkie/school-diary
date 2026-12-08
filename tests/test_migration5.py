"""R5.2 startup migration on a database created by the round-4 code (schema captured in
fixtures/pre_round5_schema.sql) holding real-looking data."""
import json
import sqlite3
from datetime import date
from pathlib import Path

from sqlalchemy import delete, func, select

from app.config import PROJECT_ROOT
from app.db import Campaign, Entry, ListItem, Question, Stage, StageRespondent
from app.main import create_app
from tests.conftest import csrf, post_entry

SCHEMA = Path(__file__).parent / "fixtures" / "pre_round5_schema.sql"


def build_old_db(path):
    con = sqlite3.connect(path)
    con.executescript(SCHEMA.read_text())
    acc = "INSERT INTO auth_accounts (email, name, lang, status, blocked, session_version, created_at, last_login_at) " \
          "VALUES (?, ?, ?, 'active', ?, 0, '2026-09-01 08:00:00', '2026-11-29 10:00:00')"
    con.execute(acc, ("alice@school.demo.edu", "Alice Teacher", "fr", 0))
    con.execute(acc, ("bob@school.demo.edu", "Bob Teacher", "lt", 0))
    con.execute(acc, ("blocked@school.demo.edu", "Blocked Teacher", "fr", 1))
    con.execute(acc, ("owner@demo.edu", "Alex Morgan", "fr", 0))
    usr = "INSERT INTO users (email, name, first_seen, last_seen, blocked, session_version) VALUES (?, ?, " \
          "'2026-09-01 08:00:00', '2026-11-29 10:00:00', 0, 0)"
    con.execute(usr, ("alice@school.demo.edu", "Alice Teacher"))
    con.execute(usr, ("bob@school.demo.edu", "Bob Teacher"))
    q = "INSERT INTO questions (key, type, required, position, hidden, labels, min, max, options, max_length, " \
        "created_at) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, '2026-09-01 08:00:00')"
    con.execute(q, ("mood", "scale", 1, 0, json.dumps({"fr": "Humeur générale", "lt": "", "en": ""}), 1, 5, None, None))
    con.execute(q, ("incident", "yesno", 1, 1, json.dumps({"fr": "Incident ?", "lt": "", "en": ""}), None, None, None,
                    None))
    con.execute(q, ("context", "choice", 0, 2, json.dumps({"fr": "Moment", "lt": "", "en": ""}), None, None,
                    json.dumps([{"id": "lesson", "label": {"fr": "Cours"}, "hidden": False},
                                {"id": "break", "label": {"fr": "Récré"}, "hidden": False}]), None))
    con.execute(q, ("notes", "text", 0, 3, json.dumps({"fr": "Commentaire", "lt": "", "en": ""}), None, None, None,
                    2000))
    e = "INSERT INTO entries (user_id, created_at, updated_at, answers) VALUES (?, ?, ?, ?)"
    # 2026-09-02 21:30 UTC = 2026-09-03 00:30 Vilnius (summer, UTC+3): first entry → campaign start 03.09
    con.execute(e, (1, "2026-09-02 21:30:00", "2026-09-02 21:30:00", json.dumps({"mood": 4, "incident": False})))
    con.execute(e, (2, "2026-11-20 10:00:00", "2026-11-21 08:00:00",
                    json.dumps({"mood": 2, "incident": True, "context": "break", "notes": "Dispute"})))
    con.execute(e, (1, "2026-11-28 22:30:00", "2026-11-28 22:30:00", json.dumps({"mood": 3, "old_key": "x"})))
    con.execute("INSERT INTO settings (key, value) VALUES ('student_label', 'Alex Martin, 4ème')")
    con.execute("INSERT INTO notify_log (at, recipient, entry_id, ok, error) VALUES "
                "('2026-11-20 10:00:05', 'p@x.eu', 2, 1, '')")
    con.commit()
    con.close()


def test_migration_on_round4_database(tmp_path, settings):
    path = tmp_path / "old.db"
    build_old_db(path)
    s = settings.with_(database_path=str(path), questions_path=str(PROJECT_ROOT / "questions.yaml"))
    app = create_app(s)
    db = app.state.sessionmaker()
    try:
        # columns added, nothing lost
        con = sqlite3.connect(path)
        cols = {r[1] for r in con.execute("PRAGMA table_info(entries)")}
        assert {"stage_id", "period_key", "observed_on", "anonymous", "subject_id"} <= cols
        assert {"stage_id", "indicator_id", "max_days_back"} <= {r[1] for r in con.execute("PRAGMA table_info(questions)")}
        assert "kind" in {r[1] for r in con.execute("PRAGMA table_info(notify_log)")}
        idx = {r[1] for r in con.execute("PRAGMA index_list(entries)")}
        assert "ux_entries_period" in idx
        con.close()

        camp = db.scalars(select(Campaign)).one()
        assert camp.is_legacy and camp.status == "running" and camp.name["fr"] == "Journal de suivi"
        assert camp.start_date == date(2026, 9, 3)                 # local day of the first entry
        stage = db.scalars(select(Stage)).one()
        assert stage.periodicity == "free" and stage.end_date is None and stage.reminders_on is False
        assert {r.email for r in stage.respondents} == {"alice@school.demo.edu", "bob@school.demo.edu", "blocked@school.demo.edu"}
        # questions: same rows, now in the stage (yaml seed NOT re-applied: the table was not empty)
        qs = db.scalars(select(Question).order_by(Question.position)).all()
        assert [q.key for q in qs] == ["mood", "incident", "context", "notes"]
        assert all(q.stage_id == stage.id for q in qs)
        entries = db.scalars(select(Entry).order_by(Entry.id)).all()
        assert len(entries) == 3
        assert all(e.stage_id == stage.id and e.period_key == "free" and e.anonymous is False for e in entries)
        assert [e.observed_on for e in entries] == [date(2026, 9, 3), date(2026, 11, 20), date(2026, 11, 29)]
        assert entries[1].answers == {"mood": 2, "incident": True, "context": "break", "notes": "Dispute"}
        assert entries[2].answers == {"mood": 3, "old_key": "x"}
        # school lists pre-filled
        assert db.scalar(select(func.count(ListItem.id)).where(ListItem.kind == "subject")) == 14
        assert db.scalar(select(func.count(ListItem.id)).where(ListItem.kind == "moment")) == 6
    finally:
        db.close()
        app.state.sessionmaker.kw["bind"].dispose()

    # idempotent: a second start changes nothing
    app2 = create_app(s)
    db = app2.state.sessionmaker()
    try:
        assert db.scalar(select(func.count(Campaign.id))) == 1
        assert db.scalar(select(func.count(Stage.id))) == 1
        assert db.scalar(select(func.count(StageRespondent.email))) == 3
        assert db.scalar(select(func.count(ListItem.id))) == 20
        assert db.scalar(select(func.count(Entry.id))) == 3
        assert db.scalar(select(func.count(Question.id))) == 4
    finally:
        db.close()
        app2.state.sessionmaker.kw["bind"].dispose()


def test_migrated_diary_still_works(tmp_path, settings, login):
    from fastapi.testclient import TestClient
    path = tmp_path / "old.db"
    build_old_db(path)
    app = create_app(settings.with_(database_path=str(path)))
    try:
        c = TestClient(app, follow_redirects=False)
        assert login(c, "alice@school.demo.edu", name="Alice Teacher").status_code == 303
        days = c.get("/entries").context["days"]
        assert sum(len(v) for _, v in days) == 2
        assert post_entry(c, {"mood": "5", "incident": "no"}).status_code == 303
        e = app.state.sessionmaker().scalars(select(Entry).order_by(Entry.id.desc())).first()
        assert e.period_key == "free" and e.stage_id is not None
        # the old entry is still editable (legacy journal: edit any time)
        old_id = days[-1][1][0].id
        assert c.get(f"/entries/{old_id}/edit").status_code == 200
        c.close()
    finally:
        app.state.sessionmaker.kw["bind"].dispose()


def test_new_teacher_joins_legacy_journal(app, db, login, new_client):
    from app import campaigns as C
    st = C.legacy_stage(db)
    assert st is not None and st.campaign.is_legacy
    c = new_client()
    login(c, "newbie@school.demo.edu", name="New Teacher")
    db.expire_all()
    assert "newbie@school.demo.edu" in {r.email for r in C.legacy_stage(db).respondents}
    assert post_entry(c).status_code == 303
    # removed by the admin: no longer added back on the next sign-in, cannot write in the journal
    st = C.legacy_stage(db)
    C.set_respondents(db, st, [r.email for r in st.respondents if r.email != "newbie@school.demo.edu"])
    db.commit()
    c2 = new_client()
    login(c2, "newbie@school.demo.edu", name="New Teacher")
    db.expire_all()
    assert "newbie@school.demo.edu" not in {r.email for r in C.legacy_stage(db).respondents}
    from tests.conftest import legacy_fill_path
    r = c2.post(legacy_fill_path(c2), data={"mood": "3", "incident": "no", "csrf_token": csrf(c2)})
    assert r.status_code == 403


def test_a_deleted_legacy_journal_is_not_recreated_at_the_next_start(app, db):
    """The owner deleted the legacy "Follow-up diary": a restart (deploy) must not create it again."""
    from app import campaigns as camp, migrate5
    legacy = camp.legacy_stage(db)
    assert legacy is not None                                   # a fresh database gets it once
    from app import lifecycle10
    project = db.get(Campaign, legacy.campaign_id)
    db.execute(delete(Entry).where(Entry.stage_id == legacy.id))
    lifecycle10.delete_draft_project(db, project, app.state.auth)   # the owner's deletion, as on prod
    db.commit()
    before = db.scalar(select(func.count(Campaign.id)))
    stats = migrate5.migrate(db, app.state.settings)
    assert stats["campaign_created"] == 0
    assert db.scalar(select(func.count(Campaign.id))) == before
    assert camp.legacy_stage(db) is None


def test_questionnaire_list_names_the_legacy_journal_frequency(app, db, admin):
    """The legacy free journal is listed with a real frequency label, never a raw translation key."""
    from app import campaigns as camp
    legacy = camp.legacy_stage(db)
    admin.cookies.set("lang", "en")
    page = admin.get(f"/admin/projects/{legacy.campaign_id}/questionnaires")
    assert page.status_code == 200
    assert "r9q.frequency" not in page.text and "Free entries" in page.text
