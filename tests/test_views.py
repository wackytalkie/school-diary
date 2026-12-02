"""Day grouping in Europe/Vilnius, admin date bounds."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.views import day_bounds_utc, local_day, to_local
from tests.conftest import TEACHER_A, add_entry

VLN = ZoneInfo("Europe/Vilnius")


def test_local_day_across_midnight_winter():
    # Winter: UTC+2. 22:30 UTC on 14 Jan = 00:30 on 15 Jan in Vilnius.
    assert local_day(datetime(2026, 1, 14, 22, 30), VLN) == date(2026, 1, 15)
    assert local_day(datetime(2026, 1, 14, 21, 59), VLN) == date(2026, 1, 14)


def test_local_day_across_midnight_summer():
    # Summer: UTC+3. 21:00 UTC = 00:00 next day.
    assert local_day(datetime(2026, 6, 10, 21, 0), VLN) == date(2026, 6, 11)
    assert local_day(datetime(2026, 6, 10, 20, 59), VLN) == date(2026, 6, 10)


def test_to_local_offset():
    assert to_local(datetime(2026, 1, 14, 22, 30), VLN).isoformat() == "2026-01-15T00:30:00+02:00"
    assert to_local(None, VLN) is None


def test_day_bounds_utc_inclusive():
    start, end = day_bounds_utc(date(2026, 1, 15), date(2026, 1, 15), VLN)
    assert start == datetime(2026, 1, 14, 22, 0) and end == datetime(2026, 1, 15, 22, 0)
    start, end = day_bounds_utc(date(2026, 7, 1), None, VLN)
    assert start == datetime(2026, 6, 30, 21, 0) and end is None
    # DST change day (29 Mar 2026: 25-hour/23-hour days handled by zoneinfo)
    start, end = day_bounds_utc(date(2026, 3, 29), date(2026, 3, 29), VLN)
    assert start == datetime(2026, 3, 28, 22, 0) and end == datetime(2026, 3, 29, 21, 0)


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


def test_new_entry_day_uses_vilnius_time(teacher, db, monkeypatch):
    import app.main as main
    monkeypatch.setattr(main, "utcnow", lambda: datetime(2026, 12, 31, 22, 30))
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
