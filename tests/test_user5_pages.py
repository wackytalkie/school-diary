"""Round 5 user pages (agent C): teacher home / stage form / edit (34–39, 58–60), student (71–76),
reader Entrées / Calendrier / Dynamique (40–47, 64, 82–85), Mon compte Préférences (61), privacy (R5.7)."""
from __future__ import annotations

import json
from datetime import date, datetime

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
    for p in ("/entries", "/entries/new", f"/fill/{w['s2'].id}", f"/entries/{w['e']['sam_s1'].id}/view",
              f"/entries/{w['e']['sam_w02'].id}/edit", "/auth/account"):
        r = t.get(p)
        assert r.status_code == 200, (p, r.text[:2000])
    s = client_for(new_client, login, KID)
    for p in ("/student", f"/fill/{w['sk'].id}"):
        assert s.get(p).status_code == 200, p
    rd = client_for(new_client, login, MORGAN)
    for p in (f"/reader/entries?project={w['camp'].id}", f"/reader/calendar?campaign={w['camp'].id}", f"/reader/charts?campaign={w['camp'].id}", f"/reader/calendar?campaign={w['auto'].id}",
              f"/reader/charts?campaign={w['auto'].id}&gran=day"):
        r = rd.get(p)
        assert r.status_code == 200, (p, r.text[:3000])


# --------------------------------------------------------------------------- teacher home (34–39)

def test_teacher_home_due_and_filled(w, new_client, login):
    jordan = client_for(new_client, login, JORDAN)
    r = jordan.get(f"/fill?project={w['camp'].id}")
    cards = {c["title"]: c for group in r.context["groups"] for c in group["cards"]}
    sh = cards["Suivi hebdomadaire"]
    assert sh["state"] == "due" and sh["total"] == 4
    assert sh["href"] == f"/fill/{w['s2'].id}"
    sam = client_for(new_client, login, SAM)
    r = sam.get(f"/fill?project={w['camp'].id}")
    sh = {c["title"]: c for group in r.context["groups"] for c in group["cards"]}["Suivi hebdomadaire"]
    assert sh["state"] == "filled" and sh["entry_id"] == w["e"]["sam_w02"].id
    history = sam.get("/entries")
    assert {v.id for _, rows in history.context["days"] for v in rows} >= {
        w["e"]["sam_s1"].id, w["e"]["sam_w02"].id}


def test_teacher_history_editable_and_closed(w, new_client, login):
    sam = client_for(new_client, login, SAM)
    r = sam.get("/entries")
    views = {v.id: v for _, vs in r.context["days"] for v in vs}
    assert views[w["e"]["sam_w02"].id].editable and not views[w["e"]["sam_w01"].id].editable
    assert sam.get(f'/entries/{w["e"]["sam_w02"].id}/edit').status_code == 200
    assert sam.get(f'/entries/{w["e"]["sam_w01"].id}/edit').status_code == 403
    assert views[w["e"]["sam_w02"].id].badge == "Suivi hebdomadaire · S2"
    # closed period: the update is refused too
    r = sam.post(f"/entries/{w['e']['sam_w01'].id}", data={"csrf_token": csrf(sam), "humeur": "1",
                                                               "devoirs": "no"})
    assert r.status_code == 403


def test_tabs_teacher(w, new_client, login):
    sam = client_for(new_client, login, SAM)
    r = sam.get("/entries/new")
    assert r.status_code == 200 and r.context["nav_active"] == "fill"
    assert 'href="/fill" class="tab" aria-current="page">Aujourd’hui' in r.text
    assert '/entries/new" class="tab"' not in r.text
    assert r.context["action"] == f"/fill/{w['legacy'].id}"
    r = sam.get(f"/fill/{w['s2'].id}")
    assert (f'href="/fill?project={w["camp"].id}" class="tab" '
            'aria-current="page">Aujourd’hui') in r.text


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
    assert r.context["title"] == "Suivi hebdomadaire"
    assert {q["id"] for section in r.context["sections"] for q in section["raw"]} == {
        "humeur", "devoirs", "ambiance", "commentaire"}
    # validation → 422, submitted values kept
    r = jordan.post(url, data={"csrf_token": csrf(jordan), "commentaire": "x"})
    assert r.status_code == 422 and r.context["review_errors"]
    assert r.context["stored"]["commentaire"] == "x"
    r = jordan.post(url, data={"csrf_token": csrf(jordan), **answers_w(), "anonymous": "1", "anonymous_shown": "1"})
    assert r.status_code == 303 and r.headers["location"] == "/fill"
    db.expire_all()
    from tests.conftest import user_by_email
    # no explicit choice → a day questionnaire for today (round 12)
    e = db.scalar(select(Entry).where(Entry.stage_id == w["s2"].id, Entry.period_key == "2027-01-14",
                                      Entry.user_id == user_by_email(db, JORDAN).id))
    assert e.answers["humeur"] == 3                    # per-entry anonymity removed (profile setting only)
    assert e.observed_on == date(2027, 1, 14)
    r = jordan.get(f"{url}?period=2027-01-14")
    assert r.status_code == 200 and r.context["entry"].id == e.id
    # the plain link offers another day or the summary of the week
    r = jordan.get(url)
    assert r.status_code == 200 and r.context["mode"] == "new" and r.context["period_key"] == "2027-W02"
    # second answer for the same day → the one already sent, nothing new stored
    r = jordan.post(url, data={"csrf_token": csrf(jordan), **answers_w(), "period": "2027-01-14"})
    assert r.status_code == 303 and r.headers["location"] == f"/entries/{e.id}/view"
    db.expire_all()
    assert db.scalars(select(Entry.period_key).where(
        Entry.stage_id == w["s2"].id, Entry.user_id == user_by_email(db, JORDAN).id,
        Entry.period_key.in_(["2027-01-14", "2027-W02"]))).all() == ["2027-01-14"]
    r = jordan.get(f"/entries/{e.id}/edit")
    assert r.status_code == 200 and r.context["mode"] == "edit"
    r = jordan.post(f"/entries/{e.id}", data={"csrf_token": csrf(jordan), **answers_w(humeur="5"),
                                             "anonymous_shown": "1", "action": "save", "section": "1"})
    assert r.status_code == 303 and r.headers["location"].startswith(f"/entries/{e.id}/saved")
    db.expire_all()
    e = db.get(Entry, e.id)
    assert e.answers["humeur"] == 5


def test_fill_not_assigned_and_draft_are_404(w, new_client, login):
    robin = client_for(new_client, login, ROBIN)
    assert robin.get(f"/fill/{w['s2'].id}").status_code == 403
    r = robin.post(f"/fill/{w['s2'].id}", data={"csrf_token": csrf(robin), **answers_w()})
    assert r.status_code == 403
    sam = client_for(new_client, login, SAM)
    assert sam.get(f"/fill/{w['sd'].id}").status_code == 404          # draft campaign
    assert sam.get("/fill/999999").status_code == 404
    assert sam.get("/fill/99999999999999999999").status_code in (404, 422)


def test_fill_upcoming_and_closed_views(w, new_client, login):
    sam = client_for(new_client, login, SAM)
    r = sam.get(f"/fill/{w['s3'].id}")
    assert r.status_code == 403
    r = sam.post(f"/fill/{w['s3'].id}", data={"csrf_token": csrf(sam), "bilan": "x"})
    assert r.status_code == 403
    r = sam.get(f"/entries/{w['e']['sam_s1'].id}/view")
    assert r.status_code == 200 and len(r.context["answers"]) == 1
    assert not r.context["editable"] and "/edit" not in r.text
    jordan = client_for(new_client, login, JORDAN)
    r = jordan.get(f"/fill/{w['s1'].id}")
    assert r.status_code == 403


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
    assert 'name="obs_c" value="bav" checked' in r.text


# --------------------------------------------------------------------------- student (71–76)

def test_student_home_and_form(w, new_client, login, db):
    kid = client_for(new_client, login, KID)
    r = kid.get("/student")
    assert r.status_code == 200
    assert "Bonjour Alex" in r.text
    (card,) = [card for group in r.context["groups"] for card in group["cards"]]
    assert card["total"] == 2 and card["minutes"] == 1
    assert [d["done"] for d in r.context["week"]] == [True, False, True, False, False]
    assert 'href="/fill" class="tab" aria-current="page">Aujourd’hui' in r.text and "/entries/new" not in r.text
    r = kid.get(f"/fill/{w['sk'].id}")
    assert r.status_code == 200 and r.context["title"] == "Mon auto-évaluation"
    r = kid.post(f"/fill/{w['sk'].id}", data={"csrf_token": csrf(kid), "feel": "4", "anonymous": "1"})
    assert r.status_code == 303
    db.expire_all()
    e = db.scalar(select(Entry).where(Entry.stage_id == w["sk"].id, Entry.period_key == "2027-01-14"))
    assert e is not None and "anonymous" not in e.answers             # stale field ignored, not an answer
    r = kid.get(f"/fill/{w['sk'].id}")
    assert r.context["entry"].id == e.id
    r = kid.get("/student")
    assert [card for group in r.context["groups"] for card in group["cards"]][0]["entry_id"] == e.id
    # the student can edit his answer of the day (no delete link on his pages)
    assert kid.get(f"/entries/{e.id}/edit").status_code == 200
    assert kid.get(f"/entries/{e.id}/delete").status_code == 403


# --------------------------------------------------------------------------- reader (40–47, 64, 82–85)

def test_reader_entries(w, new_client, login):
    rd = client_for(new_client, login, MORGAN)
    assert rd.get("/reader", follow_redirects=False).headers["location"] == "/projects"
    r = rd.get(f"/reader/entries?project={w['camp'].id}&range=all")
    assert r.status_code == 200
    names = [view.author.name for view in r.context["views"]]
    assert "Enseignant(e) · Mathématiques" in names and "Sam Lee" in names
    assert "Jordan" not in r.text and JORDAN not in r.text and "Alex Martin" not in r.text.replace("Alex Martin, 4ème", "")
    assert "Dispute pendant la récréation." in r.text                 # free text visible to readers
    assert all(view.entry.stage_id != w["sd"].id for view in r.context["views"])
    assert "/reader/entries.csv?project=" in r.text and "Modifier" not in r.text
    r = rd.get("/reader/entries", params={"project": w["camp"].id, "stage": w["s2"].id,
                                          "role": "teacher", "range": "all"})
    assert r.context["total"] == 3
    assert rd.get("/reader/entries", params={"project": w["draft"].id}).status_code == 403
    assert rd.get("/reader/entries", params={"project": w["camp"].id,
                                              "stage": w["sk"].id}).status_code == 403


def test_reader_calendar_and_charts(w, new_client, login):
    rd = client_for(new_client, login, MORGAN)
    r = rd.get("/reader/calendar", params={"campaign": w["camp"].id})
    assert r.status_code == 200 and r.context["c"].id == w["camp"].id   # running, non-legacy first
    assert r.context["ft"]["stage"].id == w["s2"].id                     # current stage
    rows = [x["name"] for x in r.context["ft"]["rows"]]
    assert "Enseignant(e)" in rows and "Jordan Kim" not in rows
    assert "Jordan" not in r.text
    assert r.context["c"].id == w["camp"].id
    assert "Jordan" not in r.text
    r = rd.get("/reader/calendar", params={"campaign": w["camp"].id, "stage": w["s1"].id})
    assert r.context["ft"]["stage"].id == w["s1"].id
    assert rd.get("/reader/calendar", params={"campaign": w["camp"].id, "stage": w["sk"].id}).status_code == 404
    assert rd.get("/reader/calendar", params={"campaign": w["draft"].id}).status_code == 403
    assert rd.get("/reader/calendar", params={"campaign": "abc"}).status_code == 404
    r = rd.get("/reader/charts", params={"campaign": w["camp"].id})
    assert r.status_code == 200 and r.context["reader_summary"]
    assert 'class="trends9-reader-signals"' in r.text
    assert 'class="card trends9-reader-included"' in r.text
    assert "Jordan Kim" not in r.text                                  # anonymous teacher remains hidden
    r = rd.get("/reader/charts", params={"campaign": w["auto"].id, "gran": "day"})
    assert r.status_code == 200 and r.context["reader_summary"]
    assert 'aria-current="page">Tendances</a>' in r.text
    assert f'href="/reader/calendar?project={w["auto"].id}"' in r.text


def test_reader_charts_refuses_anonymous_teacher(w, new_client, login, db):
    from tests.conftest import user_by_email
    rd = client_for(new_client, login, MORGAN)
    jordan = user_by_email(db, JORDAN)
    page = rd.get("/reader/charts", params={"campaign": w["camp"].id, "who": jordan.id})
    assert page.status_code == 200
    assert jordan.name not in page.text and 'name="who"' not in page.text


def test_reader_without_campaigns(w, new_client, login):
    from tests.helpers_user5 import OTHER_READER
    rd = client_for(new_client, login, OTHER_READER)
    assert rd.get("/reader/entries").status_code == 403
    assert rd.get("/reader/entries", params={"project": w["camp"].id}).status_code == 403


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


def test_package_static_answers_head(client):
    """baltcore-auth v0.1.1 (R5.8): HEAD on /auth/static/* (was 405)."""
    get, head = client.get("/auth/static/auth.css"), client.head("/auth/static/auth.css")
    assert get.status_code == head.status_code == 200 and head.content == b""
    assert head.headers["content-length"] == str(len(get.content))


# --------------------------------------------------------------------------- fill time estimate / finished projects

def test_teacher_card_estimate_counts_10_seconds_per_visible_question(w, new_client, login, db):
    """Today card estimate (routes_user9): ceil(n × 10 s / 60) for adults, 15 s for the student (next test)."""
    from app.db import Question
    for i in range(3):
        db.add(Question(key=f"teacher_extra{i}", type="scale", min=1, max=5, position=20 + i, hidden=i == 2,
                        labels={"fr": f"T{i}", "lt": "", "en": ""}, stage_id=w["s2"].id))
    db.commit()
    jordan = client_for(new_client, login, JORDAN)
    r = jordan.get(f"/fill?project={w['camp'].id}")
    card = {c["title"]: c for group in r.context["groups"] for c in group["cards"]}["Suivi hebdomadaire"]
    assert card["total"] == 6 and card["minutes"] == 1          # 60 s; at the student's 15 s it would be 2
    db.add(Question(key="teacher_extra3", type="scale", min=1, max=5, position=30,
                    labels={"fr": "T3", "lt": "", "en": ""}, stage_id=w["s2"].id))
    db.commit()
    card = {c["title"]: c for group in jordan.get(f"/fill?project={w['camp'].id}").context["groups"]
            for c in group["cards"]}["Suivi hebdomadaire"]
    assert card["total"] == 7 and card["minutes"] == 2          # 70 s rounds up


def test_student_button_counts_visible_questions(w, new_client, login, db):
    from app.db import Question
    for i in range(5):
        db.add(Question(key=f"extra{i}", type="scale", min=1, max=5, position=10 + i, hidden=i == 4,
                        labels={"fr": f"Q{i}", "lt": "", "en": ""}, stage_id=w["sk"].id))
    db.commit()
    kid = client_for(new_client, login, KID)
    (card,) = [card for group in kid.get("/student").context["groups"] for card in group["cards"]]
    assert card["minutes"] == 2
    kid.cookies.set("lang", "en")
    assert [card for group in kid.get("/student").context["groups"] for card in group["cards"]][0]["minutes"] == 2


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


def test_finished_projects_leave_no_today_cards_and_keep_history(w, new_client, login, db):
    finish(db, w["camp"], 3)
    finish(db, w["auto"], 30)
    sam = client_for(new_client, login, SAM)
    r = sam.get("/entries")
    assert w["e"]["sam_w02"].id in {v.id for _, rows in r.context["days"] for v in rows}
    assert sam.get(f"/fill?project={w['camp'].id}").context["groups"] == []
    kid = client_for(new_client, login, KID)
    r = kid.get("/student")
    assert r.context["groups"] == []
    # readers have no home cards at all
    assert "thanks-card" not in client_for(new_client, login, MORGAN).get("/reader/entries").text


def test_mobile_timeline_wide_label_for_anonymous(w, new_client, login):
    rd = client_for(new_client, login, MORGAN)
    r = rd.get(f"/reader/calendar?campaign={w['camp'].id}")
    assert r.context["tl_m"]["label_w"] == 128 and r.context["tl"]["label_w"] == 176
    r = rd.get(f"/reader/calendar?campaign={w['auto'].id}")    # "Auto-évaluation (élève)" also > 16 chars
    assert r.context["tl_m"]["label_w"] == 206


def test_no_anon_note_for_named_teacher_and_reader_without_times(w, new_client, login):
    sam = client_for(new_client, login, SAM)
    r = sam.get(f"/fill/{w['legacy'].id}")
    assert "anon-note" not in r.text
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
