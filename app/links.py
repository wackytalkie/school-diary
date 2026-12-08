"""Round 10: link groups — the single "same question in another questionnaire" model.

``Question.link_key`` is the only link identity: questions sharing a non-empty
``link_key`` are one question for Trends (one line per role).  The legacy
``indicator_id`` series are folded into link groups by ``migrate10`` and are
never written by application code any more.

The question editor's "Link similar question" uses :func:`move_to_group` (Round 10 fixes, owner): a picked
question that is already linked leaves its own group and joins the edited question's group alone — groups are
never merged there. :func:`link` (merge) stays for Reuse copies joining their original's group and migrations.

Invariants kept by :func:`link` and :func:`move_to_group`:
- every member has a chartable type and all members are compatible
  (same type; same scale range / unit / options where relevant);
- no two members belong to the same questionnaire (stage);
- every member belongs to the same project (links never cross projects).
"""
from __future__ import annotations

from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Question
from .questions import CHART_TYPES, LANGS

# Error codes (stable, used by the editor / picker for messages and hints).
OTHER_TYPE = "other_type"
OTHER_SCALE = "other_scale"
OTHER_UNIT = "other_unit"
OTHER_OPTIONS = "other_options"
SAME_QUESTIONNAIRE = "same_questionnaire"
NOT_CHARTABLE = "not_chartable"
OTHER_PROJECT = "other_project"   # Owner 2026-12-06: links exist only within one project
AUTO_PREFIX = "lg_"
OPTION_TYPES_COMPARED = ("choice", "checks")


class LinkError(ValueError):
    """Linking refused. ``code`` is one of the module codes, ``params`` names the questions involved."""

    def __init__(self, code: str, params: dict[str, Any] | None = None):
        super().__init__(code)
        self.code = code
        self.params = dict(params or {})


def group_key(q: Question | dict[str, Any] | None) -> str | None:
    """The question's link group key, or None when it is not linked."""
    if q is None:
        return None
    raw = q.get("link_key") if isinstance(q, dict) else q.link_key
    raw = (raw or "").strip() if isinstance(raw, str) else raw
    return raw or None


def members(db: Session, q: Question) -> list[Question]:
    """Every question of ``q``'s link group (``[q]`` when unlinked), ordered by id.

    Visibility is not filtered here: callers hide questions the user cannot see."""
    key = group_key(q)
    if key is None:
        return [q]
    rows = list(db.scalars(select(Question).where(Question.link_key == key).order_by(Question.id)).all())
    if q.id is None or all(row.id != q.id for row in rows):
        rows.append(q)  # unsaved probe or not flushed yet
    return rows


def _option_signature(options) -> tuple:
    return tuple((o.get("id"), tuple((lang, (o.get("label") or {}).get(lang, "")) for lang in LANGS))
                 for o in (options or []))


def project_id(q: Question, db: Session | None = None) -> int | None:
    """The project of ``q`` (via its questionnaire); None for a question outside any questionnaire."""
    stage = getattr(q, "stage", None)
    if stage is not None:
        return stage.campaign_id
    if q.stage_id is None:
        return None
    from sqlalchemy.orm import object_session
    from .db import Stage
    session = db or object_session(q)
    row = session.get(Stage, q.stage_id) if session is not None else None
    return row.campaign_id if row is not None else None


def compatibility(q: Question, other: Question) -> tuple[str, dict[str, Any]] | None:
    """None when ``q`` and ``other`` may share a link group, else ``(code, params)``.

    Codes: other_project (different projects), other_type, other_scale, other_unit, other_options
    (and not_chartable when ``q`` itself has no chart). Stage conflicts are checked by :func:`link`,
    which sees groups."""
    params: dict[str, Any] = {"question_id": q.id, "other_id": other.id,
                              "type": q.type, "other_type": other.type}
    if q.type not in CHART_TYPES or q.type == "matrix":
        return NOT_CHARTABLE, params
    mine, theirs = project_id(q), project_id(other)
    if mine is not None and theirs is not None and mine != theirs:
        return OTHER_PROJECT, {**params, "project_id": mine, "other_project_id": theirs}
    if other.type != q.type:
        return OTHER_TYPE, params
    if q.type == "scale" and (q.min, q.max) != (other.min, other.max):
        return OTHER_SCALE, {**params, "min": q.min, "max": q.max,
                             "other_min": other.min, "other_max": other.max}
    if q.type == "number" and (q.unit_key or None) != (other.unit_key or None):
        return OTHER_UNIT, {**params, "unit": q.unit_key, "other_unit": other.unit_key}
    if q.type in OPTION_TYPES_COMPARED and _option_signature(q.options) != _option_signature(other.options):
        return OTHER_OPTIONS, params
    return None


def _taken_key(db: Session, value: str) -> bool:
    return (db.scalar(select(Question.id).where(Question.link_key == value).limit(1)) is not None or
            db.scalar(select(Question.id).where(Question.key == value).limit(1)) is not None)


def new_key(db: Session, seed_id: int) -> str:
    """A fresh automatic group key ``lg_<id>`` that clashes with no group and no question key."""
    base = f"{AUTO_PREFIX}{seed_id}"
    value, n = base, 1
    while _taken_key(db, value):
        n += 1
        value = f"{base}_{n}"
    return value


def check_union(q: Question, union: Iterable[Question]) -> None:
    """Raise LinkError when ``union`` (which contains ``q``) can't be one link group."""
    seen_stage: dict[int, Question] = {}
    rows = list(union)
    for other in rows:
        if other is q or (q.id is not None and other.id == q.id):
            continue
        problem = compatibility(q, other)
        if problem:
            raise LinkError(*problem)
    for row in sorted(rows, key=lambda r: (r is not q, r.id or 0)):
        if row.stage_id is None:
            continue
        first = seen_stage.get(row.stage_id)
        if first is not None and first is not row and not (first.id is not None and first.id == row.id):
            raise LinkError(SAME_QUESTIONNAIRE, {"question_id": first.id, "other_id": row.id,
                                                 "stage_id": row.stage_id})
        seen_stage[row.stage_id] = row


def link(db: Session, q: Question, others: Iterable[Question]) -> str:
    """Merge ``q``'s group with the groups of ``others``. Returns the group key.

    Raises LinkError(code, params) and changes nothing when the merged group would be
    incompatible or hold two questions of one questionnaire. Caller commits."""
    others = [o for o in others if o is not None and o is not q and (q.id is None or o.id != q.id)]
    if not others:
        return group_key(q) or ""
    union: dict[int, Question] = {}
    extra: list[Question] = []
    for row in [q, *others]:
        for member in members(db, row):
            if member.id is None:
                if all(member is not x for x in extra):
                    extra.append(member)
            else:
                union.setdefault(member.id, member)
    everything = list(union.values()) + extra
    check_union(q, everything)
    key = group_key(q) or next((group_key(o) for o in others if group_key(o)), None)
    if key is None:
        ids = [row.id for row in everything if row.id is not None]
        key = new_key(db, min(ids) if ids else 0)
    for row in everything:
        row.link_key = key
    db.flush()
    return key


def unlink(db: Session, q: Question) -> None:
    """Remove ``q`` from its group; a group left with one question dissolves. Caller commits."""
    key = group_key(q)
    if key is None:
        return
    q.link_key = None
    db.flush()
    rest = list(db.scalars(select(Question).where(Question.link_key == key)).all())
    if len(rest) <= 1:
        for row in rest:
            row.link_key = None
        db.flush()


def move_to_group(db: Session, q: Question, targets: Iterable[Question]) -> str:
    """Link ``targets`` to ``q``: each target leaves its own link group and joins ``q``'s group.

    Unlike :func:`link`, groups are never merged: a target's old neighbours stay linked to each other (an old
    group left with one question dissolves). Returns the group key. Raises LinkError(code, params) and changes
    nothing when ``q``'s group plus the targets would be incompatible, hold two questions of one questionnaire
    or cross projects. Caller commits."""
    current = members(db, q)
    current_ids = {row.id for row in current if row.id is not None}
    moving: list[Question] = []
    for row in targets:
        if row is None or row is q or (row.id is not None and (row.id == q.id or row.id in current_ids)):
            continue
        if all(row is not other and (row.id is None or row.id != other.id) for other in moving):
            moving.append(row)
    if not moving:
        return group_key(q) or ""
    check_union(q, current + moving)
    key = group_key(q)
    if key is None:
        ids = [row.id for row in [q, *moving] if row.id is not None]
        key = new_key(db, min(ids) if ids else 0)
        q.link_key = key
    for row in moving:
        if group_key(row) is not None:
            unlink(db, row)
        row.link_key = key
    db.flush()
    return key
