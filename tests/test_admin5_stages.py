"""Round 5 stage editor (screens 27, 81), question type picker + forms (52–57), "Même indicateur" (80),
Aperçu, delete, refused settings POSTs shown in the current editor, and the round-2 questionnaire URLs."""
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
    # r16 (owner decision 09.12, review 9): after answers only daily <-> once may change; this weekly one stays locked
    assert ctx["editable"] == {"start_date": False, "end_date": True, "periodicity": False,
                               "school_days_only": False, "delete": False, "move": False}
    assert len(ctx["questions"]) == 4
    resp_page = admin.get(f"/admin/stages/{s2.id}?section=respondents")
    resp = {r_["email"]: r_ for r_ in resp_page.context["respondents"]}
    assert set(resp) >= {SAM, JORDAN, KID} and MORGAN not in resp          # readers never listed
    assert resp[KID]["role"] == "student"
    assert "Répondants et fréquence" in resp_page.text
    assert 'name="periodicity" value="weekly" checked disabled' in resp_page.text
    schedule = admin.get(f"/admin/stages/{s2.id}?section=schedule")
    assert 'name="start_date" value="2026-12-14" disabled' in schedule.text
    assert 'name="end_date" value="2027-01-31"' in schedule.text
    assert 'name="school_breaks" disabled' in schedule.text
    messages = admin.get(f"/admin/stages/{s2.id}?section=messages")
    assert "Remplissez chaque semaine." in messages.text and "Remerciement de fin de questionnaire" in messages.text
    review = admin.get(f"/admin/stages/{s2.id}?section=review")
    assert f'action="/admin/stages/{s2.id}/delete"' not in review.text  # started: cannot be deleted
    assert "Ajouter une question" in r.text and "Aperçu" in r.text
    # Round 10: copying from other questionnaires moved to the "Reuse questions" page (tree of questionnaires)
    assert f'href="/admin/stages/{s2.id}/reuse"' in r.text
    reuse = admin.get(f"/admin/stages/{s2.id}/reuse")
    assert reuse.status_code == 200 and "Observation initiale" in reuse.text


def test_stage_editor_upcoming_and_draft(admin, world):
    s3, d1 = world["s3"], world["d1"]
    r = admin.get(f"/admin/stages/{s3.id}?section=review")
    assert r.context["editable"]["delete"] is True
    # Round 11: deletion always opens the confirmation page first.
    assert f'href="/admin/stages/{s3.id}/delete"' in r.text
    respondents = admin.get(f"/admin/stages/{s3.id}?section=respondents")
    assert 'name="periodicity" value="once" checked' in respondents.text and "Une fois" in respondents.text
    schedule = admin.get(f"/admin/stages/{s3.id}?section=schedule")
    assert 'name="late_days"' in schedule.text and 'value="2"' in schedule.text
    assert 'name="reminder_time" value="16:00"' in schedule.text
    r = admin.get(f"/admin/stages/{d1.id}")
    assert r.context["state"] == "upcoming" and r.context["editable"]["start_date"] is True
    schedule = admin.get(f"/admin/stages/{d1.id}?section=schedule")
    assert 'name="start_date"' in schedule.text and 'name="end_date"' in schedule.text


def test_update_stage_and_errors(admin, world, db):
    s3 = world["s3"]
    r = post(admin, f"/admin/stages/{s3.id}", stage_form(end_date="2027-01-20", respondents=[]))
    assert r.status_code == 422
    assert r.context["errors"] == {"end_date": "error.end_before_start", "respondents": "error.no_respondents"}
    # alert listing every error + field errors, in the current (Round-9/10) questionnaire editor
    for text in ("Certains champs doivent être corrigés.", "La fin doit être le 01.02.2027 ou après.",
                 "Choisissez au moins un répondant."):
        assert text in r.text, text
    r = post(admin, f"/admin/stages/{s3.id}", stage_form(name_fr="Bilan final", end_date="2027-02-14",
                                                         periodicity="once", respondents=[SAM, KID]))
    assert r.status_code == 303 and r.headers["location"] == f"/admin/projects/{s3.campaign_id}"
    db.expire_all()
    st = db.get(Stage, s3.id)
    assert st.name["fr"] == "Bilan final" and st.end_date == date(2027, 2, 14) and st.periodicity == "once"
    assert sorted(x.email for x in st.respondents) == [KID, SAM]
    assert post(admin, f"/admin/stages/{s3.id}", stage_form(respondents=[MORGAN])).context["errors"]["respondents"] \
        == "error.invalid"


def test_refused_stage_form_stays_in_the_current_editor_with_the_entered_values(admin, world, db):
    """A refused settings POST re-renders the Round-9/10 editor (not the old Round-5 page with its
    copy-questions form): the section of the first invalid field, every error, the typed values kept."""
    s3 = world["s3"]
    r = post(admin, f"/admin/stages/{s3.id}", stage_form(name_fr="Bilan typé", end_date="2027-01-20",
                                                         late_days="9", respondents=[SAM]))
    assert r.status_code == 422 and r.template.name == "q9/editor_section.html"
    assert r.context["section"] == "schedule"
    assert "copy-questions" not in r.text and 'id="stage-form"' not in r.text
    assert 'name="end_date" value="2027-01-20"' in r.text and 'name="late_days" min="0" max="366" value="9"' in r.text
    assert 'id="err-end_date"' in r.text and "La fin doit être le 01.02.2027 ou après." in r.text
    # missing respondents → the respondents section, the typed frequency kept
    r = post(admin, f"/admin/stages/{s3.id}", stage_form(periodicity="daily", respondents=[]))
    assert r.status_code == 422 and r.context["section"] == "respondents"
    assert 'name="periodicity" value="daily" checked' in r.text and 'id="err-respondents"' in r.text
    # a missing name → the messages section with the other typed texts kept
    r = post(admin, f"/admin/stages/{s3.id}", stage_form(name_fr="", instruction_fr="Texte saisi"))
    assert r.status_code == 422 and r.context["section"] == "messages"
    assert "Texte saisi</textarea>" in r.text and 'id="err-name_fr"' in r.text
    db.expire_all()
    assert db.get(Stage, s3.id).name["fr"] == "Bilan"                         # nothing saved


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
    # Round 9 has one visible Save action and no bulk submit controls, so Enter
    # cannot accidentally select all/none.
    html = admin.get(f"/admin/stages/{s3.id}?section=respondents").text
    form = html[html.index('id="respondents-form"'):]
    assert form.count('<button class="btn primary" type="submit">') == 1
    assert 'name="bulk"' not in form and 'class="visually-hidden"' not in form


def test_new_stage_default_start_follows_the_app_clock_not_the_server_date(admin, world, db, app):
    """A dateless project without questionnaires: the add form starts on the app clock's Vilnius day."""
    from datetime import datetime
    from app.db import Campaign, Student
    student = Student(name="Clock Learner", class_label="5e")
    db.add(student); db.flush()
    project = Campaign(name={"fr": "Sans dates"}, start_date=None, status="draft", final_thanks={},
                       student_id=student.id)
    db.add(project); db.commit()
    app.state.clock = lambda: datetime(2031, 3, 9, 23, 30)          # 01:30 on 10.03.2031 in Vilnius
    r = admin.get(f"/admin/projects/{project.id}/stages/new")
    assert r.status_code == 200 and r.context["start"] == date(2031, 3, 10)
    assert r.context["values"]["end_date"] == "2031-03-16"


def test_new_stage(admin, world, db):
    d = world["d"]
    r = admin.get(f"/admin/projects/{d.id}/stages/new")
    assert r.status_code == 200 and r.context["sd"] is None and r.context["start"] == date(2027, 6, 1)
    assert "Nouveau questionnaire" in r.text and "Enregistrez le questionnaire avant d’ajouter ses questions." in r.text
    r = post(admin, f"/admin/projects/{d.id}/stages", stage_form(end_date=""))
    assert r.status_code == 422 and r.context["errors"]["end_date"] == "error.required"
    r = post(admin, f"/admin/projects/{d.id}/stages", stage_form(end_date="2027-06-30", bulk="all"))
    assert r.status_code == 200 and len(d.stages) == 2
    r = post(admin, f"/admin/projects/{d.id}/stages", stage_form(end_date="2027-06-30"))
    assert r.status_code == 303
    st = db.scalar(select(Stage).where(Stage.campaign_id == d.id, Stage.position == 3))
    assert r.headers["location"] == f"/admin/stages/{st.id}" and st.end_date == date(2027, 6, 30)


def test_delete_stages_and_no_manual_ordering(admin, world, db):
    s2, s3, d, d1, d2 = world["s2"], world["s3"], world["d"], world["d1"], world["d2"]
    # Replaced Round-11 rule: dates no longer matter, but any answer blocks deletion at the route and core layers.
    r = post(admin, f"/admin/stages/{s2.id}/delete")
    assert r.status_code == 403
    assert db.get(Stage, s2.id) is not None
    # Round 7 removed manual stage ordering: the old move endpoint is gone
    assert post(admin, f"/admin/stages/{d1.id}/move", {"direction": "down"}).status_code == 404
    assert post(admin, f"/admin/stages/{s3.id}/delete").status_code == 303
    sid = s3.id
    db.expunge_all()
    assert db.scalar(select(Stage).where(Stage.id == sid)) is None
    assert post(admin, "/admin/stages/9999/delete").status_code == 404


# --------------------------------------------------------------------------- question types (52–57)

def test_type_picker_and_forms(admin, world, db):
    s2 = world["s2"]
    r = admin.get(f"/admin/stages/{s2.id}/questions/new")
    assert r.status_code == 200
    assert [t["k"] for t in r.context["types"]] == ["scale", "matrix", "change", "number", "duration",
                                                    "yesno", "choice", "checks", "text", "date", "time",
                                                    "moment", "subject"]
    assert "Ajouter une question" in r.text and "Choix multiple" in r.text
    assert f'href="/admin/stages/{s2.id}/questions/new?type=scale"' in r.text
    for qtype, marker in (("date", "Saisie rétroactive jusqu’à"),   # s2 is weekly: the stage setting applies
                          ("time", "Les répondants choisissent une heure"),
                          ("moment", "Récréation"), ("subject", "Mathématiques"),
                          ("checks", 'name="multiple_shown"'), ("scale", 'name="min"'),
                          ("choice", 'name="opt_id"'), ("text", 'name="text_size"'),
                          ("yesno", 'name="yes_label_fr"')):
        r = admin.get(f"/admin/stages/{s2.id}/questions/new?type={qtype}")
        assert r.status_code == 200 and r.context["qtype"] == qtype and marker in r.text, qtype
        assert f'action="/admin/stages/{s2.id}/questions"' in r.text
    r = admin.get(f"/admin/stages/{s2.id}/questions/new?type=moment")
    assert "Récréation" in r.text and "Les choix proviennent de la liste partagée" in r.text
    assert 'href="/admin/settings#moment-h"' in r.text


def test_create_new_type_questions(admin, world, db):
    s2 = world["s2"]
    path = f"/admin/stages/{s2.id}/questions"
    r = post(admin, path, {"type": "date", "label_fr": "Date d'observation", "required": "1", "max_days_back": "7"})
    assert r.status_code == 303 and r.headers["location"] == f"/admin/stages/{s2.id}#questions"
    q = q_by_key(db, "date_d_observation")
    # s2 is weekly (round 12): the questionnaire's "Fill in back up to" applies, the posted 7 is ignored
    assert q.type == "date" and q.stage_id == s2.id and q.max_days_back == 14 and q.required
    # at most one date per stage: picker shows it disabled; form + post refused
    r = admin.get(f"/admin/stages/{s2.id}/questions/new")
    assert next(t for t in r.context["types"] if t["k"] == "date")["disabled"] is True
    assert "Ce questionnaire comporte déjà une question de type date." in r.text
    r = admin.get(f"/admin/stages/{s2.id}/questions/new?type=date")
    assert r.status_code == 422 and r.context["error"] == "one_date"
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
    assert r.status_code == 422 and r.context["error"] == "invalid"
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
    assert r.status_code == 303 and r.headers["location"] == f"/admin/stages/{s2.id}#questions"
    assert q_by_key(db, "humeur").labels["fr"] == "Humeur"
    r = post(admin, f"/admin/questions/{hum.id}", {"label_fr": ""})
    assert r.status_code == 422 and r.context["question_id"] == hum.id
    dev = q_by_key(db, "devoirs")
    # Round 10 fixes (owner): the code decides a question's place — Move up / Move down are gone.
    assert post(admin, f"/admin/questions/{dev.id}/move", {"direction": "up"}).status_code in (404, 405)
    assert post(admin, f"/admin/questions/{dev.id}/visibility").status_code == 303
    assert q_by_key(db, "devoirs").hidden is True
    page = admin.get(f"/admin/stages/{s2.id}")
    rows = {row["key"]: row for row in page.context["questions"]}
    assert "Masquée" in page.text and "Afficher" in page.text and rows["devoirs"]["hidden"] is True
    for path in ("/admin/questions/9999/edit",):
        assert admin.get(path).status_code == 404
    assert post(admin, "/admin/questions/9999/move", {"direction": "up"}).status_code == 404


# --------------------------------------------------------------------------- "Même indicateur" (80)

def test_old_indicator_page_is_replaced_by_question_editor(admin, world, db):
    hum = q_by_key(db, "humeur")
    assert admin.get(f"/admin/questions/{hum.id}/indicator").status_code == 404
    assert post(admin, f"/admin/questions/{hum.id}/indicator", {"target": ""}).status_code == 404
    r = admin.get(f"/admin/questions/{hum.id}/edit")
    # Round 10: the "Même indicateur" picker became the "Questions liées" section + "Lier une question similaire".
    assert r.status_code == 200 and "Questions liées" in r.text and "Lier une question similaire" in r.text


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
    assert 'class="r9-savebar' in r.text and "Les réponses ne sont pas enregistrées" in r.text
    assert 'data-autosave="true"' not in r.text and 'class="entry-form"' not in r.text
    # A posted preview stores nothing and returns to the same place in the preview (round 11:
    # Continue / Previous part also move there, see test_r11_preview_autosave).
    frame = f"/admin/stages/{s2.id}/preview/frame"
    r = post(admin, frame, {"devoirs": "yes"})
    assert r.status_code == 303 and r.headers["location"].startswith(frame + "?role=")
    r = post(admin, frame, {"humeur": "3", "anonymous": "1"})
    assert r.status_code == 303 and r.headers["location"].startswith(frame + "?role=")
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
    html = r.text + admin.get(f"/admin/stages/{s2.id}/preview/frame?part=2").text
    # s2 is weekly (round 12): the period chooser replaces the date question (decision 6)
    assert 'type="date"' not in html and 'name="period_scope"' in html
    for marker in ('type="time"', 'type="checkbox"', "Récréation", "Mathématiques"):
        assert marker in html, marker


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
