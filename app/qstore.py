"""Questionnaire stored in the DB (SPEC 16): seeding, loading in the dict shape used by ``questions.py``,
and parsing/validation of the admin question form.

Question dict shape (same as ``questions.parse_questions`` plus a few extra keys)::

    {"id": key, "db_id": int, "type", "required", "hidden", "label": {fr,lt,en},
     "min", "max", "min_label": {..}|None, "max_label": {..}|None,
     "scale_labels": {"0": {..}, ...}|None, "max_length",
     "options": [{"id", "label": {..}, "hidden"}]}

Labels are resolved: empty LT/EN fall back to FR.
"""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session

from . import lists
from .db import Entry, Question, Setting
from .questions import (CHART_TYPES, DEFAULT_MAX_DAYS_BACK, DEFAULT_TEXT_MAX, LANGS, LIST_TYPES,
                        MAX_DAYS_BACK_RANGE, OPTION_TYPES, TYPES, DEFAULT_CHANGE_LABELS,
                        CHANGE_VALUES, load_questions)

ALL = object()
ROLE_ORDER = ("teacher", "parent", "student")   # R6.2 "Qui répond"   # ``stage_id`` sentinel: questions of every stage (display / export use them all)

STUDENT_LABEL_KEY = "student_label"
KEY_RE = re.compile(r"^[a-z0-9_]{1,60}$")
RESERVED_KEYS = {"csrf_token"}
LABEL_MAX = 500
OPTION_LABEL_MAX = 200
STUDENT_LABEL_MAX = 120
SCALE_POINTS = (2, 10)
SCALE_ABS = 1000
NUMBER_ABS = Decimal("1e15")
UNIT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
TEXT_MAX_RANGE = (1, 10000)
_TRUE = {"1", "on", "true", "yes"}
_TRANSLIT = {"œ": "oe", "æ": "ae", "ß": "ss", "ø": "o", "đ": "d", "ł": "l", "ı": "i"}


# --------------------------------------------------------------------------- slugs

def slugify(text: str, max_len: int = 40) -> str:
    """'Élève très calme ?' -> 'eleve_tres_calme' (ascii, lowercase, non-alnum -> _)."""
    text = (text or "").lower()
    text = "".join(_TRANSLIT.get(ch, ch) for ch in text)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    return text[:max_len].strip("_")


def unique_slug(base: str, taken: set[str], fallback: str = "q") -> str:
    base = base or fallback
    if base not in taken and base not in RESERVED_KEYS:
        return base
    n = 2
    while f"{base}_{n}" in taken:
        n += 1
    return f"{base}_{n}"


# --------------------------------------------------------------------------- loading

def resolve_labels(labels: dict | None) -> dict[str, str] | None:
    if not labels or not str(labels.get("fr") or "").strip():
        return None
    fr = labels["fr"]
    return {lang: (labels.get(lang) if str(labels.get(lang) or "").strip() else fr) for lang in LANGS}


def list_options(db: Session) -> dict[str, list[dict]]:
    """Options of "moment" / "subject" questions = the school lists (app/lists.py), incl. hidden items."""
    return {kind: lists.options(db, kind) for kind in LIST_TYPES}


def to_dict(q: Question, list_opts: dict[str, list[dict]] | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": q.key,
        "db_id": q.id,
        "type": q.type,
        "required": bool(q.required),
        "hidden": bool(q.hidden),
        "label": resolve_labels(q.labels) or {lang: "" for lang in LANGS},
        "prompt_hint": resolve_labels(q.prompt_hint) if q.prompt_hint else None,
        "min": q.min,
        "max": q.max,
        "min_label": resolve_labels(q.min_label),
        "max_label": resolve_labels(q.max_label),
        "scale_labels": {str(value): resolved for value, labels in (q.scale_labels or {}).items()
                         if (resolved := resolve_labels(labels)) is not None}
        if q.type in ("scale", "matrix") else {},
        "max_length": q.max_length,
        "max_days_back": (q.max_days_back if q.max_days_back is not None else DEFAULT_MAX_DAYS_BACK)
        if q.type == "date" else None,
        "stage_id": q.stage_id,
        "indicator_id": q.indicator_id,
        "link_key": q.link_key,
        "category_id": q.category_id,
        "group_id": q.group_id,
        "allow_na": bool(q.allow_na),
        "change_labels": {
            value: resolve_labels((q.change_labels or DEFAULT_CHANGE_LABELS).get(value))
            for value in (str(v) for v in CHANGE_VALUES)
        } if q.type == "change" else None,
        "unit_key": q.unit_key if q.type == "number" else None,
        "unit_labels": resolve_labels(q.unit_labels) if q.type == "number" else None,
        "decimals": q.decimals if q.type == "number" else None,
        "matrix_rows": [dict(row, label=resolve_labels(row.get("label")) or
                              {lang: row.get("id", "") for lang in LANGS})
                        for row in (q.matrix_rows or [])] if q.type == "matrix" else [],
        "matrix_columns": [dict(col, label=resolve_labels(col.get("label")) or
                                 {lang: col.get("id", "") for lang in LANGS})
                           for col in (q.matrix_columns or [])] if q.type == "matrix" else [],
        # R6.2 "Qui répond" (NULL = never migrated = teacher)
        "roles": [r for r in ROLE_ORDER if r in q.roles] if q.roles else list(ROLE_ORDER),  # NULL = every role
        "options": [],
    }
    if q.type in LIST_TYPES:
        item["options"] = [dict(o) for o in (list_opts or {}).get(q.type, [])]
    if q.type in OPTION_TYPES:
        for o in q.options or []:
            item["options"].append({
                "id": o["id"],
                "label": resolve_labels(o.get("label")) or {lang: o["id"] for lang in LANGS},
                "hidden": bool(o.get("hidden")),
            })
    return item


def ordered(db: Session, stage_id: Any = ALL) -> list[Question]:
    """Questions in order; ``stage_id`` = one stage (``None`` = questions without a stage), default all.
    Across stages: campaign, stage position, then each questionnaire's own order (hierarchy.ordered_questions:
    code order within each category / group). Questions without a stage come first."""
    from .db import Stage
    from .hierarchy import ordered_questions, ordered_questions_many
    from .qorder import question_sort_key
    if stage_id is not None and stage_id is not ALL:
        return ordered_questions(db, stage_id)
    loose = sorted(db.scalars(select(Question).where(Question.stage_id.is_(None))).all(), key=question_sort_key)
    if stage_id is None:
        return loose
    stage_ids = list(db.scalars(select(Stage.id).order_by(Stage.campaign_id, Stage.position, Stage.id)).all())
    by_stage = ordered_questions_many(db, stage_ids)
    return loose + [q for sid in stage_ids for q in by_stage[sid]]


def load_all(db: Session, stage_id: Any = ALL) -> list[dict]:
    """Questions (incl. hidden, with hidden options) in order — for display and export. Keys are unique across
    all stages, so the full list displays any entry."""
    opts = list_options(db)
    return [to_dict(q, opts) for q in ordered(db, stage_id)]


def visible(questions: list[dict], keep_options: dict[str, Any] | None = None) -> list[dict]:
    """Visible questions with visible options — for the teacher form and validation.

    ``keep_options`` (question key -> stored answer) additionally keeps a hidden option that is
    the stored value of an entry being edited, so an unchanged answer stays valid; likewise a stored
    observation date (``keep_value``) stays valid on edit even when it is now older than ``max_days_back``.
    """
    keep_options = keep_options or {}
    out = []
    for q in questions:
        if q["hidden"]:
            continue
        q = dict(q)
        if q["type"] in OPTION_TYPES + LIST_TYPES:
            stored = keep_options.get(q["id"])
            keep = {str(v) for v in stored} if isinstance(stored, list) else {str(stored)} if stored is not None else set()
            q["options"] = [o for o in q["options"] if not o["hidden"] or o["id"] in keep]
        if q["type"] == "date" and isinstance(keep_options.get(q["id"]), str):
            q["keep_value"] = keep_options[q["id"]]   # stored observation date stays valid if unchanged
        out.append(q)
    return out


# --------------------------------------------------------------------------- seeding / settings

def seed(db: Session, questions_path, student_label: str) -> None:
    """Fill an empty questions table from the yaml seed; create the student_label setting once."""
    if db.scalar(select(func.count(Question.id))) == 0:
        for pos, q in enumerate(load_questions(questions_path)):
            db.add(Question(
                key=q["id"], type=q["type"], required=q["required"], position=pos, hidden=False,
                labels=dict(q["label"]), min=q.get("min"), max=q.get("max"),
                min_label=dict(q["min_label"]) if q.get("min_label") else None,
                max_label=dict(q["max_label"]) if q.get("max_label") else None,
                scale_labels={str(value): dict(labels) for value, labels in q.get("scale_labels", {}).items()}
                if q.get("scale_labels") else None,
                max_length=q.get("max_length"),
                options=[{"id": o["id"], "label": dict(o["label"]), "hidden": False} for o in q.get("options", [])]
                if q["type"] == "choice" else None,
            ))
    if db.get(Setting, STUDENT_LABEL_KEY) is None:
        db.add(Setting(key=STUDENT_LABEL_KEY, value=student_label))
    db.commit()


def get_setting(db: Session, key: str, default: str = "") -> str:
    row = db.get(Setting, key)
    return row.value if row is not None else default


def set_setting(db: Session, key: str, value: str) -> None:
    row = db.get(Setting, key)
    if row is None:
        db.add(Setting(key=key, value=value))
    else:
        row.value = value


# --------------------------------------------------------------------------- admin list

def answer_counts(db: Session) -> dict[str, int]:
    """question key -> number of entries holding a non-empty answer for it."""
    counts: dict[str, int] = {}
    for answers in db.scalars(select(Entry.answers)).all():
        for k, v in (answers or {}).items():
            if v not in (None, ""):
                counts[k] = counts.get(k, 0) + 1
    return counts


# --------------------------------------------------------------------------- admin form

def _first(form: dict[str, list], name: str) -> str:
    vals = form.get(name) or [""]
    v = vals[0]
    return v.strip() if isinstance(v, str) else ""


def _list(form: dict[str, list], name: str) -> list[str]:
    return [v if isinstance(v, str) else "" for v in form.get(name, [])]


def _labels_from(form: dict, prefix: str) -> dict[str, str]:
    return {lang: _first(form, f"{prefix}_{lang}") for lang in LANGS}


def _check_labels(labels: dict[str, str], field_prefix: str, errors: dict, required: bool, max_len: int) -> None:
    if required and not labels["fr"]:
        errors[f"{field_prefix}_fr"] = "error.required"
    elif not required and not labels["fr"] and (labels["lt"] or labels["en"]):
        errors[f"{field_prefix}_fr"] = "error.required"
    for lang in LANGS:
        if len(labels[lang]) > max_len:
            errors[f"{field_prefix}_{lang}"] = "error.too_long"


def _parse_int(raw: str) -> int | None:
    try:
        return int(raw.strip(), 10)
    except (ValueError, AttributeError):
        return None


def change_label_field(value: int, lang: str) -> str:
    token = f"m{abs(value)}" if value < 0 else "z0" if value == 0 else f"p{value}"
    return f"change_label_{token}_{lang}"


def scale_label_field(value: int, lang: str) -> str:
    """Form field for one integer Scale / Matrix point."""
    return f"scale_label_{value}_{lang}"


def empty_values(qtype: str) -> dict[str, Any]:
    values: dict[str, Any] = {"key": "", "required": False, "type": qtype, "allow_na": False,
                              "unit_key": "", "link_key": "", "decimals": "0",
                              "chart_direction": "inherit", "multiple": qtype == "checks"}
    for lang in LANGS:
        values[f"label_{lang}"] = ""
        values[f"prompt_hint_{lang}"] = ""
        values[f"min_label_{lang}"] = ""
        values[f"max_label_{lang}"] = ""
        values[f"unit_label_{lang}"] = ""
        values[f"yes_label_{lang}"] = ""
        values[f"no_label_{lang}"] = ""
    values.update({"min": "1", "max": "5", "max_length": str(DEFAULT_TEXT_MAX),
                   "max_days_back": str(DEFAULT_MAX_DAYS_BACK),
                   "duration_min_hours": "", "duration_min_minutes": "",
                   "duration_max_hours": "", "duration_max_minutes": ""})
    for value in CHANGE_VALUES:
        for lang in LANGS:
            values[change_label_field(value, lang)] = DEFAULT_CHANGE_LABELS[str(value)][lang]
    # R5.3 defaults: "Date d'observation" required, "Heure" optional (assumption 25).
    values["required"] = qtype == "date"
    return values


def question_values(q: Question) -> dict[str, Any]:
    values = empty_values(q.type)
    values["key"] = q.key
    values["link_key"] = q.link_key or ""
    values["required"] = bool(q.required)
    values["allow_na"] = bool(q.allow_na)
    values["unit_key"] = q.unit_key or ""
    values["decimals"] = str(q.decimals if q.decimals is not None else 0)
    values["chart_direction"] = q.chart_direction or "inherit"
    values["multiple"] = q.type == "checks"
    if q.type == "yesno":
        from .core9 import effective_yes_no_labels
        yes_no = effective_yes_no_labels(q)
        for lang in LANGS:
            values[f"yes_label_{lang}"] = yes_no["yes"][lang]
            values[f"no_label_{lang}"] = yes_no["no"][lang]
    values["roles"] = [r for r in ROLE_ORDER if r in q.roles] if q.roles else list(ROLE_ORDER)
    for lang in LANGS:
        values[f"label_{lang}"] = (q.labels or {}).get(lang, "") or ""
        values[f"prompt_hint_{lang}"] = (q.prompt_hint or {}).get(lang, "") or ""
        values[f"min_label_{lang}"] = (q.min_label or {}).get(lang, "") or ""
        values[f"max_label_{lang}"] = (q.max_label or {}).get(lang, "") or ""
        values[f"unit_label_{lang}"] = (q.unit_labels or {}).get(lang, "") or ""
    if q.type in ("scale", "matrix"):
        for raw, labels in (q.scale_labels or {}).items():
            try:
                point = int(raw)
            except (TypeError, ValueError):
                continue
            for lang in LANGS:
                values[scale_label_field(point, lang)] = (labels or {}).get(lang, "") or ""
    values["min"] = "" if q.min is None else str(q.min)
    values["max"] = "" if q.max is None else str(q.max)
    values["max_length"] = "" if q.max_length is None else str(q.max_length)
    values["max_days_back"] = str(q.max_days_back if q.max_days_back is not None else DEFAULT_MAX_DAYS_BACK)
    if q.type == "duration":
        for prefix, total in (("duration_min", q.min), ("duration_max", q.max)):
            if total is None:
                values[f"{prefix}_hours"] = values[f"{prefix}_minutes"] = ""
            else:
                hours, minutes = divmod(int(total), 60)
                values[f"{prefix}_hours"], values[f"{prefix}_minutes"] = str(hours), str(minutes)
    if q.type == "change":
        labels = q.change_labels or DEFAULT_CHANGE_LABELS
        for value in CHANGE_VALUES:
            for lang in LANGS:
                values[change_label_field(value, lang)] = (labels.get(str(value)) or {}).get(lang, "")
    return values


def option_rows(options: list | None) -> list[dict[str, Any]]:
    rows = []
    for o in options or []:
        label = o.get("label") or {}
        rows.append({"id": o["id"], "label_fr": label.get("fr", "") or "", "label_lt": label.get("lt", "") or "",
                     "label_en": label.get("en", "") or "", "hidden": bool(o.get("hidden"))})
    return rows


def blank_option_rows(n: int) -> list[dict[str, Any]]:
    return [{"id": "", "label_fr": "", "label_lt": "", "label_en": "", "hidden": False} for _ in range(n)]


def matrix_rows(items: list | None, *, columns: bool = False) -> list[dict[str, Any]]:
    out = []
    for item in items or []:
        label = item.get("label") or {}
        row = {"id": item.get("id", ""), "label_fr": label.get("fr", "") or "",
               "label_lt": label.get("lt", "") or "", "label_en": label.get("en", "") or ""}
        if not columns:
            row["code"] = item.get("code", "") or ""
        out.append(row)
    return out


def blank_matrix_rows(n: int, *, columns: bool = False) -> list[dict[str, Any]]:
    return [{"id": "", "label_fr": "", "label_lt": "", "label_en": "",
             **({} if columns else {"code": ""})} for _ in range(n)]


def _parse_matrix_axis(form: dict, prefix: str, existing: list | None, errors: dict,
                       *, frozen: bool, with_code: bool) -> tuple[list[dict], list[dict]]:
    old = {item["id"]: item for item in (existing or [])}
    ids = _list(form, f"{prefix}_id")
    labels = {lang: _list(form, f"{prefix}_label_{lang}") for lang in LANGS}
    codes = _list(form, f"{prefix}_code") if with_code else []
    positions = _list(form, f"{prefix}_pos")
    remove = {value.strip() for value in _list(form, f"{prefix}_remove")}
    n = max([len(ids), *(len(values) for values in labels.values()), len(codes), len(positions)])

    def at(values: list[str], index: int) -> str:
        return values[index].strip() if index < len(values) else ""

    rows = []
    seen: set[str] = set()
    for index in range(n):
        item_id = at(ids, index)
        item_labels = {lang: at(labels[lang], index) for lang in LANGS}
        code = at(codes, index) if with_code else ""
        if not item_id and not code and not any(item_labels.values()):
            continue
        if item_id and item_id not in old:
            errors[prefix] = "error.invalid"
        if item_id in seen:
            errors[prefix] = "error.invalid"
        seen.add(item_id)
        if not item_labels["fr"]:
            errors[prefix] = "error.required"
        if any(len(value) > OPTION_LABEL_MAX for value in item_labels.values()) or len(code) > 40:
            errors[prefix] = "error.too_long"
        pos = _parse_int(at(positions, index)) or index + 1
        rows.append({"id": item_id, "code": code, **{f"label_{lang}": item_labels[lang] for lang in LANGS},
                     "_pos": (pos, index), "_remove": item_id in remove})
    if frozen:
        posted = {row["id"]: row for row in rows if row["id"] in old}
        rows = []
        for item in existing or []:
            row = posted.get(item["id"])
            original = matrix_rows([item], columns=not with_code)[0]
            if row is None:
                row = {"id": item["id"], "code": original.get("code", ""),
                       **{f"label_{lang}": original[f"label_{lang}"] for lang in LANGS}}
            row["_remove"] = False
            rows.append(row)
    else:
        rows.sort(key=lambda row: row["_pos"])
        rows = [row for row in rows if not row["_remove"]]
    if len(rows) < 1:
        errors[prefix] = "error.required"
    taken = set(old)
    stored = []
    for row in rows:
        item_id = row["id"]
        if not item_id:
            item_id = unique_slug(slugify(row["label_fr"]), taken, fallback=prefix)
            taken.add(item_id)
            row["id"] = item_id
        item = {"id": item_id, "label": {lang: row[f"label_{lang}"] for lang in LANGS}}
        if with_code:
            item["code"] = row.get("code", "")
        stored.append(item)
    clean = [{key: value for key, value in row.items() if not key.startswith("_")} for row in rows]
    return stored, clean


def parse_options(form: dict, existing: list | None, errors: dict) -> tuple[list[dict], list[dict]]:
    """Parse posted option rows.

    Returns ``(options_to_store, rows_for_rerender)``. Rows without id and with all labels empty are
    ignored. Existing option ids missing from the post are kept (appended, unchanged): option ids are
    immutable and options are never deleted, only hidden.
    """
    existing = existing or []
    existing_by_id = {o["id"]: o for o in existing}
    ids = _list(form, "opt_id")
    fr, lt, en = _list(form, "opt_label_fr"), _list(form, "opt_label_lt"), _list(form, "opt_label_en")
    hidden_marks = {v.strip() for v in _list(form, "opt_hidden")}
    positions = _list(form, "opt_pos")
    n = max(len(ids), len(fr), len(lt), len(en))

    def at(lst: list[str], i: int) -> str:
        return lst[i].strip() if i < len(lst) else ""

    rows: list[dict] = []
    seen: set[str] = set()
    for i in range(n):
        oid = at(ids, i)
        labels = {"fr": at(fr, i), "lt": at(lt, i), "en": at(en, i)}
        if not oid and not any(labels.values()):
            continue
        # Checked value = the option id for an existing row, "new<row index>" for a new row.
        hidden = (oid in hidden_marks) if oid else (f"new{i}" in hidden_marks)
        raw_pos = at(positions, i)
        pos = int(raw_pos) if raw_pos.isdigit() else i + 1
        row = {"id": oid, "label_fr": labels["fr"], "label_lt": labels["lt"], "label_en": labels["en"],
               "hidden": hidden, "_pos": (pos, i)}
        rows.append(row)
        if oid:
            if oid not in existing_by_id or oid in seen:
                errors["options"] = "error.invalid"
            seen.add(oid)
        if not labels["fr"]:
            errors["options"] = "error.required"
        elif any(len(v) > OPTION_LABEL_MAX for v in labels.values()):
            errors.setdefault("options", "error.too_long")
    # Option order = the "position" numbers the admin typed (ties keep the posted order).
    rows.sort(key=lambda r: r.pop("_pos"))
    # Keep existing options that were not posted.
    for o in existing:
        if o["id"] not in seen:
            rows.append({**option_rows([o])[0]})
            seen.add(o["id"])
    if errors.get("options"):
        return [], rows
    taken = set(existing_by_id)
    stored: list[dict] = []
    for row in rows:
        oid = row["id"]
        if not oid:
            oid = unique_slug(slugify(row["label_fr"]), taken, fallback="option")
            taken.add(oid)
            row["id"] = oid
        stored.append({"id": oid, "label": {"fr": row["label_fr"], "lt": row["label_lt"], "en": row["label_en"]},
                       "hidden": bool(row["hidden"])})
    if not any(not o["hidden"] for o in stored):
        errors["options"] = "error.no_options"
    return stored, rows


def parse_question_form(form: dict, qtype: str, existing: Question | None, taken_keys: set[str],
                        *, shape_editable: bool | None = None
                        ) -> tuple[dict[str, Any], list[dict], dict[str, str], dict[str, Any]]:
    """Validate the admin question form.

    Returns ``(values_for_rerender, option_rows_for_rerender, errors, data_to_store)``.
    Key and type are immutable.  By default scale/options are editable exactly while the question has no
    stored answers; callers may pass the already-computed flag to avoid repeating that lookup.
    """
    if existing is not None and shape_editable is None:
        session = object_session(existing)
        shape_editable = bool(session is not None and not question_has_answers(session, existing))
    shape_editable = bool(shape_editable)
    errors: dict[str, str] = {}
    values = empty_values(qtype)
    values["required"] = _first(form, "required").lower() in _TRUE
    data: dict[str, Any] = {"required": values["required"]}
    if qtype in ("scale", "matrix", "change", "number", "duration"):
        if "allow_na_shown" in form or "allow_na" in form or existing is None:
            values["allow_na"] = _first(form, "allow_na").lower() in _TRUE
        else:
            values["allow_na"] = bool(existing.allow_na)
        data["allow_na"] = values["allow_na"]
    for prefix in ("label", "min_label", "max_label", "unit_label"):
        for lang in LANGS:
            values[f"{prefix}_{lang}"] = _first(form, f"{prefix}_{lang}")
    values["max_length"] = _first(form, "max_length")
    values["max_days_back"] = _first(form, "max_days_back")
    values["unit_key"] = _first(form, "unit_key")
    values["decimals"] = _first(form, "decimals")
    values["chart_direction"] = _first(form, "chart_direction") or "inherit"
    values["multiple"] = _first(form, "allow_multiple").lower() in _TRUE

    if qtype in CHART_TYPES:
        direction = values["chart_direction"]
        if direction not in ("inherit", "higher", "lower", "none"):
            errors["chart_direction"] = "error.invalid"
        data["chart_direction"] = None if direction == "inherit" else direction

    if qtype == "yesno":
        from .core9 import effective_yes_no_labels
        defaults = effective_yes_no_labels(existing or {})
        labels: dict[str, dict[str, str]] = {"yes": {}, "no": {}}
        for answer in ("yes", "no"):
            for lang in LANGS:
                field = f"{answer}_label_{lang}"
                raw = _first(form, field)
                value = raw or defaults[answer][lang]
                values[field] = value
                if len(value) > OPTION_LABEL_MAX:
                    errors[field] = "error.too_long"
                labels[answer][lang] = value
        data["yes_no_labels"] = labels

    labels = _labels_from(form, "label")
    _check_labels(labels, "label", errors, required=True, max_len=LABEL_MAX)
    data["labels"] = labels

    prompt_hint = _labels_from(form, "prompt_hint")
    for language, text in prompt_hint.items():
        if len(text) > 500:
            errors[f"prompt_hint_{language}"] = "error.too_long"
    data["prompt_hint"] = prompt_hint if any(prompt_hint.values()) else None

    # Round 10: links are managed only through link groups (app/links.py, the
    # "Linked questions" section). A posted ``link_key`` (the removed Round-9
    # text field) is ignored, so saving a form never creates, changes or clears
    # a link; ``data`` therefore carries no ``link_key``.
    values["link_key"] = existing.link_key or "" if existing is not None else ""

    # R6.2 "Qui répond": checkboxes ``roles`` (teacher / parent / student), at least one. Unchecked checkboxes
    # are not posted, so the form sends a marker ``roles_shown``; without marker nor roles the field is left
    # unchanged (edit) / defaults to the stage's respondent roles (new, see campaigns.create_question).
    if "roles_shown" in form or "roles" in form:
        picked = [v.strip() for v in form.get("roles", []) if isinstance(v, str)]
        roles = [r for r in ROLE_ORDER if r in picked]
        if any(p not in ROLE_ORDER for p in picked):
            errors["roles"] = "error.invalid"
        elif not roles:
            errors["roles"] = "error.no_roles"
        data["roles"] = roles
        values["roles"] = roles
    else:
        values["roles"] = (list(existing.roles) if existing.roles else list(ROLE_ORDER)) if existing is not None \
            else []

    if existing is None:
        values["key"] = _first(form, "key")
        values["min"], values["max"] = _first(form, "min"), _first(form, "max")
        if values["key"]:
            if not KEY_RE.match(values["key"]) or values["key"] in RESERVED_KEYS:
                errors["key"] = "error.key_format"
            elif values["key"] in taken_keys:
                errors["key"] = "error.duplicate"
            data["key"] = values["key"]
        else:
            data["key"] = unique_slug(slugify(labels["fr"]), taken_keys)
        data["type"] = qtype
    else:
        values["key"] = existing.key
        editable_bounds = shape_editable or qtype == "number"
        values["min"] = _first(form, "min") if editable_bounds else ("" if existing.min is None else str(existing.min))
        values["max"] = _first(form, "max") if editable_bounds else ("" if existing.max is None else str(existing.max))

    if qtype in ("scale", "matrix"):
        if existing is None or shape_editable:
            lo, hi = _parse_int(values["min"]), _parse_int(values["max"])
            if lo is None or abs(lo) > SCALE_ABS:
                errors["min"] = "error.invalid"
            if hi is None or abs(hi) > SCALE_ABS:
                errors["max"] = "error.invalid"
            if lo is not None and hi is not None and "min" not in errors and "max" not in errors:
                if not (lo < hi and SCALE_POINTS[0] <= hi - lo + 1 <= SCALE_POINTS[1]):
                    errors["max"] = "error.min_max"
            data["min"], data["max"] = lo, hi
        for prefix in ("min_label", "max_label"):
            lab = _labels_from(form, prefix)
            _check_labels(lab, prefix, errors, required=False, max_len=LABEL_MAX)
            data[prefix] = lab if lab["fr"] else None
        lo = data.get("min", existing.min if existing is not None else None)
        hi = data.get("max", existing.max if existing is not None else None)
        scale_fields_posted = "scale_labels_shown" in form or any(
            str(name).startswith("scale_label_") for name in form)
        if scale_fields_posted and lo is not None and hi is not None and lo <= hi:
            stored_labels: dict[str, dict[str, str]] = {}
            for point in range(lo, hi + 1):
                point_labels = {lang: _first(form, scale_label_field(point, lang)) for lang in LANGS}
                for lang in LANGS:
                    values[scale_label_field(point, lang)] = point_labels[lang]
                _check_labels(point_labels, f"scale_label_{point}", errors,
                              required=False, max_len=LABEL_MAX)
                if point_labels["fr"]:
                    stored_labels[str(point)] = point_labels
            data["scale_labels"] = stored_labels or None
        elif existing is not None:
            data["scale_labels"] = ({str(value): dict(labels)
                                     for value, labels in (existing.scale_labels or {}).items()} or None)
        else:
            data["scale_labels"] = None
        if qtype == "matrix":
            rows, row_values = _parse_matrix_axis(form, "matrix_row",
                existing.matrix_rows if existing is not None else None, errors,
                frozen=existing is not None and not shape_editable, with_code=True)
            columns, column_values = _parse_matrix_axis(form, "matrix_col",
                existing.matrix_columns if existing is not None else None, errors,
                frozen=existing is not None and not shape_editable, with_code=False)
            data["matrix_rows"], data["matrix_columns"] = rows, columns
            values["matrix_rows"], values["matrix_columns"] = row_values, column_values
    elif qtype == "change":
        data["min"], data["max"] = None, None
        marker = "change_labels_shown" in form
        if marker:
            stored: dict[str, dict[str, str]] = {}
            for value in CHANGE_VALUES:
                labels = {lang: _first(form, change_label_field(value, lang)) for lang in LANGS}
                _check_labels(labels, f"change_label_{value}", errors, required=True, max_len=LABEL_MAX)
                stored[str(value)] = labels
                for lang in LANGS:
                    values[change_label_field(value, lang)] = labels[lang]
            data["change_labels"] = stored
        elif existing is not None:
            data["change_labels"] = dict(existing.change_labels) if existing.change_labels else None
        else:
            data["change_labels"] = None
    elif qtype == "number":
        # Unit identity is immutable. Labels may be corrected, while bounds
        # and precision apply only to future submissions.
        if existing is not None:
            values["unit_key"] = existing.unit_key or ""
        elif not values["unit_key"]:
            # Round 14: the unit is optional (form hint "Default: no unit"); numbers without one share "none".
            values["unit_key"] = slugify(values[f"unit_label_fr"] or values[f"unit_label_en"] or "none")
        if not UNIT_KEY_RE.fullmatch(values["unit_key"]):
            errors["unit_key"] = "error.invalid"
        data["unit_key"] = values["unit_key"]
        unit_labels = _labels_from(form, "unit_label")
        _check_labels(unit_labels, "unit_label", errors, required=False, max_len=40)
        data["unit_labels"] = unit_labels
        decimals = _parse_int(values["decimals"])
        if decimals is None or not 0 <= decimals <= 2:
            errors["decimals"] = "error.out_of_range"
        data["decimals"] = decimals

        bounds: dict[str, float | None] = {}
        for field in ("min", "max"):
            raw = values[field]
            if raw == "":
                bounds[field] = None
                continue
            try:
                parsed = Decimal(raw)
            except InvalidOperation:
                parsed = Decimal("NaN")
            if not parsed.is_finite() or abs(parsed) > NUMBER_ABS:
                errors[field] = "error.invalid"
                bounds[field] = None
            else:
                bounds[field] = float(parsed)
        if (bounds["min"] is not None and bounds["max"] is not None and
                bounds["min"] >= bounds["max"]):
            errors["max"] = "r8n.admin.min_max"
        data.update(bounds)
    elif qtype == "duration":
        bounds: dict[str, int | None] = {}
        for side in ("min", "max"):
            hfield, mfield = f"duration_{side}_hours", f"duration_{side}_minutes"
            hours, minutes = _first(form, hfield), _first(form, mfield)
            values[hfield], values[mfield] = hours, minutes
            if not hours and not minutes:
                bounds[side] = None
                continue
            if not hours or not minutes:
                errors[hfield] = "error.invalid"
                bounds[side] = None
                continue
            h, m = _parse_int(hours), _parse_int(minutes)
            if h is None or m is None or not 0 <= h <= 24 or not 0 <= m <= 59 or (h == 24 and m):
                errors[hfield] = "error.out_of_range"
                bounds[side] = None
            else:
                bounds[side] = h * 60 + m
        if bounds["min"] is not None and bounds["max"] is not None and bounds["min"] >= bounds["max"]:
            errors["duration_max_hours"] = "error.min_max"
        data.update(bounds)
    elif qtype == "text":
        raw = values["max_length"]
        ml = DEFAULT_TEXT_MAX if raw == "" else _parse_int(raw)
        if ml is None:
            errors["max_length"] = "error.invalid"
        elif not TEXT_MAX_RANGE[0] <= ml <= TEXT_MAX_RANGE[1]:
            errors["max_length"] = "error.out_of_range"
        data["max_length"] = ml
    elif qtype == "date":
        raw = values["max_days_back"]
        n = DEFAULT_MAX_DAYS_BACK if raw == "" else _parse_int(raw)
        if n is None:
            errors["max_days_back"] = "error.invalid"
        elif not MAX_DAYS_BACK_RANGE[0] <= n <= MAX_DAYS_BACK_RANGE[1]:
            errors["max_days_back"] = "error.out_of_range"
        data["max_days_back"] = n
    opt_rows: list[dict] = []
    if qtype in OPTION_TYPES and (existing is None or shape_editable):
        stored, opt_rows = parse_options(form, existing.options if existing is not None else None, errors)
        data["options"] = stored
    elif qtype in OPTION_TYPES:
        opt_rows = option_rows(existing.options)
    return values, opt_rows, errors, data


def apply(q: Question, data: dict[str, Any]) -> None:
    """Write validated mutable fields (and, for a new question, the immutable ones)."""
    q.required = data["required"]
    q.labels = dict(data["labels"])
    q.prompt_hint = dict(data["prompt_hint"]) if data.get("prompt_hint") else None
    if "link_key" in data:
        q.link_key = data["link_key"]
    if "chart_direction" in data:
        q.chart_direction = data["chart_direction"]
    if q.type == "yesno" and "yes_no_labels" in data:
        q.yes_no_labels = {answer: dict(labels)
                           for answer, labels in data["yes_no_labels"].items()}
    if q.type in ("scale", "matrix", "change", "number", "duration") and "allow_na" in data:
        q.allow_na = bool(data["allow_na"])
    if q.type in ("scale", "matrix"):
        if "min" in data:
            q.min, q.max = data["min"], data["max"]
        q.min_label = dict(data["min_label"]) if data.get("min_label") else None
        q.max_label = dict(data["max_label"]) if data.get("max_label") else None
        q.scale_labels = ({str(value): dict(labels) for value, labels in data["scale_labels"].items()}
                          if data.get("scale_labels") else None)
        if q.type == "matrix" and "matrix_rows" in data:
            q.matrix_rows = [dict(row, label=dict(row["label"])) for row in data["matrix_rows"]]
            q.matrix_columns = [dict(col, label=dict(col["label"])) for col in data["matrix_columns"]]
    elif q.type == "change":
        q.min = q.max = None
        q.change_labels = ({value: dict(labels) for value, labels in data["change_labels"].items()}
                           if data.get("change_labels") else None)
    elif q.type == "number":
        q.min, q.max = data.get("min"), data.get("max")
        q.unit_key = data["unit_key"]
        q.unit_labels = dict(data["unit_labels"])
        q.decimals = data["decimals"]
    elif q.type == "duration":
        q.min, q.max = data.get("min"), data.get("max")
    elif q.type == "text":
        q.max_length = data["max_length"]
    elif q.type in OPTION_TYPES and "options" in data:
        q.options = [dict(o, label=dict(o["label"])) for o in data["options"]]
    elif q.type == "date":
        q.max_days_back = data["max_days_back"]
    if data.get("roles"):
        q.roles = list(data["roles"])


def question_has_answers(db: Session, q: Question) -> bool:
    """Whether any entry stores a non-empty answer under this immutable question key."""
    for answers in db.scalars(select(Entry.answers)).all():
        if (answers or {}).get(q.key) not in (None, "", []):
            return True
    return False


def shape_editable(db: Session, q: Question) -> bool:
    return not question_has_answers(db, q)


def valid_type(raw: str | None) -> str | None:
    return raw if raw in TYPES else None
