from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi import APIRouter
from sqlalchemy import create_engine, select, text

from app import core9, migrate9, nav, routes_admin9
from app.db import (Campaign, Entry, ProjectMember, Question, Stage,
                    StageRespondent, Student, User)
from app.i18n import Translations
from app.main import create_app


def labels(value: str) -> dict[str, str]:
    return {"fr": value, "lt": value, "en": value}


def new_project(db, *, start: date | None = None) -> Campaign:
    student = Student(name="Demo Student", class_label="5e")
    db.add(student)
    db.flush()
    project = Campaign(name=labels("Demo Project"), start_date=start, status="draft",
                       final_thanks={}, public_holidays="lt", student_id=student.id)
    db.add(project)
    db.flush()
    return project


def add_stage(db, project: Campaign) -> Stage:
    stage = Stage(campaign_id=project.id, position=1, name=labels("Check-in"),
                  start_date=date(2027, 1, 1), end_date=date(2027, 1, 31), periodicity="daily",
                  school_days_only=True, reminders_on=True, instruction={}, thanks={})
    db.add(stage)
    db.flush()
    return stage


def test_round8_shaped_database_migrates_without_data_or_fk_loss(tmp_path):
    path = tmp_path / "round8.db"
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        conn.exec_driver_sql("CREATE TABLE holiday_series (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("CREATE TABLE students (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("""CREATE TABLE campaigns (
            id INTEGER PRIMARY KEY, name JSON NOT NULL, start_date DATE NOT NULL,
            status VARCHAR(16) NOT NULL, final_thanks JSON NOT NULL,
            is_legacy BOOLEAN NOT NULL, created_at DATETIME NOT NULL,
            public_holidays VARCHAR(2) NOT NULL, holiday_series_id INTEGER REFERENCES holiday_series(id),
            cancelled_at DATETIME, cancel_message JSON, student_id INTEGER REFERENCES students(id),
            deployment_note TEXT NOT NULL DEFAULT 'kept')""")
        conn.exec_driver_sql(
            "CREATE INDEX ix_campaigns_deployment_note ON campaigns (deployment_note, status)"
        )
        conn.exec_driver_sql("""CREATE TABLE stages (
            id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
            name JSON NOT NULL)""")
        conn.exec_driver_sql("CREATE TABLE questions (id INTEGER PRIMARY KEY, stage_id INTEGER REFERENCES stages(id))")
        conn.exec_driver_sql("""CREATE TABLE project_members (
            project_id INTEGER NOT NULL REFERENCES campaigns(id), email VARCHAR(320) NOT NULL,
            PRIMARY KEY (project_id, email))""")
        conn.exec_driver_sql("INSERT INTO students VALUES (7)")
        conn.exec_driver_sql("""INSERT INTO campaigns VALUES
            (4, '{"en":"Preserved"}', '2027-01-03', 'draft', '{}', 0,
             '2026-12-03 12:00:00', 'lt', NULL, NULL, NULL, 7, 'backup-specific')""")
        conn.exec_driver_sql("INSERT INTO stages VALUES (9, 4, '{}')")
        conn.exec_driver_sql("INSERT INTO questions VALUES (11, 9)")
        conn.exec_driver_sql("INSERT INTO project_members VALUES (4, 'person@example.org')")

    before = migrate9.table_row_counts(engine)
    changed = migrate9.add_columns(engine)
    assert "campaigns.start_date" in changed
    with engine.connect() as conn:
        info = {row[1]: row for row in conn.exec_driver_sql("PRAGMA table_info(campaigns)")}
        assert info["start_date"][3] == 0
        assert conn.exec_driver_sql(
            "SELECT name, start_date, student_id, deployment_note FROM campaigns WHERE id=4"
        ).one() == ('{"en":"Preserved"}', "2027-01-03", 7, "backup-specific")
        assert conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='ix_campaigns_deployment_note'"
        ).scalar_one() == "CREATE INDEX ix_campaigns_deployment_note ON campaigns (deployment_note, status)"
        assert conn.exec_driver_sql("SELECT campaign_id FROM stages WHERE id=9").scalar_one() == 4
        assert conn.exec_driver_sql("SELECT project_id FROM project_members").scalar_one() == 4
        assert list(conn.exec_driver_sql("PRAGMA foreign_key_check")) == []
        assert {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(stages)")} >= {
            "setup_state", "wizard_step"}
        assert "link_key" in {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(questions)")}
        assert conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='fill_drafts'").scalar_one() == "fill_drafts"
    after = migrate9.row_counts(engine)
    assert {name: after[name] for name in before} == before
    assert migrate9.add_columns(engine) == []
    engine.dispose()


def test_campaign_rebuild_refuses_unsafe_definition_without_changes(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'unsafe.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE campaigns (id INTEGER PRIMARY KEY, start_date DATE NOT NULL NOT NULL)"
        )
        conn.exec_driver_sql("INSERT INTO campaigns VALUES (4, '2027-01-03')")
        original_sql = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='campaigns'"
        ).scalar_one()
    with pytest.raises(RuntimeError, match="expected exactly one NOT NULL"):
        migrate9._make_campaign_start_nullable(engine)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT * FROM campaigns").one() == (4, "2027-01-03")
        assert conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='campaigns'"
        ).scalar_one() == original_sql
        assert conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE name='campaigns_r9'"
        ).first() is None
    engine.dispose()


def test_round9_marker_existing_questionnaires_and_nullable_project(app, db):
    assert db.execute(text("SELECT value FROM settings WHERE key='migration_r9_complete'")).scalar_one() == "1"
    assert all(stage.setup_state == "ready" for stage in db.scalars(select(Stage)).all())
    assert migrate9.migrate(db) == {"stages": 0, "marker": 0}
    project = new_project(db, start=None)
    db.commit()
    assert db.get(Campaign, project.id).start_date is None


def test_draft_round_trip(db):
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    slot = core9.draft_slot_key(date(2027, 1, 8), 42)
    saved = core9.save_draft(db, " Person@Example.org ", stage.id, slot,
                             {"mood": 0, "change": "na", "checks": ["a", "b"]},
                             datetime(2027, 1, 8, 10, 0))
    db.commit()
    loaded = core9.load_draft(db, "person@example.org", stage.id, slot)
    assert loaded is not None
    assert loaded.answers == {"mood": 0, "change": "na", "checks": ["a", "b"]}
    assert loaded.updated_at == datetime(2027, 1, 8, 10, 0)


def test_promote_draft_uses_production_validation_and_entry_creation(db):
    project = new_project(db, start=date(2026, 12, 1))
    project.status = "running"
    stage = Stage(campaign_id=project.id, position=1, name=labels("Daily"),
                  start_date=date(2026, 12, 1), end_date=date(2026, 12, 10), periodicity="daily",
                  school_days_only=False, reminders_on=True, instruction={}, thanks={})
    user = User(email="teacher@example.org", name="Demo Teacher")
    db.add_all([stage, user])
    db.flush()
    question = Question(key="r9-promote", type="yesno", required=True, position=1,
                        hidden=False, labels=labels("Ready?"), stage_id=stage.id, roles=["teacher"])
    member = ProjectMember(project_id=project.id, email=user.email, role="teacher",
                           is_admin=False, read_access=False)
    db.add_all([question, member, StageRespondent(stage_id=stage.id, email=user.email)])
    db.flush()
    slot = core9.draft_slot_key(date(2026, 12, 3))
    core9.save_draft(db, user.email, stage.id, slot, {})
    with pytest.raises(core9.DraftValidationError) as error:
        core9.promote_draft_to_entry(
            db, user.email, stage.id, slot, user_id=user.id, role="teacher",
            now_utc=datetime(2026, 12, 3, 10), tz=ZoneInfo("Europe/Vilnius"))
    assert error.value.errors == {"r9-promote": "required"}
    core9.save_draft(db, user.email, stage.id, slot, {"r9-promote": False})
    entry = core9.promote_draft_to_entry(
        db, user.email, stage.id, slot, user_id=user.id, role="teacher",
        now_utc=datetime(2026, 12, 3, 10), tz=ZoneInfo("Europe/Vilnius"))
    assert isinstance(entry, Entry) and entry.answers == {"r9-promote": False}
    assert core9.load_draft(db, user.email, stage.id, slot) is None


def test_launch_readiness_progression(db):
    project = new_project(db, start=None)
    first = core9.project_launch_readiness(project)
    assert [step["key"] for step in first["steps"]] == [
        "project_created", "add_members", "create_questionnaire", "review_and_launch"]
    assert first["next_recommended_step"] == "add_members"
    assert first["blocking_reasons"] == ["dates_required", "questionnaire_required"]
    member = ProjectMember(project_id=project.id, email="teacher@example.org", role="teacher",
                           is_admin=False, read_access=False, added_by="owner@example.org")
    db.add(member)
    db.flush()
    assert core9.project_launch_readiness(project)["next_recommended_step"] == "create_questionnaire"
    stage = add_stage(db, project)
    assert core9.project_launch_readiness(project)["blocking_reasons"] == [
        "dates_required", "questionnaire_respondents_required"]
    db.add(StageRespondent(stage_id=stage.id, email=member.email))
    project.start_date = date(2027, 1, 1)
    db.flush()
    ready = core9.project_launch_readiness(project)
    assert ready["ready"] is True and ready["next_recommended_step"] is None
    assert all(step["done"] for step in ready["steps"])


def test_member_capabilities_default_to_fill_only(db):
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    member = ProjectMember(project_id=project.id, email="teacher@example.org", role="teacher",
                           is_admin=False, read_access=False, added_by="owner@example.org")
    db.add_all([member, StageRespondent(stage_id=stage.id, email=member.email)])
    db.flush()
    assert core9.member_capabilities(project, member.email) == {
        "fill": True, "submissions": False, "completion": False,
        "trends": False, "admin": False}
    member.is_admin = True
    db.flush()
    assert core9.member_capabilities(project, member.email) == {
        "fill": True, "submissions": True, "completion": True,
        "trends": True, "admin": True}


def test_linked_identity_prefers_explicit_key(db):
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    question = Question(key="legacy-code", type="yesno", required=False, position=1,
                        hidden=False, labels=labels("Question"), stage_id=stage.id)
    db.add(question)
    db.flush()
    assert core9.linked_identity(question) == "legacy-code"
    question.link_key = "wellbeing-across-roles"
    assert core9.linked_identity(question) == "wellbeing-across-roles"
    assert core9.linked_identity({"code": "dict-code", "link_key": None}) == "dict-code"


@pytest.mark.parametrize(("tab", "path"), [
    ("project", "/admin/projects/12"),
    ("project", "/admin/projects/12/settings"),
    ("questionnaire", "/admin/projects/12/stages/new"),
    ("questionnaire", "/admin/stages/3"),
    ("questionnaire", "/admin/questions/8/edit"),
    ("members", "/admin/projects/12/members/person@example.org/role"),
    ("project_absences", "/admin/projects/12/absences"),
    ("submissions", "/admin"),
    ("completion", "/admin/projects/12/fill"),
    ("trends", "/admin/projects/12/charts"),
    ("today", "/fill/3"),
    ("my_submissions", "/entries/7/edit"),
    ("absences", "/absences"),
    ("submissions", "/reader/entries"),
    ("completion", "/reader/calendar"),
    ("trends", "/reader/charts"),
])
def test_active_tab_covers_existing_paths(tab, path):
    assert nav.active_tab(path, tab, 12)


def test_nav_models_for_each_project_role(db):
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    rows = [
        ProjectMember(project_id=project.id, email="admin@example.org", role="teacher",
                      is_admin=True, read_access=False),
        ProjectMember(project_id=project.id, email="teacher@example.org", role="teacher",
                      is_admin=False, read_access=False),
        ProjectMember(project_id=project.id, email="student@example.org", role="student",
                      is_admin=False, read_access=False),
        ProjectMember(project_id=project.id, email="parent@example.org", role="parent",
                      is_admin=False, read_access=False),
        ProjectMember(project_id=project.id, email="reader@example.org", role="reader",
                      is_admin=False, read_access=False),
    ]
    db.add_all(rows + [StageRespondent(stage_id=stage.id, email=row.email) for row in rows[1:4]])
    db.flush()

    def ids(email, role):
        return [item["id"] for item in nav.nav_context(
            db, email=email, role=role, project_id=project.id)["management_tabs"]]

    assert ids("admin@example.org", "teacher") == [
        "project", "questionnaire", "members", "project_absences",
        "submissions", "completion", "trends"]
    assert ids("teacher@example.org", "teacher") == ["today", "my_submissions"]
    assert ids("student@example.org", "student") == ["today", "my_submissions"]
    assert ids("parent@example.org", "parent") == ["today", "my_submissions", "absences"]
    assert ids("reader@example.org", "reader") == ["submissions", "completion", "trends"]


def test_combined_admin_nav_starts_with_scoped_today_and_admin_menu(db, settings):
    project = new_project(db, start=date(2027, 1, 1))
    project.status = "running"
    stage = add_stage(db, project)
    stage.school_days_only = False
    email = "teacher-admin@example.org"
    db.add_all([
        ProjectMember(project_id=project.id, email=email, role="teacher", is_admin=True),
        StageRespondent(stage_id=stage.id, email=email),
        Question(key="admin-today", type="yesno", required=False, position=1,
                 hidden=False, labels=labels("Today?"), stage_id=stage.id, roles=["teacher"]),
    ])
    db.flush()
    model = nav.nav_context(db, email=email, role="teacher", project_id=project.id,
                            today=date(2027, 1, 5), tz=settings.tz)
    assert [item["id"] for item in model["management_tabs"]] == [
        "today", "project", "questionnaire", "members", "project_absences",
        "submissions", "completion", "trends",
    ]
    assert model["management_tabs"][0]["url"] == f"/fill?project={project.id}"
    assert model["fill_count"] == 1
    assert nav.active_tab("/fill", model["management_tabs"][0]["id"], project.id)


def test_respondent_with_explicit_trends_grant_appends_only_trends(db):
    from app import charts7

    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    email = "trend-teacher@example.org"
    db.add_all([
        ProjectMember(project_id=project.id, email=email, role="teacher"),
        StageRespondent(stage_id=stage.id, email=email),
    ])
    charts7.set_chart_policy(db, project.id, readers=False, teachers=True,
                             parents=False, student=False)
    db.flush()
    model = nav.nav_context(db, email=email, role="teacher", project_id=project.id)
    assert [item["id"] for item in model["management_tabs"]] == [
        "today", "my_submissions", "trends",
    ]
    assert model["management_tabs"][-1]["url"] == f"/reader/charts?project={project.id}"
    assert nav.active_tab("/reader/charts", model["management_tabs"][-1]["id"], project.id)


def test_reader_who_is_parent_keeps_respondent_tabs_before_reader_tabs(db):
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    email = "reader-parent@example.org"
    db.add_all([
        ProjectMember(project_id=project.id, email=email, role="parent", read_access=True),
        StageRespondent(stage_id=stage.id, email=email),
    ])
    db.flush()
    model = nav.nav_context(db, email=email, role="parent", project_id=project.id)
    assert [item["id"] for item in model["management_tabs"]] == [
        "today", "my_submissions", "absences", "submissions", "completion", "trends",
    ]
    assert nav.active_tab("/entries", model["management_tabs"][1]["id"], project.id)


def test_csp_app9_asset_and_deferred_base_load(client):
    response = client.get("/privacy")
    csp = response.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp
    asset = client.get("/static/js/app9.js")
    assert asset.status_code == 200
    assert "App9.register" in asset.text and "X-App9-Fragment" in asset.text
    assert '<script src="/static/js/app9.js" defer></script>' in response.text


def test_no_thick_left_border_on_rounded_highlights():
    css = Path("app/static/user9.css").read_text(encoding="utf-8")     # the live Today cards
    for selector in (".r9-lesson.due",):
        block = re.search(re.escape(selector) + r"\s*\{([^}]+)\}", css).group(1)
        assert not re.search(r"border-left\s*:\s*[2-9]", block)
        assert "border-color:var(--accent-line)" in block
    assert not re.search(r"border-left\s*:\s*[2-9]", css)


def test_round9_router_precedes_legacy_route(settings):
    marker = APIRouter()

    @marker.get("/healthz")
    def round9_health():
        return {"source": "round9"}

    original = list(routes_admin9.router.routes)
    routes_admin9.router.routes.extend(marker.routes)
    try:
        application = create_app(settings)
        from fastapi.testclient import TestClient
        with TestClient(application) as test_client:
            assert test_client.get("/healthz").json() == {"source": "round9"}
    finally:
        routes_admin9.router.routes[:] = original
        application.state.sessionmaker.kw["bind"].dispose()


def test_r9_overlay_duplicate_is_error(tmp_path):
    for lang in ("fr", "lt", "en"):
        (tmp_path / f"{lang}.json").write_text("{}", encoding="utf-8")
    (tmp_path / "r9a_en.json").write_text(json.dumps({"r9a.same": "one"}), encoding="utf-8")
    (tmp_path / "r9q_en.json").write_text(json.dumps({"r9a.same": "two"}), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate i18n overlay key"):
        Translations(tmp_path)


def test_english_visible_glossary_has_no_summary_or_dynamics():
    values = json.loads(Path("app/i18n/en.json").read_text(encoding="utf-8")).values()
    visible = "\n".join(str(value) for value in values)
    assert "Summary" not in visible
    assert "Dynamics" not in visible
