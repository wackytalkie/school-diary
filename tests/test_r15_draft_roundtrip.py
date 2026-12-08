"""Round 15 (prod 08.12, "Parent retrospective questionnaire"): Review said "1 / 2 / 6 unanswered" for answered Number
questions. The draft keeps 18.0 (float); Review re-validates the draft as text "18.0" -> one decimal place on a
0-decimal question -> error shown as "unanswered".

Every answer type: what the form accepts and the draft stores must be accepted again, unchanged, when the draft is
re-validated (Review and submit, Continue) — the same path as routes_user9: stored answers ->
answers_to_form_values -> validate_answers."""
from __future__ import annotations

from datetime import date

import pytest

from app.questions import NA_SENTINEL, answers_to_form_values, validate_answers
from tests.test_fix12_types import matrix_dict

TODAY = date(2026, 12, 8)
OPTS = [{"id": "calm", "label": {"fr": "Calme"}}, {"id": "busy", "label": {"fr": "Agité"}}]
LIST = [{"id": "3", "label": {"fr": "Matin"}}, {"id": "7", "label": {"fr": "Soir"}}]


def number(decimals, **extra):
    return {"id": "q", "type": "number", "required": True, "min": None, "max": None, "decimals": decimals,
            "allow_na": True, "unit_key": "mg", "unit_labels": {"fr": "mg"}, **extra}


CASES = [
    # (question, form as posted by the page, label)
    (number(0), {"q": ["18"]}, "number 0 decimals"),
    (number(0), {"q": ["0"]}, "number zero"),
    (number(0), {"q": ["-3"]}, "number negative"),
    (number(0), {"q": ["180"]}, "number hundreds"),
    (number(1), {"q": ["17.5"]}, "number 1 decimal"),
    (number(1), {"q": ["40"]}, "number whole with 1 decimal allowed"),
    (number(2), {"q": ["2.35"]}, "number 2 decimals"),
    (number(2), {"q": ["0.1"]}, "number 0.1"),
    (number(0), {"q": [NA_SENTINEL]}, "number N/A"),
    ({"id": "q", "type": "scale", "required": True, "min": 0, "max": 4, "allow_na": True}, {"q": ["0"]}, "scale 0"),
    ({"id": "q", "type": "scale", "required": True, "min": 0, "max": 4, "allow_na": True}, {"q": [NA_SENTINEL]},
     "scale N/A"),
    ({"id": "q", "type": "change", "required": True, "allow_na": True}, {"q": ["-2"]}, "change -2"),
    ({"id": "q", "type": "change", "required": True, "allow_na": True}, {"q": [NA_SENTINEL]}, "change N/A"),
    ({"id": "q", "type": "yesno", "required": True}, {"q": ["yes"]}, "yes"),
    ({"id": "q", "type": "yesno", "required": True}, {"q": ["no"]}, "no"),
    ({"id": "q", "type": "choice", "required": True, "options": OPTS}, {"q": ["busy"]}, "choice"),
    ({"id": "q", "type": "checks", "required": True, "options": OPTS}, {"q": ["calm", "busy"]}, "checks"),
    ({"id": "q", "type": "moment", "required": True, "options": LIST}, {"q": ["7"]}, "list item"),
    ({"id": "q", "type": "subject", "required": True, "options": LIST}, {"q": ["3"]}, "subject"),
    ({"id": "q", "type": "text", "required": True, "max_length": 500}, {"q": ["Slept 7 h, woke at 06:15."]}, "text"),
    ({"id": "q", "type": "date", "required": True, "max_days_back": 14}, {"q": ["2026-12-07"]}, "date"),
    ({"id": "q", "type": "time", "required": True}, {"q": ["22:30"]}, "time"),
    ({"id": "q", "type": "time", "required": True}, {"q": ["06:15"]}, "time leading zero"),
    ({"id": "q", "type": "duration", "required": True, "min": None, "max": None, "allow_na": True},
     {"q__hours": ["6"], "q__minutes": ["30"]}, "duration"),
    ({"id": "q", "type": "duration", "required": True, "min": None, "max": None, "allow_na": True},
     {"q__hours": ["0"], "q__minutes": ["0"]}, "duration zero"),
    ({"id": "q", "type": "duration", "required": True, "min": None, "max": None, "allow_na": True},
     {"q__na": [NA_SENTINEL]}, "duration N/A"),
    (dict(matrix_dict(), id="q"), {"q__focus__morning": ["1"], "q__focus__evening": ["0"],
                                   "q__calm__morning": ["4"], "q__calm__evening": [NA_SENTINEL]}, "matrix"),
]


@pytest.mark.parametrize("question, form, label", CASES, ids=[case[2] for case in CASES])
def test_a_stored_answer_is_accepted_again_unchanged(question, form, label):
    answers, errors = validate_answers([question], form, today=TODAY)
    assert not errors, (label, errors)
    stored = answers                                         # what the draft / entry keeps (JSON)
    again_form = {key: value if isinstance(value, list) else [value]
                  for key, value in answers_to_form_values(stored).items()}
    again, errors = validate_answers([question], again_form, today=TODAY)
    assert not errors, (label, stored, again_form, errors)
    assert again == stored, (label, stored, again)


def test_the_prod_case_floats_from_the_draft_pass_review():
    """The exact draft values of 08.12: 18.0 / 40.0 / 1.0 / 180.0 on 0-decimal questions."""
    for value in (18.0, 40.0, 1.0, 180.0, 5.0, 2.0):
        form = {key: [val] for key, val in answers_to_form_values({"q": value}).items()}
        answers, errors = validate_answers([number(0)], form, today=TODAY)
        assert errors == {} and answers == {"q": value}


@pytest.mark.parametrize("raw, error", [
    ("1.00000000000000000000000000001", "decimal_places"),     # no rounding by the decimal context
    ("1e999999999", "invalid"), ("1e-999999999", "invalid"),     # no server error on huge exponents
    ("18.0", None), ("1E+2", None), ("0.0", None), ("-0", None),
])
def test_decimal_places_are_counted_exactly(raw, error):
    _answers, errors = validate_answers([number(0)], {"q": [raw]}, today=TODAY)
    assert errors.get("q") == error


def test_one_decimal_still_refuses_two():
    assert validate_answers([number(1)], {"q": ["17.55"]}, today=TODAY)[1] == {"q": "decimal_places"}
    assert validate_answers([number(1)], {"q": ["17.50"]}, today=TODAY) == ({"q": 17.5}, {})
