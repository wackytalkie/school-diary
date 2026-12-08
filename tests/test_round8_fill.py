from __future__ import annotations

import csv
import io
import re
from datetime import datetime
from html import unescape
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook
from sqlalchemy import event, select

from app import fill as F, hierarchy as H
from app import mailer, qstore, schedules as S
from app.db import Campaign, Entry, Question, QuestionCategory, QuestionGroup, Stage, User
from app.entryviews import EntryFilters, list_entries
from app.export import R8_COLUMNS, build_csv, build_xlsx
from app.questions import NA_SENTINEL
from scripts.seed_demo import (ANONYMOUS_TEACHER, PEOPLE, PARENTS, PROJECT_ADMIN, READER, TODAY,
                               create_demo)
from tests.conftest import csrf
from tests.helpers5 import account, campaign, entry as make_entry

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def r8_fill_demo(app, db, new_client, login):
    app.state.clock = lambda: datetime.combine(TODAY, datetime.min.time()).replace(hour=10)
    owner = new_client()
    assert login(owner, "owner@demo.edu", name="Owner").status_code == 303
    seeded = create_demo(app)
    db.expire_all()
    project = db.get(Campaign, seeded["project_id"])
    stages = {(row.name or {}).get("fr"): row for row in project.stages}
    teacher_stage = stages["Questionnaire enseignant par cours"]
    parent_stage = stages["Questionnaire parent quotidien"]

    # Keep one real custom-schedule event open for the fill form.
    expected = S.open_days(db, teacher_stage, ANONYMOUS_TEACHER, TODAY)
    if not expected:
        candidates = [item for email, subject_id in S.participant_rows(db, teacher_stage)
                      if email == ANONYMOUS_TEACHER
                      for item in S.expected_days(db, teacher_stage, email, teacher_stage.start_date,
                                                  TODAY, subject_id)
                      if TODAY <= item.possible_until and S.entry_for(db, item) is not None
                      and S.no_lesson_for(db, item) is None]
        assert candidates
        db.delete(S.entry_for(db, candidates[-1]))
        db.commit()
        expected = S.open_days(db, teacher_stage, ANONYMOUS_TEACHER, TODAY, candidates[-1].subject_id)
    fill_event = expected[0]

    # A deterministic current parent entry drives read-only, edit and export assertions.
    parent_user = db.scalar(select(User).where(User.email == PARENTS[0]))
    period = F.C.period_at(F.C.stage_dates(parent_stage), TODAY)
    entry = F.period_entry(db, parent_stage.id, parent_user.id, period.key)
    if entry is None:
        entry = Entry(user_id=parent_user.id, created_at=datetime.combine(TODAY, datetime.min.time()).replace(hour=8),
                      updated_at=datetime.combine(TODAY, datetime.min.time()).replace(hour=8),
                      answers={}, stage_id=parent_stage.id, period_key=period.key, observed_on=TODAY,
                      author_role="parent")
        db.add(entry)
        db.flush()
    grouped_scale = db.scalar(select(Question).where(
        Question.stage_id == parent_stage.id, Question.type == "scale", Question.group_id.is_not(None))
        .order_by(Question.id))
    change = db.scalar(select(Question).where(
        Question.stage_id == parent_stage.id, Question.type == "change").order_by(Question.id))
    answers = dict(entry.answers or {})
    answers[grouped_scale.key] = NA_SENTINEL
    answers[change.key] = 1
    entry.answers = answers
    entry.author_role = "parent"
    db.commit()

    clients = {"owner": owner}
    names = {email: name for email, name, _role in PEOPLE}
    for key, email in (("teacher", ANONYMOUS_TEACHER), ("parent", PARENTS[0]), ("reader", READER)):
        client = new_client()
        assert login(client, email, name=names[email]).status_code == 303
        clients[key] = client
    return {
        "project": project, "teacher_stage": teacher_stage, "parent_stage": parent_stage,
        "event": fill_event, "entry": entry, "scale": grouped_scale, "change": change,
        "clients": clients,
    }


def _english(client):
    response = client.get("/lang/en")
    assert response.status_code in (302, 303)


def test_fill_renders_hierarchy_change_na_and_sticky_actions_in_all_locales(r8_fill_demo, db):
    client = r8_fill_demo["clients"]["teacher"]
    event = r8_fill_demo["event"]
    stage = r8_fill_demo["teacher_stage"]
    expected = {
        "en": ("Can't assess", "Save progress"),
        "fr": ("Impossible d'évaluer", "Enregistrer la progression"),
        "lt": ("Negaliu įvertinti", "Išsaugoti eigą"),
    }
    for lang, labels in expected.items():
        response = client.get(f"/lang/{lang}")
        assert response.status_code in (302, 303)
        page = client.get(f"/fill/{stage.id}?day={event.day.isoformat()}&subject_id={event.subject_id}")
        assert page.status_code == 200
        visible = unescape(page.text)
        assert labels[0] in visible and labels[1] in visible
        assert 'class="r9-form-layout' in page.text
        assert 'class="card r9-question' in page.text
        assert 'value="1"' in page.text and ">+1<" in page.text
        assert 'value="na"' in page.text
        assert ' style=' not in page.text
        assert re.search(r'<div class="r9-savebar">.*?<button[^>]+name="action" value="save"', page.text, re.S)

    # The same action pattern is wired to the real entry edit form.
    parent = r8_fill_demo["clients"]["parent"]
    edit = parent.get(f"/entries/{r8_fill_demo['entry'].id}/edit")
    assert edit.status_code == 200
    assert 'class="r9-savebar"' in edit.text


def test_round8_fill_css_contract_is_sticky_safe_area_and_mobile_stacked():
    css = (ROOT / "app" / "static" / "r5-user.css").read_text(encoding="utf-8")

    def declarations(selector: str, text: str = css) -> dict[str, str]:
        match = re.search(re.escape(selector) + r"\s*\{([^}]+)\}", text)
        assert match, selector
        return {name.strip(): value.strip() for name, value in
                (part.split(":", 1) for part in match.group(1).split(";") if ":" in part)}

    sticky = declarations(".r8f-action-bar")
    assert sticky["position"] == "sticky" and sticky["bottom"] == "0"
    assert "env(safe-area-inset-bottom)" in sticky["padding"]
    mobile = css[css.index("@media (max-width: 720px)", css.index("Round 8 fill hierarchy")):]
    assert declarations(".r8f-scale-seg", mobile)["flex-direction"] == "column"
    mobile_bar = declarations(".r8f-action-bar", mobile)
    assert mobile_bar["margin-right"] == "-16px" and mobile_bar["margin-left"] == "-16px"


def test_form_stream_supports_all_four_heading_switch_combinations(r8_fill_demo, db):
    stage = r8_fill_demo["teacher_stage"]
    client = r8_fill_demo["clients"]["teacher"]
    event = r8_fill_demo["event"]
    for show_categories, show_groups in ((False, False), (True, False), (False, True), (True, True)):
        stage.show_categories, stage.show_groups = show_categories, show_groups
        db.commit()
        items = F.form_questions(db, stage.id, role="teacher")
        types = [item["type"] for item in items]
        assert ("r8_category" in types) is show_categories
        assert ("r8_group" in types) is show_groups
        assert len(items) == sum(t not in ("r8_category", "r8_group") for t in types)
        page = client.get(f"/fill/{stage.id}?day={event.day.isoformat()}&subject_id={event.subject_id}")
        assert page.status_code == 200
        assert ('class="card r9-section-nav' in page.text or
                'class="card r9-sections' in page.text)
        rendered_groups = [item for section in page.context["sections"] for item in section["items"]
                           if item["type"] == "r8_group"]
        assert bool(rendered_groups) is show_groups
        if show_categories:
            category_labels = [item["label"]["fr"] for item in items
                               if item["type"] == "r8_category"]
            rendered_names = [section["name"] for section in page.context["sections"]]
            # Round 9 (owner, 2026-12-05): ungrouped questions before the first category form "Général".
            assert rendered_names[0] == "Général"
            assert all(any(label.endswith(name) for label in category_labels)
                       for name in rendered_names[1:])


def test_fill_omits_empty_role_filtered_group_heading(r8_fill_demo, db):
    stage = r8_fill_demo["teacher_stage"]
    category = H.create_category(
        db, stage.campaign_id,
        labels={"fr": "Rôles adjacents", "lt": "Gretimi vaidmenys", "en": "Adjacent roles"},
        code="ZZ")
    parent_group = H.create_group(
        db, category, labels={"fr": "Parents", "lt": "Tėvai", "en": "Parent only"}, code="ZZ.1")
    teacher_group = H.create_group(
        db, category, labels={"fr": "Enseignants", "lt": "Mokytojai", "en": "Teacher only"}, code="ZZ.2")
    H.select_group(db, stage, parent_group)
    H.select_group(db, stage, teacher_group)
    stage.show_categories = stage.show_groups = True
    for position, (key, group, roles) in enumerate((
        ("fix8_parent_group", parent_group, ["parent"]),
        ("fix8_teacher_group", teacher_group, ["teacher"]),
    ), start=10_000):
        db.add(Question(
            key=key, type="scale", required=False, position=position, hidden=False,
            labels={"fr": key, "lt": key, "en": key}, min=0, max=4,
            stage_id=stage.id, roles=roles, category_id=category.id, group_id=group.id))
    db.flush()
    items = F.form_questions(db, stage.id, role="teacher")
    group_headings = [item["label"]["en"] for item in items if item["type"] == "r8_group"]
    assert "ZZ.1 · Parent only" not in group_headings
    assert "ZZ.2 · Teacher only" in group_headings


def test_real_fill_submission_stores_na_and_integer_change(r8_fill_demo, db):
    client = r8_fill_demo["clients"]["teacher"]
    stage = r8_fill_demo["teacher_stage"]
    event = r8_fill_demo["event"]
    questions = [q for q in F.form_questions(db, stage.id, role="teacher")
                 if q["type"] not in ("r8_category", "r8_group")]
    payload = {"csrf_token": csrf(client), "observed_on": event.day.isoformat(),
               "subject_id": str(event.subject_id)}
    first_scale = next(q for q in questions if q["type"] == "scale")
    changes = [q for q in questions if q["type"] == "change"]
    for q in questions:
        if q["type"] == "scale":
            payload[q["id"]] = "na" if q["id"] == first_scale["id"] else str(q["min"])
        elif q["type"] == "change":
            payload[q["id"]] = "1"
    response = client.post(f"/fill/{stage.id}", data=payload)
    assert response.status_code == 303 and response.headers["location"] == "/fill"
    user = db.scalar(select(User).where(User.email == ANONYMOUS_TEACHER))
    db.expire_all()
    saved = F.period_entry(db, stage.id, user.id, event.key)
    assert saved is not None
    assert saved.answers[first_scale["id"]] == NA_SENTINEL
    assert all(saved.answers[q["id"]] == 1 for q in changes)


def test_read_only_reader_and_summary_show_current_headings_signed_change_and_na(r8_fill_demo, db, app):
    _english(r8_fill_demo["clients"]["reader"])
    reader = r8_fill_demo["clients"]["reader"].get(
        f"/reader/entries?project={r8_fill_demo['project'].id}")
    assert reader.status_code == 200
    _english(r8_fill_demo["clients"]["owner"])
    summary = r8_fill_demo["clients"]["owner"].get(
        f"/admin?project={r8_fill_demo['project'].id}&open=all")
    assert summary.status_code == 200
    group = db.get(QuestionGroup, r8_fill_demo["scale"].group_id)
    category = db.get(QuestionCategory, group.category_id)
    for html in map(unescape, (reader.text, summary.text)):
        assert f"{category.code} · {category.labels['en']}" in html
        assert f"{group.code} · {group.labels['en']}" in html
        assert "+1 · Better" in html
        assert "Can't assess" in html

    # The mail builder deliberately consumes the compact core answer pairs,
    # not the read-only hierarchy stream.
    entry = db.get(Entry, r8_fill_demo["entry"].id)
    msg = mailer.build_message(entry, entry.user, qstore.load_all(db), "en",
                               app.state.translations.translator("en"), app.state.settings,
                               to="person@example.test")
    body = "\n".join(part.get_content() for part in msg.walk()
                       if part.get_content_type() in ("text/plain", "text/html"))
    assert category.labels["en"] not in body and group.labels["en"] not in body


def test_r8_csv_and_xlsx_are_long_machine_readable_and_keep_signed_change(r8_fill_demo, db, app):
    entry = db.get(Entry, r8_fill_demo["entry"].id)
    questions = qstore.load_all(db)
    csv_rows = list(csv.DictReader(io.StringIO(
        build_csv([entry], questions, app.state.settings.tz).decode("utf-8-sig"))))
    assert list(csv_rows[0]) == R8_COLUMNS
    by_code = {row["question_code"]: row for row in csv_rows}
    scale = by_code[r8_fill_demo["scale"].key]
    change = by_code[r8_fill_demo["change"].key]
    assert scale["answer"] == "" and scale["cant_assess"] == "true"
    assert scale["category_id"] and scale["group_id"]
    assert scale["category_code"] and scale["category"] and scale["group_code"] and scale["group"]
    assert change["answer"] == "+1" and change["cant_assess"] == "false"

    workbook = load_workbook(io.BytesIO(build_xlsx(
        [entry], questions, app.state.settings.tz, app.state.translations.translator("fr"))))
    rows = list(workbook.active.iter_rows(values_only=True))
    assert list(rows[0]) == R8_COLUMNS
    xrows = {row[R8_COLUMNS.index("question_code")]: dict(zip(R8_COLUMNS, row)) for row in rows[1:]}
    assert xrows[r8_fill_demo["scale"].key]["answer"] is None
    assert xrows[r8_fill_demo["scale"].key]["cant_assess"] == "true"
    assert xrows[r8_fill_demo["change"].key]["answer"] == "+1"


def test_export_format_is_scoped_to_exported_entry_stages(r8_fill_demo, db, app):
    user = account(db, "legacy-export@school.demo.edu", "Legacy Export")
    _legacy_project, stages = campaign(db, "Legacy export project", TODAY, [{
        "name": "Legacy questionnaire", "start": TODAY, "end": TODAY,
        "per": "once", "resp": [user.email],
        "questions": [{"key": "legacy_only_answer", "type": "scale", "label": "Legacy"}],
    }])
    legacy_entry = make_entry(db, user.email, stages[0], "once", {"legacy_only_answer": 3})
    questions = qstore.load_all(db)
    assert any(question.get("type") == "change" for question in questions)
    rows = list(csv.reader(io.StringIO(
        build_csv([legacy_entry], questions, app.state.settings.tz).decode("utf-8-sig"))))
    assert rows[0] != R8_COLUMNS
    assert rows[0][-1] == "legacy_only_answer"


def test_entry_view_model_exposes_heading_records_only_when_switches_are_on(r8_fill_demo, db, app):
    entry = r8_fill_demo["entry"]
    user = entry.user
    viewer = SimpleNamespace(id=user.id, account_id=0, email=user.email, name=user.name,
                             is_admin=False, role="parent")
    stage = r8_fill_demo["parent_stage"]
    stage.show_categories = stage.show_groups = True
    db.flush()
    rows = list_entries(db, viewer, EntryFilters(stage_id=stage.id), "en",
                        app.state.translations.translator("en"), app.state.settings.tz,
                        app.state.settings, today=TODAY)
    target = next(row for row in rows if row.id == entry.id)
    assert [item["kind"] for item in target.answer_items if item["kind"] != "answer"]
    assert any(item["value"].startswith("+1 ·") for item in target.answer_items if item["kind"] == "answer")
    stage.show_categories = stage.show_groups = False
    db.flush()
    rows = list_entries(db, viewer, EntryFilters(stage_id=stage.id), "en",
                        app.state.translations.translator("en"), app.state.settings.tz,
                        app.state.settings, today=TODAY)
    target = next(row for row in rows if row.id == entry.id)
    assert all(item["kind"] == "answer" for item in target.answer_items)


def test_entry_views_build_hierarchy_once_per_stage_with_many_entries(r8_fill_demo, db, app):
    stage = r8_fill_demo["parent_stage"]
    user = r8_fill_demo["entry"].user
    for index in range(25):
        db.add(Entry(
            user_id=user.id, created_at=datetime(2026, 8, 1, 8, 0),
            updated_at=datetime(2026, 8, 1, 8, 0), answers={r8_fill_demo["scale"].key: index % 5},
            stage_id=stage.id, period_key=f"fix8-{index}", observed_on=TODAY,
            author_role="parent"))
    db.commit()
    viewer = SimpleNamespace(id=user.id, account_id=0, email=user.email, name=user.name,
                             is_admin=False, role="parent")
    statements = []
    engine = app.state.sessionmaker.kw["bind"]
    listener = lambda *_args: statements.append(_args[2])
    event.listen(engine, "before_cursor_execute", listener)
    try:
        rows = list_entries(
            db, viewer, EntryFilters(stage_id=stage.id), "en",
            app.state.translations.translator("en"), app.state.settings.tz,
            app.state.settings, today=TODAY, as_reader=True)
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert len(rows) >= 25
    assert len(statements) <= 40, statements
