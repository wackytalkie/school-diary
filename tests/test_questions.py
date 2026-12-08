"""Questionnaire loading and per-type answer validation (unit)."""
import pytest

from app.config import PROJECT_ROOT
from app.questions import (QuestionnaireError, answers_display, answers_to_form_values, load_questions,
                           localize, parse_questions, validate_answers)

Q = load_questions(PROJECT_ROOT / "questions.yaml")


def form(**kw):
    return {k: (v if isinstance(v, list) else [v]) for k, v in kw.items()}


def t(key, **_):
    return {"answer.yes": "Oui", "answer.no": "Non",
            "r8f.unknown_question": "Question archivée"}.get(key, key)


def test_dummy_questionnaire_loads():
    assert [q["id"] for q in Q] == ["mood", "incident", "context", "notes"]
    assert Q[0]["min"] == 1 and Q[0]["max"] == 5
    assert Q[3]["max_length"] == 2000


def test_scale():
    ok, err = validate_answers(Q, form(mood="5", incident="no"))
    assert err == {} and ok == {"mood": 5, "incident": False}
    for bad, key in [("0", "out_of_range"), ("6", "out_of_range"), ("-1", "out_of_range"),
                     ("2.5", "invalid"), ("x", "invalid"), ("", "required")]:
        _, err = validate_answers(Q, form(mood=bad, incident="no"))
        assert err == {"mood": key}, bad


def test_yesno():
    assert validate_answers(Q, form(mood="1", incident="yes"))[0]["incident"] is True
    assert validate_answers(Q, form(mood="1", incident="no"))[0]["incident"] is False
    for bad in ("true", "1", "oui", "YES!"):
        assert validate_answers(Q, form(mood="1", incident=bad))[1] == {"incident": "invalid"}


def test_choice():
    assert validate_answers(Q, form(mood="1", incident="no", context="break"))[0]["context"] == "break"
    assert validate_answers(Q, form(mood="1", incident="no", context="nope"))[1] == {"context": "invalid"}
    assert "context" not in validate_answers(Q, form(mood="1", incident="no", context=""))[0]


def test_text():
    ok, err = validate_answers(Q, form(mood="1", incident="no", notes="a\r\nb"))
    assert err == {} and ok["notes"] == "a\nb"
    assert validate_answers(Q, form(mood="1", incident="no", notes="x" * 2000))[1] == {}
    assert validate_answers(Q, form(mood="1", incident="no", notes="x" * 2001))[1] == {"notes": "too_long"}
    assert "notes" not in validate_answers(Q, form(mood="1", incident="no", notes="  \n "))[0]


def test_unknown_keys_rejected():
    _, err = validate_answers(Q, form(mood="1", incident="no", evil="1"))
    assert err == {"evil": "invalid"}


def test_duplicate_values_rejected():
    _, err = validate_answers(Q, form(mood=["1", "2"], incident="no"))
    assert err == {"mood": "invalid"}


def test_non_string_value_rejected():
    _, err = validate_answers(Q, {"mood": [object()], "incident": ["no"]})
    assert err == {"mood": "invalid"}


def test_required_missing_key():
    _, err = validate_answers(Q, {})
    assert err == {"mood": "required", "incident": "required"}


def test_localize_contract():
    loc = localize(Q, "en")
    mood = loc[0]
    assert set(mood) == {"id", "type", "required", "label", "prompt_hint", "min", "max",
                         "min_label", "max_label", "options", "max_length",
                         "max_days_back", "scale_labels"}  # scale_labels: per-point wording + old-end fallback
    assert mood["label"] == "Overall mood" and mood["max_label"] == "Very good"
    assert mood["scale_labels"] == {1: "Very bad", 2: "", 3: "", 4: "", 5: "Very good"}
    assert loc[2]["options"] == [{"id": "lesson", "label": "During the lesson"},
                                 {"id": "break", "label": "During the break"},
                                 {"id": "other", "label": "Other"}]
    assert loc[3]["max_length"] == 2000


def test_form_values_roundtrip():
    answers = {"mood": 3, "incident": True, "context": "other", "notes": "n"}
    vals = answers_to_form_values(answers)
    assert vals == {"mood": "3", "incident": "yes", "context": "other", "notes": "n"}
    assert validate_answers(Q, form(**vals))[0] == answers


def test_answers_display_unknown_ids_and_options():
    disp = answers_display(Q, {"mood": 2, "incident": True, "context": "gone", "zzz": "old", "aaa": False}, "fr", t)
    assert disp == [("Humeur générale", "2"), ("Y a-t-il eu un incident ?", "Oui"), ("Moment", "gone"),
                    ("Question archivée", "Non"), ("Question archivée", "old")]


@pytest.mark.parametrize("data", [
    None,
    {"questions": []},
    {"questions": [{"id": "a", "type": "nope", "label": {"fr": "A"}}]},
    {"questions": [{"id": "a", "type": "yesno"}]},
    {"questions": [{"id": "a", "type": "yesno", "label": {"fr": "A"}},
                   {"id": "a", "type": "yesno", "label": {"fr": "B"}}]},
    {"questions": [{"id": "a", "type": "scale", "min": 5, "max": 1, "label": {"fr": "A"}}]},
    {"questions": [{"id": "a", "type": "choice", "options": [], "label": {"fr": "A"}}]},
    {"questions": [{"id": "a", "type": "choice", "label": {"fr": "A"},
                    "options": [{"id": "x", "label": {"fr": "X"}}, {"id": "x", "label": {"fr": "Y"}}]}]},
    {"questions": [{"id": "a", "type": "text", "max_length": 0, "label": {"fr": "A"}}]},
    {"questions": [{"id": "csrf_token", "type": "yesno", "label": {"fr": "A"}}]},
])
def test_invalid_questionnaire_rejected(data):
    with pytest.raises(QuestionnaireError):
        parse_questions(data)


def test_missing_translation_falls_back_to_fr():
    qs = parse_questions({"questions": [{"id": "a", "type": "yesno", "label": {"fr": "Bonjour"}}]})
    assert localize(qs, "lt")[0]["label"] == "Bonjour"
    assert localize(qs, "en")[0]["label"] == "Bonjour"


def test_replacement_questionnaire_needs_no_code_change(settings, tmp_path, login):
    """A different questions.yaml seeds a fresh database through QUESTIONS_PATH."""
    from fastapi.testclient import TestClient
    from app.main import create_app
    from tests.conftest import csrf
    p = tmp_path / "q2.yaml"
    p.write_text("questions:\n  - id: homework\n    type: yesno\n    required: true\n"
                 "    label: {fr: Devoirs, lt: Namų darbai, en: Homework}\n", encoding="utf-8")
    app2 = create_app(settings.with_(questions_path=str(p), database_path=str(tmp_path / "q2.db")))
    with TestClient(app2, follow_redirects=False) as c:
        login(c, "alice@school.demo.edu")
        r = c.get("/entries/new")
        assert [q["id"] for q in r.context["questions"]] == ["homework"]
        from tests.conftest import legacy_fill_path
        path = legacy_fill_path(c)                      # the live journal form (routes_user9)
        assert c.post(path, data={"homework": "yes", "csrf_token": csrf(c)}).status_code == 303
        # a key of the replaced questionnaire is not a question any more: never stored
        assert c.post(path, data={"mood": "3", "homework": "yes", "csrf_token": csrf(c)}).status_code == 303
        from app.db import Entry
        with app2.state.sessionmaker() as s2:
            assert [e.answers for e in s2.query(Entry).order_by(Entry.id)] == [{"homework": True}] * 2
