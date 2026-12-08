"""One short date-format family for every screen (Fix10, D30).

Rule (mockup style), same in every context:
  day          3 Dec            (year shown only when it is not obvious: ``year=True``)
  day + year   3 Dec 2026
  range        12 Sep–18 Dec 2026 · 19–23 Oct 2026 (same month) · 12 Sep 2026–3 Jan 2027
  weekday day  Thu 3 Dec
  moment       Thu 3 Dec · 08:42
  month tile   Dec / Dec 2026  (date tiles: big day number + this line)
Patterns and abbreviations live in the r9a catalogs (``r9a.fmt.*``) so FR/LT get their own word order.

Python: ``datefmt.day(d, t)``, ``datefmt.range_(a, b, t)`` … with ``t`` the request translator.
Templates: ``fmt_day(d)``, ``fmt_day(d, year=True)``, ``fmt_range(a, b)``, ``fmt_weekday(d)``,
``fmt_moment(dt)``, ``fmt_month(d)`` — globals installed by :func:`install` (they read ``t`` from
the template context).
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Callable

from jinja2 import pass_context

Translator = Callable[..., str]


def _d(value: date | datetime) -> date:
    return value.date() if isinstance(value, datetime) else value


def month(value: date | datetime, t: Translator, *, year: bool = False) -> str:
    value = _d(value)
    mon = t(f"r9a.fmt.mon.{value.month}")
    return t("r9a.fmt.month_year", mon=mon, y=value.year) if year else mon


def day(value: date | datetime, t: Translator, *, year: bool = False) -> str:
    value = _d(value)
    key = "r9a.fmt.day_year" if year else "r9a.fmt.day"
    return t(key, d=value.day, mon=t(f"r9a.fmt.mon.{value.month}"), y=value.year)


def range_(start: date | datetime | None, end: date | datetime | None, t: Translator) -> str:
    if start is None:
        return t("r9a.common.dates_later")
    start = _d(start)
    if end is None or _d(end) == start:
        return day(start, t, year=True)
    end = _d(end)
    mon1, mon2 = t(f"r9a.fmt.mon.{start.month}"), t(f"r9a.fmt.mon.{end.month}")
    if start.year != end.year:
        return t("r9a.fmt.range", d1=start.day, mon1=mon1, y1=start.year, d2=end.day, mon2=mon2, y2=end.year)
    if start.month == end.month:
        return t("r9a.fmt.range_month", d1=start.day, d2=end.day, mon=mon1, y=end.year)
    return t("r9a.fmt.range_year", d1=start.day, mon1=mon1, d2=end.day, mon2=mon2, y=end.year)


def weekday(value: date | datetime, t: Translator) -> str:
    value = _d(value)
    return t("r9a.fmt.weekday", wd=t(f"r9a.fmt.wd.{value.weekday()}"), d=value.day,
             mon=t(f"r9a.fmt.mon.{value.month}"))


def moment(value: datetime, t: Translator) -> str:
    return t("r9a.fmt.moment", date=weekday(value, t), time=value.strftime("%H:%M"))


def install(env) -> None:
    """Register the template globals once per Jinja environment (idempotent)."""
    if env.globals.get("fmt_day"):
        return

    @pass_context
    def fmt_day(ctx, value, year=False):
        return day(value, ctx["t"], year=year) if value else ""

    @pass_context
    def fmt_range(ctx, start, end=None):
        return range_(start, end, ctx["t"])

    @pass_context
    def fmt_weekday(ctx, value):
        return weekday(value, ctx["t"]) if value else ""

    @pass_context
    def fmt_moment(ctx, value):
        return moment(value, ctx["t"]) if value else ""

    @pass_context
    def fmt_month(ctx, value, year=False):
        return month(value, ctx["t"], year=year) if value else ""

    env.globals.update(fmt_day=fmt_day, fmt_range=fmt_range, fmt_weekday=fmt_weekday,
                       fmt_moment=fmt_moment, fmt_month=fmt_month)
