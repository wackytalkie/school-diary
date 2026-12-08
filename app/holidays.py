"""Public holidays (computed by rule, no external service), school-holiday series and student absences (R6.6).

* Public holidays: chosen per campaign (``campaigns.public_holidays`` = "lt" | "fr", default "lt").
  Lituanie: 1 Jan, 16 Feb, 11 Mar, Easter Sunday + Monday, 1 May, first Sunday of May, first Sunday of June, 24 Jun,
  6 Jul, 15 Aug, 1 Nov, 2 Nov, 24–26 Dec. France (national list, no Alsace-Moselle days — assumption 60): 1 Jan,
  Easter Monday, 1 May, 8 May, Ascension (Easter + 39), Whit Monday (Easter + 50), 14 Jul, 15 Aug, 1 Nov, 11 Nov,
  25 Dec.
* School holidays: named SERIES (Paramètres → Vacances scolaires) of periods (name FR/LT/EN, from, to inclusive);
  a campaign picks one series or none (``campaigns.holiday_series_id``). A series can be deleted only when no
  (non-cancelled) campaign uses it (assumption 77). New campaigns default to the first series (78).
* Student absences: student-wide, for every campaign (79); category maladie | famille | autre; recorded by a parent
  (future dates and up to 14 days back) or the admin (any dates); a parent or the admin may delete any absence (80);
  edit = delete + add.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import Absence, Campaign, HolidayPeriod, HolidaySeries, utcnow

LT, FR = "lt", "fr"
PUBLIC_CODES = (LT, FR)
LANGS = ("fr", "lt", "en")
SERIES_NAME_MAX = 80
PERIOD_NAME_MAX = 120
ABS_CATEGORIES = ("maladie", "famille", "autre")
PARENT_DAYS_BACK = 14
PARENT_MAX_DAYS = 30          # review decision: a parent's absence lasts at most 30 days (start..end inclusive)


# --------------------------------------------------------------------------- public holidays

def easter(y: int) -> date:
    """Western Easter Sunday (anonymous Gregorian computus)."""
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month = (h + l_ - 7 * m + 114) // 31
    return date(y, month, (h + l_ - 7 * m + 114) % 31 + 1)


def first_sunday(y: int, m: int) -> date:
    d = date(y, m, 1)
    return d + timedelta(days=(6 - d.weekday()) % 7)


def _n(fr: str, lt: str, en: str) -> dict[str, str]:
    return {"fr": fr, "lt": lt, "en": en}


def lt_holidays(y: int) -> list[tuple[date, dict]]:
    es = easter(y)
    return sorted([
        (date(y, 1, 1), _n("Jour de l'An", "Naujieji metai", "New Year's Day")),
        (date(y, 2, 16), _n("Rétablissement de l'État lituanien", "Lietuvos valstybės atkūrimo diena",
                            "Restoration of the State of Lithuania")),
        (date(y, 3, 11), _n("Rétablissement de l'indépendance", "Lietuvos nepriklausomybės atkūrimo diena",
                            "Restoration of Independence")),
        (es, _n("Pâques", "Velykos", "Easter Sunday")),
        (es + timedelta(days=1), _n("Lundi de Pâques", "Antroji Velykų diena", "Easter Monday")),
        (date(y, 5, 1), _n("Fête du Travail", "Tarptautinė darbo diena", "Labour Day")),
        (first_sunday(y, 5), _n("Fête des mères", "Motinos diena", "Mother's Day")),
        (first_sunday(y, 6), _n("Fête des pères", "Tėvo diena", "Father's Day")),
        (date(y, 6, 24), _n("Saint-Jean (Joninės)", "Joninės (Rasos)", "St John's Day")),
        (date(y, 7, 6), _n("Fête de l'État (couronnement de Mindaugas)", "Valstybės (Karaliaus Mindaugo karūnavimo) "
                           "diena", "Statehood Day")),
        (date(y, 8, 15), _n("Assomption", "Žolinė", "Assumption Day")),
        (date(y, 11, 1), _n("Toussaint", "Visų šventųjų diena", "All Saints' Day")),
        (date(y, 11, 2), _n("Jour des morts", "Mirusiųjų atminimo diena", "All Souls' Day")),
        (date(y, 12, 24), _n("Réveillon de Noël", "Kūčios", "Christmas Eve")),
        (date(y, 12, 25), _n("Noël", "Kalėdos", "Christmas Day")),
        (date(y, 12, 26), _n("Lendemain de Noël", "Antroji Kalėdų diena", "Second Day of Christmas")),
    ], key=lambda p: p[0])


def fr_holidays(y: int) -> list[tuple[date, dict]]:
    es = easter(y)
    return sorted([
        (date(y, 1, 1), _n("Jour de l'An", "Naujieji metai", "New Year's Day")),
        (es + timedelta(days=1), _n("Lundi de Pâques", "Antroji Velykų diena", "Easter Monday")),
        (date(y, 5, 1), _n("Fête du Travail", "Darbo diena", "Labour Day")),
        (date(y, 5, 8), _n("Victoire 1945", "1945 m. pergalės diena", "Victory in Europe Day")),
        (es + timedelta(days=39), _n("Ascension", "Šeštinės", "Ascension Day")),
        (es + timedelta(days=50), _n("Lundi de Pentecôte", "Sekminių pirmadienis", "Whit Monday")),
        (date(y, 7, 14), _n("Fête nationale", "Nacionalinė šventė (Bastilijos diena)", "Bastille Day")),
        (date(y, 8, 15), _n("Assomption", "Žolinė", "Assumption Day")),
        (date(y, 11, 1), _n("Toussaint", "Visų šventųjų diena", "All Saints' Day")),
        (date(y, 11, 11), _n("Armistice 1918", "1918 m. paliaubų diena", "Armistice Day")),
        (date(y, 12, 25), _n("Noël", "Kalėdos", "Christmas Day")),
    ], key=lambda p: p[0])


def public_holidays(code: str, start: date, end: date) -> dict[date, dict]:
    """{date: names {fr, lt, en}} of the public holidays of ``code`` ("lt" | "fr") in [start, end]."""
    fn = fr_holidays if code == FR else lt_holidays
    out = {}
    for y in range(start.year, end.year + 1):
        for d, names in fn(y):
            if start <= d <= end:
                out[d] = names
    return out


def school_year(today: date) -> tuple[date, date]:
    """Current school year 01.09–31.08 (assumption 51)."""
    y = today.year if today.month >= 9 else today.year - 1
    return date(y, 9, 1), date(y + 1, 8, 31)


def public_holiday_list(db: Session, code: str, today: date, lang: str) -> dict[str, Any]:
    """Paramètres → Jours fériés (read-only, assumption 51): the current school year's list with tags
    ``weekend`` / ``vacances`` (vacations of the first series) and the number of campaigns using the list."""
    start, end = school_year(today)
    first = default_series(db)
    rows = []
    for d, names in sorted(public_holidays(code, start, end).items()):
        vac = vacation_on(first, d) if first is not None else None
        rows.append({"date": d, "name": names.get(lang) or names["fr"], "weekend": d.weekday() >= 5,
                     "vacation": (vac.name.get(lang) or vac.name.get("fr")) if vac is not None else None})
    used = db.scalar(select(func.count(Campaign.id)).where(Campaign.public_holidays == code,
                                                           Campaign.status != "cancelled")) or 0
    return {"code": code, "start": start, "end": end, "rows": rows, "campaigns": used}


# --------------------------------------------------------------------------- series

def list_series(db: Session) -> list[HolidaySeries]:
    return list(db.scalars(select(HolidaySeries).order_by(HolidaySeries.id)).all())


def default_series(db: Session) -> HolidaySeries | None:
    """First series (assumption 78: default of a new campaign); None when there is none."""
    return db.scalars(select(HolidaySeries).order_by(HolidaySeries.id)).first()


def series_usage(db: Session, series_id: int) -> int:
    """Number of non-cancelled campaigns using the series."""
    return db.scalar(select(func.count(Campaign.id)).where(Campaign.holiday_series_id == series_id,
                                                           Campaign.status != "cancelled")) or 0


def _name_error(name: str) -> str | None:
    name = (name or "").strip()
    if not name:
        return "error.required"
    if len(name) > SERIES_NAME_MAX:
        return "error.too_long"
    return None


def create_series(db: Session, name: str) -> tuple[HolidaySeries | None, dict]:
    err = _name_error(name)
    if err:
        return None, {"name": err}
    s = HolidaySeries(name=" ".join(name.split()), created_at=utcnow())
    db.add(s)
    db.flush()
    return s, {}


def rename_series(db: Session, s: HolidaySeries, name: str) -> dict:
    err = _name_error(name)
    if err:
        return {"name": err}
    s.name = " ".join(name.split())
    db.flush()
    return {}


def delete_series(db: Session, s: HolidaySeries) -> str | None:
    """Only when no non-cancelled campaign uses it (assumption 77); cancelled campaigns that used it lose the
    reference. Returns an error key or None. Caller commits."""
    if series_usage(db, s.id):
        return "error.series_used"
    for c in db.scalars(select(Campaign).where(Campaign.holiday_series_id == s.id)).all():
        c.holiday_series_id = None
    db.delete(s)
    db.flush()
    return None


def _labels(form: dict, prefix: str = "name") -> dict[str, str]:
    def first(k):
        v = (form.get(k) or [""])[0]
        return v.strip() if isinstance(v, str) else ""
    return {lang: first(f"{prefix}_{lang}") for lang in LANGS}


def parse_date(raw: Any) -> date | None:
    try:
        d = date.fromisoformat(str(raw or "").strip())
    except ValueError:
        return None
    return d if 2000 <= d.year <= 2100 else None


def validate_period_form(form: dict) -> tuple[dict, dict, dict]:
    """Period form (name_fr/lt/en, start, end). Returns (values, errors, data). Errors: name_fr required,
    too_long; start/end required / invalid; ``error.end_before_start``."""
    labels = _labels(form)
    errors: dict[str, str] = {}
    if not labels["fr"]:
        errors["name_fr"] = "error.required"
    for lang in LANGS:
        if len(labels[lang]) > PERIOD_NAME_MAX:
            errors[f"name_{lang}"] = "error.too_long"
    raw_s = (form.get("start") or [""])[0]
    raw_e = (form.get("end") or [""])[0]
    s, e = parse_date(raw_s), parse_date(raw_e)
    if s is None:
        errors["start"] = "error.required" if not str(raw_s or "").strip() else "error.invalid"
    if e is None:
        errors["end"] = "error.required" if not str(raw_e or "").strip() else "error.invalid"
    if s and e and e < s:
        errors["end"] = "error.end_before_start"
    values = {**{f"name_{k}": v for k, v in labels.items()}, "start": str(raw_s or ""), "end": str(raw_e or "")}
    return values, errors, {"name": labels, "start": s, "end": e}


def add_period(db: Session, s: HolidaySeries, data: dict) -> HolidayPeriod:
    p = HolidayPeriod(series_id=s.id, name=dict(data["name"]), start=data["start"], end=data["end"])
    s.periods.append(p)
    db.flush()
    return p


def update_period(db: Session, p: HolidayPeriod, data: dict) -> None:
    p.name, p.start, p.end = dict(data["name"]), data["start"], data["end"]
    db.flush()


def delete_period(db: Session, p: HolidayPeriod) -> None:
    p.series.periods.remove(p)
    db.delete(p)
    db.flush()


def vacation_on(series: HolidaySeries | None, d: date) -> HolidayPeriod | None:
    if series is None:
        return None
    return next((p for p in series.periods if p.start <= d <= p.end), None)


def school_days(start: date, end: date, holidays: dict | None = None) -> int:
    """Mon–Fri days in [start, end] that are not public holidays (Paramètres "Jours d'école" column)."""
    holidays = holidays or {}
    n, d = 0, start
    while d <= end:
        if d.weekday() < 5 and d not in holidays:
            n += 1
        d += timedelta(days=1)
    return n


# --------------------------------------------------------------------------- absences

def list_absences(db: Session, student_id: int | None = None) -> list[Absence]:
    q = select(Absence)
    if student_id is not None:
        q = q.where(Absence.student_id == student_id)
    return list(db.scalars(q.order_by(Absence.start.desc(), Absence.id.desc())).all())


def absence_window_start(today: date) -> date:
    """Earliest start a parent may enter (14 days back)."""
    return today - timedelta(days=PARENT_DAYS_BACK)


def validate_absence_form(form: dict, by_role: str, today: date) -> tuple[dict, dict, dict]:
    """Fields start, end, category and optional verbatim note. Parent: start ≥ today − 14 days and at most
    :data:`PARENT_MAX_DAYS` days (end, ``error.absence_too_long``); admin: any dates, any length.
    Errors: start/end required / invalid, ``error.end_before_start``, ``error.absence_too_old`` (start),
    category ``error.invalid``."""
    raw_s = (form.get("start") or [""])[0]
    raw_e = (form.get("end") or [""])[0]
    cat = str((form.get("category") or [""])[0] or "").strip()
    raw_note = (form.get("note") or [""])[0]
    note = raw_note if isinstance(raw_note, str) else ""
    s, e = parse_date(raw_s), parse_date(raw_e)
    errors: dict[str, str] = {}
    if s is None:
        errors["start"] = "error.required" if not str(raw_s or "").strip() else "error.invalid"
    if e is None:
        errors["end"] = "error.required" if not str(raw_e or "").strip() else "error.invalid"
    if s and e and e < s:
        errors["end"] = "error.end_before_start"
    if s and by_role != "admin" and s < absence_window_start(today):
        errors["start"] = "error.absence_too_old"
    if s and e and e >= s and by_role != "admin" and (e - s).days + 1 > PARENT_MAX_DAYS:
        errors["end"] = "error.absence_too_long"
    if cat not in ABS_CATEGORIES:
        errors["category"] = "error.invalid"
    if len(note) > 300:
        errors["note"] = "error.too_long"
    values = {"start": str(raw_s or ""), "end": str(raw_e or ""),
              "category": cat or ABS_CATEGORIES[0], "note": note}
    return values, errors, {"start": s, "end": e, "category": cat, "note": note or None}


def add_absence(db: Session, data: dict, by_email: str, by_role: str, now: datetime | None = None,
                student_id: int | None = None) -> Absence:
    a = Absence(start=data["start"], end=data["end"], category=data["category"], note=data.get("note"),
                created_by=(by_email or "").strip().lower(), created_by_role="admin" if by_role == "admin" else "parent",
                created_at=now or utcnow(), student_id=student_id)
    db.add(a)
    db.flush()
    return a


def can_delete_absence(a: Absence, role: str) -> bool:
    """A parent or the admin may delete ANY absence (assumption 80)."""
    return role in ("admin", "parent")


def delete_absence(db: Session, a: Absence) -> None:
    db.delete(a)
    db.flush()


