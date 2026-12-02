"""School lists of Paramètres (R5.2, screen 62): Matières (kind "subject") and Moments de la journée
(kind "moment"). Items: labels {fr, lt, en} (LT/EN fall back to FR), position, hidden. Never deleted:
renaming changes every past display, used items can only be hidden (assumption 26).

Answers of "subject" / "moment" questions and ``entries.subject_id`` / ``account_prefs.default_subject_id``
store the item id (int).
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import Entry, ListItem, Question

SUBJECT, MOMENT = "subject", "moment"
KINDS = (SUBJECT, MOMENT)
LABEL_MAX = 120
LANGS = ("fr", "lt", "en")

# Pre-filled lists (PLAN.md "Additions"; LT/EN as on mockup 62).
SEED: dict[str, list[tuple[str, str, str]]] = {
    SUBJECT: [
        ("Mathématiques", "Matematika", "Mathematics"),
        ("Français", "Prancūzų kalba", "French"),
        ("Anglais", "Anglų kalba", "English"),
        ("Lituanien", "Lietuvių kalba", "Lithuanian"),
        ("Histoire-géographie", "Istorija ir geografija", "History & geography"),
        ("SVT", "Biologija", "Life & earth sciences"),
        ("Physique-chimie", "Fizika ir chemija", "Physics & chemistry"),
        ("Technologie", "Technologijos", "Technology"),
        ("EPS", "Kūno kultūra", "PE"),
        ("Arts plastiques", "Dailė", "Visual arts"),
        ("Musique", "Muzika", "Music"),
        ("Langue vivante 2", "Antroji užsienio kalba", "Second foreign language"),
        ("Vie scolaire", "Mokyklos gyvenimas", "School life"),
        ("Autre", "Kita", "Other"),
    ],
    MOMENT: [
        ("Matin", "Rytas", "Morning"),
        ("Midi", "Vidurdienis", "Midday"),
        ("Après-midi", "Popietė", "Afternoon"),
        ("Récréation", "Pertrauka", "Break"),
        ("Cantine", "Valgykla", "Canteen"),
        ("Hors classe", "Už klasės ribų", "Outside class"),
    ],
}


def seed(db: Session) -> None:
    """Fill each empty list once (idempotent). Caller commits."""
    for kind, rows in SEED.items():
        if db.scalar(select(func.count(ListItem.id)).where(ListItem.kind == kind)):
            continue
        for pos, (fr, lt, en) in enumerate(rows, start=1):
            db.add(ListItem(kind=kind, labels={"fr": fr, "lt": lt, "en": en}, position=pos, hidden=False))
    db.flush()


def items(db: Session, kind: str, include_hidden: bool = True) -> list[ListItem]:
    q = select(ListItem).where(ListItem.kind == kind)
    if not include_hidden:
        q = q.where(ListItem.hidden.is_(False))
    return list(db.scalars(q.order_by(ListItem.position, ListItem.id)).all())


def label(item: ListItem | None, lang: str) -> str:
    if item is None:
        return ""
    labels = item.labels or {}
    return (labels.get(lang) or "").strip() or labels.get("fr", "")


def labels_resolved(item: ListItem) -> dict[str, str]:
    return {lang: label(item, lang) for lang in LANGS}


def options(db: Session, kind: str) -> list[dict]:
    """Items in the question-option shape used by questions.py: [{id (str), label {fr,lt,en}, hidden}]."""
    return [{"id": str(i.id), "label": labels_resolved(i), "hidden": bool(i.hidden)} for i in items(db, kind)]


def valid_item(db: Session, kind: str, item_id: Any, allow_hidden: bool = False) -> ListItem | None:
    try:
        iid = int(item_id)
    except (TypeError, ValueError):
        return None
    it = db.get(ListItem, iid) if 0 < iid < 2**63 else None
    if it is None or it.kind != kind or (it.hidden and not allow_hidden):
        return None
    return it


def usage_counts(db: Session, kind: str) -> dict[int, int]:
    """item id -> number of uses (answers of questions of this kind; for subjects also entries.subject_id and
    default subjects in preferences). Shown in the "Réponses" column of screen 62."""
    counts: dict[int, int] = {}
    keys = set(db.scalars(select(Question.key).where(Question.type == kind)).all())
    if keys:
        for answers in db.scalars(select(Entry.answers)).all():
            for k in keys & set(answers or {}):
                v = (answers or {}).get(k)
                try:
                    iid = int(v)
                except (TypeError, ValueError):
                    continue
                counts[iid] = counts.get(iid, 0) + 1
    return counts


def add(db: Session, kind: str, labels: dict[str, str]) -> ListItem:
    pos = (db.scalar(select(func.max(ListItem.position)).where(ListItem.kind == kind)) or 0) + 1
    it = ListItem(kind=kind, labels={lang: (labels.get(lang) or "").strip() for lang in LANGS}, position=pos)
    db.add(it)
    db.flush()
    return it


def validate_labels(labels: dict[str, str]) -> dict[str, str]:
    """Errors (field -> error key) for one row: FR required, each ≤ LABEL_MAX."""
    errors = {}
    if not (labels.get("fr") or "").strip():
        errors["fr"] = "error.required"
    for lang in LANGS:
        if len((labels.get(lang) or "").strip()) > LABEL_MAX:
            errors[lang] = "error.too_long"
    return errors


def save_list(db: Session, kind: str, rows: list[dict], new: dict[str, str] | None) -> dict[str, dict]:
    """Screen 62 "Enregistrer la liste": ``rows`` = [{id, fr, lt, en}] renames of existing items (any order;
    unknown ids → error), ``new`` = labels of the new row (ignored when all empty). Returns errors keyed by
    item id (str) or "new"; nothing is written when there are errors. Caller commits."""
    errors: dict[str, dict] = {}
    existing = {it.id: it for it in items(db, kind)}
    parsed = []
    for row in rows:
        try:
            iid = int(row.get("id"))
        except (TypeError, ValueError):
            iid = None
        if iid not in existing:
            errors[str(row.get("id"))] = {"id": "error.invalid"}
            continue
        labels = {lang: (row.get(lang) or "").strip() for lang in LANGS}
        e = validate_labels(labels)
        if e:
            errors[str(iid)] = e
        parsed.append((existing[iid], labels))
    new_labels = None
    if new and any((new.get(lang) or "").strip() for lang in LANGS):
        new_labels = {lang: (new.get(lang) or "").strip() for lang in LANGS}
        e = validate_labels(new_labels)
        if e:
            errors["new"] = e
    if errors:
        return errors
    for it, labels in parsed:
        it.labels = labels
    if new_labels:
        add(db, kind, new_labels)
    db.flush()
    return {}


def move(db: Session, item: ListItem, direction: str) -> bool:
    rows = items(db, item.kind)
    for i, r in enumerate(rows):
        r.position = i + 1
    idx = next(i for i, r in enumerate(rows) if r.id == item.id)
    other = idx - 1 if direction == "up" else idx + 1 if direction == "down" else None
    if other is None or not 0 <= other < len(rows):
        return False
    rows[idx].position, rows[other].position = rows[other].position, rows[idx].position
    db.flush()
    return True


def set_hidden(db: Session, item: ListItem, hidden: bool) -> None:
    item.hidden = bool(hidden)
    db.flush()
