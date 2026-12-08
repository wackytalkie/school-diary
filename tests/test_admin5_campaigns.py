"""Round 5 admin pages (R5.6): Projets list, Nouvelle / Modifier projet, campaign page (timeline, stages,
final thanks, Lecteurs), Planifier, Remplissage, Dynamique."""
from datetime import date, datetime

from sqlalchemy import select

from app import campaigns as C, core9
from tests.helpers5 import entry
from app.db import Campaign
from tests.admin5_fixtures import JAMIE, KID, SAM, MORGAN, post, role_clients, world  # noqa: F401
from tests.helpers5 import link_questions


def reload(db, obj):
    db.expire_all()
    return db.get(type(obj), obj.id)


# --------------------------------------------------------------------------- list (screens 23–24)

def test_campaigns_list(admin, world):
    r = admin.get("/admin/projects")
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
    # Round-9 cards keep status and progress visible; launch moved to the
    # draft Project's Review and launch step.
    for label in ("En cours", "Brouillon", "Créer un projet", "Continuer la configuration", "Ouvrir le projet"):
        assert label in r.text
    assert "/schedule" not in r.text
    draft = admin.get(f'/admin/projects/{world["d"].id}')
    assert "Vérifier et lancer" in draft.text and "Lancer le projet" in draft.text
    # Round 13 inserts a read-only confirmation before the mutating POST.
    launch = f'href="/admin/projects/{world["d"].id}/schedule"'
    assert draft.text.count(launch) == 1
    confirmation = admin.get(f'/admin/projects/{world["d"].id}/schedule')
    assert confirmation.status_code == 200
    assert f'action="/admin/projects/{world["d"].id}/schedule"' in confirmation.text
    assert 'name="csrf_token"' in confirmation.text
    assert 'style="' not in r.text.split("<main")[1]
    assert 'class="a9-progress-' in r.text


# --------------------------------------------------------------------------- new / edit (screen 79)

def test_new_campaign_form_and_create(admin, world, db):
    r = admin.get("/admin/projects/new")
    assert r.status_code == 200 and "Créer le projet" in r.text
    assert "Commencez par l’essentiel" in r.text and "Quand ce projet se déroule-t-il" in r.text
    r = post(admin, "/admin/projects", {"name_fr": "", "name_lt": "X", "start_date": "2026-01-01"})
    assert r.status_code == 422
    assert r.context["errors"] == {"name_fr": "error.required", "start_date": "error.past"}
    assert r.context["values"]["name_lt"] == "X"
    r = post(admin, "/admin/projects", {"name_fr": "Suivi 4e", "name_lt": "", "name_en": "Fourth",
                                         "start_date": "2027-03-01"})
    assert r.status_code == 303
    c = db.scalar(select(Campaign).where(Campaign.name["fr"].as_string() == "Suivi 4e"))
    assert r.headers["location"] == f"/admin/projects/{c.id}"
    assert c.status == "draft" and c.start_date == date(2027, 3, 1) and c.name["en"] == "Fourth"


def test_edit_campaign(admin, world, db):
    d, c = world["d"], world["c"]
    r = admin.get(f"/admin/projects/{d.id}/edit")
    assert r.status_code == 200 and r.context["values"]["start_date"] == "2027-04-06"
    assert 'name="start_date" value="2027-04-06"' in r.text
    r = post(admin, f"/admin/projects/{d.id}", {"name_fr": "Suivi T3", "start_date": "2027-05-15"})
    assert r.status_code == 422 and r.context["errors"]["start_date"] == "error.after_first_end"
    r = post(admin, f"/admin/projects/{d.id}", {"name_fr": "Suivi T3", "start_date": "2027-04-01"})
    assert r.status_code == 303 and r.headers["location"] == f"/admin/projects/{d.id}"
    d = reload(db, d)
    assert d.name["fr"] == "Suivi T3" and d.start_date == date(2027, 4, 1)
    # started campaign: the start date is shown read-only and kept
    r = admin.get(f"/admin/projects/{c.id}/edit")
    assert r.context["started"] is True and "ne peut plus être modifiée" in r.text
    assert post(admin, f"/admin/projects/{c.id}", {"name_fr": "Suivi T2", "start_date": "2027-02-01"}
                ).status_code == 303
    c = reload(db, c)
    assert c.name["fr"] == "Suivi T2" and c.start_date == date(2026, 11, 23)


def test_unknown_campaign_404(admin, world):
    for path in ("/admin/projects/9999", "/admin/projects/9999/fill", "/admin/projects/9999/charts",
                 "/admin/projects/9999/edit", "/admin/projects/0", "/admin/projects/9999/stages/new",
                 "/admin/projects/9999/schedule"):
        assert admin.get(path).status_code == 404, path
    assert post(admin, "/admin/projects/9999/schedule").status_code == 404


# --------------------------------------------------------------------------- campaign page (25–26)

def test_campaign_overview(admin, world):
    c = world["c"]
    r = admin.get(f"/admin/projects/{c.id}")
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
    assert ctx["tl"]["today_label"] == "Aujourd'hui · 14 janv."   # Fix10 D30 short date family
    assert "readers" not in ctx and "reader_choices" not in ctx
    for text in ("Configuration du projet", "Questionnaire", "Créer un questionnaire",
                 ">Projet</a>", "Paramètres du Projet", "Tout est en bonne voie",
                 "Vérifier le remplissage", "Lire les réponses"):
        assert text in r.text, text
    assert "Planifier" not in r.text      # running campaign


def test_campaign_without_stages(admin, world, db):
    c = C.create_campaign(db, {"name": {"fr": "Vide", "lt": "", "en": ""}, "start_date": date(2027, 3, 1)})
    db.commit()
    r = admin.get(f"/admin/projects/{c.id}")
    assert r.status_code == 200 and r.context["tl"] is None
    assert "Invitez les participants" in r.text and "Créer un questionnaire" in r.text
    assert "Aucun résultat pour le moment" in r.text
    assert admin.get(f"/admin/projects/{c.id}/fill").status_code == 200
    r = admin.get(f"/admin/projects/{c.id}/charts")
    assert r.status_code == 200 and r.context["dyn"]["charts"] == []
    assert r.context["entry"] is True and r.context["status_count"] == 5


def test_schedule_problems_then_success(admin, world, db):
    d = world["d"]
    # Round 13 launch readiness requires explicit questionnaire dates; this
    # legacy helper used the project-date fallback for starts.
    for stage in d.stages:
        stage.start_date = d.start_date
    d.final_thanks = {}
    db.commit()
    r = post(admin, f"/admin/projects/{d.id}/schedule")
    assert r.status_code == 422
    assert r.context["problems"] == ["Rédigez les remerciements finaux (français)."]
    assert reload(db, d).status == "draft"
    assert post(admin, f"/admin/projects/{d.id}/final-thanks", {"final_fr": "Merci !", "final_lt": "Ačiū"}
                ).status_code == 303
    r = post(admin, f"/admin/projects/{d.id}/schedule")
    assert r.status_code == 303 and r.headers["location"] == f"/admin/projects/{d.id}"
    assert reload(db, d).status == "scheduled"
    r = post(admin, f"/admin/projects/{d.id}/schedule")     # no longer a draft
    assert r.status_code == 422 and r.context["problems"] == ["Le projet n'est plus un brouillon."]


def test_final_thanks(admin, world, db):
    c = world["c"]
    r = post(admin, f"/admin/projects/{c.id}/final-thanks", {"final_fr": "", "final_lt": "Ačiū", "final_en": ""})
    assert r.status_code == 422 and r.context["final_errors"] == {"final_fr": "error.required"}
    assert r.context["final_values"]["final_lt"] == "Ačiū" and "Ačiū" in r.text
    r = post(admin, f"/admin/projects/{c.id}/final-thanks", {"final_fr": "Merci beaucoup", "final_lt": "",
                                                               "final_en": "Thanks"})
    assert r.status_code == 303
    assert reload(db, c).final_thanks == {"fr": "Merci beaucoup", "lt": "", "en": "Thanks"}


def test_readers_are_managed_only_from_members(admin, world):
    c = world["c"]
    assert post(admin, f"/admin/projects/{c.id}/readers", {"email": JAMIE}).status_code == 404
    overview = admin.get(f"/admin/projects/{c.id}")
    assert 'id="lecteurs"' not in overview.text


# --------------------------------------------------------------------------- Remplissage (28–29)

def test_fill_grid_page(admin, world):
    c, s1, s2 = world["c"], world["s1"], world["s2"]
    r = admin.get(f"/admin/projects/{c.id}/fill")
    assert r.status_code == 200 and r.context["view"] == "fill"
    ft = r.context["ft"]
    assert ft["stage"].id == s2.id                      # current stage by default
    assert [p["key"] for p in ft["periods"]][:2] == ["2026-W51", "2026-W52"]
    rows = {row["email"]: row for row in ft["rows"]}
    assert rows[SAM]["done"] == 1
    for text in ("S51", "S2 · en cours", "Non rempli", "À remplir", "À venir", "Par période", "Total"):
        assert text in r.text, text
    assert "Sam Lee" in r.text and "Jordan Kim" in r.text      # admin sees real names
    r = admin.get(f"/admin/projects/{c.id}/fill?stage={s1.id}")
    assert r.context["ft"]["stage"].id == s1.id and "Une fois" in r.text
    assert admin.get(f"/admin/projects/{c.id}/fill?stage=abc").context["ft"]["stage"].id == s2.id
    # a stage of ANOTHER campaign falls back to this campaign's stage
    assert admin.get(f"/admin/projects/{c.id}/fill?stage={world['ks'].id}").context["ft"]["stage"].id == s2.id


def test_fill_free_stage(admin, world, db):
    legacy = C.legacy_stage(db)
    r = admin.get(f"/admin/projects/{legacy.campaign_id}/fill")
    assert r.status_code == 200 and r.context["ft"]["free"] is True
    assert "Questionnaire libre : nombre d&#39;entrées par semaine" in r.text


# --------------------------------------------------------------------------- Dynamique (31–33, 66–70)

def test_charts_page(admin, world):
    c, s2 = world["c"], world["s2"]
    r = admin.get(f"/admin/projects/{c.id}/charts")
    assert r.status_code == 200 and r.context["entry"] is True
    assert r.text.count('class="card dyn-chart-card trends9-view-card"') == 5
    r = admin.get(f"/admin/projects/{c.id}/charts?lens=roles&period=all")
    titles = [ch["title"] for ch in r.context["dyn"]["charts"]]
    assert "devoirs" in titles and "ambiance" in titles and "commentaire" not in titles   # free text: no chart
    assert r.context["dq"].period == "all"
    assert "Afficher les données" in r.text and "<svg" in r.text
    # Questionnaire + role refinement replaces the legacy stage/who controls.
    r = admin.get(f"/admin/projects/{c.id}/charts", params={
        "lens": "roles", "questionnaires": s2.id, "roles": "teacher"})
    assert r.context["dq"].questionnaires == (s2.id,)
    assert {item["value"] for item in r.context["filter_options"]["roles"]} == {"teacher"}
    assert "Enseignant" in r.text


def test_charts_invalid_params_fall_back_to_defaults(admin, world):
    c = world["c"]
    for qs in ("questions=abc&questions=-1&questions=99999999999999999999", "authors=missing@example.org",
               "step=hour", "from=2027-13-40&to=yesterday", "from=1900-01-01&to=2300-01-01",
               "from=2027-01-31&to=2026-12-01", "authors=&period=&from=&to=&questions=",
               "project=abc", f"questionnaires={world['ks'].id}"):
        r = admin.get(f"/admin/projects/{c.id}/charts?{qs}")
        assert r.status_code == 200, qs
        assert r.context["dq"].questions == (), qs
        assert r.context["dq"].step == "auto", qs
    r = admin.get(f"/admin/projects/{c.id}/charts?from=1900-01-01")
    assert r.context["dyn"]["window"].start >= c.start_date


def test_charts_free_stage_range_clamped(admin, world, db):
    legacy = C.legacy_stage(db)
    start = C.stage_dates(legacy).start
    r = admin.get(f"/admin/projects/{legacy.campaign_id}/charts?lens=time&period=custom&from=2000-01-01&to=2099-12-31")
    assert r.status_code == 200
    assert r.context["dyn"]["window"].start == start
    assert r.context["dyn"]["window"].end == date(2027, 1, 14)
    r = admin.get(f"/admin/projects/{legacy.campaign_id}/charts?lens=time&period=custom&from=2027-01-10&to=2027-01-04")
    assert (r.context["dyn"]["window"].start, r.context["dyn"]["window"].end) == \
        (date(2027, 1, 4), date(2027, 1, 10))


def test_charts_campaign_switch_redirects(admin, world):
    c, k = world["c"], world["k"]
    # Round 9 project identity is path-scoped; query-string project switching cannot cross scope.
    r = admin.get(f"/admin/projects/{c.id}/charts?campaign={k.id}&lens=overview")
    assert r.status_code == 200 and r.context["project"].id == c.id
    assert admin.get(f"/admin/projects/{c.id}/charts?campaign=9999").status_code == 200
    r = admin.get(f"/admin/projects/{k.id}/charts")
    assert r.context["project"].id == k.id and r.context["entry"] is True


def test_charts_free_stage_period(admin, world, db):
    legacy = C.legacy_stage(db)
    r = admin.get(f"/admin/projects/{legacy.campaign_id}/charts")
    assert r.status_code == 200 and r.context["entry"] is True
    r = admin.get(f"/admin/projects/{legacy.campaign_id}/charts?lens=time&period=custom&from=2027-01-04&to=2027-01-10")
    assert r.context["dyn"]["window"].start == date(2027, 1, 4)
    assert r.context["dyn"]["window"].end == date(2027, 1, 10)
    assert 'class="dyn-form card trends9-filterbar"' in r.text


def test_self_assessment_series_note(admin, world, db):
    """A scale question linked to the student's self-assessment shows the student's answers with it.

    Round 10 (owner 2026-12-06): links exist only within one project, so the separate "Auto-évaluation"
    campaign can't be linked (refused with other_project). The per-project equivalent: the student's
    questionnaire in the same project, linked to "humeur", appears in Trends as the Student line of the
    same question. (The old assertion matched the project name "Auto-évaluation" in the project switcher.)"""
    from app.db import Question, Stage, StageRespondent
    hum = db.scalar(select(Question).where(Question.key == "humeur"))
    feel = db.scalar(select(Question).where(Question.key == "feel"))
    assert link_questions(db, hum, feel) == "other_project"
    c = world["c"]
    own = Stage(campaign_id=c.id, position=4, name={"fr": "Mon auto-évaluation", "lt": "", "en": ""},
                start_date=date(2026, 12, 14), end_date=date(2027, 1, 31), periodicity="daily",
                school_days_only=True, reminders_on=True, late_days=3, max_reminders=2,
                instruction={"fr": "", "lt": "", "en": ""}, thanks={"fr": "", "lt": "", "en": ""})
    db.add(own)
    db.flush()
    own.respondents.append(StageRespondent(stage_id=own.id, email=KID, added_at=datetime(2026, 1, 1)))
    mine = Question(key="feel_here", type="scale", required=True, position=1, hidden=False,
                    labels={"fr": "Comment je me sens", "lt": "", "en": ""}, min=1, max=5, stage_id=own.id,
                    roles=["student"])
    db.add(mine)
    db.flush()
    assert link_questions(db, mine, hum) is None
    db.commit()
    written = entry(db, KID, own, "2027-01-13", {"feel_here": 5}, created=datetime(2027, 1, 13, 17))
    written.author_role = "student"          # as fill.create_entry records it
    db.commit()
    r = admin.get(f"/admin/projects/{c.id}/charts?lens=roles&period=all&question={hum.id}")
    assert r.status_code == 200 and "<svg" in r.text
    assert core9.linked_identity(hum) == core9.linked_identity(mine)
    chart = next(ch for ch in r.context["dyn"]["charts"] if ch["title"] == "humeur")
    series = {row["key"]: row for row in chart["series"]}
    assert set(series) == {"role:teacher", "role:student"}            # the student's line on the same question
    assert [(p["value"], p["n"]) for p in series["role:student"]["points"]] == [(100.0, 1)]   # feel 5 on 1–5
    assert all(p["n"] == 1 for p in series["role:teacher"]["points"] if p["slot"] == 7)  # not pooled
