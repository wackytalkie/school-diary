"""Round 14 (approved mockup 6a, variant A): the questionnaire name and respondent comment in every language from
the editor header — no more switching the interface language three times. The current language is edited in the
header fields; its row in Translations is read-only."""
from __future__ import annotations

import html
import re

from app.db import Stage
from tests.conftest import csrf
from tests.test_round9_respondents import respondent_project  # noqa: F401


def _post(client, stage, **data):
    data.setdefault("back", "questions")
    return client.post(f"/admin/stages/{stage.id}/heading", data={"csrf_token": csrf(client), **data},
                       follow_redirects=False)


def _summary(text):
    found = re.search(r'<details class="q14-tr"( open)?><summary>([^<]*)</summary>', text)
    assert found, "no Translations block"
    return bool(found.group(1)), found.group(2)


def test_all_languages_are_saved_from_one_form(respondent_project, db, admin):
    _client, _user, _project, stage = respondent_project
    stage.name, stage.instruction = {"fr": "Suivi quotidien", "lt": "", "en": "Daily check"}, {"fr": "", "lt": "", "en": ""}
    db.commit()
    admin.cookies.set("lang", "en")
    page = html.unescape(admin.get(f"/admin/stages/{stage.id}").text)
    assert _summary(page) == (False, "Translations · LT missing")
    assert re.search(r'<input value="Daily check" readonly', page)                       # current language
    assert 'name="name_en"' not in page and 'name="name_fr"' in page and 'name="name_lt"' in page
    response = _post(admin, stage, name="Daily check", comment="Please fill in after each lesson.",
                     name_fr="Questionnaire quotidien", comment_fr="Merci de remplir après chaque cours.",
                     name_lt="Kasdienis klausimynas", comment_lt="Užpildykite po kiekvienos pamokos.")
    assert response.status_code == 303
    db.expire_all()
    row = db.get(Stage, stage.id)
    assert row.name == {"fr": "Questionnaire quotidien", "lt": "Kasdienis klausimynas", "en": "Daily check"}
    assert row.instruction == {"fr": "Merci de remplir après chaque cours.",
                               "lt": "Užpildykite po kiekvienos pamokos.", "en": "Please fill in after each lesson."}
    page = html.unescape(admin.get(f"/admin/stages/{stage.id}").text)
    assert _summary(page) == (False, "Translations")
    admin.cookies.set("lang", "lt")
    assert "Kasdienis klausimynas" in admin.get(f"/admin/stages/{stage.id}").text


def test_a_too_long_translation_opens_the_block_and_marks_the_field(respondent_project, db, admin):
    _client, _user, _project, stage = respondent_project
    admin.cookies.set("lang", "en")
    before = dict(db.get(Stage, stage.id).name)
    response = _post(admin, stage, name="Daily check", comment="", name_fr="x" * 121, comment_fr="",
                     name_lt="", comment_lt="")
    assert response.status_code == 422
    text = html.unescape(response.text)
    assert _summary(text)[0] is True
    assert re.search(r'<input id="heading-name-fr" name="name_fr" value="x{121}"[^>]*aria-invalid="true"', text)
    assert '<p class="alert-title">Not saved</p>' in text
    db.expire_all()
    assert db.get(Stage, stage.id).name == before                                  # nothing half-saved


def test_old_form_without_translations_keeps_other_languages(respondent_project, db, admin):
    _client, _user, _project, stage = respondent_project
    stage.name = {"fr": "Suivi", "lt": "Stebėjimas", "en": "Follow-up"}
    db.commit()
    admin.cookies.set("lang", "en")
    assert _post(admin, stage, name="Follow-up 2", comment="").status_code == 303
    db.expire_all()
    assert db.get(Stage, stage.id).name == {"fr": "Suivi", "lt": "Stebėjimas", "en": "Follow-up 2"}
