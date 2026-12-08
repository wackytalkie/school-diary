"""Round 6 access matrix of the non-admin pages: parent without / with one grant, anonymity and absence-category
visibility, teachers never see parents' answers, nobody but the admin reaches /admin."""
from __future__ import annotations

import pytest

from tests.conftest import csrf
from tests.helpers_user5 import KID, JORDAN, SAM, MORGAN, client_for
from tests.helpers_user6 import PARENT, PARENT2, build, login_as

ADMIN_PATHS = ("/admin", "/admin/projects", "/admin/teachers", "/admin/absences", "/admin/settings",
               "/admin/export.csv")


@pytest.mark.parametrize("grant", [False, True])
def test_parent_matrix(app, db, settings, new_client, grant):
    w = build(app, db, settings, grant=grant)
    p = login_as(new_client(), db, PARENT)
    for path in ADMIN_PATHS:
        assert p.get(path).status_code in (403, 404), path
    for path in ("/entries/new", "/student"):
        assert p.get(path).status_code == 403, path
    assert p.get("/entries").status_code == 200
    assert p.get("/parent").status_code == 200 and p.get("/absences").status_code == 200
    # stages she does not answer, the draft, the student's stage
    for sid in (w["s1"].id, w["sk"].id, w["sd"].id, w["legacy"].id):
        assert p.get(f"/fill/{sid}").status_code in (403, 404), sid
    # other people's entries are never editable
    for e in (w["e"]["sam_w02"], w["e"]["kid_0113"]):
        assert p.get(f"/entries/{e.id}/edit").status_code == 404
    reading = [p.get(x).status_code for x in (
        f"/reader/entries?project={w['camp'].id}", f"/reader/calendar?campaign={w['camp'].id}",
        f"/reader/charts?campaign={w['camp'].id}")]
    if grant:
        assert reading == [200, 200, 200]
        assert p.get(f"/reader/calendar?campaign={w['auto'].id}").status_code == 403
        assert p.get(f"/reader/calendar?campaign={w['draft'].id}").status_code == 403
    else:
        assert reading == [403, 403, 403]


def test_second_parent_sees_only_own_answers(app, db, settings, new_client):
    w = build(app, db, settings)
    from tests.helpers5 import entry
    from datetime import datetime
    from app.db import StageRespondent
    w["s2"].respondents.append(StageRespondent(stage_id=w["s2"].id, email=PARENT2, added_at=datetime(2026, 12, 1)))
    db.commit()
    other = entry(db, PARENT2, w["s2"], "2027-W01", {"humeur": 1}, created=datetime(2027, 1, 9, 10))
    p = login_as(new_client(), db, PARENT)
    r = p.get("/entries")
    ids = {v.id for _, vs in r.context["days"] for v in vs}
    assert other.id not in ids and w["e"]["parent_w01"].id in ids
    assert p.get(f"/entries/{other.id}/edit").status_code == 404


def test_teachers_and_student_never_see_parent_answers(app, db, settings, new_client, login):
    w = build(app, db, settings)
    for email in (SAM, JORDAN):
        c = client_for(new_client, login, email)
        text = c.get("/entries").text
        assert "Fatigué après la rentrée." not in text and "Taylor" not in text
        assert c.get(f"/entries/{w['e']['parent_w01'].id}/edit").status_code in (403, 404)
    kid = client_for(new_client, login, KID)
    assert "Fatigué après la rentrée." not in kid.get("/student").text


def test_reader_sees_parent_signed_and_no_category(app, db, settings, new_client, login):
    w = build(app, db, settings)
    rd = client_for(new_client, login, MORGAN)
    r = rd.get(f"/reader/entries?project={w['camp'].id}&range=all")
    names = [view.author.name for view in r.context["views"]]
    assert "Taylor Morgan · Parent" in names and "Fatigué après la rentrée." in r.text
    for path in (f"/reader/entries?project={w['camp'].id}&range=all", f"/reader/calendar?campaign={w['camp'].id}",
                 f"/reader/charts?campaign={w['camp'].id}", f"/reader/calendar?campaign={w['auto'].id}"):
        text = rd.get(path).text
        assert "Maladie" not in text and "Jordan" not in text and "taylor.l@gmail.com" not in text, path


def test_parent_reading_keeps_anonymity(app, db, settings, new_client):
    w = build(app, db, settings)
    p = login_as(new_client(), db, PARENT)
    for path in ("/reader/entries", "/reader/calendar", "/reader/charts"):
        text = p.get(path).text
        assert "Jordan" not in text and "jordan@school.demo.edu" not in text, path
    r = p.get("/reader/charts", params={"campaign": w["camp"].id})
    assert "Jordan Kim" not in r.text
    from tests.conftest import user_by_email
    jordan = user_by_email(db, JORDAN)
    assert "Jordan Kim" not in p.get("/reader/charts", params={
        "campaign": w["camp"].id, "who": jordan.id}).text


def test_parent_posts_need_csrf(app, db, settings, new_client):
    w = build(app, db, settings)
    p = login_as(new_client(), db, PARENT)
    assert p.post(f"/fill/{w['s2'].id}", data={"humeur": "3", "devoirs": "yes"}).status_code == 403
    assert p.post("/absences", data={"start": "2027-02-01", "end": "2027-02-01", "category": "autre"}).status_code == 403
