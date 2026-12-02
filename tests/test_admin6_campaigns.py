"""Round 6 admin pages (R6.1–R6.5): campaign meta line, Annuler le projet (+ cancelled state), campaign form
holiday fields, Lecteurs card with parents, stage editor role groups, question "Qui répond", fill table and
timeline off cells, Dynamique role filter."""
from datetime import date

from sqlalchemy import select

from app import campaigns as C
from app import holidays as H
from app.db import Campaign, CampaignReader, HolidaySeries, Question
from tests.admin6_fixtures import KID, JORDAN, SAM, PAR, PAR2, MORGAN, clients6, post, w6, world  # noqa: F401


def reload(db, obj):
    db.expire_all()
    return db.get(type(obj), obj.id)


# --------------------------------------------------------------------------- campaign page meta (108, 121)

def test_campaign_meta_line_and_buttons(admin, w6):
    c = w6["c"]
    r = admin.get(f"/admin/campaigns/{c.id}")
    assert r.status_code == 200
    cv = r.context["cv"]
    assert cv["counts"]["parent"] == 1 and cv["cancellable"] and cv["editable"]
    assert "2 enseignants · 1 parent" in r.text
    assert "Vacances : Vacances Lituanie 2026–2027" in r.text and "Jours fériés : Lituanie" in r.text
    assert f'href="/admin/campaigns/{c.id}/cancel"' in r.text and "Annuler le projet" in r.text
    assert f'href="/admin/campaigns/{c.id}/edit"' in r.text
    # draft without series: "Sans vacances scolaires"; drafts are cancellable? no (only scheduled / running)
    r = admin.get(f"/admin/campaigns/{w6['d'].id}")
    assert "Sans vacances scolaires" in r.text and f"/admin/campaigns/{w6['d'].id}/cancel" not in r.text


def test_campaign_timeline_holiday_and_parent_rows(admin, w6):
    r = admin.get(f"/admin/campaigns/{w6['c'].id}")
    tl = r.context["tl"]
    assert any(h["kind"] == "vac" for h in tl["holidays"]) and any(h["kind"] == "absent" for h in tl["holidays"])
    assert any(row["kind"] == "parent" for row in tl["rows"])
    assert "Taylor Morgan · Parent" in r.text
    for label in ("Vacances / Férié (facultatif)", "Élève absent (facultatif)", "Vacances de Noël"):
        assert label in r.text
    assert 'id="r6-hatch"' in r.text and 'style="' not in r.text.split("<main")[1]


# --------------------------------------------------------------------------- cancel (110–112)

def test_cancel_page(admin, w6):
    c = w6["c"]
    r = admin.get(f"/admin/campaigns/{c.id}/cancel")
    assert r.status_code == 200
    assert "Annuler le projet « Suivi 2e trimestre » ?" in r.text
    assert "Les 3 répondants ne peuvent plus répondre" in r.text
    assert "Les 4 entrées déjà reçues sont conservées" in r.text
    assert "Le prochain prévu était" in r.text
    for f in ("message_fr", "message_lt", "message_en"):
        assert f'name="{f}"' in r.text
    assert 'name="ack" value="1"' in r.text and "J&#39;ai compris" in r.text
    # a draft cannot be cancelled: back to its page
    r = admin.get(f"/admin/campaigns/{w6['d'].id}/cancel")
    assert r.status_code == 303 and r.headers["location"] == f"/admin/campaigns/{w6['d'].id}"


def test_cancel_requires_ack(admin, w6, db):
    c = w6["c"]
    r = post(admin, f"/admin/campaigns/{c.id}/cancel", {"message_fr": "Le conseil a décidé."})
    assert r.status_code == 422 and r.context["errors"] == {"ack": "error.ack_required"}
    assert "Cochez la case pour confirmer." in r.text and "Le conseil a décidé." in r.text
    assert reload(db, c).status == "running"


def test_cancel_message_fr_required_and_too_long(admin, w6, db):
    c = w6["c"]
    r = post(admin, f"/admin/campaigns/{c.id}/cancel", {"ack": "1", "message_lt": "Tik LT"})
    assert r.status_code == 422 and r.context["errors"] == {"message_fr": "error.required"}
    assert 'aria-invalid="true"' in r.text and "Tik LT" in r.text
    r = post(admin, f"/admin/campaigns/{c.id}/cancel", {"ack": "1", "message_fr": "x" * 20000})
    assert r.status_code == 422 and r.context["errors"] == {"message_fr": "error.too_long"}
    assert reload(db, c).status == "running"


def test_cancel_success_and_cancelled_state(admin, w6, db):
    c = w6["c"]
    r = post(admin, f"/admin/campaigns/{c.id}/cancel", {"ack": "1", "message_fr": "Merci, on arrête.",
                                                        "message_lt": "Ačiū."})
    assert r.status_code == 303 and r.headers["location"] == f"/admin/campaigns/{c.id}"
    c = reload(db, c)
    assert c.status == "cancelled" and c.cancelled_at is not None
    assert c.cancel_message["fr"] == "Merci, on arrête." and c.cancel_message["lt"] == "Ačiū."
    r = admin.get(f"/admin/campaigns/{c.id}")
    assert r.status_code == 200
    assert "Annulé" in r.text and "Projet annulé le 14.01.2027." in r.text
    assert f'href="/admin/campaigns/{c.id}/edit"' not in r.text
    assert f'href="/admin/campaigns/{c.id}/cancel"' not in r.text
    assert "Ajouter un questionnaire" not in r.text and r.context["tl"]["cancel"] is not None
    # tabs and data stay
    assert admin.get(f"/admin/campaigns/{c.id}/fill").status_code == 200
    assert admin.get(f"/admin/campaigns/{c.id}/charts").status_code == 200
    # list: "Annulée", sorted last, no fill rate
    r = admin.get("/admin/campaigns")
    row = r.context["camps"][-1]
    assert row["name"] == "Suivi 2e trimestre" and row["rate_txt"] == "—" and row["pct"] is None
    # a second cancel is refused; the page goes back to the campaign
    assert post(admin, f"/admin/campaigns/{c.id}/cancel", {"ack": "1"}).status_code == 403
    assert admin.get(f"/admin/campaigns/{c.id}/cancel").status_code == 303


def test_cancel_not_cancellable_draft_and_finished(admin, w6, db):
    d = w6["d"]
    assert post(admin, f"/admin/campaigns/{d.id}/cancel", {"ack": "1"}).status_code == 403
    d.status = "finished"
    db.commit()
    assert post(admin, f"/admin/campaigns/{d.id}/cancel", {"ack": "1"}).status_code == 403
    assert reload(db, d).status == "finished"


def test_cancel_scheduled_campaign(admin, w6, db):
    d = w6["d"]
    d.status = "scheduled"
    db.commit()
    r = admin.get(f"/admin/campaigns/{d.id}")
    assert f'href="/admin/campaigns/{d.id}/cancel"' in r.text
    assert post(admin, f"/admin/campaigns/{d.id}/cancel", {"ack": "1"}).status_code == 303
    assert reload(db, d).status == "cancelled"


def test_cancel_csrf_and_unknown(admin, w6, db):
    c = w6["c"]
    assert post(admin, f"/admin/campaigns/{c.id}/cancel", {"ack": "1"}, token=None).status_code == 403
    assert post(admin, f"/admin/campaigns/{c.id}/cancel", {"ack": "1"}, token="bad").status_code == 403
    assert reload(db, c).status == "running"
    assert admin.get("/admin/campaigns/9999/cancel").status_code == 404
    assert post(admin, "/admin/campaigns/9999/cancel", {"ack": "1"}).status_code == 404


def test_cancelled_campaign_is_read_only(admin, w6, db):
    c, s2 = w6["c"], w6["s2"]
    q = w6["q"]["humeur"]
    assert post(admin, f"/admin/campaigns/{c.id}/cancel", {"ack": "1"}).status_code == 303
    blocked_get = [f"/admin/campaigns/{c.id}/edit", f"/admin/campaigns/{c.id}/stages/new",
                   f"/admin/stages/{s2.id}/questions/new?type=scale", f"/admin/questions/{q.id}/edit"]
    for p in blocked_get:
        assert admin.get(p).status_code == 403, p
    blocked_post = {
        f"/admin/campaigns/{c.id}": {"name_fr": "X", "start_date": "2026-11-23"},
        f"/admin/campaigns/{c.id}/stages": {"name_fr": "X"},
        f"/admin/campaigns/{c.id}/final-thanks": {"final_fr": "Merci"},
        f"/admin/stages/{s2.id}": {"name_fr": "X", "end_date": "2027-01-31"},
        f"/admin/stages/{s2.id}/move": {"direction": "up"},
        f"/admin/stages/{s2.id}/delete": {},
        f"/admin/stages/{s2.id}/copy-questions": {"from_stage": str(w6["s1"].id)},
        f"/admin/stages/{s2.id}/questions": {"type": "scale", "key": "x", "label_fr": "X"},
        f"/admin/questions/{q.id}": {"label_fr": "X"},
        f"/admin/questions/{q.id}/move": {"direction": "down"},
        f"/admin/questions/{q.id}/visibility": {},
    }
    for p, data in blocked_post.items():
        assert post(admin, p, data).status_code == 403, p
    assert post(admin, f"/admin/questions/{q.id}/indicator", {"target": ""}).status_code == 404
    c = reload(db, c)
    assert c.name["fr"] == "Suivi 2e trimestre" and len(c.stages) == 3
    # stage page: read-only notice, no actions
    r = admin.get(f"/admin/stages/{s2.id}")
    assert r.status_code == 200 and "Le projet est annulé : ce questionnaire ne peut plus être modifié." in r.text
    assert "Ajouter une question" not in r.text and f"/admin/questions/{q.id}/edit" not in r.text
    assert f'action="/admin/questions/{q.id}/move"' not in r.text and 'type="submit" form="stage-form"' not in r.text


def test_cancel_admin_only(clients6, w6, db):
    c = w6["c"]
    for name, cl in clients6.items():
        r = cl.get(f"/admin/campaigns/{c.id}/cancel")
        if name == "anon":
            assert r.status_code in (302, 303) and "/admin" not in r.headers["location"], name
        else:
            assert r.status_code == 403, name
            assert post(cl, f"/admin/campaigns/{c.id}/cancel", {"ack": "1"}).status_code == 403, name
    assert reload(db, c).status == "running"


# --------------------------------------------------------------------------- campaign form (118–120)

def test_campaign_form_holiday_fields(admin, w6, db):
    r = admin.get("/admin/campaigns/new")
    assert r.status_code == 200
    assert 'name="holiday_series"' in r.text and 'name="public_holidays" value="lt"' in r.text
    assert "Vacances France 2026–2027" in r.text and "Vacances Lituanie 2026–2027" in r.text
    assert r.context["values"]["public_holidays"] == "lt"
    ser2 = w6["ser2"]
    r = post(admin, "/admin/campaigns", {"name_fr": "Suivi FR", "start_date": "2027-03-01",
                                         "public_holidays": "fr", "holiday_series": str(ser2.id)})
    assert r.status_code == 303
    c = db.scalar(select(Campaign).where(Campaign.name["fr"].as_string() == "Suivi FR"))
    assert c.public_holidays == "fr" and c.holiday_series_id == ser2.id
    # invalid values
    r = post(admin, "/admin/campaigns", {"name_fr": "Y", "start_date": "2027-03-01", "public_holidays": "de",
                                         "holiday_series": "999"})
    assert r.status_code == 422
    assert r.context["errors"] == {"public_holidays": "error.invalid", "holiday_series": "error.invalid"}
    # edit keeps / changes them; "" = no series
    r = admin.get(f"/admin/campaigns/{w6['c'].id}/edit")
    assert r.context["values"]["holiday_series"] == str(w6["ser"].id)
    r = post(admin, f"/admin/campaigns/{w6['c'].id}", {"name_fr": "Suivi 2e trimestre", "start_date": "2026-11-23",
                                                       "public_holidays": "fr", "holiday_series": ""})
    assert r.status_code == 303
    c = reload(db, w6["c"])
    assert c.public_holidays == "fr" and c.holiday_series_id is None


def test_campaign_form_without_series_is_disabled(admin, world, db):
    assert db.scalar(select(HolidaySeries)) is None
    r = admin.get("/admin/campaigns/new")
    assert r.status_code == 200
    assert 'name="holiday_series" disabled' in r.text and "Créez d&#39;abord une série dans" in r.text
    assert 'href="/admin/settings#vacances"' in r.text


# --------------------------------------------------------------------------- Lecteurs card (92–94)

def test_readers_card_is_replaced_by_members(admin, w6):
    c = w6["c"]
    r = admin.get(f"/admin/campaigns/{c.id}")
    assert "reader_choices" not in r.context and 'id="lecteurs"' not in r.text


# --------------------------------------------------------------------------- stage editor (128–130)

def test_stage_respondents_grouped_by_role(admin, w6):
    s2 = w6["s2"]
    r = admin.get(f"/admin/stages/{s2.id}")
    assert r.status_code == 200
    t = r.text
    assert "Enseignants" in t and "Élève" in t and "Parents" in t
    assert t.index("Enseignants") < t.index("Parents")
    import re
    heads = re.findall(r'<h3 class="resp-group">([^<]+) <span class="muted small">(\d+ / \d+)</span>', t)
    assert ("Enseignants", "2 / 2") in [(a.strip(), b) for a, b in heads]
    assert ("Parents", "1 / 2") in [(a.strip(), b) for a, b in heads]
    # role chips per question
    rows = {q["key"]: q for q in r.context["questions"]}
    assert rows["humeur"]["roles"] == ["teacher", "parent"]
    assert rows["commentaire"]["roles"] == ["parent"]
    assert 'class="r6-qr"' in t


def test_stage_update_with_parent_respondent(admin, w6, db):
    s2 = w6["s2"]
    r = admin.get(f"/admin/stages/{s2.id}")
    values = dict(r.context["values"])
    data = {k: v for k, v in values.items() if isinstance(v, str)}
    data["respondents"] = [SAM, PAR]
    data["csrf_token"] = __import__("tests.conftest", fromlist=["csrf"]).csrf(admin)
    r = admin.post(f"/admin/stages/{s2.id}", data=data)
    assert r.status_code == 303, r.context and r.context.get("errors")
    s2 = reload(db, s2)
    assert {x.email for x in s2.respondents} == {SAM, PAR}


def test_question_form_who_answers(admin, w6, db):
    s2 = w6["s2"]
    q = w6["q"]["humeur"]
    r = admin.get(f"/admin/questions/{q.id}/edit")
    assert r.status_code == 200 and "Qui répond" in r.text and 'name="roles_shown"' in r.text
    assert 'name="roles" value="teacher" checked' in r.text and 'name="roles" value="parent" checked' in r.text
    assert 'name="roles" value="student">' in r.text
    assert "aucun répondant de ce rôle dans ce questionnaire" in r.text  # no student in this questionnaire
    # no role → error.no_roles
    r = post(admin, f"/admin/questions/{q.id}", {"label_fr": "Humeur", "required": "1", "roles_shown": "1"})
    assert r.status_code == 422 and r.context["errors"]["roles"] == "error.no_roles"
    assert "Cochez au moins un rôle." in r.text
    r = admin.post(f"/admin/questions/{q.id}", data={
        "label_fr": "Humeur", "required": "1", "roles_shown": "1", "roles": ["parent"],
        "csrf_token": __import__("tests.conftest", fromlist=["csrf"]).csrf(admin)})
    assert r.status_code == 303
    assert reload(db, q).roles == ["parent"]
    # new question: default = roles of the stage respondents
    r = admin.get(f"/admin/stages/{s2.id}/questions/new?type=scale")
    assert r.status_code == 200
    assert 'name="roles" value="teacher" checked' in r.text and 'name="roles" value="parent" checked' in r.text


# --------------------------------------------------------------------------- fill table (123–125)

def test_fill_table_off_cells_and_parent_rows(admin, w6):
    c, s2 = w6["c"], w6["s2"]
    r = admin.get(f"/admin/campaigns/{c.id}/fill?stage={s2.id}")
    assert r.status_code == 200
    g = r.context["ft"]
    states = {cell["state"] for row in g["rows"] for cell in row["cells"]}
    assert "vac" in states and "absent" in states
    assert any(row.get("kind") == "parent" for row in g["rows"])
    assert "Répondant" in r.text and "Taylor Morgan · Parent" in r.text
    for label in ("Vacances", "Absent", "facult.", "Vacances / Férié", "Élève absent",
                  "Vacances, férié, absence : facultatif"):
        assert label in r.text, label


def test_fill_daily_stage_public_holidays(admin, w6, db):
    k = w6["k"]
    k.holiday_series_id = w6["ser"].id
    k.public_holidays = "lt"
    db.commit()
    r = admin.get(f"/admin/campaigns/{k.id}/fill")
    assert r.status_code == 200
    states = {cell["state"] for row in r.context["ft"]["rows"] for cell in row["cells"]}
    assert "ferie" in states or "vac" in states
    assert "Férié" in r.text or "Vacances" in r.text


# --------------------------------------------------------------------------- Dynamique (100–105)

def test_charts_role_filter(admin, w6):
    c = w6["c"]
    r = admin.get(f"/admin/campaigns/{c.id}/charts")
    assert r.status_code == 200
    assert set(r.context["roles"]) == {"teacher", "parent", "student"}
    for role in ("teacher", "parent", "student"):
        assert f'name="roles" value="{role}"' in r.text
    assert "Appliquer" in r.text
    hum = next(ch for ch in r.context["charts"] if ch["title"] == "humeur")
    assert hum["c"].get("s3")                                         # parents series
    r = admin.get(f"/admin/campaigns/{c.id}/charts?roles=teacher")
    assert r.context["roles"] == {"teacher"}
    hum = next(ch for ch in r.context["charts"] if ch["title"] == "humeur")
    assert not hum["c"].get("s3")
    assert 'name="roles" value="parent">' in r.text or 'value="parent" >' in r.text or \
        'value="parent" checked' not in r.text
    # invalid values → defaults, never a 500
    for qs in ("roles=boss", "roles=", "roles=teacher&roles=teacher&roles=x", "roles=" + "a" * 500):
        r = admin.get(f"/admin/campaigns/{c.id}/charts?{qs}")
        assert r.status_code == 200, qs


def test_charts_holiday_bands(admin, w6):
    r = admin.get(f"/admin/campaigns/{w6['c'].id}/charts")
    assert any(ch["c"].get("holidays") for ch in r.context["charts"])
    assert "périodes facultatives" in r.text


# --------------------------------------------------------------------------- LT / EN

def test_cancel_and_campaign_pages_lt_en(admin, w6):
    c = w6["c"]
    for lang in ("lt", "en"):
        admin.get(f"/lang/{lang}")
        for p in (f"/admin/campaigns/{c.id}", f"/admin/campaigns/{c.id}/cancel", f"/admin/campaigns/{c.id}/fill",
                  f"/admin/campaigns/{c.id}/charts", f"/admin/stages/{w6['s2'].id}", "/admin/campaigns/new",
                  "/admin/settings", "/admin/absences", "/admin/teachers"):
            r = admin.get(p)
            assert r.status_code == 200, (lang, p)
            assert "c6a." not in r.text and "c5a." not in r.text, (lang, p)
