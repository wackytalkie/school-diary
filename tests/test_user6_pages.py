"""Round 6 user pages (agent C): parent home / form / absences, optional periods on home cards, reader views for
parents, role series on reader charts, cancelled campaigns, public pages without the student label."""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pytest
from markupsafe import escape
from sqlalchemy import select

from app.db import Absence, Entry
from tests.conftest import csrf
from tests.helpers_user5 import KID, JORDAN, SAM, ROBIN, MORGAN, client_for
from tests.helpers_user6 import PARENT, PARENT2, build, login_as

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def w(app, db, settings):
    return build(app, db, settings)


def fr(key, **kw):
    cat = json.load(open(ROOT / "app" / "i18n" / "fr.json", encoding="utf-8"))
    return cat[key].format(**kw) if kw else cat[key]


def h(text):
    return str(escape(text))


def parent(new_client, db, email=PARENT):
    return login_as(new_client(), db, email)


def test_smoke(w, new_client, login, db):
    p = parent(new_client, db)
    for path in ("/parent", "/absences", f"/fill/{w['s2'].id}",
                 f"/reader/entries?project={w['camp'].id}", f"/reader/calendar?campaign={w['camp'].id}",
                 f"/reader/charts?campaign={w['camp'].id}", "/auth/account"):
        r = p.get(path)
        assert r.status_code == 200, (path, r.text[:3000])


# --------------------------------------------------------------------------- parent home (87–91, 95–96)

def test_parent_home_without_grant(app, db, settings, new_client):
    w = build(app, db, settings, grant=False)
    p = parent(new_client, db)
    assert p.get("/").headers["location"] == "/projects"
    r = p.get("/parent")
    assert r.status_code == 200
    assert "Taylor" in r.text
    tabs = r.text.split('<nav class="tabs"')[1].split("</nav>")[0]
    assert 'href="/fill"' in tabs and 'href="/absences"' in tabs and "/reader/" not in tabs
    (card,) = [card for group in r.context["groups"] for card in group["cards"]]
    assert card["title"] == "Suivi hebdomadaire" and card["state"] == "due"
    ids = {v.id for _, vs in p.get("/entries").context["days"] for v in vs}
    assert ids == {w["e"]["parent_w01"].id}
    assert "/delete" not in r.text                              # parents edit, never delete
    for path in ("/reader", "/reader/entries", "/reader/calendar", "/reader/charts"):
        assert p.get(path).status_code in (303, 403), path
    assert p.get("/reader/entries").status_code == 403


def test_parent_home_with_grant(w, new_client, db):
    p = parent(new_client, db)
    r = p.get("/parent")
    assert r.context["results_projects"] == [(w["camp"].id, "Suivi 2e trimestre")]
    tabs = r.text.split('<nav class="tabs"')[1].split("</nav>")[0]
    assert all(x in tabs for x in ('href="/reader/entries"', 'href="/reader/calendar"', 'href="/reader/charts"'))


def test_parent_form_only_parent_questions(w, new_client, db):
    p = parent(new_client, db)
    url = f"/fill/{w['s2'].id}"
    r = p.get(url)
    ids = [q["id"] for section in r.context["sections"] for q in section["raw"]]
    assert ids == ["humeur", "devoirs", "commentaire", "sommeil"]
    assert "Concentration" not in r.text and "Ambiance" not in r.text and "Masquer" not in r.text
    assert f'href="/fill?project={w["camp"].id}"' in r.text
    r = p.post(url, data={"csrf_token": csrf(p), "humeur": "4", "devoirs": "yes", "ambiance": "calme"})
    assert r.status_code == 422 and r.context["review_errors"]
    r = p.post(url, data={"csrf_token": csrf(p), "humeur": "4", "devoirs": "yes", "sommeil": "bien"})
    assert r.status_code == 303 and r.headers["location"] == "/fill"
    db.expire_all()
    # no explicit choice → a day questionnaire for today (round 12)
    e = db.scalar(select(Entry).where(Entry.stage_id == w["s2"].id, Entry.period_key == "2027-01-14",
                                      Entry.author_role == "parent"))
    assert e.answers == {"humeur": 4, "devoirs": True, "sommeil": "bien"}
    r = p.get(f"/entries/{e.id}/edit")
    assert r.status_code == 200 and "Ambiance" not in r.text
    r = p.post(f"/entries/{e.id}", data={"csrf_token": csrf(p), "humeur": "5", "devoirs": "no", "sommeil": "mal"})
    assert r.status_code == 303
    assert p.get(f"/entries/{e.id}/delete").status_code == 403


def test_teacher_form_hides_parent_questions_and_absent_card(w, new_client, login):
    jordan = client_for(new_client, login, JORDAN)
    r = jordan.get(f"/fill/{w['s2'].id}")
    assert "Sommeil" not in r.text and "Ambiance de la semaine" in r.text
    assert {q["id"] for section in r.context["sections"] for q in section["raw"]} == {
        "humeur", "devoirs", "ambiance", "commentaire"}
    today = jordan.get(f"/fill?project={w['camp'].id}")
    card = next(card for group in today.context["groups"] for card in group["cards"]
                if card["title"] == "Suivi hebdomadaire")
    assert card["optional_label"] == "Élève absent — remplissage facultatif"
    assert card["optional_reason"] == "Absence notée : pas de rappel ni de relance."
    assert "Remplir quand même" in today.text and "Maladie" not in today.text
    assert today.context["total"] == 0


def test_student_absent_card_and_strip(w, new_client, login):
    kid = client_for(new_client, login, KID)
    r = kid.get("/student")
    (card,) = [card for group in r.context["groups"] for card in group["cards"]]
    assert card["title"] == "Mon auto-évaluation"
    assert card["optional_label"] == "Absent — remplissage facultatif"
    assert card["optional_reason"] == "Ton absence est notée : pas de rappel."
    assert "Remplir quand même" in r.text
    assert len(r.context["week"]) == 5 and r.context["week"][3]["state"] == "abs-today"
    assert any(day["state"].startswith("abs") for day in r.context["week"])
    assert "Maladie" not in r.text


def test_holidays_optional_for_all_roles(app, db, settings, new_client, login):
    w = build(app, db, settings, absence=False)
    app.state.clock = lambda: datetime(2026, 12, 22, 9, 0)          # Tuesday in the Christmas holidays
    sam = client_for(new_client, login, SAM)
    sh = [card for group in sam.get(f"/fill?project={w['camp'].id}").context["groups"]
          for card in group["cards"] if card["title"] == "Suivi hebdomadaire"][0]
    assert sh["optional_label"] == "Vacances de Noël — remplissage facultatif"
    assert sh["optional_reason"] == "Pas de rappel ni de relance pendant les vacances."
    kid = client_for(new_client, login, KID)
    student_page = kid.get("/student")
    (student_card,) = [card for group in student_page.context["groups"] for card in group["cards"]]
    assert student_card["optional_label"] == "Vacances de Noël — remplissage facultatif"
    assert {day["state"] for day in student_page.context["week"]} <= {"off", "off-today"}
    assert "Remplir quand même" in student_page.text
    assert kid.get(f"/fill/{w['sk'].id}").status_code == 200
    p = parent(new_client, db)
    parent_page = p.get("/parent")
    # round 12: the week before the holidays is still open (catch-up in school days); the holiday week is "off"
    overdue_card, parent_card = [card for group in parent_page.context["groups"] for card in group["cards"]]
    assert overdue_card["week"]["tone"] != "off" and not overdue_card["optional"]
    assert not overdue_card["optional_label"]
    assert parent_card["optional"] and parent_page.context["total"] == 1
    assert parent_card["optional_label"] == "Vacances de Noël — remplissage facultatif"
    assert "Remplir quand même" in parent_page.text
    # the form stays open during holidays
    assert sam.get(f"/fill/{w['s2'].id}").context["mode"] == "new"
    assert p.get(f"/fill/{w['s2'].id}").context["mode"] == "new"


# --------------------------------------------------------------------------- absences (151–154)

def test_absences_parent_page(w, new_client, db, login):
    p = parent(new_client, db)
    r = p.get("/absences")
    assert r.status_code == 200 and 'aria-current="page">Absences</a>' in r.text
    rows = r.context["rows"]
    assert [x["row"].start for x in rows] == [date(2027, 1, 11), date(2026, 12, 16)]
    assert rows[0]["actor"] == "Taylor Morgan" and not rows[0]["can_change"]
    assert rows[1]["actor"] and not rows[1]["can_change"]
    assert 'min="2026-12-31"' in r.text
    # add (future), too old, end before start
    r = p.post("/absences", data={"csrf_token": csrf(p), "start": "2027-02-04", "end": "2027-02-05",
                                  "category": "famille"})
    assert r.status_code == 303
    r = p.post("/absences", data={"csrf_token": csrf(p), "start": "2026-12-20", "end": "2026-12-23",
                                  "category": "maladie"})
    assert r.status_code == 422 and r.context["errors"]["start"]
    assert 'value="2026-12-20"' in r.text
    r = p.post("/absences", data={"csrf_token": csrf(p), "start": "2027-02-10", "end": "2027-02-08",
                                  "category": "autre"})
    assert r.status_code == 422 and r.context["values"]["start"] == "2027-02-10"
    r = p.post("/absences", data={"csrf_token": csrf(p), "start": "2027-02-10", "end": "2027-02-10",
                                  "category": "bogus"})
    assert r.status_code == 422
    db.expire_all()
    assert len(db.scalars(select(Absence)).all()) == 3
    admin_abs = db.scalar(select(Absence).where(Absence.created_by_role == "admin"))
    assert p.post(f"/absences/{admin_abs.id}/delete", data={"csrf_token": csrf(p)}).status_code == 403
    # Unknown and inaccessible absences are deliberately indistinguishable.
    assert p.post("/absences/999999/delete", data={"csrf_token": csrf(p)}).status_code == 403
    assert p.post(f"/absences/{admin_abs.id}/delete", data={}).status_code == 403          # CSRF
    db.expire_all()
    assert len(db.scalars(select(Absence)).all()) == 3


def test_absences_only_for_parents(w, new_client, login, db):
    a = db.scalar(select(Absence))
    for email in (SAM, KID, MORGAN):
        c = client_for(new_client, login, email)
        assert c.get("/absences").status_code == 403
        assert c.post("/absences", data={"csrf_token": csrf(c), "start": "2027-02-01", "end": "2027-02-01",
                                         "category": "autre"}).status_code == 403
        assert c.post(f"/absences/{a.id}/delete", data={"csrf_token": csrf(c)}).status_code == 403
    anon = new_client()
    assert anon.get("/absences").headers["location"] == "/"


# --------------------------------------------------------------------------- reader views for parents (92–99, 106–107)

def test_parent_reader_entries(w, new_client, db):
    p = parent(new_client, db)
    r = p.get("/reader/entries")
    assert r.status_code == 200
    names = [view.author.name for view in r.context["views"]]
    assert "Taylor Morgan · Parent" in names and "Enseignant(e) · Mathématiques" in names
    assert "Auto-évaluation (élève)" not in names                     # student campaign not granted
    assert "Jordan" not in r.text
    assert p.get(f"/reader/entries?project={w['auto'].id}").status_code == 403


def test_parent_calendar_shows_category_reader_does_not(w, new_client, login, db):
    p = parent(new_client, db)
    r = p.get("/reader/calendar", params={"campaign": w["camp"].id})
    assert r.status_code == 200 and "Maladie" in r.text
    assert "Taylor Morgan · Parent" in r.text and "Jordan" not in r.text
    rd = client_for(new_client, login, MORGAN)
    r = rd.get(f"/reader/calendar?campaign={w['camp'].id}")
    assert "Maladie" not in r.text and "Absent" in r.text


def test_reader_charts_role_checkboxes(w, new_client, db):
    p = parent(new_client, db)
    r = p.get("/reader/charts", params={"campaign": w["camp"].id})
    assert r.status_code == 200
    assert r.status_code == 200 and "Jordan" not in r.text
    r = p.get("/reader/charts", params=[("campaign", str(w["camp"].id)), ("roles", "parent")])
    assert r.status_code == 200 and "Jordan" not in r.text


# --------------------------------------------------------------------------- cancelled campaign

def test_cancelled_campaign_in_user_views(w, new_client, login, db):
    from app import campaigns as C
    assert C.cancel_campaign(db, w["camp"], {}, True, datetime(2027, 1, 13, 10, 0)) == {}
    db.commit()
    sam = client_for(new_client, login, SAM)
    r = sam.get("/entries")
    views = [v for _, vs in r.context["days"] for v in vs]
    assert any(v.id == w["e"]["sam_w02"].id for v in views)                  # history kept
    assert sam.get(f"/fill?project={w['camp'].id}").context["groups"] == []
    r = sam.get(f"/fill/{w['s2'].id}")
    assert r.status_code == 403
    r = sam.post(f"/fill/{w['s2'].id}", data={"csrf_token": csrf(sam), "humeur": "3", "devoirs": "yes"})
    assert r.status_code == 403
    rd = client_for(new_client, login, MORGAN)
    r = rd.get(f"/reader/calendar?campaign={w['camp'].id}")
    assert r.status_code == 200 and "badge rouge outline" in r.text


# --------------------------------------------------------------------------- public pages (R6.7)

@pytest.mark.parametrize("code", ["fr", "lt", "en"])
def test_public_pages_texts_and_no_student_label(client, code):
    cat = client.app.state.translations.catalogs[code]
    client.cookies.set("lang", code)
    r = client.get("/")
    for k in ("login.tagline", "login.fact_account", "login.fact_private", "auth.login.intro", "auth.login.or_email",
              "r7c.user.login_notice"):
        assert h(cat[k]) in r.text, k
    assert f'placeholder="{cat["auth.login.email_placeholder"]}"' in r.text
    for path in ("/", "/auth/forgot", "/privacy", "/auth/invite/nope", "/auth/reset/nope"):
        text = client.get(path).text
        assert "Alex" not in text and "4ème" not in text and "login-student" not in text, path
    text = client.get("/privacy").text
    for k in ("r7e.privacy.controller", "r7e.privacy.data", "r7e.privacy.signin",
              "r7e.privacy.purpose", "r7e.privacy.access", "r7e.privacy.parent",
              "r7e.privacy.anon", "r7e.privacy.student", "r7e.privacy.questionnaires",
              "r7e.privacy.retention"):
        assert h(cat[k].format(contact=client.app.state.settings.contact_email)) in text, k
    assert h(cat["auth.forgot.intro"]) in client.get("/auth/forgot").text


def test_public_texts_have_no_school_only_wording():
    for code, bad in (("fr", ["de l'école.", "e-mail de l'école", "prenom.nom", "ses enseignants"]),
                      ("lt", ["mokyklos el. pašto adresą", "vardas.pavarde", "Example International School mokytojai"]),
                      ("en", ["school email address.", "first.last", "Example International School teachers"])):
        cat = json.load(open(ROOT / "app" / "i18n" / f"{code}.json", encoding="utf-8"))
        for k in ("auth.login.intro", "auth.login.or_email", "auth.login.email_placeholder", "auth.forgot.intro",
                  "login.tagline", "login.fact_private"):
            assert not any(b in cat[k] for b in bad), (code, k, cat[k])
