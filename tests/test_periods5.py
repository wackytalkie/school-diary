"""R5.4 periods: Vilnius boundaries, ISO weeks (incl. week 53), school days, DST."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app import periods as P

TZ = ZoneInfo("Europe/Vilnius")


def test_weekly_periods_clipped_and_iso_keys():
    ps = P.stage_periods(date(2026, 12, 14), date(2027, 1, 31), P.WEEKLY)
    assert [p.key for p in ps] == ["2026-W51", "2026-W52", "2026-W53", "2027-W01", "2027-W02", "2027-W03",
                                   "2027-W04"]
    assert ps[0].start == date(2026, 12, 14) and ps[0].end == date(2026, 12, 20)
    # clipped first/last week when the stage does not start on a Monday / end on a Sunday
    ps = P.stage_periods(date(2026, 11, 26), date(2026, 12, 9), P.WEEKLY)
    assert [(p.key, p.start, p.end) for p in ps] == [
        ("2026-W48", date(2026, 11, 26), date(2026, 11, 29)),
        ("2026-W49", date(2026, 11, 30), date(2026, 12, 6)),
        ("2026-W50", date(2026, 12, 7), date(2026, 12, 9))]


def test_iso_week_53_uses_iso_year():
    assert P.iso_week_key(date(2027, 1, 1)) == "2026-W53"
    assert P.iso_week_key(date(2027, 1, 3)) == "2026-W53"
    assert P.iso_week_key(date(2027, 1, 4)) == "2027-W01"
    assert P.iso_week_key(date(2025, 12, 29)) == "2026-W01"   # ISO year ahead of the calendar year
    assert P.parse_week_key("2026-W53") == date(2026, 12, 28)
    p = P.period_by_key(date(2026, 12, 14), date(2027, 1, 31), P.WEEKLY, True, "2026-W53")
    assert (p.start, p.end) == (date(2026, 12, 28), date(2027, 1, 3))


def test_daily_school_days_only_skips_weekends():
    ps = P.stage_periods(date(2027, 1, 7), date(2027, 1, 12), P.DAILY, school_days_only=True)
    assert [p.key for p in ps] == ["2027-01-07", "2027-01-08", "2027-01-11", "2027-01-12"]
    ps = P.stage_periods(date(2027, 1, 7), date(2027, 1, 12), P.DAILY, school_days_only=False)
    assert len(ps) == 6
    assert P.period_at(date(2027, 1, 7), date(2027, 1, 12), P.DAILY, True, date(2027, 1, 9)) is None
    assert P.period_at(date(2027, 1, 7), date(2027, 1, 12), P.DAILY, False, date(2027, 1, 9)).key == "2027-01-09"


def test_once_and_free():
    assert P.stage_periods(date(2026, 11, 23), date(2026, 12, 13), P.ONCE) == [
        P.Period("once", date(2026, 11, 23), date(2026, 12, 13))]
    assert P.stage_periods(date(2026, 9, 2), None, P.FREE) == []
    assert P.period_at(date(2026, 9, 2), None, P.FREE, False, date(2026, 10, 1)) is None
    # outside the stage
    assert P.period_at(date(2026, 11, 23), date(2026, 12, 13), P.ONCE, False, date(2026, 12, 14)) is None
    assert P.period_at(date(2026, 11, 23), date(2026, 12, 13), P.ONCE, False, date(2026, 11, 22)) is None


def test_open_ended_periods_generated_until():
    ps = P.stage_periods(date(2026, 11, 30), None, P.WEEKLY, until=date(2026, 12, 15))
    assert [p.key for p in ps] == ["2026-W49", "2026-W50", "2026-W51"]
    assert ps[-1].end == date(2026, 12, 20)


def test_dst_boundaries_vilnius():
    # 2027-03-28: clocks go 03:00 → 04:00 (UTC+2 → UTC+3); the local day has 23 hours.
    assert P.start_utc(date(2027, 3, 28), TZ) == datetime(2027, 3, 27, 22, 0)
    assert P.end_utc(date(2027, 3, 28), TZ) == datetime(2027, 3, 28, 21, 0)
    # 2026-10-25: 04:00 → 03:00 (UTC+3 → UTC+2); the local day has 25 hours.
    assert P.start_utc(date(2026, 10, 25), TZ) == datetime(2026, 10, 24, 21, 0)
    assert P.end_utc(date(2026, 10, 25), TZ) == datetime(2026, 10, 25, 22, 0)
    # 16:00 local reminder time in summer and in winter
    assert P.at_local(date(2027, 3, 26), P.REMINDER_TIME, TZ) == datetime(2027, 3, 26, 14, 0)
    assert P.at_local(date(2027, 4, 2), P.REMINDER_TIME, TZ) == datetime(2027, 4, 2, 13, 0)
    # local day of an instant around midnight
    assert P.local_today(datetime(2026, 12, 31, 22, 30), TZ) == date(2027, 1, 1)
    assert P.local_today(datetime(2027, 3, 27, 21, 59), TZ) == date(2027, 3, 27)
    assert P.local_today(datetime(2027, 3, 27, 22, 0), TZ) == date(2027, 3, 28)
    assert P.local_today(datetime(2027, 3, 28, 20, 59), TZ) == date(2027, 3, 28)
    assert P.local_today(datetime(2027, 3, 28, 21, 0), TZ) == date(2027, 3, 29)


def test_week_across_dst_is_one_period():
    ps = P.stage_periods(date(2027, 3, 22), date(2027, 4, 4), P.WEEKLY)
    assert [(p.key, p.start, p.end) for p in ps] == [("2027-W12", date(2027, 3, 22), date(2027, 3, 28)),
                                                      ("2027-W13", date(2027, 3, 29), date(2027, 4, 4))]
    # Sunday 23:30 local (DST day) still belongs to week 12
    assert P.local_today(datetime(2027, 3, 28, 20, 30), TZ) == date(2027, 3, 28)


def test_reminder_days_and_deadlines():
    week = P.Period("2027-W02", date(2027, 1, 11), date(2027, 1, 17))
    assert P.reminder_day(week, P.WEEKLY) == date(2027, 1, 15)                    # Friday
    short = P.Period("2027-W05", date(2027, 2, 1), date(2027, 2, 3))              # stage ends on Wednesday
    assert P.reminder_day(short, P.WEEKLY) == date(2027, 2, 3)
    weekend_start = P.Period("2027-W02", date(2027, 1, 16), date(2027, 1, 17))     # stage starts on Saturday
    assert P.reminder_day(weekend_start, P.WEEKLY) == date(2027, 1, 16)
    once = P.Period("once", date(2026, 11, 23), date(2026, 12, 13))
    assert P.reminder_day(once, P.ONCE) == date(2026, 12, 11)
    tiny = P.Period("once", date(2026, 12, 12), date(2026, 12, 13))
    assert P.reminder_day(tiny, P.ONCE) == date(2026, 12, 12)
    day = P.Period("2027-01-14", date(2027, 1, 14), date(2027, 1, 14))
    assert P.reminder_day(day, P.DAILY) == date(2027, 1, 14)
    assert P.reminder_day(P.Period("free", date(2027, 1, 1), date(2027, 1, 1)), P.FREE) is None
