"""Timeline (Gantt) and chart geometry + chart datasets (R5.6, screens 25, 31–33, 40–47, 66–70).

Server-rendered SVG, no JS (CSP self). Port of the approved mockup reference ``docs/round5/src/charts.py``:
this module computes every coordinate; templates only draw. Colours are never set here — every mark gets a CSS
class (``tl-*`` / ``viz-*``, light/dark themes in CSS, ``currentColor``), see ``docs/round5/src/tpl/_viz.html``
for the drawing macros the templates port.

Two layers:

* geometry (pure): :func:`timeline`, :func:`slots_for`, :func:`daily_slots`, :func:`line_chart`,
  :func:`add_series`, :func:`bar_chart`, :func:`stack_chart`, :func:`multi_chart`;
* datasets (DB): :func:`campaign_timeline`, :func:`indicator_charts` — aggregation per period
  (mean/min/max/n, % Oui, stacked shares, checkbox shares, student self-assessment series).
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import campaigns as C
from . import periods as P
from . import qstore
from . import weekly as W
from .anonymity import AnonCache, opaque_key, respondent_label
from .db import Campaign, Entry, Question, Stage, User
from .links import group_key
from .fill import campaign_fills, entry_day, respondent_users
from .questions import CHART_TYPES
from .roles import ADMIN, PARENT, READ_ROLES, STUDENT, TEACHER, norm, reader_campaign_ids, roles_map
from .views import to_local

LINE, BAR, STACK, MULTI = "line", "bar", "stack", "multi"
MAX_SLOTS = 400          # x-axis cap (most recent slots kept) — query-param DoS guard
KIND_OF = {"scale": LINE, "yesno": BAR, "choice": STACK, "moment": STACK, "subject": STACK, "checks": MULTI}
WEEK, DAY = "week", "day"


# --------------------------------------------------------------------------- formatting

def dec(x: float, lang: str = "fr", nd: int = 1) -> str:
    """Half-up rounding, decimal comma in FR/LT ("3,3"), point in EN; trailing ",0" dropped."""
    s = str(Decimal(str(x)).quantize(Decimal(1).scaleb(-nd), rounding=ROUND_HALF_UP))
    if lang != "en":
        s = s.replace(".", ",")
    return s[:-2] if s.endswith((",0", ".0")) else s


def fmt(d: date) -> str:
    return d.strftime("%d.%m.%Y")


def fmt_s(d: date) -> str:
    return d.strftime("%d.%m")


def pct(c: int, n: int) -> int:
    return int(Decimal(100 * c / n).quantize(Decimal(1), rounding=ROUND_HALF_UP)) if n else 0


# --------------------------------------------------------------------------- timeline

def timeline(sch: list[C.StageDates], today: date, rows: list[dict], fills: dict, t, lang: str,
             width: int = 1072, label_w: int = 176, with_time: bool = True, cal=None, show_category: bool = False,
             cancel_day: date | None = None, custom_days: dict | None = None,
             weekly: dict | None = None) -> dict[str, Any]:
    """Gantt of a campaign: month row, week ticks (Mondays), one bar per stage, one row per respondent with a
    cell per period. ``rows`` = [{key (e-mail), label, stage_ids (set of stage ids he answers)}];
    ``fills`` = {(e-mail, stage_id, period_key): aware local datetime}. Open-ended stages are drawn up to today
    (at least one week). ``weekly`` = {(e-mail, stage_id, week key): (state, sent)} from :func:`weekly_cells`."""
    if not sch:
        return {}
    custom_days = custom_days or {}
    weekly = weekly or {}
    pad_r = 8
    start = sch[0].start
    ends = [sd.end or max(today, sd.start + timedelta(days=6)) for sd in sch]
    end = max(ends)
    days = (end - start).days + 1
    dw = (width - label_w - pad_r) / days

    def x(d: date) -> float:
        return round(label_w + (d - start).days * dw, 1)

    y_month, y_week, y_stages = 14, 34, 50
    stage_h, stage_gap = 26, 6
    months, d = [], date(start.year, start.month, 1)
    while d <= end:
        nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
        s, e = max(d, start), min(nxt - timedelta(days=1), end)
        mw = round((e - s).days * dw + dw, 1)
        mname = t(f"month.{d.month}")
        full = mname[:1].upper() + mname[1:] + (f" {d.year}" if d.month == 1 or not months else "")
        label = full if mw >= 7.5 * len(full) + 12 else mname[:3][:1].upper() + mname[1:3] + "."
        months.append({"x": x(s), "w": mw, "label": label})
        d = nxt
    weeks, d = [], P.monday_of(start)
    month_xs = [m["x"] for m in months[1:]]
    from . import datefmt
    label_px = 42                      # "28 Sep" at 11px + the 3px offset
    while d <= end:
        if d >= start:
            wx = x(d)
            # A month divider inside the label (e.g. Mon 28.09 with 1 October 3 days later) would cross the
            # date: keep the week grid line, drop that one label.
            crossed = any(wx < mx < wx + label_px for mx in month_xs)
            weeks.append({"x": wx, "label": "" if crossed else datefmt.day(d, t),
                          "wk": t("viz.week_short", n=d.isocalendar()[1])})
        d += timedelta(days=7)
    stages, y = [], y_stages
    for sd, s_end in zip(sch, ends):
        st = sd.stage
        state = sd.state(today) if st.campaign.status != C.DRAFT else C.UPCOMING
        name = C.stage_title(st, lang)
        per_txt = t(f"per.{st.periodicity}").lower()
        w_bar = x(s_end) + dw - x(sd.start)
        label_end = x(sd.start) + 10 + 7.2 * len(name) + (8 + 6.6 * len(per_txt) if w_bar > 260 else 0) + 6
        ticks = []
        if st.periodicity in (P.WEEKLY, P.DAILY):
            ps = P.stage_periods(sd.start, s_end, st.periodicity, st.school_days_only)
            ticks = [x(p.start) for p in ps[1:] if x(p.start) > label_end]
        stages.append({"id": st.id, "x": x(sd.start), "w": round(w_bar, 1), "y": y, "h": stage_h, "name": name,
                       "state": state, "ticks": ticks, "per": per_txt, "open_ended": sd.end is None,
                       "title": t("tl.stage", stage=name, start=fmt(sd.start),
                                  end=fmt(sd.end) if sd.end else "…", per=per_txt)})
        y += stage_h + stage_gap
    y_people = y + 30
    out_rows, row_h = [], 26
    state_txt = {k: t(f"tl.{k}") for k in ("filled", "missed", "open", "upcoming")}
    for i, r in enumerate(rows):
        ry = y_people + i * row_h
        cells, lines = [], []
        for sd, s_end in zip(sch, ends):
            st = sd.stage
            sname = C.stage_title(st, lang)
            if st.id not in r["stage_ids"]:
                lines.append({"x1": x(sd.start) + 3, "x2": x(s_end) + dw - 3, "y": ry + row_h / 2,
                              "title": t("tl.nc_line", who=r["label"], stage=sname)})
                continue
            if st.periodicity == P.FREE:
                continue
            if st.periodicity == P.CUSTOM:
                # Per-lesson questionnaires: one cell per lesson day, like the daily rows (a single outline
                # over the whole term hid every missed lesson).  "No lesson" days are not expected.
                for day, state in custom_days.get((r["key"], st.id), []):
                    if state == "no_lesson" or day < start or day > end:
                        continue
                    shown = "cancel" if cancel_day is not None and day >= cancel_day and state != "filled" else state
                    title = t("tl.cell", who=r["label"], stage=sname, start=fmt_s(day), end=fmt_s(day),
                              state=state_txt.get(state, state) if shown != "cancel" else t("tl.cancel"))
                    cells.append({"x": round(x(day) + 1.5, 1), "w": round(max(dw - 3, 2), 1),
                                  "y": ry + 4, "h": row_h - 8, "state": shown, "title": title, "custom": True})
                continue
            for p in P.stage_periods(sd.start, s_end, st.periodicity, st.school_days_only):
                f = fills.get((r["key"], st.id, p.key))
                state = "filled" if f else "missed" if p.end < today else "open" if p.start <= today else "upcoming"
                late = False
                if (r["key"], st.id, p.key) in weekly:
                    state, f = weekly[(r["key"], st.id, p.key)]
                    if state == "late":               # Round 12: kept as data, the week stays missed
                        state, late = "missed", True
                off = cal.period_kind(p.start, p.end, bool(st.school_days_only)) if cal is not None else None
                if not f and cancel_day is not None and p.end >= cancel_day:
                    state = "cancel"                  # R6.5: nothing after the cancellation (assumption 49)
                    title = t("tl.cell", who=r["label"], stage=sname, start=fmt_s(p.start), end=fmt_s(p.end),
                              state=t("tl.cancel"))
                elif not f and off:
                    state = off                       # R6.6: optional period (vac / ferie / absent)
                    title = t("tl.cell_off", who=r["label"], stage=sname, start=fmt_s(p.start), end=fmt_s(p.end),
                              title=cal.period_title(p.start, p.end, t, lang, show_category,
                                                     bool(st.school_days_only)))
                else:
                    title = t("tl.cell", who=r["label"], stage=sname, start=fmt_s(p.start), end=fmt_s(p.end),
                              state=t("wk.trends.late") if late else state_txt[state])
                if f:
                    title += " " + t("tl.filled_on", when=f.strftime("%d.%m.%Y %H:%M" if with_time else "%d.%m.%Y"))
                cells.append({"x": round(x(p.start) + 1.5, 1), "w": round(x(p.end) + dw - x(p.start) - 3, 1),
                              "y": ry + 4, "h": row_h - 8, "state": state, "title": title})
        out_rows.append({"y": ry, "name": r["label"], "kind": r.get("kind", "person"), "cells": cells,
                         "lines": lines})
    height = y_people + len(rows) * row_h + 30
    tx = round(x(today) + dw / 2, 1) if start <= today <= end else None
    holidays = []
    if cal is not None:   # R6.6: shaded school holidays / weekday public holidays / absences (behind everything)
        for b in cal.bands(start, end, t, lang, show_category):
            holidays.append({"x": x(b["start"]), "w": round((b["end"] - b["start"]).days * dw + dw, 1),
                             "kind": b["kind"], "label": b["label"], "short": b["short"]})
    cancel = None
    if cancel_day is not None:   # R6.5 / assumption 49: hatched after the cancellation day, no "today" marker
        cx = x(min(max(cancel_day + timedelta(days=1), start), end + timedelta(days=1)))
        cancel = {"x": cx, "w": round(max(width - pad_r - cx, 0), 1),
                  "label": t("tl.cancelled_on", date=fmt(cancel_day))}
        tx = None
        for s_ in stages:
            if s_["state"] != C.DONE:
                s_["state"] = C.CANCELLED
    return {"width": width, "height": height, "label_w": label_w, "months": months, "weeks": weeks,
            "stages": stages, "rows": out_rows, "y_month": y_month, "y_week": y_week, "y_people": y_people,
            "y_stage_end": y_stages + len(sch) * (stage_h + stage_gap), "today_x": tx,
            "y_flag": y_people + len(rows) * row_h + 8, "today_label": t("tl.today", date=__import__("app.datefmt", fromlist=["day"]).day(today, t)),
            "right": width - pad_r, "holidays": holidays, "cancel": cancel}


def weekly_cells(db: Session, stage: Stage, people: dict[str, User | None], today: date, tz
                 ) -> dict[tuple[str, int, str], tuple[str, Any]]:
    """State of every begun week of a weekly questionnaire: ``filled`` when any questionnaire of the week
    (days or summary) was sent in time, ``late`` when all came after the catch-up, else ``open`` until the
    end of the catch-up and then ``missed``. The second value is when the deciding questionnaire was sent."""
    ids = {u.id: email for email, u in people.items() if u is not None}
    sent: dict[tuple[str, date], list] = {}
    for e in db.scalars(select(Entry).where(Entry.stage_id == stage.id, Entry.user_id.in_(list(ids)))
                        .order_by(Entry.created_at, Entry.id)).all():
        parsed = W.parse_key(e.period_key or "")
        if parsed is not None:
            sent.setdefault((ids[e.user_id], W.monday_of(parsed[1])), []).append(e)
    # Older weeks cannot be open any more (the engine looks back equally far), so they need no calendar work.
    oldest_open = W.monday_of(today) - timedelta(days=7 * W._CATCHUP_WEEKS_BACK)
    out = {}
    for monday in W.expected_weeks(stage, today):
        for email, u in people.items():
            entries = sent.get((email, monday))
            if entries:
                in_time = (W.week_state(db, stage, u.id, monday, today, rows=entries).on_time
                           or W.off_kind(db, stage, monday) is not None)     # an off week has no deadline
                cell = ("filled" if in_time else "late", to_local(entries[0].created_at, tz))
            else:
                is_open = monday >= oldest_open and today <= W.catchup_end(db, stage, monday, email)
                cell = ("open" if is_open else "missed", None)
            out[(email, stage.id, W.week_key(monday))] = cell
    return out


def campaign_timeline(db: Session, c: Campaign, today: date, tz, viewer_role: str, t, lang: str,
                      width: int = 1072, label_w: int = 176) -> dict[str, Any]:
    """Timeline of a campaign with one row per respondent (union of all stages), labels per viewer
    (readers: anonymity rules — assumption 28)."""
    sch = C.live_schedule(db, c)          # drafts are still being written: not on the calendar
    rmap = roles_map(db)
    by_email: dict[str, set[int]] = {}
    from .answering import answering_pairs              # v9.15.1: only places that ask the person something
    for stage_id, email in sorted(answering_pairs(db, [sd.stage for sd in sch])):
        by_email.setdefault(email, set()).add(stage_id)
    users = respondent_users(db, list(by_email))
    from baltcore_auth import Account
    names = {a.email: a.name for a in db.scalars(select(Account).where(Account.email.in_(list(by_email)))).all()} \
        if by_email else {}
    rows = []
    cache = AnonCache(db)
    reader = viewer_role in READ_ROLES
    for email, sids in by_email.items():
        u = users.get(email)
        name = (u.name if u and u.name else names.get(email)) or email
        from . import access
        member = access.membership(db, c.id, email)
        role = member.role if member is not None else rmap.get(email, TEACHER)
        label, kind = respondent_label(db, name, email, role, viewer_role, t, lang, cache)
        rows.append({"key": email, "label": label, "kind": kind, "stage_ids": sids,
                     "_order": opaque_key(email) if reader else email})
    # readers: label order with an opaque tie-break (no name / e-mail based order behind identical labels)
    rows.sort(key=lambda r: (r["kind"] == "student", r["label"].lower(), r.pop("_order")))
    from .offdays import calendar_for
    custom_days = {}
    from . import schedules as S
    for sd in sch:
        if sd.stage.periodicity != P.CUSTOM:
            continue
        end = sd.end or today
        states_by_email: dict[str, list[tuple[date, str]]] = {}
        for email, subject_id in S.participant_rows(db, sd.stage):
            for item in S.expected_days(db, sd.stage, email, sd.start, end, subject_id):
                if S.no_lesson_for(db, item) is not None:
                    state = "no_lesson"
                elif S.entry_for(db, item) is not None:
                    state = "filled"
                elif item.day > today:
                    state = "upcoming"
                elif today <= item.possible_until:
                    state = "open"
                else:
                    state = "missed"
                states_by_email.setdefault(email, []).append((item.day, state))
        for email, items in states_by_email.items():
            # One cell per lesson day (several lessons on one day: the state that needs attention wins).
            rank = {"open": 0, "missed": 1, "upcoming": 2, "filled": 3, "no_lesson": 4}
            per_day: dict[date, str] = {}
            for day, state in items:
                if day not in per_day or rank[state] < rank[per_day[day]]:
                    per_day[day] = state
            custom_days[(email, sd.stage.id)] = sorted(per_day.items())
    weekly = {}
    for sd in sch:
        if W.is_weekly(sd.stage):
            weekly.update(weekly_cells(db, sd.stage, {r.email: users.get(r.email) for r in sd.stage.respondents},
                                       today, tz))
    out = timeline(sch, today, rows, campaign_fills(db, c, tz), t, lang, width=width, label_w=label_w,
                   with_time=not reader, cal=calendar_for(db, c), show_category=viewer_role in (ADMIN, PARENT),
                   cancel_day=C.cancelled_on(c, tz), custom_days=custom_days, weekly=weekly)
    if not out:
        # No live questionnaire yet (only wizard drafts): there is nothing to draw; callers show their empty state.
        return {}
    # Phone layouts consume a concise list: each questionnaire title appears
    # once, and calendar exceptions keep their real kind.
    out["mobile_stages"] = [
        {"id": s["id"], "title": s["name"], "state": s["state"],
         "start": sd.start, "end": sd.end}
        for s, sd in zip(out["stages"], sch)
    ]
    out["mobile_offdays"] = [
        {"kind": band["kind"], "label": band["label"], "start": band["start"], "end": band["end"],
         "label_key": {"absent": "r7c.calendar.absent", "vac": "r7c.calendar.vacation",
                       "ferie": "r7c.calendar.holiday"}.get(band["kind"], "")}
        for band in calendar_for(db, c).bands(
            min((sd.start for sd in sch), default=today),
            max(((sd.end or today) for sd in sch), default=today), t, lang,
            viewer_role in (ADMIN, PARENT))
    ]
    return out


# --------------------------------------------------------------------------- slots

def _period_label(st: Stage, p: P.Period, t) -> str:
    if st.periodicity == P.ONCE:
        return t("viz.once")
    if st.periodicity == P.WEEKLY or len(p.key) == 8 and "-W" in p.key:
        return t("viz.week_short", n=int(p.key[-2:]))
    return fmt_s(p.start)


def slots_for(sds: list[C.StageDates], today: date, t, lang: str, gran: str = WEEK,
              date_from: date | None = None, date_to: date | None = None) -> list[dict]:
    """Capped x-axis slots (see :func:`slots_info`)."""
    return slots_info(sds, today, t, lang, gran, date_from, date_to)[0]


def slots_info(sds: list[C.StageDates], today: date, t, lang: str, gran: str = WEEK,
               date_from: date | None = None, date_to: date | None = None) -> tuple[list[dict], bool]:
    """X-axis slots = periods of the given stages, in order. Weekly / once stages: their periods. Daily stages:
    one slot per (school) day with ``gran == "day"`` (label on Mondays only — assumption 34), else ISO weeks.
    Free stages: ISO weeks (or days) from ``date_from`` (default stage start) to ``date_to`` (default today).
    Each slot: {stage, stage_name, key, start, end, label, sub, future, current, native}. ``native`` = the slot
    key is the entries' ``period_key`` (else entries are placed by their observation day).
    Returns (slots capped to the most recent ``MAX_SLOTS``, truncated)."""
    out = []
    for sd in sds:
        st = sd.stage
        name = C.stage_title(st, lang)
        per = st.periodicity
        if per in (P.ONCE, P.WEEKLY) or (per == P.DAILY and gran == DAY):
            ps = C.stage_periods(sd, today) if sd.end is not None else P.stage_periods(
                sd.start, None, per, st.school_days_only, until=today)
            for p in ps:
                if per == P.DAILY:
                    label = fmt_s(p.start) if p.start.weekday() == 0 else ""
                    sub = f"{_wd(p.start, t, lang)} {fmt_s(p.start)}"
                else:
                    label = _period_label(st, p, t)
                    sub = fmt_s(p.start) if per == P.WEEKLY else f"{fmt_s(p.start)}–{fmt_s(p.end)}"
                out.append({"stage": st.id, "stage_pos": st.position, "stage_name": name, "key": p.key,
                            "start": p.start, "end": p.end, "label": label, "sub": sub, "future": p.start > today,
                            "current": p.start <= today <= p.end, "native": True})
            continue
        # range clamped to [stage start, min(date_to, stage end or today)]
        lo = max(sd.start, date_from) if date_from else sd.start
        if per == P.DAILY and sd.end is not None:
            default_hi = sd.end                       # daily stage: future weeks shown as "à venir"
        else:
            default_hi = min(sd.end, today) if sd.end else today
        hi = min(date_to or default_hi, sd.end if sd.end else today)
        if hi < lo:
            continue
        if gran == DAY:
            d = lo
            while d <= hi:
                if not (per == P.DAILY and st.school_days_only and d.weekday() > 4):
                    out.append({"stage": st.id, "stage_pos": st.position, "stage_name": name, "key": d.isoformat(),
                                "start": d, "end": d, "label": fmt_s(d) if d.weekday() == 0 else "",
                                "sub": f"{_wd(d, t, lang)} {fmt_s(d)}", "future": d > today, "current": d == today,
                                "native": per == P.DAILY})
                d += timedelta(days=1)
        else:
            d = P.monday_of(lo)
            while d <= hi:
                s, e = max(d, lo), min(d + timedelta(days=6), hi)
                out.append({"stage": st.id, "stage_pos": st.position, "stage_name": name, "key": P.iso_week_key(d),
                            "start": s, "end": e, "label": t("viz.week_short", n=d.isocalendar()[1]),
                            "sub": fmt_s(s), "future": s > today, "current": s <= today <= e, "native": False})
                d += timedelta(days=7)
    return out[-MAX_SLOTS:], len(out) > MAX_SLOTS


def daily_slots(sd: C.StageDates, today: date, t, lang: str) -> list[dict]:
    return slots_for([sd], today, t, lang, gran=DAY)


def _wd(d: date, t, lang: str) -> str:
    w = t(f"weekday.{d.weekday()}")
    return w if lang == "en" else w.lower()


# --------------------------------------------------------------------------- chart geometry

def _frame(slots: list[dict], width: int, left: int, right: int, t) -> tuple[float, list, list]:
    n = len(slots)
    band = (width - left - right) / max(n, 1)
    for i, sl in enumerate(slots):
        sl["cx"] = round(left + band * (i + .5), 1)
        sl["x0"] = round(left + band * i, 1)
    seps = [{"x": round(left + band * i, 1)} for i in range(1, n) if slots[i]["stage"] != slots[i - 1]["stage"]]
    stage_labels, i = [], 0
    while i < n:
        j = i
        while j + 1 < n and slots[j + 1]["stage"] == slots[i]["stage"]:
            j += 1
        w = band * (j - i + 1) - 12
        name = slots[i]["stage_name"]
        if 7 * len(name) > w:
            short = t("viz.stage_short", n=slots[i]["stage_pos"])
            name = short if 7 * len(short) <= w else f"{slots[i]['stage_pos']}."
        stage_labels.append({"x": round(left + band * i + 6, 1), "w": w, "name": name,
                             "full": slots[i]["stage_name"]})
        i = j + 1
    return band, seps, stage_labels


def _tt_current(t, sl) -> str:
    return t("viz.tt_current") if sl["current"] else ""


def line_chart(slots: list[dict], data: dict, vmin: int, vmax: int, t, lang: str, width: int = 1024,
               height: int = 260, band_on: bool = True) -> dict[str, Any]:
    """Scale: data = {(stage_id, key): [values]} -> mean line + min–max band + n per point; gaps where no data;
    an isolated period gets a short rounded range bar (``singles``)."""
    top, bottom, left, right = 46, 52, 52, 12
    slots = [dict(s) for s in slots]
    band, seps, stage_labels = _frame(slots, width, left, right, t)
    ph = height - top - bottom
    span = (vmax - vmin) or 1

    def y(v: float) -> float:
        return round(top + ph * (vmax - v) / span, 1)

    step = 1 if vmax - vmin <= 10 else max(1, (vmax - vmin) // 5)
    grid = [{"y": y(v), "label": str(v)} for v in range(vmin, vmax + 1, step)]
    pts, runs, run = [], [], []
    for sl in slots:
        vals = data.get((sl["stage"], sl["key"]))
        if vals:
            m = sum(vals) / len(vals)
            p = {"x": sl["cx"], "y": y(m), "ymin": y(min(vals)), "ymax": y(max(vals)), "mean": dec(m, lang),
                 "lo": min(vals), "hi": max(vals), "n": len(vals), "current": sl["current"],
                 "title": t("viz.tt_line", stage=sl["stage_name"], label=sl["label"] or sl["sub"], sub=sl["sub"],
                            mean=dec(m, lang), lo=min(vals), hi=max(vals), n=len(vals)) + _tt_current(t, sl)}
            pts.append(p)
            run.append(p)
            sl["n"] = len(vals)
        else:
            if run:
                runs.append(run)
            run = []
            sl["n"] = None
    if run:
        runs.append(run)
    paths, bands, singles = [], [], []
    for r in runs:
        paths.append(" ".join(("M" if i == 0 else "L") + f"{p['x']},{p['y']}" for i, p in enumerate(r)))
        if band_on:
            if len(r) == 1:
                singles.append({"x": r[0]["x"] - 6, "y": r[0]["ymax"], "h": max(r[0]["ymin"] - r[0]["ymax"], 2)})
                continue
            up = [f"{p['x']},{p['ymax']}" for p in r]
            lo = [f"{p['x']},{p['ymin']}" for p in reversed(r)]
            bands.append(" ".join(up + lo))
    return {"kind": LINE, "width": width, "height": height, "top": top, "bottom": height - bottom, "left": left,
            "right": width - right, "grid": grid, "slots": slots, "seps": seps, "stage_labels": stage_labels,
            "pts": pts, "paths": paths, "bands": bands, "singles": singles, "band_w": band, "vmin": vmin,
            "vmax": vmax, "s2": None, "hide_n": False}


def add_series(chart: dict, data: dict, name: str, t, lang: str) -> dict:
    """Second series on a line chart (student self-assessment): dashed line + square markers dodged 12 px right,
    no band, same y-scale (assumption 22). data = {(stage_id, key): [values]}."""
    top, ph = chart["top"], chart["bottom"] - chart["top"]
    vmin, vmax = chart["vmin"], chart["vmax"]
    span = (vmax - vmin) or 1

    def y(v: float) -> float:
        return round(top + ph * (vmax - v) / span, 1)
    pts, runs, run = [], [], []
    for sl in chart["slots"]:
        vals = data.get((sl["stage"], sl["key"]))
        if vals:
            m = sum(vals) / len(vals)
            p = {"x": round(sl["cx"] + 12, 1), "y": y(m), "mean": dec(m, lang), "n": len(vals),
                 "current": sl["current"],
                 "title": t("viz.tt_s2", name=name, label=sl["label"] or sl["sub"], sub=sl["sub"], mean=dec(m, lang),
                            n=len(vals))}
            pts.append(p)
            run.append(p)
        else:
            if run:
                runs.append(run)
            run = []
    if run:
        runs.append(run)
    chart["s2"] = {"name": name, "pts": pts,
                   "paths": [" ".join(("M" if i == 0 else "L") + f"{p['x']},{p['y']}" for i, p in enumerate(r))
                             for r in runs]}
    return chart


def bar_chart(slots: list[dict], data: dict, t, lang: str, width: int = 1024, height: int = 230) -> dict[str, Any]:
    """Yes/no: data = {(stage_id, key): (yes, n)} -> % Oui bars."""
    top, bottom, left, right = 46, 52, 52, 12
    slots = [dict(s) for s in slots]
    band, seps, stage_labels = _frame(slots, width, left, right, t)
    ph = height - top - bottom
    grid = [{"y": round(top + ph * (100 - v) / 100, 1), "label": f"{v} %"} for v in (0, 25, 50, 75, 100)]
    bars, bw = [], min(34, band * .5)
    for sl in slots:
        v = data.get((sl["stage"], sl["key"]))
        if v and v[1]:
            yes, n = v
            share = 100 * yes / n
            h = ph * share / 100
            bars.append({"x": round(sl["cx"] - bw / 2, 1), "w": round(bw, 1), "y": round(top + ph - h, 1),
                         "h": round(h, 1), "cx": sl["cx"], "label": f"{pct(yes, n)} %", "current": sl["current"],
                         "title": t("viz.tt_bar", stage=sl["stage_name"], label=sl["label"] or sl["sub"],
                                    sub=sl["sub"], yes=yes, n=n, pct=pct(yes, n)) + _tt_current(t, sl)})
            sl["n"] = n
        else:
            sl["n"] = None
    return {"kind": BAR, "width": width, "height": height, "top": top, "bottom": height - bottom, "left": left,
            "right": width - right, "grid": grid, "slots": slots, "seps": seps, "stage_labels": stage_labels,
            "bars": bars, "hide_n": False}


def stack_chart(slots: list[dict], data: dict, options: list[tuple[str, str]], t, lang: str, width: int = 1024,
                height: int = 230) -> dict[str, Any]:
    """Single choice: data = {(stage_id, key): {option_id: count}} -> 100 % stacked bars with 2 px gaps.
    Segment classes ``viz-s1``…``viz-sN`` follow the option order."""
    top, bottom, left, right = 46, 52, 52, 12
    slots = [dict(s) for s in slots]
    band, seps, stage_labels = _frame(slots, width, left, right, t)
    ph = height - top - bottom
    grid = [{"y": round(top + ph * (100 - v) / 100, 1), "label": f"{v} %"} for v in (0, 50, 100)]
    cols, bw = [], min(34, band * .5)
    for sl in slots:
        v = data.get((sl["stage"], sl["key"]))
        if not v or not sum(v.values()):
            sl["n"] = None
            continue
        n = sum(v.values())
        sl["n"] = n
        segs, yb = [], top + ph
        for i, (oid, olabel) in enumerate(options):
            c = v.get(oid, 0)
            if not c:
                continue
            h = ph * c / n
            segs.append({"y": round(yb - h + 1, 1), "h": round(h - 2, 1), "cls": f"viz-s{i + 1}",
                         "title": t("viz.tt_stack", stage=sl["stage_name"], label=sl["label"] or sl["sub"],
                                    sub=sl["sub"], option=olabel, c=c, n=n, pct=pct(c, n))})
            yb -= h
        cols.append({"x": round(sl["cx"] - bw / 2, 1), "w": round(bw, 1), "segs": segs, "current": sl["current"]})
    return {"kind": STACK, "width": width, "height": height, "top": top, "bottom": height - bottom, "left": left,
            "right": width - right, "grid": grid, "slots": slots, "seps": seps, "stage_labels": stage_labels,
            "cols": cols, "legend": [{"cls": f"viz-s{i + 1}", "label": l} for i, (_o, l) in enumerate(options)],
            "hide_n": False}


def multi_chart(slots: list[dict], data: dict, options: list[tuple[str, str]], t, lang: str, width: int = 1024,
                row_h: int = 60) -> dict[str, Any]:
    """Checkboxes: data = {(stage_id, key): ({option_id: count}, n_entries)} -> one row per option (small
    multiples); a bar per period = share of entries where the option is ticked (rows do not sum to 100 %)."""
    left, right, top = 200, 12, 6
    slots = [dict(s) for s in slots]
    band = (width - left - right) / max(len(slots), 1)
    for i, sl in enumerate(slots):
        sl["cx"] = round(left + band * (i + .5), 1)
    seps = [{"x": round(left + band * i, 1)} for i in range(1, len(slots))
            if slots[i]["stage"] != slots[i - 1]["stage"]]
    rows, bw = [], min(28, band * .5)
    for j, (oid, olabel) in enumerate(options):
        y0 = top + j * row_h
        bars = []
        for sl in slots:
            v = data.get((sl["stage"], sl["key"]))
            if not v or not v[1]:
                continue
            counts, n = v
            c = counts.get(oid, 0)
            share = 100 * c / n
            h = max((row_h - 18) * share / 100, 1.5 if c == 0 else 0)
            bars.append({"x": round(sl["cx"] - bw / 2, 1), "w": round(bw, 1), "y": round(y0 + row_h - 4 - h, 1),
                         "h": round(h, 1), "cx": sl["cx"], "label": f"{pct(c, n)} %", "zero": c == 0,
                         "current": sl["current"],
                         "title": t("viz.tt_multi", option=olabel, label=sl["label"] or sl["sub"], sub=sl["sub"], c=c,
                                    n=n, pct=pct(c, n))})
        rows.append({"y": y0, "base": y0 + row_h - 4, "label": olabel, "bars": bars})
    for sl in slots:
        v = data.get((sl["stage"], sl["key"]))
        sl["n"] = v[1] if v else None
    height = top + len(options) * row_h + 40
    return {"kind": MULTI, "width": width, "height": height, "left": left, "right": width - right, "top": top,
            "bottom": top + len(options) * row_h, "slots": slots, "seps": seps, "rows": rows, "grid": [],
            "stage_labels": [], "hide_n": False}


# --------------------------------------------------------------------------- datasets

def _slot_of(slots_by_stage: dict[int, list[dict]], stage_id: int, entry: Entry, tz) -> dict | None:
    sl_list = slots_by_stage.get(stage_id) or []
    if not sl_list:
        return None
    if sl_list[0]["native"]:
        return next((sl for sl in sl_list if sl["key"] == entry.period_key), None)
    d = entry_day(entry, tz)
    return next((sl for sl in sl_list if sl["start"] <= d <= sl["end"]), None)


def _accumulate(kind: str, bucket: dict, key, value: Any, qtype: str) -> None:
    if kind == LINE:
        if isinstance(value, int) and not isinstance(value, bool):
            bucket.setdefault(key, []).append(value)
    elif kind == BAR:
        if isinstance(value, bool):
            yes, n = bucket.get(key, (0, 0))
            bucket[key] = (yes + (1 if value else 0), n + 1)
    elif kind == STACK:
        if value not in (None, ""):
            counts = bucket.setdefault(key, {})
            counts[str(value)] = counts.get(str(value), 0) + 1
    elif kind == MULTI:
        if isinstance(value, list):
            counts, n = bucket.get(key, ({}, 0))
            for v in value:
                counts[str(v)] = counts.get(str(v), 0) + 1
            bucket[key] = (counts, n + 1)


def chart_filters(db: Session, c: Campaign, viewer_role: str, t, lang: str) -> dict[str, Any]:
    """Options of the Dynamique filter form: stages (checkboxes) and respondents (select; labels follow the
    anonymity rules for readers)."""
    sch = C.schedule(c)
    rmap = roles_map(db)
    from .answering import answering_pairs              # v9.15.1: only places that ask the person something
    emails = sorted({email for _sid, email in answering_pairs(db, [sd.stage for sd in sch])})
    users = respondent_users(db, emails)
    cache = AnonCache(db)
    who = []
    for e in emails:
        u = users.get(e)
        if u is None:
            continue
        label, kind = respondent_label(db, u.name or e, e, rmap.get(e, TEACHER), viewer_role, t, lang, cache)
        if kind == "anon":
            continue  # anonymous teachers cannot be singled out by readers
        who.append({"user_id": u.id, "label": label, "kind": kind})
    who.sort(key=lambda w: w["label"].lower())
    return {"stages": [{"id": sd.stage.id, "title": C.stage_title(sd.stage, lang), "periodicity": sd.stage.periodicity}
                       for sd in sch], "who": who,
            "has_free_or_daily": any(sd.stage.periodicity in (P.FREE, P.DAILY) for sd in sch)}


SERIES_CLS = {TEACHER: "line", PARENT: "line3", STUDENT: "line2"}
GBAR_CLS = {TEACHER: "r-t", PARENT: "r-p", STUDENT: "r-s"}
ROLE_ORDER = (TEACHER, PARENT, STUDENT)


def viewer_series_roles(db: Session, viewer_role: str, viewer_email: str | None) -> set[str]:
    """Role series a viewer may see (R6.4): everybody with access to the campaign sees teachers, parents (the
    average of ALL parents, owner 2026-11-30) and the student's answers given IN this campaign; the student's
    self-assessment from OTHER campaigns (linked by "Même indicateur") only when that campaign is granted to the
    reader / parent (admin: always) — filtered in :func:`indicator_charts`."""
    return set(ROLE_ORDER)


def add_series3(chart: dict, data: dict, name: str, t, lang: str) -> dict:
    """Parents series on a line chart (R6.4): average only, triangle markers dodged 12 px LEFT, same y scale."""
    top, ph = chart["top"], chart["bottom"] - chart["top"]
    vmin, vmax = chart["vmin"], chart["vmax"]
    span = (vmax - vmin) or 1

    def y(v: float) -> float:
        return round(top + ph * (vmax - v) / span, 1)
    pts, runs, run = [], [], []
    for sl in chart["slots"]:
        vals = data.get((sl["stage"], sl["key"]))
        if vals:
            m = sum(vals) / len(vals)
            p = {"x": round(sl["cx"] - 12, 1), "y": y(m), "mean": dec(m, lang), "n": len(vals),
                 "current": sl["current"],
                 "title": t("viz.tt_s3", name=name, label=sl["label"] or sl["sub"], sub=sl["sub"], mean=dec(m, lang),
                            n=len(vals))}
            pts.append(p)
            run.append(p)
        else:
            if run:
                runs.append(run)
            run = []
    if run:
        runs.append(run)
    chart["s3"] = {"name": name, "pts": pts,
                   "paths": [" ".join(("M" if i == 0 else "L") + f"{p['x']},{p['y']}" for i, p in enumerate(r))
                             for r in runs]}
    return chart


def grouped_bar_chart(slots: list[dict], by_role: dict[str, dict], roles: list[str], t, lang: str,
                      width: int = 1024, height: int = 230) -> dict[str, Any]:
    """Yes/no answered by several roles (R6.4): grouped bars (% Oui) per period, one bar per role (classes
    ``r-t`` / ``r-p`` / ``r-s``). by_role = {role: {(stage, key): (yes, n)}}."""
    g = bar_chart(slots, {}, t, lang, width=width, height=height)
    top, ph = g["top"], g["bottom"] - g["top"]
    band = g["slots"][1]["cx"] - g["slots"][0]["cx"] if len(g["slots"]) > 1 else (g["right"] - g["left"])
    bw = min(18, band * .18)
    names = {TEACHER: t("viz.series_teachers"), PARENT: t("viz.series_parents"), STUDENT: t("viz.series_student")}
    bars = []
    for sl in g["slots"]:
        total = 0
        for i, role in enumerate(roles):
            off = i - (len(roles) - 1) / 2
            v = by_role.get(role, {}).get((sl["stage"], sl["key"]))
            if not v or not v[1]:
                continue
            total += v[1]
            h = max(ph * (100 * v[0] / v[1]) / 100, 1.5)
            x = round(sl["cx"] + off * (bw + 9) - bw / 2, 1)
            bars.append({"x": x, "w": round(bw, 1), "y": round(top + ph - h, 1), "h": round(h, 1),
                         "cls": GBAR_CLS[role], "role": role, "cx": round(x + bw / 2, 1), "label": str(pct(*v)),
                         "current": sl["current"],
                         "title": t("viz.tt_gbar", role=names[role], label=sl["label"] or sl["sub"], sub=sl["sub"],
                                    yes=v[0], n=v[1], pct=pct(*v))})
        sl["n"] = total or None
    g["kind"] = "gbar"
    g["gbars"] = bars
    g["bars"] = []
    return g


def _pl(t, lang: str, key: str, n: int) -> str:
    from baltcore_auth.mail import plural_form
    return t(f"{key}_{plural_form(lang, n)}", n=n)


def _holiday_marks(g: dict, slots_stage: dict[int, Stage], cal, t, lang: str, show_category: bool) -> None:
    """R6.6: mark optional slots (``sl.off``) and add merged shaded bands ``g["holidays"]`` = [{x, w, label}]."""
    sl_list = g["slots"]
    if not sl_list:
        g["holidays"] = []
        return
    n = len(sl_list)
    band = (g["right"] - g["left"]) / max(n, 1)
    hol: list[dict] = []
    for i, sl in enumerate(sl_list):
        st = slots_stage.get(sl["stage"])
        school = bool(st.school_days_only) if st is not None else True
        k = cal.period_kind(sl["start"], sl["end"], school)
        sl["off"] = k
        if not k:
            continue
        x0 = round(g["left"] + band * i, 1)
        label = cal.period_title(sl["start"], sl["end"], t, lang, show_category, school)
        if hol and abs(hol[-1]["x"] + hol[-1]["w"] - x0) < 1 and hol[-1]["label"] == label:
            hol[-1]["w"] = round(hol[-1]["w"] + band, 1)
        else:
            hol.append({"x": x0, "w": round(band, 1), "label": label, "kind": k})
    word, abbr = t("viz.vac_word"), t("viz.vac_abbr")
    for h in hol:      # band label above the plot: "Vacances" abbreviated (mockup 100); the note keeps the full label
        h["short"] = re.sub(rf"\b{re.escape(word)}\b", abbr, h["label"], flags=re.IGNORECASE) \
            if h["kind"] == "vac" and word else h["label"]
    g["holidays"] = hol


def indicator_charts(db: Session, c: Campaign, today: date, tz, t, lang: str, *, viewer_role: str,
                     viewer_email: str | None = None, stage_ids: set[int] | None = None, who: int | None = None,
                     gran: str = WEEK, date_from: date | None = None, date_to: date | None = None,
                     width: int = 1024, roles: set[str] | None = None) -> list[dict]:
    """Dynamique of a campaign: one chart per indicator (questions linked by "Même indicateur", else one per
    question) of a chartable type found in the selected stages. Each chart dict (shape of mockup charts.html /
    _camp.chart_card): {id, title, type, kind, c (geometry), meta [str], legend [{cls, label}] | None, desc,
    thead [str], rows [[cells]], open (bool), question_ids, roles (series shown), main_role}.

    Round 6 (R6.4) — series per ROLE of the author at writing time: Enseignants (average + min–max band),
    Parents (average, ``c.s3``, triangles dodged left), Élève (``c.s2``, squares dodged right; the student's answers
    in this campaign plus his self-assessment from OTHER campaigns linked by "Même indicateur"). The main series
    is the first role (teacher, parent, student) with data (else the first role answering the question); a
    question answered by one non-teacher role is labelled "<role> uniquement" (assumption 64). ``roles`` = the
    "Afficher" checkboxes (default all). Yes/no answered by several roles → grouped bars (``kind == "gbar"``);
    choice / checkboxes: one chart per role with data (title "… — Parents"). ``c.holidays`` = shaded optional
    periods, ``slot.off`` = their kind (R6.6).

    Aggregation: per period of each stage (once / weekly / daily-by-day: ``period_key``; daily-by-week and free:
    the slot containing the entry's observation day). ``who`` = one author's user id (only his series, no band).
    Hidden questions are charted only when they hold data in the selection.

    ``viewer_role`` (required) / ``viewer_email``: readers and parents with a grant may not single out an
    anonymous teacher or anyone outside the filter list (``who`` not allowed → ValueError) and see the
    self-assessment from other campaigns only when granted (owner decision); the admin sees everything. Unknown
    ``gran`` → week; the date range is clamped to the stages and the x axis capped at ``MAX_SLOTS``."""
    from .offdays import calendar_for
    if gran not in (WEEK, DAY):
        gran = WEEK
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    if who is not None and viewer_role != ADMIN:
        allowed = {w["user_id"] for w in chart_filters(db, c, viewer_role, t, lang)["who"]}
        if who not in allowed:
            raise ValueError("who not allowed for this viewer")
    s2_campaigns = None if viewer_role == ADMIN else (
        reader_campaign_ids(db, viewer_email or "") if viewer_role in READ_ROLES else set())
    shown_roles = [r for r in ROLE_ORDER if r in viewer_series_roles(db, viewer_role, viewer_email)
                   and (roles is None or r in roles)]
    sch = C.schedule(c)
    sds = [sd for sd in sch if stage_ids is None or sd.stage.id in stage_ids]
    if not sds or not shown_roles:
        return []
    cal = calendar_for(db, c)
    show_cat = viewer_role in (ADMIN, PARENT)
    rmap = roles_map(db)
    sid_set = {sd.stage.id for sd in sds}
    stage_by_id = {sd.stage.id: sd.stage for sd in sds}
    questions = list(db.scalars(select(Question).where(Question.stage_id.in_(sid_set),
                                                       Question.type.in_(CHART_TYPES))).all())
    pos = {sd.stage.id: i for i, sd in enumerate(sds)}
    questions.sort(key=lambda q: (pos[q.stage_id], q.position, q.id))
    groups: dict[Any, list[Question]] = {}
    for q in questions:
        groups.setdefault(("i", group_key(q)) if group_key(q) else ("q", q.id), []).append(q)
    list_opts = qstore.list_options(db)
    entries = list(db.scalars(select(Entry).where(Entry.stage_id.in_(sid_set))).all())
    users = {u.id: u for u in db.scalars(select(User).where(User.id.in_({e.user_id for e in entries}))).all()} \
        if entries else {}
    names = {TEACHER: t("viz.series_teachers"), PARENT: t("viz.series_parents"), STUDENT: t("viz.series_student")}

    def role_of(e: Entry) -> str:  # role at writing time (review N1)
        if e.author_role in ROLE_ORDER:
            return e.author_role
        u = users.get(e.user_id)
        r = rmap.get(norm(u.email)) if u is not None else None
        return r if r in ROLE_ORDER else TEACHER

    charts: list[dict] = []
    for gi, (gkey, members) in enumerate(groups.items()):
        q0 = members[0]
        kind = KIND_OF[q0.type]
        m_stage = {q.stage_id: q for q in members}
        g_sds = [sd for sd in sds if sd.stage.id in m_stage]
        slots, truncated = slots_info(g_sds, today, t, lang, gran, date_from, date_to)
        if not slots:
            continue
        by_stage: dict[int, list[dict]] = {}
        for sl in slots:
            by_stage.setdefault(sl["stage"], []).append(sl)
        data_by_role: dict[str, dict] = {r: {} for r in ROLE_ORDER}
        for e in entries:
            q = m_stage.get(e.stage_id)
            if q is None or q.key not in (e.answers or {}):
                continue
            if who is not None and e.user_id != who:
                continue
            sl = _slot_of(by_stage, e.stage_id, e, tz)
            if sl is None:
                continue
            _accumulate(kind, data_by_role[role_of(e)], (sl["stage"], sl["key"]), e.answers[q.key], q.type)
        if not any(data_by_role.values()) and all(q.hidden for q in members):
            continue
        q_roles = [r for r in ROLE_ORDER if any(r in C.question_roles(q) for q in members)]
        with_data = [r for r in ROLE_ORDER if data_by_role[r]]
        main_role = next((r for r in with_data if r in shown_roles), None) \
            or next((r for r in q_roles if r in shown_roles), None) or shown_roles[0]
        d0 = qstore.to_dict(q0, list_opts)
        title = d0["label"][lang]
        options = [(o["id"], o["label"][lang]) for o in d0["options"]]
        if kind in (STACK, MULTI):
            seen = {o for o, _ in options}
            for q in members[1:]:      # union of options across linked questions (by id)
                for o in qstore.to_dict(q, list_opts)["options"]:
                    if o["id"] not in seen:
                        options.append((o["id"], o["label"][lang]))
                        seen.add(o["id"])
        stages_txt = ", ".join(C.stage_title(sd.stage, lang) for sd in g_sds)
        base_meta = [t("viz.meta_same", stages=stages_txt) if len(g_sds) > 1 else
                     t("viz.meta_only", stage=C.stage_title(g_sds[0].stage, lang))] if len(sch) > 1 else []
        if len(q_roles) == 1 and q_roles[0] != TEACHER and len(ROLE_ORDER) > 1 and q0.roles:
            base_meta.insert(0, t("viz.meta_only_role", role=names[q_roles[0]]))
        def same_question(roles_: list[str]) -> str:
            """"Même question : Enseignants + Parents (étape 2)" (mockup 100): the stage numbers are added when
            the question has several roles in only some stages of the indicator."""
            txt = " + ".join(names[r] for r in roles_)
            multi = [sd.stage.position for sd in g_sds
                     if sum(r in C.question_roles(m_stage[sd.stage.id]) for r in roles_) > 1]
            if multi and len(multi) < len(g_sds):
                nums = ", ".join(str(n) for n in multi)
                txt += " (" + t("viz.meta_qstage_one" if len(multi) == 1 else "viz.meta_qstage_other", n=nums) + ")"
            return t("viz.meta_same_question", roles=txt)

        student_main = main_role == STUDENT
        who_txt = t("viz.who_student") if student_main else t("viz.who_all")
        if who is not None:
            u = db.get(User, who)
            who_txt = (u.name or u.email) if u else ""

        def finish(chart: dict, g: dict, meta: list[str], data_main: dict) -> None:
            single = who is not None or len({r.email for sd in g_sds for r in sd.stage.respondents}) == 1
            if single and any(len(sl["key"]) == 10 for sl in slots):   # assumption 34
                g["hide_n"] = True
            g["truncated"] = truncated                                   # review N2
            g["first_shown"] = slots[0]["start"]
            chart["truncated"], chart["first_shown"] = truncated, slots[0]["start"]
            _holiday_marks(g, stage_by_id, cal, t, lang, show_cat)       # R6.6
            if chart.pop("row_off", False) and len(g["slots"]) == len(chart.get("rows") or []):
                for sl_, row_ in zip(g["slots"], chart["rows"]):     # mockup 100: "S52 · 21.12 (vacances)"
                    if sl_.get("off"):
                        row_[0] = f"{row_[0]} {t('viz.row_off')}"
            chart["c"] = g
            chart["meta"] = meta
            chart["data"] = data_main
            chart["mobile_periods"] = mobile_period_rows(chart)
            charts.append(chart)

        if kind == LINE:
            data = data_by_role[main_role]
            chart: dict[str, Any] = {"id": f"c-{gi + 1}", "title": title, "kind": kind, "main_role": main_role,
                                     "question_ids": [q.id for q in members], "open": False}
            meta = list(base_meta)
            band_on = who is None and main_role == TEACHER
            g = line_chart(slots, data, q0.min, q0.max, t, lang, width=width, band_on=band_on)
            chart["type"] = t("viz.scale_type", min=q0.min, max=q0.max)
            meta.append(t("viz.meta_mean" if band_on else "viz.meta_answer", who=who_txt))
            if band_on:
                legend_main = t("viz.legend_band")
            elif main_role == PARENT:
                legend_main = t("viz.legend_parents")
            else:
                legend_main = t("viz.legend_student" if student_main else "viz.legend_one")
            legend = [{"cls": "line" if band_on else "line only", "label": legend_main}]
            extras = []
            p_data = data_by_role[PARENT] if (main_role != PARENT and PARENT in shown_roles and who is None) else {}
            if p_data:
                add_series3(g, p_data, names[PARENT], t, lang)
                extras.append(PARENT)
            s2: dict = {}
            if main_role != STUDENT and STUDENT in shown_roles and who is None:
                for k_, v_ in data_by_role[STUDENT].items():
                    s2.setdefault(k_, []).extend(v_)
                if group_key(q0) is not None:
                    for k_, v_ in _self_series(db, q0, sid_set, slots, rmap, tz, s2_campaigns).items():
                        s2.setdefault(k_, []).extend(v_)
            camps = []
            if s2:
                add_series(g, s2, t("viz.self_series"), t, lang)
                extras.append(STUDENT)
                camps = sorted({db.get(Stage, q.stage_id).campaign_id for q in _linked_other(db, q0, sid_set)
                                if s2_campaigns is None or db.get(Stage, q.stage_id).campaign_id in s2_campaigns})
            if extras:
                # mockup 100: "Même question : … (étape 2)" then "Même indicateur : 3 étapes + « … » (élève)";
                # no "Moyenne par période" line (the legend says it)
                meta = list(base_meta)
                ind = []
                if len(g_sds) > 1:
                    ind.append(_pl(t, lang, "viz.meta_ind_stages", len(g_sds)))
                for cid in camps:
                    ind.append(t("viz.meta_ind_self", campaign=C.campaign_name(db.get(Campaign, cid), lang)))
                if ind:
                    meta = [m for m in meta if not m.startswith(t("viz.meta_same", stages="").rstrip())
                            and m != t("viz.meta_only", stage=C.stage_title(g_sds[0].stage, lang))]
                    meta.append(t("viz.meta_ind", items=" + ".join(ind)))
                # same question = roles answering THIS question (the student's series may come only via the indicator)
                sq = [main_role] + [r for r in extras if data_by_role[r] and r in q_roles]
                if len(sq) > 1:
                    meta.insert(0, same_question(sq))
            if extras:
                legend = [{"cls": SERIES_CLS[main_role] if not band_on else "line",
                           "label": t("viz.legend_teachers") if main_role == TEACHER else legend_main}]
                if PARENT in extras:
                    legend.append({"cls": "line3", "label": t("viz.legend_parents")})
                if STUDENT in extras:
                    legend.append({"cls": "line2", "label": t("viz.legend_self")})
                thead = [t("viz.th_period"), t("viz.th_teachers") if main_role == TEACHER else
                         t("viz.th_parents") if main_role == PARENT else t("viz.th_student"), "n"]
                if PARENT in extras:
                    thead += [t("viz.th_parents"), "n"]
                if STUDENT in extras:
                    thead += [t("viz.th_self"), t("viz.th_self_n")]
                rows = []
                for sl in slots:
                    k_ = (sl["stage"], sl["key"])
                    row = [_row_label(sl), _mean(data, sl, lang), len(data.get(k_, [])) or "—"]
                    if PARENT in extras:
                        row += [_mean(p_data, sl, lang), len(p_data.get(k_, [])) or "—"]
                    if STUDENT in extras:
                        row += [_mean(s2, sl, lang), len(s2.get(k_, [])) or "—"]
                    rows.append(row)
                chart["thead"], chart["rows"], chart["open"], chart["row_off"] = thead, rows, True, True
            else:
                chart["thead"] = [t("viz.th_period"), t("viz.th_mean"), t("viz.th_min"), t("viz.th_max"),
                                  t("viz.th_answers")]
                chart["rows"] = []
                for sl in slots:
                    v = data.get((sl["stage"], sl["key"]))
                    chart["rows"].append([_row_label(sl), _mean(data, sl, lang), min(v) if v else "—",
                                          max(v) if v else "—", len(v) if v else (t("viz.future") if sl["future"] else 0)])
            chart["legend"] = legend
            chart["roles"] = [main_role] + extras
            chart["desc"] = t("viz.desc_line", title=title, min=q0.min, max=q0.max)
            finish(chart, g, meta, data)
            continue
        if kind == BAR:
            chart = {"id": f"c-{gi + 1}", "title": title, "kind": kind, "main_role": main_role,
                     "question_ids": [q.id for q in members], "open": False, "type": t("qtype.yesno")}
            meta = list(base_meta)
            self_labels = []
            if who is None and STUDENT in shown_roles and main_role != STUDENT and group_key(q0) is not None:
                sb = _self_series(db, q0, sid_set, slots, rmap, tz, s2_campaigns, kind=BAR)
                if sb:           # the student's linked yes/no question joins the grouped bars (mockup 102)
                    stud = dict(data_by_role[STUDENT])
                    for k_, (y_, n_) in sb.items():
                        y0, n0 = stud.get(k_, (0, 0))
                        stud[k_] = (y0 + y_, n0 + n_)
                    data_by_role[STUDENT] = stud
                    self_labels = sorted({qstore.to_dict(q, list_opts)["label"][lang]
                                          for q in _linked_other(db, q0, sid_set) if q.type == q0.type
                                          and (s2_campaigns is None
                                               or db.get(Stage, q.stage_id).campaign_id in s2_campaigns)})
            bar_roles = [r for r in shown_roles if data_by_role[r]] if who is None else [main_role]
            if len(bar_roles) > 1:
                g = grouped_bar_chart(slots, data_by_role, bar_roles, t, lang, width=width)
                chart["kind"] = "gbar"
                sq = [r for r in bar_roles if r in q_roles and not (r == STUDENT and self_labels
                                                                    and STUDENT not in C.question_roles(q0))]
                if self_labels:          # "Même indicateur : « J'ai fait mes devoirs » (élève)" (mockup 102)
                    meta = [m for m in meta if m != t("viz.meta_only", stage=C.stage_title(g_sds[0].stage, lang))]
                    items = ([_pl(t, lang, "viz.meta_ind_stages", len(g_sds))] if len(g_sds) > 1 else []) + \
                        [t("viz.meta_ind_self", campaign=lb) for lb in self_labels]
                    meta = [m for m in meta if not m.startswith(t("viz.meta_same", stages="").rstrip())]
                    meta.append(t("viz.meta_ind", items=" + ".join(items)))
                if len(sq) > 1:
                    meta.insert(0, same_question(sq))
                meta.append(t("viz.meta_yes_roles", unit=t("viz.unit_week" if gran == WEEK else "viz.unit_day")))
                chart["legend"] = [{"cls": GBAR_CLS[r], "label": names[r]} for r in bar_roles]
                chart["thead"] = [t("viz.th_period")] + [names[r] for r in bar_roles]
                chart["rows"] = []
                for sl in slots:
                    row = [_row_label(sl)]
                    for r in bar_roles:
                        v = data_by_role[r].get((sl["stage"], sl["key"]))
                        row.append(f"{pct(*v)} % ({v[0]}/{v[1]})" if v and v[1] else "—")
                    chart["rows"].append(row)
                chart["roles"] = bar_roles
                chart["row_off"] = True               # mockup 102 rows: "S52 · 21.12 (vacances)"
                chart["desc"] = t("viz.desc_bar", title=title)
                finish(chart, g, meta, {r: data_by_role[r] for r in bar_roles})
                continue
            data = data_by_role[bar_roles[0] if bar_roles else main_role]
            g = bar_chart(slots, data, t, lang, width=width)
            meta.append(t("viz.meta_yes"))
            chart["legend"] = None
            chart["desc"] = t("viz.desc_bar", title=title)
            chart["thead"] = [t("viz.th_period"), t("viz.th_yes"), t("viz.th_no"), t("viz.th_share_yes")]
            chart["rows"] = []
            for sl in slots:
                v = data.get((sl["stage"], sl["key"]))
                if v and v[1]:
                    chart["rows"].append([_row_label(sl), v[0], v[1] - v[0], f"{pct(v[0], v[1])} %"])
                else:
                    chart["rows"].append([_row_label(sl), "—", "—", t("viz.future") if sl["future"] else "—"])
            chart["roles"] = [bar_roles[0] if bar_roles else main_role]
            finish(chart, g, meta, data)
            continue
        # choice / list / checkboxes: one chart per role with data (main role first)
        chart_roles = [main_role] + [r for r in shown_roles if r != main_role and data_by_role[r] and who is None]
        for ri, role in enumerate(chart_roles):
            data = data_by_role[role]
            ctitle = title if ri == 0 else t("viz.title_role", title=title, role=names[role])
            chart = {"id": f"c-{gi + 1}" + (f"-{role}" if ri else ""), "title": ctitle, "kind": kind,
                     "main_role": role, "roles": [role], "question_ids": [q.id for q in members], "open": True}
            meta = list(base_meta)
            if len(chart_roles) > 1:
                meta.insert(0, t("viz.meta_only_role", role=names[role]))
            if kind == STACK:
                g = stack_chart(slots, data, options, t, lang, width=width)
                chart["type"] = t(f"qtype.{q0.type}")
                meta.append(t("viz.meta_stack"))
                chart["legend"] = g["legend"]
                chart["desc"] = t("viz.desc_stack", title=ctitle)
                chart["thead"] = [t("viz.th_period")] + [l for _o, l in options] + [t("viz.th_answers")]
                chart["rows"] = []
                for sl in slots:
                    v = data.get((sl["stage"], sl["key"]))
                    if v:
                        chart["rows"].append([_row_label(sl)] + [v.get(o, 0) for o, _l in options] + [sum(v.values())])
                    else:
                        chart["rows"].append([_row_label(sl)] + ["—" for _ in options]
                                             + [t("viz.future") if sl["future"] else 0])
            else:
                g = multi_chart(slots, data, options, t, lang, width=width)
                chart["type"] = t("qtype.checks")
                meta += [t("viz.meta_checks"), t("viz.meta_checks_note")]
                chart["legend"] = None
                chart["desc"] = t("viz.desc_multi", title=ctitle)
                chart["thead"] = [t("viz.th_period"), t("viz.th_entries")] + [l for _o, l in options]
                chart["rows"] = []
                for sl in slots:
                    v = data.get((sl["stage"], sl["key"]))
                    if v and v[1]:
                        chart["rows"].append([_row_label(sl), v[1]] + [f"{pct(v[0].get(o, 0), v[1])} %"
                                                                     for o, _l in options])
                    else:
                        chart["rows"].append([_row_label(sl), 0] + ["—" for _ in options])
            finish(chart, g, meta, data)
    return charts


def mobile_period_rows(chart: dict) -> list[dict]:
    """Template-ready vertical mobile list; the responsive template performs no chart arithmetic."""
    head, rows = chart.get("thead") or [], chart.get("rows") or []
    if len(head) < 2:
        return []
    out = []
    kind = chart.get("kind")
    legends = [x.get("label", "") for x in (chart.get("legend") or [])]
    for row in rows:
        if not row:
            continue
        series: list[dict] = []
        if kind == LINE and len(row) == 5 and len(chart.get("roles") or []) == 1:
            series.append({"label": legends[0] if legends else head[1], "value": row[1], "n": row[4]})
        elif kind == LINE and (len(row) - 1) % 2 == 0:
            for i, col in enumerate(range(1, len(row), 2)):
                series.append({"label": legends[i] if i < len(legends) else head[col],
                               "value": row[col], "n": row[col + 1]})
        elif kind == BAR and len(row) >= 4:
            n = row[1] + row[2] if isinstance(row[1], int) and isinstance(row[2], int) else None
            series.append({"label": head[3], "value": row[3], "n": n})
        elif kind == STACK and len(row) >= 3:
            total = row[-1]
            series.extend({"label": head[i], "value": row[i], "n": total} for i in range(1, len(row) - 1))
        elif kind == MULTI and len(row) >= 3:
            series.extend({"label": head[i], "value": row[i], "n": row[1]} for i in range(2, len(row)))
        else:
            series.extend({"label": head[i], "value": row[i], "n": None} for i in range(1, len(row)))
        out.append({"period": row[0], "series": series})
    return out


def _row_label(sl: dict) -> str:
    return f"{sl['label']} · {sl['sub']}" if sl["label"] else sl["sub"]


def _mean(data: dict, sl: dict, lang: str) -> str:
    v = data.get((sl["stage"], sl["key"]))
    return dec(sum(v) / len(v), lang) if v else "—"


def _linked_other(db: Session, q0: Question, sid_set: set[int]) -> list[Question]:
    key = group_key(q0)
    if key is None:
        return []
    return [q for q in db.scalars(select(Question).where(Question.link_key == key)).all()
            if q.stage_id not in sid_set and q.stage_id is not None]


def _self_series(db: Session, q0: Question, sid_set: set[int], slots: list[dict], rmap: dict, tz,
                 allowed_campaigns: set[int] | None, kind: str = LINE) -> dict:
    """Student answers to questions linked to ``q0`` in stages outside this campaign selection, placed in the
    slot containing their observation day: {(stage_id, key): [values]}. ``allowed_campaigns`` None = every
    campaign (admin); else only those campaigns (reader grants)."""
    others = [q for q in _linked_other(db, q0, sid_set)
              if q.type == q0.type and (q.min, q.max) == (q0.min, q0.max)
              and (allowed_campaigns is None or db.get(Stage, q.stage_id).campaign_id in allowed_campaigns)]
    if not others:
        return {}
    by_stage = {q.stage_id: q for q in others}
    out: dict = {}
    rows = db.execute(select(Entry, User.email).join(User, Entry.user_id == User.id)
                      .where(Entry.stage_id.in_(list(by_stage)))).all()
    for e, email in rows:
        if (e.author_role or rmap.get(norm(email))) != STUDENT:
            continue
        q = by_stage[e.stage_id]
        v = (e.answers or {}).get(q.key)
        d = entry_day(e, tz)
        sl = next((s for s in slots if s["start"] <= d <= s["end"]), None)
        if sl is None:
            continue
        if kind == BAR:          # yes/no linked by "Même indicateur" (mockup 102): (yes, n) per slot
            _accumulate(BAR, out, (sl["stage"], sl["key"]), v, q.type)
        elif isinstance(v, int) and not isinstance(v, bool):
            out.setdefault((sl["stage"], sl["key"]), []).append(v)
    return out
