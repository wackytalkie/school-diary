"""Round-7c route-inventory and cross-project isolation regression.

The inventory comes from ``tests.routes_inventory``: it expands the routers
FastAPI 0.165 keeps as ``_IncludedRouter`` entries (Round-9/10 routers) and keeps
only the handler that actually serves each method + path (first match wins),
so shadowed legacy handlers neither need a rule nor get probed.
"""
from datetime import date, datetime
import json
import re
from urllib.parse import quote

from baltcore_auth import Account

from sqlalchemy import inspect as sa_inspect, text

from app.db import (Absence, AccountSubject, Campaign, Entry, HolidayPeriod, HolidaySeries, ListItem,
                    NotifyRecipient, ProjectMember, ProjectNotifyRecipient, ProjectTeacherSubject,
                    Question, QuestionCategory, SavedChartView, Setting, Stage, Student, User)
from app import access
from tests.conftest import ADMIN
from tests.conftest import csrf
from tests.helpers5 import account
from tests.helpers_user5 import client_for
from tests.routes_inventory import format_shadowed, route_inventory


# Reviewed isolation rule of every served (method, path). Adding, removing or
# renaming a served route makes the inventory test fail until its rule is
# reviewed here; the probe below derives what to attack from these rules.
PUBLIC = "public"    # no session needed; no personal data; path params are tokens/static names only
SELF = "self"        # signed-in caller; no identifier in the path; works on the caller's own account or
                     # own projects, any ?project= is re-checked (probed by the ?project= list below)
MANAGED = "managed"  # admin page without identifier; lists only projects the caller manages
PROJECT = "project"  # every path identifier resolves to one project (cid, stage, question, entry, absence,
                     # student, member e-mail, recipient, saved view, structure item, reuse batch); the
                     # caller's role on THAT project is checked and nested ids must belong to {cid}
OWNER = "owner"      # global data (accounts, settings, holidays, lists): owner only; the legacy /admin/teachers
                     # pages also admit owner-added global administrators of the pre-project model, never a
                     # project admin

ISOLATION_RULES = {
    "GET /admin/activity": MANAGED,
    "GET /admin/activity.csv": MANAGED,
    "GET /admin/activity/archive": OWNER,
    # ---- app.routes_admin9
    "GET /admin/stages/{sid}/questions/new": PROJECT,
    "POST /admin/stages/{sid}/questions": PROJECT,
    "GET /admin/questions/{qid}/edit": PROJECT,
    "POST /admin/questions/{qid}": PROJECT,
    "GET /reader/calendar": SELF,
    "GET /admin/projects/{cid}/fill": PROJECT,
    "GET /admin/projects": MANAGED,
    "GET /admin/projects/new": MANAGED,
    "POST /admin/projects": MANAGED,
    "GET /admin/projects/{cid}": PROJECT,
    "GET /admin/projects/{cid}/members": PROJECT,
    "GET /admin/projects/{cid}/members/invite": PROJECT,
    "POST /admin/projects/{cid}/members/invite": PROJECT,
    "POST /admin/projects/{cid}/invitation-links/{link_id}/revoke": PROJECT,
    "GET /admin/projects/{cid}/members/{email}/access": PROJECT,
    "POST /admin/projects/{cid}/members/{email}/access": PROJECT,
    "GET /admin/projects/{cid}/absences": PROJECT,
    "POST /admin/projects/{cid}/absences": PROJECT,
    "POST /admin/projects/{cid}/absences/{aid}/edit": PROJECT,
    "POST /admin/projects/{cid}/absences/{aid}/delete": PROJECT,
    "GET /admin/projects/{cid}/settings": PROJECT,
    "POST /admin/projects/{cid}/settings": PROJECT,
    "GET /admin/projects/{cid}/delete": PROJECT,
    "POST /admin/projects/{cid}/delete": PROJECT,
    "POST /admin/projects/{cid}/archive": PROJECT,
    "POST /admin/projects/{cid}/restore": PROJECT,
    "GET /admin": MANAGED,
    # ---- app.routes_q9
    "GET /admin/projects/{cid}/questionnaires": PROJECT,
    "GET /admin/stages/{sid}/delete": PROJECT,
    "GET /admin/stages/{sid}/archive": PROJECT,
    "POST /admin/stages/{sid}/archive": PROJECT,
    "POST /admin/stages/{sid}/restore": PROJECT,
    "GET /admin/stages/{sid}/duplicate/check": PROJECT,
    "POST /admin/stages/{sid}/duplicate": PROJECT,
    "GET /admin/projects/{cid}/questionnaires/new": PROJECT,
    "POST /admin/projects/{cid}/questionnaires": PROJECT,
    "POST /admin/projects/{cid}/questionnaires/new": PROJECT,
    "GET /admin/stages/{sid}/wizard/{step}": PROJECT,
    "GET /admin/stages/{sid}/setup/{step}": PROJECT,
    "POST /admin/stages/{sid}/wizard/{step}": PROJECT,
    "POST /admin/stages/{sid}/setup/{step}": PROJECT,
    "GET /admin/stages/{sid}": PROJECT,
    "POST /admin/stages/{sid}/heading": PROJECT,
    "POST /admin/stages/{sid}/manual": PROJECT,
    "POST /admin/stages/{sid}/launch": PROJECT,
    "POST /admin/stages/{sid}/structure": PROJECT,
    "POST /admin/stages/{sid}/structure/delete": PROJECT,
    "POST /admin/questions/{qid}/move-to": PROJECT,
    "GET /admin/stages/{sid}/reuse": PROJECT,
    "POST /admin/stages/{sid}/reuse": PROJECT,
    "POST /admin/stages/{sid}/reuse/{batch}/undo": PROJECT,
    "GET /admin/projects/{cid}/questionnaires/structure": PROJECT,
    "GET /admin/projects/{cid}/questionnaire-structure": PROJECT,
    "GET /admin/projects/{cid}/questionnaire-structure/{kind}/{item_id}": PROJECT,
    "POST /admin/projects/{cid}/questionnaire-structure/{kind}/{item_id}": PROJECT,
    # ---- app.routes_trends9
    "GET /admin/projects/{cid}/charts": PROJECT,
    "GET /reader/charts": SELF,
    "GET /projects/{cid}/dynamics.csv": PROJECT,
    "POST /projects/{cid}/dynamics/views": PROJECT,
    "POST /projects/{cid}/dynamics/views/{vid}/overwrite": PROJECT,
    "POST /projects/{cid}/dynamics/views/{vid}/rename": PROJECT,
    "POST /projects/{cid}/dynamics/views/{vid}/delete": PROJECT,
    "POST /projects/{cid}/dynamics/views/{vid}/default": PROJECT,
    "POST /projects/{cid}/dynamics/views/{vid}/pin": PROJECT,
    # ---- app.routes_user9
    "GET /": SELF,
    "GET /projects": SELF,
    "GET /fill": SELF,
    "GET /student": SELF,
    "GET /parent": SELF,
    "POST /fill/{sid}/no-lesson": PROJECT,
    "POST /fill/{sid}/no-lesson/undo": PROJECT,
    "GET /fill/{sid}": PROJECT,
    "POST /fill/{sid}": PROJECT,
    "GET /entries": SELF,
    "GET /entries/{entry_id}/saved": PROJECT,
    "GET /entries/{entry_id}/view": PROJECT,
    "GET /entries/{entry_id}/edit": PROJECT,
    "POST /entries/{entry_id}": PROJECT,
    "GET /absences": SELF,
    "POST /absences": SELF,
    "GET /absences/{aid}/edit": PROJECT,
    "POST /absences/{aid}": PROJECT,
    "POST /absences/{aid}/delete": PROJECT,
    "GET /reader": SELF,
    "GET /reader/entries": SELF,
    "GET /reader/entries.csv": SELF,
    # ---- app.join_links (unguessable project-scoped token; public pages expose no student data)
    "GET /join/{token}": PUBLIC,
    "POST /join/{token}": PUBLIC,
    "POST /join/{token}/google": PUBLIC,
    # ---- baltcore_auth.routes
    "GET /auth/login": PUBLIC,
    "POST /auth/login": PUBLIC,
    "POST /auth/logout": SELF,
    "GET /auth/google": PUBLIC,
    "GET /auth/callback": PUBLIC,
    "GET /auth/invite/{token}": PUBLIC,
    "GET /auth/invite": PUBLIC,
    "POST /auth/invite": PUBLIC,
    "GET /auth/reset/{token}": PUBLIC,
    "GET /auth/reset": PUBLIC,
    "POST /auth/reset": PUBLIC,
    "GET /auth/forgot": PUBLIC,
    "POST /auth/forgot": PUBLIC,
    "GET /auth/signup": PUBLIC,
    "POST /auth/signup": PUBLIC,
    "GET /auth/verify/{token}": PUBLIC,
    "GET /auth/verify": PUBLIC,
    "POST /auth/verify": PUBLIC,
    "GET /auth/account": SELF,
    "POST /auth/account": SELF,
    "GET /auth/altcha/challenge": PUBLIC,
    "GET /auth/static/{path:path}": PUBLIC,
    "HEAD /auth/static/{path:path}": PUBLIC,
    # ---- app.routes_admin7
    "GET /admin/students": MANAGED,
    "GET /admin/students/new": MANAGED,
    "POST /admin/students/new": MANAGED,
    "GET /admin/students/{student_id}": PROJECT,
    "POST /admin/students/{student_id}": PROJECT,
    "GET /admin/projects/{cid}/members/{email}/role": PROJECT,
    "POST /admin/projects/{cid}/members/{email}/role": PROJECT,
    "POST /admin/projects/{cid}/members/access": PROJECT,
    "POST /admin/projects/{cid}/members/{email}/subjects": PROJECT,
    "POST /admin/projects/{cid}/members/{email}/resend": PROJECT,
    "POST /admin/projects/{cid}/members/{email}/remove": PROJECT,
    "POST /admin/projects/{cid}/members/recipients": PROJECT,
    "POST /admin/projects/{cid}/members/recipients/{rid}/delete": PROJECT,
    "POST /admin/projects/{cid}/settings/test-mail": PROJECT,
    "GET /admin/projects/{cid}/copy": PROJECT,
    "POST /admin/projects/{cid}/copy": PROJECT,
    "GET /admin/users": OWNER,
    "POST /admin/users/{account_id}": OWNER,
    "POST /admin/users/{account_id}/block": OWNER,
    "POST /admin/users/{account_id}/unblock": OWNER,
    "POST /admin/users/{account_id}/resend": OWNER,
    "POST /admin/settings/domains": OWNER,
    "GET /admin/owner/transfer": OWNER,
    "POST /admin/owner/transfer": OWNER,
    # ---- app.routes_admin5
    "GET /admin/projects/{cid}/edit": PROJECT,
    "POST /admin/projects/{cid}": PROJECT,
    "GET /admin/projects/{cid}/cancel": PROJECT,
    "POST /admin/projects/{cid}/cancel": PROJECT,
    "GET /admin/projects/{cid}/schedule": PROJECT,
    "POST /admin/projects/{cid}/schedule": PROJECT,
    "POST /admin/projects/{cid}/final-thanks": PROJECT,
    "GET /admin/projects/{cid}/stages/new": PROJECT,
    "POST /admin/projects/{cid}/stages": PROJECT,
    "POST /admin/stages/{sid}": PROJECT,
    "POST /admin/stages/{sid}/schedule": PROJECT,
    "POST /admin/stages/{sid}/delete": PROJECT,
    "POST /admin/questions/{qid}/visibility": PROJECT,
    "GET /admin/stages/{sid}/preview": PROJECT,
    "GET /admin/stages/{sid}/preview/frame": PROJECT,
    "POST /admin/stages/{sid}/preview/frame": PROJECT,
    "GET /admin/questions": MANAGED,
    "GET /admin/questions/new": MANAGED,
    "GET /admin/questions/preview": MANAGED,
    "GET /admin/export.csv": MANAGED,
    "GET /admin/export.xlsx": MANAGED,
    "GET /admin/teachers": OWNER,
    "POST /admin/teachers/{email}/subjects": OWNER,
    "POST /admin/teachers/invite": OWNER,
    "GET /admin/teachers/{account_id}/role": OWNER,
    "POST /admin/teachers/{account_id}/role": OWNER,
    "GET /admin/teachers/{account_id}/admin": OWNER,
    "POST /admin/teachers/{account_id}/admin": OWNER,
    "GET /admin/teachers/{account_id}/admin/remove": OWNER,
    "POST /admin/teachers/{account_id}/admin/remove": OWNER,
    "POST /admin/teachers/{account_id}/resend": OWNER,
    "POST /admin/teachers/{account_id}/link": OWNER,
    "GET /admin/settings": OWNER,
    "POST /admin/settings/holidays": OWNER,
    "POST /admin/settings/holidays/{sid}/rename": OWNER,
    "POST /admin/settings/holidays/{sid}/delete": OWNER,
    "POST /admin/settings/holidays/{sid}/periods": OWNER,
    "POST /admin/settings/holidays/{sid}/periods/{pid}": OWNER,
    "POST /admin/settings/holidays/{sid}/periods/{pid}/delete": OWNER,
    "GET /admin/absences": MANAGED,
    "POST /admin/absences": MANAGED,
    "POST /admin/absences/{aid}/delete": PROJECT,
    "POST /admin/settings/label": OWNER,
    "POST /admin/settings/recipients": OWNER,
    "POST /admin/settings/test-mail": OWNER,
    "POST /admin/settings/lists/{kind}": OWNER,
    "POST /admin/settings/lists/{kind}/{item_id}/move": OWNER,
    "POST /admin/settings/lists/{kind}/{item_id}/visibility": OWNER,
    # ---- app.routes_user7
    "POST /account/backup-password": SELF,
    # ---- app.routes_user5
    "GET /entries/new": SELF,
    "POST /account/preferences": SELF,
    # ---- app.main
    "GET /healthz": PUBLIC,
    "HEAD /healthz": PUBLIC,
    "GET /privacy": PUBLIC,
    "GET /lang/{code}": PUBLIC,
    "GET /login": PUBLIC,
    "GET /entries/{entry_id}/delete": PROJECT,
    "POST /entries/{entry_id}/delete": PROJECT,
    "POST /admin/teachers/{account_id}/block": OWNER,
    "POST /admin/teachers/{account_id}/unblock": OWNER,
    "GET /admin/questions/preview/frame": MANAGED,
    "POST /admin/questions/preview/frame": MANAGED,
    "POST /admin/questions": MANAGED,
    "POST /admin/settings/login": OWNER,
    "POST /admin/settings/recipients/{recipient_id}/delete": OWNER,
}

PUBLIC_PARAMS = {"token", "code", "path"}


def _params(path: str) -> set[str]:
    return set(re.findall(r"\{([^}:]+)", path))


def test_every_registered_route_has_a_reviewed_round7c_isolation_rule(app):
    """Every served route, including those inside included routers, has a reviewed rule."""
    inventory = route_inventory(app)
    served = set(inventory.rows())
    assert len(served) == len(inventory.served), "one handler per served method + path"
    missing = sorted(served - set(ISOLATION_RULES))
    stale = sorted(set(ISOLATION_RULES) - served)
    assert not missing and not stale, {"served without a reviewed rule": missing,
                                       "rule for a route that is not served": stale}
    for row, rule in ISOLATION_RULES.items():
        params = _params(row.split(" ", 1)[1])
        if rule == PUBLIC:
            assert params <= PUBLIC_PARAMS, row
        elif rule in (SELF, MANAGED):
            assert not params, f"{row}: an identifier in the path needs the PROJECT or OWNER rule"
        elif rule == PROJECT:
            assert params, row
        else:
            assert rule == OWNER, row
    # Information for clean-up work, never a pass/fail condition: shadowed handlers are dead code.
    print("shadowed handlers:\n" + format_shadowed(inventory))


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

    old_management_list = client.get("/admin/projects")
    assert old_management_list.status_code == 303
    assert old_management_list.headers["location"] == "/projects"
    cards = client.get("/projects")
    assert cards.status_code == 200 and "Gestion :" not in cards.text


def _b_scoped_world(db):
    """Project A (callers) and project B (owner of every identifier the probe uses)."""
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
        "reader": "reader.a@school.demo.edu", "parent": "parent.a@example.org",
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
    category_b = QuestionCategory(project_id=project_b.id, labels={"fr": marker})
    view_b = SavedChartView(project_id=project_b.id, owner_email=emails["b_member"], name=marker,
                            shared=True, params={})
    # Global (owner-only) rows: real ids, so a 404 cannot hide a missing guard.
    series = HolidaySeries(name="Probe holidays")
    subject = ListItem(kind="subject", labels={"fr": "Probe subject"}, position=99)
    legacy_recipient = NotifyRecipient(email="legacy.notify@school.demo.edu", lang="fr")
    db.add_all([entry_b, absence_b, recipient_b, category_b, view_b, series, subject, legacy_recipient])
    db.flush()
    period = HolidayPeriod(series_id=series.id, name={"fr": "Probe"}, start=date(2027, 2, 1),
                           end=date(2027, 2, 5))
    # Subjects of B's teacher (global and in B), so a write through a foreign route is visible.
    db.add_all([AccountSubject(email=emails["b_member"], subject_id=subject.id, position=1),
                ProjectTeacherSubject(project_id=project_b.id, email=emails["b_member"],
                                      subject_id=subject.id, position=1)])
    batch_b = Setting(key=f"reuse10.batch.{stage_b.id}",
                      value=json.dumps({"stage": stage_b.id, "copies": []}))
    db.add_all([period, batch_b])
    db.commit()
    b_account = db.query(Account).filter(Account.email == emails["b_member"]).one()
    values = {
        "cid": project_b.id, "student_id": student_b.id, "sid": stage_b.id,
        "qid": question_b.id, "question_id": question_b.id, "entry_id": entry_b.id,
        "aid": absence_b.id, "rid": recipient_b.id, "account_id": b_account.id,
        "email": quote(emails["b_member"], safe=""), "vid": view_b.id, "batch": stage_b.id,
        "kind": "category", "item_id": category_b.id, "step": "1",
        "recipient_id": legacy_recipient.id, "link_id": 1,
    }
    # Same parameter name, other meaning under the global settings pages.
    overrides = {
        "/admin/settings/holidays/": {"sid": series.id, "pid": period.id},
        "/admin/settings/lists/": {"kind": "subject", "item_id": subject.id},
    }
    return marker, emails, project_a, project_b, values, overrides


def _concrete(path: str, values: dict, overrides: dict) -> str:
    chosen = dict(values)
    for prefix, extra in overrides.items():
        if path.startswith(prefix):
            chosen.update(extra)
    for key, value in chosen.items():
        path = path.replace(f"{{{key}}}", str(value))
    assert "{" not in path, f"no probe value for a parameter of {path}: add one to the probe"
    return path


def _fingerprint(app) -> dict[str, list]:
    """Every row of every table, to tell a refusal-by-redirect from a write."""
    engine = app.state.sessionmaker.kw["bind"]
    with engine.connect() as conn:
        return {table: sorted(map(repr, conn.execute(text(f'SELECT * FROM "{table}"')).all()))
                for table in sa_inspect(conn).get_table_names()}


def _send(client, method: str, path: str, token: str):
    if method == "GET":
        return client.get(path, follow_redirects=False)
    assert method == "POST", (method, path)
    # A valid CSRF token, so the request reaches the route's own access check.
    return client.post(path, data={"csrf_token": token}, follow_redirects=False)


def _audit_max(app) -> int:
    with app.state.sessionmaker.kw["bind"].connect() as conn:
        return int(conn.execute(text("SELECT COALESCE(MAX(id), 0) FROM audit_events")).scalar())


def _audit_results_since(app, since: int) -> list[str]:
    with app.state.sessionmaker.kw["bind"].connect() as conn:
        return [row[0] for row in conn.execute(
            text("SELECT result FROM audit_events WHERE id > :since ORDER BY id"), {"since": since})]


def _probe(app, client, who, route, path, token, marker) -> list[tuple]:
    """Refused = 403/404, or a redirect that changed nothing (a form error sent back to the
    caller's own page); never B's data in the body or in the redirect target."""
    before = _fingerprint(app) if route.method == "POST" else None
    audit_since = _audit_max(app) if route.method == "POST" else 0
    response = _send(client, route.method, path, token)
    location = response.headers.get("location") or ""
    leaked = marker in response.text or marker in location
    changed = []
    if before is not None:
        after = _fingerprint(app)
        changed = sorted(table for table in after if after[table] != before.get(table))
        # Round 16: a refused action is itself recorded in the activity log; those new rows are the only write
        # allowed, earlier rows stay untouched, and every new row's result column must be "denied".
        if "audit_events" in changed:
            results = _audit_results_since(app, audit_since)
            kept = set(before.get("audit_events", [])) <= set(after["audit_events"])
            if results and kept and all(result == "denied" for result in results):
                changed.remove("audit_events")
    refused = response.status_code in (403, 404) or (response.status_code == 303 and not changed)
    if refused and not leaked and not changed:
        return []
    return [(who, route.row, route.handler, response.status_code, location,
             "B data in response" if leaked else "", f"tables written: {changed}" if changed else "")]


def test_every_b_scoped_identifier_route_rejects_all_nonowners(app, new_client, login, db):
    marker, emails, project_a, project_b, values, overrides = _b_scoped_world(db)
    inventory = route_inventory(app)
    scoped_routes = [route for route in inventory.served
                     if ISOLATION_RULES.get(route.row) in (PROJECT, OWNER) and _params(route.path)
                     and route.method != "HEAD"]
    assert len(scoped_routes) >= 100, len(scoped_routes)
    # Nested identifiers under the caller's own project must still belong to that project.
    nested = [route for route in scoped_routes
              if "{cid}" in route.path and _params(route.path) - {"cid"}]
    assert nested
    failures = []
    for key in ("admin", "teacher", "reader", "parent", "none"):
        client = client_for(new_client, login, emails[key])
        token = csrf(client)
        for route in scoped_routes:
            path = _concrete(route.path, values, overrides)
            failures += _probe(app, client, key, route, path, token, marker)
        if key == "admin":
            for route in nested:
                path = _concrete(route.path, {**values, "cid": project_a.id}, overrides)
                failures += _probe(app, client, key + "@own-project", route, path, token, marker)

        for path in (f"/admin?project={project_b.id}",
                     f"/fill?project={project_b.id}",
                     f"/entries?project={project_b.id}",
                     f"/reader/entries?project={project_b.id}",
                     f"/reader/entries.csv?project={project_b.id}",
                     f"/reader/calendar?project={project_b.id}",
                     f"/reader/charts?project={project_b.id}",
                     f"/absences?project={project_b.id}"):
            response = client.get(path, follow_redirects=False)
            if response.status_code not in (303, 403, 404) or marker in response.text:
                failures.append((key, path, "", response.status_code,
                                 response.headers.get("location"), marker in response.text))
    assert not failures, "\n".join(map(str, failures))


def test_anonymous_posts_never_write_the_activity_log(app, new_client, db):
    """Round 16 (review 3, 13): every served POST, sent without a session and with a forged ?project= / project
    field, leaves the activity log untouched (only a failed sign-in may be recorded without a session, and these
    posts carry no address to sign in with)."""
    _marker, _emails, _project_a, project_b, values, overrides = _b_scoped_world(db)
    posts = [route for route in route_inventory(app).served if route.method == "POST"]
    assert posts
    missing = {name for route in posts for name in _params(route.path)} - set(values)
    probe_values = {**values, **{name: "probe" for name in missing}}
    client = new_client()
    since = _audit_max(app)
    statuses: dict[int, int] = {}
    for route in posts:
        path = _concrete(route.path, probe_values, overrides)
        response = client.post(f"{path}?project={project_b.id}", data={"project": str(project_b.id)},
                               follow_redirects=False)
        statuses[response.status_code] = statuses.get(response.status_code, 0) + 1
    assert sum(statuses.values()) == len(posts) and 500 not in statuses, statuses
    assert _audit_results_since(app, since) == []


def test_parent_absence_routes_never_fall_back_to_all_students(app, new_client, login, db):
    app.state.clock = lambda: datetime(2027, 1, 14, 9)
    parent = "parent.scope@example.org"
    outsider = "other.parent@example.org"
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
    assert client.get(f"/absences?project={foreign.id}").status_code == 403
    before = db.query(Absence).count()
    response = client.post("/absences", data={
        "csrf_token": csrf(client), "project": str(foreign.id),
        "start": "2027-01-15", "end": "2027-01-15", "category": "maladie",
    })
    assert response.status_code == 403 and db.query(Absence).count() == before
    response = client.post(f"/absences/{hidden.id}/delete", data={"csrf_token": csrf(client)})
    assert response.status_code == 403 and db.get(Absence, hidden.id) is not None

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
    parent, teacher = "parent.creator@example.org", "anonymous.creator@school.demo.edu"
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
    page = client.get(f"/admin/projects/{source.id}/copy")
    selector = page.text.split('id="copy-student"', 1)[1].split("</select>", 1)[0]
    assert page.status_code == 200 and "Managed C." in selector and "Forbidden C." not in selector
    response = client.post(f"/admin/projects/{source.id}/copy", data={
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
    assert listing.status_code == 403 and marker not in listing.text
    assert client.get(f"/fill/{stage.id}").status_code == 403
    assert client.get(f"/entries/{entry.id}/edit").status_code == 403

