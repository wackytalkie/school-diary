"""Questionnaire preview compatibility URLs and framing."""
from sqlalchemy import func, select

from app.db import Entry, NotifyLog, Question
from tests.conftest import VALID, csrf


def _post(client, data, token="auto"):
    payload = dict(data)
    if token == "auto":
        payload["csrf_token"] = csrf(client)
    elif token is not None:
        payload["csrf_token"] = token
    return client.post("/admin/questions/preview/frame", data=payload)


def legacy_sid(db):
    from app.campaigns import legacy_stage
    return legacy_stage(db).id


def test_preview_page_views(admin, db):
    """Round 5: the preview lives on the stage (Aperçu); the round-2 URL redirects to the Journal de suivi stage."""
    sid = legacy_sid(db)
    r = admin.get("/admin/questions/preview", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/admin/stages/{sid}/preview"
    r = admin.get(f"/admin/stages/{sid}/preview")
    assert r.status_code == 200 and r.context["view"] == "desktop"
    assert f'src="/admin/stages/{sid}/preview/frame"' in r.text
    assert f'href="/admin/stages/{sid}/preview?view=mobile"' in r.text
    r = admin.get(f"/admin/stages/{sid}/preview?view=mobile")
    assert r.context["view"] == "mobile" and 'width="390"' in r.text
    assert f'href="/admin/stages/{sid}/preview?view=desktop"' in r.text
    assert admin.get(f"/admin/stages/{sid}/preview?view=tablet").context["view"] == "desktop"
    assert admin.get("/admin/questions/preview?view=mobile", follow_redirects=False).headers["location"] \
        == f"/admin/stages/{sid}/preview?view=mobile"


def test_questions_page_links_to_preview(admin, db):
    sid = legacy_sid(db)
    assert f'href="/admin/stages/{sid}/preview"' in admin.get("/admin/questions", follow_redirects=True).text


def test_preview_admin_only(teacher, client):
    for path in ("/admin/questions/preview", "/admin/questions/preview/frame"):
        assert teacher.get(path).status_code == 403
        assert client.get(path, follow_redirects=False).status_code in (302, 303, 307)
    assert teacher.post("/admin/questions/preview/frame", data={"csrf_token": csrf(teacher)}).status_code == 403


def test_frame_may_be_framed_by_same_origin_only(admin):
    legacy = admin.get("/admin/questions/preview/frame")
    assert legacy.status_code == 303
    r = admin.get(legacy.headers["location"])
    assert r.status_code == 200
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in r.headers["content-security-policy"]
    # Every other page stays unframeable.
    other = admin.get("/admin/projects")
    assert other.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in other.headers["content-security-policy"]


def test_frame_shows_teacher_form_without_admin_navigation(admin, db):
    r = admin.get("/admin/questions/preview/frame", follow_redirects=True)
    assert r.context["mode"] == "preview"
    assert [q["id"] for q in r.context["questions"]] == ["mood", "incident", "context", "notes"]
    assert 'action="/admin/stages/' in r.text and '/preview/frame?role=teacher"' in r.text
    assert 'href="/admin/teachers"' not in r.text and 'action="/logout"' not in r.text
    # The frame's own links stay inside it (no <base target="_top">); brand/footer leave it (round 11).
    assert '<base target="_top">' not in r.text and 'class="brand" target="_top"' in r.text
    assert "Les réponses ne sont pas enregistrées" in r.text


def test_frame_hides_hidden_questions(admin, db):
    q = db.scalar(select(Question).where(Question.key == "notes"))
    q.hidden = True
    db.commit()
    ids = [x["id"] for x in admin.get(
        "/admin/questions/preview/frame", follow_redirects=True).context["questions"]]
    assert "notes" not in ids


def test_legacy_preview_post_redirects_to_real_frame(admin, db):
    r = _post(admin, {"mood": "9"})
    assert r.status_code == 303
    assert r.headers["location"] == f"/admin/stages/{legacy_sid(db)}/preview/frame"


def test_legacy_preview_post_saves_and_sends_nothing(admin, db):
    sent = []
    admin.app.state.mail_sender = lambda settings, msg: sent.append(msg)
    r = _post(admin, VALID)
    assert r.status_code == 303
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(Entry)) == 0
    assert db.scalar(select(func.count()).select_from(NotifyLog)) == 0
    assert sent == []


def test_preview_post_requires_csrf(admin):
    assert _post(admin, VALID, token=None).status_code == 403
    assert _post(admin, VALID, token="wrong").status_code == 403
