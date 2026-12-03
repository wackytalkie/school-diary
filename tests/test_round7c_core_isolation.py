"""Round-7c route-inventory and cross-project isolation regression."""
from datetime import date, datetime
import hashlib
from urllib.parse import quote

from baltcore_auth import Account
from fastapi.routing import APIRoute

from app.db import (Absence, Campaign, Entry, ProjectMember, ProjectNotifyRecipient,
                    Question, Stage, Student, User)
from app import access
from tests.conftest import ADMIN
from tests.conftest import csrf
from tests.helpers5 import account
from tests.helpers_user5 import client_for


ROUTE_INVENTORY_SHA256 = "2e3d2f0f2513bac618cd8c67a9d1039b7bafc3f83951f2e72d62018758aace4f"


def _route_inventory(app) -> list[str]:
    return sorted(f"{','.join(sorted(route.methods))} {route.path}"
                  for route in app.routes if isinstance(route, APIRoute))


def test_every_registered_route_has_a_reviewed_round7c_isolation_rule(app):
    """The digest is the explicit reviewed table boundary.

    Adding, removing, or changing any route makes this test fail until its
    isolation rule and the digest are deliberately reviewed together.
    """
    rows = _route_inventory(app)
    assert len(rows) == 161
    assert hashlib.sha256("\n".join(rows).encode()).hexdigest() == ROUTE_INVENTORY_SHA256


def test_project_admin_student_scope_contains_only_managed_projects(db):
    """N5: teacher/parent membership must not widen the admin student directory."""
    managed_student = Student(name="Managed", class_label="5e")
    teacher_student = Student(name="Teacher only", class_label="6e")
    parent_student = Student(name="Parent only", class_label="7e")
    db.add_all([managed_student, teacher_student, parent_student])
    db.flush()
    projects = [
        Campaign(name={"fr": "Managed"}, start_date=date(2027, 1, 1), status="draft",
                 final_thanks={}, student_id=managed_student.id),
        Campaign(name={"fr": "Teacher"}, start_date=date(2027, 1, 1), status="draft",
                 final_thanks={}, student_id=teacher_student.id),
        Campaign(name={"fr": "Parent"}, start_date=date(2027, 1, 1), status="draft",
                 final_thanks={}, student_id=parent_student.id),
    ]
    db.add_all(projects)
    db.flush()
    email = "scoped.admin@example.test"
    account(db, email, "Scoped Admin")
    db.add_all([
        ProjectMember(project_id=projects[0].id, email=email, role="teacher", is_admin=True),
        ProjectMember(project_id=projects[1].id, email=email, role="teacher"),
        ProjectMember(project_id=projects[2].id, email=email, role="parent"),
    ])
    db.commit()

    assert access.visible_student_ids(db, email) == {
        managed_student.id, teacher_student.id, parent_student.id}
    assert access.managed_student_ids(db, email) == {managed_student.id}
    scoped = access.managed_student_projects(db, email)
    assert list(scoped) == [managed_student.id]
    assert [project.id for project in scoped[managed_student.id]] == [projects[0].id]


def test_project_admin_student_page_and_project_landing_use_only_managed_scope(
        new_client, login, db):
    """The UI must not widen a student's rows through another membership."""
    shared = Student(name="Shared Student", class_label="5e")
    other = Student(name="Other Student", class_label="6e")
    db.add_all([shared, other]); db.flush()
    managed = Campaign(name={"fr": "Managed Project"}, start_date=date(2027, 1, 1),
                       status="draft", final_thanks={}, student_id=shared.id)
    visible_only = Campaign(name={"fr": "Visible Only Secret"}, start_date=date(2027, 2, 1),
                            status="draft", final_thanks={}, student_id=shared.id)
    other_visible = Campaign(name={"fr": "Other Student Secret"}, start_date=date(2027, 3, 1),
                             status="draft", final_thanks={}, student_id=other.id)
    db.add_all([managed, visible_only, other_visible]); db.flush()
    email = "route.scoped.admin@school.demo.edu"
    account(db, email, "Route Scoped Admin")
    db.add_all([
        ProjectMember(project_id=managed.id, email=email, role="teacher", is_admin=True),
        ProjectMember(project_id=visible_only.id, email=email, role="teacher"),
        ProjectMember(project_id=other_visible.id, email=email, role="parent"),
    ])
    db.commit()
    client = client_for(new_client, login, email)

    students = client.get("/admin/students")
    assert students.status_code == 200
    table = students.text.split('class="data r7-card-table students7"', 1)[1].split("</table>", 1)[0]
    assert "Shared Student" in table and "Managed Project" in table
    assert "Visible Only Secret" not in table
    assert "Other Student" not in table and "Other Student Secret" not in table

    old_management_list = client.get("/admin/campaigns")
    assert old_management_list.status_code == 303
    assert old_management_list.headers["location"] == "/projects"
    cards = client.get("/projects")
    assert cards.status_code == 200 and "Gestion :" not in cards.text


def test_every_b_scoped_identifier_route_rejects_all_nonowners(app, new_client, login, db):
    marker = "B-SECRET-9f31"
    student_a = Student(name="Student A", class_label="5e")
    student_b = Student(name=marker, class_label="6e")
    db.add_all([student_a, student_b])
    db.flush()
    project_a = Campaign(name={"fr": "Projet A"}, start_date=date(2027, 1, 1), status="running",
                         final_thanks={}, student_id=student_a.id)
    project_b = Campaign(name={"fr": marker}, start_date=date(2027, 1, 1), status="running",
                         final_thanks={}, student_id=student_b.id)
    db.add_all([project_a, project_b])
    db.flush()
    stage_b = Stage(campaign_id=project_b.id, position=1, name={"fr": marker},
                    start_date=date(2027, 1, 1), end_date=date(2027, 1, 31),
                    periodicity="weekly", instruction={}, thanks={})
    db.add(stage_b)
    db.flush()
    question_b = Question(stage_id=stage_b.id, key="b_secret", type="text", position=1,
                          labels={"fr": marker})
    db.add(question_b)

    emails = {
        "admin": "admin.a@school.demo.edu", "teacher": "teacher.a@school.demo.edu",
        "reader": "reader.a@school.demo.edu", "parent": "parent.a@gmail.com",
        "none": "none@school.demo.edu", "b_member": "member.b@school.demo.edu",
    }
    for key, email in emails.items():
        role = "parent" if key == "parent" else "reader" if key in ("reader", "admin") else "teacher"
        account(db, email, key, role=role)
    db.add_all([
        ProjectMember(project_id=project_a.id, email=emails["admin"], role="reader", is_admin=True),
        ProjectMember(project_id=project_a.id, email=emails["teacher"], role="teacher"),
        ProjectMember(project_id=project_a.id, email=emails["reader"], role="reader", read_access=True),
        ProjectMember(project_id=project_a.id, email=emails["parent"], role="parent"),
        ProjectMember(project_id=project_b.id, email=emails["b_member"], role="teacher"),
    ])
    user_b = db.query(User).filter(User.email == emails["b_member"]).one()
    entry_b = Entry(user_id=user_b.id, stage_id=stage_b.id, period_key="2027-W01",
                    answers={"b_secret": marker}, observed_on=date(2027, 1, 4),
                    created_at=datetime(2027, 1, 4, 10), updated_at=datetime(2027, 1, 4, 10))
    absence_b = Absence(start=date(2027, 1, 4), end=date(2027, 1, 5), category="maladie",
                        created_by=emails["b_member"], created_by_role="parent",
                        student_id=student_b.id)
    recipient_b = ProjectNotifyRecipient(project_id=project_b.id, email="notify.b@school.demo.edu", lang="fr")
    db.add_all([entry_b, absence_b, recipient_b])
    db.commit()
    b_account = db.query(Account).filter(Account.email == emails["b_member"]).one()

    values = {
        "cid": project_b.id, "student_id": student_b.id, "sid": stage_b.id,
        "qid": question_b.id, "question_id": question_b.id, "entry_id": entry_b.id,
        "aid": absence_b.id, "rid": recipient_b.id, "account_id": b_account.id,
        "email": quote(emails["b_member"], safe=""),
    }

    def scoped(route: APIRoute) -> bool:
        path = route.path
        if any(f"{{{key}}}" in path for key in (
                "cid", "student_id", "qid", "question_id", "entry_id", "aid", "rid", "account_id", "email")):
            return True
        return "{sid}" in path and (path.startswith("/admin/stages/") or path.startswith("/fill/"))

    scoped_routes = [route for route in app.routes if isinstance(route, APIRoute) and scoped(route)]
    assert scoped_routes
    clients = [client_for(new_client, login, emails[key])
               for key in ("admin", "teacher", "reader", "parent", "none")]
    for client in clients:
        for route in scoped_routes:
            path = route.path
            for key, value in values.items():
                path = path.replace(f"{{{key}}}", str(value))
            method = "GET" if "GET" in route.methods else "POST"
            response = client.request(method, path)
            assert response.status_code in (303, 403, 404, 422), (method, route.path, response.status_code)
            assert marker not in response.text, (method, route.path)

        for path in (f"/admin?project={project_b.id}",
                     f"/fill?project={project_b.id}",
                     f"/entries?project={project_b.id}",
                     f"/reader/entries?project={project_b.id}",
                     f"/reader/calendar?project={project_b.id}",
                     f"/reader/charts?project={project_b.id}"):
            response = client.get(path)
            assert response.status_code in (303, 403, 404), (path, response.status_code)
            assert marker not in response.text, path


def test_parent_absence_routes_never_fall_back_to_all_students(app, new_client, login, db):
    app.state.clock = lambda: datetime(2027, 1, 14, 9)
    parent = "parent.scope@gmail.com"
    outsider = "other.parent@gmail.com"
    account(db, parent, "Parent Scope", role="parent")
    account(db, outsider, "Other Parent", role="parent")
    own_student = Student(name="Own Child", class_label="5e")
    foreign_student = Student(name="Foreign Child", class_label="6e")
    db.add_all([own_student, foreign_student]); db.flush()
    own = Campaign(name={"fr": "Own"}, start_date=date(2027, 1, 1), status="running",
                   final_thanks={}, student_id=own_student.id)
    foreign = Campaign(name={"fr": "Foreign"}, start_date=date(2027, 1, 1), status="running",
                       final_thanks={}, student_id=foreign_student.id)
    db.add_all([own, foreign]); db.flush()
    db.add_all([ProjectMember(project_id=own.id, email=parent, role="parent"),
                ProjectMember(project_id=foreign.id, email=outsider, role="parent")])
    hidden = Absence(start=date(2027, 1, 13), end=date(2027, 1, 13), category="maladie",
                     created_by=outsider, created_by_role="parent", student_id=foreign_student.id,
                     created_at=datetime(2027, 1, 13, 8))
    db.add(hidden); db.commit()
    client = client_for(new_client, login, parent)

    assert client.get("/absences?project=not-a-number").status_code == 404
    assert client.get(f"/absences?project={foreign.id}").status_code == 404
    before = db.query(Absence).count()
    response = client.post("/absences", data={
        "csrf_token": csrf(client), "project": str(foreign.id),
        "start": "2027-01-15", "end": "2027-01-15", "category": "maladie",
    })
    assert response.status_code == 404 and db.query(Absence).count() == before
    response = client.post(f"/absences/{hidden.id}/delete", data={"csrf_token": csrf(client)})
    assert response.status_code == 404 and db.get(Absence, hidden.id) is not None

    # The migrated legacy admin endpoint must not let even the owner create a
    # NULL-student absence by omitting the project from a crafted request.
    owner = client_for(new_client, login, ADMIN)
    before = db.query(Absence).count()
    response = owner.post("/admin/absences", data={
        "csrf_token": csrf(owner), "start": "2027-01-15", "end": "2027-01-15",
        "category": "maladie",
    })
    assert response.status_code == 403 and db.query(Absence).count() == before


def test_absence_creator_uses_the_same_anonymity_policy_as_answers(new_client, login, db):
    parent, teacher = "parent.creator@gmail.com", "anonymous.creator@school.demo.edu"
    account(db, parent, "Parent Creator", role="parent")
    account(db, teacher, "Secret Teacher")
    from app.roles import set_prefs
    set_prefs(db, teacher, None, True)
    student = Student(name="Creator Child", class_label="5e")
    db.add(student); db.flush()
    project = Campaign(name={"fr": "Creator Project"}, start_date=date(2027, 1, 1), status="running",
                       final_thanks={}, student_id=student.id)
    db.add(project); db.flush()
    db.add_all([ProjectMember(project_id=project.id, email=parent, role="parent"),
                ProjectMember(project_id=project.id, email=teacher, role="teacher"),
                Absence(start=date(2027, 1, 13), end=date(2027, 1, 13), category="maladie",
                        created_by=teacher, created_by_role="teacher", student_id=student.id,
                        created_at=datetime(2027, 1, 13, 8))])
    db.commit()
    page = client_for(new_client, login, parent).get(f"/absences?project={project.id}")
    assert page.status_code == 200
    assert "Secret Teacher" not in page.text and teacher not in page.text
    assert "Enseignant" in page.text


def test_copy_student_selector_and_crafted_post_are_management_scoped(new_client, login, db):
    email = "copy.admin@school.demo.edu"
    account(db, email, "Copy Admin")
    managed_student = Student(name="Managed Choice", class_label="5e")
    visible_student = Student(name="Forbidden Choice", class_label="6e")
    db.add_all([managed_student, visible_student]); db.flush()
    source = Campaign(name={"fr": "Copy Source"}, start_date=date(2027, 1, 1), status="draft",
                      final_thanks={}, student_id=managed_student.id)
    visible = Campaign(name={"fr": "Visible Project"}, start_date=date(2027, 1, 1), status="draft",
                       final_thanks={}, student_id=visible_student.id)
    db.add_all([source, visible]); db.flush()
    db.add_all([ProjectMember(project_id=source.id, email=email, role="teacher", is_admin=True),
                ProjectMember(project_id=visible.id, email=email, role="teacher")])
    db.commit()
    client = client_for(new_client, login, email)
    page = client.get(f"/admin/campaigns/{source.id}/copy")
    selector = page.text.split('id="copy-student"', 1)[1].split("</select>", 1)[0]
    assert page.status_code == 200 and "Managed C." in selector and "Forbidden C." not in selector
    response = client.post(f"/admin/campaigns/{source.id}/copy", data={
        "csrf_token": csrf(client), "name_fr": "Crafted Copy", "student_id": str(visible_student.id),
    })
    assert response.status_code == 422
    assert db.scalar(__import__("sqlalchemy").select(Campaign).where(
        Campaign.name["fr"].as_string() == "Crafted Copy")) is None


def test_removed_member_cannot_see_retained_own_answers(new_client, login, db):
    email = "removed.member@school.demo.edu"
    marker = "RETAINED-ANSWER-SECRET"
    account(db, email, "Removed Member")
    student = Student(name="Retained Student", class_label="5e")
    db.add(student); db.flush()
    project = Campaign(name={"fr": "Former Project"}, start_date=date(2027, 1, 1), status="running",
                       final_thanks={}, student_id=student.id)
    db.add(project); db.flush()
    stage = Stage(campaign_id=project.id, position=1, name={"fr": "Former Questionnaire"},
                  start_date=date(2027, 1, 1), end_date=date(2027, 1, 31), periodicity="weekly",
                  instruction={}, thanks={})
    db.add(stage); db.flush()
    question = Question(stage_id=stage.id, key="retained", type="text", position=1,
                        labels={"fr": "Retained"})
    db.add(question); db.flush()
    user = db.query(User).filter(User.email == email).one()
    entry = Entry(user_id=user.id, stage_id=stage.id, period_key="2027-W02",
                  answers={"retained": marker}, observed_on=date(2027, 1, 14),
                  created_at=datetime(2027, 1, 14, 8), updated_at=datetime(2027, 1, 14, 8))
    db.add(entry); db.commit()
    client = client_for(new_client, login, email)
    listing = client.get("/entries", follow_redirects=False)
    assert listing.status_code == 303 and marker not in listing.text
    assert client.get(f"/fill/{stage.id}").status_code == 404
    assert client.get(f"/entries/{entry.id}/edit").status_code == 404

