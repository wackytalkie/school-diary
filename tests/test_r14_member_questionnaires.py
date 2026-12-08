"""Round 14 (item 1): Manage access lists the project's questionnaires for the member's role and saves who answers."""
from __future__ import annotations

import html
import re
from datetime import date, datetime

import pytest
from sqlalchemy import select

from app import campaigns as C
from app.db import Entry, ProjectMember, Question, ScheduleVersion, StageRespondent
from tests.conftest import csrf
from tests.helpers5 import account, campaign, entry

T, OTHER = "teach14@school.demo.edu", "other14@school.demo.edu"
PARENT, READER = "parent14@example.org", "reader14@example.org"
NOW = (date(2026, 12, 8), date(2027, 1, 31))
NOT_SAVED = '<p class="alert-title">Not saved</p>'


class World:
    def __init__(self, project, stages):
        self.project, self.stages = project, stages
        self.ids = {name: stage.id for name, stage in stages.items()}


def _stage(name, dates=NOW, per="daily", resp=(), **extra):
    return {"name": name, "start": dates[0], "end": dates[1], "per": per, "resp": list(resp),
            "questions": [{"key": "r14_" + re.sub(r"\W", "_", name.lower())}], **extra}


@pytest.fixture
def world(app, db, admin):
    app.state.clock = lambda: datetime(2026, 12, 8, 9, 30)
    admin.cookies.set("lang", "en")
    account(db, T, "Sandra Teacher")
    account(db, OTHER, "Other Teacher")
    account(db, PARENT, "Paul Parent", role="parent")
    account(db, READER, "Rita Reader", role="reader")
    project, stages = campaign(db, "Follow-up diary", date(2026, 11, 2), [
        _stage("Active", resp=[T, OTHER]),
        _stage("Scheduled", (date(2026, 12, 10), date(2026, 12, 20)), "once", [OTHER]),
        _stage("Draft", (date(2026, 12, 21), date(2027, 1, 15)), "once"),
        _stage("Finished", (date(2026, 11, 2), date(2026, 11, 27)), resp=[T]),
        _stage("Archived", resp=[T]),
        _stage("For parents", resp=[PARENT]),
        _stage("Hidden question", resp=[T]),
        _stage("Custom", per="custom", resp=[T, OTHER]),
    ])
    by_name = {stage.name["fr"]: stage for stage in stages}
    by_name["Draft"].setup_state = "draft"
    by_name["Archived"].archived_at = datetime(2026, 12, 1)
    for name, stage in by_name.items():
        question = db.scalar(select(Question).where(Question.stage_id == stage.id))
        question.roles = ["parent"] if name == "For parents" else ["teacher"]
        question.hidden = name == "Hidden question"
    for email, role in ((T, "teacher"), (OTHER, "teacher"), (PARENT, "parent"), (READER, "reader")):
        db.add(ProjectMember(project_id=project.id, email=email, role=role))
    db.commit()
    return World(project, by_name)


def _url(world, email=T):
    return f"/admin/projects/{world.project.id}/members/{email}/access"


def _rows(text):
    """[(id, checked, name, schedule, badge class, status)] in page order; every row also announces its id."""
    rows = [(int(sid), bool(on), name, schedule, badge, status) for sid, on, name, schedule, badge, status in re.findall(
        r'name="questionnaires" value="(\d+)"( checked)?>.*?<strong>(.*?)</strong><small>(.*?)</small>'
        r'(?:<small class="a9-member-q-warn">.*?</small>)?</span>'
        r'<span class="badge (\w+)">(.*?)</span></label>', html.unescape(text), re.S)]
    assert [int(sid) for sid in re.findall(r'name="questionnaires_shown" value="(\d+)"', text)] == [r[0] for r in rows]
    return rows


def _page(client, world, email=T, lang="en"):
    client.cookies.set("lang", lang)
    response = client.get(_url(world, email))
    assert response.status_code == 200
    return html.unescape(response.text)


def _save(client, world, ticked, shown=("Active", "Scheduled", "Draft", "Custom"), email=T, **fields):
    ids = world.ids
    return client.post(_url(world, email), data={
        "csrf_token": csrf(client), "trends_access": "inherit", **fields,
        "questionnaires_shown": [str(ids.get(x, x)) for x in shown],
        "questionnaires": [str(ids.get(x, x)) for x in ticked]})


def _answering(db, world, email=T):
    db.expire_all()
    mine = set(db.scalars(select(StageRespondent.stage_id).where(StageRespondent.email == email)).all())
    return {name for name, sid in world.ids.items() if sid in mine}


# --------------------------------------------------------------------------- what is listed

def test_rows_by_role_and_status(admin, world):
    ids = world.ids
    assert _rows(_page(admin, world)) == [
        (ids["Active"], True, "Active", "Daily · school days · 8 Dec 2026–31 Jan 2027", "ok", "Active"),
        (ids["Scheduled"], False, "Scheduled", "Once · 10–20 Dec 2026", "neutral", "Scheduled · from 10 Dec"),
        (ids["Draft"], False, "Draft", "Once · 21 Dec 2026–15 Jan 2027", "warn", "Draft"),
        (ids["Custom"], True, "Custom", "Custom · 8 Dec 2026–31 Jan 2027", "ok", "Active")]
    assert [row[2] for row in _rows(_page(admin, world, PARENT))] == ["For parents"]


def test_schedule_wording(admin, db, world):
    weekly, every_day, open_end = world.stages["Active"], world.stages["Scheduled"], world.stages["Draft"]
    weekly.periodicity, weekly.due_weekday = "weekly", 4
    every_day.periodicity, every_day.school_days_only = "daily", False
    open_end.end_date = None
    db.commit()
    assert [row[3] for row in _rows(_page(admin, world))][:3] == [
        "Weekly · Fridays · 8 Dec 2026–31 Jan 2027", "Daily · every day · 10–20 Dec 2026",
        "Once · 21 Dec 2026 – No end date"]
    open_end.start_date = None
    db.commit()
    assert _rows(_page(admin, world))[2][3] == "Not set yet"


@pytest.mark.parametrize("lang, title, intro, hint, parents, reader", [
    ("en", "Questionnaires", "Questionnaires of this project that teachers answer. Tick the ones Sandra Teacher answers.",
     "Changes apply when you save. Answers already given stay.",
     "This project has no active, scheduled or draft questionnaire for parents.",
     "Readers do not answer questionnaires."),
    ("fr", "Questionnaires", "Questionnaires de ce projet auxquels répondent les enseignants. "
     "Cochez ceux auxquels Sandra Teacher répond.",
     "Les changements s’appliquent à l’enregistrement. Les réponses déjà données sont conservées.",
     "Ce projet n’a aucun questionnaire actif, programmé ou en brouillon pour les parents.",
     "Les lecteurs ne répondent pas aux questionnaires."),
    ("lt", "Klausimynai", "Šio projekto klausimynai, į kuriuos atsako mokytojai. "
     "Pažymėkite tuos, į kuriuos atsako Sandra Teacher.",
     "Pakeitimai įsigalioja išsaugojus. Jau pateikti atsakymai išlieka.",
     "Šiame projekte nėra vykdomų, suplanuotų ar juodraštinių klausimynų tėvams.",
     "Skaitytojai į klausimynus neatsako."),
])
def test_texts_and_the_one_line_without_questionnaires(admin, db, world, lang, title, intro, hint, parents, reader):
    text = _page(admin, world, lang=lang)
    assert f'<h2 id="member-q-title">{title}</h2>' in text and f"<p>{intro}</p>" in text and f"<p>{hint}</p>" in text
    world.stages["For parents"].archived_at = datetime(2026, 12, 1)
    db.commit()
    for email, line in ((PARENT, parents), (READER, reader)):
        text = _page(admin, world, email, lang)
        assert f"<p>{line}</p>" in text and "a9-member-q-list" not in text and hint not in text and "r14a." not in text


def test_every_text_exists_in_three_languages(app):
    catalogs = app.state.translations.catalogs
    keys = {lang: {key for key in catalogs[lang] if key.startswith("r14a.")} for lang in ("fr", "lt", "en")}
    assert len(keys["en"]) >= 10 and keys["fr"] == keys["lt"] == keys["en"]


# --------------------------------------------------------------------------- saving

def test_save_adds_and_removes_together_with_access(admin, db, world):
    entry(db, T, world.stages["Active"], "2026-12-08", {"r14_active": 3})
    response = _save(admin, world, ["Scheduled", "Draft", "Custom"], read_access="1", trends_access="allow")
    assert response.status_code == 303 and response.headers["location"].endswith("/members")
    # Active removed, Scheduled and the draft added; rows that were not on the page are untouched.
    assert _answering(db, world) == {"Scheduled", "Draft", "Custom", "Finished", "Archived", "Hidden question"}
    assert _answering(db, world, OTHER) == {"Active", "Scheduled", "Custom"}
    member = db.get(ProjectMember, (world.project.id, T))
    assert member.read_access is True and member.trends_access is True
    assert [e.answers for e in db.scalars(select(Entry).where(Entry.stage_id == world.ids["Active"]))] == [{"r14_active": 3}]
    assert world.stages["Draft"].setup_state == "draft"                     # ticking a draft does not launch it
    assert "Saved at 11:30" in admin.get(response.headers["location"]).text
    assert [row[1] for row in _rows(_page(admin, world))] == [False, True, True, True]


def test_everything_can_be_unticked(admin, db, world):
    assert _save(admin, world, []).status_code == 303
    assert _answering(db, world) == {"Finished", "Archived", "Hidden question"}


def test_a_post_without_the_block_changes_no_respondent(admin, db, world):
    before = _answering(db, world)
    assert _save(admin, world, [], shown=[], read_access="1").status_code == 303
    assert _answering(db, world) == before and db.get(ProjectMember, (world.project.id, T)).read_access is True


def test_saving_twice_keeps_the_first_assignment(admin, db, world):
    def added():
        db.expire_all()
        return db.get(StageRespondent, (world.ids["Active"], T)).added_at
    before = added()
    assert _save(admin, world, ["Active"]).status_code == _save(admin, world, ["Active"]).status_code == 303
    assert added() == before == datetime(2026, 1, 1)


def test_custom_schedule_survives_removal_and_return(admin, db, world):
    """As in the editor's Respondents section: only the respondent place changes, never the personal schedules."""
    sid = world.ids["Custom"]
    for email in (T, OTHER):
        db.add(ScheduleVersion(stage_id=sid, email=email, subject_id=None, row_key="person", weekdays=[0, 2],
                               effective_from=date(2026, 12, 8), time_mode="evening", reminder_delay=1))
    db.commit()

    def schedules():
        return sorted((v.email, v.weekdays) for v in db.scalars(select(ScheduleVersion).where(ScheduleVersion.stage_id == sid)))
    before = schedules()
    assert _save(admin, world, ["Active"]).status_code == 303
    assert "Custom" not in _answering(db, world) and "Custom" in _answering(db, world, OTHER) and schedules() == before
    assert _save(admin, world, ["Active", "Custom"]).status_code == 303
    assert "Custom" in _answering(db, world) and schedules() == before and len(before) == 2


# --------------------------------------------------------------------------- refusals: nothing is half-saved

def _unchanged(db, world, before):
    assert _answering(db, world) == before
    member = db.get(ProjectMember, (world.project.id, T))
    assert (member.read_access, member.trends_access, member.is_admin) == (False, None, False)


@pytest.mark.parametrize("ticked, shown", [
    (["foreign"], ["foreign"]),                         # another project's questionnaire
    (["Active", "foreign"], ["Active", "Draft"]),       # ticked without having been a row
    (["Finished"], ["Finished"]), (["Archived"], ["Archived"]), (["For parents"], ["For parents"]),
    (["abc"], ["abc"]), (["999999"], ["999999"]),
])
def test_ids_outside_the_list_are_refused(admin, db, world, ticked, shown):
    _project, (foreign,) = campaign(db, "Foreign", date(2026, 12, 1), [_stage("Foreign")])
    world.ids["foreign"] = foreign.id
    before = _answering(db, world)
    response = _save(admin, world, ticked, shown, read_access="1", trends_access="allow")
    assert response.status_code == 422 and NOT_SAVED in response.text
    assert '<p class="error" role="alert">The list of questionnaires has changed.' in response.text
    _unchanged(db, world, before)


def test_refused_access_saves_no_questionnaire_and_keeps_the_choices(admin, db, world):
    before = _answering(db, world)
    response = _save(admin, world, ["Draft"], trends_access="nonsense", read_access="1")
    assert response.status_code == 422 and NOT_SAVED in response.text
    _unchanged(db, world, before)
    assert [(row[2], row[1]) for row in _rows(response.text)] == [
        ("Active", False), ("Scheduled", False), ("Draft", True), ("Custom", False)]
    assert 'name="read_access" value="1" checked' in response.text


def test_blocked_account_gets_nothing_new_but_can_be_removed(admin, db, world):
    account(db, T, "Sandra Teacher", blocked=True)
    before = _answering(db, world)
    response = _save(admin, world, ["Active", "Draft"], read_access="1")
    assert response.status_code == 422 and "the account is blocked" in response.text
    _unchanged(db, world, before)
    assert _save(admin, world, ["Custom"]).status_code == 303
    assert _answering(db, world) == before - {"Active"}


# --------------------------------------------------------------------------- read-only projects and rights

def test_cancelled_project_has_no_block_and_takes_no_choice(admin, db, world):
    world.project.status = C.CANCELLED
    db.commit()
    text = _page(admin, world)
    assert 'name="read_access"' in text and "a9-member-q" not in text
    before = _answering(db, world)
    # The draft alone: it keeps its status in a cancelled project (the others count as finished).
    response = _save(admin, world, ["Draft"], ["Draft"], read_access="1")
    assert response.status_code == 422 and "The list of questionnaires has changed." in response.text
    _unchanged(db, world, before)


def test_archived_project_stays_read_only(admin, db, world):
    world.project.status, world.project.archived_at = C.FINISHED, datetime(2026, 12, 8)
    db.commit()
    before = _answering(db, world)
    assert admin.get(_url(world)).status_code == 303
    assert _save(admin, world, ["Draft"], read_access="1").status_code == 403
    _unchanged(db, world, before)


def test_csrf_and_project_admin_only(admin, db, world, new_client, login):
    before = _answering(db, world)
    data = {"questionnaires_shown": str(world.ids["Draft"]), "questionnaires": str(world.ids["Draft"])}
    assert admin.post(_url(world), data=data).status_code in (400, 403)
    teacher = new_client()
    login(teacher, OTHER)
    assert teacher.get(_url(world)).status_code in (403, 404)
    assert teacher.post(_url(world), data={**data, "csrf_token": csrf(teacher)}).status_code in (403, 404)
    _unchanged(db, world, before)
    db.get(ProjectMember, (world.project.id, OTHER)).is_admin = True          # a project admin may
    db.commit()
    assert teacher.post(_url(world), data={**data, "csrf_token": csrf(teacher)}).status_code == 303
    assert _answering(db, world) == before | {"Draft"}


def test_a_ticked_teacher_without_a_custom_schedule_is_told_where_to_set_it(admin, db, world):
    """Round 14 (owner's choice): in a custom-schedule questionnaire nothing is expected from a person until their
    schedule is set — the row says so and links to that questionnaire's schedule; with a schedule, no line."""
    sid = world.ids["Custom"]
    warn = re.compile(r'<small class="a9-member-q-warn">No schedule for this person yet — '
                      rf'<a href="/admin/stages/{sid}\?section=schedule#custom-schedule">set it</a></small>')
    assert warn.search(html.unescape(_page(admin, world)))
    assert len(re.findall("a9-member-q-warn", _page(admin, world))) == 1      # only the custom questionnaire
    db.add(ScheduleVersion(stage_id=sid, email=T, subject_id=None, row_key="person", weekdays=[0, 2],
                           effective_from=date(2026, 12, 8), time_mode="evening", reminder_delay=1))
    db.commit()
    assert "a9-member-q-warn" in _page(admin, world)          # a teacher's schedule is per subject, not "person"
    from app import lists, schedules as S
    from app.db import ProjectTeacherSubject, Stage
    subject = lists.items(db, lists.SUBJECT)[0]
    db.add(ProjectTeacherSubject(project_id=world.project.id, email=T, subject_id=subject.id, position=1))
    db.flush()
    S.save_schedule(db, db.get(Stage, sid), T, subject.id, {"weekdays": [0, 2], "time_mode": "morning",
                    "reminder_delay": 1}, date(2026, 12, 8), existing_stage=False, role="teacher")
    db.commit()
    assert "a9-member-q-warn" not in _page(admin, world)
    for lang, text in (("fr", "Pas encore de calendrier pour cette personne"),
                       ("lt", "Šiam asmeniui tvarkaraštis dar nenustatytas")):
        db.query(ScheduleVersion).filter_by(stage_id=sid, email=T).delete()
        db.commit()
        assert text in html.unescape(_page(admin, world, lang=lang))
