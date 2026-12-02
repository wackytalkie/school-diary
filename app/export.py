"""CSV / XLSX export of diary entries."""
from __future__ import annotations

import csv
import io
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font

from .db import Entry
from .questions import display_value
from .views import to_local

# Round 7: the real author always, plus anonymous / project / questionnaire / period; "day" = the entry's day
# (observation date when the stage has a "Date d'observation" question — assumption 24).
BASE_COLUMNS = ["entry_id", "teacher_email", "teacher_name", "day", "created_at", "updated_at",
                "anonymous", "project", "questionnaire", "period"]
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe(value: Any) -> Any:
    """Neutralise spreadsheet formula injection in free-text cells."""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def _xlsx_text(value: Any) -> Any:
    """XLSX: strip characters openpyxl rejects; only a leading '=' makes a formula there."""
    if isinstance(value, str):
        value = ILLEGAL_CHARACTERS_RE.sub("", value)
        if value.startswith("="):
            return "'" + value
    return value


def question_columns(questions: list[dict], entries: Iterable[Entry]) -> list[str]:
    """Current question ids in order, then ids only found in old entries (sorted)."""
    ids = [q["id"] for q in questions]
    known = set(ids)
    extra = sorted({k for e in entries for k in (e.answers or {})} - known)
    return ids + extra


def _anonymous(entry: Entry) -> bool:
    """Anonymity of the author's profile at export time (R5.7: per teacher, not per entry)."""
    from sqlalchemy.orm import object_session
    from .anonymity import is_anonymous
    from .db import Role
    db = object_session(entry)
    if db is None or entry.user is None:
        return False
    email = entry.user.email.strip().lower()
    if entry.author_role:
        role = entry.author_role
    else:
        row = db.get(Role, email)
        role = row.role if row is not None else "teacher"
    return is_anonymous(db, email, role)


def _base_values(entry: Entry, tz: ZoneInfo, esc=_safe) -> list[Any]:
    created = to_local(entry.created_at, tz)
    updated = to_local(entry.updated_at, tz)
    stage = entry.stage
    return [
        entry.id,
        esc(entry.user.email),
        esc(entry.user.name),
        (entry.observed_on or created.date()).isoformat(),
        created.isoformat(timespec="seconds"),
        updated.isoformat(timespec="seconds") if updated else "",
        "yes" if _anonymous(entry) else "no",
        esc((stage.campaign.name or {}).get("fr", "")) if stage is not None else "",
        esc((stage.name or {}).get("fr", "")) if stage is not None else "",
        entry.period_key or "",
    ]


def _raw(value: Any) -> Any:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return str(value)
    return value


def build_csv(entries: list[Entry], questions: list[dict], tz: ZoneInfo) -> bytes:
    """UTF-8 with BOM, comma separated; header = question ids; raw values (yes/no, option ids)."""
    cols = question_columns(questions, entries)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(BASE_COLUMNS + cols)
    for e in entries:
        answers = e.answers or {}
        writer.writerow(_base_values(e, tz) + [_safe(_raw(answers.get(c))) for c in cols])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def build_xlsx(entries: list[Entry], questions: list[dict], tz: ZoneInfo, t_fr) -> bytes:
    """Header = FR question labels (raw id for unknown questions); values localized in FR."""
    cols = question_columns(questions, entries)
    by_id = {q["id"]: q for q in questions}
    wb = Workbook()
    ws = wb.active
    ws.title = "diary"
    header = BASE_COLUMNS + [by_id[c]["label"]["fr"] if c in by_id else c for c in cols]
    ws.append(header)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"
    for e in entries:
        answers = e.answers or {}
        row = _base_values(e, tz, esc=_xlsx_text)
        for c in cols:
            v = answers.get(c)
            if v is None:
                row.append(None)
            elif c in by_id and by_id[c]["type"] == "scale" and isinstance(v, int) and not isinstance(v, bool):
                row.append(v)
            else:
                row.append(_xlsx_text(display_value(by_id.get(c), v, "fr", t_fr)))
        ws.append(row)
    widths = [8, 28, 22, 12, 26, 26, 11, 24, 24, 12] + [24] * len(cols)
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
