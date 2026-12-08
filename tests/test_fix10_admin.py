"""Fix10 (visual pass 10) — admin screens: hub summary, members, invite, absences, settings,
submissions, and the global type rules the admin screens rely on."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path

from app import charts7, projects
from app.db import (Absence, Entry, HolidayPeriod, HolidaySeries, ProjectMember, Stage,
                    StageRespondent, Student, User)
from tests.conftest import ADMIN, csrf

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "app" / "static"
# A fixed app clock inside the fixture projects' period (Thursday 3 Dec 2026, 17:30 Vilnius).
CLOCK = datetime(2026, 12, 3, 15, 30)


def _labels(value: str) -> dict[str, str]:
    return {"fr": value, "lt": value, "en": value}


def _project(db, name: str, *, start=date(2026, 9, 12), end=date(2026, 12, 18)):
    student = Student(name=f"{name} Learner", class_label="5e")
    db.add(student)
    db.flush()
    project = projects.create_project(db, names=_labels(name), student_id=student.id,
                                      by_email=ADMIN, start_date=start, end_date=end)
    db.flush()
    return project


def _stage(db, project, name: str, *, periodicity: str = "daily", position: int = 1) -> Stage:
    stage = Stage(campaign_id=project.id, position=position, name=_labels(name),
                  start_date=date(2026, 9, 12), end_date=date(2026, 12, 18),
                  periodicity=periodicity, school_days_only=True, reminders_on=False,
                  instruction={}, thanks={}, setup_state="ready")
    db.add(stage)
    db.flush()
    return stage


def _member(db, project, email: str, role: str, **kw) -> ProjectMember:
    row = ProjectMember(project_id=project.id, email=email, role=role, added_by=ADMIN,
                        added_at=datetime(2026, 9, 1), **kw)
    db.add(row)
    db.flush()
    return row


def _person(db, email: str, name: str) -> User:
    user = User(email=email, name=name, first_seen=datetime(2026, 1, 1), last_seen=datetime(2026, 1, 1))
    db.add(user)
    db.flush()
    return user


def _entries(db, app, user, stage, count: int, *, start_minutes: int = 0):
    now = app.state.ctx.now()
    for index in range(count):
        moment = now - timedelta(minutes=start_minutes + index)
        db.add(Entry(user_id=user.id, stage_id=stage.id, period_key=f"{stage.id}-{start_minutes + index}",
                     observed_on=now.date(), author_role="teacher", answers={"q": index},
                     created_at=moment, updated_at=moment))


# ---------------------------------------------------------------- submissions

def test_submissions_questionnaire_filter_lists_only_the_selected_projects_questionnaires(admin, db):
    """Old code listed the questionnaires of every managed project in the filter."""
    admin.cookies.set("lang", "en")
    mine = _project(db, "Filter mine")
    other = _project(db, "Filter other")
    _stage(db, mine, "Mine daily")
    _stage(db, other, "Other weekly", periodicity="weekly")
    db.commit()
    page = admin.get(f"/admin?project={mine.id}")
    assert page.status_code == 200
    select = re.search(r'<select id="submission-stage" name="stage">(.*?)</select>', page.text, re.S)
    assert select is not None
    assert "Mine daily" in select.group(1)
    assert "Other weekly" not in select.group(1)


def test_submissions_summary_counts_cover_all_matches_not_only_the_loaded_page(admin, db, app):
    """Old meta counted questionnaires/respondents of the 20 loaded rows only (and said '1 questionnaires')."""
    admin.cookies.set("lang", "en")
    project = _project(db, "Counting")
    first, second = _stage(db, project, "Daily one"), _stage(db, project, "Weekly two", position=2)
    alice, bob = _person(db, "alice.count@example.org", "Alice Count"), _person(db, "bob.count@example.org", "Bob Count")
    _entries(db, app, alice, first, 21)                      # newest 20 rows: one questionnaire, one person
    _entries(db, app, bob, second, 2, start_minutes=100)     # older rows: second questionnaire + person
    db.commit()
    page = admin.get(f"/admin?project={project.id}&range=last30")
    assert page.status_code == 200
    assert page.text.count('<article id="submission-') == 20
    assert "2 questionnaires · 2 respondents" in page.text
    single = admin.get(f"/admin?project={project.id}&range=last30&stage={second.id}")
    assert "1 questionnaire · 1 respondent ·" in single.text
    assert "Showing 2 submissions" in single.text


def test_submission_rows_are_compact_expandable_rows(admin, db, app):
    """The whole row opens the answers below it (mockup admin-31), not a details box squeezed in the
    action column; filters apply on change."""
    admin.cookies.set("lang", "en")
    project = _project(db, "Rows")
    stage = _stage(db, project, "Daily rows")
    _entries(db, app, _person(db, "row.person@example.org", "Row Person"), stage, 1)
    db.commit()
    page = admin.get(f"/admin?project={project.id}")
    article = re.search(r'<article id="submission-\d+">(.*?)</article>', page.text, re.S).group(1)
    assert article.startswith('<details class="a9-sub"><summary class="a9-sub-row">')
    assert "Read submission" in article and "Hide answers" in article
    assert "· 1 answer<" in article
    assert 'data-enhance="admin9-custom-range admin9-auto-apply"' in page.text
    js = (STATIC / "js" / "admin9.js").read_text()
    assert 'App9.register("admin9-auto-apply"' in js and "requestSubmit" in js


# ---------------------------------------------------------------- members

def test_members_capability_column_is_clean_and_pluralised(admin, db):
    """Old rows always printed 'Trends access: Role default' and '1 questionnaires'."""
    admin.cookies.set("lang", "en")
    project = _project(db, "Members fix")
    stage = _stage(db, project, "Daily members")
    _member(db, project, "zoe.teacher@example.org", "teacher")
    _member(db, project, "pat.parent@example.org", "parent", read_access=True)
    _member(db, project, "sam.student@example.org", "student")
    _member(db, project, "tom.teacher@example.org", "teacher", trends_access=True)
    db.add(StageRespondent(stage_id=stage.id, email="zoe.teacher@example.org"))
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}/members")
    assert page.status_code == 200
    assert "Role default" not in page.text
    assert "1 questionnaire<" in page.text and "1 questionnaires" not in page.text
    assert "0 questionnaires" in page.text
    assert "Submissions &amp; trends" in page.text          # parent with read access (reader default: trends on)
    assert "Observed student" in page.text
    # teachers have no Trends by default -> the explicit allow is an exception worth showing, once
    assert page.text.count("Trends access: Allowed for this member") == 1
    names = list(dict.fromkeys(re.findall(r"(zoe\.teacher|tom\.teacher|pat\.parent|sam\.student)", page.text)))
    assert names == ["tom.teacher", "zoe.teacher", "pat.parent", "sam.student"]   # role order, then name
    assert 'data-enhance="admin9-auto-apply"' in page.text


def test_members_trends_exception_hidden_when_it_matches_the_role_default(admin, db):
    admin.cookies.set("lang", "en")
    project = _project(db, "Members default")
    _member(db, project, "rita.reader@example.org", "reader", trends_access=True)
    _member(db, project, "ted.teacher@example.org", "teacher", trends_access=False)
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}/members")
    assert "Trends access:" not in page.text
    charts7.set_chart_policy(db, project.id, readers=False, teachers=True, parents=False, student=False)
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}/members")
    assert page.text.count("Trends access: Allowed for this member") == 1
    assert page.text.count("Trends access: Blocked for this member") == 1


# ---------------------------------------------------------------- project hub

def test_project_setup_cards_have_captions_like_the_mockup(admin, db, app):
    """Old Schedule card had no caption and the Questionnaire card listed raw schedules."""
    app.state.clock = lambda: CLOCK
    admin.cookies.set("lang", "en")
    project = _project(db, "Hub captions")
    series = HolidaySeries(name="Demo calendar")
    series.periods.append(HolidayPeriod(name=_labels("Autumn break"), start=date(2026, 10, 19),
                                        end=date(2026, 10, 23)))
    series.periods.append(HolidayPeriod(name=_labels("Summer"), start=date(2027, 7, 1),
                                        end=date(2027, 8, 31)))
    db.add(series)
    db.flush()
    project.holiday_series_id = series.id
    project.status = "running"
    _stage(db, project, "Weekly a", periodicity="weekly")
    _stage(db, project, "Daily b", position=2)
    _stage(db, project, "Weekly c", periodicity="weekly", position=3)
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}")
    assert page.status_code == 200
    grid = re.search(r'<div class="a9-summary-grid">(.*?)</div></section>', page.text, re.S).group(1)
    cards = re.findall(r'<a class="card a9-summary-card[^"]*"[^>]*>(.*?)</a>', grid, re.S)
    assert len(cards) == 3
    # Round 10: status words of the questionnaire list ("3 in progress"), plus the link line to the list.
    assert "<span>Questionnaires</span><strong>3 in progress</strong><small>Daily and weekly</small>" in cards[1]
    assert "<strong>Until 18 Dec</strong><small>Autumn break excluded</small>" in cards[2]
    assert all("<small>" in card for card in cards)


def test_hub_actions_and_global_type_rules_follow_the_mockup():
    admin_css = (STATIC / "admin9.css").read_text()
    assert ".a9-hub-actions>a{display:grid;grid-template-columns:32px 1fr;align-items:center;gap:10px;padding:11px 0;" in admin_css
    assert ".a9-hub-actions>a>span{display:grid;place-items:center;width:30px;height:30px;border-radius:8px;" in admin_css
    assert ".a9-main>.a9-crumbs+*,.a9-main>.page-head9+*" in admin_css
    assert ".a9-crumbs{display:flex;align-items:center;gap:9px;margin-bottom:12px;" in admin_css
    assert ".a9-main .page-head9{align-items:flex-start;margin-bottom:24px}" in admin_css
    assert ".a9-list-toolbar{display:grid;grid-template-columns:220px 1fr auto;align-items:end;gap:15px;padding:13px 16px;border-bottom:1px solid var(--border);background:var(--surface-2)}" in admin_css
    base = (STATIC / "style.css").read_text()
    assert ".fld > label, .fld > .field-label, .flabel { font-size: 14px; font-weight: 500;" in base
    assert "small { font-size: max(12.5px, .8333em); }" in base
    assert "legend { padding: 0; font-size: 14px; font-weight: 500;" in base
    assert ".btn.sm { height: 32px; padding: 0 12px; font-size: 14px;" in base


# ---------------------------------------------------------------- invite / absences / settings

def test_single_invite_success_has_no_people_count_and_uses_name_initials(admin, db, monkeypatch):
    admin.cookies.set("lang", "en")
    project = _project(db, "Invite one")
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}/members/invite")
    assert "a9-invite-tabs" in page.text
    # Round 2 (CR3): informational only (respondent access is set per questionnaire) -> a plain
    # ✓ line, not a checkbox that cannot be changed.
    box = re.search(r'<div class="a9-permission-box">(.*?)</div>', page.text, re.S).group(1)
    assert box.count('type="checkbox"') == 3
    assert '<p class="a9-check a9-fixed-right"><span aria-hidden="true">✓</span> Fills the questionnaires they are assigned to</p>' in box
    sent = admin.post(f"/admin/projects/{project.id}/members/invite", data={
        "csrf_token": csrf(admin), "mode": "one", "email": "alice.mercier@school.demo.edu",
        "name": "Alice Mercier", "role": "teacher", "lang": "en"})
    assert sent.status_code == 200, sent.text[:500]
    assert "people invited" not in sent.text and "person invited" not in sent.text
    assert '<span class="a9-avatar">AM</span>' in sent.text


def test_absence_delete_lives_in_the_edit_form_not_in_every_row(admin, db):
    admin.cookies.set("lang", "en")
    project = _project(db, "Absence rows")
    student_id = project.student_id
    absence = Absence(start=date(2026, 11, 23), end=date(2026, 11, 24), category="autre",
                      note="Medical appointment", created_by=ADMIN, created_by_role="admin",
                      student_id=student_id)
    db.add(absence)
    db.commit()
    absence_id = absence.id
    listing = admin.get(f"/admin/projects/{project.id}/absences")
    assert f"/absences/{absence.id}/delete" not in listing.text
    assert f'href="?edit={absence.id}"' in listing.text
    edit = admin.get(f"/admin/projects/{project.id}/absences?edit={absence.id}")
    assert f'formaction="/admin/projects/{project.id}/absences/{absence.id}/delete"' in edit.text
    deleted = admin.post(f"/admin/projects/{project.id}/absences/{absence.id}/delete",
                         data={"csrf_token": csrf(admin)}, follow_redirects=False)
    assert deleted.status_code == 303
    db.expunge_all()
    assert db.get(Absence, absence_id) is None


def test_settings_calendar_lists_breaks_in_the_project_period(admin, db):
    admin.cookies.set("lang", "en")
    project = _project(db, "Settings breaks")
    series = HolidaySeries(name="Breaks calendar")
    series.periods.append(HolidayPeriod(name=_labels("Autumn break"), start=date(2026, 10, 19),
                                        end=date(2026, 10, 23)))
    series.periods.append(HolidayPeriod(name=_labels("Far summer"), start=date(2027, 7, 1),
                                        end=date(2027, 8, 31)))
    db.add(series)
    db.flush()
    project.holiday_series_id = series.id
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}/settings?open=calendar")
    assert page.status_code == 200
    assert '<div class="a9-breaks"><div><strong>Autumn break</strong>' in page.text
    assert "19–23 Oct 2026 · 5 school days excluded" in page.text
    assert "Far summer" not in page.text
    assert 'href="/admin/settings#vacances">Edit breaks</a>' in page.text


def test_questionnaire_tab_is_current_on_path_and_structure_pages():
    from app.nav import active_tab
    for path in ("/admin/projects/7/questionnaires/new", "/admin/projects/7/questionnaire-structure",
                 "/admin/projects/7/questionnaire-structure/category/3",
                 "/admin/projects/7/questionnaires/structure"):
        assert active_tab(path, "questionnaire", 7), path
        assert not active_tab(path, "project", 7), path
    assert not active_tab("/admin/projects/8/questionnaires/new", "questionnaire", 7)


# ---------------------------------------------------------------- round 2 (QA10)

def test_date_format_family_is_short_and_localised(app):
    from app import datefmt
    t = {code: app.state.translations.translator(code) for code in ("en", "fr", "lt")}
    d1, d2 = date(2026, 9, 12), date(2026, 12, 18)
    assert datefmt.range_(d1, d2, t["en"]) == "12 Sep–18 Dec 2026"
    assert datefmt.range_(date(2026, 10, 19), date(2026, 10, 23), t["en"]) == "19–23 Oct 2026"
    assert datefmt.range_(d1, date(2027, 1, 3), t["en"]) == "12 Sep 2026–3 Jan 2027"
    assert datefmt.range_(d1, None, t["en"]) == "12 Sep 2026"
    assert datefmt.day(d2, t["en"]) == "18 Dec"
    assert datefmt.moment(datetime(2026, 12, 3, 8, 42), t["en"]) == "Thu 3 Dec · 08:42"
    assert datefmt.range_(d1, d2, t["fr"]) == "du 12 sept. au 18 déc. 2026"
    assert datefmt.moment(datetime(2026, 12, 3, 8, 42), t["fr"]) == "jeu. 3 déc. à 08:42"
    assert datefmt.range_(d1, d2, t["lt"]) == "2026 m. rugs. 12 d.–gruod. 18 d."
    assert datefmt.day(date(2026, 7, 1), t["fr"]) != datefmt.day(date(2026, 6, 1), t["fr"])  # juin/juil.


def test_admin_pages_use_the_short_date_family(admin, db, app):
    """Old pages printed '12 September–18 December 2026' and 'Submitted 3 December 2026 at 16:42'."""
    admin.cookies.set("lang", "en")
    project = _project(db, "Dates")
    stage = _stage(db, project, "Daily dates")
    _entries(db, app, _person(db, "date.person@example.org", "Date Person"), stage, 1)
    db.commit()
    hub = admin.get(f"/admin/projects/{project.id}")
    assert "12 Sep–18 Dec 2026" in hub.text and "September" not in hub.text
    entry = db.query(Entry).filter(Entry.stage_id == stage.id).one()
    from app import datefmt
    from app.views import to_local
    moment = datefmt.moment(to_local(entry.created_at, app.state.settings.tz), app.state.translations.translator("en"))
    page = admin.get(f"/admin?project={project.id}")
    assert f"Submitted {moment} · 1 answer" in page.text
    settings = admin.get(f"/admin/projects/{project.id}/settings")
    assert re.search(r"<span>Dates · [^<]* · 12 Sep–18 Dec 2026</span>", settings.text)


def test_school_days_skip_the_projects_public_holidays(admin, db):
    """CR4: 24–28 Dec 2026 is Thu, Fri, Mon; 24 and 25 Dec are Lithuanian public holidays -> 1 school day."""
    admin.cookies.set("lang", "en")
    project = _project(db, "Holiday days", end=date(2027, 1, 29))
    series = HolidaySeries(name="Winter calendar")
    series.periods.append(HolidayPeriod(name=_labels("Winter break"), start=date(2026, 12, 24),
                                        end=date(2026, 12, 28)))
    db.add(series)
    db.flush()
    project.holiday_series_id = series.id
    db.add(Absence(start=date(2026, 12, 24), end=date(2026, 12, 28), category="autre", note=None,
                   created_by=ADMIN, created_by_role="admin", student_id=project.student_id))
    db.commit()
    absences = admin.get(f"/admin/projects/{project.id}/absences")
    assert "Other · 1 school day<" in absences.text
    settings = admin.get(f"/admin/projects/{project.id}/settings?open=calendar")
    assert "1 school day excluded" in settings.text


def test_project_hub_round2_details(admin, db):
    """D17 'Not ready' is a status badge, not a fake button; D32 icons are SVG and 'Open Trends' is
    written like the section name; D5 callout lead words are bold; D45 'No extra recipients'."""
    admin.cookies.set("lang", "en")
    draft = _project(db, "Draft hub")
    draft.status = "draft"
    running = _project(db, "Running hub")
    running.status = "running"
    _stage(db, running, "Daily running")
    db.commit()
    hub = admin.get(f"/admin/projects/{draft.id}")
    assert '<span class="badge neutral a9-task-state">Not ready</span>' in hub.text
    assert 'aria-disabled="true">Not ready' not in hub.text
    hub = admin.get(f"/admin/projects/{running.id}")
    actions = re.search(r'<article class="card a9-hub-actions">(.*?)</article>', hub.text, re.S).group(1)
    assert actions.count("<svg") == 3 and "▤" not in actions
    assert "<strong>Open Trends</strong>" in actions
    page = admin.get(f"/admin?project={running.id}")
    assert ("<strong>Completion</strong> shows who is expected and who is late. "
            "<strong>Trends</strong> compares answers over time.") in page.text
    assert ">Open Trends</a>" in page.text
    settings = admin.get(f"/admin/projects/{running.id}/settings")
    assert "No extra recipients" in settings.text and "0 extra recipients" not in settings.text


def test_projects_list_puts_setup_first_with_setup_steps(admin, db):
    """D39: the draft card said '1 of 4' and came last."""
    admin.cookies.set("lang", "en")
    running = _project(db, "Alpha running")
    running.status = "running"
    _project(db, "Zulu draft").status = "draft"
    db.commit()
    page = admin.get("/admin/projects")
    assert page.status_code == 200
    main = page.text[page.text.index('<main'):]
    assert main.index("Zulu draft") < main.index("Alpha running")
    assert re.search(r"<span>\d of 4 setup steps</span>", page.text)


def test_round2_css_footer_and_mobile_breadcrumb():
    """D25 footer link colour = footer text; D27 on 390 the long project name shrinks first, the
    short crumbs and the current page keep their text."""
    base = (STATIC / "style.css").read_text()
    assert ".site-footer a { color: var(--text-3); }" in base
    css = (STATIC / "admin9.css").read_text()
    assert ".a9-crumbs a:nth-of-type(2){flex:0 1 auto;min-width:3em}" in css   # only the project name shrinks
    assert ".a9-crumbs a{flex:none;max-width:110px;" in css


def test_date_helpers_are_installed_at_startup(app):
    """Template date helpers must not depend on an admin page having rendered first."""
    env = app.state.templates.env
    for name in ("fmt_day", "fmt_range", "fmt_weekday", "fmt_moment", "fmt_month"):
        assert name in env.globals, name


def test_round3_kicker_task_state_and_mobile_form_rhythm():
    """C2 one kicker style in style.css; N2 'Not ready' sits in the text column on 390;
    N18 stacked fields in a form card keep the 22px form rhythm on 390."""
    base = (STATIC / "style.css").read_text()
    assert (".kicker, .eyebrow, .a9-kicker { font-size: 12px; font-weight: 700; line-height: 18px; "
            "letter-spacing: .06em; text-transform: uppercase; }") in base
    css = (STATIC / "admin9.css").read_text()
    assert ".a9-kicker{display:block;color:var(--accent)}" in css and "letter-spacing:.045em" not in css
    assert ".a9-task>.btn,.a9-task>form,.a9-task>.a9-task-state{grid-column:2;justify-self:start}" in css
    assert ".a9-form-card .a9-form-grid{row-gap:22px}" in css


# ---------------------------------------------------------------- round 4: section token + error pages

def _no_inline_script(html: str) -> bool:
    return all(' src="' in tag for tag in re.findall(r"<script\b[^>]*>", html))


def test_round4_one_section_title_size_token():
    base = (STATIC / "style.css").read_text()
    assert "--fs-section: 17px;" in base
    assert ".section-head9 h2, .section-head h2, .section-title { font-size: var(--fs-section);" in base
    css = (STATIC / "admin9.css").read_text()
    assert ".a9-main .section-head9 h2{margin:4px 0 0;font-size:var(--fs-section)}" in css
    for rule in (".a9-advanced-card h2,.a9-danger-zone h2,.a9-summary-help h2{margin:0;font-size:var(--fs-section)}",
                 ".a9-permission-box h2{margin:0 0 3px;font-size:var(--fs-section)}"):
        assert rule in css


def test_error_404_page_for_anonymous_user_in_their_language(client):
    for lang, title, action in (("en", "Page not found", "Sign in"), ("fr", "Page introuvable", "Se connecter"),
                                ("lt", "Puslapis nerastas", "Prisijungti")):
        client.cookies.set("lang", lang)
        page = client.get("/no/such/page")
        assert page.status_code == 404
        assert f'<html lang="{lang}">' in page.text
        assert f"<h1>{title}</h1>" in page.text and 'class="kicker"' in page.text
        assert f'<a class="btn primary" href="/">{action}</a>' in page.text
        assert "Traceback" not in page.text and "Not found" not in page.text
        assert _no_inline_script(page.text)


def test_error_403_page_explains_and_points_back_for_a_signed_in_member(new_client, login, db):
    project = _project(db, "Forbidden project")
    db.commit()
    teacher = new_client()
    assert login(teacher, "alice@school.demo.edu", name="Alice").status_code == 303
    teacher.cookies.set("lang", "en")
    page = teacher.get(f"/admin/projects/{project.id}")
    assert page.status_code == 403
    assert "<h1>You don’t have access to this page</h1>" in page.text
    assert "Error 403" in page.text
    assert page.text.count('class="btn primary"') == 1
    assert "denied." not in page.text and "Traceback" not in page.text and _no_inline_script(page.text)


def test_denied_reason_without_text_never_shows_a_raw_key(app, client):
    from app.main import Denied

    def closed():
        raise Denied("closed")

    def unknown():
        raise Denied("some_new_reason")

    app.add_api_route("/__fix10/closed", closed)
    app.add_api_route("/__fix10/unknown", unknown)
    client.cookies.set("lang", "fr")
    page = client.get("/__fix10/closed")
    assert page.status_code == 403 and "Ce questionnaire est clos." in page.text
    other = client.get("/__fix10/unknown")
    assert other.status_code == 403 and "some_new_reason" not in other.text
    assert "Cette page appartient à un projet" in other.text


def test_error_500_page_hides_the_technical_details(app):
    from fastapi.testclient import TestClient

    def boom():
        raise RuntimeError("secret internal detail")

    app.add_api_route("/__fix10/boom", boom)
    with TestClient(app, raise_server_exceptions=False) as c:
        c.cookies.set("lang", "en")
        page = c.get("/__fix10/boom")
    assert page.status_code == 500
    assert "<h1>Something went wrong</h1>" in page.text and "Error 500" in page.text
    assert "secret internal detail" not in page.text and "RuntimeError" not in page.text
    assert '<a class="btn primary" href="/">Back to the home page</a>' in page.text
    assert _no_inline_script(page.text)


def test_respondent_tab_row_is_one_scrollable_line_on_mobile(new_client, login, db):
    """Resp request: the parent tab row (Today · My submissions · Absences · Submissions · Trends …) wrapped onto two
    lines on 390. Non-admin rows are one line that scrolls, with the current tab kept in view; project-admin rows
    keep the mockup's wrapping."""
    project = _project(db, "Nav project")
    db.add(ProjectMember(project_id=project.id, email="alice@school.demo.edu", role="teacher",
                         added_by=ADMIN, added_at=datetime(2026, 9, 1)))
    db.commit()
    teacher = new_client()
    assert login(teacher, "alice@school.demo.edu", name="Alice").status_code == 303
    page = teacher.get("/fill", follow_redirects=True)
    assert 'class="container tabs-row nav7-row nav7-scroll" data-enhance="nav7-scroll"' in page.text
    base = (STATIC / "style.css").read_text()
    assert ".nav7-row.nav7-scroll { flex-wrap: nowrap; overflow-x: auto;" in base
    assert ".nav7-row.nav7-more {" in base
    js = (STATIC / "js" / "app9.js").read_text()
    assert 'register("nav7-scroll"' in js and "row.scrollLeft = Math.max(0, right - row.clientWidth + 16)" in js


def test_project_admin_tab_row_keeps_wrapping(admin, db):
    admin.cookies.set("lang", "en")
    project = _project(db, "Admin nav")
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}")
    assert 'class="container tabs-row nav7-row">' in page.text and "nav7-scroll" not in page.text


def test_error_500_page_carries_the_security_headers(app):
    """Unhandled errors are answered outside SecurityHeadersMiddleware; the handler adds the same headers."""
    from fastapi.testclient import TestClient
    from app.security import SECURITY_HEADERS

    def boom():
        raise RuntimeError("x")

    app.add_api_route("/__fix10/boom-headers", boom)
    with TestClient(app, raise_server_exceptions=False) as c:
        page = c.get("/__fix10/boom-headers")
    assert page.status_code == 500
    for key, value in SECURITY_HEADERS:
        assert page.headers.get(key.decode()) == value.decode(), key


def test_denied_with_another_4xx_status_uses_the_refusal_texts(app, client):
    """Denied("forbidden", status=422) showed the raw key r9a.err.title_422."""
    from app.main import Denied

    def unprocessable():
        raise Denied("forbidden", status=422)

    app.add_api_route("/__fix10/422", unprocessable)
    client.cookies.set("lang", "en")
    page = client.get("/__fix10/422")
    assert page.status_code == 422
    assert "r9a.err." not in page.text
    assert "<h1>You don’t have access to this page</h1>" in page.text and "Error 422" in page.text


# ---------------------------------------------------------------- demo-data QA (DEFECTS3 A1–A8)

def _running_with_draft(db, app, name):
    project = _project(db, name, start=date(2026, 11, 2), end=date(2026, 12, 18))
    project.status = "running"
    live = _stage(db, project, "Live daily")
    live.start_date = date(2026, 11, 2)
    live.setup_state = "ready"
    draft = _stage(db, project, "Unfinished draft", periodicity="weekly", position=2)
    draft.setup_state = "draft"
    person = _person(db, f"{name.split()[0].lower()}.p@example.org", "Pat Person")
    _member(db, project, person.email, "teacher")
    db.add(StageRespondent(stage_id=live.id, email=person.email))
    _entries(db, app, person, live, 3)
    db.commit()
    return project, live, draft


def test_hub_counts_live_questionnaires_and_consistent_totals(admin, db, app):
    """A1: drafts were counted as active and 'N submitted' (all entries) contradicted the percentage."""
    app.state.clock = lambda: CLOCK
    admin.cookies.set("lang", "en")
    project, _live, _draft = _running_with_draft(db, app, "Hub counts")
    page = admin.get(f"/admin/projects/{project.id}")
    assert page.status_code == 200
    assert "<strong>1 in progress · 1 draft</strong>" in page.text      # Round 10 wording (list chips)
    assert "<strong>1</strong> questionnaire in progress" in page.text   # Round 10: hero counts in-progress ones
    pct = int(re.search(r"(\d+)% of expected submissions", page.text).group(1))
    sub, total = (int(x) for x in re.search(r"<strong>(\d+)</strong> of (\d+) expected submitted", page.text).groups())
    exp = int(re.search(r"<strong>(\d+)</strong> still expected", page.text).group(1))
    assert total == sub + exp > 0 and round(100 * sub / total) == pct


def test_completion_pages_list_live_questionnaires_with_short_dates(admin, db, app):
    """A2: drafts in the questionnaire filter, 'Teacher' header on every questionnaire, duplicate
    'Completion' heading, dd.mm.yyyy dates, no scroll hint."""
    admin.cookies.set("lang", "en")
    project, live, draft = _running_with_draft(db, app, "Completion live")
    page = admin.get(f"/admin/projects/{project.id}/fill")
    assert page.status_code == 200
    select = re.search(r'<select id="f-stage" name="stage">(.*?)</select>', page.text, re.S).group(1)
    assert f'value="{live.id}"' in select and f'value="{draft.id}"' not in select
    assert '<th scope="col">Respondent</th>' in page.text
    assert page.text.count(">Completion</h") == 1
    assert "2 Nov–18 Dec 2026 · 1 questionnaire" in page.text and "02.11.2026" not in page.text
    assert 'class="table-wrap" data-enhance="scroll-hint"' in page.text
    assert 'register("scroll-hint"' in (STATIC / "js" / "app9.js").read_text()
    assert "table.fill th.per, table.fill td.fc { width: 92px; min-width: 92px; }" in (STATIC / "r5-common.css").read_text()
    tpl = (ROOT / "app" / "templates" / "admin9" / "reader_completion.html").read_text()
    assert '<nav class="a9-crumbs"><a href="/projects?project={{ c.id }}">{{ cm.name }}</a>' in tpl   # A6 readers


def test_settings_domains_absences_and_load_more_wording(admin, db, app):
    """A4 no '— ' domain summary; A5 'Load N more', 'Respondent · Reader', date tiles without the current
    year; A3 one action column."""
    app.state.clock = lambda: CLOCK
    admin.cookies.set("lang", "en")
    project = _project(db, "Wording")
    stage = _stage(db, project, "Daily wording")
    _entries(db, app, _person(db, "w.person@example.org", "W Person"), stage, 23)
    _member(db, project, "rp@example.org", "parent", read_access=True)
    db.add(Absence(start=date(2026, 11, 23), end=date(2026, 11, 24), category="autre", note=None,
                   created_by=ADMIN, created_by_role="admin", student_id=project.student_id))
    db.commit()
    settings = admin.get(f"/admin/projects/{project.id}/settings")
    summary = re.search(r'id="section-domains".*?<span>([^<]*)</span>', settings.text, re.S).group(1)
    assert "—" not in summary
    from app import access
    rules = sorted({d for r in ("teacher", "parent", "student", "reader") for d in access.effective_domains(db, project.id, r)})
    assert summary == ("Invitations allowed only for " + ", ".join(f"@{d}" for d in rules) if rules
                       else "Invitations open to any e-mail address")
    page = admin.get(f"/admin?project={project.id}&range=last30")
    assert ">Load 3 more</a>" in page.text
    members = admin.get(f"/admin/projects/{project.id}/members")
    assert "Respondent · Reader" in members.text
    absences = admin.get(f"/admin/projects/{project.id}/absences")
    assert "<strong>23–24</strong><span>Nov</span>" in absences.text
    css = (STATIC / "admin9.css").read_text()
    assert ".a9-absence-list>article>div:last-child{display:grid;grid-template-columns:96px 132px;" in css


def test_mobile_admin_tab_row_and_students_tab(app):
    """A6: wrapped admin tab lines start at the same edge; A7: Students sits after Projects in every global
    admin row (it was missing once a project was chosen, e.g. on /fill)."""
    base = (STATIC / "style.css").read_text()
    assert ".nav7-row:not(.nav7-scroll) { padding-left: 9px; }" in base
    env = app.state.templates.env
    tpl = env.get_template("_nav7.html")
    t = app.state.translations.translator("en")
    nav7 = {"management_tabs": [{"id": "today", "label_key": "r9c.nav.today", "url": "/fill"},
                                {"id": "projects", "label_key": "nav.projects", "url": "/admin/projects"},
                                {"id": "users", "label_key": "nav.users", "url": "/admin/teachers"}],
            "project_id": 7, "manages_any": True, "owner": False, "fill_count": 0}

    class Req:
        class url:
            path = "/fill"
    html = tpl.render(nav7=nav7, t=t, request=Req, r9_active_tab=lambda *a: False)
    labels = re.findall(r'class="tab"[^>]*>([^<]+)</a>', html)
    assert labels[:3] == ["Today", "Projects", t("nav.students")]


def test_closed_edit_window_page_names_the_reason_and_keeps_the_project(new_client, login, db, app):
    """A8: the 403 for a closed edit window said 'You don’t have access'; it lost the project context and
    pointed to 'my projects'."""
    project = _project(db, "Closed edit")
    project.status = "finished"
    stage = _stage(db, project, "Daily closed")
    stage.setup_state = "ready"
    _member(db, project, "pa@school.demo.edu", "parent")
    db.add(StageRespondent(stage_id=stage.id, email="pa@school.demo.edu"))
    db.commit()
    parent = new_client()
    assert login(parent, "pa@school.demo.edu", name="Pa").status_code == 303
    parent.cookies.set("lang", "en")
    user = db.query(User).filter(User.email == "pa@school.demo.edu").one()
    entry = Entry(user_id=user.id, stage_id=stage.id, period_key="2026-11-30", observed_on=date(2026, 11, 30),
                  author_role="parent", answers={}, created_at=datetime(2026, 11, 30, 18), updated_at=datetime(2026, 11, 30, 18))
    db.add(entry)
    db.commit()
    page = parent.get(f"/entries/{entry.id}/edit")
    assert page.status_code == 403
    assert "<h1>This submission can no longer be changed</h1>" in page.text
    assert "The edit window for this submission has closed." in page.text
    assert '<a class="btn primary" href="/entries">Back to My submissions</a>' in page.text
    assert "Closed edit" in page.text.split("<main", 1)[0]          # project context kept in the header


def test_legacy_create_stage_makes_a_live_questionnaire(db):
    """campaigns.create_stage() builds complete questionnaires: they must not count as wizard drafts."""
    from datetime import date
    from app import campaigns as C
    from app.db import Campaign, Student
    student = Student(name="Live Learner", class_label="5e")
    db.add(student)
    db.flush()
    project = Campaign(name={"en": "Live"}, start_date=date(2027, 1, 4), status="draft",
                       final_thanks={}, student_id=student.id)
    db.add(project)
    db.flush()
    stage = C.create_stage(db, project, {
        "name": {"en": "Weekly"}, "instruction": {}, "thanks": {}, "start_date": date(2027, 1, 4),
        "end_date": date(2027, 3, 26), "periodicity": "weekly", "school_days_only": True,
        "reminders_on": False, "respondents": []})
    assert (stage.setup_state, stage.wizard_step) == ("ready", 5)


# ---------------------------------------------------------------- completion timeline (A2, charts.py)

def test_timeline_leaves_out_drafts_and_draws_lesson_days_and_clean_week_labels(app, db):
    from app import campaigns as C, charts
    t = app.state.translations.translator("en")
    project = _project(db, "Timeline", start=date(2026, 9, 14), end=date(2026, 12, 18))
    project.status = "running"
    daily = _stage(db, project, "Daily live")
    daily.start_date = date(2026, 9, 14)
    draft = _stage(db, project, "Untitled draft", periodicity="weekly", position=2)
    draft.setup_state = "draft"
    lessons = _stage(db, project, "Per lesson", periodicity="custom", position=3)
    lessons.start_date = date(2026, 9, 14)
    db.commit()
    # (1) drafts are not on the calendar; a draft with submissions counts as live
    assert C.live_stage_ids(db, project.stages) == {daily.id, lessons.id}
    tl = charts.campaign_timeline(db, project, date(2026, 12, 3), app.state.settings.tz, "admin", t, "en")
    assert [s["name"].split(". ", 1)[1] for s in tl["stages"]] == ["Daily live", "Per lesson"]
    # (2) a per-lesson row gets one cell per lesson day (it was one outline over the whole term)
    sch = [sd for sd in C.schedule(project) if sd.stage.id == lessons.id]
    days = [(date(2026, 11, 16), "filled"), (date(2026, 11, 18), "missed"), (date(2026, 12, 3), "open"),
            (date(2026, 12, 9), "no_lesson"), (date(2026, 12, 10), "upcoming")]
    out = charts.timeline(sch, date(2026, 12, 3), [{"key": "a@x.org", "label": "A", "stage_ids": {lessons.id}}],
                          {}, t, "en", custom_days={("a@x.org", lessons.id): days})
    cells = out["rows"][0]["cells"]
    assert [c["state"] for c in cells] == ["filled", "missed", "open", "upcoming"]
    span = out["right"] - out["label_w"]
    assert all(c["w"] < span / 20 for c in cells)
    # (3) the week label of Mon 28 Sep would be crossed by the 1 October divider -> dropped, grid line kept
    labels = {w["label"] for w in tl["weeks"]}
    assert "28 Sep" not in labels and "21 Sep" in labels and len(tl["weeks"]) >= 13
    assert tl["today_label"] == "Today · 3 Dec" and not any("." in label for label in labels)


def test_truncated_breadcrumbs_end_at_their_ellipsis():
    """Mobile breadcrumbs left a gap between 'Demo — term…' and '›' (CSS ellipsis keeps the box width).
    app9.js shortens every overflowing crumb link to fit and keeps the full name as its title."""
    js = (STATIC / "js" / "app9.js").read_text()
    assert 'document.querySelectorAll(".a9-crumbs a, .r9-crumbs a, .crumbs a")' in js
    assert "link.title = full;" in js and 'document.addEventListener("DOMContentLoaded", fitCrumbs);' in js


# ---------------------------------------------------------------- prod feedback: /admin/projects + Absences tab

def test_old_project_urls_redirect_permanently_with_query(admin, db):
    project = _project(db, "Moved")
    db.commit()
    old = admin.get(f"/admin/campaigns/{project.id}/settings?open=calendar&x=1")
    assert old.status_code == 301
    assert old.headers["location"] == f"/admin/projects/{project.id}/settings?open=calendar&x=1"
    assert admin.get("/admin/campaigns").headers["location"] == "/admin/projects"
    assert admin.get("/admin/campaignsx").status_code == 404           # only the exact prefix is moved
    assert admin.get(f"/admin/projects/{project.id}/settings").status_code == 200


def test_old_project_url_post_still_works_without_redirect(admin, db):
    project = _project(db, "Old form")
    db.commit()
    page = admin.get(f"/admin/projects/{project.id}/absences?new=1")
    token = re.findall(r'name="csrf_token" value="([^"]+)"', page.text)[-1]
    saved = admin.post(f"/admin/campaigns/{project.id}/absences", data={
        "csrf_token": token, "start": "2026-11-23", "end": "2026-11-24", "category": "autre", "note": "Old tab"},
        follow_redirects=False)
    assert saved.status_code == 303
    assert saved.headers["location"] == f"/admin/projects/{project.id}/absences"
    db.expire_all()
    assert db.query(Absence).filter(Absence.note == "Old tab").count() == 1


def test_project_tab_is_called_absences_and_is_current_on_the_absences_page(admin, db):
    for lang, label in (("en", "Absences"), ("fr", "Absences"), ("lt", "Nebuvimai")):
        admin.cookies.set("lang", lang)
        project = _project(db, f"Tab {lang}")
        db.commit()
        page = admin.get(f"/admin/projects/{project.id}/absences")
        assert page.status_code == 200
        assert (f'<a href="/admin/projects/{project.id}/absences" class="tab" aria-current="page">{label}</a>'
                in page.text)
        assert "Respondents</a>" not in page.text and "Répondants</a>" not in page.text
        hub = admin.get(f"/admin/projects/{project.id}")
        assert f'<a href="/admin/projects/{project.id}" class="tab" aria-current="page">' in hub.text


def test_no_old_project_path_left_in_rendered_admin_pages(admin, db, app):
    admin.cookies.set("lang", "en")
    project = _project(db, "Crawl")
    stage = _stage(db, project, "Crawl daily")
    project.status = "running"
    _entries(db, app, _person(db, "crawl.p@example.org", "Crawl Person"), stage, 2)
    db.commit()
    pid = project.id
    pages = ["/admin/projects", "/admin/projects/new", f"/admin/projects/{pid}", f"/admin/projects/{pid}/members",
             f"/admin/projects/{pid}/members/invite", f"/admin/projects/{pid}/absences",
             f"/admin/projects/{pid}/absences?new=1", f"/admin/projects/{pid}/settings",
             f"/admin/projects/{pid}/fill", f"/admin/projects/{pid}/charts",
             f"/admin/projects/{pid}/questionnaires/new", f"/admin/projects/{pid}/questionnaire-structure",
             f"/admin?project={pid}", f"/admin/stages/{stage.id}", "/admin/students"]
    for path in pages:
        page = admin.get(path, follow_redirects=True)
        assert page.status_code == 200, path
        assert "/admin/campaigns" not in page.text, path
    for root in (ROOT / "app", ROOT / "scripts"):
        for f in root.rglob("*"):
            if f.suffix in (".py", ".html", ".txt", ".js", ".json") and f.name != "legacy_paths.py":
                assert "/admin/campaigns" not in f.read_text(encoding="utf-8"), f
