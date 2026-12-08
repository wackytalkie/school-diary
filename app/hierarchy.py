"""Round-8 project-library and questionnaire-hierarchy services.

Every mutating function flushes but does not commit; routes can compose a
library edit, selection change, and question move in one transaction.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .qorder import question_sort_key
from .db import (Campaign, Question, QuestionCategory, QuestionGroup, Stage,
                 StageCategory, StageGroup, utcnow)

LANGS = ("fr", "lt", "en")
DIRECTIONS = ("better", "worse")


class HierarchyError(ValueError):
    """Stable service error; ``code`` is suitable for a translated UI key."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _labels(value: dict | None) -> dict[str, str]:
    if not isinstance(value, dict):
        raise HierarchyError("labels_required")
    out = {lang: str(value.get(lang) or "").strip() for lang in LANGS}
    if not all(out.values()):
        raise HierarchyError("labels_required")
    if any(len(label) > 500 for label in out.values()):
        raise HierarchyError("label_too_long")
    return out


def _description(value: dict | None) -> dict[str, str] | None:
    if not value:
        return None
    out = {lang: str(value.get(lang) or "").strip() for lang in LANGS}
    if any(len(text) > 2000 for text in out.values()):
        raise HierarchyError("description_too_long")
    return out if any(out.values()) else None


def _code(value: str | None) -> str | None:
    value = str(value or "").strip()
    if not value:
        return None
    if len(value) > 40:
        raise HierarchyError("code_too_long")
    return value


def _direction(value: str) -> str:
    if value not in DIRECTIONS:
        raise HierarchyError("invalid_direction")
    return value


def _stage(db: Session, value: Stage | int) -> Stage:
    row = value if isinstance(value, Stage) else db.get(Stage, value)
    if row is None:
        raise HierarchyError("stage_not_found")
    return row


def _category(db: Session, value: QuestionCategory | int) -> QuestionCategory:
    row = value if isinstance(value, QuestionCategory) else db.get(QuestionCategory, value)
    if row is None:
        raise HierarchyError("category_not_found")
    return row


def _group(db: Session, value: QuestionGroup | int) -> QuestionGroup:
    row = value if isinstance(value, QuestionGroup) else db.get(QuestionGroup, value)
    if row is None:
        raise HierarchyError("group_not_found")
    return row


def _question(db: Session, value: Question | int) -> Question:
    row = value if isinstance(value, Question) else db.get(Question, value)
    if row is None or row.stage_id is None:
        raise HierarchyError("question_not_found")
    return row


def _next_position(db: Session, model, *where) -> int:
    return (db.scalar(select(func.max(model.position)).where(*where)) or -1) + 1


def create_category(db: Session, project_id: int, *, labels: dict, code: str | None = None,
                    direction: str = "better", position: int | None = None,
                    description: dict | None = None) -> QuestionCategory:
    if db.get(Campaign, project_id) is None:
        raise HierarchyError("project_not_found")
    code = _code(code)
    if code is not None and db.scalar(select(QuestionCategory.id).where(
            QuestionCategory.project_id == project_id, QuestionCategory.code == code)):
        raise HierarchyError("duplicate_code")
    row = QuestionCategory(project_id=project_id, code=code, labels=_labels(labels),
                           description=_description(description),
                           direction=_direction(direction),
                           position=_next_position(db, QuestionCategory,
                                                   QuestionCategory.project_id == project_id)
                           if position is None else int(position), created_at=utcnow())
    db.add(row)
    db.flush()
    return row


def update_category(db: Session, category: QuestionCategory | int, *, labels: dict,
                    code: str | None = None, direction: str = "better",
                    description: dict | None = None) -> QuestionCategory:
    row = _category(db, category)
    code = _code(code)
    duplicate = db.scalar(select(QuestionCategory.id).where(
        QuestionCategory.project_id == row.project_id, QuestionCategory.code == code,
        QuestionCategory.id != row.id)) if code is not None else None
    if duplicate:
        raise HierarchyError("duplicate_code")
    row.labels, row.code, row.direction = _labels(labels), code, _direction(direction)
    if description is not None:
        row.description = _description(description)
    db.flush()
    return row


def delete_category(db: Session, category: QuestionCategory | int) -> None:
    row = _category(db, category)
    if db.scalar(select(QuestionGroup.id).where(QuestionGroup.category_id == row.id).limit(1)) or \
            db.scalar(select(Question.id).where(Question.category_id == row.id).limit(1)):
        raise HierarchyError("category_not_empty")
    db.delete(row)
    db.flush()


def create_group(db: Session, category: QuestionCategory | int, *, labels: dict,
                 code: str | None = None, direction: str | None = None,
                 position: int | None = None, description: dict | None = None) -> QuestionGroup:
    parent = _category(db, category)
    code = _code(code)
    if code is not None and db.scalar(select(QuestionGroup.id).where(
            QuestionGroup.category_id == parent.id, QuestionGroup.code == code)):
        raise HierarchyError("duplicate_code")
    row = QuestionGroup(category_id=parent.id, code=code, labels=_labels(labels),
                        description=_description(description),
                        direction=_direction(direction or parent.direction),
                        position=_next_position(db, QuestionGroup,
                                                QuestionGroup.category_id == parent.id)
                        if position is None else int(position), created_at=utcnow())
    db.add(row)
    db.flush()
    return row


def update_group(db: Session, group: QuestionGroup | int, *, labels: dict, code: str | None = None,
                 direction: str = "better", category_id: int | None = None,
                 description: dict | None = None) -> QuestionGroup:
    row = _group(db, group)
    old_category_id = row.category_id
    parent = _category(db, category_id if category_id is not None else row.category_id)
    code = _code(code)
    if code is not None and db.scalar(select(QuestionGroup.id).where(
            QuestionGroup.category_id == parent.id, QuestionGroup.code == code,
            QuestionGroup.id != row.id)):
        raise HierarchyError("duplicate_code")
    if parent.id != old_category_id:
        # Preserve every existing questionnaire selection and the explicit
        # category ancestor stored on placed questions.
        stage_ids = db.scalars(select(StageGroup.stage_id).where(StageGroup.group_id == row.id)).all()
        for stage_id in stage_ids:
            select_category(db, stage_id, parent.id)
        for q in db.scalars(select(Question).where(Question.group_id == row.id)).all():
            q.category_id = parent.id
        row.position = _next_position(db, QuestionGroup, QuestionGroup.category_id == parent.id)
    row.category_id, row.labels, row.code = parent.id, _labels(labels), code
    row.direction = _direction(direction)
    if description is not None:
        row.description = _description(description)
    db.flush()
    return row


def delete_group(db: Session, group: QuestionGroup | int) -> None:
    row = _group(db, group)
    if db.scalar(select(Question.id).where(Question.group_id == row.id).limit(1)):
        raise HierarchyError("group_not_empty")
    db.delete(row)
    db.flush()


def select_category(db: Session, stage: Stage | int, category: QuestionCategory | int) -> StageCategory:
    st, cat = _stage(db, stage), _category(db, category)
    if cat.project_id != st.campaign_id:
        raise HierarchyError("different_project")
    row = db.get(StageCategory, (st.id, cat.id))
    if row is None:
        row = StageCategory(stage_id=st.id, category_id=cat.id,
                            position=_next_position(db, StageCategory, StageCategory.stage_id == st.id))
        db.add(row)
        db.flush()
    return row


def select_group(db: Session, stage: Stage | int, group: QuestionGroup | int) -> StageGroup:
    st, grp = _stage(db, stage), _group(db, group)
    cat = _category(db, grp.category_id)
    if cat.project_id != st.campaign_id:
        raise HierarchyError("different_project")
    select_category(db, st, cat)
    row = db.get(StageGroup, (st.id, grp.id))
    if row is None:
        local_max = db.scalar(select(func.max(StageGroup.position)).join(
            QuestionGroup, StageGroup.group_id == QuestionGroup.id).where(
            StageGroup.stage_id == st.id, QuestionGroup.category_id == grp.category_id))
        row = StageGroup(stage_id=st.id, group_id=grp.id,
                         position=(local_max if local_max is not None else -1) + 1)
        db.add(row)
        db.flush()
    return row


def deselect_group(db: Session, stage: Stage | int, group: QuestionGroup | int) -> bool:
    st, grp = _stage(db, stage), _group(db, group)
    row = db.get(StageGroup, (st.id, grp.id))
    if row is None:
        return False
    if db.scalar(select(Question.id).where(Question.stage_id == st.id,
                                             Question.group_id == grp.id).limit(1)):
        raise HierarchyError("selection_not_empty")
    db.delete(row)
    db.flush()
    return True


def deselect_category(db: Session, stage: Stage | int, category: QuestionCategory | int) -> bool:
    st, cat = _stage(db, stage), _category(db, category)
    row = db.get(StageCategory, (st.id, cat.id))
    if row is None:
        return False
    if db.scalar(select(Question.id).where(Question.stage_id == st.id,
                                             Question.category_id == cat.id).limit(1)):
        raise HierarchyError("selection_not_empty")
    group_ids = db.scalars(select(QuestionGroup.id).where(QuestionGroup.category_id == cat.id)).all()
    if group_ids:
        for selected in db.scalars(select(StageGroup).where(
                StageGroup.stage_id == st.id, StageGroup.group_id.in_(group_ids))).all():
            db.delete(selected)
    db.delete(row)
    db.flush()
    return True


def set_display(db: Session, stage: Stage | int, *, show_categories: bool,
                show_groups: bool) -> Stage:
    st = _stage(db, stage)
    st.show_categories, st.show_groups = bool(show_categories), bool(show_groups)
    db.flush()
    return st


def _placement(q: Question) -> tuple[int | None, int | None]:
    return q.category_id, q.group_id


def _siblings(db: Session, q: Question) -> list[Question]:
    category_id, group_id = _placement(q)
    return list(db.scalars(select(Question).where(
        Question.stage_id == q.stage_id,
        Question.category_id.is_(None) if category_id is None else Question.category_id == category_id,
        Question.group_id.is_(None) if group_id is None else Question.group_id == group_id,
    ).order_by(Question.position, Question.id)).all())


def move_question(db: Session, question: Question | int, *, category_id: int | None = None,
                  group_id: int | None = None) -> Question:
    q, st = _question(db, question), None
    st = _stage(db, q.stage_id)
    if group_id is not None:
        grp = _group(db, group_id)
        if category_id is not None and category_id != grp.category_id:
            raise HierarchyError("group_category_mismatch")
        category_id = grp.category_id
        select_group(db, st, grp)
    elif category_id is not None:
        select_category(db, st, category_id)
    old = _siblings(db, q)
    for pos, item in enumerate(x for x in old if x.id != q.id):
        item.position = pos
    q.category_id, q.group_id = category_id, group_id
    q.position = sum(item.id != q.id for item in _siblings(db, q))
    db.flush()
    return q


def _move_rows(db: Session, rows: list[Any], row_id: Any, direction: str) -> bool:
    for pos, row in enumerate(rows):
        row.position = pos
    index = next((i for i, row in enumerate(rows) if row_id(row)), -1)
    other = index - 1 if direction == "up" else index + 1 if direction == "down" else -1
    if index < 0 or not 0 <= other < len(rows):
        return False
    rows[index].position, rows[other].position = rows[other].position, rows[index].position
    db.flush()
    return True


def move_category(db: Session, category: QuestionCategory | int, direction: str) -> bool:
    cat = _category(db, category)
    rows = list(db.scalars(select(QuestionCategory).where(
        QuestionCategory.project_id == cat.project_id).order_by(
        QuestionCategory.position, QuestionCategory.id)).all())
    return _move_rows(db, rows, lambda row: row.id == cat.id, direction)


def move_group(db: Session, group: QuestionGroup | int, direction: str) -> bool:
    grp = _group(db, group)
    rows = list(db.scalars(select(QuestionGroup).where(
        QuestionGroup.category_id == grp.category_id).order_by(
        QuestionGroup.position, QuestionGroup.id)).all())
    return _move_rows(db, rows, lambda row: row.id == grp.id, direction)


def move_stage_category(db: Session, stage_id: int, category_id: int, direction: str) -> bool:
    rows = list(db.scalars(select(StageCategory).where(StageCategory.stage_id == stage_id)
                           .order_by(StageCategory.position, StageCategory.category_id)).all())
    return _move_rows(db, rows, lambda row: row.category_id == category_id, direction)


def move_stage_group(db: Session, stage_id: int, group_id: int, direction: str) -> bool:
    grp = _group(db, group_id)
    sibling_ids = select(QuestionGroup.id).where(QuestionGroup.category_id == grp.category_id)
    rows = list(db.scalars(select(StageGroup).where(
        StageGroup.stage_id == stage_id, StageGroup.group_id.in_(sibling_ids))
        .order_by(StageGroup.position, StageGroup.group_id)).all())
    return _move_rows(db, rows, lambda row: row.group_id == group_id, direction)


def ordered_questions(db: Session, stage_id: int) -> list[Question]:
    """Question order implied by the questionnaire tree, independent of heading display.

    Within one place (plain list, category, group) questions go by their code in natural order, uncoded ones
    after them in the order they were added (app.qorder.question_sort_key — one order for every screen)."""
    st = _stage(db, stage_id)
    return ordered_questions_many(db, [st.id])[st.id]


def ordered_questions_many(db: Session, stage_ids: list[int]) -> dict[int, list[Question]]:
    """:func:`ordered_questions` for several questionnaires with a fixed number of queries."""
    ids = list(dict.fromkeys(stage_ids))
    result: dict[int, list[Question]] = {sid: [] for sid in ids}
    if not ids:
        return result
    questions = list(db.scalars(select(Question).where(Question.stage_id.in_(ids))).all())
    cats = list(db.execute(select(StageCategory, QuestionCategory).join(
        QuestionCategory, StageCategory.category_id == QuestionCategory.id).where(
        StageCategory.stage_id.in_(ids)).order_by(StageCategory.position, QuestionCategory.id)).all())
    groups = list(db.execute(select(StageGroup, QuestionGroup).join(
        QuestionGroup, StageGroup.group_id == QuestionGroup.id).where(
        StageGroup.stage_id.in_(ids)).order_by(StageGroup.position, QuestionGroup.id)).all())
    by_place: dict[tuple[int, int | None, int | None], list[Question]] = {}
    for q in questions:
        by_place.setdefault((q.stage_id, q.category_id, q.group_id), []).append(q)
    for rows in by_place.values():
        rows.sort(key=question_sort_key)
    groups_by_cat: dict[tuple[int, int], list[QuestionGroup]] = {}
    for selection, group in groups:
        groups_by_cat.setdefault((selection.stage_id, group.category_id), []).append(group)
    cats_by_stage: dict[int, list[QuestionCategory]] = {}
    for selection, category in cats:
        cats_by_stage.setdefault(selection.stage_id, []).append(category)
    for sid in ids:
        out = list(by_place.get((sid, None, None), []))
        for category in cats_by_stage.get(sid, []):
            out.extend(by_place.get((sid, category.id, None), []))
            for group in groups_by_cat.get((sid, category.id), []):
                out.extend(by_place.get((sid, category.id, group.id), []))
        # Tolerate legacy/manual rows that violate selection invariants without
        # losing questions from rendering.
        seen = {q.id for q in out}
        out.extend(sorted((q for q in questions if q.stage_id == sid and q.id not in seen),
                          key=question_sort_key))
        result[sid] = out
    return result


def questionnaire_tree(db: Session, stage_id: int, *, show_categories: bool | None = None,
                       show_groups: bool | None = None, include_hidden: bool = True) -> dict[str, Any]:
    """Flattened rendering model for all four display-switch combinations.

    ``items`` contains ``category`` / ``group`` heading records only when the
    corresponding switch is enabled and always one ``question`` record per
    included question.  The structural ids remain on question records even in
    flat mode, so export and analytics never depend on heading visibility.
    """
    st = _stage(db, stage_id)
    show_categories = st.show_categories if show_categories is None else bool(show_categories)
    show_groups = st.show_groups if show_groups is None else bool(show_groups)
    cats = {c.id: c for c in db.scalars(select(QuestionCategory)).all()}
    groups = {g.id: g for g in db.scalars(select(QuestionGroup)).all()}
    items: list[dict[str, Any]] = []
    last_category = last_group = object()
    for q in ordered_questions(db, st.id):
        if not include_hidden and q.hidden:
            continue
        if show_categories and q.category_id is not None and q.category_id != last_category:
            cat = cats.get(q.category_id)
            if cat is not None:
                items.append({"kind": "category", "category": cat, "category_id": cat.id})
        if show_groups and q.group_id is not None and q.group_id != last_group:
            grp = groups.get(q.group_id)
            if grp is not None:
                items.append({"kind": "group", "group": grp, "group_id": grp.id,
                              "category_id": grp.category_id})
        items.append({"kind": "question", "question": q, "question_id": q.id,
                      "category_id": q.category_id, "group_id": q.group_id})
        last_category, last_group = q.category_id, q.group_id
    return {"stage_id": st.id, "show_categories": show_categories,
            "show_groups": show_groups, "items": items}


def library_tree(db: Session, project_id: int) -> list[dict[str, Any]]:
    categories = list(db.scalars(select(QuestionCategory).where(
        QuestionCategory.project_id == project_id).order_by(
        QuestionCategory.position, QuestionCategory.id)).all())
    groups = list(db.scalars(select(QuestionGroup).where(QuestionGroup.category_id.in_(
        [c.id for c in categories] or [-1])).order_by(
        QuestionGroup.position, QuestionGroup.id)).all())
    by_cat: dict[int, list[QuestionGroup]] = {}
    for group in groups:
        by_cat.setdefault(group.category_id, []).append(group)
    return [{"category": category, "groups": by_cat.get(category.id, [])}
            for category in categories]


def clone_project_library(db: Session, source_project_id: int, target_project_id: int
                          ) -> tuple[dict[int, int], dict[int, int]]:
    """Duplicate a project library and return old→new category/group id maps."""
    category_map: dict[int, int] = {}
    group_map: dict[int, int] = {}
    for node in library_tree(db, source_project_id):
        old_cat = node["category"]
        new_cat = create_category(db, target_project_id, labels=deepcopy(old_cat.labels),
                                  code=old_cat.code, direction=old_cat.direction,
                                  position=old_cat.position,
                                  description=deepcopy(old_cat.description))
        category_map[old_cat.id] = new_cat.id
        for old_group in node["groups"]:
            new_group = create_group(db, new_cat, labels=deepcopy(old_group.labels),
                                     code=old_group.code, direction=old_group.direction,
                                     position=old_group.position,
                                     description=deepcopy(old_group.description))
            group_map[old_group.id] = new_group.id
    return category_map, group_map
