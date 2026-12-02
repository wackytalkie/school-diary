"""Round 5 user pages (agent C): teacher home / stage form / edit (34–39, 58–60), student (71–76),
reader Entrées / Calendrier / Dynamique (40–47, 64, 82–85), Mon compte Préférences (61), privacy (R5.7)."""
from __future__ import annotations

import json
from datetime import datetime

import pytest
from sqlalchemy import select

from app.db import AccountPref, Entry
from tests.conftest import csrf
from tests.helpers_user5 import KID, JORDAN, SAM, ROBIN, MORGAN, build, client_for


@pytest.fixture
def w(app, db, settings):
    return build(app, db, settings)


def fr(key, **kw):
    cat = json.load(open("app/i18n/fr.json", encoding="utf-8"))
    return cat[key].format(**kw) if kw else cat[key]


def test_smoke_all_pages(w, new_client, login):
    t = client_for(new_client, login, SAM)
    for p in ("/entries", "/entries/new", f"/fill/{w['s2'].id}", f"/fill/{w['s1'].id}",
              f"/entries/{w['e']['sam_w02'].id}/edit", "/auth/account"):
        r = t.get(p)
        assert r.status_code == 200, (p, r.text[:2000])
    s = client_for(new_client, login, KID)
    for p in ("/student", f"/fill/{w['sk'].id}"):
        assert s.get(p).status_code == 200, p
    rd = client_for(new_client, login, MORGAN)
    for p in ("/reader/entries", "/reader/calendar", "/reader/charts", f"/reader/calendar?campaign={w['auto'].id}",
              f"/reader/charts?campaign={w['auto'].id}&gran=day"):
        r = rd.get(p)
        assert r.status_code == 200, (p, r.text[:3000])


# --------------------------------------------------------------------------- teacher home (34–39)

def test_teacher_home_due_and_filled(w, new_client, login):
    jordan = client_for(new_client, login, JORDAN)
    r = jordan.get("/entries")
    cards = {c["title"]: c for c in r.context["cards"]}
    sh = cards["Suivi hebdomadaire"]
    assert sh["state"] == "due" and sh["pill"] == fr("c5u.pill_due_week")
    assert sh["due"] == "Semaine du 11.01 au 17.01 · avant le dimanche 17.01 à 23:59"
    assert sh["kicker"] == "Suivi 2e trimestre · questionnaire 2 sur 3" and sh["btn"]["cls"] == "primary"
    assert sh["href"] == f"/fill/{w['s2'].id}"
    assert sh["excerpt"] == "Chaque semaine, notez l'humeur."           # first paragraph of the instruction
    jr = cards["Journal de suivi"]
    assert jr["kicker"] == fr("c5u.kicker_open") and jr["btn"]["cls"] == "secondary"   # a due card exists
    assert "Aujourd&#39;hui : jeudi 14.01.2027" not in r.text  # active questionnaires moved to /fill
    # the Bilan stage (upcoming) is not shown; once-stage done is in "Questionnaires terminées"
    assert "Bilan" not in cards
    (past,) = r.context["past"]
    assert past["title"] == "1. Observation initiale" and past["sub"] == "Suivi 2e trimestre · non rempli"
    sam = client_for(new_client, login, SAM)
    r = sam.get("/entries")
    sh = {c["title"]: c for c in r.context["cards"]}["Suivi hebdomadaire"]
    assert sh["state"] == "filled" and sh["pill"] == "Rempli ✓ — prochain à partir du lundi 18.01"
    assert sh["due"] == "Modifiable jusqu'au dimanche 17.01 à 23:59" and sh["btn"]["label"] == fr("c5u.see_answers")
    (past,) = r.context["past"]
    assert past["sub"] == "Suivi 2e trimestre · rempli le 02.12.2026" and past["viewable"]
    jr = {c["title"]: c for c in r.context["cards"]}["Journal de suivi"]
    assert jr["btn"]["cls"] == "primary"


def test_teacher_history_editable_and_closed(w, new_client, login):
    sam = client_for(new_client, login, SAM)
    r = sam.get("/entries")
    views = {v.id: v for _, vs in r.context["days"] for v in vs}
    assert views[w["e"]["sam_w02"].id].editable and not views[w["e"]["sam_w01"].id].editable
    assert fr("c5u.closed_week") in r.text and fr("c5u.closed_stage") in r.text
    assert f'/entries/{w["e"]["sam_w02"].id}/edit' in r.text
    assert f'/entries/{w["e"]["sam_w01"].id}/edit' not in r.text
    assert views[w["e"]["sam_w02"].id].badge == "Suivi hebdomadaire · S2"
    # closed period: edit and update refused
    assert sam.get(f"/entries/{w['e']['sam_w01'].id}/edit").status_code == 403
    r = sam.post(f"/entries/{w['e']['sam_w01'].id}", data={"csrf_token": csrf(sam), "humeur": "1",
                                                               "devoirs": "no"})
    assert r.status_code == 403


def test_tabs_teacher(w, new_client, login):
    sam = client_for(new_client, login, SAM)
    r = sam.get("/entries/new")
    assert r.status_code == 200 and r.context["nav_active"] == "fill"
    assert 'href="/fill" class="tab nav7-fill" aria-current="page"' in r.text
    assert '/entries/new" class="tab"' not in r.text
    assert r.context["action"] == f"/fill/{w['legacy'].id}"
    r = sam.get(f"/fill/{w['s2'].id}")
    assert 'href="/fill" class="tab nav7-fill" aria-current="page"' in r.text


# --------------------------------------------------------------------------- stage form (36–37, 58–60)

def answers_w(**kw):
    d = {"humeur": "3", "devoirs": "yes", "ambiance": "calme", "commentaire": "RAS"}
    d.update(kw)
    return d


def test_fill_weekly_new_then_filled_then_edit(w, new_client, login, db, app):
    jordan = client_for(new_client, login, JORDAN)
    url = f"/fill/{w['s2'].id}"
    r = jordan.get(url)
    assert r.status_code == 200 and r.context["mode"] == "new"
    assert r.context["period_text"] == "Semaine du lundi 11.01 au dimanche 17.01.2027"
    # anonymity is a PROFILE setting (assumption 41): read-only note with a link to Mon compte, no checkbox
    assert r.context["profile_anon"] == "Enseignant(e)"
    assert "Vos entrées sont affichées comme « Enseignant(e) »" in r.text
    assert 'href="/auth/account">— modifiable dans Mon compte</a>' in r.text
    assert 'name="anonymous' not in r.text and "Masquer mon nom" not in r.text
    assert "Une seule réponse par semaine." in r.text          # instruction paragraphs
    # validation → 422, submitted values kept
    r = jordan.post(url, data={"csrf_token": csrf(jordan), "commentaire": "x"})
    assert r.status_code == 422 and r.context["errors"]["humeur"] == "required"
    assert r.context["values"]["commentaire"] == "x"
    r = jordan.post(url, data={"csrf_token": csrf(jordan), **answers_w(), "anonymous": "1", "anonymous_shown": "1"})
    assert r.status_code == 303 and r.headers["location"] == url
    db.expire_all()
    from tests.conftest import user_by_email
    e = db.scalar(select(Entry).where(Entry.stage_id == w["s2"].id, Entry.period_key == "2027-W02",
                                      Entry.user_id == user_by_email(db, JORDAN).id))
    assert e.answers["humeur"] == 3                    # per-entry anonymity removed (profile setting only)
    r = jordan.get(url)
    assert r.context["view_state"] == "filled"
    assert r.context["alert_title"] == "Vous avez rempli cette semaine le jeudi 14.01 à 11:30."
    assert "La prochaine semaine s&#39;ouvre le lundi 18.01." in r.text
    assert f"/entries/{e.id}/edit" in r.text
    # second answer in the same week → edit form
    r = jordan.post(url, data={"csrf_token": csrf(jordan), **answers_w()})
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{e.id}/edit"
    r = jordan.get(f"/entries/{e.id}/edit")
    assert r.status_code == 200 and r.context["mode"] == "edit"
    r = jordan.post(f"/entries/{e.id}", data={"csrf_token": csrf(jordan), **answers_w(humeur="5"),
                                             "anonymous_shown": "1"})
    assert r.status_code == 303 and r.headers["location"] == url
    db.expire_all()
    e = db.get(Entry, e.id)
    assert e.answers["humeur"] == 5


def test_fill_not_assigned_and_draft_are_404(w, new_client, login):
    robin = client_for(new_client, login, ROBIN)
    assert robin.get(f"/fill/{w['s2'].id}").status_code == 404           # not a respondent of stage 2
    r = robin.post(f"/fill/{w['s2'].id}", data={"csrf_token": csrf(robin), **answers_w()})
    assert r.status_code == 404
    sam = client_for(new_client, login, SAM)
    assert sam.get(f"/fill/{w['sd'].id}").status_code == 404          # draft campaign
    assert sam.get("/fill/999999").status_code == 404
    assert sam.get("/fill/99999999999999999999").status_code in (404, 422)


def test_fill_upcoming_and_closed_views(w, new_client, login):
    sam = client_for(new_client, login, SAM)
    r = sam.get(f"/fill/{w['s3'].id}")
    assert r.status_code == 200 and r.context["view_state"] == "upcoming"
    assert "Ce questionnaire commence le 01.02.2027." in r.text and "<form method=\"post\" action=\"/fill" not in r.text
    r = sam.post(f"/fill/{w['s3'].id}", data={"csrf_token": csrf(sam), "bilan": "x"})
    assert r.status_code == 403
    r = sam.get(f"/fill/{w['s1'].id}")
    assert r.context["view_state"] == "closed" and len(r.context["answers"]) == 1
    assert not r.context["answers"][0]["editable"] and "/edit" not in r.text
    jordan = client_for(new_client, login, JORDAN)
    r = jordan.get(f"/fill/{w['s1'].id}")
    assert r.context["view_state"] == "closed" and fr("c5u.closed_none").replace("'", "&#39;") in r.text


def test_journal_new_fields(w, new_client, login, db):
    """Free stage with the new field types: date (default today, bounds), time, moment, subject (default
    subject), checks; posting to /fill/{legacy} redirects home."""
    from app import campaigns as C, lists
    from app.db import Question
    leg = w["legacy"]
    for i, (k, ty, extra) in enumerate([("obs_d", "date", {"max_days_back": 14, "required": True}),
                                        ("obs_h", "time", {}), ("obs_m", "moment", {}),
                                        ("obs_s", "subject", {"required": True}),
                                        ("obs_c", "checks", {"options": [{"id": "bav", "label": {"fr": "Bavardage"},
                                                                          "hidden": False},
                                                                         {"id": "aide", "label": {"fr": "Aide"},
                                                                          "hidden": False}]})]):
        db.add(Question(key=k, type=ty, position=-10 + i, labels={"fr": k, "lt": "", "en": ""}, stage_id=leg.id,
                        required=extra.pop("required", False), **extra))
    db.commit()
    jordan = client_for(new_client, login, JORDAN)
    r = jordan.get("/entries/new")
    v = r.context["values"]
    assert v["obs_d"] == "2027-01-14" and "obs_s" not in v
    assert 'min="2026-12-31" max="2027-01-14"' in r.text
    assert "Aujourd&#39;hui par défaut · 14 jours en arrière au maximum (depuis le 31.12.2026)" in r.text
    assert 'class="two-fields"' in r.text and fr("c5u.checks_hint") in r.text
    assert fr("c5u.subject_hint") not in r.text
    moment = lists.items(db, "moment")[0]
    data = {"csrf_token": csrf(jordan), "obs_d": "2027-01-12", "obs_h": "10:40", "obs_m": str(moment.id),
            "obs_s": str(w["maths"].id), "obs_c": ["bav", "aide"], "mood": "3", "incident": "no", "anonymous": "1"}
    r = jordan.post(f"/fill/{leg.id}", data=data)
    assert r.status_code == 303 and r.headers["location"] == "/fill"
    db.expire_all()
    e = db.scalar(select(Entry).where(Entry.stage_id == leg.id).order_by(Entry.id.desc()))
    assert e.answers["obs_c"] == ["bav", "aide"] and str(e.observed_on) == "2027-01-12"
    r = jordan.post(f"/fill/{leg.id}", data={**data, "obs_d": "2027-01-15"})
    assert r.status_code == 422 and r.context["errors"]["obs_d"] == "future"
    assert r.context["values"]["obs_c"] == ["bav", "aide"]
    assert 'value="bav" id="q-obs_c-o1" class="choice-input" checked' in r.text


# --------------------------------------------------------------------------- student (71–76)

def test_student_home_and_form(w, new_client, login, db):
    kid = client_for(new_client, login, KID)
    r = kid.get("/student")
    assert r.status_code == 200
    assert "Bonjour Alex !" in r.text and fr("c5u.st_intro_one").replace("'", "&#39;") in r.text
    (card,) = r.context["cards"]
    assert card["btn"]["label"] == "Remplir · ~1 min" and card["pill"] == "Aujourd'hui : à remplir"  # 2 questions
    assert card["due"] == "jeudi 14.01 · avant 23:59"
    assert [d["st"] for d in card["week"]] == ["done", "missed", "done", "today", "up"]
    assert r.context["week_note"] == ("Cette semaine : 2 jours sur 4 remplis. "
                                      "Tu peux modifier ta réponse du jour jusqu'à 23:59.")
    assert 'class="tab nav7-fill" aria-current="page"' in r.text and "/entries/new" not in r.text
    r = kid.get(f"/fill/{w['sk'].id}")
    assert r.status_code == 200 and fr("c5u.st_how") in r.text and "Jeudi 14.01.2027" in r.text
    assert r.context["profile_anon"] is None and "anon-note" not in r.text
    r = kid.post(f"/fill/{w['sk'].id}", data={"csrf_token": csrf(kid), "feel": "4", "anonymous": "1"})
    assert r.status_code == 303
    db.expire_all()
    e = db.scalar(select(Entry).where(Entry.stage_id == w["sk"].id, Entry.period_key == "2027-01-14"))
    assert e is not None and "anonymous" not in e.answers             # stale field ignored, not an answer
    r = kid.get(f"/fill/{w['sk'].id}")
    assert r.context["alert_title"] == "Tu as rempli ce questionnaire le jeudi 14.01 à 11:30."
    assert fr("c5u.st_back") in r.text
    r = kid.get("/student")
    assert r.context["cards"][0]["due"] == fr("c5u.st_editable_today")
    # the student can edit his answer of the day (no delete link on his pages)
    assert kid.get(f"/entries/{e.id}/edit").status_code == 200
    assert kid.get(f"/entries/{e.id}/delete").status_code == 403


# --------------------------------------------------------------------------- reader (40–47, 64, 82–85)

def test_reader_entries(w, new_client, login):
    rd = client_for(new_client, login, MORGAN)
    assert rd.get("/reader").headers["location"] == "/reader/entries"
    r = rd.get("/reader/entries")
    assert r.status_code == 200
    names = [g["author"].name for g in r.context["groups"]]
    assert names == ["Enseignant(e) · Mathématiques", "Auto-évaluation (élève)", "Sam Lee"]
    assert "Jordan" not in r.text and JORDAN not in r.text and "Alex Martin" not in r.text.replace("Alex Martin, 4ème", "")
    assert "Dispute pendant la récréation." in r.text                 # free text visible to readers
    assert "Secret" not in r.text and "Brouillon secret" not in r.text  # draft campaign never visible
    assert fr("c5u.r_all_campaigns", n=2) in r.text and fr("c5u.r_access", n=2) not in r.text
    assert "export" not in r.text.lower() and "Modifier" not in r.text
    student = r.context["groups"][1]
    assert student["sub"] == "Auto-évaluation 2e trimestre"
    # author filter: anonymous label is selectable but never resolves to the name
    keys = dict(r.context["authors"])
    anon_key = next(k for k, v in keys.items() if v.startswith("Enseignant(e)"))
    r = rd.get("/reader/entries", params={"author": anon_key})
    assert [g["author"].name for g in r.context["groups"]] == ["Enseignant(e) · Mathématiques"]
    # campaign + stage + dates
    r = rd.get("/reader/entries", params={"campaign": w["camp"].id, "stage": w["s2"].id,
                                          "from": "2027-01-09", "to": "2027-01-14"})
    assert r.context["total"] == 1
    assert rd.get("/reader/entries", params={"campaign": w["draft"].id}).status_code == 404
    assert rd.get("/reader/entries", params={"stage": w["sd"].id}).status_code == 404
    assert rd.get("/reader/entries", params={"campaign": w["camp"].id, "stage": w["sk"].id}).status_code == 404


def test_reader_calendar_and_charts(w, new_client, login):
    rd = client_for(new_client, login, MORGAN)
    r = rd.get("/reader/calendar")
    assert r.status_code == 200 and r.context["c"].id == w["camp"].id   # running, non-legacy first
    assert r.context["ft"]["stage"].id == w["s2"].id                     # current stage
    rows = [x["name"] for x in r.context["ft"]["rows"]]
    assert "Enseignant(e)" in rows and "Jordan Kim" not in rows
    assert "Jordan" not in r.text
    assert 'name="campaign"' in r.text and fr("c5u.r_show") in r.text    # switcher (2 campaigns)
    assert 'id="tl-t"' in r.text and 'class="reader7-mobile-timeline"' in r.text
    r = rd.get("/reader/calendar", params={"campaign": w["camp"].id, "stage": w["s1"].id})
    assert r.context["ft"]["stage"].id == w["s1"].id
    assert rd.get("/reader/calendar", params={"campaign": w["camp"].id, "stage": w["sk"].id}).status_code == 404
    assert rd.get("/reader/calendar", params={"campaign": w["draft"].id}).status_code == 404
    assert rd.get("/reader/calendar", params={"campaign": "abc"}).status_code == 404
    r = rd.get("/reader/charts", params={"campaign": w["camp"].id})
    assert r.status_code == 200 and r.context["charts"]
    who = [x["label"] for x in r.context["fl"]["who"]]
    assert who == ["Robin Taylor", "Sam Lee"]                         # anonymous teacher not selectable
    r = rd.get("/reader/charts", params={"campaign": w["camp"].id, "who": r.context["fl"]["who"][0]["user_id"]})
    assert r.status_code == 200 and r.context["note"].startswith(fr("c5u.r_note_one"))
    r = rd.get("/reader/charts", params={"campaign": w["auto"].id, "gran": "day"})
    assert r.status_code == 200 and r.context["student_only"] and r.context["note"].startswith(fr("c5u.r_note_day"))
    assert 'aria-current="page">Dynamique</a>' in r.text
    assert f'href="/reader/calendar?campaign={w["auto"].id}"' in r.text


def test_reader_charts_refuses_anonymous_teacher(w, new_client, login, db):
    from tests.conftest import user_by_email
    rd = client_for(new_client, login, MORGAN)
    jordan = user_by_email(db, JORDAN)
    assert rd.get("/reader/charts", params={"campaign": w["camp"].id, "who": jordan.id}).status_code == 404


def test_reader_without_campaigns(w, new_client, login):
    from tests.helpers_user5 import OTHER_READER
    rd = client_for(new_client, login, OTHER_READER)
    for p in ("/reader/entries", "/reader/calendar", "/reader/charts"):
        r = rd.get(p)
        assert r.status_code == 200 and fr("c5u.r_none").replace("'", "&#39;") in r.text, p
    assert rd.get("/reader/calendar", params={"campaign": w["camp"].id}).status_code == 404


# --------------------------------------------------------------------------- Mon compte (61)

def test_account_preferences(w, new_client, login, db):
    sam = client_for(new_client, login, SAM)
    r = sam.get("/auth/account")
    assert fr("c5u.prefs_h") in r.text and 'action="/account/preferences"' in r.text
    assert r.text.index(fr("c5u.prefs_h")) > r.text.index("acc-grid")
    r = sam.post("/account/preferences", data={"csrf_token": csrf(sam), "default_subject_id": str(w["maths"].id),
                                                 "anonymous_default": "1"})
    assert r.status_code == 303 and r.headers["location"] == "/auth/account?prefs=saved"
    db.expire_all()
    p = db.get(AccountPref, SAM)
    assert p.default_subject_id is None and p.anonymous_default is True
    r = sam.get("/auth/account?prefs=saved")
    assert fr("c5u.prefs_saved") in r.text and "Enseignant(e)" in r.text
    assert "S&#39;applique à toutes vos entrées, passées et futures." in r.text
    assert "Matière par défaut" not in r.text and 'name="default_subject_id"' not in r.text
    r = sam.post("/account/preferences", data={"csrf_token": csrf(sam), "default_subject_id": "999999"})
    assert r.headers["location"] == "/auth/account?prefs=saved"
    db.expire_all()
    assert db.get(AccountPref, SAM).default_subject_id is None
    r = sam.post("/account/preferences", data={"csrf_token": csrf(sam), "default_subject_id": ""})
    db.expire_all()
    p = db.get(AccountPref, SAM)
    assert p.default_subject_id is None and p.anonymous_default is False
    assert sam.post("/account/preferences", data={"default_subject_id": ""}).status_code == 403   # CSRF
    # readers / students: no card, no endpoint
    for email in (MORGAN, KID):
        c = client_for(new_client, login, email)
        assert fr("c5u.prefs_h") not in c.get("/auth/account").text
        assert c.post("/account/preferences", data={"csrf_token": csrf(c)}).status_code == 403


# --------------------------------------------------------------------------- privacy (R5.7)

@pytest.mark.parametrize("code", ["fr", "lt", "en"])
def test_privacy_round5(client, code):
    cat = client.app.state.translations.catalogs[code]
    client.cookies.set("lang", code)
    text = client.get("/privacy").text
    from markupsafe import escape
    for k in ("r7e.privacy.controller", "r7e.privacy.data", "r7e.privacy.access",
              "r7e.privacy.parent", "r7e.privacy.anon", "r7e.privacy.student",
              "r7e.privacy.questionnaires", "r7e.privacy.retention"):
        expected = cat[k].format(contact=client.app.state.settings.contact_email)
        assert str(escape(expected)) in text, k


def test_package_static_answers_head(client):
    """baltcore-auth v0.1.1 (R5.8): HEAD on /auth/static/* (was 405)."""
    get, head = client.get("/auth/static/auth.css"), client.head("/auth/static/auth.css")
    assert get.status_code == head.status_code == 200 and head.content == b""
    assert head.headers["content-length"] == str(len(get.content))


# --------------------------------------------------------------------------- fill time estimate / final thanks

def test_fill_minutes_estimate():
    from app.routes_user5 import fill_minutes
    assert [fill_minutes(n) for n in (0, 1, 3, 4, 6, 7, 30)] == [1, 1, 1, 2, 2, 3, 10]


def test_student_button_counts_visible_questions(w, new_client, login, db):
    from app.db import Question
    for i in range(5):
        db.add(Question(key=f"extra{i}", type="scale", min=1, max=5, position=10 + i, hidden=i == 4,
                        labels={"fr": f"Q{i}", "lt": "", "en": ""}, stage_id=w["sk"].id))
    db.commit()
    kid = client_for(new_client, login, KID)
    (card,) = kid.get("/student").context["cards"]
    assert card["btn"]["label"] == "Remplir · ~2 min"            # 6 visible questions × 20 s
    kid.cookies.set("lang", "en")
    assert kid.get("/student").context["cards"][0]["btn"]["label"] == "Fill in · ~2 min"


def finish(db, c, end_offset_days):
    """Move campaign ``c`` so that it ended ``end_offset_days`` before today (14.01.2027) and is finished."""
    from datetime import date, timedelta
    from app import campaigns as C
    end = date(2027, 1, 14) - timedelta(days=end_offset_days)
    sts = C.ordered_stages(c)
    shift = end - sts[-1].end_date
    c.start_date += shift
    for st in sts:
        st.end_date += shift
    c.status = "finished"
    c.final_thanks = {"fr": "Merci à toutes et à tous.\n\nVos observations nous aident beaucoup.",
                      "lt": "Ačiū visiems.", "en": ""}
    db.commit()


def test_final_thanks_on_teacher_and_student_home(w, new_client, login, db):
    finish(db, w["camp"], 3)
    finish(db, w["auto"], 30)
    sam = client_for(new_client, login, SAM)
    r = sam.get("/entries")
    (x,) = r.context["thanks"]
    assert x["name"] == "Suivi 2e trimestre" and x["end"] == "11.01.2027"
    assert x["text"] == ["Merci à toutes et à tous.", "Vos observations nous aident beaucoup."]
    assert "Projet terminé le 11.01.2027" in r.text and "thanks-card" in r.text
    sam.cookies.set("lang", "lt")
    assert sam.get("/entries").context["thanks"][0]["text"] == ["Ačiū visiems."]
    kid = client_for(new_client, login, KID)
    r = kid.get("/student")
    assert [x["name"] for x in r.context["thanks"]] == ["Auto-évaluation 2e trimestre"]   # 30 days: still shown
    # not a respondent of the student campaign → no thanks for teachers; the student does not see the teachers'
    assert all(x["name"] != "Auto-évaluation 2e trimestre" for x in sam.get("/entries").context["thanks"])
    assert all(x["name"] != "Suivi 2e trimestre" for x in r.context["thanks"])
    # readers have no home cards at all
    assert "thanks-card" not in client_for(new_client, login, MORGAN).get("/reader/entries").text


def test_final_thanks_hidden_after_30_days_or_without_text(w, new_client, login, db):
    finish(db, w["camp"], 31)
    sam = client_for(new_client, login, SAM)
    assert sam.get("/entries").context["thanks"] == []
    finish(db, w["camp"], 0)
    w["camp"].final_thanks = {"fr": "", "lt": "", "en": ""}
    db.commit()
    assert sam.get("/entries").context["thanks"] == []


def test_mobile_timeline_wide_label_for_anonymous(w, new_client, login):
    rd = client_for(new_client, login, MORGAN)
    r = rd.get(f"/reader/calendar?campaign={w['camp'].id}")
    assert r.context["tl_m"]["label_w"] == 128 and r.context["tl"]["label_w"] == 176
    r = rd.get(f"/reader/calendar?campaign={w['auto'].id}")    # "Auto-évaluation (élève)" also > 16 chars
    assert r.context["tl_m"]["label_w"] == 206


def test_no_anon_note_for_named_teacher_and_reader_without_times(w, new_client, login):
    sam = client_for(new_client, login, SAM)
    r = sam.get(f"/fill/{w['legacy'].id}")
    assert r.context["profile_anon"] is None and "anon-note" not in r.text
    rd = client_for(new_client, login, MORGAN)
    r = rd.get("/reader/entries")
    assert 'class="entry-time"' not in r.text
    for hm in ("15:20", "17:20", "14:55", "12:55", "19:44", "17:44"):  # saving times (UTC or local) never shown
        assert hm not in r.text
    r = rd.get(f"/reader/calendar?campaign={w['camp'].id}")
    for row in r.context["ft"]["rows"]:
        assert row["email"] is None and row["user_id"] is None
        for c in row["cells"]:
            assert c["when"] is None and c["entry_id"] is None and ":" not in (c["when_text"] or "")
    assert "17:20" not in r.text and "14:20" not in r.text
