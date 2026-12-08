"""Regression coverage for Matrix and Duration question types.

These tests exercise the contracts that did not exist before r10-types: stable
matrix cell identities, duration minute storage, editor freezing, display,
export, link compatibility, Trends type/view parsing, and both form widths.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime

import pytest
from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app import qstore
from app.charts7 import parse_query
from app.db import Entry, Question, Stage, User
from app.export import build_csv, build_xlsx
from app.links import NOT_CHARTABLE, compatibility
from app.questions import answer_rows, display_value, format_duration, localize, validate_answers
from app.trends10 import item_views, question_type_key, valid_type_key
from tests.conftest import ADMIN, csrf
from tests.test_fix10_trends import _browser
from tests.test_r10_trends import _setup as trends_setup
from tests.test_round9_quest import _labels, _owner, add_stage, new_project
from tests.test_round9_respondents import respondent_project


ROWS = [
    {"id": "focus", "code": "F.1.1", "label": _labels("Focus")},
    {"id": "calm", "code": "F.1.2", "label": _labels("Calm")},
]
COLS = [
    {"id": "morning", "label": _labels("Morning")},
    {"id": "evening", "label": _labels("Evening")},
]


def matrix_dict(**extra):
    return {"id": "matrix", "type": "matrix", "required": True, "label": _labels("F.1 · Changes"),
            "prompt_hint": None, "min": 0, "max": 4, "min_label": _labels("Low"),
            "max_label": _labels("High"), "options": [], "max_length": None, "max_days_back": None,
            "allow_na": True, "matrix_rows": ROWS, "matrix_columns": COLS, **extra}


def test_matrix_validation_is_per_cell_and_storage_uses_stable_keys():
    question = matrix_dict()
    answers, errors = validate_answers([question], {
        "matrix__focus__morning": ["2"], "matrix__focus__evening": ["na"],
        "matrix__calm__morning": ["4"],
    })
    assert errors == {"matrix": {"calm|evening": "required"}}
    assert answers["matrix"] == {"focus|morning": 2, "focus|evening": "na", "calm|morning": 4}
    renamed = matrix_dict(matrix_rows=[dict(ROWS[0], label=_labels("Attention")), ROWS[1]])
    rows = answer_rows(renamed, answers["matrix"], "en", lambda key, **kw: key)
    assert rows[0] == ("F.1.1 · Attention · Morning", "2")


@pytest.mark.parametrize("form, expected, error", [
    ({"sleep__hours": ["8"], "sleep__minutes": ["30"]}, 510, None),
    ({"sleep__hours": ["24"], "sleep__minutes": ["01"]}, None, "out_of_range"),
    ({"sleep__hours": [""], "sleep__minutes": [""]}, None, "required"),
    ({"sleep__na": ["na"]}, "na", None),
])
def test_duration_validation_and_localised_display(form, expected, error):
    question = {"id": "sleep", "type": "duration", "required": True, "min": 60, "max": 720,
                "allow_na": True}
    answers, errors = validate_answers([question], form)
    if error:
        assert errors == {"sleep": error}
    else:
        assert answers == {"sleep": expected}
    assert format_duration(510, "en") == "8 h 30 min"
    assert format_duration(510, "fr") == "8 h 30"
    assert format_duration(510, "lt") == "8 val. 30 min."


def test_editor_shape_freezes_after_answer_but_labels_remain_editable(db):
    question = Question(key="matrix_freeze", type="matrix", required=True, position=1, hidden=False,
                        labels=_labels("Matrix"), min=0, max=4, allow_na=True,
                        matrix_rows=ROWS, matrix_columns=COLS)
    user = User(email="matrix@example.test", name="Matrix", first_seen=datetime(2026, 1, 1),
                last_seen=datetime(2026, 1, 1))
    db.add_all([question, user]); db.flush()
    db.add(Entry(user_id=user.id, created_at=datetime(2026, 1, 2), updated_at=datetime(2026, 1, 2),
                 answers={"matrix_freeze": {"focus|morning": 3}}))
    db.commit()
    form = {"label_fr": ["Matrix"], "roles": ["teacher"], "roles_shown": ["1"],
            "required": ["1"], "allow_na_shown": ["1"], "allow_na": ["1"],
            "min": ["1"], "max": ["9"],
            "matrix_row_id": ["focus", "calm"], "matrix_row_pos": ["2", "1"],
            "matrix_row_code": ["F.1.1", "F.1.2"],
            "matrix_row_label_fr": ["Attention renamed", "Calm"],
            "matrix_row_label_lt": ["", ""], "matrix_row_label_en": ["", ""],
            "matrix_col_id": ["morning", "evening"], "matrix_col_pos": ["2", "1"],
            "matrix_col_label_fr": ["Morning renamed", "Evening"],
            "matrix_col_label_lt": ["", ""], "matrix_col_label_en": ["", ""]}
    _values, _options, errors, data = qstore.parse_question_form(
        form, "matrix", question, set(), shape_editable=False)
    assert not errors
    qstore.apply(question, data)
    assert (question.min, question.max) == (0, 4)
    assert [row["id"] for row in data["matrix_rows"]] == ["focus", "calm"]
    assert data["matrix_rows"][0]["label"]["fr"] == "Attention renamed"


def test_matrix_and_duration_display_and_csv_xlsx_expand_cells(db):
    matrix = matrix_dict(db_id=1, stage_id=None, category_id=None, group_id=None)
    duration = {"id": "sleep", "db_id": 2, "stage_id": None, "type": "duration", "required": True,
                "label": _labels("D.1.10 · Total sleep duration"), "min": None, "max": None,
                "allow_na": True, "category_id": None, "group_id": None, "unit_labels": None}
    user = User(email="export@example.test", name="Export", first_seen=datetime(2026, 1, 1),
                last_seen=datetime(2026, 1, 1))
    db.add(user); db.flush()
    entry = Entry(user_id=user.id, created_at=datetime(2026, 1, 2), updated_at=datetime(2026, 1, 2),
                  answers={"matrix": {"focus|morning": 2, "focus|evening": "na"}, "sleep": 510})
    db.add(entry); db.commit()
    t = lambda key, **kw: key
    assert display_value(duration, 510, "en", t) == "8 h 30 min"
    raw = build_csv([entry], [matrix, duration], __import__("zoneinfo").ZoneInfo("Europe/Vilnius"))
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert any("F.1.1 · Focus · Morning" in row[18] and row[19] == "2" for row in rows[1:])
    assert any(row[18] == "D.1.10 · Total sleep duration" and row[19] == "8 h 30" and row[20] == "510"
               for row in rows[1:])
    book = load_workbook(io.BytesIO(build_xlsx([entry], [matrix, duration],
        __import__("zoneinfo").ZoneInfo("Europe/Vilnius"), t)))
    values = list(book.active.values)
    assert any(row[18] == "D.1.10 · Total sleep duration" and row[19] == "8 h 30" for row in values[1:])


def test_link_rules_and_trends_type_keys():
    matrix = Question(id=1, key="m", type="matrix", min=0, max=4, labels=_labels("M"), position=1,
                      required=True, hidden=False)
    matrix2 = Question(id=2, key="m2", type="matrix", min=0, max=4, labels=_labels("M2"), position=2,
                       required=True, hidden=False)
    duration = Question(id=3, key="d", type="duration", labels=_labels("D"), position=3,
                        required=True, hidden=False)
    duration2 = Question(id=4, key="d2", type="duration", labels=_labels("D2"), position=4,
                         required=True, hidden=False)
    assert compatibility(matrix, matrix2)[0] == NOT_CHARTABLE
    assert compatibility(duration, duration2) is None
    assert compatibility(duration, matrix)[0] != NOT_CHARTABLE
    assert question_type_key(matrix) == valid_type_key("matrix") == "matrix"
    assert question_type_key(duration) == valid_type_key("duration") == "duration"
    query = parse_query({"type[1]": "during_day", "mrow[1]": "focus"})
    # Without a project the strict parser cannot accept question-scoped values.
    assert query.chart_types == () and query.matrix_row_modes == ()


def test_editor_page_and_trends_matrix_duration_cards_render(app, db, new_client, login):
    client, project, _keys = trends_setup(app, db, new_client, login)
    stage = db.scalar(select(Stage).where(Stage.campaign_id == project.id).order_by(Stage.id))
    matrix = Question(key="trend_matrix", type="matrix", required=True, position=900, hidden=False,
                      labels=_labels("F.1 · Changes"), min=0, max=4, allow_na=True,
                      roles=["teacher", "parent", "student"], matrix_rows=ROWS,
                      matrix_columns=COLS, stage_id=stage.id)
    duration = Question(key="trend_duration", type="duration", required=True, position=901, hidden=False,
                        labels=_labels("D.1.10 · Total sleep duration"), min=0, max=1440,
                        allow_na=True, roles=["teacher", "parent", "student"], stage_id=stage.id)
    db.add_all([matrix, duration]); db.flush()
    entries = list(db.scalars(select(Entry).where(Entry.stage_id == stage.id).limit(4)).all())
    assert entries
    for index, entry in enumerate(entries):
        entry.answers = {**(entry.answers or {}),
                         matrix.key: {"focus|morning": 1 + index % 4, "focus|evening": 2,
                                      "calm|morning": 3, "calm|evening": "na"},
                         duration.key: 480 + index * 30}
        flag_modified(entry, "answers")
    db.commit()
    edit = client.get(f"/admin/questions/{matrix.id}/edit")
    assert edit.status_code == 200 and 'class="q9-matrix-editor"' in edit.text
    base = f"/admin/projects/{project.id}/charts"
    page = client.get(base, params={"lens": "time", "questions": str(matrix.id), "period": "all"})
    assert page.status_code == 200 and "All rows" in page.text and "Morning" in page.text and "Evening" in page.text
    selected_row = client.get(base, params={"lens": "time", "questions": str(matrix.id), "period": "all",
                                            f"mrow[{matrix.id}]": "focus"})
    assert f'name="mrow[{matrix.id}]"' in selected_row.text and 'value="focus" selected' in selected_row.text
    parsed = parse_query({f"mrow[{matrix.id}]": "focus"}, project)
    assert parsed.matrix_row_modes == ((matrix.id, "focus"),)
    day = client.get(base, params={"lens": "time", "questions": str(matrix.id),
                                   f"type[{matrix.id}]": "during_day", "period": "all"})
    assert day.status_code == 200 and "During the day" in day.text
    hours = client.get(base, params={"lens": "time", "questions": str(duration.id), "period": "all"})
    assert hours.status_code == 200 and "Duration" in hours.text and "8 h" in hours.text
    # the week-to-week change is a duration too ("↓ −30 min"), never decimal hours ("↓ −0.5")
    import re as _re
    assert not _re.search(r"[↑↓] [+−]?\d+\.\d", hours.text)
    # the axis follows the answers (8–9.5 h here), not the question's 0–24 h bounds
    ticks = [float(x) for x in _re.findall(r'class="dyn-axis[^"]*"[^>]*>([\d.]+) h<', hours.text)]
    assert ticks and min(ticks) >= 6 and max(ticks) <= 12


def test_required_matrix_cell_errors_without_javascript(respondent_project, db):
    client, _user, _project, stage = respondent_project
    placement = db.scalar(select(Question).where(Question.stage_id == stage.id))
    question = Question(key="server_matrix", type="matrix", required=True, position=50, hidden=False,
                        labels=_labels("F.1 · Changes"), min=0, max=4, allow_na=True, roles=["parent"],
                        matrix_rows=ROWS, matrix_columns=COLS, stage_id=stage.id,
                        category_id=placement.category_id, group_id=placement.group_id)
    db.add(question); db.commit()
    response = client.post(f"/fill/{stage.id}", data={
        "csrf_token": csrf(client), "section": "1", "r9_ready": "yes",
        "server_matrix__focus__morning": "2", "action": "review",
    })
    assert response.status_code == 422
    assert response.text.count("has-error") >= 3
    for cell in ("focus-evening", "calm-morning", "calm-evening"):
        assert f"q-server_matrix-{cell}-error" in response.text


@pytest.mark.parametrize("width", [1280, 390])
def test_matrix_respondent_layout_at_desktop_and_phone(app, db, respondent_project, width):
    client, _user, _project, stage = respondent_project
    placement = db.scalar(select(Question).where(Question.stage_id == stage.id))
    question = Question(key="browser_matrix", type="matrix", required=True, position=1, hidden=False,
                        labels=_labels("F.1 · Changes"), min=0, max=4, allow_na=True,
                        roles=["parent"], matrix_rows=ROWS, matrix_columns=COLS, stage_id=stage.id,
                        category_id=placement.category_id, group_id=placement.group_id)
    db.add(question); db.commit()
    pw, browser, page = _browser(client, width)
    try:
        page.goto(f"http://app.local/fill/{stage.id}?section=1")
        page.wait_for_timeout(100)
        assert page.locator(".r10-matrix").count() == 1
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        # The card is narrower than a 3-column table at both widths: one block per row, every time point
        # labelled above its choices, nothing wider than the card.
        assert page.locator(".r10-matrix").evaluate("el => getComputedStyle(el).display") == "block"
        assert page.locator(".r10-matrix-col").evaluate_all(
            "els => els.filter(e => e.getBoundingClientRect().height > 0).length") == len(ROWS) * len(COLS)
        assert page.locator(".r10-matrix-wrap").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert page.locator(".r10-matrix-options").count() == len(ROWS) * len(COLS)
        page.locator('input[name="r9_ready"][value="yes"]').check()
        page.locator('input[name="browser_matrix__focus__morning"][value="2"]').check()
        page.locator('button[name="action"][value="review"]').click()
        page.wait_for_load_state("networkidle")
        assert page.locator(".r10-matrix td.has-error").count() == 3
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


@pytest.mark.parametrize("prefix, action", [("matrix_row", "add_matrix_row"), ("matrix_col", "add_matrix_column")])
def test_matrix_editor_add_keeps_the_empty_template_rows(db, new_client, login, prefix, action):
    """Owner 2026-12-07: on a new Matrix question "Add row" / "Add time point" dropped every empty row of the
    3-row template (only filled rows survived, plus one). All posted rows stay and one is added; the row
    fields are not `required`, so a template row left empty never blocks saving (empty rows are ignored)."""
    project = new_project(db)
    stage = add_stage(db, project)
    db.commit()
    client = new_client()
    assert login(client, ADMIN, name="Demo Owner").status_code == 303
    rows = {"matrix_row_id": ["", "", ""], "matrix_row_pos": ["1", "2", "3"],
            "matrix_row_code": ["F.1.1", "", ""], "matrix_row_label_fr": ["Attention", "", ""],
            "matrix_row_label_lt": ["", "", ""], "matrix_row_label_en": ["", "", ""],
            "matrix_col_id": ["", "", ""], "matrix_col_pos": ["1", "2", "3"],
            "matrix_col_label_fr": ["Matin", "", ""], "matrix_col_label_lt": ["", "", ""],
            "matrix_col_label_en": ["", "", ""]}
    form = {"csrf_token": csrf(client), "type": "matrix", "label_fr": "F.1 · Changes",
            "roles_shown": "1", "roles": "parent", "allow_na_shown": "1", "min": "0", "max": "4",
            "action": action, **rows}
    page = client.post(f"/admin/stages/{stage.id}/questions", data=form)
    assert page.status_code == 200
    assert page.text.count(f'name="{prefix}_pos"') == 4
    assert page.text.count('name="matrix_row_pos"') + page.text.count('name="matrix_col_pos"') == 7
    assert 'value="Attention"' in page.text and 'value="Matin"' in page.text
    editor = page.text.split('class="q9-matrix-editor"', 1)[1].split("</section></div>", 1)[0]
    assert " required" not in editor
