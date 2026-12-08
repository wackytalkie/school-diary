"""The "Reuse questions" tree lists questions from "projects you manage or can read" only: managed projects
and projects with a reader grant, never a project where the caller is only a respondent."""
from datetime import date

from sqlalchemy import select

from app import tree10
from app.db import Campaign, ProjectMember, Question, Stage, Student
from tests.conftest import csrf
from tests.helpers5 import account
from tests.helpers_user5 import client_for

EMAIL = "reuse.scope@school.demo.edu"


def _project(db, name, key):
    student = Student(name=f"{name} Learner", class_label="5e")
    db.add(student); db.flush()
    project = Campaign(name={"fr": name, "lt": name, "en": name}, start_date=date(2027, 1, 1), status="draft",
                       final_thanks={}, student_id=student.id)
    db.add(project); db.flush()
    stage = Stage(campaign_id=project.id, position=1, name={"fr": f"Q {name}", "lt": "", "en": ""},
                  start_date=date(2027, 1, 4), end_date=date(2027, 1, 31), periodicity="weekly",
                  school_days_only=True, reminders_on=False, instruction={}, thanks={})
    db.add(stage); db.flush()
    db.add(Question(key=key, type="scale", min=1, max=5, position=1, hidden=False, required=False,
                    labels={"fr": f"Question {key}", "lt": "", "en": ""}, stage_id=stage.id))
    db.flush()
    return project, stage


def test_reuse_tree_lists_managed_and_read_granted_projects_only(db, new_client, login):
    account(db, EMAIL, "Reuse Scope")
    managed, target = _project(db, "Managed", "q_managed")
    respondent, _ = _project(db, "RespondentOnly", "q_respondent_only")
    granted, _ = _project(db, "ReadGranted", "q_read_granted")
    reader, _ = _project(db, "ReaderRole", "q_reader_role")
    db.add_all([ProjectMember(project_id=managed.id, email=EMAIL, role="teacher", is_admin=True),
                ProjectMember(project_id=respondent.id, email=EMAIL, role="teacher"),
                ProjectMember(project_id=granted.id, email=EMAIL, role="parent", read_access=True),
                ProjectMember(project_id=reader.id, email=EMAIL, role="reader")])
    db.commit()
    tree = tree10.build(db, EMAIL, "fr", mode=tree10.REUSE, current_stage=target)
    listed = {q.obj.key for q in tree.questions.values()}
    assert listed == {"q_managed", "q_read_granted", "q_reader_role"}
    client = client_for(new_client, login, EMAIL)
    page = client.get(f"/admin/stages/{target.id}/reuse")
    assert page.status_code == 200
    assert "Question q_read_granted" in page.text and "Question q_respondent_only" not in page.text
    # a crafted pick of the respondent-only project's question copies nothing
    foreign = db.scalar(select(Question).where(Question.key == "q_respondent_only"))
    client.post(f"/admin/stages/{target.id}/reuse", data={
        "csrf_token": csrf(client), "pick": [str(foreign.id)], "action": "copy"})
    db.expire_all()
    assert db.scalars(select(Question).where(Question.stage_id == target.id)).all() == [
        db.scalar(select(Question).where(Question.key == "q_managed"))]
