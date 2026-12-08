"""Questionnaire: load + validate questions.yaml, localize, validate submitted answers."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import re
import yaml

LANGS = ("fr", "lt", "en")
# Types of questions.yaml (seed) — round 1/2.
YAML_TYPES = ("scale", "yesno", "choice", "text")
# All types (R5.3). Order = order of the "Ajouter une question" picker (screen 52).
TYPES = ("scale", "matrix", "change", "number", "duration", "yesno", "choice", "checks", "text", "date", "time", "moment", "subject")
NEW_TYPES = ("matrix", "change", "number", "duration", "checks", "date", "time", "moment", "subject")
OPTION_TYPES = ("choice", "checks")          # options edited in the question form
LIST_TYPES = ("moment", "subject")           # options = school lists of Paramètres (app/lists.py)
CHART_TYPES = ("scale", "matrix", "change", "number", "duration", "yesno", "choice", "checks", "moment", "subject")
CHANGE_VALUES = (-2, -1, 0, 1, 2)
NA_SENTINEL = "na"
CANT_ASSESS_LABELS = {
    "en": "Can't assess", "fr": "Impossible d'évaluer", "lt": "Negaliu įvertinti",
}
CANT_ASSESS_SHORT = {"en": "N/A", "fr": "N/É", "lt": "N/V"}
DEFAULT_CHANGE_LABELS = {
    "-2": {"fr": "Bien pire", "lt": "Daug blogiau", "en": "Much worse"},
    "-1": {"fr": "Pire", "lt": "Blogiau", "en": "Worse"},
    "0": {"fr": "Aucun changement", "lt": "Be pokyčių", "en": "No change"},
    "1": {"fr": "Mieux", "lt": "Geriau", "en": "Better"},
    "2": {"fr": "Bien mieux", "lt": "Daug geriau", "en": "Much better"},
}
DEFAULT_TEXT_MAX = 5000
DEFAULT_MAX_DAYS_BACK = 14
MAX_DAYS_BACK_RANGE = (0, 366)
YES, NO = "yes", "no"
TIME_RE = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")


class QuestionnaireError(ValueError):
    pass


def _labels(obj: Any, where: str) -> dict[str, str]:
    if isinstance(obj, str):
        obj = {"fr": obj}
    if not isinstance(obj, dict) or not isinstance(obj.get("fr"), str) or not obj["fr"].strip():
        raise QuestionnaireError(f"{where}: labels need at least a non-empty 'fr' string")
    out = {}
    for lang in LANGS:
        val = obj.get(lang)
        out[lang] = val if isinstance(val, str) and val.strip() else obj["fr"]
    return out


def parse_questions(data: Any) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get("questions"), list) or not data["questions"]:
        raise QuestionnaireError("questions.yaml must contain a non-empty 'questions' list")
    seen: set[str] = set()
    out: list[dict] = []
    for i, q in enumerate(data["questions"]):
        where = f"question #{i + 1}"
        if not isinstance(q, dict):
            raise QuestionnaireError(f"{where}: must be a mapping")
        qid = q.get("id")
        if not isinstance(qid, str) or not qid.strip() or qid == "csrf_token":
            raise QuestionnaireError(f"{where}: invalid id")
        if qid in seen:
            raise QuestionnaireError(f"{where}: duplicate id {qid!r}")
        seen.add(qid)
        where = f"question {qid!r}"
        qtype = q.get("type")
        if qtype not in YAML_TYPES:
            raise QuestionnaireError(f"{where}: type must be one of {YAML_TYPES}")
        item: dict[str, Any] = {
            "id": qid,
            "type": qtype,
            "required": bool(q.get("required", False)),
            "label": _labels(q.get("label"), where),
        }
        if qtype == "scale":
            lo, hi = q.get("min"), q.get("max")
            if not isinstance(lo, int) or not isinstance(hi, int) or isinstance(lo, bool) or lo >= hi:
                raise QuestionnaireError(f"{where}: scale needs integer min < max")
            item["min"], item["max"] = lo, hi
            item["min_label"] = _labels(q["min_label"], where) if q.get("min_label") else None
            item["max_label"] = _labels(q["max_label"], where) if q.get("max_label") else None
            item["scale_labels"] = {
                str(value): _labels(labels, where)
                for value, labels in (q.get("scale_labels") or {}).items()
                if str(value).lstrip("-").isdigit() and lo <= int(value) <= hi
            }
        elif qtype == "choice":
            opts = q.get("options")
            if not isinstance(opts, list) or not opts:
                raise QuestionnaireError(f"{where}: choice needs options")
            oids: set[str] = set()
            item["options"] = []
            for o in opts:
                if not isinstance(o, dict) or not isinstance(o.get("id"), str) or not o["id"]:
                    raise QuestionnaireError(f"{where}: each option needs an id")
                if o["id"] in oids:
                    raise QuestionnaireError(f"{where}: duplicate option {o['id']!r}")
                oids.add(o["id"])
                item["options"].append({"id": o["id"], "label": _labels(o.get("label"), where)})
        elif qtype == "text":
            ml = q.get("max_length", DEFAULT_TEXT_MAX)
            if not isinstance(ml, int) or isinstance(ml, bool) or ml <= 0:
                raise QuestionnaireError(f"{where}: max_length must be a positive integer")
            item["max_length"] = ml
        out.append(item)
    return out


def load_questions(path: str | Path) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        return parse_questions(yaml.safe_load(fh))


def localize(questions: list[dict], lang: str) -> list[dict]:
    """Questions as template dicts (see SPEC 'entry_form.html')."""
    out = []
    for q in questions:
        item = {
            "id": q["id"],
            "type": q["type"],
            "required": q["required"],
            "label": q["label"][lang],
            "prompt_hint": ((q.get("prompt_hint") or {}).get(lang)
                            or (q.get("prompt_hint") or {}).get("fr") or ""),
            "min": q.get("min"),
            "max": q.get("max"),
            "min_label": q["min_label"][lang] if q.get("min_label") else None,
            "max_label": q["max_label"][lang] if q.get("max_label") else None,
            "scale_labels": effective_scale_labels(q, lang),
            "options": [{"id": o["id"], "label": o["label"][lang]} for o in q.get("options", [])],
            "max_length": q.get("max_length"),
            "max_days_back": q.get("max_days_back"),
        }
        if "allow_na" in q:
            item["allow_na"] = bool(q.get("allow_na"))
            item["cant_assess_label"] = CANT_ASSESS_LABELS[lang]
            item["cant_assess_short"] = CANT_ASSESS_SHORT[lang]
        if q["type"] == "change":
            item["change_labels"] = {int(value): labels[lang]
                                     for value, labels in (q.get("change_labels") or {}).items()}
        if q["type"] == "number":
            item["decimals"] = q.get("decimals")
            item["unit_key"] = q.get("unit_key")
            item["unit_label"] = (q.get("unit_labels") or {}).get(lang, "")
        if q["type"] == "duration":
            item["min_hours"], item["min_minutes"] = divmod(q.get("min") or 0, 60)
            item["max_hours"], item["max_minutes"] = divmod(q.get("max") or 0, 60)
        if q["type"] == "matrix":
            item["matrix_rows"] = [{"id": row["id"], "code": row.get("code", ""),
                                    "label": row["label"][lang]} for row in q.get("matrix_rows", [])]
            item["matrix_columns"] = [{"id": col["id"], "label": col["label"][lang]}
                                      for col in q.get("matrix_columns", [])]
        out.append(item)
    return out


def effective_scale_labels(q: Mapping[str, Any], lang: str) -> dict[int, str]:
    """Localized labels for every point, including legacy end-label fallbacks.

    Explicit per-value labels win for the minimum and maximum. Missing middle
    labels are empty; missing end labels retain the old min/max wording.
    """
    lo, hi = q.get("min"), q.get("max")
    if not isinstance(lo, int) or isinstance(lo, bool) or not isinstance(hi, int) or isinstance(hi, bool):
        return {}
    explicit = q.get("scale_labels") or {}

    def localized(labels: Any) -> str:
        if not isinstance(labels, Mapping):
            return ""
        return str(labels.get(lang) or labels.get("fr") or "")

    out: dict[int, str] = {}
    for point in range(lo, hi + 1):
        label = localized(explicit.get(str(point), explicit.get(point)))
        if not label and point == lo:
            label = localized(q.get("min_label"))
        if not label and point == hi:
            label = localized(q.get("max_label"))
        out[point] = label
    return out


def scale_value_text(q: Mapping[str, Any], value: Any, lang: str) -> str:
    """A stored scale point as ``number · label`` when wording is available."""
    if not isinstance(value, int) or isinstance(value, bool):
        return str(value)
    label = effective_scale_labels(q, lang).get(value, "")
    return f"{value} · {label}" if label else str(value)


def vilnius_today() -> date:
    return datetime.now(ZoneInfo("Europe/Vilnius")).date()


def validate_answers(questions: list[dict], form: Mapping[str, list[str]], today: date | None = None
                     ) -> tuple[dict, dict]:
    """Validate submitted form values.

    ``form`` maps field name -> list of submitted values (multi-dict). Returns
    ``(answers, errors)``; ``errors`` maps question id -> error key
    ('required', 'invalid', 'too_long', 'out_of_range', 'future', 'too_old'). Unknown keys are reported
    under the key of the unknown field itself. ``today`` (Vilnius date) bounds "date" questions.

    Stored values: scale int, change int, yesno bool, choice option id, checks [option ids in option order], text str,
    date "YYYY-MM-DD", time "HH:MM", moment/subject list item id (int).
    """
    today = today or vilnius_today()
    answers: dict[str, Any] = {}
    errors: dict[str, str] = {}
    known = {q["id"] for q in questions}
    composite = {
        f"{q['id']}__{part}"
        for q in questions for part in (
            (["hours", "minutes", "na"] if q["type"] == "duration" else []) +
            ([f"{row['id']}__{col['id']}" for row in q.get("matrix_rows", [])
              for col in q.get("matrix_columns", [])] if q["type"] == "matrix" else []))
    }
    for key in form:
        if key not in known and key not in composite:
            errors[key] = "invalid"
    for q in questions:
        qid = q["id"]
        t = q["type"]
        if t == "matrix":
            cells: dict[str, Any] = {}
            cell_errors: dict[str, str] = {}
            prior = form.get(qid, [])
            if len(prior) == 1 and isinstance(prior[0], dict):
                prior_cells = prior[0]
            elif len(prior) == 1 and isinstance(prior[0], str) and prior[0].startswith("{"):
                import json
                try:
                    decoded = json.loads(prior[0])
                except (TypeError, ValueError):
                    decoded = None
                if isinstance(decoded, dict):
                    prior_cells = decoded
                else:
                    prior_cells = {}
            else:
                prior_cells = {}
            for row in q.get("matrix_rows", []):
                for col in q.get("matrix_columns", []):
                    cell = f"{row['id']}|{col['id']}"
                    field = f"{qid}__{row['id']}__{col['id']}"
                    values = form.get(field, [])
                    raw = values[0].strip() if len(values) == 1 and isinstance(values[0], str) else ""
                    if not raw and cell in prior_cells:
                        old = prior_cells[cell]
                        raw = str(old)
                    if not raw:
                        if q["required"]:
                            cell_errors[cell] = "required"
                        continue
                    if raw == NA_SENTINEL and q.get("allow_na"):
                        cells[cell] = NA_SENTINEL
                        continue
                    try:
                        value = int(raw, 10)
                    except ValueError:
                        cell_errors[cell] = "invalid"
                        continue
                    if not q["min"] <= value <= q["max"]:
                        cell_errors[cell] = "out_of_range"
                    else:
                        cells[cell] = value
            if cell_errors:
                errors[qid] = cell_errors
            if cells:
                answers[qid] = cells
            continue
        if t == "duration":
            direct = form.get(qid, [])
            if len(direct) == 1 and isinstance(direct[0], str) and direct[0].strip():
                raw = direct[0].strip()
                if raw == NA_SENTINEL and q.get("allow_na"):
                    answers[qid] = NA_SENTINEL
                    continue
                try:
                    total = int(raw, 10)
                except ValueError:
                    errors[qid] = "invalid"
                    continue
            else:
                na = form.get(f"{qid}__na", [])
                if any(v == NA_SENTINEL for v in na) and q.get("allow_na"):
                    answers[qid] = NA_SENTINEL
                    continue
                hours_list = form.get(f"{qid}__hours", [])
                minutes_list = form.get(f"{qid}__minutes", [])
                hours = hours_list[0].strip() if len(hours_list) == 1 and isinstance(hours_list[0], str) else ""
                minutes = minutes_list[0].strip() if len(minutes_list) == 1 and isinstance(minutes_list[0], str) else ""
                if not hours and not minutes:
                    if q["required"]:
                        errors[qid] = "required"
                    continue
                if not hours or not minutes:
                    errors[qid] = "invalid"
                    continue
                try:
                    h, m = int(hours, 10), int(minutes, 10)
                except ValueError:
                    errors[qid] = "invalid"
                    continue
                if not (0 <= h <= 24 and 0 <= m <= 59) or (h == 24 and m != 0):
                    errors[qid] = "out_of_range"
                    continue
                total = h * 60 + m
            if not 0 <= total <= 1440:
                errors[qid] = "out_of_range"
                continue
            if ((q.get("min") is not None and total < q["min"]) or
                    (q.get("max") is not None and total > q["max"])):
                errors[qid] = "out_of_range"
                continue
            answers[qid] = total
            continue
        raw_list = form.get(qid, [])
        if t == "checks":
            if any(not isinstance(v, str) for v in raw_list):
                errors[qid] = "invalid"
                continue
            picked = {v.strip() for v in raw_list if v.strip()}
            option_ids = [o["id"] for o in q["options"]]
            if picked - set(option_ids):
                errors[qid] = "invalid"
                continue
            if not picked:
                if q["required"]:
                    errors[qid] = "required"
                continue
            answers[qid] = [oid for oid in option_ids if oid in picked]
            continue
        if (t == "number" and raw_list.count(NA_SENTINEL) == 1 and
                all(value in ("", NA_SENTINEL) for value in raw_list)):
            raw_list = [NA_SENTINEL]
        if len(raw_list) > 1:
            errors[qid] = "invalid"
            continue
        raw = raw_list[0] if raw_list else ""
        if not isinstance(raw, str):
            errors[qid] = "invalid"
            continue
        if t == "text":
            raw = clean_text(raw)
            if not raw.strip():
                raw = ""
        else:
            raw = raw.strip()
        if raw == "":
            if q["required"]:
                errors[qid] = "required"
            continue
        if raw == NA_SENTINEL:
            if t in ("scale", "change", "number") and bool(q.get("allow_na")):
                answers[qid] = NA_SENTINEL
            else:
                errors[qid] = "invalid"
            continue
        if t == "scale":
            try:
                val = int(raw, 10)
            except ValueError:
                errors[qid] = "invalid"
                continue
            if not q["min"] <= val <= q["max"]:
                errors[qid] = "out_of_range"
                continue
            answers[qid] = val
        elif t == "change":
            try:
                val = int(raw, 10)
            except ValueError:
                errors[qid] = "invalid"
                continue
            if val not in CHANGE_VALUES:
                errors[qid] = "out_of_range"
                continue
            answers[qid] = val
        elif t == "number":
            try:
                value = Decimal(raw)
            except InvalidOperation:
                errors[qid] = "invalid"
                continue
            if not value.is_finite():
                errors[qid] = "invalid"
                continue
            decimals = q.get("decimals")
            if not isinstance(decimals, int) or isinstance(decimals, bool) or not 0 <= decimals <= 2:
                errors[qid] = "invalid"
                continue
            # Places of the value, not of its spelling: a stored 18.0 comes back as "18.0" when a draft is
            # re-validated (Review and submit) and is a whole number (round 15, prod 08.12). Counted exactly on
            # the digits (no decimal context: no rounding, no overflow on huge exponents).
            _sign, digits, exponent = value.as_tuple()
            if abs(exponent) > 30 or len(digits) > 30:
                errors[qid] = "invalid"
                continue
            digits = list(digits)
            while exponent < 0 and len(digits) > 1 and digits[-1] == 0:
                digits.pop()
                exponent += 1
            places = 0 if not any(digits) else max(0, -exponent)          # 0.0 is a whole number too
            if places > decimals:
                errors[qid] = "decimal_places"
                continue
            lo, hi = q.get("min"), q.get("max")
            if ((lo is not None and value < Decimal(str(lo))) or
                    (hi is not None and value > Decimal(str(hi)))):
                errors[qid] = "out_of_range"
                continue
            answers[qid] = float(value)
        elif t == "yesno":
            if raw not in (YES, NO):
                errors[qid] = "invalid"
                continue
            answers[qid] = raw == YES
        elif t == "choice":
            if raw not in {o["id"] for o in q["options"]}:
                errors[qid] = "invalid"
                continue
            answers[qid] = raw
        elif t in LIST_TYPES:
            if raw not in {o["id"] for o in q["options"]}:
                errors[qid] = "invalid"
                continue
            answers[qid] = int(raw)
        elif t == "text":
            limit = q.get("max_length")
            if len(raw) > (DEFAULT_TEXT_MAX if limit is None else limit):   # None = default maximum
                errors[qid] = "too_long"
                continue
            answers[qid] = raw
        elif t == "date":
            try:
                d = date.fromisoformat(raw)
            except ValueError:
                errors[qid] = "invalid"
                continue
            if len(raw) != 10:
                errors[qid] = "invalid"
                continue
            if raw == q.get("keep_value"):     # unchanged stored date of an edited entry (see qstore.visible)
                answers[qid] = raw
                continue
            back = q.get("max_days_back")
            back = DEFAULT_MAX_DAYS_BACK if back is None else back
            if d > today:
                errors[qid] = "future"
                continue
            if d < today - timedelta(days=back):
                errors[qid] = "too_old"
                continue
            answers[qid] = d.isoformat()
        elif t == "time":
            if not TIME_RE.match(raw):
                errors[qid] = "invalid"
                continue
            answers[qid] = raw
        else:
            errors[qid] = "invalid"
    return answers, errors


def date_question(questions: list[dict]) -> dict | None:
    """The stage's "Date d'observation" question (at most one per stage)."""
    return next((q for q in questions if q["type"] == "date"), None)


def without_date_question(questions: list[dict]) -> list[dict]:
    """Round 12: what a weekly form asks. The period choice replaces the "Date d'observation" question, and a
    category / group heading that only held this question goes with it."""
    out: list[dict] = []
    pending: list[dict] = []
    for q in questions:
        if q["type"] == "r8_category":
            pending = [q]
        elif q["type"] == "r8_group":
            pending = [row for row in pending if row["type"] == "r8_category"] + [q]
        elif q["type"] != "date":
            out += pending + [q]
            pending = []
    return out


def with_fixed_date(questions: list[dict], day: date) -> list[dict]:
    """Round 12: the weekly date answer comes from the period choice, already checked against the questionnaire's
    own bounds (``weekly.choices``), so the question's ``max_days_back`` does not apply to it."""
    return [{**q, "keep_value": day.isoformat()} if q["type"] == "date" else q for q in questions]


_CONTROL_RE = re.compile(r"[\x00-\x08\x0e-\x1f\x7f]")


def clean_text(raw: str) -> str:
    """Normalise newlines and drop control characters (they break XLSX export)."""
    raw = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\x0b", "\n").replace("\x0c", "\n")
    return _CONTROL_RE.sub("", raw)


def answers_to_form_values(answers: dict) -> dict[str, str]:
    """Stored answers -> string values for pre-filling the form."""
    out: dict[str, Any] = {}
    for k, v in (answers or {}).items():
        if isinstance(v, bool):
            out[k] = YES if v else NO
        elif v is None:
            out[k] = ""
        elif isinstance(v, dict):
            out[k] = dict(v)
        elif isinstance(v, list):          # checks: list of option ids (template tests membership)
            out[k] = [str(x) for x in v]
        else:
            out[k] = str(v)
    return out


def display_value(q: dict | None, value: Any, lang: str, t) -> str:
    """Human-readable, localized text of one stored answer value."""
    if q is None:
        if isinstance(value, bool):
            return t("answer.yes") if value else t("answer.no")
        if isinstance(value, list):
            return ", ".join(str(v) for v in value)
        return "" if value is None else str(value)
    # Historical explicit answers remain meaningful if an administrator later
    # disables the option for future submissions.
    if value == NA_SENTINEL and q["type"] in ("scale", "matrix", "change", "number", "duration"):
        return CANT_ASSESS_LABELS[lang]
    if q["type"] == "duration" and isinstance(value, int) and not isinstance(value, bool):
        return format_duration(value, lang)
    if q["type"] == "matrix" and isinstance(value, dict):
        return "; ".join(text for _label, text in answer_rows(q, value, lang, t))
    if q["type"] == "scale" and isinstance(value, int) and not isinstance(value, bool):
        return scale_value_text(q, value, lang)
    if q["type"] == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
        return format_number(value, q.get("decimals", 0), lang, q.get("unit_labels"))
    if q["type"] == "change" and isinstance(value, int) and not isinstance(value, bool):
        labels = q.get("change_labels") or DEFAULT_CHANGE_LABELS
        return labels.get(str(value), {}).get(lang) or (f"+{value}" if value > 0 else str(value))
    if q["type"] == "yesno" and isinstance(value, bool):
        return t("answer.yes") if value else t("answer.no")
    if q["type"] in ("choice",) + LIST_TYPES:
        for o in q["options"]:
            if o["id"] == str(value):
                return o["label"][lang]
        return str(value)
    if q["type"] == "checks" and isinstance(value, list):
        labels = {o["id"]: o["label"][lang] for o in q["options"]}
        return ", ".join(labels.get(str(v), str(v)) for v in value)
    if q["type"] == "date" and isinstance(value, str):
        try:
            d = date.fromisoformat(value)
        except ValueError:
            return value
        from . import datefmt
        return f"{t('r9a.fmt.wd.' + str(d.weekday()))} {datefmt.day(d, t, year=True)}"
    if isinstance(value, bool):
        return t("answer.yes") if value else t("answer.no")
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return "" if value is None else str(value)


def format_number(value: int | float, decimals: int, lang: str = "en",
                  unit_labels: dict | None = None) -> str:
    """Render a stored number with its configured precision and resolved unit."""
    text = f"{Decimal(str(value)):.{decimals}f}"
    if lang != "en":
        text = text.replace(".", ",")
    labels = unit_labels or {}
    unit = labels.get(lang) or labels.get("fr") or ""
    return f"{text} {unit}".strip()


def format_duration(total_minutes: int, lang: str = "en") -> str:
    hours, minutes = divmod(int(total_minutes), 60)
    if lang == "fr":
        return f"{hours} h {minutes:02d}"
    if lang == "lt":
        return f"{hours} val. {minutes:02d} min."
    return f"{hours} h {minutes:02d} min"


def answer_rows(q: dict, value: Any, lang: str, t) -> list[tuple[str, str]]:
    """Expand one answer into presentation rows (one row per matrix cell)."""
    if q.get("type") != "matrix" or not isinstance(value, dict):
        return [(q["label"][lang], display_value(q, value, lang, t))]
    rows = {row["id"]: row for row in q.get("matrix_rows", [])}
    cols = {col["id"]: col for col in q.get("matrix_columns", [])}
    out = []
    for row in q.get("matrix_rows", []):
        for col in q.get("matrix_columns", []):
            key = f"{row['id']}|{col['id']}"
            if key not in value:
                continue
            row_label = row.get("label", {}).get(lang) or row.get("label", {}).get("fr", "")
            if row.get("code"):
                row_label = f"{row['code']} · {row_label}"
            col_label = col.get("label", {}).get(lang) or col.get("label", {}).get("fr", "")
            raw = value[key]
            text = CANT_ASSESS_LABELS[lang] if raw == NA_SENTINEL else scale_value_text(q, raw, lang)
            out.append((f"{row_label} · {col_label}", text))
    return out


def answers_display(questions: list[dict], answers: dict, lang: str, t) -> list[tuple[str, str]]:
    """(label, value_text) pairs; immutable storage keys are never presentation."""
    answers = answers or {}
    out = []
    by_id = {q["id"]: q for q in questions}
    for q in questions:
        if q["id"] in answers and answers[q["id"]] not in (None, "", []):
            out.extend(answer_rows(q, answers[q["id"]], lang, t))
    for k in sorted(set(answers) - set(by_id)):
        if answers[k] not in (None, "", []):
            out.append((t("r8f.unknown_question"), display_value(None, answers[k], lang, t)))
    return out
