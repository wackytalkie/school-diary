"""CSV / XLSX export of diary entries."""
from __future__ import annotations

import csv
import io
from decimal import Decimal
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font
from sqlalchemy import select
from sqlalchemy.orm import object_session

from . import weekly
from .db import Entry, QuestionCategory, QuestionGroup
from .questions import NA_SENTINEL, answer_rows, display_value, format_duration
from .views import to_local

# Round 7: the real author always, plus anonymous / project / questionnaire / period; "day" = the entry's day
# (observation date when the stage has a "Date d'observation" question — assumption 24).
BASE_COLUMNS = ["entry_id", "teacher_email", "teacher_name", "day", "created_at", "updated_at",
                "anonymous", "project", "questionnaire", "period"]
R8_COLUMNS = BASE_COLUMNS + ["role", "category_code", "category", "group_code", "group",
                             "category_id", "group_id", "question_code", "question", "answer",
                             "number", "unit_key", "unit_label", "cant_assess"]
# Round 12: follow "period" when the export has a weekly answer; other exports keep their columns.
WEEKLY_COLUMNS = ["period_type", "period_start", "period_end", "sent_late"]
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


def _weekly_key(entry: Entry):
    if entry.stage is None or not weekly.is_weekly(entry.stage):
        return None
    return weekly.parse_key(entry.period_key or "")


def _weekly_values(entry: Entry) -> list[str]:
    parsed = _weekly_key(entry)
    if parsed is None:
        return [""] * len(WEEKLY_COLUMNS)
    scope, start, end = parsed
    return [scope, start.isoformat(), end.isoformat(),
            "yes" if weekly.is_late(object_session(entry), entry) else "no"]


def _with_weekly(columns: list[str], weekly_columns: bool) -> list[str]:
    """``columns`` start with BASE_COLUMNS, whose last one is "period"."""
    base = len(BASE_COLUMNS)
    return columns[:base] + (WEEKLY_COLUMNS if weekly_columns else []) + columns[base:]


def _base_values(entry: Entry, tz: ZoneInfo, esc=_safe, weekly_columns: bool = False) -> list[Any]:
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
    ] + (_weekly_values(entry) if weekly_columns else [])


def _raw(value: Any) -> Any:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return str(value)
    return value


def _r8_export(questions: list[dict]) -> bool:
    """Keep the legacy wide export for legacy questionnaires.

    R8 questionnaires use the machine-readable one-answer-per-row contract;
    this compatibility split keeps old installations and old export consumers
    stable until a questionnaire opts into an R8 feature.
    """
    return any(q.get("category_id") is not None or q.get("group_id") is not None
               or q.get("type") in ("change", "number", "matrix", "duration") or q.get("allow_na")
               for q in questions)


def _export_questions(entries: list[Entry], questions: list[dict]) -> list[dict]:
    """Questions belonging to the stages represented by this export only."""
    stage_ids = {entry.stage_id for entry in entries if entry.stage_id is not None}
    if not stage_ids:
        return questions
    return [question for question in questions if question.get("stage_id") in stage_ids]


def _label(labels: dict | None, lang: str = "fr") -> str:
    labels = labels or {}
    return str(labels.get(lang) or labels.get("fr") or "")


def _structure(entries: list[Entry], questions: list[dict]) -> tuple[dict[int, QuestionCategory],
                                                                      dict[int, QuestionGroup]]:
    db = next((object_session(e) for e in entries if e is not None), None)
    category_ids = {q.get("category_id") for q in questions if q.get("category_id") is not None}
    group_ids = {q.get("group_id") for q in questions if q.get("group_id") is not None}
    categories = {row.id: row for row in (db.scalars(select(QuestionCategory).where(
        QuestionCategory.id.in_(category_ids))).all() if db is not None and category_ids else [])}
    groups = {row.id: row for row in (db.scalars(select(QuestionGroup).where(
        QuestionGroup.id.in_(group_ids))).all() if db is not None and group_ids else [])}
    return categories, groups


def _signed_answer(q: dict | None, raw: Any) -> Any:
    if raw == NA_SENTINEL:
        return ""
    if q is not None and q.get("type") == "change" and isinstance(raw, int) and not isinstance(raw, bool):
        return f"+{raw}" if raw > 0 else str(raw)
    return _raw(raw)


def _number_text(q: dict | None, raw: Any) -> str:
    if (q is None or q.get("type") != "number" or
            not isinstance(raw, (int, float)) or isinstance(raw, bool)):
        return ""
    return f"{Decimal(str(raw)):.{int(q.get('decimals') or 0)}f}"


def _r8_answer_rows(q: dict | None, raw: Any) -> list[tuple[str, Any, str, str, bool]]:
    """(question label, display answer, numeric value, unit key, can't-assess)."""
    if q is not None and q.get("type") == "matrix" and isinstance(raw, dict):
        rows = answer_rows(q, raw, "fr", lambda key, **_kw: key)
        values = []
        row_ids = [row["id"] for row in q.get("matrix_rows", [])]
        col_ids = [col["id"] for col in q.get("matrix_columns", [])]
        for (label, display), (_key, value) in zip(rows,
                                                   ((f"{r}|{c}", raw[f"{r}|{c}"])
                                                    for r in row_ids for c in col_ids if f"{r}|{c}" in raw)):
            values.append((label, "" if value == NA_SENTINEL else display,
                           "" if value == NA_SENTINEL else str(value), "", value == NA_SENTINEL))
        return values
    label = _label(q.get("label")) if q else ""
    if q is not None and q.get("type") == "duration":
        if raw == NA_SENTINEL:
            return [(label, "", "", "minutes", True)]
        if isinstance(raw, int) and not isinstance(raw, bool):
            return [(label, format_duration(raw, "fr"), str(raw), "minutes", False)]
    answer = _signed_answer(q, raw)
    if (q is not None and q.get("type") == "scale" and isinstance(raw, int)
            and not isinstance(raw, bool) and str(raw) in (q.get("scale_labels") or {})):
        answer = display_value(q, raw, "fr", lambda key, **_kw: key)
    number = _number_text(q, raw)
    if number:
        answer = number
    return [(label, answer, number, (q.get("unit_key") or "") if q else "", raw == NA_SENTINEL)]


def _r8_rows(entries: list[Entry], questions: list[dict], tz: ZoneInfo, esc=_safe):
    by_id = {q["id"]: q for q in questions}
    ordered = [q["id"] for q in questions]
    categories, groups = _structure(entries, questions)
    weekly_columns = any(map(_weekly_key, entries))
    for entry in entries:
        base = _base_values(entry, tz, esc=esc, weekly_columns=weekly_columns)
        answers = entry.answers or {}
        keys = [key for key in ordered if key in answers]
        keys += sorted(set(answers) - set(keys))
        for key in keys:
            raw = answers[key]
            if raw in (None, "", []):
                continue
            q = by_id.get(key)
            category = categories.get(q.get("category_id")) if q else None
            group = groups.get(q.get("group_id")) if q else None
            for question_label, answer, number, unit_key, cant in _r8_answer_rows(q, raw):
                signed_change = (q is not None and q.get("type") == "change"
                                 and isinstance(raw, int) and not isinstance(raw, bool))
                if not signed_change:
                    answer = esc(answer)
                yield base + [
                    entry.author_role or "teacher",
                    esc(category.code if category else ""), esc(_label(category.labels) if category else ""),
                    esc(group.code if group else ""), esc(_label(group.labels) if group else ""),
                    category.id if category else "", group.id if group else "",
                    esc(key), esc(question_label), answer,
                    number, esc(unit_key),
                    esc(_label(q.get("unit_labels")) if q else ""),
                    "true" if cant else "false",
                ]


def build_csv(entries: list[Entry], questions: list[dict], tz: ZoneInfo) -> bytes:
    """UTF-8 with BOM, comma separated; header = question ids; raw values (yes/no, option ids)."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    questions = _export_questions(entries, questions)
    weekly_columns = any(map(_weekly_key, entries))
    if _r8_export(questions):
        writer.writerow(_with_weekly(R8_COLUMNS, weekly_columns))
        writer.writerows(_r8_rows(entries, questions, tz))
        return ("﻿" + buf.getvalue()).encode("utf-8")
    cols = question_columns(questions, entries)
    by_id = {q["id"]: q for q in questions}
    writer.writerow(_with_weekly(BASE_COLUMNS, weekly_columns) + cols)
    for e in entries:
        answers = e.answers or {}
        rendered = []
        for column in cols:
            value = answers.get(column)
            q = by_id.get(column)
            if (q is not None and q.get("type") == "scale" and isinstance(value, int)
                    and not isinstance(value, bool) and str(value) in (q.get("scale_labels") or {})):
                rendered.append(_safe(display_value(q, value, "fr", lambda key, **_kw: key)))
            else:
                rendered.append(_safe(_raw(value)))
        writer.writerow(_base_values(e, tz, weekly_columns=weekly_columns) + rendered)
    return ("﻿" + buf.getvalue()).encode("utf-8")


def build_xlsx(entries: list[Entry], questions: list[dict], tz: ZoneInfo, t_fr) -> bytes:
    """Header = FR question labels (raw id for unknown questions); values localized in FR."""
    wb = Workbook()
    ws = wb.active
    ws.title = "diary"
    questions = _export_questions(entries, questions)
    weekly_columns = any(map(_weekly_key, entries))
    weekly_widths = [12] * len(WEEKLY_COLUMNS) if weekly_columns else []
    if _r8_export(questions):
        ws.append(_with_weekly(R8_COLUMNS, weekly_columns))
        for row in _r8_rows(entries, questions, tz, esc=_xlsx_text):
            ws.append(row)
        for cell in ws[1]:
            cell.font = Font(bold=True)
        ws.freeze_panes = "A2"
        widths = [8, 28, 22, 12, 26, 26, 11, 24, 24, 12, *weekly_widths, 12,
                  15, 28, 15, 28, 12, 12, 22, 38, 18, 18, 16, 16, 14]
        for i, width in enumerate(widths, start=1):
            ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = width
        out = io.BytesIO()
        wb.save(out)
        return out.getvalue()
    cols = question_columns(questions, entries)
    by_id = {q["id"]: q for q in questions}
    header = _with_weekly(BASE_COLUMNS, weekly_columns) + [by_id[c]["label"]["fr"] if c in by_id else c for c in cols]
    ws.append(header)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"
    for e in entries:
        answers = e.answers or {}
        row = _base_values(e, tz, esc=_xlsx_text, weekly_columns=weekly_columns)
        for c in cols:
            v = answers.get(c)
            if v is None:
                row.append(None)
            elif c in by_id and by_id[c]["type"] == "scale" and isinstance(v, int) and not isinstance(v, bool):
                row.append(_xlsx_text(display_value(by_id[c], v, "fr", t_fr))
                           if str(v) in (by_id[c].get("scale_labels") or {}) else v)
            else:
                row.append(_xlsx_text(display_value(by_id.get(c), v, "fr", t_fr)))
        ws.append(row)
    widths = [8, 28, 22, 12, 26, 26, 11, 24, 24, 12] + weekly_widths + [24] * len(cols)
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
