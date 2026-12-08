"""The fictional mockup-parity data set (scripts/seed_mockup.py) is created through the real models."""
from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.db import (Absence, Campaign, Entry, FillDraft, HolidayPeriod, ProjectMember, Question,
                    QuestionCategory, QuestionGroup, SavedChartView, Stage, Student, User)

ROOT = Path(__file__).resolve().parent.parent


def _module():
    spec = importlib.util.spec_from_file_location("seed_mockup_test", ROOT / "scripts" / "seed_mockup.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["seed_mockup_test"] = module
    spec.loader.exec_module(module)
    return module


def _project(db, name):
    return next(p for p in db.scalars(select(Campaign)).all() if (p.name or {}).get("en") == name)


def _stage_names(project):
    return {(s.name or {}).get("en") for s in project.stages}


def test_seed_mockup_creates_the_mockup_cast_and_deletes_it(app):
    seed = _module()
    result = seed.create_mockup(app)
    with app.state.sessionmaker() as db:
        admin = _project(db, "Autumn term support")
        draft = _project(db, "New support plan")
        trends = _project(db, "Demo well-being follow-up")
        resp = _project(db, "Émile’s school-day follow-up")
        assert result["admin_project"] == admin.id and result["resp_project"] == resp.id
        assert (admin.status, draft.status, trends.status, resp.status) == ("running", "draft", "running", "running")
        assert (admin.start_date, admin.end_date) == (date(2026, 9, 12), date(2026, 12, 18))
        assert db.get(Student, admin.student_id).label == "Émile D. · 5e"

        # People and roles exactly as on the mockups.
        names = {u.email: u.name for u in db.scalars(select(User)).all()}
        assert names["alice.mercier@example.org"] == "Alice Mercier"
        assert names["camille.martin@example.org"] == "Camille Martin"
        assert names["emile.d@example.org"] == "Émile D."
        members = {(m.project_id, m.email): m for m in db.scalars(select(ProjectMember)).all()}
        assert {e for (p, e) in members if p == admin.id} == {
            "alice.mercier@example.org", "camille.martin@example.org", "emile.d@example.org"}
        assert members[(admin.id, "camille.martin@example.org")].read_access
        assert members[(trends.id, "alice.mercier@example.org")].is_admin
        assert members[(resp.id, "results.reader@example.org")].role == "reader"
        # Round 10 (DATA.md): the draft's only member is Camille's pending invitation.
        assert {e for (p, e) in members if p == draft.id} == {"camille.martin@example.org"}

        # Questionnaires, structure and questions.
        assert _stage_names(admin) == {"Weekly teacher check-in", "Daily student reflection",
                                       "Weekly parent check-in", "End-of-term review"}
        assert _stage_names(trends) == {"Lesson check-in", "Daily parent questionnaire", "Daily student check-in"}
        assert _stage_names(resp) == {"Lesson check-in", "Daily parent questionnaire", "How are you today?"}
        codes = {(g.code, g.labels["en"]) for g in db.scalars(select(QuestionGroup).join(QuestionCategory).where(
            QuestionCategory.project_id == admin.id)).all()}
        assert {("A.1", "During lessons"), ("A.2", "Independent work"), ("B.1", "Energy and mood")} <= codes
        weekly = next(s for s in admin.stages if s.name["en"] == "Weekly teacher check-in")
        labels = [q.labels["en"] for q in db.scalars(select(Question).where(Question.stage_id == weekly.id)
                                                     .order_by(Question.id)).all()]
        assert labels[0] == "How focused was Émile during the lesson?" and "Anything else to note?" in labels
        a1 = db.scalar(select(QuestionGroup).join(QuestionCategory).where(
            QuestionCategory.project_id == trends.id, QuestionGroup.code == "A.1"))
        assert a1.labels["en"] == "Attention and concentration"
        assert db.scalar(select(func.count()).select_from(Question).where(Question.group_id == a1.id)) == 6
        parent = next(s for s in resp.stages if s.name["en"] == "Daily parent questionnaire")
        assert db.scalar(select(func.count()).select_from(Question).where(Question.stage_id == parent.id)) == 45

        # Submissions up to "today" (Thu 3 Dec 2026), the parent's saved progress and the absences.
        days = [e.observed_on for e in db.scalars(select(Entry).join(Stage).where(
            Stage.campaign_id != result["demo_project"])).all()]
        assert result["entries"] == len(days) > 300 and max(days) == date(2026, 12, 3)
        draft_row = db.scalar(select(FillDraft).where(FillDraft.stage_id == parent.id))
        assert draft_row.slot_key == "2026-12-03" and len(draft_row.answers) == 26
        notes = {(a.start, a.end, a.note) for a in db.scalars(select(Absence)).all()}
        assert (date(2026, 11, 23), date(2026, 11, 24), "Medical appointment") in notes
        assert (date(2026, 11, 18), date(2026, 11, 18), "Medical appointment") in notes
        assert db.scalar(select(HolidayPeriod).where(HolidayPeriod.start == date(2026, 10, 19))) is not None
        views = {v.name for v in db.scalars(select(SavedChartView)).all()}
        assert {"Attention · role comparison", "Alice · filling heatmap", "Dose and well-being"} <= views

    _round10_data_set(app, seed, result)

    with pytest.raises(seed.MockupError):
        seed.create_mockup(app)

    seed.delete_mockup(app)
    with app.state.sessionmaker() as db:
        assert not [p for p in db.scalars(select(Campaign)).all() if p.name.get("en") in seed.PROJECT_NAMES]
        assert db.scalar(select(User).where(User.email == "alice.mercier@example.org")) is None
        assert not db.scalars(select(Stage).where(Stage.campaign_id.in_(
            [admin.id, draft.id, trends.id, resp.id, result["spring_project"], result["pilot_project"],
             result["demo_project"]]))).all()
        assert db.get(Campaign, result["demo_project"]) is None


def _round10_data_set(app, seed, result):
    """r10/briefs/DATA.md: one data truth for the Round-10 mockups."""
    from baltcore_auth import Account
    from app import campaigns as C, core9, fill as F, lifecycle10, links
    from app.db import Setting
    today = seed.TODAY
    with app.state.sessionmaker() as db:
        admin = db.get(Campaign, result["admin_project"])
        eot = next(s for s in admin.stages if s.name["en"] == "End-of-term review")
        assert eot.setup_state == "draft" and eot.respondents == []
        assert db.scalar(select(func.count()).select_from(Question).where(Question.stage_id == eot.id)) == 0
        assert db.get(Setting, f"r9q.stage.{eot.id}").value == "manual"
        assert lifecycle10.questionnaire_counts(db, admin, today) == {
            "draft": 1, "running": 3, "scheduled": 0, "finished": 0}
        # Hub sheet 02: 66 of 72 expected submitted.
        done = due = 0
        for sd in C.schedule(admin):
            if sd.stage.id in C.live_stage_ids(db, admin.stages):
                d, n = F.stage_fill_totals(db, sd, today, app.state.settings.tz)
                done, due = done + (d or 0), due + (n or 0)
        assert (done, due) == (66, 72)
        focus = db.scalar(select(Question).where(Question.labels["en"].as_string() ==
                                                 "How focused was Émile during the lesson?",
                                                 Question.stage_id.in_([s.id for s in admin.stages])))
        assert [q.labels["en"] for q in links.members(db, focus) if q.id != focus.id] == ["I could follow the lesson"]

        draft = db.get(Campaign, result["draft_project"])
        assert [(s.name["en"], s.setup_state) for s in draft.stages] == [("Untitled questionnaire", "draft")]
        assert db.scalar(select(func.count()).select_from(Question).where(
            Question.stage_id == draft.stages[0].id)) == 0

        spring = db.get(Campaign, result["spring_project"])
        pilot = db.get(Campaign, result["pilot_project"])
        assert (spring.status, pilot.status) == ("finished", "cancelled")
        assert spring.archived_at is not None and pilot.archived_at is not None
        assert db.get(Student, spring.student_id).label == "Émile D. · 6e" == db.get(Student, pilot.student_id).label
        assert (spring.start_date, spring.end_date) == (date(2026, 1, 5), date(2026, 6, 12))
        assert (pilot.start_date, pilot.end_date) == (date(2026, 3, 2), date(2026, 5, 15))
        assert pilot.cancelled_at.date() == date(2026, 3, 14) and pilot.archived_at.date() == date(2026, 3, 20)
        assert spring.archived_at.date() == date(2026, 12, 3)
        done = due = 0
        for sd in C.schedule(spring):
            d, n = F.stage_fill_totals(db, sd, today, app.state.settings.tz)
            done, due = done + (d or 0), due + (n or 0)
        assert (done, due) == (412, 438) and len(spring.stages) == 3
        assert len(pilot.stages) == 1
        assert db.scalar(select(func.count()).select_from(Entry).join(Stage).where(
            Stage.campaign_id == pilot.id)) == 37
        for project, members in ((spring, 3), (pilot, 2)):
            assert db.scalar(select(func.count()).select_from(ProjectMember).where(
                ProjectMember.project_id == project.id, ProjectMember.email != "owner@demo.edu")) == members

        demo = db.get(Campaign, result["demo_project"])
        assert demo.name["en"] == "Demo — term monitoring"
        rows = list(db.scalars(select(Question).join(Stage).where(Stage.campaign_id == demo.id)).all())
        by_key = {q.key: q for q in rows}
        for code in ("a_1_3", "b_2_1", "b_2_2", "change_day", "change_treatment"):
            assert len({core9.linked_identity(by_key[f"demo_{r}_{code}"])
                        for r in ("teacher", "parent", "student")}) == 1
        assert {"demo_parent_prescribed_dose", "demo_parent_actual_dose"} <= set(by_key)
        assert (by_key["demo_teacher_c_4_1"].min, by_key["demo_teacher_c_4_1"].max) == (0, 3)

    seed.set_pending_invitation(app)
    with app.state.sessionmaker() as db:
        draft = db.get(Campaign, result["draft_project"])
        pending = lifecycle10.pending_invitations(db, draft, app.state.auth)
        assert [p["email"] for p in pending] == ["camille.martin@example.org"]
    seed.set_pending_invitation(app, pending=False)
    with app.state.sessionmaker() as db:
        account = db.scalar(select(Account).where(Account.email == "camille.martin@example.org"))
        assert account.status == "active"
