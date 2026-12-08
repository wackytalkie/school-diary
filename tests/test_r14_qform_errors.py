"""Round 14 (owner: "Correct the highlighted fields" — and nothing is highlighted). Real case: a Number question in
the English interface, unit "mg": the French unit label is required, but the French and Lithuanian unit fields were
hidden inputs. Every error the question form reports is now named in the banner, linked to its field, and the field
is marked; the Advanced block opens when the field lives there."""
from __future__ import annotations

import html
import re
from datetime import date

from app.db import Question, Setting
from tests.conftest import csrf
from tests.test_round9_quest import _owner, add_stage, new_project


def _world(db, new_client, login):
    client = _owner(new_client, login)
    client.cookies.set("lang", "en")
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    db.add(Setting(key=f"r9q.stage.{stage.id}", value="manual"))
    db.commit()
    return client, stage


def _dosage(client, **extra):
    data = {"csrf_token": csrf(client), "type": "number", "label_en": "Please specify the dosage.",
            "translation_fr": "Please specify the dosage.", "translation_lt": "Please specify the dosage.",
            "unit_label_en": "mg", "min": "0", "max": "", "decimals": "0", "roles_shown": "1", "roles": "parent",
            "required": "1", "placement": "questionnaire"}
    data.update(extra)
    return data


def _banner(text):
    block = re.search(r'<div class="alert danger" id="q14-errors" role="alert">(.*?)</div>', text, re.S)
    assert block, "no error banner with the list"
    return [(href, re.sub(r"<[^>]+>", "", label).strip()) for href, label in
            re.findall(r'<li><a href="#([a-z0-9-]+)">(.*?)</li>', block.group(1), re.S)]


def test_the_screenshot_case_saves_a_number_without_unit(db, new_client, login):
    """English interface, Unit left empty — the form hint says "Default: no unit". It used to fail on the hidden
    French copy with nothing marked (and the unit code silently became "unit"); the unit is optional now."""
    client, stage = _world(db, new_client, login)
    response = client.post(f"/admin/stages/{stage.id}/questions", data=_dosage(client, unit_label_en=""))
    assert response.status_code == 303
    db.expire_all()
    question = db.query(Question).filter_by(stage_id=stage.id).one()
    assert question.unit_key == "none" and not any((question.unit_labels or {}).values())
    page = html.unescape(client.get(f"/admin/stages/{stage.id}/questions/new?type=number").text)
    assert 'type="hidden" name="unit_label_fr"' not in page                 # no hidden copy left behind
    assert re.search(r'<input id="unit-label-fr"[^>]*name="unit_label_fr"', page)


def test_a_too_long_french_unit_opens_translations_and_marks_it(db, new_client, login):
    client, stage = _world(db, new_client, login)
    response = client.post(f"/admin/stages/{stage.id}/questions", data=_dosage(client, unit_label_fr="m" * 41))
    assert response.status_code == 422
    text = html.unescape(response.text)
    assert [row for row in _banner(text) if row[0] == "unit-label-fr"]
    field = re.search(r'<input id="unit-label-fr"[^>]*>', text)
    assert field and 'name="unit_label_fr"' in field.group(0) and 'aria-invalid="true"' in field.group(0)
    assert '<details class="q9-details" open>' in text


def test_the_unit_can_be_translated_in_every_language_and_saved(db, new_client, login):
    client, stage = _world(db, new_client, login)
    response = client.post(f"/admin/stages/{stage.id}/questions",
                           data=_dosage(client, unit_label_fr="mg", unit_label_lt="mg"))
    assert response.status_code == 303
    db.expire_all()
    question = db.query(Question).filter_by(stage_id=stage.id).one()
    assert question.unit_labels == {"fr": "mg", "lt": "mg", "en": "mg"}
    page = html.unescape(client.get(f"/admin/questions/{question.id}/edit").text)
    for code in ("fr", "lt"):
        assert re.search(rf'<input id="unit-label-{code}"[^>]*name="unit_label_{code}"[^>]*value="mg"', page), code


def test_every_reported_error_is_listed_and_linked(db, new_client, login):
    client, stage = _world(db, new_client, login)
    response = client.post(f"/admin/stages/{stage.id}/questions", data=_dosage(
        client, unit_label_fr="mg", decimals="7", translation_fr="", label_en="x" * 501))
    assert response.status_code == 422
    listed = dict(_banner(html.unescape(response.text)))
    assert listed.get("decimals", "").startswith("Decimal places:")
    assert listed.get("question-text", "").startswith("Question · English:")
    for target in listed:
        assert re.search(rf'id="{target}"[^>]*aria-invalid="true"|aria-invalid="true"[^>]*id="{target}"',
                         response.text), target


# --- Codex review (round 14): every error, of every kind, is linked to a field that is marked -------------------
import pytest  # noqa: E402

BASE = {"label_en": "How was it?", "translation_fr": "Comment ça s'est passé ?", "roles_shown": "1",
        "roles": "parent", "placement": "questionnaire"}
LONG = "z" * 501


def _post(client, stage, qtype, **fields):
    data = {"csrf_token": csrf(client), "type": qtype, **BASE}
    data.update({key: value for key, value in fields.items() if value is not None})
    for key in [k for k, v in fields.items() if v is None]:
        data.pop(key, None)
    return client.post(f"/admin/stages/{stage.id}/questions", data=data)


CASES = [
    ("number", {"unit_label_en": "mg", "min": "5", "max": "5"}, "number-max"),
    ("number", {"unit_label_en": "mg", "decimals": "7"}, "decimals"),
    ("number", {"unit_label_en": "mg", "unit_label_lt": "m" * 41}, "unit-label-lt"),
    ("duration", {"duration_min_hours": "x"}, "duration-min-hours"),
    ("duration", {"duration_min_hours": "5", "duration_max_hours": "2"}, "duration-max-hours"),
    ("scale", {"min": "1", "max": "x"}, "max"),
    ("scale", {"min": "1", "max": "5", "min_label_lt": LONG}, "tr-min-label-lt"),
    ("yesno", {"yes_label_en": "Yes", "no_label_en": "No", "yes_label_lt": LONG}, "tr-yes-label-lt"),
    ("choice", {"opt_pos": ["1", "2"], "opt_id": ["", ""], "opt_label_en": ["", ""]}, "option-1"),
    ("choice", {"opt_pos": ["1", "2"], "opt_id": ["", ""], "opt_label_en": ["Calm", "Busy"],
                "opt_label_lt": [LONG, ""]}, "option-1"),
    ("text", {"text_size": "short", "prompt_hint_en": "Short", "prompt_hint_lt": LONG}, "tr-prompt-hint-lt"),
    ("text", {"roles": None}, "roles-first"),
    ("text", {"placement": "group:999999"}, "placement"),
    ("change", {**{f"change_label_{t}_{c}": "x" for t in ("m2", "m1", "z0", "p1", "p2") for c in ("fr", "en")},
                "change_labels_shown": "1", "change_label_p2_lt": LONG}, "tr-change-2-lt"),
    ("change", {**{f"change_label_{t}_{c}": "x" for t in ("m2", "m1", "z0", "p1", "p2") for c in ("fr", "en")},
                "change_labels_shown": "1", "change_label_m2_en": LONG}, "change--2"),
]


@pytest.mark.parametrize("qtype, fields, expected", CASES, ids=[f"{c[0]}-{c[2]}" for c in CASES])
def test_every_error_kind_links_to_a_marked_field(db, new_client, login, qtype, fields, expected):
    client, stage = _world(db, new_client, login)
    response = _post(client, stage, qtype, **fields)
    assert response.status_code == 422, qtype
    text = html.unescape(response.text)
    banner = re.search(r'<div class="alert danger" id="q14-errors" role="alert">(.*?)</div>', text, re.S).group(1)
    items = re.findall(r"<li>(.*?)</li>", banner, re.S)
    assert items and all(item.startswith('<a href="#') for item in items), items      # every row has a link
    targets = re.findall(r'<li><a href="#([a-z0-9-]+)">', banner)
    assert expected in targets, targets
    for target in targets:
        element = re.search(rf'<(input|select|textarea|button)\b[^>]*\bid="{target}"[^>]*>', text)
        assert element, f"no field with id {target}"
        assert 'aria-invalid="true"' in element.group(0), element.group(0)
        assert re.search(rf'<p class="error" id="err-{target}">', text), f"no message next to {target}"
    if any(t.startswith(("tr-", "label-", "unit-label-")) for t in targets):
        assert '<details class="q9-details" open>' in text


def test_other_language_labels_are_visible_and_saved(db, new_client, login):
    client, stage = _world(db, new_client, login)
    response = _post(client, stage, "yesno", yes_label_en="Yes", no_label_en="No",
                     yes_label_fr="Oui", no_label_fr="Non", yes_label_lt="Taip", no_label_lt="Ne")
    assert response.status_code == 303
    db.expire_all()
    question = db.query(Question).filter_by(stage_id=stage.id).one()
    page = html.unescape(client.get(f"/admin/questions/{question.id}/edit").text)
    for code, word in (("fr", "Oui"), ("lt", "Taip")):
        assert re.search(rf'<input id="tr-yes-label-{code}" name="yes_label_{code}" value="{word}"', page)
    assert re.search(r'<input id="tr-yes-label-en" value="Yes" readonly', page)        # current language
    assert 'type="hidden" name="yes_label_' not in page
    response = _post(client, stage, "choice", opt_pos=["1", "2"], opt_id=["", ""],
                     opt_label_en=["Calm", "Busy"], opt_label_fr=["Calme", "Agité"], opt_label_lt=["Ramus", "Judrus"])
    assert response.status_code == 303
    db.expire_all()
    choice = db.query(Question).filter_by(stage_id=stage.id, type="choice").one()
    page = html.unescape(client.get(f"/admin/questions/{choice.id}/edit").text)
    assert re.search(r'<input id="tr-option-2-lt" name="opt_label_lt" value="Judrus"', page)
    assert 'type="hidden" name="opt_label_' not in page
