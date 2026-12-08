"""Round 5 access control of the non-admin pages (R5.9): teachers see only their own entries / assigned stages,
the student only his own, readers only granted non-draft campaigns, nobody but the admin reaches /admin;
anonymity in every non-admin view."""
from __future__ import annotations

import pytest

from tests.conftest import ADMIN, csrf
from tests.helpers_user5 import KID, JORDAN, SAM, ROBIN, MORGAN, build, client_for
from tests.reader_grants import revoke_reader


@pytest.fixture
def w(app, db, settings):
    return build(app, db, settings)


ADMIN_PATHS = ("/admin", "/admin/teachers", "/admin/settings", "/admin/projects", "/admin/export.csv",
               "/admin/export.xlsx")


@pytest.mark.parametrize("email", [SAM, KID, MORGAN])
def test_nobody_but_admin_reaches_admin(w, new_client, login, email):
    c = client_for(new_client, login, email)
    for p in ADMIN_PATHS:
        assert c.get(p).status_code in (403, 404), p
    assert c.get(f"/admin/projects/{w['camp'].id}").status_code in (403, 404)


def test_role_pages_matrix(w, new_client, login):
    t, s, r = (client_for(new_client, login, e) for e in (SAM, KID, MORGAN))
    a = client_for(new_client, login, ADMIN)
    for c, ok, forbidden in (
        (t, ["/entries", "/entries/new"], ["/student", "/reader/entries", "/reader/calendar", "/reader/charts"]),
        (s, ["/student", "/entries"], ["/entries/new", "/reader/entries", "/reader/calendar"]),
        (r, [f"/reader/entries?project={w['camp'].id}", f"/reader/calendar?campaign={w['camp'].id}", f"/reader/charts?campaign={w['camp'].id}"], ["/entries", "/entries/new", "/student",
                                                                         f"/fill/{w['s2'].id}"]),
        (a, [f"/reader/entries?project={w['camp'].id}", f"/reader/calendar?campaign={w['camp'].id}", f"/reader/charts?campaign={w['camp'].id}"],
         ["/entries", "/student", f"/fill/{w['s2'].id}"]),
    ):
        for p in ok:
            assert c.get(p).status_code == 200, p
        for p in forbidden:
            assert c.get(p).status_code == 403, p
    anon = new_client()
    for p in ("/entries", "/student", "/reader/entries", f"/fill/{w['s2'].id}", "/reader/charts"):
        res = anon.get(p)
        assert res.status_code == 303 and res.headers["location"] == "/", p
    assert anon.post("/account/preferences", data={}).status_code in (303, 403)


def test_teacher_sees_only_own_entries(w, new_client, login):
    jordan = client_for(new_client, login, JORDAN)
    r = jordan.get("/entries")
    ids = {v.id for _, vs in r.context["days"] for v in vs}
    assert ids == {w["e"]["jordan_w01"].id}
    assert "Très bonne participation." not in r.text and "J&#39;ai eu 16" not in r.text
    # other people's entries: 404 for view / edit / update / delete
    for eid in (w["e"]["sam_w02"].id, w["e"]["kid_0113"].id):
        assert jordan.get(f"/entries/{eid}/edit").status_code == 404
        assert jordan.post(f"/entries/{eid}", data={"csrf_token": csrf(jordan), "humeur": "1"}).status_code == 404
        assert jordan.post(f"/entries/{eid}/delete", data={"csrf_token": csrf(jordan)}).status_code == 404
    # stages of the student / not assigned / draft
    for sid in (w["sk"].id, w["sd"].id):
        assert jordan.get(f"/fill/{sid}").status_code in (403, 404)
    robin = client_for(new_client, login, ROBIN)
    r = robin.get("/entries")
    assert all(v.stage_id != w["s2"].id for _, views in r.context["days"] for v in views)


def test_student_sees_only_own(w, new_client, login):
    kid = client_for(new_client, login, KID)
    r = kid.get("/student")
    titles = [card["title"] for group in r.context["groups"] for card in group["cards"]]
    assert titles == ["Mon auto-évaluation"]
    assert "Plus tard" not in r.text                                    # draft stage assigned to him
    for sid in (w["s2"].id, w["legacy"].id, w["sd"].id):
        assert kid.get(f"/fill/{sid}").status_code in (403, 404)
    assert kid.get(f"/entries/{w['e']['sam_w02'].id}/edit").status_code == 404


def test_reader_never_sees_names_of_anonymous_or_student(w, new_client, login):
    rd = client_for(new_client, login, MORGAN)
    for p in ("/reader/entries", f"/reader/calendar?campaign={w['camp'].id}",
              f"/reader/calendar?campaign={w['camp'].id}&stage={w['s1'].id}",
              f"/reader/charts?campaign={w['camp'].id}", f"/reader/calendar?campaign={w['auto'].id}",
              f"/reader/charts?campaign={w['auto'].id}", f"/reader/entries?campaign={w['auto'].id}"):
        text = rd.get(p).text
        assert "Jordan" not in text and JORDAN not in text, p
        assert "alex@" not in text and ">Alex Martin<" not in text, p
    text = rd.get(f"/reader/calendar?campaign={w['auto'].id}").text
    assert "Auto-évaluation (élève)" in text


def test_reader_only_granted_non_draft_campaigns(w, new_client, login, db, settings):
    rd = client_for(new_client, login, MORGAN)
    assert rd.get(f"/reader/entries?campaign={w['draft'].id}").status_code == 403
    revoke_reader(db, w["auto"], MORGAN)
    db.commit()
    assert rd.get(f"/reader/calendar?campaign={w['auto'].id}").status_code == 403
    assert rd.get(f"/reader/entries?campaign={w['auto'].id}").status_code == 403
    r = rd.get("/reader/entries")
    assert {view.author.kind for view in r.context["views"]} == {"anon", "person"}
    # the draft becomes visible once it is scheduled
    w["draft"].status = "scheduled"
    db.commit()
    assert rd.get(f"/reader/entries?campaign={w['draft'].id}").status_code == 200


def test_csrf_required_on_user_posts(w, new_client, login):
    jordan = client_for(new_client, login, JORDAN)
    assert jordan.post(f"/fill/{w['s2'].id}", data={"humeur": "3", "devoirs": "yes"}).status_code == 403
    assert jordan.post(f"/fill/{w['s2'].id}", data={"humeur": "3", "devoirs": "yes",
                                                   "csrf_token": "bad"}).status_code == 403
    assert jordan.post("/account/preferences", data={"csrf_token": "bad"}).status_code == 403


def test_notification_mail_after_fill_keeps_anonymity(w, new_client, login, app, db, monkeypatch):
    """POST /fill queues the new-entry notification (SPEC 18) for the new entry; the mail hides the anonymous
    author (R5.7)."""
    from app import mailer, qstore
    from app.db import ProjectNotifyRecipient
    db.add(ProjectNotifyRecipient(project_id=w["camp"].id,
                                  email="parent@mail.demo.edu", lang="fr"))
    db.commit()
    calls = []
    monkeypatch.setattr(mailer, "notify_new_entry", lambda *a: calls.append(a))
    jordan = client_for(new_client, login, JORDAN)
    r = jordan.post(f"/fill/{w['s2'].id}", data={"csrf_token": csrf(jordan), "humeur": "3", "devoirs": "yes",
                                                "anonymous": "1", "anonymous_shown": "1"})
    assert r.status_code == 303 and len(calls) == 1
    entry_id = calls[0][-1]
    monkeypatch.undo()
    sent = []
    s = app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="diary@example.org")
    mailer.notify_new_entry(app.state.sessionmaker, s, app.state.translations, lambda _s, m: sent.append(m),
                            qstore.load_all, entry_id)
    (msg,) = sent
    body = msg.get_body(("plain",)).get_content()
    assert "Jordan" not in body and "Jordan" not in msg["Subject"]
    assert "Enseignant(e)" in msg["Subject"] and "Mathématiques" not in msg["Subject"]
