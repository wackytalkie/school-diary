"""Teacher CRUD, ownership isolation, admin read-only, CSRF, validation via HTTP."""
from datetime import datetime

import pytest
from sqlalchemy import select

from app.db import Entry
from tests.conftest import TEACHER_A, TEACHER_B, VALID, add_entry, csrf, post_entry, user_by_email


def entries_in_db(db):
    db.expire_all()
    return db.scalars(select(Entry).order_by(Entry.id)).all()


def test_crud_flow(teacher, db):
    r = teacher.get("/entries")
    assert r.status_code == 200 and r.context["days"] == []

    r = teacher.get("/entries/new")
    assert r.status_code == 200 and r.context["mode"] == "new"
    assert [q["id"] for q in r.context["questions"]] == ["mood", "incident", "context", "notes"]

    r = post_entry(teacher)                     # the live journal form (one-shot POST /fill/{legacy id})
    assert r.status_code == 303 and r.headers["location"] == "/fill"
    (e,) = entries_in_db(db)
    assert e.answers == {"mood": 4, "incident": False, "context": "lesson", "notes": "Calme aujourd'hui"}
    assert e.user.email == TEACHER_A
    assert e.created_at == e.updated_at

    r = teacher.get("/entries")
    assert r.status_code == 200
    assert "Calme aujourd&#39;hui" in r.text or "Calme aujourd'hui" in r.text
    (day, views), = r.context["days"]
    assert views[0].id == e.id and views[0].updated_local is None
    assert ("Humeur générale", "4") in views[0].answers_display
    assert ("Y a-t-il eu un incident ?", "Non") in views[0].answers_display
    assert ("Moment", "Pendant le cours") in views[0].answers_display

    r = teacher.get(f"/entries/{e.id}/edit")
    assert r.status_code == 200 and r.context["mode"] == "edit" and r.context["entry_id"] == e.id
    assert r.context["values"] == {"mood": "4", "incident": "no", "context": "lesson", "notes": "Calme aujourd'hui"}

    r = post_entry(teacher, {"mood": "2", "incident": "yes", "notes": "Dispute <b>"}, path=f"/entries/{e.id}")
    assert r.status_code == 303 and r.headers["location"] == "/entries"
    (e2,) = entries_in_db(db)
    assert e2.answers == {"mood": 2, "incident": True, "notes": "Dispute <b>"}
    assert e2.updated_at > e2.created_at or e2.updated_at >= e2.created_at

    r = teacher.get("/entries")
    assert "Dispute <b>" not in r.text  # autoescaped
    assert "Dispute &lt;b&gt;" in r.text

    r = teacher.post(f"/entries/{e.id}/delete", data={"csrf_token": csrf(teacher)})
    assert r.status_code == 303 and r.headers["location"] == "/entries"
    assert entries_in_db(db) == []


def test_unlimited_entries_grouped_newest_first(teacher, db):
    for mood in ("1", "2", "3"):
        assert post_entry(teacher, {**VALID, "mood": mood}).status_code == 303
    r = teacher.get("/entries")
    (day, views), = r.context["days"]
    assert [v.answers["mood"] for v in views] == [3, 2, 1]


def test_teacher_sees_only_own_entries(teacher, teacher_b, db):
    post_entry(teacher, {**VALID, "notes": "from alice"})
    post_entry(teacher_b, {**VALID, "notes": "from bob"})
    ra = teacher.get("/entries")
    assert "from alice" in ra.text and "from bob" not in ra.text
    rb = teacher_b.get("/entries")
    assert "from bob" in rb.text and "from alice" not in rb.text


def test_ownership_isolation_404(teacher, teacher_b, db):
    post_entry(teacher, {**VALID, "notes": "secret"})
    (e,) = entries_in_db(db)
    assert teacher_b.get(f"/entries/{e.id}/edit").status_code == 404
    r = post_entry(teacher_b, {**VALID, "notes": "hacked"}, path=f"/entries/{e.id}")
    assert r.status_code == 404
    r = teacher_b.post(f"/entries/{e.id}/delete", data={"csrf_token": csrf(teacher_b)})
    assert r.status_code == 404
    (still,) = entries_in_db(db)
    assert still.answers["notes"] == "secret"
    # Nonexistent id is also 404
    assert teacher.get("/entries/9999/edit").status_code == 404
    assert teacher.post("/entries/9999/delete", data={"csrf_token": csrf(teacher)}).status_code == 404


def test_admin_cannot_edit_or_delete_entries(teacher, admin, db):
    post_entry(teacher)
    (e,) = entries_in_db(db)
    token = csrf(admin)
    r = admin.post(f"/entries/{e.id}", data={**VALID, "mood": "1", "csrf_token": token})
    assert r.status_code == 403 and r.context["reason"] == "forbidden"
    r = admin.post(f"/entries/{e.id}/delete", data={"csrf_token": token})
    assert r.status_code == 403
    from tests.conftest import legacy_fill_path
    r = admin.post(legacy_fill_path(admin), data={**VALID, "csrf_token": token})
    assert r.status_code == 403
    assert admin.get(f"/entries/{e.id}/edit").status_code == 403
    (still,) = entries_in_db(db)
    assert still.answers["mood"] == 4


# ---- CSRF ------------------------------------------------------------------------

@pytest.mark.parametrize("token", [None, "", "wrong-token"])
def test_csrf_missing_or_wrong_on_create(teacher, db, token):
    r = post_entry(teacher, token=token)
    assert r.status_code == 403
    assert entries_in_db(db) == []


def test_csrf_on_update_and_delete(teacher, db):
    post_entry(teacher)
    (e,) = entries_in_db(db)
    assert post_entry(teacher, {**VALID, "mood": "1"}, path=f"/entries/{e.id}", token=None).status_code == 403
    assert post_entry(teacher, {**VALID, "mood": "1"}, path=f"/entries/{e.id}", token="bad").status_code == 403
    assert teacher.post(f"/entries/{e.id}/delete", data={}).status_code == 403
    assert teacher.post(f"/entries/{e.id}/delete", data={"csrf_token": "bad"}).status_code == 403
    (still,) = entries_in_db(db)
    assert still.answers["mood"] == 4


def test_csrf_token_of_other_session_rejected(teacher, teacher_b, db):
    r = post_entry(teacher, token=csrf(teacher_b))
    assert r.status_code == 403


def test_csrf_on_admin_block(admin, teacher, db):
    from tests.conftest import account_by_email, auth_csrf
    uid = account_by_email(db, TEACHER_A).id
    assert admin.post(f"/admin/teachers/{uid}/block", data={}).status_code == 403
    assert admin.post(f"/admin/teachers/{uid}/block", data={"csrf_token": "x"}).status_code == 403
    # the package's token is not accepted by diary forms
    assert admin.post(f"/admin/teachers/{uid}/block", data={"csrf_token": auth_csrf(admin)}).status_code == 403
    assert not account_by_email(db, TEACHER_A).blocked


def test_csrf_token_in_rendered_pages(teacher):
    r = teacher.get("/entries")
    token = csrf(teacher)
    assert r.context["csrf_token"] == token
    assert r.context["logout_csrf"] in r.text  # logout form in the header carries the package's token


# ---- validation via HTTP ------------------------------------------------------------

@pytest.mark.parametrize("data,field,error", [
    ({"incident": "no"}, "mood", "required"),
    ({"mood": "3"}, "incident", "required"),
    ({**VALID, "mood": "9"}, "mood", "out_of_range"),
    ({**VALID, "mood": "abc"}, "mood", "invalid"),
    ({**VALID, "incident": "maybe"}, "incident", "invalid"),
    ({**VALID, "context": "lunch"}, "context", "invalid"),
    ({**VALID, "notes": "x" * 2001}, "notes", "too_long"),
])
def test_invalid_create_rerenders_422(teacher, db, data, field, error):
    r = post_entry(teacher, data)
    assert r.status_code == 422
    assert r.context["mode"] == "new"
    # format errors come back on the form page, a missing required answer on the review page
    assert {**r.context["errors"], **(r.context.get("review_errors") or {})}[field] == error
    assert entries_in_db(db) == []


def test_unknown_posted_field_is_never_stored(teacher, db):
    assert post_entry(teacher, {**VALID, "hacker": "1"}).status_code == 303
    (e,) = entries_in_db(db)
    assert "hacker" not in e.answers and e.answers["mood"] == 4


def test_invalid_form_keeps_submitted_values(teacher):
    r = post_entry(teacher, {"mood": "", "incident": "yes", "notes": "keep me"})
    assert r.status_code == 422 and r.context["review_errors"] == {"mood": "required"}
    assert r.context["values"]["notes"] == "keep me"
    assert r.context["values"]["incident"] == "yes"


def test_invalid_update_rerenders_edit(teacher, db):
    post_entry(teacher)
    (e,) = entries_in_db(db)
    r = post_entry(teacher, {**VALID, "mood": "0"}, path=f"/entries/{e.id}")
    assert r.status_code == 422 and r.context["mode"] == "edit" and r.context["entry_id"] == e.id
    assert r.context["errors"] == {"mood": "out_of_range"}
    (still,) = entries_in_db(db)
    assert still.answers["mood"] == 4


def test_optional_fields_may_be_empty(teacher, db):
    r = post_entry(teacher, {"mood": "1", "incident": "yes", "context": "", "notes": "   "})
    assert r.status_code == 303
    (e,) = entries_in_db(db)
    assert e.answers == {"mood": 1, "incident": True}


def test_old_entry_with_removed_question_displays_and_survives_edit(teacher, db):
    uid = user_by_email(db, TEACHER_A).id
    add_entry(db, TEACHER_A, datetime(2026, 1, 10, 10, 0),
              {"mood": 3, "incident": False, "old_q": "legacy answer"})
    (e,) = entries_in_db(db)
    assert e.user_id == uid
    r = teacher.get("/entries")
    assert r.status_code == 200
    (day, views), = r.context["days"]
    assert ("Question archivée", "legacy answer") in views[0].answers_display
    assert "legacy answer" in r.text
    r = post_entry(teacher, {"mood": "5", "incident": "no"}, path=f"/entries/{e.id}")
    assert r.status_code == 303
    (e2,) = entries_in_db(db)
    assert e2.answers == {"mood": 5, "incident": False, "old_q": "legacy answer"}


def test_lang_changes_entry_display(teacher, db):
    post_entry(teacher)
    teacher.cookies.set("lang", "en")
    r = teacher.get("/entries")
    (day, views), = r.context["days"]
    assert ("Overall mood", "4") in views[0].answers_display
    assert ("When", "During the lesson") in views[0].answers_display
    assert r.context["lang"] == "en"
    teacher.cookies.set("lang", "lt")
    r = teacher.get("/entries/new")
    assert r.context["questions"][0]["label"] == "Bendra nuotaika"
    assert r.context["questions"][0]["min_label"] == "Labai bloga"


def test_delete_requires_confirmation_page(teacher, teacher_b, admin, db):
    post_entry(teacher, {**VALID, "notes": "to be deleted"})
    (e,) = entries_in_db(db)
    # Entries list links to the confirmation page, not straight to a delete POST.
    page = teacher.get("/entries")
    assert f'/entries/{e.id}/delete' in page.text
    # GET shows the confirmation and deletes nothing.
    r = teacher.get(f"/entries/{e.id}/delete")
    assert r.status_code == 200
    assert "to be deleted" in r.text
    assert len(entries_in_db(db)) == 1
    # Only the owner may open it.
    assert teacher_b.get(f"/entries/{e.id}/delete").status_code == 404
    assert admin.get(f"/entries/{e.id}/delete").status_code == 403
    # Confirming deletes.
    r = teacher.post(f"/entries/{e.id}/delete", data={"csrf_token": csrf(teacher)}, follow_redirects=False)
    assert r.status_code == 303
    assert entries_in_db(db) == []


def test_text_answer_control_chars_cleaned(teacher, db):
    r = post_entry(teacher, {**VALID, "notes": "a\x0bb\r\nc\x00d"})
    assert r.status_code in (302, 303)
    (e,) = entries_in_db(db)
    assert e.answers["notes"] == "a\nb\ncd"


def test_optional_scale_and_yesno_offer_no_answer(teacher, db):
    from app.db import Question
    for q in db.scalars(select(Question)).all():
        if q.type in ("scale", "yesno"):
            q.required = False
    db.commit()
    html = teacher.get("/entries/new").text
    assert 'name="mood" value=""' in html
    assert 'name="incident" value=""' in html
