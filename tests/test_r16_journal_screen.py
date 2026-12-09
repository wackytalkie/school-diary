"""Round 16 (w4): the Activity log screen, rendered on the approved mockup's own data set.

The mockup (docs/round16/mock/journal*.html, branch r16-mock) was approved as is on 09.12. Its data set
(journal-data.json) is seeded below with w1's real action codes; ``MOCKUP`` holds, literally, what the mockup pages
show for that data (extracted once from the mockup HTML with :func:`page_model`, see the answer file). The tests
render the real screen and compare it with those literals: same rows, order, day headings, texts, open row,
filters, pager and Archive.

Deliberate differences from the mockup (both named in the brief or the answer):
* e-mail addresses are wrapped so they never break inside (the mockup's 390 px flaw) - text is unchanged;
* date ranges use the app's one date family (datefmt): "10 Nov–9 Dec 2026", the mockup wrote "10 Nov – 9 Dec 2026".
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from html.parser import HTMLParser

import pytest
from sqlalchemy import select, text

from app import audit
from app.config import PROJECT_ROOT, Settings
from app.db import Absence, Campaign, InvitationLink, ProjectMember, Stage, Student

OWNER = "owner@example.org"
CAMILLE = "camille.martin@example.org"
TODAY_UTC = datetime(2026, 12, 9, 10, 0)          # Wednesday 9 December 2026, 12:00 in Vilnius

# --------------------------------------------------------------------------- a small DOM for comparisons

VOID = {"input", "br", "img", "meta", "link", "hr", "source", "path", "rect", "circle", "line"}


class _Node:
    def __init__(self, tag, attrs, parent=None):
        self.tag, self.attrs, self.parent, self.children = tag, dict(attrs), parent, []

    @property
    def classes(self):
        return (self.attrs.get("class") or "").split()

    def text(self) -> str:
        parts = []
        for child in self.children:
            parts.append(child if isinstance(child, str) else child.text())
        return re.sub(r"\s+", " ", "".join(parts)).strip()

    def all(self, pred):
        for child in self.children:
            if isinstance(child, _Node):
                if pred(child):
                    yield child
                yield from child.all(pred)

    def first(self, pred):
        return next(self.all(pred), None)

    def cls(self, name):
        return self.first(lambda n: name in n.classes)


class _Builder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root", {})
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs, self.cur)
        self.cur.children.append(node)
        if tag not in VOID:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        self.cur.children.append(_Node(tag, attrs, self.cur))

    def handle_endtag(self, tag):
        node = self.cur
        while node is not self.root and node.tag != tag:
            node = node.parent
        if node is not self.root:
            self.cur = node.parent

    def handle_data(self, data):
        self.cur.children.append(data)


def dom(html: str) -> _Node:
    builder = _Builder()
    builder.feed(html)
    return builder.root


def page_model(html: str) -> dict:
    """What a person sees on an Activity log page, as plain data (works on the mockup and on the real page)."""
    root = dom(html)
    main = root.first(lambda n: n.tag == "main")
    tabs = root.first(lambda n: "tabs-row" in n.classes)
    head = main.cls("page-head9")
    export = head.first(lambda n: "btn" in n.classes)
    form = main.cls("a9-summary-filters")
    selects = {}
    for label in ("log-period", "log-person", "log-project", "log-group"):
        select_node = form.first(lambda n, label=label: n.tag == "select" and n.attrs.get("id") == label)
        options = list(select_node.all(lambda n: n.tag == "option"))
        selects[label] = {"options": [o.text() for o in options],
                          "selected": [o.text() for o in options if "selected" in o.attrs]}
    failures = form.first(lambda n: n.tag == "input" and n.attrs.get("name") == "failures")
    result = form.cls("a9-filter-result")
    log = main.cls("r16-log")
    days = []
    events = {}
    for node in log.all(lambda n: "r16-day" in n.classes or "r16-ev" in n.classes):
        if "r16-day" in node.classes:
            days.append([node.text(), []])
            continue
        ev_id = int(node.attrs["id"].split("-")[1])
        days[-1][1].append(ev_id)
        details = node.first(lambda n: n.tag == "details")
        who = node.cls("r16-who")
        what = node.cls("r16-what")
        obj = node.cls("r16-obj")
        badge = node.cls("badge")
        facts = node.cls("r16-facts")
        pairs, label = [], None
        for child in facts.children:
            if isinstance(child, _Node) and child.tag == "dt":
                label = child.text()
            elif isinstance(child, _Node) and child.tag == "dd":
                pairs.append((label, child.text()))
        changes = [tuple(li.first(lambda n, c=c: c in n.classes).text()
                         for c in ("r16-field", "r16-old", "r16-new"))
                   for li in facts.all(lambda n: n.tag == "li")]
        events[ev_id] = {
            "open": "open" in details.attrs,
            "time": node.first(lambda n: n.tag == "time").text(),
            "who": who.first(lambda n: n.tag == "strong").text(),
            "who_sub": (who.first(lambda n: n.tag == "small") or _Node("x", {})).text(),
            "system": "r16-sys" in (who.cls("a9-avatar").classes),
            "title": what.first(lambda n: n.tag == "strong").text(),
            "sub": (what.first(lambda n: n.tag == "small") or _Node("x", {})).text(),
            "object": obj.text(), "object_link": obj.tag == "a",
            "project": node.cls("r16-proj").text(),
            "badge": (badge.classes[1], badge.text()),
            "facts": pairs, "changes": changes,
            "links_in_detail": [a.text() for a in facts.all(lambda n: n.tag == "a")],
        }
    empty = log.cls("a9-empty-results")
    pager = main.cls("r16-pager")
    archive = main.cls("r16-archive")
    return {
        "tabs": [a.text() for a in tabs.all(lambda n: n.tag == "a")],
        "current_tab": [a.text() for a in tabs.all(lambda n: n.attrs.get("aria-current") == "page")],
        "crumbs": main.cls("a9-crumbs").text(),
        "title": head.first(lambda n: n.tag == "h1").text(),
        "subtitle": head.first(lambda n: n.tag == "p").text(),
        "export": (export.text(), "link" if export.tag == "a" else "disabled"),
        "selects": selects,
        "failures_checked": "checked" in failures.attrs,
        "filter_buttons": [b.text() for b in form.cls("a9-filter-actions").all(lambda n: "btn" in n.classes)],
        "count": result.first(lambda n: n.tag == "strong").text(),
        "summary": result.first(lambda n: n.tag == "span").text(),
        "cols": [s.text() for s in (log.cls("r16-cols") or _Node("x", {})).all(lambda n: n.tag == "span")],
        "days": days,
        "events": events,
        "empty": [empty.first(lambda n: n.tag == t).text() for t in ("h2", "p", "a")] if empty else None,
        "pager": [c.text() for c in pager.children if isinstance(c, _Node)] if pager else None,
        "pager_links": [c.tag == "a" for c in pager.children if isinstance(c, _Node)] if pager else None,
        "archive": None if archive is None else {
            "title": archive.first(lambda n: n.tag == "h2").text(),
            "text": archive.first(lambda n: n.tag == "p").text(),
            "rows": [[row.first(lambda n: n.tag == "strong").text(), row.first(lambda n: n.tag == "span").text(),
                      row.cls("badge").text(), row.cls("btn").text()]
                     for row in archive.all(lambda n: "a10-life-row" in n.classes)]},
    }


# --------------------------------------------------------------------------- the mockup's data set (w1 codes)

PEOPLE = {
    OWNER: "Olivia Owner", CAMILLE: "Camille Martin", "alice.maths@example.org": "Alice Mercier",
    "benoit.francais@example.org": "Benoît Laurent", "dana.parent@example.org": "Dana Parent",
    "sam.student@example.org": "Sam Student", "robin.reader@example.org": "Robin Reader",
    "jordan.new@example.org": "Jordan New", "kim.teacher@example.org": "Kim Teacher",
}
DANA, SAM, ROBIN, JORDAN = ("dana.parent@example.org", "sam.student@example.org", "robin.reader@example.org",
                            "jordan.new@example.org")

# journal-data.json -> events, with w1's action codes / object types / meta keys where w1 has them
# (stage.update -> questionnaire.changed, frequency -> periodicity, project_admin -> is_admin, period -> period_key,
# invite_link -> invitation_link, global_settings -> settings, entry_id -> the answer's object_id, ...).
# Keys w1 does not produce (reason, by_kind, export rows/filter, absence days) are kept: the screen shows them when
# present. MOCK_CODE is the mockup's own code, kept for the record.
EVENTS = [
    dict(id=1026, at="2026-12-09T07:14:07", actor=CAMILLE, action="questionnaire.changed", mock="stage.update",
         object_type="questionnaire", object_id=31, label="End-of-term review", project=1,
         changes={"periodicity": ["daily", "once"],
                  "schedule": ["Every day from 8 Dec, opens 16:00", "Once, 8–20 Dec 2026"]}),
    dict(id=1025, at="2026-12-09T07:02:41", actor=DANA, action="answer.submitted", mock="entry.submit",
         object_type="answer", object_id=405, label="Parent daily questionnaire", project=1,
         meta={"questionnaire_id": 12, "period_key": "2026-12-09"}),
    dict(id=1024, at="2026-12-09T06:57:12", actor=DANA, action="auth.login", mock="auth.login",
         ip="203.0.113.24", meta={"method": "password"}),
    dict(id=1023, at="2026-12-09T06:55:48", actor=DANA, action="auth.login_failed", mock="auth.login_failed",
         result="denied", ip="203.0.113.24", meta={"method": "password", "reason": "wrong_password"}),
    dict(id=1022, at="2026-12-09T05:00:03", actor=None, action="system.mail_run", mock="scheduler.mail_run",
         object_type="scheduler",
         meta={"planned": 17, "attempted": 17, "sent": 17, "failed": 0,
               "by_kind": {"reminder": 14, "missed_period": 3}}),
    dict(id=1021, at="2026-12-08T16:40:22", actor=OWNER, action="data.export_csv", mock="export.csv",
         object_type="export", label="Submissions, 1–8 Dec 2026", project=1,
         meta={"format": "CSV", "what": "submissions", "rows": 37, "filter": "1–8 Dec 2026 · All questionnaires"}),
    dict(id=1020, at="2026-12-08T15:25:30", actor=CAMILLE, action="access.role_changed", mock="member.role_change",
         object_type="member", object_id=ROBIN, label="Robin Reader", project=1,
         changes={"role": ["reader", "teacher"]}),
    dict(id=1019, at="2026-12-08T14:12:05", actor="alice.maths@example.org", action="answer.no_lesson",
         mock="entry.no_lesson", object_type="questionnaire", object_id=13, label="Teacher lesson questionnaire",
         project=1, meta={"period_key": "2026-12-08"}),
    dict(id=1018, at="2026-12-08T12:03:51", actor=JORDAN, action="access.invitation_joined", mock="member.join_link",
         object_type="invitation_link", object_id=7, label="Teacher invitation link", project=3,
         meta={"role": "teacher"}),
    dict(id=1017, at="2026-12-08T09:47:19", actor=CAMILLE, action="access.invitation_sent", mock="member.invite",
         object_type="member", object_id=JORDAN, label=JORDAN, project=3, meta={"role": "teacher"}),
    dict(id=1016, at="2026-12-08T09:40:02", actor=CAMILLE, action="auth.login", mock="auth.login",
         ip="192.0.2.55", meta={"method": "google"}),
    dict(id=1015, at="2026-12-07T19:30:44", actor=DANA, action="absence.recorded", mock="absence.create",
         object_type="absence", object_id=57, label="Alex M.", project=1,
         meta={"start": "2026-12-07", "end": "2026-12-08"}),
    dict(id=1014, at="2026-12-07T17:05:10", actor="benoit.francais@example.org", action="answer.edited",
         mock="entry.edit", object_type="answer", object_id=398, label="Teacher lesson questionnaire", project=1,
         meta={"questionnaire_id": 13, "period_key": "2026-12-07"}),
    dict(id=1013, at="2026-12-07T08:20:36", actor=OWNER, action="settings.global_changed", mock="settings.update",
         object_type="settings", label="Global settings",
         changes={"school_holidays": [None, "Winter break 21 Dec – 4 Jan"]}),
    dict(id=1012, at="2026-12-06T20:41:09", actor=SAM, action="answer.submitted", mock="entry.submit",
         object_type="answer", object_id=402, label="Student weekly check-in", project=1,
         meta={"questionnaire_id": 14, "period_key": "2026-W49"}),
    dict(id=1011, at="2026-12-06T13:30:00", actor=CAMILLE, action="questionnaire.launched", mock="stage.launch",
         object_type="questionnaire", object_id=31, label="End-of-term review", project=1),
    dict(id=1010, at="2026-12-05T10:10:27", actor=CAMILLE, action="questionnaire.created", mock="stage.create",
         object_type="questionnaire", object_id=31, label="End-of-term review", project=1),
    dict(id=1009, at="2026-12-05T07:00:58", actor=OWNER, action="project.changed", mock="project.update",
         object_type="project", object_id=2, label="Demo — term monitoring", project=2,
         changes={"end_date": ["2026-12-18", "2027-01-22"]}),
    dict(id=1008, at="2026-12-04T14:20:15", actor=ROBIN, action="data.export_csv", mock="export.csv",
         object_type="export", label="Trends, all questionnaires", project=1,
         meta={"format": "CSV", "what": "trends", "rows": 64}),
    dict(id=1007, at="2026-12-04T05:00:04", actor=None, action="system.mail_run", mock="scheduler.mail_run",
         object_type="scheduler", result="error",
         meta={"planned": 14, "attempted": 14, "sent": 12, "failed": 2,
               "by_kind": {"reminder": 10, "missed_period": 3, "thanks": 1}}),
    dict(id=1006, at="2026-12-03T16:02:33", actor=CAMILLE, action="project.changed", mock="project.update",
         object_type="project", object_id=2, label="Demo — term monitoring", project=2, result="denied",
         meta={"reason": "not_project_admin"}),
    dict(id=1005, at="2026-12-03T06:30:12", actor=DANA, action="auth.password_reset_requested",
         mock="auth.password_reset_requested"),
    dict(id=1004, at="2026-12-02T15:44:50", actor=OWNER, action="access.permissions_changed", mock="member.admin_add",
         object_type="member", object_id=CAMILLE, label="Camille Martin", project=3,
         changes={"is_admin": [False, True]}),
    dict(id=1003, at="2026-12-01T08:05:21", actor=OWNER, action="access.member_removed", mock="member.remove",
         object_type="member", object_id="kim.teacher@example.org", label="Kim Teacher", project=2,
         changes={"role": ["teacher", None]}),
    dict(id=1002, at="2026-11-30T18:15:40", actor=SAM, action="auth.login", mock="auth.login",
         ip="198.51.100.7", meta={"method": "invite_link"}),
    dict(id=1001, at="2026-11-29T04:00:09", actor=None, action="system.startup", mock="app.startup",
         object_type="application", label="v9.16.0",
         meta={"version": "v9.16.0", "migrations_applied": {"schema_r16": ["audit_events"]}}),
]
CODE = {e["id"]: e["action"] for e in EVENTS}
ARCHIVES = (("2025-11", 41984), ("2025-10", 53248), ("2025-09", 37888))


@pytest.fixture
def settings(tmp_path, templates_dir) -> Settings:
    return Settings(google_client_id="test-client-id", google_client_secret="test-client-secret",
                    secret_key="test-secret-key", site_name="Journal de suivi", base_url="http://testserver",
                    allowed_domain="example.org", admin_emails=frozenset({OWNER}),
                    student_label="Alex Martin, 4ème", database_path=str(tmp_path / "diary.db"),
                    questions_path=str(PROJECT_ROOT / "questions.yaml"), cookie_secure=False,
                    timezone="Europe/Vilnius", mail_from_name="Journal de suivi", templates_dir=templates_dir,
                    scheduler_enabled=False)


def _seed_objects(db):
    from baltcore_auth import Account
    for email, name in PEOPLE.items():
        if db.scalar(select(Account).where(Account.email == email)) is None:
            db.add(Account(email=email, name=name, lang="en", status="active", created_at=datetime(2026, 1, 1)))
    first = db.get(Campaign, 1)
    first.name = {"en": "Follow-up diary", "fr": "Journal de suivi", "lt": "Stebėjimo dienoraštis"}
    first.is_legacy, first.status = False, "running"
    db.add_all([Student(id=2, name="Émile Dupont", class_label="5e"), Student(id=3, name="Lina Kaya",
                                                                                class_label="3e")])
    db.flush()
    db.add_all([
        Campaign(id=2, name={"en": "Demo — term monitoring", "fr": "Démo — suivi du trimestre",
                             "lt": "Demo — trimestro stebėsena"}, status="running", student_id=2,
                 start_date=date(2026, 9, 1)),
        Campaign(id=3, name={"en": "Reading support", "fr": "Soutien en lecture", "lt": "Skaitymo pagalba"},
                 status="running", student_id=3, start_date=date(2026, 9, 1))])
    db.flush()
    for sid, name in ((12, "Parent daily questionnaire"), (13, "Teacher lesson questionnaire"),
                      (14, "Student weekly check-in"), (31, "End-of-term review")):
        db.add(Stage(id=sid, campaign_id=1, name={"en": name, "fr": name, "lt": name}, periodicity="daily",
                     start_date=date(2026, 9, 1), end_date=date(2027, 6, 30)))
    for pid, email, role, admin in ((1, CAMILLE, "teacher", True), (1, "alice.maths@example.org", "teacher", False),
                                    (1, "benoit.francais@example.org", "teacher", False), (1, DANA, "parent", False),
                                    (1, SAM, "student", False), (1, ROBIN, "teacher", False),
                                    (2, "pat.teacher@example.org", "teacher", False),
                                    (3, CAMILLE, "teacher", True), (3, JORDAN, "teacher", False)):
        db.add(ProjectMember(project_id=pid, email=email, role=role, is_admin=admin, added_by=OWNER))
    db.add(Absence(id=57, start=date(2026, 12, 7), end=date(2026, 12, 8), category="maladie", created_by=DANA,
                   created_by_role="parent", student_id=1))
    db.add(InvitationLink(id=7, project_id=3, role="teacher", token="demo-token-7", created_by=CAMILLE,
                          valid_until=datetime(2026, 12, 31)))
    db.commit()


def _seed_events(db):
    # Sign-ins of the test clients and the startup event are real audit rows; the page must show the mockup's
    # data set only. Rows are append-only through the ORM, so the fixture clears them with SQL.
    db.execute(text("DELETE FROM audit_events"))
    for e in EVENTS:
        row = audit.record(db, e["action"], actor_email=e["actor"], actor_kind="user" if e["actor"] else "system",
                           object_type=e.get("object_type"), object_id=e.get("object_id"),
                           object_label=e.get("label"), project_id=e.get("project"), result=e.get("result", "ok"),
                           ip=e.get("ip"), changes=e.get("changes"), meta=e.get("meta"),
                           occurred_at=datetime.fromisoformat(e["at"]))
        row.id = e["id"]
    db.commit()


def _seed_archives(settings, months=ARCHIVES, sent=True):
    folder = audit.archive_dir(settings)
    folder.mkdir(parents=True, exist_ok=True)
    for month, size in months:
        path = folder / f"audit-{month}.jsonl.gz"
        path.write_bytes(bytes(size))
        if sent:
            (folder / f"audit-{month}.jsonl.gz.sent").write_text(
                hashlib.sha256(path.read_bytes()).hexdigest() + "\n", encoding="ascii")


@pytest.fixture
def journal(app, db, new_client, login, settings):
    """Seeded app; returns {'owner': client, 'camille': client, 'alice': client} (English UI)."""
    _seed_objects(db)
    clients = {}
    for key, email in (("owner", OWNER), ("camille", CAMILLE), ("alice", "alice.maths@example.org")):
        client = new_client()
        assert login(client, email, name=PEOPLE[email]).status_code == 303
        client.cookies.set("lang", "en")
        clients[key] = client
    _seed_events(db)
    _seed_archives(settings)
    app.state.clock = lambda: TODAY_UTC
    return clients


# --------------------------------------------------------------------------- what the mockup shows (literal)

def _w(ev_id, *facts):
    """Facts with the Reference line in w1's code (the mockup printed its own proposal, e.g. stage.update)."""
    return list(facts) + [("Reference", f"{CODE[ev_id]} · #{ev_id}")]


MOCKUP_EVENTS = {
    # id: (time, who, who_sub, title, sub, object, object is a link, project, badge, detail facts)
    1026: ("09:14", "Camille Martin", "camille.martin@example.org", "Changed a questionnaire", "Frequency, schedule",
           "End-of-term review", True, "Follow-up diary", ("ok", "OK"), _w(
               1026, ("What changed", "FrequencyDaily→OnceScheduleEvery day from 8 Dec, opens 16:00→Once, 8–20 Dec 2026"),
               ("Questionnaire", "End-of-term review · Follow-up diary"),
               ("When", "Wed 9 Dec 2026, 09:14:07 (07:14:07 UTC)"))),
    1025: ("09:02", "Dana Parent", "dana.parent@example.org", "Submitted a questionnaire", "Wed 9 Dec",
           "Parent daily questionnaire", True, "Follow-up diary", ("ok", "OK"), _w(
               1025, ("Submission", "Parent daily questionnaire · Wed 9 Dec"),
               ("When", "Wed 9 Dec 2026, 09:02:41 (07:02:41 UTC)"))),
    1024: ("08:57", "Dana Parent", "dana.parent@example.org", "Signed in", "Password", "—", False, "—",
           ("ok", "OK"), _w(1024, ("Method", "Password"), ("IP address", "203.0.113.24"),
                            ("When", "Wed 9 Dec 2026, 08:57:12 (06:57:12 UTC)"))),
    1023: ("08:55", "Dana Parent", "dana.parent@example.org", "Sign-in failed", "Wrong password", "—", False, "—",
           ("rouge", "Refused"), _w(1023, ("Method", "Password"), ("Reason", "Wrong password"),
                                    ("IP address", "203.0.113.24"), ("Account", "dana.parent@example.org"),
                                    ("When", "Wed 9 Dec 2026, 08:55:48 (06:55:48 UTC)"))),
    # The mockup wrote "17 sent, 0 failed"; v9.16.1 (owner decision 09.12) shows only the non-zero parts: "17 sent".
    1022: ("07:00", "System", "Scheduler", "Sent scheduled mails", "17 sent", "—", False, "—",
           ("ok", "OK"), _w(1022, ("Mails", "14 reminders, 3 missed-period mails"), ("Result", "17 sent"),
                            ("When", "Wed 9 Dec 2026, 07:00:03 (05:00:03 UTC)"))),
    1021: ("18:40", "Olivia Owner", "owner@example.org", "Exported submissions", "CSV, 37 rows",
           "Submissions, 1–8 Dec 2026", False, "Follow-up diary", ("ok", "OK"), _w(
               1021, ("Export", "Submissions · CSV · 37 rows"), ("Filter used", "1–8 Dec 2026 · All questionnaires"),
               ("When", "Tue 8 Dec 2026, 18:40:22 (16:40:22 UTC)"))),
    1020: ("17:25", "Camille Martin", "camille.martin@example.org", "Changed a member's role", "Reader → Teacher",
           "Robin Reader", True, "Follow-up diary", ("ok", "OK"), _w(
               1020, ("What changed", "RoleReader→Teacher"), ("Member", "Robin Reader · robin.reader@example.org"),
               ("When", "Tue 8 Dec 2026, 17:25:30 (15:25:30 UTC)"))),
    1019: ("16:12", "Alice Mercier", "alice.maths@example.org", "Marked “No lesson”", "Tue 8 Dec",
           "Teacher lesson questionnaire", True, "Follow-up diary", ("ok", "OK"), _w(
               1019, ("Questionnaire", "Teacher lesson questionnaire · Tue 8 Dec"),
               ("When", "Tue 8 Dec 2026, 16:12:05 (14:12:05 UTC)"))),
    1018: ("14:03", "Jordan New", "jordan.new@example.org", "Joined by invitation link", "as Teacher",
           "Teacher invitation link", True, "Reading support", ("ok", "OK"), _w(
               1018, ("Link", "Teacher invitation link · Reading support"), ("Role", "Teacher"),
               ("When", "Tue 8 Dec 2026, 14:03:51 (12:03:51 UTC)"))),
    1017: ("11:47", "Camille Martin", "camille.martin@example.org", "Sent an invitation", "Teacher",
           "jordan.new@example.org", True, "Reading support", ("ok", "OK"), _w(
               1017, ("Invited", "jordan.new@example.org · Teacher"),
               ("When", "Tue 8 Dec 2026, 11:47:19 (09:47:19 UTC)"))),
    1016: ("11:40", "Camille Martin", "camille.martin@example.org", "Signed in", "Google", "—", False, "—",
           ("ok", "OK"), _w(1016, ("Method", "Google"), ("IP address", "192.0.2.55"),
                            ("When", "Tue 8 Dec 2026, 11:40:02 (09:40:02 UTC)"))),
    1015: ("21:30", "Dana Parent", "dana.parent@example.org", "Recorded an absence", "7–8 Dec", "Alex M.", True,
           "Follow-up diary", ("ok", "OK"), _w(1015, ("Absence", "Alex M. · 7–8 Dec 2026"),
                                               ("When", "Mon 7 Dec 2026, 21:30:44 (19:30:44 UTC)"))),
    1014: ("19:05", "Benoît Laurent", "benoit.francais@example.org", "Edited a submission", "Mon 7 Dec",
           "Teacher lesson questionnaire", True, "Follow-up diary", ("ok", "OK"), _w(
               1014, ("Submission", "Teacher lesson questionnaire · Mon 7 Dec"),
               ("When", "Mon 7 Dec 2026, 19:05:10 (17:05:10 UTC)"))),
    1013: ("10:20", "Olivia Owner", "owner@example.org", "Changed global settings", "School holidays",
           "Global settings", True, "—", ("ok", "OK"), _w(
               1013, ("What changed", "School holidays—→Winter break 21 Dec – 4 Jan"),
               ("When", "Mon 7 Dec 2026, 10:20:36 (08:20:36 UTC)"))),
    1012: ("22:41", "Sam Student", "sam.student@example.org", "Submitted a questionnaire", "Week 49",
           "Student weekly check-in", True, "Follow-up diary", ("ok", "OK"), _w(
               1012, ("Submission", "Student weekly check-in · Week 49"),
               ("When", "Sun 6 Dec 2026, 22:41:09 (20:41:09 UTC)"))),
    1011: ("15:30", "Camille Martin", "camille.martin@example.org", "Launched a questionnaire", "",
           "End-of-term review", True, "Follow-up diary", ("ok", "OK"), _w(
               1011, ("Questionnaire", "End-of-term review · Follow-up diary"),
               ("When", "Sun 6 Dec 2026, 15:30:00 (13:30:00 UTC)"))),
    1010: ("12:10", "Camille Martin", "camille.martin@example.org", "Created a questionnaire", "Draft",
           "End-of-term review", True, "Follow-up diary", ("ok", "OK"), _w(
               1010, ("Questionnaire", "End-of-term review · Follow-up diary"),
               ("When", "Sat 5 Dec 2026, 12:10:27 (10:10:27 UTC)"))),
    1009: ("09:00", "Olivia Owner", "owner@example.org", "Changed project settings", "End date",
           "Demo — term monitoring", True, "Demo — term monitoring", ("ok", "OK"), _w(
               1009, ("What changed", "End date18 Dec 2026→22 Jan 2027"),
               ("When", "Sat 5 Dec 2026, 09:00:58 (07:00:58 UTC)"))),
    1008: ("16:20", "Robin Reader", "robin.reader@example.org", "Exported trends", "CSV, 64 rows",
           "Trends, all questionnaires", False, "Follow-up diary", ("ok", "OK"), _w(
               1008, ("Export", "Trends · CSV · 64 rows"), ("When", "Fri 4 Dec 2026, 16:20:15 (14:20:15 UTC)"))),
    1007: ("07:00", "System", "Scheduler", "Sent scheduled mails", "12 sent, 2 failed", "—", False, "—",
           ("warn", "Error"), _w(1007, ("Mails", "10 reminders, 3 missed-period mails, 1 thank-you mail"),
                                 ("Result", "12 sent, 2 failed"), ("When", "Fri 4 Dec 2026, 07:00:04 (05:00:04 UTC)"))),
    1004: ("17:44", "Olivia Owner", "owner@example.org", "Made a project admin", "", "Camille Martin", True,
           "Reading support", ("ok", "OK"), _w(
               1004, ("What changed", "Project adminNo→Yes"), ("Member", "Camille Martin · camille.martin@example.org"),
               ("When", "Wed 2 Dec 2026, 17:44:50 (15:44:50 UTC)"))),
}
OWNER_PEOPLE = ["Everyone", "System", "Alice Mercier", "Benoît Laurent", "Camille Martin", "Dana Parent",
                "Jordan New", "Kim Teacher", "Olivia Owner", "Robin Reader", "Sam Student"]
PERIODS = ["Today", "Last 7 days", "Last 30 days", "Last 12 months", "Custom dates"]
OWNER_GROUPS = ["All groups", "Sign-ins", "People and access", "Questionnaires", "Submissions and absences",
                "Projects and settings", "Exports", "System"]
OWNER_DAYS = [["Today · Wednesday 9 December", [1026, 1025, 1024, 1023, 1022]],
              ["Yesterday · Tuesday 8 December", [1021, 1020, 1019, 1018, 1017, 1016]],
              ["Monday 7 December", [1015, 1014, 1013]],
              ["Sunday 6 December", [1012, 1011]],
              ["Saturday 5 December", [1010, 1009]],
              ["Friday 4 December", [1008, 1007]]]
ARCHIVE_TEXT = ("Events older than 12 months leave the list above. Each month is kept as a file and copied "
                "off-site; events leave the diary only after the copy is confirmed.")
ARCHIVE_ROWS = [["November 2025", "audit-2025-11.jsonl.gz · 41 KB", "Copied off-site", "Download"],
                ["October 2025", "audit-2025-10.jsonl.gz · 52 KB", "Copied off-site", "Download"],
                ["September 2025", "audit-2025-09.jsonl.gz · 37 KB", "Copied off-site", "Download"]]
OWNER_SUBTITLE = ("Who did what in the diary, newest first. Events stay here for 12 months, then move to the "
                  "archive below.")


def _assert_events(model, ids, open_id):
    for ev_id in ids:
        got = model["events"][ev_id]
        (time_, who, who_sub, title, sub, obj, obj_link, project, badge, facts) = MOCKUP_EVENTS[ev_id]
        assert (got["time"], got["who"], got["who_sub"], got["title"], got["sub"], got["object"],
                got["object_link"], got["project"], got["badge"], got["facts"]) == \
               (time_, who, who_sub, title, sub, obj, obj_link, project, badge, facts), ev_id
        assert got["system"] == (who == "System"), ev_id
        assert got["open"] == (ev_id == open_id), ev_id
    assert list(model["events"]) == ids


def _model(client, url="/admin/activity", **params):
    response = client.get(url, params=params)
    assert response.status_code == 200, response.text[:400]
    return page_model(response.text), response.text


# --------------------------------------------------------------------------- the pages compared with the mockup

def test_owner_page_matches_mockup_journal_html(journal):
    model, html = _model(journal["owner"], open="1026")
    assert model["tabs"] == ["Projects", "Students", "Users", "Global settings", "Activity log"]
    assert model["current_tab"] == ["Activity log"]
    assert (model["crumbs"], model["title"], model["subtitle"]) == ("Activity log", "Activity log", OWNER_SUBTITLE)
    assert model["export"] == ("Export CSV", "link")
    assert model["selects"] == {
        "log-period": {"options": PERIODS, "selected": ["Last 30 days"]},
        "log-person": {"options": OWNER_PEOPLE, "selected": ["Everyone"]},
        "log-project": {"options": ["All projects", "Follow-up diary", "Demo — term monitoring", "Reading support",
                                    "Without a project"], "selected": ["All projects"]},
        "log-group": {"options": OWNER_GROUPS, "selected": ["All groups"]}}
    assert model["failures_checked"] is False
    assert model["filter_buttons"] == ["Clear filters", "Apply"]
    assert model["count"] == "26 events"
    # Mockup: "(10 Nov – 9 Dec 2026)"; the app's date family writes ranges without spaces around the dash.
    assert model["summary"] == ("Last 30 days (10 Nov–9 Dec 2026) · Everyone · All projects · All groups · "
                                "Times in Vilnius time")
    assert model["cols"] == ["Time", "Who", "Event", "Object", "Project", "Result"]
    assert model["days"] == OWNER_DAYS
    _assert_events(model, [i for _, ids in OWNER_DAYS for i in ids], open_id=1026)
    assert model["pager"] == ["‹ Newer", "Page 1 of 2 · events 1–20 of 26", "Older ›"]
    assert model["pager_links"] == [False, False, True]
    assert model["archive"] == {"title": "Archive", "text": ARCHIVE_TEXT, "rows": ARCHIVE_ROWS}
    assert model["empty"] is None
    # CSP: no inline style or script on the page.
    assert not re.search(r"\sstyle=", html) and "<script>" not in html


class _ReferenceClasses(HTMLParser):
    """Classes in force on the "Reference" fact: the <dd> after <dt>Reference</dt> and any element inside it."""

    def __init__(self):
        super().__init__()
        self.dt, self.after_reference, self.depth = None, False, 0
        self.facts: list[list] = []         # [text, classes] per Reference <dd>

    def handle_starttag(self, tag, attrs):
        if tag == "dt":
            self.dt = ""
        elif tag == "dd" and self.after_reference:
            self.depth = 1
            self.facts.append(["", set((dict(attrs).get("class") or "").split())])
        elif self.depth:
            self.depth += 1
            self.facts[-1][1] |= set((dict(attrs).get("class") or "").split())

    def handle_endtag(self, tag):
        if tag == "dt" and self.dt is not None:
            self.after_reference, self.dt = self.dt.strip() == "Reference", None
        elif self.depth:
            self.depth -= 1
            if not self.depth:
                self.after_reference = False

    def handle_data(self, data):
        if self.dt is not None:
            self.dt += data
        elif self.depth:
            self.facts[-1][0] += data


def test_reference_fact_is_small_muted_monospace_as_in_the_mockup(journal):
    """r16 w6: mockup journal-390.html writes <dd class="r16-ref r16-mono">stage.update · #1026</dd>."""
    _, html = _model(journal["owner"], open="1026")
    parser = _ReferenceClasses()
    parser.feed(html)
    facts = {text.strip().rsplit("#", 1)[-1]: classes for text, classes in parser.facts}
    assert "1026" in facts and len(facts) == len(parser.facts) > 1, parser.facts
    for classes in facts.values():
        assert {"r16-ref", "r16-mono"} <= classes, classes
    css = (PROJECT_ROOT / "app" / "static" / "r16-journal.css").read_text(encoding="utf-8")
    rules = dict(re.findall(r"^\.(r16-ref|r16-mono)\{([^}]*)\}", css, flags=re.M))
    assert "color:var(--text-3)" in rules["r16-ref"] and "monospace" in rules["r16-mono"]


def test_phone_mockup_journal_390_is_the_same_page_with_the_failed_sign_in_open(journal):
    model, _ = _model(journal["owner"], open="1023")
    assert model["days"] == OWNER_DAYS
    _assert_events(model, [i for _, ids in OWNER_DAYS for i in ids], open_id=1023)


def test_project_admin_page_matches_mockup_journal_admin_html(journal):
    model, html = _model(journal["camille"], open="1020")
    assert model["current_tab"] == ["Activity log"] and model["tabs"][-1] == "Activity log"
    assert model["subtitle"] == "Who did what in your projects, newest first. Events stay here for 12 months."
    assert model["selects"] == {
        "log-period": {"options": PERIODS, "selected": ["Last 30 days"]},
        "log-person": {"options": ["Everyone", "Alice Mercier", "Benoît Laurent", "Camille Martin", "Dana Parent",
                                   "Jordan New", "Olivia Owner", "Robin Reader", "Sam Student"],
                       "selected": ["Everyone"]},
        "log-project": {"options": ["All my projects", "Follow-up diary", "Reading support"],
                        "selected": ["All my projects"]},
        "log-group": {"options": ["All groups", "People and access", "Questionnaires", "Submissions and absences",
                                  "Projects and settings", "Exports"], "selected": ["All groups"]}}
    assert model["count"] == "14 events"
    assert model["summary"] == ("Last 30 days (10 Nov–9 Dec 2026) · Everyone · Follow-up diary, Reading support · "
                                "All groups · Times in Vilnius time")
    assert model["days"] == [["Today · Wednesday 9 December", [1026, 1025]],
                             ["Yesterday · Tuesday 8 December", [1021, 1020, 1019, 1018, 1017]],
                             ["Monday 7 December", [1015, 1014]],
                             ["Sunday 6 December", [1012, 1011]],
                             ["Saturday 5 December", [1010]],
                             ["Friday 4 December", [1008]],
                             ["Wednesday 2 December", [1004]]]
    _assert_events(model, [1026, 1025, 1021, 1020, 1019, 1018, 1017, 1015, 1014, 1012, 1011, 1010, 1008, 1004],
                   open_id=1020)
    assert model["pager"] == ["All 14 events shown"] and model["pager_links"] == [False]
    assert model["archive"] is None and "/admin/activity/archive/" not in html


def test_empty_state_matches_mockup_journal_empty_html(journal):
    model, _ = _model(journal["owner"], range="last7", person=ROBIN, group="exports", failures="1")
    assert model["export"] == ("Export CSV", "disabled")
    assert model["selects"]["log-period"]["selected"] == ["Last 7 days"]
    assert model["selects"]["log-person"] == {"options": OWNER_PEOPLE, "selected": ["Robin Reader"]}
    assert model["selects"]["log-group"]["selected"] == ["Exports"]
    assert model["failures_checked"] is True
    assert model["count"] == "No events"
    assert model["summary"] == ("Last 7 days (3–9 Dec 2026) · Robin Reader · All projects · Exports · "
                                "Failures only · Times in Vilnius time")
    assert model["cols"] == [] and model["days"] == [] and model["pager"] is None
    assert model["empty"] == ["No events match these filters",
                              "Try a longer period, another person, or turn off “Failures only”.", "Clear filters"]
    assert model["archive"]["rows"] == ARCHIVE_ROWS
    # Without "Failures only", Robin's export (1008) is the one event the filter finds: the empty state is honest.
    model, _ = _model(journal["owner"], range="last7", person=ROBIN, group="exports")
    assert list(model["events"]) == [1008]
