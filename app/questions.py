"""Questionnaire: load + validate questions.yaml, localize, validate submitted answers."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import re
import yaml

LANGS = ("fr", "lt", "en")
# Types of questions.yaml (seed) — round 1/2.
YAML_TYPES = ("scale", "yesno", "choice", "text")
# All types (R5.3). Order = order of the "Ajouter une question" picker (screen 52).
TYPES = ("scale", "yesno", "choice", "checks", "text", "date", "time", "moment", "subject")
NEW_TYPES = ("checks", "date", "time", "moment", "subject")
OPTION_TYPES = ("choice", "checks")          # options edited in the question form
LIST_TYPES = ("moment", "subject")           # options = school lists of Paramètres (app/lists.py)
CHART_TYPES = ("scale", "yesno", "choice", "checks", "moment", "subject")   # text/date/time: no chart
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
        out.append({
            "id": q["id"],
            "type": q["type"],
            "required": q["required"],
            "label": q["label"][lang],
            "min": q.get("min"),
            "max": q.get("max"),
            "min_label": q["min_label"][lang] if q.get("min_label") else None,
            "max_label": q["max_label"][lang] if q.get("max_label") else None,
            "options": [{"id": o["id"], "label": o["label"][lang]} for o in q.get("options", [])],
            "max_length": q.get("max_length"),
            "max_days_back": q.get("max_days_back"),
        })
    return out


def vilnius_today() -> date:
    return datetime.now(ZoneInfo("Europe/Vilnius")).date()


def validate_answers(questions: list[dict], form: Mapping[str, list[str]], today: date | None = None
                     ) -> tuple[dict, dict]:
    """Validate submitted form values.

    ``form`` maps field name -> list of submitted values (multi-dict). Returns
    ``(answers, errors)``; ``errors`` maps question id -> error key
    ('required', 'invalid', 'too_long', 'out_of_range', 'future', 'too_old'). Unknown keys are reported
    under the key of the unknown field itself. ``today`` (Vilnius date) bounds "date" questions.

    Stored values: scale int, yesno bool, choice option id, checks [option ids in option order], text str,
    date "YYYY-MM-DD", time "HH:MM", moment/subject list item id (int).
    """
    today = today or vilnius_today()
    answers: dict[str, Any] = {}
    errors: dict[str, str] = {}
    known = {q["id"] for q in questions}
    for key in form:
        if key not in known:
            errors[key] = "invalid"
    for q in questions:
        qid = q["id"]
        t = q["type"]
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
        return f"{t('weekday.' + str(d.weekday()))} {d.strftime('%d.%m.%Y')}"
    if isinstance(value, bool):
        return t("answer.yes") if value else t("answer.no")
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return "" if value is None else str(value)


def answers_display(questions: list[dict], answers: dict, lang: str, t) -> list[tuple[str, str]]:
    """(label, value_text) pairs: current questions in order, then unknown ids (raw id as label)."""
    answers = answers or {}
    out = []
    by_id = {q["id"]: q for q in questions}
    for q in questions:
        if q["id"] in answers and answers[q["id"]] not in (None, "", []):
            out.append((q["label"][lang], display_value(q, answers[q["id"]], lang, t)))
    for k in sorted(set(answers) - set(by_id)):
        if answers[k] not in (None, "", []):
            out.append((k, display_value(None, answers[k], lang, t)))
    return out
