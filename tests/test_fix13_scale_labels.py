"""Regression coverage for labels on every Scale and Matrix value."""
from __future__ import annotations

import csv
import io
from datetime import date, datetime

import pytest
from sqlalchemy import create_engine, select, text

from app import qstore
from app.db import Entry, Question, Setting, Stage, User
from app.export import build_csv
from app.links import compatibility
from app.migrate_types import add_columns
from app.questions import answer_rows, display_value, localize
from app.projects import copy_project
from app.reuse10 import _clone
from app.trends10 import _point_text
from tests.conftest import csrf
from tests.test_fix10_trends import _browser
from tests.test_round9_quest import _labels, _owner, add_stage, new_project
from tests.test_round9_respondents import respondent_project


SCALE_LABELS = {
    "0": _labels("Never"),
    "1": _labels("Rarely"),
    "2": _labels("Sometimes"),
    "3": {"fr": "Souvent", "lt": "Dažnai", "en": "Often"},
    "4": _labels("Almost always"),
}


def _form(**extra):
    form = {
        "label_fr": ["Concentration"], "label_lt": [""], "label_en": ["Focus"],
        "roles_shown": ["1"], "roles": ["teacher"], "min": ["0"], "max": ["4"],
    }
    form.update(extra)
    return form


def _question_dict(qtype="scale", **extra):
    out = {
        "id": "focus", "type": qtype, "required": True, "label": _labels("Focus"),
        "min": 0, "max": 4, "min_label": _labels("Low"), "max_label": _labels("High"),
        "scale_labels": SCALE_LABELS, "options": [], "allow_na": False,
    }
    out.update(extra)
    return out


def test_startup_migration_adds_scale_labels_idempotently(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.sqlite'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE questions (id INTEGER PRIMARY KEY, key VARCHAR(64))"))
    assert add_columns(engine) == ["questions.matrix_rows", "questions.matrix_columns", "questions.scale_labels"]
    assert add_columns(engine) == []
    with engine.begin() as conn:
        columns = {row[1] for row in conn.execute(text("PRAGMA table_info(questions)"))}
    assert "scale_labels" in columns


def test_editor_accepts_partial_per_value_labels_and_ignores_outside_range():
    values, _options, errors, data = qstore.parse_question_form(_form(
        scale_label_0_fr=["Jamais"], scale_label_0_en=["Never"],
        scale_label_2_fr=["Parfois"], scale_label_2_en=["Sometimes"],
        scale_label_9_fr=["Outside"],
    ), "scale", None, set())
    assert errors == {}
    assert data["scale_labels"] == {
        "0": {"fr": "Jamais", "lt": "", "en": "Never"},
        "2": {"fr": "Parfois", "lt": "", "en": "Sometimes"},
    }
    assert values["scale_label_0_en"] == "Never"
    assert "9" not in data["scale_labels"]


def test_per_value_labels_remain_editable_after_answers(db):
    q = Question(key="editable_labels", type="scale", required=True, position=1, hidden=False,
                 labels=_labels("Focus"), min=0, max=4, scale_labels=SCALE_LABELS)
    user = User(email="labels@example.test", name="Labels", first_seen=datetime(2026, 1, 1),
                last_seen=datetime(2026, 1, 1))
    db.add_all([q, user]); db.flush()
    db.add(Entry(user_id=user.id, answers={q.key: 3}, created_at=datetime(2026, 1, 2),
                 updated_at=datetime(2026, 1, 2)))
    db.commit()
    _values, _options, errors, data = qstore.parse_question_form(_form(
        min=["1"], max=["9"], scale_label_3_fr=["Souvent corrigé"],
        scale_label_3_en=["Often corrected"],
    ), "scale", q, set(), shape_editable=False)
    assert errors == {}
    qstore.apply(q, data)
    assert (q.min, q.max) == (0, 4)
    assert q.scale_labels == {"3": {"fr": "Souvent corrigé", "lt": "", "en": "Often corrected"}}


def test_localized_scale_and_matrix_use_value_labels_with_end_fallback():
    partial = {"1": _labels("Rarely"), "3": _labels("Often")}
    scale = localize([_question_dict(scale_labels=partial)], "en")[0]
    assert scale["scale_labels"] == {0: "Low", 1: "Rarely", 2: "", 3: "Often", 4: "High"}
    matrix = localize([_question_dict("matrix", scale_labels=partial,
        matrix_rows=[{"id": "r", "label": _labels("Row")}],
        matrix_columns=[{"id": "c", "label": _labels("Column")}])], "en")[0]
    assert matrix["scale_labels"][3] == "Often"


def test_answer_display_matrix_rows_and_export_include_value_word(db):
    question = _question_dict(db_id=1, stage_id=None, category_id=None, group_id=None)
    t = lambda key, **_kw: key
    assert display_value(question, 3, "en", t) == "3 · Often"
    matrix = _question_dict("matrix", id="matrix", db_id=2, stage_id=None,
        category_id=None, group_id=None,
        matrix_rows=[{"id": "r", "code": "R", "label": _labels("Row")}],
        matrix_columns=[{"id": "c", "label": _labels("Column")}])
    assert answer_rows(matrix, {"r|c": 3}, "en", t) == [("R · Row · Column", "3 · Often")]
    user = User(email="export-label@example.test", name="Export", first_seen=datetime(2026, 1, 1),
                last_seen=datetime(2026, 1, 1))
    db.add(user); db.flush()
    entry = Entry(user_id=user.id, answers={"focus": 3}, created_at=datetime(2026, 1, 2),
                  updated_at=datetime(2026, 1, 2))
    db.add(entry); db.commit()
    rows = list(csv.DictReader(io.StringIO(build_csv(
        [entry], [question], __import__("zoneinfo").ZoneInfo("Europe/Vilnius")).decode("utf-8-sig"))))
    assert rows[0]["focus"] == "3 · Souvent"


def test_copy_reuse_and_link_compatibility_ignore_labels(db):
    source = new_project(db)
    source_stage = add_stage(db, source)
    target = new_project(db)
    target_stage = add_stage(db, target)
    q = Question(key="copy_labels", type="scale", required=True, position=1, hidden=False,
                 labels=_labels("Focus"), min=0, max=4, scale_labels=SCALE_LABELS,
                 stage_id=source_stage.id, roles=["teacher"])
    db.add(q); db.flush()
    reused = _clone(db, q, target_stage, "copy_labels_reused", 1)
    owner = db.get(Setting, "owner_email").value
    project_copy = copy_project(db, source, names=_labels("Copied"), student_id=source.student_id,
                                by_email=owner, start_date=date(2027, 2, 1))
    db.flush()
    copied = db.scalar(select(Question).join(Stage).where(Stage.campaign_id == project_copy.id))
    assert reused.scale_labels == SCALE_LABELS
    assert copied.scale_labels == SCALE_LABELS
    differently_labelled = Question(key="same_range", type="scale", required=True, position=2, hidden=False,
                                    labels=_labels("Other"), min=0, max=4,
                                    scale_labels={"3": _labels("Frequently")}, stage_id=target_stage.id)
    assert compatibility(q, differently_labelled) is None


def test_q9_editor_route_saves_labels_and_rebuilds_rows_without_javascript(
        app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    db.commit()
    blank = client.get(f"/admin/stages/{stage.id}/questions/new?type=scale")
    assert blank.status_code == 200
    assert "Labels for each value (optional)" in blank.text
    assert 'name="scale_label_0_en"' in blank.text and 'name="scale_label_4_en"' in blank.text
    saved = client.post(f"/admin/stages/{stage.id}/questions", data={
        "csrf_token": csrf(client), "type": "scale", "key": "route_labels",
        "label_en": "Focus", "roles_shown": "1", "roles": "teacher",
        "placement": "questionnaire", "min": "1", "max": "3",
        "scale_labels_shown": "1", "scale_label_1_en": "Never",
        "scale_label_2_en": "Sometimes", "scale_label_3_en": "Always",
    })
    assert saved.status_code == 303
    question = db.scalar(select(Question).where(Question.key == "route_labels"))
    assert question.scale_labels["2"]["en"] == "Sometimes"
    edit = client.get(f"/admin/questions/{question.id}/edit")
    assert 'name="scale_label_1_en"' in edit.text and 'name="scale_label_3_en"' in edit.text
    assert 'name="scale_label_0_en"' not in edit.text and 'value="Sometimes"' in edit.text


def _respondent_label_questions(db, stage):
    placement = db.scalar(select(Question).where(Question.stage_id == stage.id))
    scale = Question(key="respondent_scale_labels", type="scale", required=True, position=50,
                     hidden=False, labels=_labels("Intensity"), min=0, max=4,
                     scale_labels=SCALE_LABELS, roles=["parent"], stage_id=stage.id,
                     category_id=placement.category_id, group_id=placement.group_id)
    matrix = Question(key="respondent_matrix_labels", type="matrix", required=True, position=51,
                      hidden=False, labels=_labels("Matrix intensity"), min=0, max=4,
                      scale_labels=SCALE_LABELS, roles=["parent"], stage_id=stage.id,
                      category_id=placement.category_id, group_id=placement.group_id,
                      matrix_rows=[{"id": "row", "label": _labels("Row")}],
                      matrix_columns=[{"id": "column", "label": _labels("Column")}])
    db.add_all([scale, matrix]); db.commit()
    return scale, matrix


def test_respondent_scale_labels_and_single_matrix_legend(respondent_project, db):
    client, _user, _project, stage = respondent_project
    _respondent_label_questions(db, stage)
    page = client.get(f"/fill/{stage.id}?section=1")
    assert page.status_code == 200
    assert '<span class="r9-target-num">3</span><span>Often</span>' in page.text
    assert page.text.count('class="r10-scale-legend"') == 1
    legend = page.text.split('class="r10-scale-legend"', 1)[1].split("</p>", 1)[0]
    assert "Never" in legend and "Sometimes" in legend and "Almost always" in legend
    assert "Often" not in page.text.split('class="r10-matrix-options"', 1)[1].split("</div>", 1)[0]


@pytest.mark.parametrize("width", [1280, 390])
def test_scale_label_layout_at_desktop_and_phone(app, db, respondent_project, width):
    client, _user, _project, stage = respondent_project
    _respondent_label_questions(db, stage)
    pw, browser, page = _browser(client, width)
    try:
        page.goto(f"http://app.local/fill/{stage.id}?section=1")
        page.wait_for_timeout(100)
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        assert page.locator(".r9-target").count() == 5
        assert page.locator(".r10-scale-legend").count() == 1
        assert page.locator(".r9-scale").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert page.locator(".r10-matrix-wrap").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert page.locator(".r9-target").evaluate_all(
            "els => els.every(el => el.scrollWidth <= el.clientWidth + 1)")
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


def test_trends_exact_scale_points_add_the_value_label():
    assert _point_text(3.0, "scale", "en", {3: "Often"}) == "3 · Often"
    assert _point_text(3.5, "scale", "en", {3: "Often"}) == "3.5"
