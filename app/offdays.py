"""Off-day engine (R6.6, assumptions 46, 47, 71, 79–84) — one place deciding which days / periods are optional.

A day is OFF for a stage when it is
* a weekend day and the stage is "jours d'école uniquement",
* a public holiday of the campaign's list (Lituanie / France),
* inside a period of the campaign's school-holiday series,
* inside a student absence (student-wide, every campaign).

A period (daily day, ISO week, once) is OPTIONAL only if EVERY day in it is off (46, 81). Optional periods: no reminder,
no missed-period mail, not counted in fill totals (47), the form stays open, answers given anyway are kept and shown
"Rempli" (83). Period label precedence: a single public holiday → "ferie"; any school-holiday weekday → "vac"
(holiday + absence → Vacances, 82); else any absence day → "absent"; else (weekend + public holidays) "ferie".
The absence CATEGORY is shown only to the admin and parents (``show_category``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import holidays as H
from .db import Absence, Campaign, HolidaySeries

FERIE, VAC, ABSENT = "ferie", "vac", "absent"
OFF_KINDS = (FERIE, VAC, ABSENT)


class LazyPublicHolidays(dict):
    """date -> names {fr, lt, en}; the public holidays of ``code`` are computed by rule for each year the first time
    a day of that year is looked up (review nit: no fixed window). ``code`` None = a fixed dict (tests)."""

    def __init__(self, code: str | None = None, data: dict | None = None):
        super().__init__(data or {})
        self.code = code
        self._years: set[int] = set()

    def _ensure(self, year: int) -> None:
        if self.code is None or year in self._years:
            return
        self._years.add(year)
        for d, names in H.public_holidays(self.code, date(year, 1, 1), date(year, 12, 31)).items():
            dict.__setitem__(self, d, names)

    def __contains__(self, d) -> bool:
        if isinstance(d, date):
            self._ensure(d.year)
        return dict.__contains__(self, d)

    def __getitem__(self, d):
        if isinstance(d, date):
            self._ensure(d.year)
        return dict.__getitem__(self, d)

    def get(self, d, default=None):
        if isinstance(d, date):
            self._ensure(d.year)
        return dict.get(self, d, default)

    def between(self, start: date, end: date) -> list[tuple[date, dict]]:
        for y in range(start.year, end.year + 1):
            self._ensure(y)
        return sorted((d, n) for d, n in dict.items(self) if start <= d <= end)


@dataclass
class OffCalendar:
    """Off days of one campaign. Build with :func:`calendar_for`."""
    public: dict[date, dict] = field(default_factory=dict)          # date -> names {fr, lt, en}
    vacations: list = field(default_factory=list)                   # [HolidayPeriod]
    absences: list = field(default_factory=list)                    # [Absence]
    code: str = H.LT

    def __post_init__(self) -> None:
        if not isinstance(self.public, LazyPublicHolidays):
            self.public = LazyPublicHolidays(None, dict(self.public))

    # ---- days
    def holiday_name(self, d: date, lang: str) -> str | None:
        names = self.public.get(d)
        return (names.get(lang) or names.get("fr")) if names else None

    def vacation(self, d: date):
        return next((p for p in self.vacations if p.start <= d <= p.end), None)

    def absence(self, d: date):
        return next((a for a in self.absences if a.start <= d <= a.end), None)

    def day_kind(self, d: date, school_days_only: bool = True) -> str | None:
        """'ferie' | 'vac' | 'absent' | 'weekend' | None (day-level precedence: Férié > Vacances > Absent)."""
        if d in self.public:
            return FERIE
        if self.vacation(d) is not None:
            return VAC
        if self.absence(d) is not None:
            return ABSENT
        if school_days_only and d.weekday() >= 5:
            return "weekend"
        return None

    def day_off(self, d: date, school_days_only: bool = True) -> bool:
        return self.day_kind(d, school_days_only) is not None

    # ---- periods
    def period_kind(self, start: date, end: date, school_days_only: bool = True) -> str | None:
        """None unless every day of [start, end] is off; then 'ferie' | 'vac' | 'absent' (see module doc)."""
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        if not days or not all(self.day_off(d, school_days_only) for d in days):
            return None
        if start == end and start in self.public:
            return FERIE
        if any(self.vacation(d) is not None for d in days if d.weekday() < 5 or not school_days_only):
            return VAC
        if any(self.absence(d) is not None for d in days):
            return ABSENT
        if any(d in self.public for d in days):
            return FERIE
        if any(self.vacation(d) is not None for d in days):
            return VAC
        return None          # only weekend days: never a period of its own

    def period_title(self, start: date, end: date, t, lang: str, show_category: bool,
                     school_days_only: bool = True) -> str:
        """Human label of an optional period: "Férié — Noël", vacation name, "Élève absent[ — Maladie]"."""
        kind = self.period_kind(start, end, school_days_only)
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        if kind == FERIE:
            d = next((x for x in days if x in self.public), start)
            return t("off.ferie_named", name=self.holiday_name(d, lang))
        if kind == VAC:
            v = next(self.vacation(d) for d in days if self.vacation(d) is not None)
            return v.name.get(lang) or v.name.get("fr", "")
        if kind == ABSENT:
            a = next(self.absence(d) for d in days if self.absence(d) is not None)
            return absent_label(t, a.category if show_category else None)
        return ""

    # ---- bands (timeline / charts)
    def bands(self, start: date, end: date, t, lang: str, show_category: bool) -> list[dict]:
        """Shaded ranges inside [start, end]: school holidays, weekday public holidays outside them, absences.
        [{start, end, kind, label, short}]."""
        out = []
        for v in self.vacations:
            s, e = max(v.start, start), min(v.end, end)
            if s <= e:
                out.append({"start": s, "end": e, "kind": VAC, "label": v.name.get(lang) or v.name.get("fr", ""),
                            "short": v.name.get(lang) or v.name.get("fr", "")})
        for d, names in self.public.between(start, end):
            if d.weekday() < 5 and self.vacation(d) is None:
                out.append({"start": d, "end": d, "kind": FERIE,
                            "label": t("off.ferie_named", name=names.get(lang) or names.get("fr")),
                            "short": t("off.ferie")})
        for a in self.absences:
            s, e = max(a.start, start), min(a.end, end)
            if s <= e:
                out.append({"start": s, "end": e, "kind": ABSENT,
                            "label": absent_label(t, a.category if show_category else None),
                            "short": t("off.absent_short")})
        return out


def absent_label(t, category: str | None) -> str:
    return t("off.absent_cat", category=t(f"abs.cat.{category}")) if category else t("off.absent")


def calendar_for(db: Session, campaign: Campaign | None, start: date | None = None, end: date | None = None
                 ) -> OffCalendar:
    """Off calendar of a campaign (public holidays of its list — computed lazily for any year looked up —, its
    school-holiday series, all absences). ``start`` / ``end`` are accepted for compatibility and ignored."""
    q_abs = select(Absence)
    if campaign is not None and getattr(campaign, "student_id", None) is not None:
        q_abs = q_abs.where(Absence.student_id == campaign.student_id)
    absences = list(db.scalars(q_abs.order_by(Absence.start)).all())
    if campaign is None:
        return OffCalendar(absences=absences)
    code = campaign.public_holidays if campaign.public_holidays in H.PUBLIC_CODES else H.LT
    series = db.get(HolidaySeries, campaign.holiday_series_id) if campaign.holiday_series_id else None
    return OffCalendar(public=LazyPublicHolidays(code), vacations=list(series.periods) if series else [],
                       absences=absences, code=code)


class CalendarCache:
    """Per-request cache: campaign id -> OffCalendar."""

    def __init__(self, db: Session):
        self.db = db
        self._c: dict[int, OffCalendar] = {}

    def get(self, campaign: Campaign) -> OffCalendar:
        if campaign.id not in self._c:
            self._c[campaign.id] = calendar_for(self.db, campaign)
        return self._c[campaign.id]


def period_optional(cal: OffCalendar, stage, start: date, end: date) -> str | None:
    """Kind of an optional period of ``stage`` (None = a normal period)."""
    return cal.period_kind(start, end, bool(stage.school_days_only))
