from __future__ import annotations

import csv
import io
import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, text

from app import analytics8 as A8
from app import charts7 as D
from app import campaigns as C
from app import entryviews
from app import qstore
from app.db import Campaign, Entry, Question, Stage, User
from app.export import R8_COLUMNS, build_csv
from app.questions import NA_SENTINEL, display_value, localize, validate_answers
from scripts import seed_demo
from tests.conftest import ADMIN, csrf
from tests.helpers_round9 import only_round9_scripts
from tests.test_round7e_dyn_regressions import record, tr

ROOT = Path(__file__).resolve().parents[1]


def number_question(**overrides):
    row = {
        "id": "dose", "type": "number", "required": True,
        "min": 0.0, "max": 100.0, "decimals": 1, "allow_na": True,
        "unit_key": "mg", "unit_labels": {"fr": "mg", "lt": "mg", "en": "mg"},
    }
    row.update(overrides)
    return row


def test_number_migration_columns_and_model_are_idempotent(app, db):
    engine = app.state.sessionmaker.kw["bind"]
    columns = {row[1] for row in db.execute(text("PRAGMA table_info(questions)"))}
    assert {"unit_key", "unit_labels", "decimals"} <= columns
    from app import migrate8
    assert migrate8.add_columns(engine) == []
    assert migrate8.migrate(db) == {"stages": 0, "questions": 0, "marker": 0}


@pytest.mark.parametrize("raw, expected, error", [
    ("0", 0.0, None), ("-2.5", -2.5, None), ("17.5", 17.5, None),
    ("17.55", None, "decimal_places"), ("101", None, "out_of_range"),
    ("NaN", None, "invalid"), ("", None, "required"),
])
def test_number_server_validation_precision_range_and_real_storage(raw, expected, error):
    question = number_question(min=-10.0)
    answers, errors = validate_answers([question], {"dose": [raw]})
    assert errors.get("dose") == error
    if error is None:
        assert answers["dose"] == expected and isinstance(answers["dose"], float)


def test_number_na_required_semantics_and_localized_display():
    question = number_question()
    assert validate_answers([question], {"dose": ["", NA_SENTINEL]}) == ({"dose": NA_SENTINEL}, {})
    denied = number_question(allow_na=False)
    assert validate_answers([denied], {"dose": [NA_SENTINEL]})[1] == {"dose": "invalid"}
    display = {**question, "label": {"fr": "Dose", "lt": "Dozė", "en": "Dose"},
               "options": []}
    assert display_value(display, 17.5, "en", lambda key, **_kw: key) == "17.5 mg"
    assert display_value(display, 17.5, "fr", lambda key, **_kw: key) == "17,5 mg"


def test_number_unit_compatibility_uses_stable_key_and_historical_range_is_flagged(db):
    linked = Question(type="number", unit_key="mg", unit_labels={"en": "milligrams"})
    assert C.proposed_incompatibility("number", {"unit_key": "mg"}, linked) is None
    assert C.proposed_incompatibility("number", {"unit_key": "ml"}, linked) == "other_unit"
    question = number_question(min=20.0, max=50.0)
    question.update(label={"fr": "Dose", "lt": "Dozė", "en": "Dose"}, options=[], db_id=None)
    items = entryviews._answer_items(
        db, Entry(answers={"dose": 17.5}), [question], "en",
        lambda key, **_kw: "Outside the current configured range" if key == "r8n.history.out_of_range" else key,
    )
    assert items[0]["value"] == "17.5 mg"
    assert items[0]["warning"] == "Outside the current configured range"


def test_number_admin_picker_form_and_persistence(app, db, new_client, login):
    client = new_client()
    assert login(client, ADMIN, name="Owner").status_code == 303
    result = seed_demo.create_demo(app)
    stage = db.scalar(select(Stage).where(
        Stage.campaign_id == result["project_id"], Stage.periodicity == "daily").order_by(Stage.id.desc()))
    client.cookies.set("lang", "en")
    picker = client.get(f"/admin/stages/{stage.id}/questions/new")
    assert picker.status_code == 200
    assert f'href="/admin/stages/{stage.id}/questions/new?type=number"' in picker.text
    form = client.get(f"/admin/stages/{stage.id}/questions/new?type=number")
    assert form.status_code == 200
    assert all(f'name="label_{lang}"' in form.text for lang in ("fr", "lt", "en"))
    assert all(f'name="unit_label_{lang}"' in form.text for lang in ("fr", "lt", "en"))
    assert 'name="decimals"' in form.text and 'name="unit_key"' in form.text
    response = client.post(f"/admin/stages/{stage.id}/questions", data={
        "csrf_token": csrf(client), "type": "number", "key": "weight",
        "label_fr": "Poids", "label_lt": "Svoris", "label_en": "Weight",
        "unit_key": "kg", "unit_label_fr": "kg", "unit_label_lt": "kg", "unit_label_en": "kg",
        "min": "-10.5", "max": "250", "decimals": "2", "required": "1",
        "allow_na_shown": "1", "allow_na": "1", "roles_shown": "1", "roles": "parent",
        "placement": "questionnaire",
    })
    assert response.status_code == 303
    db.expire_all()
    question = db.scalar(select(Question).where(Question.key == "weight"))
    assert (question.type, question.unit_key, question.unit_labels, question.min,
            question.max, question.decimals, question.allow_na) == (
                "number", "kg", {"fr": "kg", "lt": "kg", "en": "kg"}, -10.5, 250, 2, True)


def test_number_fill_edit_summary_and_error_contract(app, db, new_client, login):
    app.state.clock = lambda: datetime.combine(seed_demo.TODAY, datetime.min.time()).replace(hour=10)
    owner = new_client()
    assert login(owner, ADMIN, name="Owner").status_code == 303
    result = seed_demo.create_demo(app)
    parent = new_client()
    assert login(parent, seed_demo.PARENTS[0], name="Camille Martin").status_code == 303
    parent.cookies.set("lang", "en")
    stage = db.scalar(select(Stage).where(
        Stage.campaign_id == result["project_id"], Stage.periodicity == "daily").order_by(Stage.id.desc()))
    user = db.scalar(select(User).where(User.email == seed_demo.PARENTS[0]))
    entry = db.scalar(select(Entry).where(Entry.stage_id == stage.id, Entry.user_id == user.id,
                                         Entry.observed_on == seed_demo.TODAY))
    # Round 10 fixes: questions go by code, uncoded ones after them — the two uncoded dose questions are now in
    # the second part of the General section (8 questions → 4 + 4), after the coded change questions.
    page = parent.get(f"/entries/{entry.id}/edit?part=2")
    assert page.status_code == 200
    assert page.text.count('inputmode="decimal"') >= 2
    assert 'class="r9-number"' in page.text and ">mg</span>" in page.text
    assert only_round9_scripts(page.text) and " style=" not in page.text
    localized = localize([qstore.to_dict(db.scalar(select(Question).where(
        Question.stage_id == stage.id, Question.key.like("%actual_dose"))))], "en")[0]
    assert localized["unit_key"] == "mg" and localized["unit_label"] == "mg"
    templates = ((ROOT / "app" / "templates" / "user5" / "_fields.html").read_text(encoding="utf-8") +
                 (ROOT / "app" / "templates" / "entry_form.html").read_text(encoding="utf-8"))
    assert "r8n.fill.range_both" in templates and "aria-invalid" in templates


def test_number_export_has_number_unit_key_and_resolved_unit_columns(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    entries = list(db.scalars(select(Entry).join(Stage).where(Stage.campaign_id == project.id)).all())
    questions = qstore.load_all(db)
    rows = list(csv.DictReader(io.StringIO(build_csv(
        entries, questions, app.state.settings.tz).decode("utf-8-sig"))))
    assert {"number", "unit_key", "unit_label"} <= set(R8_COLUMNS)
    dose_rows = [row for row in rows if row["question_code"].endswith("actual_dose")]
    assert dose_rows and {row["unit_key"] for row in dose_rows} == {"mg"}
    assert {row["unit_label"] for row in dose_rows} == {"mg"}
    numeric = [row["number"] for row in dose_rows if not row["cant_assess"] == "true"]
    assert numeric and all(value.count(".") == 1 and len(value.rsplit(".", 1)[1]) == 1 for value in numeric)


def test_number_never_enters_category_or_group_aggregates():
    series = {"parent": [
        {"id": "scale", "type": "scale", "min": 0, "max": 4,
         "answers": {"p": [2]}},
        {"id": "dose", "type": "number", "min": 0, "max": 100,
         "answers": {"p": [100]}},
    ]}
    result = A8.category_group_values(series, ["p"])
    assert result["series"]["parent"]["p"]["value"] == 50
    assert result["series"]["parent"]["p"]["eligible_questions"] == 1


def test_same_unit_number_lines_bars_optional_breaks_and_mixed_trend(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    translator = app.state.translations.translator("en")
    query = D.DynamicsQuery(compare="question", period="4_weeks")
    records = D.answer_records(db, project, query, app.state.settings.tz, "en", translator,
                               viewer_email=ADMIN, viewer_role="admin", viewer_is_admin=True)
    window = D.resolve_window(project, query, seed_demo.TODAY)
    slots = D.slots_for(db, project, window, "en", translator, seed_demo.TODAY)
    number_rows = [row for row in records if row.kind == "number"]
    charts = D._r8_number_charts(query, number_rows, slots, "en", translator)
    assert len(charts) == 1 and charts[0]["unit_key"] == "mg"
    assert {series["name"].split(" · ")[-1] for series in charts[0]["series"]} == {
        "Prescribed dose", "Dose actually taken"}
    bars = D._r8_number_charts(replace(query, aggregate_chart_types=(("number:mg", "bars"),)),
                               number_rows, slots, "en", translator)[0]
    assert bars["kind"] == "bars" and bars["selected_type"] == "bars"
    assert all(row.kind != "number" for row in records if row.category_id is not None
               and row.kind not in ("scale", "change"))

    artificial_slots = [
        D.Slot("a", date(2026, 1, 1), date(2026, 1, 1), "a"),
        D.Slot("holiday", date(2026, 1, 2), date(2026, 1, 2), "holiday", optional="vac"),
        D.Slot("b", date(2026, 1, 3), date(2026, 1, 3), "b"),
    ]
    base = replace(record(date(2026, 1, 1), 10, kind="number"), unit_key="mg", unit_label="mg",
                   decimals=1, number_min=0, number_max=100)
    line = D._time_chart([base, replace(base, day=date(2026, 1, 3), value=20)], artificial_slots,
                         D.DynamicsQuery(), "Dose", "number", "en", tr)
    assert line["series"][0]["segments"] == []
    mixed = D._r8_trend_chart(query, [base, replace(record(date(2026, 1, 1), 3), question_id=2)],
                              artificial_slots, "en", translator)
    assert mixed and mixed["trend_only"] and mixed["type_links"] == []


def test_number_axis_uses_generic_nice_ticks():
    slots = [
        D.Slot("a", date(2026, 1, 1), date(2026, 1, 1), "a"),
        D.Slot("b", date(2026, 1, 2), date(2026, 1, 2), "b"),
    ]
    base = replace(record(date(2026, 1, 1), 0, kind="number"),
                   unit_key="mg", unit_label="mg", decimals=1,
                   number_min=0, number_max=None)
    chart = D._time_chart(
        [base, replace(base, day=date(2026, 1, 2), value=21.2)], slots,
        D.DynamicsQuery(), "Dose", "number", "en", tr)
    assert chart["y_ticks"] == [0, 5, 10, 15, 20, 25]
    assert (chart["y_min"], chart["y_max"]) == (0, 25)


def test_number_heatmap_units_neutral_domain_and_saved_view_roundtrip(app, db):
    result = seed_demo.create_demo(app)
    project = db.get(Campaign, result["project_id"])
    translator = app.state.translations.translator("en")
    query = D.parse_query({"view_as": "heatmap", "compare": "question", "period": "4_weeks",
                           "atype[number:mg]": "bars"}, project)
    assert query.aggregate_chart_type_for("number:mg") == "bars"
    saved = D.save_view(db, project.id, ADMIN, "Dose view", query.params())
    loaded, _selected, modified = D.query_from_saved_view({"view": str(saved.id)}, project, [saved])
    assert loaded == query and not modified
    records = D.answer_records(db, project, query, app.state.settings.tz, "en", translator,
                               viewer_email=ADMIN, viewer_role="admin", viewer_is_admin=True)
    model = D.build_charts(db, project, query, records, seed_demo.TODAY, app.state.settings.tz,
                           "en", translator, viewer_email=ADMIN, viewer_role="admin",
                           viewer_is_admin=True)
    heatmap = next(chart for chart in model["charts"] if chart["kind"] == "event_heatmap")
    completed = [tile for row in heatmap["rows"] for tiles in row["cells"].values()
                 for tile in tiles if tile["state"] == "completed" and not tile.get("cant_assess")]
    assert completed and all("mg" not in tile["label"] for tile in completed)
    dose_rows = [row for row in heatmap["rows"] if "dose" in row["label"].lower()]
    assert dose_rows and all("mg" in row["label"] for row in dose_rows)
    dose_completed = [tile for row in dose_rows for tiles in row["cells"].values()
                      for tile in tiles if tile["state"] == "completed" and not tile.get("cant_assess")]
    assert dose_completed and all(tile.get("neutral_value") and tile.get("level") is None
                                  for tile in dose_completed)


def test_demo_number_contract_and_r8n_language_key_purity(app, db):
    result = seed_demo.create_demo(app)
    questions = list(db.scalars(select(Question).join(Stage).where(
        Stage.campaign_id == result["project_id"], Question.type == "number")).all())
    assert len(questions) == 2
    assert all((q.unit_key, q.unit_labels, q.min, q.max, q.decimals) ==
               ("mg", {"fr": "mg", "lt": "mg", "en": "mg"}, 0, None, 1) for q in questions)
    actual = next(q for q in questions if q.key.endswith("actual_dose"))
    values = [entry.answers.get(actual.key) for entry in db.scalars(select(Entry).where(
        Entry.stage_id == actual.stage_id)).all()]
    assert 0.0 in values and NA_SENTINEL in values and len({v for v in values if isinstance(v, float)}) >= 4
    catalogs = {lang: json.loads((ROOT / "app" / "i18n" / f"{lang}.json").read_text(encoding="utf-8"))
                for lang in ("fr", "lt", "en")}
    keys = {key for key in catalogs["en"] if key.startswith("r8n.")}
    assert keys and all({key for key in catalog if key.startswith("r8n.")} == keys
                        for catalog in catalogs.values())
