"""Round 5 stage editor (screens 27, 81), question type picker + forms (52–57), "Même indicateur" (80),
Aperçu, copy / move / delete, and the round-2 questionnaire URLs."""
from datetime import date

from sqlalchemy import select

from app import campaigns as C
from app.db import Question, Stage
from tests.admin5_fixtures import KID, JORDAN, SAM, MORGAN, post, world  # noqa: F401


def stage_form(**over):
    data = {"name_fr": "Nouvelle questionnaire", "name_lt": "", "name_en": "", "instruction_fr": "Remplissez.",
            "instruction_lt": "", "instruction_en": "", "thanks_fr": "Merci", "thanks_lt": "", "thanks_en": "",
            "end_date": "2027-02-28", "periodicity": "weekly", "school_days_only": "1", "reminders_on": "1",
            "respondents": [SAM]}
    data.update(over)
    return data


def q_by_key(db, key):
    db.expire_all()
    return db.scalar(select(Question).where(Question.key == key))


# --------------------------------------------------------------------------- editor page

def test_stage_editor_current_stage(admin, world):
    s2 = world["s2"]
    r = admin.get(f"/admin/stages/{s2.id}")
    assert r.status_code == 200
    ctx = r.context
    assert ctx["stage_title"] == "2. Suivi hebdomadaire" and ctx["state"] == "current"
    assert ctx["editable"] == {"start_date": False, "end_date": True, "periodicity": False,
                               "school_days_only": False, "delete": False, "move": False}
    assert ctx["meta_len"] == "7 semaines" and ctx["n_resp"] == "2 répondants" and ctx["n_q"] == "4 questions"
    assert ctx["rule_box"]["strong"] == "7 périodes"
    assert "une réponse par enseignant et par semaine (du lundi au dimanche), du 14.12.2026 au 31.01.2027" \
        in ctx["rule_box"]["text"]
    resp = {r_["email"]: r_ for r_ in ctx["respondents"]}
    assert set(resp) >= {SAM, JORDAN, KID} and MORGAN not in resp          # readers never listed
    assert resp[KID]["role"] == "student"
    for text in ("Nom du questionnaire", "Calendrier et périodicité", "Début", "14.12.2026",
                 "Rappels par e-mail", "<strong>vendredi à 16:00</strong>", "Répondants", "Tout cocher",
                 "Tout décocher", "Instruction", "Remerciements de fin de questionnaire", "Questions du questionnaire",
                 "Ajouter une question", "Même indicateur que…", "Texte libre : pas de graphique", "Aperçu",
                 "Le questionnaire a commencé : la périodicité ne peut plus être modifiée.",
                 "Début et fin inclus. Le début ne change plus après le démarrage."):
        assert text in r.text, text
    assert "Supprimer le questionnaire" not in r.text          # started: cannot be deleted
    assert 'name="periodicity"' not in r.text             # frozen once started
    # copy select: other stages that have questions
    assert any("Observation initiale" in label for _sid, label in ctx["copy_from"])
    assert all(sid != s2.id for sid, _l in ctx["copy_from"])


def test_stage_editor_upcoming_and_draft(admin, world):
    s3, d1 = world["s3"], world["d1"]
    r = admin.get(f"/admin/stages/{s3.id}")
    assert r.context["editable"]["delete"] is True and "Supprimer le questionnaire" in r.text
    assert 'name="periodicity" value="once"' in r.text and "Une fois" in r.text
    assert "2 jours avant la fin, à 16:00" in r.text
    r = admin.get(f"/admin/stages/{d1.id}")
    assert r.context["state"] == "upcoming" and r.context["prev"] is None
    assert "Début et fin inclus. Les questionnaires d’un projet peuvent se chevaucher." in r.text


def test_update_stage_and_errors(admin, world, db):
    s3 = world["s3"]
    r = post(admin, f"/admin/stages/{s3.id}", stage_form(end_date="2027-01-20", respondents=[]))
    assert r.status_code == 422
    assert r.context["errors"] == {"end_date": "error.end_before_start", "respondents": "error.no_respondents"}
    # screen 81: alert + field errors, rule box waits for a valid end date
    for text in ("Certains champs doivent être corrigés.", "La fin doit être le 01.02.2027 ou après.",
                 "Choisissez au moins un répondant.", "Les périodes seront calculées quand la date de fin sera valide.",
                 "sec-error"):
        assert text in r.text, text
    r = post(admin, f"/admin/stages/{s3.id}", stage_form(name_fr="Bilan final", end_date="2027-02-14",
                                                         periodicity="once", respondents=[SAM, KID]))
    assert r.status_code == 303 and r.headers["location"] == f"/admin/campaigns/{s3.campaign_id}"
    db.expire_all()
    st = db.get(Stage, s3.id)
    assert st.name["fr"] == "Bilan final" and st.end_date == date(2027, 2, 14) and st.periodicity == "once"
    assert sorted(x.email for x in st.respondents) == [KID, SAM]
    assert post(admin, f"/admin/stages/{s3.id}", stage_form(respondents=[MORGAN])).context["errors"]["respondents"] \
        == "error.invalid"


def test_bulk_check_all_none_does_not_save(admin, world, db):
    s3 = world["s3"]
    r = post(admin, f"/admin/stages/{s3.id}", stage_form(name_fr="Typed", respondents=[], bulk="all"))
    assert r.status_code == 200 and r.context["errors"] == {}
    assert set(r.context["values"]["respondents"]) >= {SAM, JORDAN, KID}
    assert r.context["values"]["name_fr"] == "Typed"            # typed values kept
    r = post(admin, f"/admin/stages/{s3.id}", stage_form(bulk="none"))
    assert r.context["values"]["respondents"] == []
    db.expire_all()
    assert db.get(Stage, s3.id).name["fr"] == "Bilan"            # nothing saved
    # the form's first submit button (Enter key) is a plain save, not a bulk button
    html = admin.get(f"/admin/stages/{s3.id}").text
    form = html[html.index('id="stage-form"'):]
    assert form.index('<button type="submit" class="visually-hidden"') < form.index('name="bulk"')


def test_new_stage(admin, world, db):
    d = world["d"]
    r = admin.get(f"/admin/campaigns/{d.id}/stages/new")
    assert r.status_code == 200 and r.context["sd"] is None and r.context["start"] == date(2027, 6, 1)
    assert "Nouveau questionnaire" in r.text and "Enregistrez le questionnaire avant d’ajouter ses questions." in r.text
    r = post(admin, f"/admin/campaigns/{d.id}/stages", stage_form(end_date=""))
    assert r.status_code == 422 and r.context["errors"]["end_date"] == "error.required"
    r = post(admin, f"/admin/campaigns/{d.id}/stages", stage_form(end_date="2027-06-30", bulk="all"))
    assert r.status_code == 200 and len(d.stages) == 2
    r = post(admin, f"/admin/campaigns/{d.id}/stages", stage_form(end_date="2027-06-30"))
    assert r.status_code == 303
    st = db.scalar(select(Stage).where(Stage.campaign_id == d.id, Stage.position == 3))
    assert r.headers["location"] == f"/admin/stages/{st.id}" and st.end_date == date(2027, 6, 30)


def test_delete_and_move_stages(admin, world, db):
    s2, s3, d, d1, d2 = world["s2"], world["s3"], world["d"], world["d1"], world["d2"]
    r = post(admin, f"/admin/stages/{s2.id}/delete")
    assert r.status_code == 422 and r.context["notice"] == "error.stage_started"
    assert "Ce questionnaire a déjà commencé." in r.text
    assert post(admin, f"/admin/stages/{s2.id}/move", {"direction": "down"}).status_code == 403
    assert post(admin, f"/admin/stages/{d1.id}/move", {"direction": "sideways"}).status_code == 400
    r = post(admin, f"/admin/stages/{d1.id}/move", {"direction": "down"})
    assert r.status_code == 403
    assert post(admin, f"/admin/stages/{s3.id}/delete").status_code == 303
    sid = s3.id
    db.expunge_all()
    assert db.scalar(select(Stage).where(Stage.id == sid)) is None
    assert post(admin, "/admin/stages/9999/delete").status_code == 404


def test_copy_questions(admin, world, db):
    s3, s2 = world["s3"], world["s2"]
    r = post(admin, f"/admin/stages/{s3.id}/copy-questions", {"from_stage": str(s2.id)})
    assert r.status_code == 303 and r.headers["location"] == f"/admin/stages/{s3.id}#s-q"
    keys = [q.key for q in db.scalars(select(Question).where(Question.stage_id == s3.id)
                                      .order_by(Question.position))]
    assert keys == ["bilan_hum", "humeur_2", "devoirs_2", "ambiance_2", "commentaire_2"]
    assert post(admin, f"/admin/stages/{s3.id}/copy-questions", {"from_stage": str(s3.id)}).status_code == 404
    assert post(admin, f"/admin/stages/{s3.id}/copy-questions", {"from_stage": "x"}).status_code == 404


# --------------------------------------------------------------------------- question types (52–57)

def test_type_picker_and_forms(admin, world, db):
    s2 = world["s2"]
    r = admin.get(f"/admin/stages/{s2.id}/questions/new")
    assert r.status_code == 200
    assert [t["k"] for t in r.context["types"]] == ["scale", "yesno", "choice", "checks", "text", "date", "time",
                                                    "moment", "subject"]
    assert "Ajouter une question" in r.text and "Continuer" in r.text and "Cases à cocher" in r.text
    assert 'action="/admin/stages/%d/questions/new"' % s2.id in r.text and 'method="get"' in r.text
    for qtype, marker in (("date", "Jours en arrière au maximum"), ("time", "HH:MM, 24 heures"),
                          ("moment", "Moments proposés"), ("subject", "Matières proposées"),
                          ("checks", "Cases proposées"), ("scale", 'name="min"'), ("choice", 'name="opt_id"'),
                          ("text", 'name="max_length"'), ("yesno", 'name="label_fr"')):
        r = admin.get(f"/admin/stages/{s2.id}/questions/new?type={qtype}")
        assert r.status_code == 200 and r.context["qtype"] == qtype and marker in r.text, qtype
        assert f'action="/admin/stages/{s2.id}/questions"' in r.text
    r = admin.get(f"/admin/stages/{s2.id}/questions/new?type=moment")
    assert "Récréation" in r.text and "Liste de l&#39;école" in r.text
    assert 'href="/admin/settings#moment-h"' in r.text


def test_create_new_type_questions(admin, world, db):
    s2 = world["s2"]
    path = f"/admin/stages/{s2.id}/questions"
    r = post(admin, path, {"type": "date", "label_fr": "Date d'observation", "required": "1", "max_days_back": "7"})
    assert r.status_code == 303 and r.headers["location"] == f"/admin/stages/{s2.id}#s-q"
    q = q_by_key(db, "date_d_observation")
    assert q.type == "date" and q.stage_id == s2.id and q.max_days_back == 7 and q.required
    # at most one date per stage: picker shows it disabled; form + post refused
    r = admin.get(f"/admin/stages/{s2.id}/questions/new")
    assert next(t for t in r.context["types"] if t["k"] == "date")["disabled"] is True
    assert "Déjà présente dans ce questionnaire" in r.text
    r = admin.get(f"/admin/stages/{s2.id}/questions/new?type=date")
    assert r.status_code == 422 and r.context["error"] == "error.one_date"
    assert post(admin, path, {"type": "date", "label_fr": "Autre"}).status_code == 422
    r = post(admin, path, {"type": "checks", "label_fr": "Comportements", "opt_id": ["", "", ""],
                           "opt_label_fr": ["Bavardage", "Retard", ""], "opt_label_lt": ["", "", ""],
                           "opt_label_en": ["", "", ""]})
    assert r.status_code == 303
    assert [o["id"] for o in q_by_key(db, "comportements").options] == ["bavardage", "retard"]
    for qtype in ("time", "moment", "subject"):
        assert post(admin, path, {"type": qtype, "label_fr": f"Q {qtype}"}).status_code == 303
    assert q_by_key(db, "q_time").required is False
    r = post(admin, path, {"type": "bogus", "label_fr": "x"})
    assert r.status_code == 422 and r.context["error"] == "error.invalid"
    r = post(admin, path, {"type": "checks", "label_fr": ""})
    assert r.status_code == 422 and r.context["errors"]["label_fr"] == "error.required"
    assert r.context["errors"]["options"] == "error.no_options" and len(r.context["options"]) >= 3


def test_edit_move_hide_question_return_to_stage(admin, world, db):
    s2 = world["s2"]
    hum = q_by_key(db, "humeur")
    r = admin.get(f"/admin/questions/{hum.id}/edit")
    assert r.status_code == 200 and r.context["mode"] == "edit" and f'action="/admin/questions/{hum.id}"' in r.text
    assert f'href="/admin/stages/{s2.id}"' in r.text
    r = post(admin, f"/admin/questions/{hum.id}", {"label_fr": "Humeur", "required": "1"})
    assert r.status_code == 303 and r.headers["location"] == f"/admin/stages/{s2.id}#s-q"
    assert q_by_key(db, "humeur").labels["fr"] == "Humeur"
    r = post(admin, f"/admin/questions/{hum.id}", {"label_fr": ""})
    assert r.status_code == 422 and r.context["question_id"] == hum.id
    dev = q_by_key(db, "devoirs")
    assert post(admin, f"/admin/questions/{dev.id}/move", {"direction": "up"}).headers["location"] \
        == f"/admin/stages/{s2.id}#s-q"
    assert [q.key for q in db.scalars(select(Question).where(Question.stage_id == s2.id)
                                      .order_by(Question.position))][:2] == ["devoirs", "humeur"]
    assert post(admin, f"/admin/questions/{dev.id}/move", {"direction": "x"}).status_code == 400
    assert post(admin, f"/admin/questions/{dev.id}/visibility").status_code == 303
    assert q_by_key(db, "devoirs").hidden is True
    page = admin.get(f"/admin/stages/{s2.id}")
    assert "Masquée" in page.text and "Afficher" in page.text and page.context["n_q"] == "3 questions"
    for path in ("/admin/questions/9999/edit",):
        assert admin.get(path).status_code == 404
    assert post(admin, "/admin/questions/9999/move", {"direction": "up"}).status_code == 404


# --------------------------------------------------------------------------- "Même indicateur" (80)

def test_old_indicator_page_is_replaced_by_question_editor(admin, world, db):
    hum = q_by_key(db, "humeur")
    assert admin.get(f"/admin/questions/{hum.id}/indicator").status_code == 404
    assert post(admin, f"/admin/questions/{hum.id}/indicator", {"target": ""}).status_code == 404
    r = admin.get(f"/admin/questions/{hum.id}/edit")
    assert r.status_code == 200 and "Même indicateur que…" in r.text and "indicator-picker" in r.text


# --------------------------------------------------------------------------- Aperçu

def test_stage_preview(admin, world, db):
    s2 = world["s2"]
    r = admin.get(f"/admin/stages/{s2.id}/preview")
    assert r.status_code == 200 and f'src="/admin/stages/{s2.id}/preview/frame"' in r.text
    assert r.headers["x-frame-options"] == "DENY"
    r = admin.get(f"/admin/stages/{s2.id}/preview?view=mobile")
    assert r.context["view"] == "mobile" and 'width="390"' in r.text
    r = admin.get(f"/admin/stages/{s2.id}/preview/frame")
    assert r.status_code == 200 and r.headers["x-frame-options"] == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in r.headers["content-security-policy"]
    assert [q["id"] for q in r.context["questions"]] == ["humeur", "devoirs", "ambiance", "commentaire"]
    assert "Remplissez chaque semaine." in r.text and 'target="_self"' in r.text
    r = post(admin, f"/admin/stages/{s2.id}/preview/frame", {"devoirs": "yes"})
    assert r.status_code == 422 and r.context["errors"] == {"humeur": "required"}
    r = post(admin, f"/admin/stages/{s2.id}/preview/frame", {"humeur": "3", "anonymous": "1"})
    assert r.status_code == 200 and r.context["preview_valid"] is True and "Formulaire valide" in r.text
    db.expire_all()
    assert len(db.get(Stage, s2.id).respondents) == 2   # nothing else touched


def test_preview_with_new_field_types(admin, world, db):
    s2 = world["s2"]
    for qtype, extra in (("date", {}), ("time", {}), ("moment", {}), ("subject", {}),
                         ("checks", {"opt_id": [""], "opt_label_fr": ["Retard"], "opt_label_lt": [""],
                                     "opt_label_en": [""]})):
        assert post(admin, f"/admin/stages/{s2.id}/questions", {"type": qtype, "label_fr": f"Q {qtype}", **extra}
                    ).status_code == 303
    r = admin.get(f"/admin/stages/{s2.id}/preview/frame")
    assert r.status_code == 200
    for marker in ('type="date"', 'type="time"', 'type="checkbox"', "Récréation", "Mathématiques"):
        assert marker in r.text, marker


# --------------------------------------------------------------------------- round-2 URLs

def test_round2_questionnaire_urls_redirect(admin, world, db):
    legacy = C.legacy_stage(db)
    r = admin.get("/admin/questions")
    assert r.status_code == 303 and r.headers["location"] == f"/admin/stages/{legacy.id}"
    r = admin.get("/admin/questions/new?type=checks")
    assert r.headers["location"] == f"/admin/stages/{legacy.id}/questions/new?type=checks"
    assert admin.get("/admin/questions/new").headers["location"] == f"/admin/stages/{legacy.id}/questions/new"
    page = admin.get(f"/admin/stages/{legacy.id}")
    assert page.status_code == 200 and page.context["open_ended"] is True
    assert "sans date de fin" in page.text
