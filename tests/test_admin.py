"""Admin views, filters, teachers list, block/unblock, CSV/XLSX export."""
import csv
import io
from datetime import date, datetime

import pytest
from openpyxl import load_workbook

from tests.conftest import ADMIN, TEACHER_A, TEACHER_B, account_by_email, add_entry, csrf, user_by_email


@pytest.fixture
def seeded(db):
    # Times are UTC. Vilnius winter = UTC+2.
    e1 = add_entry(db, TEACHER_A, datetime(2026, 1, 14, 21, 30), {"mood": 1, "incident": False, "notes": "a1"},
                   name="Alice")                                                     # 2026-01-14 local
    e2 = add_entry(db, TEACHER_A, datetime(2026, 1, 14, 22, 30), {"mood": 2, "incident": True, "context": "break",
                                                                  "notes": "=HYPERLINK(\"x\")"})  # 2026-01-15 local
    e3 = add_entry(db, TEACHER_B, datetime(2026, 1, 16, 8, 0), {"mood": 5, "incident": False, "old_q": "legacy"},
                   updated_at=datetime(2026, 1, 16, 9, 15), name="Bob")              # 2026-01-16 local
    return {"a1": e1.id, "a2": e2.id, "b1": e3.id,
            "alice": user_by_email(db, TEACHER_A).id, "bob": user_by_email(db, TEACHER_B).id}


def ids_in_groups(groups):
    # round 5 (screen 63): groups = [{key, author (AuthorView), n, days: [(date, [EntryView5])]}]
    return [(g["author"].email, d, [v.id for v in vs]) for g in groups for d, vs in g["days"]]


def test_admin_sees_all_grouped_teacher_day(admin, seeded):
    r = admin.get("/admin")
    assert r.status_code == 200
    ctx = r.context
    assert ctx["total"] == 3
    assert ids_in_groups(ctx["groups"]) == [
        (TEACHER_A, date(2026, 1, 15), [seeded["a2"]]),
        (TEACHER_A, date(2026, 1, 14), [seeded["a1"]]),
        (TEACHER_B, date(2026, 1, 16), [seeded["b1"]]),
    ]
    assert ctx["teachers"] == [(seeded["alice"], TEACHER_A, "Alice"), (seeded["bob"], TEACHER_B, "Bob")]
    assert ctx["filters"] == {"teacher_id": "", "stage": "", "date_from": "", "date_to": "", "anonymous": ""}
    assert ctx["export_query"] == ""
    assert "legacy" in r.text and TEACHER_B in r.text


def test_admin_filter_teacher(admin, seeded):
    r = admin.get(f"/admin?teacher_id={seeded['bob']}")
    assert r.context["total"] == 1
    assert ids_in_groups(r.context["groups"]) == [(TEACHER_B, date(2026, 1, 16), [seeded["b1"]])]
    assert r.context["filters"]["teacher_id"] == str(seeded["bob"])
    assert r.context["export_query"] == f"teacher_id={seeded['bob']}"


def test_admin_filter_dates_are_vilnius_inclusive(admin, seeded):
    r = admin.get("/admin?date_from=2026-01-15&date_to=2026-01-15")
    assert [v.id for g in r.context["groups"] for _, vs in g["days"] for v in vs] == [seeded["a2"]]
    r = admin.get("/admin?date_from=2026-01-15")
    assert r.context["total"] == 2
    r = admin.get("/admin?date_to=2026-01-14")
    assert r.context["total"] == 1
    assert r.context["export_query"] == "date_to=2026-01-14"


def test_admin_invalid_filters_ignored(admin, seeded):
    r = admin.get("/admin?teacher_id=abc&date_from=2026-13-40&date_to=")
    assert r.status_code == 200 and r.context["total"] == 3
    assert r.context["filters"] == {"teacher_id": "", "stage": "", "date_from": "", "date_to": "", "anonymous": ""}


def test_admin_teachers_list(admin, seeded):
    r = admin.get("/admin/teachers")
    assert r.status_code == 200
    rows = {t["email"]: t for t in r.context["teachers"]}
    assert rows[TEACHER_A]["entry_count"] == 2 and rows[TEACHER_B]["entry_count"] == 1
    assert rows[ADMIN]["is_admin"] is True and rows[ADMIN]["entry_count"] == 0
    assert rows[ADMIN]["status"] == "admin" and rows[TEACHER_A]["status"] == "active"
    assert rows[TEACHER_A]["is_admin"] is False
    assert rows[TEACHER_A]["last_seen"].tzinfo is not None
    assert set(rows[TEACHER_A]) == {"id", "email", "name", "methods", "last_seen", "entry_count", "status",
                                    "invite_expires", "is_admin", "role", "acc_short", "acc_long", "password_only",
                                        "owner", "added_admin", "also_parent", "subjects"}
    assert r.context["teachers"][0]["email"] == ADMIN          # admin row first


def test_block_unblock_and_entries_stay_visible(admin, seeded, db):
    aid = account_by_email(db, TEACHER_B).id
    r = admin.post(f"/admin/teachers/{aid}/block", data={"csrf_token": csrf(admin)})
    assert r.status_code == 303 and r.headers["location"] == "/admin/teachers"
    assert account_by_email(db, TEACHER_B).blocked is True
    rows = {t["email"]: t for t in admin.get("/admin/teachers").context["teachers"]}
    assert rows[TEACHER_B]["status"] == "blocked"
    assert admin.get("/admin").context["total"] == 3   # past entries still visible
    assert admin.get(f"/admin?teacher_id={seeded['bob']}").context["total"] == 1   # filter by blocked teacher
    r = admin.post(f"/admin/teachers/{aid}/unblock", data={"csrf_token": csrf(admin)})
    assert r.status_code == 303
    assert account_by_email(db, TEACHER_B).blocked is False


def test_cannot_block_admin_or_missing_account(admin, db):
    aid = account_by_email(db, ADMIN).id
    for action in ("block", "unblock", "link", "resend"):
        r = admin.post(f"/admin/teachers/{aid}/{action}", data={"csrf_token": csrf(admin)})
        assert r.status_code == 403, action
    assert account_by_email(db, ADMIN).blocked is False
    assert admin.post("/admin/teachers/9999/block", data={"csrf_token": csrf(admin)}).status_code == 404


# ---- export -----------------------------------------------------------------------

def read_csv(resp):
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in resp.headers["content-disposition"]
    raw = resp.content
    assert raw.startswith(b"\xef\xbb\xbf")
    return list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))


def test_export_csv_content(admin, seeded):
    rows = read_csv(admin.get("/admin/export.csv"))
    header = rows[0]
    assert header == ["entry_id", "teacher_email", "teacher_name", "day", "created_at", "updated_at",
                      "anonymous", "project", "questionnaire", "period",
                      "mood", "incident", "context", "notes", "old_q"]
    body = {int(r[0]): dict(zip(header, r)) for r in rows[1:]}
    assert len(body) == 3
    a1, a2, b1 = body[seeded["a1"]], body[seeded["a2"]], body[seeded["b1"]]
    assert a1["teacher_email"] == TEACHER_A and a1["teacher_name"] == "Alice"
    assert a1["day"] == "2026-01-14" and a1["created_at"] == "2026-01-14T23:30:00+02:00"
    assert a2["day"] == "2026-01-15" and a2["created_at"] == "2026-01-15T00:30:00+02:00"
    assert a2["mood"] == "2" and a2["incident"] == "yes" and a2["context"] == "break"
    assert a2["notes"] == "'=HYPERLINK(\"x\")"       # formula injection neutralised
    assert a1["incident"] == "no" and a1["context"] == ""
    assert b1["old_q"] == "legacy" and b1["updated_at"] == "2026-01-16T11:15:00+02:00"
    # chronological order
    assert [int(r[0]) for r in rows[1:]] == [seeded["a1"], seeded["a2"], seeded["b1"]]


def test_export_csv_filters(admin, seeded):
    rows = read_csv(admin.get(f"/admin/export.csv?teacher_id={seeded['alice']}&date_from=2026-01-15"))
    assert [int(r[0]) for r in rows[1:]] == [seeded["a2"]]
    assert "old_q" not in rows[0]
    rows = read_csv(admin.get("/admin/export.csv?date_to=2026-01-01"))
    assert len(rows) == 1  # header only


def test_export_xlsx_content(admin, seeded):
    r = admin.get(f"/admin/export.xlsx?teacher_id={seeded['alice']}")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats")
    ws = load_workbook(io.BytesIO(r.content)).active
    rows = [list(row) for row in ws.iter_rows(values_only=True)]
    assert rows[0] == ["entry_id", "teacher_email", "teacher_name", "day", "created_at", "updated_at",
                       "anonymous", "project", "questionnaire", "period",
                       "Humeur générale", "Y a-t-il eu un incident ?", "Moment", "Commentaire"]
    assert len(rows) == 3
    first, second = rows[1], rows[2]
    assert first[0] == seeded["a1"] and first[1] == TEACHER_A and first[3] == "2026-01-14"
    assert first[6] == "no"
    assert first[10] == 1 and first[11] == "Non"
    assert second[10] == 2 and second[11] == "Oui" and second[12] == "Pendant la récréation"
    assert second[13] == "'=HYPERLINK(\"x\")"


def test_export_xlsx_unknown_question_raw_id(admin, seeded):
    ws = load_workbook(io.BytesIO(admin.get("/admin/export.xlsx").content)).active
    header = [c.value for c in ws[1]]
    assert header[-1] == "old_q"
    row = [c.value for c in ws[4]]
    assert row[0] == seeded["b1"] and row[-1] == "legacy"


def test_export_requires_admin(teacher, client):
    assert teacher.get("/admin/export.csv").status_code == 403
    assert client.get("/admin/export.xlsx").status_code == 303


def test_xlsx_export_survives_control_chars_and_keeps_dash_text(admin, db):
    # An entry stored before input cleaning (or imported) with characters openpyxl rejects.
    add_entry(db, TEACHER_A, datetime(2026, 2, 2, 10, 0), {"mood": 3, "incident": False,
                                                           "notes": "line1\x0bline2\x01"}, name="Alice")
    add_entry(db, TEACHER_A, datetime(2026, 2, 2, 11, 0), {"mood": 3, "incident": False,
                                                           "notes": "- talked in class"}, name="Alice")
    r = admin.get("/admin/export.xlsx")
    assert r.status_code == 200
    rows = [list(row) for row in load_workbook(io.BytesIO(r.content)).active.iter_rows(values_only=True)]
    notes = [row[13] for row in rows[1:]]  # round 5: 4 more base columns
    assert notes == ["line1line2", "- talked in class"]


def test_oversized_ids_are_not_found(admin, teacher, db):
    big = "9" * 20
    assert teacher.get(f"/entries/{big}/edit").status_code == 404
    assert teacher.get(f"/entries/{big}/delete").status_code == 404
    assert admin.get(f"/admin?teacher_id={big}").status_code == 200
    assert admin.post(f"/admin/teachers/{big}/block", data={"csrf_token": csrf(admin)}).status_code == 404
