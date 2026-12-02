"""Round 5 admin pages (R5.6): Projets list, Nouvelle / Modifier projet, campaign page (timeline, stages,
final thanks, Lecteurs), Planifier, Remplissage, Dynamique."""
from datetime import date

from sqlalchemy import select

from app import campaigns as C
from app.db import Campaign
from tests.admin5_fixtures import JAMIE, KID, SAM, MORGAN, post, role_clients, world  # noqa: F401


def reload(db, obj):
    db.expire_all()
    return db.get(type(obj), obj.id)


# --------------------------------------------------------------------------- list (screens 23–24)

def test_campaigns_list(admin, world):
    r = admin.get("/admin/campaigns")
    assert r.status_code == 200
    names = [c["name"] for c in r.context["camps"]]
    assert {"Suivi 2e trimestre", "Suivi 3e trimestre", "Auto-évaluation", "Journal de suivi"} <= set(names)
    suivi = next(c for c in r.context["camps"] if c["name"] == "Suivi 2e trimestre")
    assert suivi["current_title"] == "2. Suivi hebdomadaire"
    assert suivi["cur_sub"] == "Chaque semaine · fin le 31.01.2027"
    assert suivi["sub"] == "Enseignants : 2 · Parents : 0 · Élèves : 0 · Lecteurs : 1"
    assert suivi["rate_txt"].endswith("réponses") and suivi["pct"] is not None
    legacy = next(c for c in r.context["camps"] if c["is_legacy"])
    assert legacy["rate_txt"].startswith("Libre · ") and legacy["pct"] is None
    assert legacy["campaign"].name["fr"] == "Journal de suivi"
    auto = next(c for c in r.context["camps"] if c["name"] == "Auto-évaluation")
    assert auto["sub"] == "Enseignants : 0 · Parents : 0 · Élèves : 1 · Lecteurs : 0"
    # badges + Planifier only on the draft row; progress width via a class (CSP: no inline style)
    for label in ("En cours", "Brouillon", "Nouveau projet", "Remplissage", "Questionnaire en cours"):
        assert label in r.text
    assert r.text.count('action="/admin/campaigns/') == 1 and f'/admin/campaigns/{world["d"].id}/schedule' in r.text
    assert 'style="' not in r.text.split("<main")[1]
    assert 'class="pw-' in r.text


# --------------------------------------------------------------------------- new / edit (screen 79)

def test_new_campaign_form_and_create(admin, world, db):
    r = admin.get("/admin/campaigns/new")
    assert r.status_code == 200 and "Créer le projet" in r.text and "Ensuite" in r.text
    r = post(admin, "/admin/campaigns", {"name_fr": "", "name_lt": "X", "start_date": "2026-01-01"})
    assert r.status_code == 422
    assert r.context["errors"] == {"name_fr": "error.required", "start_date": "error.past"}
    assert r.context["values"]["name_lt"] == "X"
    r = post(admin, "/admin/campaigns", {"name_fr": "Suivi 4e", "name_lt": "", "name_en": "Fourth",
                                         "start_date": "2027-03-01"})
    assert r.status_code == 303
    c = db.scalar(select(Campaign).where(Campaign.name["fr"].as_string() == "Suivi 4e"))
    assert r.headers["location"] == f"/admin/campaigns/{c.id}"
    assert c.status == "draft" and c.start_date == date(2027, 3, 1) and c.name["en"] == "Fourth"


def test_edit_campaign(admin, world, db):
    d, c = world["d"], world["c"]
    r = admin.get(f"/admin/campaigns/{d.id}/edit")
    assert r.status_code == 200 and r.context["values"]["start_date"] == "2027-04-06"
    assert 'name="start_date" value="2027-04-06"' in r.text
    r = post(admin, f"/admin/campaigns/{d.id}", {"name_fr": "Suivi T3", "start_date": "2027-05-15"})
    assert r.status_code == 422 and r.context["errors"]["start_date"] == "error.after_first_end"
    r = post(admin, f"/admin/campaigns/{d.id}", {"name_fr": "Suivi T3", "start_date": "2027-04-01"})
    assert r.status_code == 303 and r.headers["location"] == f"/admin/campaigns/{d.id}"
    d = reload(db, d)
    assert d.name["fr"] == "Suivi T3" and d.start_date == date(2027, 4, 1)
    # started campaign: the start date is shown read-only and kept
    r = admin.get(f"/admin/campaigns/{c.id}/edit")
    assert r.context["started"] is True and "ne peut plus être modifiée" in r.text
    assert post(admin, f"/admin/campaigns/{c.id}", {"name_fr": "Suivi T2", "start_date": "2027-02-01"}
                ).status_code == 303
    c = reload(db, c)
    assert c.name["fr"] == "Suivi T2" and c.start_date == date(2026, 11, 23)


def test_unknown_campaign_404(admin, world):
    for path in ("/admin/campaigns/9999", "/admin/campaigns/9999/fill", "/admin/campaigns/9999/charts",
                 "/admin/campaigns/9999/edit", "/admin/campaigns/0", "/admin/campaigns/9999/stages/new"):
        assert admin.get(path).status_code == 404, path
    assert post(admin, "/admin/campaigns/9999/schedule").status_code == 404


# --------------------------------------------------------------------------- campaign page (25–26)

def test_campaign_overview(admin, world):
    c = world["c"]
    r = admin.get(f"/admin/campaigns/{c.id}")
    assert r.status_code == 200
    ctx = r.context
    assert ctx["view"] == "overview" and ctx["cv"]["current"] == "2. Suivi hebdomadaire"
    assert ctx["cv"]["dates"] == "23.11.2026 → 07.02.2027"
    rows = ctx["stages"]
    assert [s["state"] for s in rows] == ["done", "current", "upcoming"]
    assert rows[1]["length"] == "7 semaines" and rows[0]["length"] == "21 jours"
    assert rows[1]["rule"] == "Rappel le vendredi à 16:00" and rows[1]["school"] is True
    assert rows[0]["rule"] == "Rappel 2 jours avant la fin, 16:00"
    assert [s["nq"] for s in rows] == ["1 question", "4 questions", "1 question"]
    assert ctx["tl"]["today_label"] == "Aujourd'hui · 14.01"
    assert "readers" not in ctx and "reader_choices" not in ctx
    for text in ("Calendrier", "Questionnaires", "Remerciements finaux",
                 "Ajouter un questionnaire", "Vue d&#39;ensemble", "Modifier le projet",
                 'class="tl-today"', "Triés par date de début"):
        assert text in r.text, text
    assert "Planifier" not in r.text      # running campaign
    # move buttons: only upcoming neighbours (assumption 11)
    assert all(not s["can_up"] and not s["can_down"] for s in rows)


def test_campaign_without_stages(admin, world, db):
    c = C.create_campaign(db, {"name": {"fr": "Vide", "lt": "", "en": ""}, "start_date": date(2027, 3, 1)})
    db.commit()
    r = admin.get(f"/admin/campaigns/{c.id}")
    assert r.status_code == 200 and r.context["tl"] is None and "Aucun questionnaire" in r.text
    assert admin.get(f"/admin/campaigns/{c.id}/fill").status_code == 200
    r = admin.get(f"/admin/campaigns/{c.id}/charts")
    assert r.status_code == 200 and r.context["charts"] == []


def test_schedule_problems_then_success(admin, world, db):
    d = world["d"]
    d.final_thanks = {}
    db.commit()
    r = post(admin, f"/admin/campaigns/{d.id}/schedule")
    assert r.status_code == 422
    assert r.context["problems"] == ["Rédigez les remerciements finaux (français)."]
    assert reload(db, d).status == "draft"
    assert post(admin, f"/admin/campaigns/{d.id}/final-thanks", {"final_fr": "Merci !", "final_lt": "Ačiū"}
                ).status_code == 303
    r = post(admin, f"/admin/campaigns/{d.id}/schedule")
    assert r.status_code == 303 and r.headers["location"] == f"/admin/campaigns/{d.id}"
    assert reload(db, d).status == "scheduled"
    r = post(admin, f"/admin/campaigns/{d.id}/schedule")     # no longer a draft
    assert r.status_code == 422 and r.context["problems"] == ["Le projet n'est plus un brouillon."]


def test_final_thanks(admin, world, db):
    c = world["c"]
    r = post(admin, f"/admin/campaigns/{c.id}/final-thanks", {"final_fr": "", "final_lt": "Ačiū", "final_en": ""})
    assert r.status_code == 422 and r.context["final_errors"] == {"final_fr": "error.required"}
    assert r.context["final_values"]["final_lt"] == "Ačiū" and "Ačiū" in r.text
    r = post(admin, f"/admin/campaigns/{c.id}/final-thanks", {"final_fr": "Merci beaucoup", "final_lt": "",
                                                               "final_en": "Thanks"})
    assert r.status_code == 303
    assert reload(db, c).final_thanks == {"fr": "Merci beaucoup", "lt": "", "en": "Thanks"}


def test_readers_are_managed_only_from_members(admin, world):
    c = world["c"]
    assert post(admin, f"/admin/campaigns/{c.id}/readers", {"email": JAMIE}).status_code == 404
    overview = admin.get(f"/admin/campaigns/{c.id}")
    assert 'id="lecteurs"' not in overview.text


# --------------------------------------------------------------------------- Remplissage (28–29)

def test_fill_grid_page(admin, world):
    c, s1, s2 = world["c"], world["s1"], world["s2"]
    r = admin.get(f"/admin/campaigns/{c.id}/fill")
    assert r.status_code == 200 and r.context["view"] == "fill"
    ft = r.context["ft"]
    assert ft["stage"].id == s2.id                      # current stage by default
    assert [p["key"] for p in ft["periods"]][:2] == ["2026-W51", "2026-W52"]
    rows = {row["email"]: row for row in ft["rows"]}
    assert rows[SAM]["done"] == 1
    for text in ("S51", "S2 · en cours", "Non rempli", "À remplir", "À venir", "Par période", "Total"):
        assert text in r.text, text
    assert "Sam Lee" in r.text and "Jordan Kim" in r.text      # admin sees real names
    r = admin.get(f"/admin/campaigns/{c.id}/fill?stage={s1.id}")
    assert r.context["ft"]["stage"].id == s1.id and "Une fois" in r.text
    assert admin.get(f"/admin/campaigns/{c.id}/fill?stage=abc").context["ft"]["stage"].id == s2.id
    # a stage of ANOTHER campaign falls back to this campaign's stage
    assert admin.get(f"/admin/campaigns/{c.id}/fill?stage={world['ks'].id}").context["ft"]["stage"].id == s2.id


def test_fill_free_stage(admin, world, db):
    legacy = C.legacy_stage(db)
    r = admin.get(f"/admin/campaigns/{legacy.campaign_id}/fill")
    assert r.status_code == 200 and r.context["ft"]["free"] is True
    assert "Questionnaire libre : nombre d&#39;entrées par semaine" in r.text


# --------------------------------------------------------------------------- Dynamique (31–33, 66–70)

def test_charts_page(admin, world):
    c, s2 = world["c"], world["s2"]
    r = admin.get(f"/admin/campaigns/{c.id}/charts")
    assert r.status_code == 200 and r.context["view"] == "charts"
    titles = [ch["title"] for ch in r.context["charts"]]
    assert "devoirs" in titles and "ambiance" in titles and "commentaire" not in titles   # free text: no chart
    assert r.context["gran"] == "week" and r.context["who"] is None
    assert "Afficher les données" in r.text and "<svg" in r.text and "Tous les enseignants" in r.text
    assert r.context["note"].startswith("Un questionnaire « une fois »")
    # stage filter + one teacher (band hidden, note)
    sam_id = next(w["user_id"] for w in r.context["filt"]["who"] if w["label"] == "Sam Lee")
    r = admin.get(f"/admin/campaigns/{c.id}/charts?stage={s2.id}&who={sam_id}")
    assert r.context["stage_ids"] == {s2.id} and r.context["who"] == sam_id
    assert r.context["note"] == "Un seul enseignant : chaque point est sa réponse, sans fourchette min–max."
    # bogus values are ignored
    r = admin.get(f"/admin/campaigns/{c.id}/charts?stage=999&who=999&gran=year")
    assert r.context["who"] is None and r.context["gran"] == "week" and len(r.context["stage_ids"]) == 3
    r = admin.get(f"/admin/campaigns/{c.id}/charts?gran=day")
    assert r.context["gran"] == "day" and "Granularité Jour" in r.context["note"]


def test_charts_invalid_params_fall_back_to_defaults(admin, world):
    c = world["c"]
    for qs in ("stage=abc&stage=-1&stage=99999999999999999999", "who=abc", "who=99999999999999999999999",
               "gran=hour", "from=2027-13-40&to=yesterday", "from=1900-01-01&to=2300-01-01",
               "from=2027-01-31&to=2026-12-01", "who=&gran=&from=&to=&stage=", "campaign=abc",
               f"stage={world['ks'].id}"):
        r = admin.get(f"/admin/campaigns/{c.id}/charts?{qs}")
        assert r.status_code == 200, qs
        assert r.context["stage_ids"] == {s.id for s in c.stages} and r.context["who"] is None, qs
        assert r.context["gran"] == "week", qs
    r = admin.get(f"/admin/campaigns/{c.id}/charts?from=1900-01-01")
    assert r.context["d_from"] is None


def test_charts_free_stage_range_clamped(admin, world, db):
    legacy = C.legacy_stage(db)
    start = C.stage_dates(legacy).start
    r = admin.get(f"/admin/campaigns/{legacy.campaign_id}/charts?from=2000-01-01&to=2099-12-31")
    assert r.status_code == 200 and r.context["d_from"] == start and r.context["d_to"] == date(2027, 1, 14)
    r = admin.get(f"/admin/campaigns/{legacy.campaign_id}/charts?from=2027-01-10&to=2027-01-04")   # reversed
    assert (r.context["d_from"], r.context["d_to"]) == (date(2027, 1, 4), date(2027, 1, 10))


def test_charts_campaign_switch_redirects(admin, world):
    c, k = world["c"], world["k"]
    r = admin.get(f"/admin/campaigns/{c.id}/charts?campaign={k.id}&gran=day&stage=5")
    assert r.status_code == 303 and r.headers["location"] == f"/admin/campaigns/{k.id}/charts?gran=day"
    assert admin.get(f"/admin/campaigns/{c.id}/charts?campaign=9999").status_code == 404
    r = admin.get(f"/admin/campaigns/{k.id}/charts")
    assert r.context["cv"]["student_only"] is True and "Répondant" in r.text and "(élève)" in r.text


def test_charts_free_stage_period(admin, world, db):
    legacy = C.legacy_stage(db)
    r = admin.get(f"/admin/campaigns/{legacy.campaign_id}/charts")
    assert r.status_code == 200 and r.context["free_only"] is True
    assert r.context["d_to"] == date(2027, 1, 14)
    assert 'name="from"' in r.text and 'name="stage"' not in r.text
    assert r.context["note"].startswith("Questionnaire libre")
    r = admin.get(f"/admin/campaigns/{legacy.campaign_id}/charts?from=2027-01-04&to=2027-01-10")
    assert r.context["d_from"] == date(2027, 1, 4) and r.context["d_to"] == date(2027, 1, 10)


def test_self_assessment_series_note(admin, world, db):
    """A scale question linked to the student's campaign gets the "Auto-évaluation" series and note."""
    from app.db import Question
    hum = db.scalar(select(Question).where(Question.key == "humeur"))
    feel = db.scalar(select(Question).where(Question.key == "feel"))
    assert C.link_indicator(db, hum, feel) is None
    db.commit()
    r = admin.get(f"/admin/campaigns/{world['c'].id}/charts")
    assert r.context["note"].startswith("La série « Auto-évaluation »")
    assert "viz-line2" in r.text
