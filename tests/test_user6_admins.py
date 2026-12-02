"""Sheet 33 (169–172): administrators "Aussi parent" use the parent home / form inside the admin layout;
/absences redirects admins to /admin/absences; their answers are signed "· Parent" in reader views."""
from __future__ import annotations

import json
from datetime import datetime

import pytest
from markupsafe import escape
from sqlalchemy import select

from app import admins as A
from app.db import Entry, StageRespondent
from tests.conftest import ADMIN, csrf
from tests.helpers_user5 import SAM, MORGAN, client_for
from tests.helpers_user6 import PARENT, build, login_as


@pytest.fixture
def w(app, db, settings):
    w = build(app, db, settings)
    A.add_admin(db, PARENT, ADMIN, settings, also_parent_flag=True)     # Taylor: added admin, also parent
    db.commit()
    return w


def fr(key, **kw):
    cat = json.load(open("app/i18n/fr.json", encoding="utf-8"))
    return cat[key].format(**kw) if kw else cat[key]


def test_parent_admin_home_in_admin_layout(w, new_client, db):
    c = login_as(new_client(), db, PARENT)
    assert c.get("/").headers["location"] == "/admin"
    r = c.get("/parent")
    assert r.status_code == 200 and "is-admin" in r.text
    tabs = r.text.split('<nav class="tabs"')[1].split("</nav>")[0]
    assert 'href="/admin/campaigns"' in tabs and 'href="/admin/absences"' in tabs
    assert 'href="/fill" class="tab nav7-fill" aria-current="page"' in tabs
    assert "Gestion :" not in tabs
    assert 'href="/absences"' not in tabs and "/reader/" not in tabs
    assert "Bonjour Taylor," in r.text
    assert str(escape(fr("c6u.p_intro_admin", name="Taylor Morgan", student="Alex"))) in r.text
    (card,) = r.context["cards"]
    assert card["title"] == "Suivi hebdomadaire" and card["btn"]["label"] == "Remplir quand même"
    ids = {v.id for _, vs in r.context["days"] for v in vs}
    assert ids == {w["e"]["parent_w01"].id}


def test_parent_admin_form_answers_as_parent(w, new_client, db):
    c = login_as(new_client(), db, PARENT)
    url = f"/fill/{w['s2'].id}"
    r = c.get(url)
    assert r.status_code == 200 and "is-admin" in r.text
    assert [q["id"] for q in r.context["questions"]] == ["humeur", "devoirs", "commentaire", "sommeil"]
    assert 'href="/fill">Remplir</a>' in r.text
    assert 'href="/fill" class="tab nav7-fill" aria-current="page"' in r.text
    r = c.post(url, data={"csrf_token": csrf(c), "humeur": "4", "devoirs": "yes", "sommeil": "bien"})
    assert r.status_code == 303 and r.headers["location"] == url
    db.expire_all()
    e = db.scalar(select(Entry).where(Entry.stage_id == w["s2"].id, Entry.period_key == "2027-W02",
                                      Entry.author_role == "parent"))
    assert e is not None and e.answers["sommeil"] == "bien"
    r = c.get(url)
    assert r.context["view_state"] == "filled" and f"/entries/{e.id}/edit" in r.text
    assert c.get(f"/entries/{e.id}/edit").status_code == 200
    r = c.post(f"/entries/{e.id}", data={"csrf_token": csrf(c), "humeur": "5", "devoirs": "no", "sommeil": "mal"})
    assert r.status_code == 303


def test_parent_admin_answers_signed_parent_for_readers(w, new_client, db, login):
    rd = client_for(new_client, login, MORGAN)
    r = rd.get("/reader/entries")
    names = [g["author"].name for g in r.context["groups"]]
    assert "Taylor Morgan · Parent" in names and "taylor.l@gmail.com" not in r.text
    r = rd.get(f"/reader/calendar?campaign={w['camp'].id}")
    assert "Taylor Morgan · Parent" in r.text
    sam = client_for(new_client, login, SAM)
    assert "Taylor" not in sam.get("/entries").text


def test_absences_redirect_for_admins(w, new_client, db, login):
    c = login_as(new_client(), db, PARENT)
    r = c.get("/absences")
    assert r.status_code == 200
    assert c.post("/absences", data={"csrf_token": csrf(c), "start": "2027-02-01", "end": "2027-02-01",
                                     "category": "autre"}).status_code == 403
    owner = client_for(new_client, login, ADMIN)
    r = owner.get("/absences")
    assert r.status_code == 303 and r.headers["location"] == "/admin/absences"


def test_admin_without_parent_flag_has_no_parent_pages(w, new_client, db, login, settings):
    owner = client_for(new_client, login, ADMIN)
    r = owner.get("/admin")
    assert 'href="/parent"' not in r.text.split('<nav class="tabs"')[1].split("</nav>")[0]
    assert owner.get("/parent").status_code == 403
    assert owner.get(f"/fill/{w['s2'].id}").status_code == 403
    A.set_also_parent(db, ADMIN, True, ADMIN, settings)
    db.commit()
    r = owner.get("/parent")
    assert r.status_code == 200 and "Bonjour " in r.text and "Vous êtes aussi administrateur" in r.text
    assert 'href="/fill" class="tab nav7-fill"' not in r.text  # no respondent place yet
    assert 'href="/admin/campaigns"' in r.text


def test_removing_parent_flag_closes_pages(w, new_client, db, settings):
    A.set_also_parent(db, PARENT, False, ADMIN, settings)
    db.commit()
    c = login_as(new_client(), db, PARENT)
    assert c.get("/parent").status_code == 403
    assert c.get(f"/fill/{w['s2'].id}").status_code in (403, 404)
    assert db.get(StageRespondent, (w["s2"].id, PARENT)) is None
