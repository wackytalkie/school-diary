"""Round 2 / SPEC 16: questionnaire stored in the DB and edited by the admin."""
import csv
import io
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import select

from app.db import Entry, Question
from app.main import create_app
from app.qstore import slugify, unique_slug
from tests.conftest import TEACHER_A, VALID, add_entry, csrf, post_entry


def questions(db):
    db.expire_all()
    return db.scalars(select(Question).order_by(Question.position, Question.id)).all()


def q_by_key(db, key):
    db.expire_all()
    return db.scalar(select(Question).where(Question.key == key))


def post(client, path, data=None, token="auto"):
    payload = dict(data or {})
    if token == "auto":
        payload["csrf_token"] = csrf(client)
    elif token is not None:
        payload["csrf_token"] = token
    return client.post(path, data=payload)


def create_q(admin, **fields):
    data = {"type": "yesno", "label_fr": "Question", "label_lt": "", "label_en": ""}
    data.update(fields)
    return post(admin, "/admin/questions", data)


# --------------------------------------------------------------------------- seeding

def test_seeded_from_yaml_once(app, db, settings, tmp_path):
    keys = [q.key for q in questions(db)]
    assert keys == ["mood", "incident", "context", "notes"]
    mood = q_by_key(db, "mood")
    assert (mood.min, mood.max, mood.required, mood.hidden) == (1, 5, True, False)
    ctx = q_by_key(db, "context")
    assert [o["id"] for o in ctx.options] == ["lesson", "break", "other"]
    # Edit in DB, then restart with a different yaml: the DB wins, the yaml is ignored.
    mood.labels = {"fr": "Humeur modifiée", "lt": "", "en": ""}
    db.commit()
    other = tmp_path / "other.yaml"
    other.write_text("questions:\n  - id: x\n    type: yesno\n    label: {fr: X}\n", encoding="utf-8")
    app2 = create_app(settings.with_(questions_path=str(other)))
    s2 = app2.state.sessionmaker()
    try:
        assert [q.key for q in s2.scalars(select(Question).order_by(Question.position)).all()] == keys
        assert s2.scalar(select(Question).where(Question.key == "mood")).labels["fr"] == "Humeur modifiée"
    finally:
        s2.close()


# --------------------------------------------------------------------------- access

ADMIN_POSTS = ["/admin/questions", "/admin/questions/{id}", "/admin/questions/{id}/visibility"]


@pytest.mark.parametrize("path", ADMIN_POSTS)
def test_admin_only_and_csrf_on_question_posts(path, teacher, admin, db):
    qid = q_by_key(db, "incident").id
    path = path.format(id=qid)
    data = {"type": "yesno", "label_fr": "Nouvelle", "direction": "up"}
    assert post(teacher, path, data).status_code == 403
    assert post(admin, path, data, token=None).status_code == 403
    assert post(admin, path, data, token="wrong").status_code == 403
    assert [q.key for q in questions(db)] == ["mood", "incident", "context", "notes"]
    assert all(not q.hidden for q in questions(db))
    assert q_by_key(db, "incident").labels["fr"] == "Y a-t-il eu un incident ?"


def test_unknown_question_404(admin):
    assert admin.get("/admin/questions/999/edit").status_code == 404
    assert post(admin, "/admin/questions/999", {"label_fr": "x"}).status_code == 404
    assert post(admin, "/admin/questions/999/visibility").status_code == 404


# --------------------------------------------------------------------------- list

def test_questions_list_with_answer_counts(admin, db):
    add_entry(db, TEACHER_A, datetime(2026, 1, 10, 10), {"mood": 3, "incident": False, "context": "break"})
    add_entry(db, TEACHER_A, datetime(2026, 1, 11, 10), {"mood": 4, "incident": True, "notes": ""})
    # round 5: /admin/questions → the "Journal de suivi" stage editor (question rows are dicts)
    r = admin.get("/admin/questions", follow_redirects=True)
    assert r.status_code == 200
    rows = r.context["questions"]
    assert [q["key"] for q in rows] == ["mood", "incident", "context", "notes"]
    counts = {q["key"]: q["answers"] for q in rows}
    assert counts == {"mood": 2, "incident": 2, "context": 1, "notes": 0}
    ctx = rows[2]
    assert ctx["type"] == "choice" and ctx["label_fr"] == "Moment" and not ctx["hidden"] and not ctx["required"]
    assert [o["id"] for o in ctx["q"].options] == ["lesson", "break", "other"]
    assert rows[0]["required"] is True
    assert "Humeur générale" in r.text


# --------------------------------------------------------------------------- create

def test_new_form_context(admin):
    r = admin.get("/admin/questions/new?type=choice", follow_redirects=True)
    assert r.status_code == 200
    assert r.context["mode"] == "new" and r.context["qtype"] == "choice"
    assert len(r.context["options"]) == 3 and all(o["id"] == "" for o in r.context["options"])
    v = r.context["values"]
    for k in ("key", "required", "label_fr", "label_lt", "label_en", "min", "max", "min_label_fr",
              "max_label_en", "max_length"):
        assert k in v
    # unknown type → the type picker (round 5, screen 52)
    assert [t["k"] for t in admin.get("/admin/questions/new?type=bogus", follow_redirects=True).context["types"]][:3] \
        == ["scale", "matrix", "change"]
    for qtype in ("scale", "yesno", "text"):
        assert admin.get(f"/admin/questions/new?type={qtype}", follow_redirects=True).status_code == 200


def test_create_each_type_and_appears_on_teacher_form(admin, teacher, db):
    assert create_q(admin, type="yesno", label_fr="Devoirs faits ?", label_en="Homework done?",
                    required="1").status_code == 303
    assert create_q(admin, type="scale", label_fr="Concentration", min="0", max="4",
                    min_label_fr="Faible", max_label_fr="Forte", max_label_lt="Stipri").status_code == 303
    assert create_q(admin, type="text", label_fr="Remarque", max_length="300").status_code == 303
    r = create_q(admin, type="choice", label_fr="Lieu",
                 opt_id=["", "", ""], opt_label_fr=["Classe", "Cour de récréation", ""],
                 opt_label_lt=["Klasė", "", ""], opt_label_en=["", "", ""])
    assert r.status_code == 303 and r.headers["location"] == "/admin/questions"
    keys = [q.key for q in questions(db)]
    assert keys == ["mood", "incident", "context", "notes", "devoirs_faits", "concentration", "remarque", "lieu"]
    hw = q_by_key(db, "devoirs_faits")
    assert hw.required and hw.labels == {"fr": "Devoirs faits ?", "lt": "", "en": "Homework done?"}
    sc = q_by_key(db, "concentration")
    assert (sc.min, sc.max) == (0, 4) and sc.min_label["fr"] == "Faible" and sc.max_label["lt"] == "Stipri"
    assert q_by_key(db, "remarque").max_length == 300
    lieu = q_by_key(db, "lieu")
    assert lieu.options == [
        {"id": "classe", "label": {"fr": "Classe", "lt": "Klasė", "en": ""}, "hidden": False},
        {"id": "cour_de_recreation", "label": {"fr": "Cour de récréation", "lt": "", "en": ""}, "hidden": False},
    ]
    # Teacher form: new questions, LT falls back to FR.
    teacher.cookies.set("lang", "lt")
    qs = {q["id"]: q for q in teacher.get("/entries/new").context["questions"]}
    assert qs["devoirs_faits"]["label"] == "Devoirs faits ?"
    assert [o["label"] for o in qs["lieu"]["options"]] == ["Klasė", "Cour de récréation"]
    assert qs["concentration"]["min"] == 0 and qs["concentration"]["max_label"] == "Stipri"
    # And validation uses them.
    r = post_entry(teacher, {**VALID, "devoirs_faits": "yes", "concentration": "4", "lieu": "classe",
                             "remarque": "ok"})
    assert r.status_code == 303
    e = db.scalars(select(Entry)).one()
    assert e.answers["devoirs_faits"] is True and e.answers["concentration"] == 4 and e.answers["lieu"] == "classe"
    assert post_entry(teacher, {**VALID}).status_code == 422  # devoirs_faits is required


def test_key_generation_unique_and_format(admin, db):
    assert create_q(admin, label_fr="Élève très calme ?").status_code == 303
    assert create_q(admin, label_fr="Élève  très   calme").status_code == 303
    assert create_q(admin, label_fr="ÉLÈVE TRÈS CALME!").status_code == 303
    assert [q.key for q in questions(db)][-3:] == ["eleve_tres_calme", "eleve_tres_calme_2", "eleve_tres_calme_3"]
    # Explicit key.
    assert create_q(admin, label_fr="Autre", key="my_key_1").status_code == 303
    assert q_by_key(db, "my_key_1") is not None
    for bad in ("Bad", "with space", "été", "a-b", "x" * 61, "csrf_token"):
        r = create_q(admin, label_fr="Autre", key=bad)
        assert r.status_code == 422, bad
        assert r.context["errors"]["key"] == "error.key_format"
    r = create_q(admin, label_fr="Autre", key="mood")
    assert r.status_code == 422 and r.context["errors"]["key"] == "error.duplicate"
    # A label with nothing transliterable still gets a key.
    assert create_q(admin, label_fr="???").status_code == 303
    assert questions(db)[-1].key == "q"


def test_slugify_unit():
    assert slugify("Cour de récréation") == "cour_de_recreation"
    assert slugify("Cœur / Œuvre") == "coeur_oeuvre"
    assert slugify("  --  ") == ""
    assert unique_slug("a", {"a", "a_2"}) == "a_3"
    assert unique_slug("", set()) == "q"
    assert unique_slug("csrf_token", set()) == "csrf_token_2"


@pytest.mark.parametrize("fields,field,error", [
    ({"label_fr": ""}, "label_fr", "error.required"),
    ({"label_fr": "x" * 501}, "label_fr", "error.too_long"),
    ({"type": "scale", "min": "1", "max": "1"}, "max", "error.min_max"),
    ({"type": "scale", "min": "5", "max": "1"}, "max", "error.min_max"),
    ({"type": "scale", "min": "1", "max": "11"}, "max", "error.min_max"),
    ({"type": "scale", "min": "a", "max": "5"}, "min", "error.invalid"),
    ({"type": "scale", "min": "1", "max": ""}, "max", "error.invalid"),
    ({"type": "scale", "min": "1", "max": "5", "min_label_lt": "only lt"}, "min_label_fr", "error.required"),
    ({"type": "text", "max_length": "0"}, "max_length", "error.out_of_range"),
    ({"type": "text", "max_length": "10001"}, "max_length", "error.out_of_range"),
    ({"type": "text", "max_length": "abc"}, "max_length", "error.invalid"),
    ({"type": "choice"}, "options", "error.no_options"),
    ({"type": "choice", "opt_id": ["", ""], "opt_label_fr": ["A", "B"], "opt_label_lt": ["", ""],
      "opt_label_en": ["", ""], "opt_hidden": ["new0", "new1"]}, "options", "error.no_options"),
    ({"type": "choice", "opt_id": [""], "opt_label_fr": [""], "opt_label_lt": ["Tik LT"], "opt_label_en": [""]},
     "options", "error.required"),
    ({"type": "choice", "opt_id": ["forged"], "opt_label_fr": ["A"], "opt_label_lt": [""], "opt_label_en": [""]},
     "options", "error.invalid"),
    ({"type": "bogus"}, "type", "error.invalid"),
])
def test_create_validation_rerenders_422(admin, db, fields, field, error):
    r = create_q(admin, **fields)
    assert r.status_code == 422
    assert r.context["errors"][field] == error
    assert r.context["mode"] == "new"
    assert len(questions(db)) == 4


def test_scale_points_boundaries(admin, db):
    assert create_q(admin, type="scale", label_fr="Deux", min="0", max="1").status_code == 303
    assert create_q(admin, type="scale", label_fr="Dix", min="1", max="10").status_code == 303
    assert create_q(admin, type="text", label_fr="Vide").status_code == 303
    assert q_by_key(db, "vide").max_length == 5000


def test_invalid_create_keeps_submitted_values(admin):
    r = create_q(admin, type="choice", label_fr="", label_en="Place",
                 opt_id=["", ""], opt_label_fr=["Classe", ""], opt_label_lt=["", ""], opt_label_en=["Room", ""])
    assert r.status_code == 422
    assert r.context["values"]["label_en"] == "Place"
    assert r.context["options"][0]["label_fr"] == "Classe" and r.context["options"][0]["label_en"] == "Room"
    assert len(r.context["options"]) >= 3  # empty rows to add more


# --------------------------------------------------------------------------- edit

def test_edit_form_context(admin, db):
    ctx = q_by_key(db, "context")
    r = admin.get(f"/admin/questions/{ctx.id}/edit")
    assert r.status_code == 200
    c = r.context
    assert c["mode"] == "edit" and c["qtype"] == "choice" and c["question_id"] == ctx.id
    assert c["values"]["key"] == "context" and c["values"]["label_fr"] == "Moment"
    # fix10 D21: no extra blank rows once three options exist ("Add option" adds more).
    assert [o["id"] for o in c["options"]] == ["lesson", "break", "other"]
    mood = q_by_key(db, "mood")
    v = admin.get(f"/admin/questions/{mood.id}/edit").context["values"]
    assert (v["min"], v["max"], v["min_label_fr"]) == ("1", "5", "Très mauvaise")


def test_edit_updates_mutables_and_ignores_immutables(admin, db):
    mood = q_by_key(db, "mood")
    r = post(admin, f"/admin/questions/{mood.id}", {
        "key": "hacked", "type": "text", "min": "0", "max": "9", "label_fr": "Humeur", "label_lt": "Nuotaika",
        "label_en": "", "min_label_fr": "Mal", "min_label_lt": "", "min_label_en": "", "max_label_fr": "",
        "max_label_lt": "", "max_label_en": "", "max_length": "7",
    })
    assert r.status_code == 303
    mood = q_by_key(db, "mood")
    assert mood is not None and mood.type == "scale" and (mood.min, mood.max) == (0, 9)
    assert mood.max_length is None and mood.required is False
    assert mood.labels == {"fr": "Humeur", "lt": "Nuotaika", "en": ""}
    assert mood.min_label == {"fr": "Mal", "lt": "", "en": ""} and mood.max_label is None
    assert q_by_key(db, "hacked") is None

    notes = q_by_key(db, "notes")
    assert post(admin, f"/admin/questions/{notes.id}", {"label_fr": "Commentaire", "max_length": "50",
                                                        "required": "on"}).status_code == 303
    notes = q_by_key(db, "notes")
    assert notes.max_length == 50 and notes.required is True
    r = post(admin, f"/admin/questions/{notes.id}", {"label_fr": "Commentaire", "max_length": "0"})
    assert r.status_code == 422 and r.context["errors"]["max_length"] == "error.out_of_range"
    assert r.context["mode"] == "edit" and r.context["question_id"] == notes.id


def choice_post(ids, fr, hidden=(), lt=None, en=None):
    n = len(ids)
    return {"label_fr": "Moment", "opt_id": ids, "opt_label_fr": fr, "opt_label_lt": lt or [""] * n,
            "opt_label_en": en or [""] * n, "opt_hidden": list(hidden)}


def test_choice_options_add_rename_hide_reorder(admin, teacher, db):
    ctx = q_by_key(db, "context")
    r = post(admin, f"/admin/questions/{ctx.id}", choice_post(
        ["other", "lesson", "break", "", ""],
        ["Autre chose", "Pendant le cours", "Pendant la récréation", "Cantine", ""],
        hidden=["break"], en=["Other", "", "", "Canteen", ""]))
    assert r.status_code == 303
    ctx = q_by_key(db, "context")
    assert [(o["id"], o["hidden"]) for o in ctx.options] == [
        ("other", False), ("lesson", False), ("break", True), ("cantine", False)]
    assert ctx.options[0]["label"] == {"fr": "Autre chose", "lt": "", "en": "Other"}
    # Teacher form: hidden option gone, order applied.
    q = next(q for q in teacher.get("/entries/new").context["questions"] if q["id"] == "context")
    assert [o["id"] for o in q["options"]] == ["other", "lesson", "cantine"]
    assert post_entry(teacher, {**VALID, "context": "break"}).status_code == 422
    assert post_entry(teacher, {**VALID, "context": "cantine"}).status_code == 303
    # The preceding entry freezes the option shape; later posted option changes are ignored.
    r = post(admin, f"/admin/questions/{ctx.id}", choice_post(
        ["other", "lesson", "break", "cantine", ""], ["Autre", "Cours", "Récré", "Cantine", "Cantine"],
        hidden=["new4"]))
    assert r.status_code == 303
    ctx = q_by_key(db, "context")
    assert [(o["id"], o["hidden"]) for o in ctx.options] == [
        ("other", False), ("lesson", False), ("break", True), ("cantine", False)]


def test_existing_option_missing_from_post_is_kept(admin, db):
    ctx = q_by_key(db, "context")
    r = post(admin, f"/admin/questions/{ctx.id}", choice_post(["lesson"], ["Cours"]))
    assert r.status_code == 303
    ctx = q_by_key(db, "context")
    assert [o["id"] for o in ctx.options] == ["lesson", "break", "other"]
    assert ctx.options[0]["label"]["fr"] == "Cours"


def test_choice_edit_errors(admin, db):
    ctx = q_by_key(db, "context")
    r = post(admin, f"/admin/questions/{ctx.id}", choice_post(
        ["lesson", "break", "other"], ["a", "b", "c"], hidden=["lesson", "break", "other"]))
    assert r.status_code == 422 and r.context["errors"]["options"] == "error.no_options"
    r = post(admin, f"/admin/questions/{ctx.id}", choice_post(["lesson", "lesson"], ["a", "b"]))
    assert r.status_code == 422 and r.context["errors"]["options"] == "error.invalid"
    r = post(admin, f"/admin/questions/{ctx.id}", choice_post(["lesson", "break", "other"], ["a", "", "c"]))
    assert r.status_code == 422 and r.context["errors"]["options"] == "error.required"
    assert [o["label"]["fr"] for o in q_by_key(db, "context").options] == [
        "Pendant le cours", "Pendant la récréation", "Autre"]


# --------------------------------------------------------------------------- move / visibility

def test_question_move_up_down_is_gone(admin, db):
    """Round 10 fixes (owner): a question's code decides its place — no Move up / Move down any more."""
    ids = {q.key: q.id for q in questions(db)}
    assert post(admin, f"/admin/questions/{ids['context']}/move", {"direction": "up"}).status_code in (404, 405)
    assert [q.key for q in questions(db)] == ["mood", "incident", "context", "notes"]


def test_code_order_applies_to_teacher_form_display_and_export(admin, teacher, db):
    """Questions go by their code (natural order), uncoded ones after them in the order they were added."""
    post_entry(teacher)
    for key, code in (("notes", "A.1.10"), ("context", "A.1.2")):
        q = q_by_key(db, key)
        q.labels = {lang: f"{code} · {text}" for lang, text in q.labels.items()}
        db.commit()
    assert [q["id"] for q in teacher.get("/entries/new").context["questions"]] == [
        "context", "notes", "mood", "incident"]
    (day, views), = teacher.get("/entries").context["days"]
    assert [lab for lab, _ in views[0].answers_display] == [
        "A.1.2 · Moment", "A.1.10 · Commentaire", "Humeur générale", "Y a-t-il eu un incident ?"]
    header = next(csv.reader(io.StringIO(admin.get("/admin/export.csv").content.decode("utf-8-sig"))))
    assert header[10:] == ["context", "notes", "mood", "incident"]


def test_hide_question_effects(admin, teacher, db):
    post_entry(teacher, {**VALID, "notes": "noté"})
    e = db.scalars(select(Entry)).one()
    notes = q_by_key(db, "notes")
    assert post(admin, f"/admin/questions/{notes.id}/visibility").status_code == 303
    assert q_by_key(db, "notes").hidden is True
    assert admin.get("/admin/questions", follow_redirects=True).context["questions"][3]["hidden"] is True
    # Teacher form no longer shows it; a posted answer to it is never stored.
    assert [q["id"] for q in teacher.get("/entries/new").context["questions"]] == ["mood", "incident", "context"]
    assert post_entry(teacher, VALID).status_code == 303
    newest = db.scalars(select(Entry).order_by(Entry.id.desc())).first()
    assert newest.id != e.id and "notes" not in newest.answers
    assert post_entry(teacher, {"mood": "2", "incident": "no"}).status_code == 303
    # Editing the old entry keeps the hidden question's answer untouched.
    assert [q["id"] for q in teacher.get(f"/entries/{e.id}/edit").context["questions"]] == [
        "mood", "incident", "context"]
    assert post_entry(teacher, {"mood": "5", "incident": "yes"}, path=f"/entries/{e.id}").status_code == 303
    db.expire_all()
    e = db.get(Entry, e.id)
    assert e.answers == {"mood": 5, "incident": True, "notes": "noté"}
    # Display and export still show hidden question with its label.
    page = teacher.get("/entries")
    assert any(("Commentaire", "noté") in v.answers_display for _, vs in page.context["days"] for v in vs)
    groups = admin.get("/admin").context["groups"]
    assert any(("Commentaire", "noté") in v.answers_display for g in groups for _, vs in g["days"] for v in vs)
    rows = list(csv.reader(io.StringIO(admin.get("/admin/export.csv").content.decode("utf-8-sig"))))
    assert rows[0][10:] == ["mood", "incident", "context", "notes"]
    wb = load_workbook(io.BytesIO(admin.get("/admin/export.xlsx").content))
    assert [c.value for c in wb.active[1]][10:] == ["Humeur générale", "Y a-t-il eu un incident ?", "Moment",
                                                   "Commentaire"]
    # Show again.
    assert post(admin, f"/admin/questions/{notes.id}/visibility").status_code == 303
    assert "notes" in [q["id"] for q in teacher.get("/entries/new").context["questions"]]


def test_hidden_option_kept_on_edit(admin, teacher, db):
    """Legacy data: an option hidden in the stored question stays available (pre-selected) on entries that use
    it, but is not offered to new answers."""
    post_entry(teacher, {**VALID, "context": "break"})
    e = db.scalars(select(Entry)).one()
    ctx = q_by_key(db, "context")
    ctx.options = [{**option, "hidden": option["id"] == "break"} for option in ctx.options]
    db.commit()
    assert [o["id"] for o in next(q for q in teacher.get("/entries/new").context["questions"]
                                  if q["id"] == "context")["options"]] == ["lesson", "other"]
    # The edit form of the old entry still offers the stored hidden option, pre-selected.
    r = teacher.get(f"/entries/{e.id}/edit")
    opts = next(q for q in r.context["questions"] if q["id"] == "context")["options"]
    assert [o["id"] for o in opts] == ["lesson", "break", "other"]
    assert r.context["values"]["context"] == "break"
    # Saving unchanged stays valid.
    assert post_entry(teacher, {**VALID, "context": "break", "mood": "2"}, path=f"/entries/{e.id}").status_code == 303
    db.expire_all()
    assert db.get(Entry, e.id).answers["context"] == "break"
    # Display shows the hidden option label.
    (day, views), = teacher.get("/entries").context["days"]
    assert ("Moment", "Pendant la récréation") in views[0].answers_display
    # Another entry cannot switch to the hidden option.
    post_entry(teacher, {**VALID, "context": "other"})
    e2 = db.scalars(select(Entry).order_by(Entry.id.desc())).first()
    r = post_entry(teacher, {**VALID, "context": "break"}, path=f"/entries/{e2.id}")
    assert r.status_code == 422
    db.expire_all()
    assert db.get(Entry, e2.id).answers["context"] == "other"


def test_legacy_keys_still_shown(admin, db):
    add_entry(db, TEACHER_A, datetime(2026, 1, 10, 10), {"mood": 3, "old_q": "legacy"})
    r = admin.get("/admin")
    assert "legacy" in r.text


def test_questions_pages_render(admin, db):
    """The real templates render all admin questionnaire pages (incl. errors)."""
    assert admin.get("/admin/questions", follow_redirects=True).status_code == 200
    for qtype in ("scale", "yesno", "choice", "text"):
        r = admin.get(f"/admin/questions/new?type={qtype}", follow_redirects=True)
        assert r.status_code == 200 and 'name="csrf_token"' in r.text
    for q in questions(db):
        r = admin.get(f"/admin/questions/{q.id}/edit")
        assert r.status_code == 200 and f"/admin/questions/{q.id}" in r.text
    r = create_q(admin, type="scale", label_fr="", min="3", max="1")
    assert r.status_code == 422 and 'name="csrf_token"' in r.text


def test_round_trip_through_rendered_forms(admin, db):
    """Field names in the real edit form match what the backend parses (choice question)."""
    import re
    ctx = q_by_key(db, "context")
    options = [dict(option) for option in ctx.options]
    options[1]["hidden"] = True
    ctx.options = options
    db.commit()
    html = admin.get(f"/admin/questions/{ctx.id}/edit").text
    for name in ("label_fr", "label_lt", "label_en", "opt_id", "opt_label_fr", "opt_label_lt", "opt_label_en",
                 "opt_hidden", "required"):
        assert re.search(rf'name="{name}"', html), name
    html = admin.get("/admin/questions/new?type=scale", follow_redirects=True).text
    for name in ("key", "min", "max", "min_label_fr", "max_label_fr"):
        assert re.search(rf'name="{name}"', html), name
    assert re.search(r'name="(type|qtype)"', html)
    assert re.search(r'name="max_length"', admin.get("/admin/questions/new?type=text", follow_redirects=True).text)
    html = admin.get("/admin/questions", follow_redirects=True).text
    assert 'name="direction"' not in html and "/visibility" in html  # no Move up / down (Round 10 fixes)


def test_hidden_option_state_round_trips_without_hidden_compatibility_controls(admin, db):
    """Stored hidden choices round-trip as data; blank rows do not ship fake hidden controls."""
    import re
    ctx = q_by_key(db, "context")
    options = [dict(option) for option in ctx.options]
    options[1]["hidden"] = True
    ctx.options = options
    db.commit()
    html = admin.get(f"/admin/questions/{ctx.id}/edit").text
    assert re.findall(r'name="opt_hidden" value="([^"]+)"', html) == ["break"]
    assert 'class="visually-hidden"' not in html.split('class="q9-option-list"')[0].rsplit(
        '<section class="q9-options">', 1)[-1]
    r = post(admin, f"/admin/questions/{ctx.id}", choice_post(
        ["lesson", "break", "other"], ["Cours", "Récré", "Autre"], hidden=["break"]))
    assert r.status_code == 303
    assert q_by_key(db, "context").options[1] == {
        "id": "break", "label": {"fr": "Récré", "lt": "", "en": ""}, "hidden": True}


def test_option_order_follows_position_numbers(admin, teacher, db):
    ctx = q_by_key(db, "context")
    page = admin.get(f"/admin/questions/{ctx.id}/edit").text
    assert 'name="opt_pos"' in page
    data = choice_post(["lesson", "break", "other"], ["Pendant le cours", "Pendant la récréation", "Autre"])
    data["opt_pos"] = ["3", "1", "2"]
    r = post(admin, f"/admin/questions/{ctx.id}", data)
    assert r.status_code == 303
    ctx = q_by_key(db, "context")
    assert [o["id"] for o in ctx.options] == ["break", "other", "lesson"]
    q = next(q for q in teacher.get("/entries/new").context["questions"] if q["id"] == "context")
    assert [o["id"] for o in q["options"]] == ["break", "other", "lesson"]


def test_hiding_numeric_option_id_hides_only_that_option(admin, db):
    r = post(admin, "/admin/questions", {"type": "choice", "label_fr": "Note", "opt_id": ["", "", ""],
                                         "opt_label_fr": ["1", "2", "3"], "opt_label_lt": ["", "", ""],
                                         "opt_label_en": ["", "", ""]})
    assert r.status_code == 303
    q = q_by_key(db, "note")
    assert [o["id"] for o in q.options] == ["1", "2", "3"]
    # Rows posted in a different order; only option "1" ticked.
    data = choice_post(["3", "2", "1"], ["3", "2", "1"], hidden=["1"])
    data["label_fr"] = "Note"
    assert post(admin, f"/admin/questions/{q.id}", data).status_code == 303
    q = q_by_key(db, "note")
    assert {o["id"]: o["hidden"] for o in q.options} == {"1": True, "2": False, "3": False}
