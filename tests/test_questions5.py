"""R5.3 new question types: validation, display, admin form parsing, one date per stage, copy, lists."""
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from app import campaigns as C
from app import lists, qstore
from app.db import ListItem
from app.questions import answers_display, answers_to_form_values, display_value, validate_answers
from tests.helpers5 import account, campaign, opts
from tests.helpers5 import copy_all_questions

TODAY = date(2027, 1, 14)


def t(key, **kw):
    return {"answer.yes": "Oui", "answer.no": "Non", "weekday.3": "Jeudi"}.get(key, key)


def lab(fr):
    return {"fr": fr, "lt": fr, "en": fr}


QS = [
    {"id": "d", "type": "date", "required": True, "label": lab("Date"), "max_days_back": 14, "options": []},
    {"id": "h", "type": "time", "required": False, "label": lab("Heure"), "options": []},
    {"id": "m", "type": "moment", "required": False, "label": lab("Moment"),
     "options": [{"id": "1", "label": lab("Matin"), "hidden": False}, {"id": "2", "label": lab("Midi"), "hidden": False}]},
    {"id": "s", "type": "subject", "required": True, "label": lab("Matière"),
     "options": [{"id": "7", "label": lab("Maths"), "hidden": False}]},
    {"id": "c", "type": "checks", "required": False, "label": lab("Comportements"),
     "options": [{"id": "bav", "label": lab("Bavardage"), "hidden": False},
                 {"id": "oubli", "label": lab("Oubli"), "hidden": False},
                 {"id": "aide", "label": lab("Aide"), "hidden": False}]},
]


def form(**kw):
    base = {"d": ["2027-01-14"], "s": ["7"]}
    base.update({k: v if isinstance(v, list) else [v] for k, v in kw.items()})
    return base


def test_valid_new_types_and_stored_shapes():
    answers, errors = validate_answers(QS, form(h="10:40", m="2", c=["oubli", "bav", "bav"]), today=TODAY)
    assert errors == {}
    assert answers == {"d": "2027-01-14", "h": "10:40", "m": 2, "s": 7, "c": ["bav", "oubli"]}


@pytest.mark.parametrize("field,value,err", [
    ("d", "2027-01-15", "future"),
    ("d", "2026-12-30", "too_old"),          # 15 days back > 14
    ("d", "14.01.2027", "invalid"),
    ("d", "2027-1-4", "invalid"),
    ("h", "24:00", "invalid"),
    ("h", "9:5", "invalid"),
    ("h", "10:60", "invalid"),
    ("m", "3", "invalid"),
    ("s", "8", "invalid"),
    ("c", ["bav", "nope"], "invalid"),
])
def test_invalid_values(field, value, err):
    _a, errors = validate_answers(QS, form(**{field: value}), today=TODAY)
    assert errors == {field: err}


def test_date_limits_inclusive_and_required():
    _a, errors = validate_answers(QS, form(d="2026-12-31"), today=TODAY)   # exactly 14 days back
    assert errors == {}
    _a, errors = validate_answers(QS, {"s": ["7"]}, today=TODAY)
    assert errors == {"d": "required"}
    zero = [dict(QS[0], max_days_back=0)]
    assert validate_answers(zero, {"d": ["2027-01-13"]}, today=TODAY)[1] == {"d": "too_old"}
    assert validate_answers(zero, {"d": ["2027-01-14"]}, today=TODAY)[1] == {}


def test_checks_required_and_multiple_values():
    req = [dict(QS[4], required=True)]
    assert validate_answers(req, {}, today=TODAY)[1] == {"c": "required"}
    assert validate_answers(req, {"c": ["", " "]}, today=TODAY)[1] == {"c": "required"}
    # single-value types reject repeated fields
    assert validate_answers(QS, form(h=["10:00", "11:00"]), today=TODAY)[1] == {"h": "invalid"}


def test_display_of_new_types():
    # Fix10 (D30): dates use the shared short family with the year (stored answer dates may be old).
    from app.i18n import Translations
    tf = Translations(str(Path(__file__).resolve().parents[1] / "app" / "i18n")).translator("fr")
    assert display_value(QS[0], "2027-01-14", "fr", tf) == "jeu. 14 janv. 2027"
    assert "14.01.2027" not in display_value(QS[0], "2027-01-14", "fr", tf)
    assert display_value(QS[2], 2, "fr", t) == "Midi"
    assert display_value(QS[4], ["bav", "aide"], "fr", t) == "Bavardage, Aide"
    assert display_value(QS[4], ["gone"], "fr", t) == "gone"
    assert display_value(None, ["a", "b"], "fr", t) == "a, b"
    disp = answers_display(QS, {"d": "2027-01-14", "c": [], "h": "10:40"}, "fr", tf)
    assert disp == [("Date", "jeu. 14 janv. 2027"), ("Heure", "10:40")]      # empty checks list not shown
    assert answers_to_form_values({"c": ["bav"], "m": 2}) == {"c": ["bav"], "m": "2"}


def test_qstore_parse_new_types(db):
    def f(**kw):
        d = {"label_fr": ["Libellé"]}
        d.update({k: [v] if not isinstance(v, list) else v for k, v in kw.items()})
        return d
    values, _o, errors, data = qstore.parse_question_form(f(max_days_back="30"), "date", None, set())
    assert errors == {} and data["max_days_back"] == 30
    assert qstore.parse_question_form(f(max_days_back="400"), "date", None, set())[2] == {
        "max_days_back": "error.out_of_range"}
    assert qstore.parse_question_form(f(max_days_back="x"), "date", None, set())[2] == {"max_days_back": "error.invalid"}
    assert qstore.empty_values("date")["required"] is True and qstore.empty_values("time")["required"] is False
    _v, rows, errors, data = qstore.parse_question_form(
        f(opt_id=["", ""], opt_label_fr=["Bavardage", "Retard"], opt_label_lt=["", ""], opt_label_en=["", ""]),
        "checks", None, set())
    assert errors == {} and [o["id"] for o in data["options"]] == ["bavardage", "retard"]
    for qtype in ("time", "moment", "subject"):
        assert qstore.parse_question_form(f(), qtype, None, set())[2] == {}


def test_stage_question_rules(db):
    account(db, "t1@school.demo.edu")
    c, (s1, s2) = campaign(db, "C", date(2027, 1, 4), [
        {"end": date(2027, 1, 10), "per": "once", "resp": ["t1@school.demo.edu"],
         "questions": [{"key": "obs", "type": "date"}, {"key": "hum", "type": "scale"},
                       {"key": "beh", "type": "checks", "options": opts("bav", "aide")}]},
        {"end": date(2027, 1, 31), "per": "weekly", "resp": ["t1@school.demo.edu"]}], status="draft")
    assert C.can_add_type(db, s1.id, "date") == "error.one_date"
    assert C.can_add_type(db, s2.id, "date") is None
    assert copy_all_questions(db, s1, s2) == 3
    db.commit()
    keys = [q.key for q in qstore.ordered(db, s2.id)]
    assert keys == ["obs_2", "hum_2", "beh_2"]                 # keys unique across stages
    assert C.can_add_type(db, s2.id, "date") == "error.one_date"
    assert copy_all_questions(db, s1, s2) == 2                   # second date question skipped
    loaded = qstore.load_all(db, s1.id)
    assert loaded[0]["max_days_back"] == 14 and loaded[2]["options"][0]["id"] == "bav"


def test_list_question_options_follow_lists(db):
    account(db, "t1@school.demo.edu")
    c, (s1,) = campaign(db, "C", date(2027, 1, 4), [
        {"end": date(2027, 1, 10), "per": "once", "resp": ["t1@school.demo.edu"],
         "questions": [{"key": "mat", "type": "subject"}, {"key": "mom", "type": "moment"}]}])
    qs = qstore.load_all(db, s1.id)
    maths = db.scalars(select(ListItem).where(ListItem.kind == "subject").order_by(ListItem.position)).first()
    assert qs[0]["options"][0] == {"id": str(maths.id), "label": {"fr": "Mathématiques", "lt": "Matematika",
                                                                  "en": "Mathematics"}, "hidden": False}
    assert len(qs[1]["options"]) == 6
    # hidden item: kept in display list, removed from the form unless it is the stored value
    lists.set_hidden(db, maths, True)
    db.commit()
    form_q = qstore.visible(qstore.load_all(db, s1.id))
    assert str(maths.id) not in [o["id"] for o in form_q[0]["options"]]
    form_q = qstore.visible(qstore.load_all(db, s1.id), keep_options={"mat": maths.id})
    assert str(maths.id) in [o["id"] for o in form_q[0]["options"]]


def test_school_lists_save_rename_move_hide(db):
    subj = lists.items(db, "subject")
    assert [lists.label(i, "fr") for i in subj][:3] == ["Mathématiques", "Français", "Anglais"]
    errs = lists.save_list(db, "subject", [{"id": subj[0].id, "fr": "", "lt": "", "en": ""}], None)
    assert errs == {str(subj[0].id): {"fr": "error.required"}}
    errs = lists.save_list(db, "subject", [{"id": 999999, "fr": "X"}], None)
    assert errs == {"999999": {"id": "error.invalid"}}
    assert lists.save_list(db, "subject", [{"id": subj[0].id, "fr": "Maths", "lt": "", "en": "Math"}],
                           {"fr": "Latin", "lt": "", "en": ""}) == {}
    db.commit()
    items = lists.items(db, "subject")
    assert lists.label(items[0], "lt") == "Maths"            # empty LT falls back to FR
    assert lists.label(items[-1], "fr") == "Latin" and len(items) == 15
    assert lists.move(db, items[-1], "up") is True
    assert lists.label(lists.items(db, "subject")[-2], "fr") == "Latin"
    assert lists.move(db, lists.items(db, "subject")[0], "up") is False
    assert lists.save_list(db, "moment", [], {"fr": "x" * 121}) == {"new": {"fr": "error.too_long"}}
    assert lists.valid_item(db, "moment", items[0].id) is None    # wrong kind


def test_text_without_max_length_uses_default():
    """Regression: a text question stored with max_length None crashed the validation."""
    from app.questions import DEFAULT_TEXT_MAX
    q = [{"id": "c", "type": "text", "required": False, "label": lab("C"), "max_length": None, "options": []}]
    assert validate_answers(q, {"c": ["ok"]}, today=TODAY) == ({"c": "ok"}, {})
    assert validate_answers(q, {"c": ["x" * DEFAULT_TEXT_MAX]}, today=TODAY)[1] == {}
    assert validate_answers(q, {"c": ["x" * (DEFAULT_TEXT_MAX + 1)]}, today=TODAY)[1] == {"c": "too_long"}
    q2 = [{"id": "c", "type": "text", "required": False, "label": lab("C"), "options": []}]   # key absent
    assert validate_answers(q2, {"c": ["ok"]}, today=TODAY)[1] == {}
