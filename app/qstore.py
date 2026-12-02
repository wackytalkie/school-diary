"""Questionnaire stored in the DB (SPEC 16): seeding, loading in the dict shape used by ``questions.py``,
and parsing/validation of the admin question form.

Question dict shape (same as ``questions.parse_questions`` plus a few extra keys)::

    {"id": key, "db_id": int, "type", "required", "hidden", "label": {fr,lt,en},
     "min", "max", "min_label": {..}|None, "max_label": {..}|None, "max_length",
     "options": [{"id", "label": {..}, "hidden"}]}

Labels are resolved: empty LT/EN fall back to FR.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session

from . import lists
from .db import Entry, Question, Setting
from .questions import (DEFAULT_MAX_DAYS_BACK, DEFAULT_TEXT_MAX, LANGS, LIST_TYPES, MAX_DAYS_BACK_RANGE,
                        OPTION_TYPES, TYPES, load_questions)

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
        "label": resolve_labels(q.labels) or {lang: q.key for lang in LANGS},
        "min": q.min,
        "max": q.max,
        "min_label": resolve_labels(q.min_label),
        "max_label": resolve_labels(q.max_label),
        "max_length": q.max_length,
        "max_days_back": (q.max_days_back if q.max_days_back is not None else DEFAULT_MAX_DAYS_BACK)
        if q.type == "date" else None,
        "stage_id": q.stage_id,
        "indicator_id": q.indicator_id,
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
    Across stages the order is (campaign, stage position, question position)."""
    from .db import Stage
    q = select(Question)
    if stage_id is ALL:
        q = q.outerjoin(Stage, Question.stage_id == Stage.id).order_by(
            Stage.campaign_id, Stage.position, Question.position, Question.id)
    else:
        q = q.where(Question.stage_id.is_(None) if stage_id is None else Question.stage_id == stage_id)
        q = q.order_by(Question.position, Question.id)
    return list(db.scalars(q).all())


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


def move(db: Session, q: Question, direction: str) -> bool:
    """Move within the question's own stage."""
    qs = ordered(db, q.stage_id)
    # Normalise positions first (robust against duplicates).
    for i, item in enumerate(qs):
        item.position = i
    idx = next(i for i, item in enumerate(qs) if item.id == q.id)
    other = idx - 1 if direction == "up" else idx + 1 if direction == "down" else None
    if other is None or not 0 <= other < len(qs):
        return False
    qs[idx].position, qs[other].position = qs[other].position, qs[idx].position
    return True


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


def empty_values(qtype: str) -> dict[str, Any]:
    values: dict[str, Any] = {"key": "", "required": False, "type": qtype}
    for lang in LANGS:
        values[f"label_{lang}"] = ""
        values[f"min_label_{lang}"] = ""
        values[f"max_label_{lang}"] = ""
    values.update({"min": "1", "max": "5", "max_length": str(DEFAULT_TEXT_MAX),
                   "max_days_back": str(DEFAULT_MAX_DAYS_BACK)})
    # R5.3 defaults: "Date d'observation" required, "Heure" optional (assumption 25).
    values["required"] = qtype == "date"
    return values


def question_values(q: Question) -> dict[str, Any]:
    values = empty_values(q.type)
    values["key"] = q.key
    values["required"] = bool(q.required)
    values["roles"] = [r for r in ROLE_ORDER if r in q.roles] if q.roles else list(ROLE_ORDER)
    for lang in LANGS:
        values[f"label_{lang}"] = (q.labels or {}).get(lang, "") or ""
        values[f"min_label_{lang}"] = (q.min_label or {}).get(lang, "") or ""
        values[f"max_label_{lang}"] = (q.max_label or {}).get(lang, "") or ""
    values["min"] = "" if q.min is None else str(q.min)
    values["max"] = "" if q.max is None else str(q.max)
    values["max_length"] = "" if q.max_length is None else str(q.max_length)
    values["max_days_back"] = str(q.max_days_back if q.max_days_back is not None else DEFAULT_MAX_DAYS_BACK)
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
    for prefix in ("label", "min_label", "max_label"):
        for lang in LANGS:
            values[f"{prefix}_{lang}"] = _first(form, f"{prefix}_{lang}")
    values["max_length"] = _first(form, "max_length")
    values["max_days_back"] = _first(form, "max_days_back")
    data: dict[str, Any] = {"required": values["required"]}

    labels = _labels_from(form, "label")
    _check_labels(labels, "label", errors, required=True, max_len=LABEL_MAX)
    data["labels"] = labels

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
        values["min"] = _first(form, "min") if shape_editable else ("" if existing.min is None else str(existing.min))
        values["max"] = _first(form, "max") if shape_editable else ("" if existing.max is None else str(existing.max))

    if qtype == "scale":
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
    if q.type == "scale":
        if "min" in data:
            q.min, q.max = data["min"], data["max"]
        q.min_label = dict(data["min_label"]) if data.get("min_label") else None
        q.max_label = dict(data["max_label"]) if data.get("max_label") else None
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
