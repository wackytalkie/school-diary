"""Day grouping in Europe/Vilnius, admin date bounds."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.views import to_local
from tests.conftest import TEACHER_A, add_entry

VLN = ZoneInfo("Europe/Vilnius")


def test_to_local_offset():
    assert to_local(datetime(2026, 1, 14, 22, 30), VLN).isoformat() == "2026-01-15T00:30:00+02:00"
    assert to_local(None, VLN) is None


def test_entries_page_groups_by_vilnius_day(teacher, db):
    add_entry(db, TEACHER_A, datetime(2026, 1, 14, 21, 30), {"mood": 1, "incident": False})  # 23:30 local, 14th
    add_entry(db, TEACHER_A, datetime(2026, 1, 14, 22, 30), {"mood": 2, "incident": False})  # 00:30 local, 15th
    add_entry(db, TEACHER_A, datetime(2026, 1, 15, 9, 0), {"mood": 3, "incident": False})    # 11:00 local, 15th
    r = teacher.get("/entries")
    assert r.status_code == 200
    days = r.context["days"]
    assert [d for d, _ in days] == [date(2026, 1, 15), date(2026, 1, 14)]
    assert [v.answers["mood"] for v in days[0][1]] == [3, 2]
    assert [v.answers["mood"] for v in days[1][1]] == [1]
    assert days[0][1][1].created_local.strftime("%H:%M") == "00:30"


def test_new_entry_day_uses_vilnius_time(teacher, db, settings, monkeypatch):
    import app.main as main
    now = datetime(2026, 12, 31, 22, 30)
    monkeypatch.setattr(main, "utcnow", lambda: now)
    from tests.conftest import post_entry
    assert post_entry(teacher).status_code == 303
    (day, views), = teacher.get("/entries").context["days"]
    assert day == date(2027, 1, 1)


def test_updated_local_shown_after_edit(teacher, db):
    e = add_entry(db, TEACHER_A, datetime(2026, 1, 14, 10, 0), {"mood": 1, "incident": False},
                  updated_at=datetime(2026, 1, 16, 8, 0))
    (day, views), = teacher.get("/entries").context["days"]
    assert views[0].id == e.id
    assert views[0].updated_local.isoformat() == "2026-01-16T10:00:00+02:00"
