"""Round-8 admin view models for the project library and questionnaire tree.

The mutation rules live in :mod:`app.hierarchy`.  This module deliberately
contains only presentation-oriented queries and small form adapters used by
``routes_admin5``.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import hierarchy as H, qstore
from .db import (Question, QuestionCategory, QuestionGroup, Stage,
                 StageCategory, StageGroup)
from .questions import CHANGE_VALUES


def tr(labels: dict | None, lang: str) -> str:
    labels = labels or {}
    return str(labels.get(lang) or labels.get("fr") or "")


def library_rows(db: Session, project_id: int, lang: str) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Ordered category/group rows with cross-questionnaire usage counts."""
    question_counts = dict(db.execute(select(
        Question.category_id, func.count(Question.id)
    ).join(Stage, Question.stage_id == Stage.id).where(
        Stage.campaign_id == project_id, Question.category_id.is_not(None)
    ).group_by(Question.category_id)).all())
    group_counts = dict(db.execute(select(
        Question.group_id, func.count(Question.id)
    ).join(Stage, Question.stage_id == Stage.id).where(
        Stage.campaign_id == project_id, Question.group_id.is_not(None)
    ).group_by(Question.group_id)).all())
    category_stage_counts = dict(db.execute(select(
        Question.category_id, func.count(func.distinct(Question.stage_id))
    ).join(Stage, Question.stage_id == Stage.id).where(
        Stage.campaign_id == project_id, Question.category_id.is_not(None)
    ).group_by(Question.category_id)).all())
    group_stage_counts = dict(db.execute(select(
        Question.group_id, func.count(func.distinct(Question.stage_id))
    ).join(Stage, Question.stage_id == Stage.id).where(
        Stage.campaign_id == project_id, Question.group_id.is_not(None)
    ).group_by(Question.group_id)).all())
    rows: list[dict[str, Any]] = []
    tree = H.library_tree(db, project_id)
    for ci, node in enumerate(tree):
        category = node["category"]
        rows.append({
            "kind": "category", "item": category, "id": category.id,
            "code": category.code or "", "label": tr(category.labels, lang),
            "direction": category.direction, "position": ci + 1,
            "questions": question_counts.get(category.id, 0),
            "questionnaires": category_stage_counts.get(category.id, 0),
            "has_children": bool(node["groups"]),
            "can_up": ci > 0, "can_down": ci + 1 < len(tree),
        })
        for gi, group in enumerate(node["groups"]):
            rows.append({
                "kind": "group", "item": group, "id": group.id,
                "category": category, "code": group.code or "",
                "label": tr(group.labels, lang), "direction": group.direction,
                "position": gi + 1, "questions": group_counts.get(group.id, 0),
                "questionnaires": group_stage_counts.get(group.id, 0),
                "has_children": False,
                "can_up": gi > 0, "can_down": gi + 1 < len(node["groups"]),
            })
    return rows, {"categories": len(tree), "groups": sum(len(n["groups"]) for n in tree)}


def library_item(db: Session, project_id: int, kind: str, item_id: int):
    model = QuestionCategory if kind == "category" else QuestionGroup if kind == "group" else None
    item = db.get(model, item_id) if model is not None else None
    if item is None:
        return None
    if kind == "category":
        return item if item.project_id == project_id else None
    parent = db.get(QuestionCategory, item.category_id)
    return item if parent is not None and parent.project_id == project_id else None


def library_values(item, kind: str, lang: str) -> dict[str, Any]:
    return {
        "label": tr(item.labels, lang) if item is not None else "",
        "code": item.code or "" if item is not None else "",
        "direction": item.direction if item is not None else "better",
        "category_id": str(item.category_id) if item is not None and kind == "group" else "",
    }


def library_labels(item, lang: str, posted: str) -> dict[str, str]:
    """Update one language while retaining every other stored translation.

    A new item uses the authored value as the initial fallback in all three
    languages; subsequent visits in FR/LT/EN can refine each translation.
    """
    labels = dict(item.labels or {}) if item is not None else {}
    if not labels:
        labels = {code: posted for code in H.LANGS}
    labels[lang] = posted
    fallback = labels.get("fr") or posted
    return {code: str(labels.get(code) or fallback).strip() for code in H.LANGS}


def item_usage(db: Session, kind: str, item_id: int) -> dict[str, int | bool]:
    where = Question.category_id == item_id if kind == "category" else Question.group_id == item_id
    questions = db.scalar(select(func.count(Question.id)).where(where)) or 0
    questionnaires = db.scalar(select(func.count(func.distinct(Question.stage_id))).where(where)) or 0
    groups = (db.scalar(select(func.count(QuestionGroup.id)).where(
        QuestionGroup.category_id == item_id)) or 0) if kind == "category" else 0
    return {"questions": questions, "questionnaires": questionnaires, "groups": groups,
            "blocked": bool(questions or groups)}


def placement_options(db: Session, stage: Stage, lang: str) -> list[dict[str, Any]]:
    out = [{"value": "questionnaire", "kind": "questionnaire", "label": ""}]
    categories = list(db.execute(select(StageCategory, QuestionCategory).join(
        QuestionCategory, StageCategory.category_id == QuestionCategory.id).where(
        StageCategory.stage_id == stage.id).order_by(
        StageCategory.position, QuestionCategory.id)).all())
    groups = list(db.execute(select(StageGroup, QuestionGroup).join(
        QuestionGroup, StageGroup.group_id == QuestionGroup.id).where(
        StageGroup.stage_id == stage.id).order_by(
        StageGroup.position, QuestionGroup.id)).all())
    by_category: dict[int, list[QuestionGroup]] = {}
    for _selection, group in groups:
        by_category.setdefault(group.category_id, []).append(group)
    for _selection, category in categories:
        label = " · ".join(part for part in (category.code, tr(category.labels, lang)) if part)
        out.append({"value": f"category:{category.id}", "kind": "category", "label": label,
                    "category_id": category.id})
        for group in by_category.get(category.id, []):
            glabel = " · ".join(part for part in (group.code, tr(group.labels, lang)) if part)
            out.append({"value": f"group:{group.id}", "kind": "group", "label": glabel,
                        "category_id": category.id, "group_id": group.id})
    return out


def placement_value(question: Question | None) -> str:
    if question is None or question.category_id is None:
        return "questionnaire"
    if question.group_id is not None:
        return f"group:{question.group_id}"
    return f"category:{question.category_id}"


def parse_placement(raw: str) -> tuple[int | None, int | None]:
    raw = (raw or "questionnaire").strip()
    if raw == "questionnaire":
        return None, None
    kind, sep, value = raw.partition(":")
    if not sep or not value.isdigit() or int(value) <= 0:
        raise H.HierarchyError("invalid_placement")
    if kind == "category":
        return int(value), None
    if kind == "group":
        return None, int(value)
    raise H.HierarchyError("invalid_placement")


def selection_tree(db: Session, stage: Stage, lang: str) -> list[dict[str, Any]]:
    selected_categories = set(db.scalars(select(StageCategory.category_id).where(
        StageCategory.stage_id == stage.id)).all())
    selected_groups = set(db.scalars(select(StageGroup.group_id).where(
        StageGroup.stage_id == stage.id)).all())
    return [{
        "category": node["category"], "label": tr(node["category"].labels, lang),
        "selected": node["category"].id in selected_categories,
        "groups": [{"group": group, "label": tr(group.labels, lang),
                    "selected": group.id in selected_groups} for group in node["groups"]],
    } for node in H.library_tree(db, stage.campaign_id)]


def preserve_other_question_languages(form: dict, lang: str) -> None:
    """Make the one-language UI compatible with the established form parser."""
    for prefix in ("label", "min_label", "max_label", "unit_label", "yes_label", "no_label"):
        current = (form.get(f"{prefix}_{lang}") or [""])[0]
        if prefix in ("label", "unit_label") and current and not (form.get(f"{prefix}_fr") or [""])[0]:
            form[f"{prefix}_fr"] = [current]
    if lang != "fr":
        for field in list(form):
            if field.startswith("scale_label_") and field.endswith(f"_{lang}"):
                french = field[:-len(lang)] + "fr"
                current = (form.get(field) or [""])[0]
                if current and not (form.get(french) or [""])[0]:
                    form[french] = [current]
    option_current = form.get(f"opt_label_{lang}") or []
    option_fr = form.get("opt_label_fr") or []
    if lang != "fr" and option_current:
        form["opt_label_fr"] = [
            option_fr[i] if i < len(option_fr) and str(option_fr[i]).strip() else value
            for i, value in enumerate(option_current)
        ]
    if "change_labels_shown" in form:
        for value in CHANGE_VALUES:
            field = qstore.change_label_field(value, lang)
            current = (form.get(field) or [""])[0]
            fr_field = qstore.change_label_field(value, "fr")
            if current and not (form.get(fr_field) or [""])[0]:
                form[fr_field] = [current]
