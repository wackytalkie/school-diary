"""Round 10 — admin: project lifecycle (delete a draft, cancel, archive / restore), archived read-only mode,
projects list tabs, hub Questionnaires card, nav tab "Questionnaires", footer version, release = deploy."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path

from baltcore_auth import Account
from baltcore_auth import tokens as auth_tokens
from sqlalchemy import func, select

from app import campaigns, projects
from app.db import (Campaign, Entry, ProjectChartAccess, ProjectDomainRule, ProjectMember,
                    ProjectNotifyRecipient, Question, QuestionCategory, QuestionGroup, SavedChartView, Stage,
                    StageRespondent, Student, User)
from tests.conftest import ADMIN, csrf

ROOT = Path(__file__).resolve().parent.parent
# A fixed app clock inside the fixture projects' period (Thursday 3 Dec 2026, 17:30 Vilnius).
CLOCK = datetime(2026, 12, 3, 15, 30)


def _labels(value: str) -> dict[str, str]:
    return {"fr": value, "lt": value, "en": value}


def _project(db, name, *, status="running", start=date(2026, 9, 12), end=date(2026, 12, 18)):
    student = Student(name=f"{name} Learner", class_label="5e")
    db.add(student)
    db.flush()
    project = projects.create_project(db, names=_labels(name), student_id=student.id, by_email=ADMIN,
                                      start_date=start, end_date=end)
    project.status = status
    db.flush()
    return project


def _stage(db, project, name, *, state="ready", position=1, start=date(2026, 9, 12), end=date(2026, 12, 18)):
    stage = Stage(campaign_id=project.id, position=position, name=_labels(name), start_date=start, end_date=end,
                  periodicity="weekly", school_days_only=True, reminders_on=False, instruction={}, thanks={},
                  setup_state=state)
    db.add(stage)
    db.flush()
    return stage


def _question(db, stage, key):
    q = Question(key=key, type="yesno", required=True, position=1, hidden=False, labels=_labels("Ready?"),
                 roles=["teacher"], stage_id=stage.id)
    db.add(q)
    db.flush()
    return q


def _member(db, project, email, role="teacher", **kw):
    db.add(ProjectMember(project_id=project.id, email=email, role=role, added_by=ADMIN,
                         added_at=datetime(2026, 9, 1), **kw))
    db.flush()


def _entry(db, app, stage, email="t1@example.org"):
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(email=email, name="T One", first_seen=datetime(2026, 1, 1), last_seen=datetime(2026, 1, 1))
        db.add(user)
        db.flush()
    now = app.state.ctx.now()
    db.add(Entry(user_id=user.id, stage_id=stage.id, period_key=f"p-{stage.id}-{now.timestamp()}",
                 observed_on=now.date(), author_role="teacher", answers={}, created_at=now, updated_at=now))
    db.flush()


def _post(client, path, data=None, token_from=None):
    return client.post(path, data={"csrf_token": csrf(client), **(data or {})}, follow_redirects=False)


# ---------------------------------------------------------------- status words, settings lifecycle

def test_cancelled_projects_say_cancelled_not_archived(app):
    for lang, word in (("en", "Cancelled"), ("fr", "Annulé"), ("lt", "Atšauktas")):
        t = app.state.translations.translator(lang)
        assert t("r9a.status.cancelled") == word
        assert t("r9a.status.archived") != word


def test_settings_lifecycle_rows_follow_the_project_state(admin, db):
    """Sheets 04/06/06b. The old card labelled the Cancel link "Archive project" (bug)."""
    admin.cookies.set("lang", "en")
    draft = _project(db, "Draft plan", status="draft", start=date(2027, 1, 11), end=date(2027, 3, 26))
    running = _project(db, "Running plan")
    finished = _project(db, "Finished plan", status="finished", start=date(2026, 1, 5), end=date(2026, 6, 12))
    db.commit()
    page = admin.get(f"/admin/projects/{draft.id}/settings").text
    life = page[page.index('id="section-lifecycle"'):]
    assert "This project is a draft: no questionnaire is running" in life
    assert f'<a class="btn danger" href="/admin/projects/{draft.id}/delete">Delete project…</a>' in life
    assert "/cancel" not in life and "/archive" not in life

    page = admin.get(f"/admin/projects/{running.id}/settings").text
    life = page[page.index('id="section-lifecycle"'):]
    assert "This project is in progress until 18 Dec 2026 and has 0 submissions." in life
    assert f'<a class="btn danger" href="/admin/projects/{running.id}/cancel">Cancel project…</a>' in life
    assert "When the project has finished (after 18 Dec 2026) or has been cancelled" in life
    assert "/archive" not in life and "/delete" not in life
    assert not re.search(r'href="[^"]*/cancel">Archive project', page)

    page = admin.get(f"/admin/projects/{finished.id}/settings").text
    life = page[page.index('id="section-lifecycle"'):]
    assert "This project finished on 12 Jun 2026" in life
    assert f'action="/admin/projects/{finished.id}/archive"' in life and "/cancel" not in life


# ---------------------------------------------------------------- delete a draft

def _draft_with_everything(db, app):
    project = _project(db, "New support plan", status="draft", start=date(2027, 1, 11), end=date(2027, 3, 26))
    stage = _stage(db, project, "Untitled questionnaire", state="draft")
    q = _question(db, stage, "r10_del_q")
    category = QuestionCategory(project_id=project.id, labels=_labels("Learning"), code="A", position=1)
    db.add(category)
    db.flush()
    db.add(QuestionGroup(category_id=category.id, labels=_labels("Lessons"), code="A.1", position=1))
    _member(db, project, "member.active@example.org")
    _member(db, project, "camille.pending@example.org", role="parent")
    db.add(Account(email="member.active@example.org", name="Active Member", lang="en", status="active",
                   created_at=datetime(2026, 1, 1)))
    pending = Account(email="camille.pending@example.org", name="Camille Martin", lang="en", status="invited",
                      created_at=datetime(2026, 1, 1))
    db.add(pending)
    db.flush()
    raw = auth_tokens.create(db, pending, "invite", timedelta(days=14), app.state.auth.now(), True)
    db.add(StageRespondent(stage_id=stage.id, email="member.active@example.org"))
    db.add(ProjectDomainRule(project_id=project.id, role="teacher", domains=["example.org"]))
    db.add(ProjectNotifyRecipient(project_id=project.id, email="notify@example.org", lang="en"))
    db.add(ProjectChartAccess(project_id=project.id, readers=True, teachers=False, parents=False, student=False))
    db.commit()
    return project, stage, q, raw


def test_delete_page_lists_exactly_what_is_deleted_and_requires_the_name(admin, db, app):
    admin.cookies.set("lang", "en")
    project, stage, _q, _raw = _draft_with_everything(db, app)
    page = admin.get(f"/admin/projects/{project.id}/delete")
    assert page.status_code == 200
    assert "<h1>Delete “New support plan”?</h1>" in page.text
    assert "1 questionnaire draft" in page.text and "Untitled questionnaire, 1 question." in page.text
    assert "1 pending invitation" in page.text and "Camille Martin’s invitation link stops working" in page.text
    assert "1 member" in page.text and "Active Member lose their place" in page.text
    assert "kept for up to about 2 months" in page.text
    assert 'data-enhance="a10-name-confirm"' in page.text
    wrong = _post(admin, f"/admin/projects/{project.id}/delete", {"confirm": "DELETE"})
    assert wrong.status_code == 422 and "The name does not match" in wrong.text
    db.expire_all()
    assert db.get(Campaign, project.id) is not None


def test_delete_removes_everything_of_the_draft_in_one_go(admin, db, app):
    """The old route only accepted "DELETE" and relied on ORM cascades that left members, invitations,
    domain rules, recipients, chart access and the category library behind (or failed on questions)."""
    admin.cookies.set("lang", "en")
    project, stage, q, raw = _draft_with_everything(db, app)
    pid, sid, student_id = project.id, stage.id, project.student_id
    done = _post(admin, f"/admin/projects/{pid}/delete", {"confirm": "  new SUPPORT plan "})
    assert done.status_code == 303 and done.headers["location"] == "/admin/projects"
    db.expire_all()
    assert db.get(Campaign, pid) is None and db.get(Stage, sid) is None
    for model, column in ((Question, Question.stage_id == sid), (ProjectMember, ProjectMember.project_id == pid),
                          (ProjectDomainRule, ProjectDomainRule.project_id == pid),
                          (ProjectNotifyRecipient, ProjectNotifyRecipient.project_id == pid),
                          (ProjectChartAccess, ProjectChartAccess.project_id == pid),
                          (QuestionCategory, QuestionCategory.project_id == pid),
                          (SavedChartView, SavedChartView.project_id == pid),
                          (StageRespondent, StageRespondent.stage_id == sid)):
        assert (db.scalar(select(func.count()).select_from(model).where(column)) or 0) == 0, model
    assert db.scalar(select(func.count()).select_from(QuestionGroup)) == 0
    # accounts and the student card stay; the pending invitation link stops working
    assert db.scalar(select(Account).where(Account.email == "camille.pending@example.org")) is not None
    assert db.get(Student, student_id) is not None
    assert app.state.auth.token_account(db, raw, "invite") is None
    listing = admin.get("/admin/projects")
    assert "“New support plan” deleted" in listing.text


def test_delete_is_refused_once_a_submission_exists(admin, db, app):
    project, stage, _q, _raw = _draft_with_everything(db, app)
    _entry(db, app, stage)
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}/delete")
    assert page.status_code == 303 and "delete_error=1" in page.headers["location"]
    refused = _post(admin, f"/admin/projects/{project.id}/delete", {"confirm": "New support plan"})
    assert refused.status_code == 303 and "delete_error=1" in refused.headers["location"]
    db.expire_all()
    assert db.get(Campaign, project.id) is not None


# ---------------------------------------------------------------- archive / restore / read-only

def test_only_finished_or_cancelled_projects_can_be_archived(admin, db):
    running = _project(db, "Still running")
    db.commit()
    refused = _post(admin, f"/admin/projects/{running.id}/archive")
    assert refused.status_code == 303 and "archive_error=1" in refused.headers["location"]
    db.expire_all()
    assert db.get(Campaign, running.id).archived_at is None


def test_archive_moves_the_project_to_the_archived_tab_and_undo_restores_it(admin, db, app):
    admin.cookies.set("lang", "en")
    finished = _project(db, "Spring term support", status="finished", start=date(2026, 1, 5), end=date(2026, 6, 12))
    active = _project(db, "Autumn term support")
    _stage(db, finished, "Weekly check-in", start=date(2026, 1, 5), end=date(2026, 6, 12))
    db.commit()
    done = _post(admin, f"/admin/projects/{finished.id}/archive")
    assert done.status_code == 303 and done.headers["location"] == "/admin/projects"
    db.expire_all()
    row = db.get(Campaign, finished.id)
    assert row.archived_at is not None and row.archived_by == ADMIN and row.status == "finished"
    listing = admin.get("/admin/projects").text
    assert "“Spring term support” moved to Archived" in listing
    assert f'action="/admin/projects/{finished.id}/restore"' in listing          # Undo
    assert "Active <span>(" in listing and "Archived <span>(1)</span>" in listing
    main = listing[listing.index("<main"):]
    assert "Autumn term support" in main and "<h2>Spring term support</h2>" not in main
    archived = admin.get("/admin/projects?tab=archived").text
    assert "<h2>Spring term support</h2>" in archived and "Finished on 12 Jun 2026 · Archived" in archived
    assert 'class="badge neutral">Archived</span>' in archived
    undo = _post(admin, f"/admin/projects/{finished.id}/restore", {"next": "undo"})
    assert undo.status_code == 303
    db.expire_all()
    assert db.get(Campaign, finished.id).archived_at is None
    assert "Archived <span>" not in admin.get("/admin/projects").text            # tab hidden when 0 archived
    assert active.id


def test_archived_project_is_read_only_with_banner_and_restore(admin, db, app, new_client, login):
    admin.cookies.set("lang", "en")
    project = _project(db, "Spring term support", status="finished", start=date(2026, 1, 5), end=date(2026, 6, 12))
    stage = _stage(db, project, "Weekly check-in", start=date(2026, 1, 5), end=date(2026, 6, 12))
    _entry(db, app, stage)
    other = _project(db, "Autumn term support")
    _member(db, project, "reader.r10@school.demo.edu", role="reader")
    _member(db, other, "reader.r10@school.demo.edu", role="reader")
    db.commit()
    assert _post(admin, f"/admin/projects/{project.id}/archive").status_code == 303
    hub = admin.get(f"/admin/projects/{project.id}").text
    assert "Archived project · read-only" in hub and "Restore project</button>" in hub
    assert f'href="/admin/projects/{project.id}/settings">Project settings</a>' not in hub
    assert "Create questionnaire</a>" not in hub and "<h2>Finished on 12 Jun 2026</h2>" in hub
    assert '<a href="/admin/projects?tab=archived">Archived</a>' in hub
    for path, data in ((f"/admin/projects/{project.id}/settings", {"section": "details", "name": "X"}),
                       (f"/admin/projects/{project.id}/members/invite", {"email": "x@example.org"}),
                       (f"/admin/projects/{project.id}/absences", {"start": "2026-02-02", "end": "2026-02-02",
                                                                     "category": "autre"}),
                       (f"/admin/stages/{stage.id}/setup/1", {"name": "Y"})):
        refused = _post(admin, path, data)
        assert refused.status_code == 403, path
        assert "This project is archived and read-only." in refused.text
    db.expire_all()
    assert campaigns.campaign_name(db.get(Campaign, project.id), "en") == "Spring term support"
    # readers keep reading it, without the Restore button; it leaves the switcher of other pages
    reader = new_client()
    assert login(reader, "reader.r10@school.demo.edu", name="Reader").status_code == 303
    reader.cookies.set("lang", "en")
    page = reader.get(f"/reader/entries?project={project.id}", follow_redirects=True)
    assert page.status_code == 200 and "Archived project · read-only" in page.text
    assert "Restore project</button>" not in page.text
    home = reader.get("/projects").text
    assert 'id="archived-projects"' in home and "Spring term support" in home.split('id="archived-projects"')[1]
    menu = reader.get(f"/reader/entries?project={other.id}", follow_redirects=True).text
    switcher = menu[menu.index('class="project-menu"'):menu.index("</details>", menu.index('class="project-menu"'))]
    assert "Spring term support" not in switcher and "Autumn term support" in switcher
    # restore from the banner
    back = _post(admin, f"/admin/projects/{project.id}/restore", {"next": "project"})
    assert back.status_code == 303 and back.headers["location"] == f"/admin/projects/{project.id}"
    assert "Archived project · read-only" not in admin.get(f"/admin/projects/{project.id}").text


def test_archived_projects_leave_the_respondents_today(db, app):
    from app.fill import fill_overview
    app.state.clock = lambda: CLOCK
    project = _project(db, "Open term", start=date(2026, 11, 2), end=date(2026, 12, 18))
    stage = _stage(db, project, "Weekly", start=date(2026, 11, 2), end=date(2026, 12, 18))
    _member(db, project, "resp.r10@example.org")
    db.add(StageRespondent(stage_id=stage.id, email="resp.r10@example.org"))
    db.commit()
    today = app.state.ctx.today()
    before = fill_overview(db, "resp.r10@example.org", "teacher", today, app.state.settings.tz)
    assert any(g["project"].id == project.id for g in before["groups"])
    project.archived_at = datetime(2026, 12, 1)
    db.commit()
    after = fill_overview(db, "resp.r10@example.org", "teacher", today, app.state.settings.tz)
    assert not any(g["project"].id == project.id for g in after["groups"])


# ---------------------------------------------------------------- hub card, nav tab, footer version, CI/CD

def test_hub_questionnaires_card_counts_by_status_and_links_to_the_list(admin, db, app):
    app.state.clock = lambda: CLOCK
    admin.cookies.set("lang", "en")
    project = _project(db, "Autumn term support")
    for i, (name, state) in enumerate((("Weekly teacher", "ready"), ("Daily student", "ready"),
                                       ("Weekly parent", "ready"), ("End-of-term review", "draft")), 1):
        _stage(db, project, name, state=state, position=i)
    db.commit()
    hub = admin.get(f"/admin/projects/{project.id}").text
    assert (f'<a class="card a9-summary-card a10-card-link" id="questionnaires" '
            f'href="/admin/projects/{project.id}/questionnaires">') in hub
    assert "<strong>3 in progress · 1 draft</strong>" in hub
    assert "View questionnaires <i" in hub
    assert "<strong>3</strong> questionnaires in progress" in hub
    assert (f'<a href="/admin/projects/{project.id}/questionnaires" class="tab">Questionnaires</a>' in hub)
    for lang, label in (("fr", "Questionnaires"), ("lt", "Klausimynai")):
        admin.cookies.set("lang", lang)
        assert f'/questionnaires" class="tab">{label}</a>' in admin.get(f"/admin/projects/{project.id}").text


def test_questionnaires_tab_is_current_on_the_list_page():
    from app.nav import active_tab
    assert active_tab("/admin/projects/7/questionnaires", "questionnaire", 7)
    assert not active_tab("/admin/projects/7/questionnaires", "project", 7)


def test_footer_shows_the_release_tag_only(admin, monkeypatch):
    monkeypatch.setenv("APP_VERSION", "v9.3")
    page = admin.get("/admin/projects").text
    footer = page[page.index('<footer class="site-footer">'):]
    assert '<span class="app-version"' in footer and ">v9.3</span>" in footer
    assert footer.index("v9.3") < footer.index('href="/privacy"')
    for bad in ("9.3", "v9.3-abc123", "<script>", ""):
        monkeypatch.setenv("APP_VERSION", bad)
        assert "app-version" not in admin.get("/admin/projects").text.split('<footer class="site-footer">')[1]


# ---------------------------------------------------------------- review fixes

def test_deleting_questionnaires_removes_their_setting_rows(admin, db, app):
    """Stage markers (r9q.stage.<id>) and Reuse Undo batches outlived their stage; SQLite reuses the id and the
    next questionnaire then crashed on the UNIQUE setting key."""
    import json
    from app import lifecycle10
    from app.db import Setting
    project, stage, _q, _raw = _draft_with_everything(db, app)
    other_project = _project(db, "Keeps settings")
    kept = _stage(db, other_project, "Kept")
    for sid in (stage.id, kept.id):
        db.add(Setting(key=f"r9q.stage.{sid}", value="manual"))
    db.add(Setting(key="reuse10.batch.901", value=json.dumps({"stage": stage.id, "copies": []})))
    db.add(Setting(key="reuse10.batch.902", value=json.dumps({"stage": kept.id, "copies": []})))
    db.commit()
    sid = stage.id
    assert _post(admin, f"/admin/projects/{project.id}/delete", {"confirm": "New support plan"}).status_code == 303
    db.expire_all()
    assert db.get(Setting, f"r9q.stage.{sid}") is None and db.get(Setting, "reuse10.batch.901") is None
    assert db.get(Setting, f"r9q.stage.{kept.id}") is not None and db.get(Setting, "reuse10.batch.902") is not None
    # campaigns.delete_stage (single questionnaire) cleans up the same way
    lone = _stage(db, other_project, "To delete", state="draft", position=2,
                  start=date(2027, 1, 4), end=date(2027, 2, 1))
    db.add(Setting(key=f"r9q.stage.{lone.id}", value="guided"))
    db.commit()
    lone_id = lone.id
    other_project.status = "draft"
    db.commit()
    assert campaigns.delete_stage(db, db.get(Stage, lone_id), app.state.ctx.today()) is None
    db.commit()
    assert db.get(Setting, f"r9q.stage.{lone_id}") is None
    assert lifecycle10.STAGE_MARKER_PREFIX == "r9q.stage."


def test_archive_guard_resolves_ids_by_route(admin, db, app, new_client, login):
    """A holiday series id equal to a stage id of an archived project gave a false 403; entry routes of an
    archived project were not guarded."""
    from app.db import HolidaySeries
    project = _project(db, "Archived guard", status="finished", start=date(2026, 1, 5), end=date(2026, 6, 12))
    stage = _stage(db, project, "Weekly", start=date(2026, 1, 5), end=date(2026, 6, 12))
    series = HolidaySeries(id=stage.id, name="Same id calendar")
    db.add(series)
    _member(db, project, "author.r10@school.demo.edu")
    db.add(StageRespondent(stage_id=stage.id, email="author.r10@school.demo.edu"))
    db.commit()
    author = new_client()
    assert login(author, "author.r10@school.demo.edu", name="Author").status_code == 303
    user = db.scalar(select(User).where(User.email == "author.r10@school.demo.edu"))
    entry = Entry(user_id=user.id, stage_id=stage.id, period_key="2026-W10", observed_on=date(2026, 3, 2),
                  author_role="teacher", answers={}, created_at=datetime(2026, 3, 2, 9), updated_at=datetime(2026, 3, 2, 9))
    db.add(entry)
    project.archived_at = datetime(2026, 12, 1)
    db.commit()
    renamed = _post(admin, f"/admin/settings/holidays/{series.id}/rename", {"name": "Renamed calendar"})
    assert renamed.status_code != 403
    for path in (f"/entries/{entry.id}", f"/entries/{entry.id}/delete"):
        refused = author.post(path, data={"csrf_token": csrf(author)}, follow_redirects=False)
        assert refused.status_code == 403, path
    db.expire_all()
    assert db.get(Entry, entry.id) is not None


def test_respondents_read_own_submissions_of_archived_projects_read_only(db, app, new_client, login):
    """Owner: own past submissions of an archived project stay in My submissions, read-only, with an
    "Archived" marker; the edit page is refused; the project leaves Today."""
    project = _project(db, "Lesson project", status="finished", start=date(2026, 11, 2), end=date(2026, 12, 18))
    stage = _stage(db, project, "Per lesson", start=date(2026, 11, 2), end=date(2026, 12, 18))
    stage.periodicity = "free"
    _member(db, project, "lesson.r10@school.demo.edu")
    db.add(StageRespondent(stage_id=stage.id, email="lesson.r10@school.demo.edu"))
    db.commit()
    author = new_client()
    assert login(author, "lesson.r10@school.demo.edu", name="Lesson Author").status_code == 303
    author.cookies.set("lang", "en")
    user = db.scalar(select(User).where(User.email == "lesson.r10@school.demo.edu"))
    now = app.state.ctx.now()
    entry = Entry(user_id=user.id, stage_id=stage.id, period_key="free-1", observed_on=now.date(),
                  author_role="teacher", answers={}, created_at=now, updated_at=now)
    db.add(entry)
    project.archived_at = datetime(2026, 12, 2)
    db.commit()
    page = author.get("/entries")
    assert page.status_code == 200
    row = page.text[page.text.index(f'id="entry-{entry.id}"'):]
    row = row[:row.index("</details>\n") if "</details>\n" in row else len(row)]
    assert 'class="badge neutral">Archived</span>' in row and "Archived project · read-only" in row
    assert f'href="/entries/{entry.id}/edit"' not in page.text
    assert f'href="/entries/{entry.id}/delete"' not in page.text
    scoped = author.get(f"/entries?project={project.id}").text
    assert 'r9-archived-chip">Archived</span>' in scoped
    view = author.get(f"/entries/{entry.id}/view")
    assert view.status_code == 200 and f'href="/entries/{entry.id}/edit"' not in view.text
    refused = author.get(f"/entries/{entry.id}/edit")
    assert refused.status_code == 403 and "This project is archived and read-only." in refused.text


def test_banner_after_breadcrumb_list_wording_and_name_order(admin, db, app):
    """QA: banner rendered after the breadcrumb (no flex reorder that broke margins); the projects list card
    uses the hub words; names sort ignoring dashes/punctuation."""
    admin.cookies.set("lang", "en")
    autumn = _project(db, "Autumn term support")
    for i, (name, state) in enumerate((("A", "ready"), ("B", "ready"), ("C", "ready"), ("D", "draft")), 1):
        _stage(db, autumn, name, state=state, position=i)
    _project(db, "Demo well-being follow-up")
    _project(db, "Demo — term monitoring")
    archived = _project(db, "Spring term support", status="finished", start=date(2026, 1, 5), end=date(2026, 6, 12))
    archived.archived_at = datetime(2026, 12, 3)
    db.commit()
    listing = admin.get("/admin/projects").text
    assert '<span><strong>4</strong> questionnaires</span>' in listing   # sheet 09: drafts count too
    grid = listing[listing.index("<main"):]
    assert grid.index("Demo — term monitoring") < grid.index("Demo well-being follow-up")
    hub = admin.get(f"/admin/projects/{archived.id}").text
    main = hub[hub.index("<main"):]
    crumbs_end = main.index("</nav>", main.index('class="a9-crumbs"'))
    banner = main.index('class="a10-archived-banner"')
    assert crumbs_end < banner < main.index("<header")
    css = (ROOT / "app" / "static" / "style.css").read_text()
    assert ".main:has(>.a10-archived-banner)" not in css
