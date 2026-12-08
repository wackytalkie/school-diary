from __future__ import annotations

from datetime import date, datetime

import pytest
from sqlalchemy import select

from app import analytics8 as A8
from app import campaigns as C
from app import hierarchy as H
from app import projects
from app import qstore
from app.db import (Campaign, Question, QuestionCategory, QuestionGroup, Setting, Stage,
                    StageCategory, StageGroup, Student)
from app.questions import (CANT_ASSESS_LABELS, CANT_ASSESS_SHORT, DEFAULT_CHANGE_LABELS,
                           display_value, localize, validate_answers)
from tests.helpers5 import copy_all_questions
from app import links


def labels(name: str) -> dict[str, str]:
    return {"fr": f"{name} fr", "lt": f"{name} lt", "en": f"{name} en"}


def project_stage(db, suffix: str = "one") -> tuple[Campaign, Stage]:
    project = Campaign(name=labels(f"project {suffix}"), start_date=date(2026, 1, 1), status="draft",
                       final_thanks={}, public_holidays="lt")
    db.add(project)
    db.flush()
    stage = Stage(campaign_id=project.id, position=1, name=labels(f"stage {suffix}"),
                  start_date=date(2026, 1, 1), end_date=date(2026, 1, 31), periodicity="daily",
                  school_days_only=True, reminders_on=True, instruction={}, thanks={})
    db.add(stage)
    db.flush()
    return project, stage


def question(db, stage: Stage, key: str, *, qtype: str = "scale", position: int = 0,
             category_id: int | None = None, group_id: int | None = None) -> Question:
    row = Question(key=key, type=qtype, required=True, position=position, hidden=False,
                   labels=labels(key), min=0 if qtype == "scale" else None,
                   max=4 if qtype == "scale" else None, stage_id=stage.id,
                   roles=["teacher"], category_id=category_id, group_id=group_id)
    db.add(row)
    db.flush()
    return row


def test_round8_startup_marker_and_legacy_defaults(app, db):
    assert db.get(Setting, "migration_r8_complete").value == "1"
    stage = db.scalar(select(Stage).order_by(Stage.id))
    assert stage.show_categories is False and stage.show_groups is False
    existing = db.scalar(select(Question).order_by(Question.id))
    assert existing.category_id is None and existing.group_id is None and existing.allow_na is False

    from app import migrate8
    assert migrate8.migrate(db) == {"stages": 0, "questions": 0, "marker": 0}


def test_library_validation_selection_deletion_and_local_order(db):
    project, stage = project_stage(db)
    category = H.create_category(db, project.id, labels=labels("A"), code="A", direction="better")
    group = H.create_group(db, category, labels=labels("A.1"), code="A.1")
    assert group.direction == "better"
    selected = H.select_group(db, stage, group)
    assert selected.group_id == group.id
    assert db.get(StageCategory, (stage.id, category.id)) is not None
    assert H.select_group(db, stage, group).group_id == group.id  # one placement, idempotent

    with pytest.raises(H.HierarchyError, match="duplicate_code"):
        H.create_category(db, project.id, labels=labels("duplicate"), code="A")
    with pytest.raises(H.HierarchyError, match="labels_required"):
        H.create_group(db, category, labels={"fr": "x", "lt": "", "en": "x"})

    placed = question(db, stage, "placed", category_id=category.id, group_id=group.id)
    with pytest.raises(H.HierarchyError, match="selection_not_empty"):
        H.deselect_group(db, stage, group)
    with pytest.raises(H.HierarchyError, match="group_not_empty"):
        H.delete_group(db, group)
    with pytest.raises(H.HierarchyError, match="category_not_empty"):
        H.delete_category(db, category)

    H.move_question(db, placed)
    assert (placed.category_id, placed.group_id) == (None, None)
    assert H.deselect_group(db, stage, group)
    assert H.deselect_category(db, stage, category)
    H.delete_group(db, group)
    H.delete_category(db, category)


def test_question_moves_order_and_four_render_combinations(db):
    project, stage = project_stage(db)
    cat = H.create_category(db, project.id, labels=labels("A"), code="A")
    group = H.create_group(db, cat, labels=labels("A.1"), code="A.1")
    flat = question(db, stage, "flat")
    direct = question(db, stage, "direct")
    grouped = question(db, stage, "grouped")
    H.move_question(db, direct, category_id=cat.id)
    H.move_question(db, grouped, group_id=group.id)
    assert [q.key for q in H.ordered_questions(db, stage.id)] == ["flat", "direct", "grouped"]

    expected = {
        (False, False): ["question", "question", "question"],
        (True, False): ["question", "category", "question", "question"],
        (False, True): ["question", "question", "group", "question"],
        (True, True): ["question", "category", "question", "group", "question"],
    }
    for switches, kinds in expected.items():
        tree = H.questionnaire_tree(db, stage.id, show_categories=switches[0],
                                    show_groups=switches[1])
        assert [item["kind"] for item in tree["items"]] == kinds
    H.set_display(db, stage, show_categories=True, show_groups=True)
    assert H.questionnaire_tree(db, stage.id)["show_categories"] is True


def test_questionnaire_copy_reuses_library_and_copies_placement(db):
    project, source = project_stage(db)
    target = Stage(campaign_id=project.id, position=2, name=labels("copy"),
                   start_date=date(2026, 2, 1), end_date=date(2026, 2, 28), periodicity="weekly",
                   school_days_only=True, reminders_on=True, instruction={}, thanks={})
    db.add(target)
    db.flush()
    cat = H.create_category(db, project.id, labels=labels("A"), code="A")
    group = H.create_group(db, cat, labels=labels("A.1"), code="A.1")
    H.set_display(db, source, show_categories=True, show_groups=False)
    original = question(db, source, "source_question", category_id=cat.id, group_id=group.id)
    original.link_key = "shared_source"
    H.select_group(db, source, group)
    assert copy_all_questions(db, source, target) == 1
    copied = db.scalar(select(Question).where(Question.stage_id == target.id))
    assert copied.id != original.id and copied.category_id == cat.id and copied.group_id == group.id
    # Round 10: copies are unlinked unless asked (picker checkbox "Link copies to the originals").
    assert copied.link_key is None and original.link_key == "shared_source"
    assert target.show_categories is True and target.show_groups is False
    assert db.get(StageCategory, (target.id, cat.id)) is not None
    assert db.get(StageGroup, (target.id, group.id)) is not None


def test_project_copy_duplicates_library_selections_and_placement(db):
    source, stage = project_stage(db, "source")
    student = Student(name="Demo Student", class_label="5e")
    db.add(student)
    db.flush()
    source.student_id = student.id
    cat = H.create_category(db, source.id, labels=labels("A"), code="A",
                            description=labels("Category guidance"))
    group = H.create_group(db, cat, labels=labels("A.1"), code="A.1",
                           description=labels("Group guidance"))
    H.select_group(db, stage, group)
    original = question(db, stage, "project_copy_q", category_id=cat.id, group_id=group.id)
    stage.reminder_time = "15:25"
    original.link_key = "project_copy_link"
    original.chart_direction = "none"
    original.yes_no_labels = {
        "yes": {"fr": "Oui", "lt": "Taip", "en": "Absolutely"},
        "no": {"fr": "Non", "lt": "Ne", "en": "Not today"},
    }
    owner = db.get(Setting, "owner_email").value
    copied_project = projects.copy_project(
        db, source, names=labels("copied project"), student_id=student.id,
        by_email=owner, start_date=date(2026, 3, 1))
    copied_cat = db.scalar(select(QuestionCategory).where(
        QuestionCategory.project_id == copied_project.id, QuestionCategory.code == "A"))
    copied_group = db.scalar(select(QuestionGroup).where(
        QuestionGroup.category_id == copied_cat.id, QuestionGroup.code == "A.1"))
    copied_stage = db.scalar(select(Stage).where(Stage.campaign_id == copied_project.id))
    copied_question = db.scalar(select(Question).where(Question.stage_id == copied_stage.id))
    assert copied_cat.id != cat.id and copied_group.id != group.id
    assert copied_cat.description == cat.description
    assert copied_group.description == group.description
    assert copied_stage.reminder_time == "15:25"
    assert copied_question.id != original.id
    # Round 10: the copy is independent — a link with no partner among the copies is not carried over
    # and nothing links back to the source project (links never cross projects).
    assert copied_question.link_key is None and original.link_key == "project_copy_link"
    assert copied_question.chart_direction == "none"
    assert copied_question.yes_no_labels == original.yes_no_labels
    assert (copied_question.category_id, copied_question.group_id) == (copied_cat.id, copied_group.id)
    assert db.get(StageCategory, (copied_stage.id, copied_cat.id)) is not None
    assert db.get(StageGroup, (copied_stage.id, copied_group.id)) is not None


def test_change_and_cant_assess_storage_required_and_labels():
    questions = [
        {"id": "scale", "type": "scale", "required": True, "min": 0, "max": 4,
         "allow_na": True},
        {"id": "change", "type": "change", "required": True, "allow_na": True,
         "change_labels": DEFAULT_CHANGE_LABELS},
    ]
    answers, errors = validate_answers(questions, {"scale": ["na"], "change": ["+2"]})
    assert errors == {} and answers == {"scale": "na", "change": 2}
    assert validate_answers(questions, {"scale": [""], "change": ["-3"]})[1] == {
        "scale": "required", "change": "out_of_range"}
    questions[0]["allow_na"] = False
    assert validate_answers(questions, {"scale": ["na"], "change": ["0"]})[1] == {"scale": "invalid"}
    assert display_value({"type": "scale", "allow_na": False}, "na", "fr", lambda _key: "") == \
        CANT_ASSESS_LABELS["fr"]
    assert CANT_ASSESS_SHORT == {"en": "N/A", "fr": "N/É", "lt": "N/V"}

    localized = localize([{"id": "change", "type": "change", "required": True,
                           "label": labels("change"), "allow_na": True,
                           "change_labels": DEFAULT_CHANGE_LABELS}], "lt")[0]
    assert localized["change_labels"][-2] == "Daug blogiau"
    assert localized["cant_assess_label"] == "Negaliu įvertinti"


def test_change_question_form_and_linking(db):
    p1, s1 = project_stage(db, "one")
    _p2, other_project_stage = project_stage(db, "two")
    # Round 10: links stay within one project, so the partner questionnaire is in p1.
    s2 = Stage(campaign_id=p1.id, position=2, name=labels("stage two"), start_date=date(2026, 1, 1),
               end_date=date(2026, 1, 31), periodicity="daily", school_days_only=True, reminders_on=True,
               instruction={}, thanks={})
    db.add(s2)
    db.flush()
    form = {"label_fr": ["Changement"], "label_lt": ["Pokytis"], "label_en": ["Change"],
            "required": ["1"], "allow_na_shown": ["1"], "allow_na": ["1"],
            "roles_shown": ["1"], "roles": ["teacher"]}
    values, _options, errors, data = qstore.parse_question_form(form, "change", None, set())
    assert errors == {} and data["min"] is None and data["max"] is None
    q1 = C.create_question(db, s1, "change", data)
    q2 = question(db, s2, "other_change", qtype="change")
    scale = question(db, s2, "other_scale", qtype="scale")
    assert q1.allow_na is True and q1.change_labels is None
    assert links.compatibility(q1, q2) is None
    assert links.compatibility(q1, scale)[0] == links.OTHER_TYPE
    elsewhere = question(db, other_project_stage, "elsewhere_change", qtype="change")
    assert links.compatibility(q1, elsewhere)[0] == links.OTHER_PROJECT


def test_rule7_equal_weight_na_and_same_scale_raw():
    series = {"teacher": [
        {"id": "q1", "type": "scale", "min": 0, "max": 4,
         "answers": {"w1": [4, 4, 4, 4]}},
        {"id": "q2", "type": "scale", "min": 0, "max": 4,
         "answers": {"w1": [0, "na"]}},
        {"id": "change", "type": "change", "min": None, "max": None,
         "answers": {"w1": [2]}},
    ]}
    normalised = A8.category_group_values(series, ["w1"], mode="normalised")
    point = normalised["series"]["teacher"]["w1"]
    assert point["value"] == 50.0  # equal question weight, not five-answer weight
    assert point["numeric_answers"] == 5 and point["cant_assess"] == 1
    raw = A8.category_group_values(series, ["w1"], mode="raw")
    assert raw["series"]["teacher"]["w1"]["value"] == 2.0
    assert raw["availability"]["raw_range"] == (0, 4)


def test_rule7_mixed_linked_composition_gate_and_axis():
    bad = {"teacher": [
        {"id": "a", "type": "scale", "min": 0, "max": 4, "answers": {}},
        {"id": "b", "type": "scale", "min": 0, "max": 3, "answers": {}},
    ], "parent": [
        {"id": "c", "type": "scale", "min": 0, "max": 4, "answers": {}},
    ]}
    availability = A8.value_mode_availability(bad)
    assert not availability["raw"] and availability["raw_reason"] == A8.RAW_UNAVAILABLE_REASON
    with pytest.raises(ValueError, match="raw_unavailable"):
        A8.category_group_values(bad, ["p"], mode="raw")

    linked = {"teacher": [
        {"id": "ta", "type": "scale", "min": 0, "max": 4, "link_id": "a",
         "answers": {"p1": [4], "p2": [4]}},
        {"id": "tb", "type": "scale", "min": 0, "max": 3, "link_id": "b",
         "answers": {"p1": [3], "p2": [3]}},
    ], "parent": [
        {"id": "pa", "type": "scale", "min": 0, "max": 4, "link_id": "a",
         "answers": {"p1": [2], "p2": ["na"]}},
        {"id": "pb", "type": "scale", "min": 0, "max": 3, "link_id": "b",
         "answers": {"p1": [1], "p2": [1]}},
    ]}
    result = A8.category_group_values(linked, ["p1", "p2"], mode="raw")
    assert result["availability"]["composition"] == "linked"
    assert result["availability"]["raw_range"] == (0.0, 3.5)
    assert result["series"]["teacher"]["p1"]["value"] == 3.5
    assert result["series"]["parent"]["p1"]["value"] == 1.5
    assert result["series"]["teacher"]["p2"]["value"] == 3.0
    assert result["series"]["parent"]["p2"]["value"] == 1.0
    assert result["series"]["teacher"]["p2"]["complete_linked_questions"] == 1
    assert A8.direction_aware_trend_sign(80, 60, "worse") == 1
    assert A8.direction_aware_trend_sign(2, 3, "better") == 1


def test_rule8_event_heatmap_question_subrows_filters_and_missed():
    slots = [
        {"key": "mon", "start": date(2026, 12, 1), "end": date(2026, 12, 1)},
        {"key": "tue", "start": date(2026, 12, 2), "end": date(2026, 12, 2), "today": True},
        {"key": "wed", "start": date(2026, 12, 3), "end": date(2026, 12, 3)},
    ]
    group = {"respondent_id": "anon-1", "stage_id": 9, "role": "teacher",
             "label": "Anonymous teacher 1", "questionnaire_label": "Lessons",
             "aggregate_label": "A.1", "questions": [
                 {"id": "q1", "label": "Focus"}, {"id": "q2", "label": "Energy"}]}
    expected = [
        {"respondent_id": "anon-1", "stage_id": 9, "period_key": "2026-12-01#1",
         "subject_id": 1, "event_date": date(2026, 12, 1), "event_time": None,
         "schedule_mode": "morning"},
        {"respondent_id": "anon-1", "stage_id": 9, "period_key": "2026-12-01#2",
         "subject_id": 2, "event_date": date(2026, 12, 1), "event_time": None,
         "schedule_mode": "morning"},
        {"respondent_id": "anon-1", "stage_id": 9, "period_key": "2026-12-02#1",
         "subject_id": 1, "event_date": date(2026, 12, 2), "event_time": None,
         "schedule_mode": "afternoon"},
    ]
    completed = [
        {"respondent_id": "anon-1", "stage_id": 9, "period_key": "2026-12-01#1",
         "subject_id": 1, "entry_id": 1, "at": datetime(2026, 12, 1, 9),
         "time_of_day": "morning", "answers": {"q1": 4, "q2": "na"}},
        {"respondent_id": "anon-1", "stage_id": 9, "period_key": "2026-12-01#2",
         "subject_id": 2, "entry_id": 2, "at": datetime(2026, 12, 1, 11),
         "time_of_day": "midday", "answers": {"q1": 2, "q2": 3}},
    ]
    aggregate_questions = [
        {"id": "q1", "type": "scale", "min": 0, "max": 4},
        {"id": "q2", "type": "scale", "min": 0, "max": 4},
    ]
    model = A8.build_heatmap(slots, [group], expected, completed,
                             aggregate_questions=aggregate_questions)
    assert len(model["rows"]) == 3  # optional aggregate + one sub-row per question
    q1 = next(row for row in model["rows"] if row["question_id"] == "q1")
    assert [tile["value"] for tile in q1["cells"]["mon"]] == [4, 2]
    assert q1["cells"]["tue"] == [{"state": "missed", "entry_id": None,
                                     "event_date": date(2026, 12, 2), "event_time": None,
                                     "period_key": "2026-12-02#1", "subject_id": 1}]
    assert q1["cells"]["wed"] == [{"state": "not_expected"}]
    # an expected event today that is not filled yet is "pending", never "missed"
    today_model = A8.build_heatmap(slots, [group], expected, completed,
                                   aggregate_questions=aggregate_questions, today=date(2026, 12, 2))
    today_q1 = next(row for row in today_model["rows"] if row["question_id"] == "q1")
    assert today_q1["cells"]["tue"][0]["state"] == "pending"
    aggregate = next(row for row in model["rows"] if row["row_kind"] == "aggregate")
    assert aggregate["cells"]["mon"][0]["value"] == 100.0

    morning = A8.build_heatmap(slots, [group], expected, completed,
                               schedule_modes={"morning"}, time_of_day_values={"morning"})
    filtered_q1 = next(row for row in morning["rows"] if row["question_id"] == "q1")
    assert len(filtered_q1["cells"]["mon"]) == 1
    assert filtered_q1["cells"]["tue"] == [{"state": "not_expected"}]


def test_periodic_expectations_use_existing_period_keys():
    stage = {"id": 4, "periodicity": "weekly", "start_date": date(2026, 11, 30),
             "end_date": date(2026, 12, 13), "school_days_only": True}
    events = A8.periodic_expectations(stage, ["student"], date(2026, 11, 30), date(2026, 12, 13))
    assert [event["period_key"] for event in events] == ["2026-W49", "2026-W50"]
    assert [event["event_date"] for event in events] == [date(2026, 12, 6), date(2026, 12, 13)]
