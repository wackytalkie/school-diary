"""Round 10 — copy selected questions into a questionnaire ("Reuse questions"), undo a copy, and duplicate a
whole questionnaire (also into another project).

Placement rules (picker-notes "Copy placement"):
1. Same project: the same category/group (they are shared project-wide); added to the target questionnaire
   when it does not use them yet.
2. Other project: the category with the same name (current language, trimmed, case-insensitive), else a new
   one — unless the user chose a near match ("Learning" ↔ "Learning and participation"). Groups the same way
   inside the chosen category. Labels, description and direction are copied; the source code is reused only
   when it is free in the target project.
3. Category-level questions stay at category level, plain questions stay plain.
4. Copies go after the existing questions, in source order.
5. Copied: everything that defines the question; not copied: answers and the link key. Links only through
   ``link_to_originals`` (chartable copies join their original's link group).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import hierarchy as H, links, qstore
from .campaigns import question_roles
from .db import (Campaign, Question, QuestionCategory, QuestionGroup, ScheduleVersion, Setting, Stage,
                 StageCategory, StageGroup, StageRespondent, utcnow)
from .questions import CHART_TYPES
from .tree10 import fold, text

BATCH_PREFIX = "reuse10.batch."
BATCH_COUNTER = "reuse10.batch_counter"
EXISTING, ADDED, NEW = "existing", "added", "new"


def _name(labels: dict | None, lang: str) -> str:
    return fold(text(labels, lang).strip())


@dataclass(eq=False)
class Dest:
    """One "Where copies go" row: a category (with its group rows) or the plain list."""
    kind: str                      # "category" | "group" | "plain"
    label: str
    code: str | None
    chip: str | None               # existing | added | new
    count: int = 0
    key: str = ""
    target_id: int | None = None   # existing target category/group id
    source: Any = None             # source category/group (to create from)
    near: list[QuestionCategory] = field(default_factory=list)
    near_choice: str = "create"
    groups: list["Dest"] = field(default_factory=list)


@dataclass
class Plan:
    dests: list[Dest]
    placements: dict[int, tuple[Dest | None, Dest | None]]   # question id -> (category dest, group dest)
    skipped: list[int]


def plan(db: Session, target: Stage, questions: list[Question], lang: str,
         choices: dict[str, str] | None = None) -> Plan:
    """Where each selected question will land (nothing is written)."""
    choices = choices or {}
    project_id = target.campaign_id
    target_cats = list(db.scalars(select(QuestionCategory).where(QuestionCategory.project_id == project_id)
                                  .order_by(QuestionCategory.position, QuestionCategory.id)).all())
    selected_cats = set(db.scalars(select(StageCategory.category_id).where(StageCategory.stage_id == target.id)).all())
    selected_groups = set(db.scalars(select(StageGroup.group_id).where(StageGroup.stage_id == target.id)).all())
    dests: list[Dest] = []
    by_key: dict[str, Dest] = {}
    placements: dict[int, tuple[Dest | None, Dest | None]] = {}
    skipped: list[int] = []
    has_date = bool(db.scalar(select(func.count(Question.id)).where(
        Question.stage_id == target.id, Question.type == "date")))

    def chip_for_cat(cat_id: int) -> str:
        return EXISTING if cat_id in selected_cats else ADDED

    def chip_for_group(group_id: int) -> str:
        return EXISTING if group_id in selected_groups else ADDED

    for q in questions:
        if q.type == "date":
            if has_date:
                skipped.append(q.id)
                continue
            has_date = True
        src_stage = q.stage
        cat = db.get(QuestionCategory, q.category_id) if q.category_id else None
        grp = db.get(QuestionGroup, q.group_id) if q.group_id else None
        if cat is None:
            d = by_key.get("plain")
            if d is None:
                d = by_key["plain"] = Dest("plain", "", None, None, key="plain")
                dests.append(d)
            d.count += 1
            placements[q.id] = (d, None)
            continue
        if src_stage.campaign_id == project_id:
            ckey = f"c{cat.id}"
            cdest = by_key.get(ckey)
            if cdest is None:
                cdest = by_key[ckey] = Dest("category", text(cat.labels, lang), cat.code, chip_for_cat(cat.id),
                                            key=ckey, target_id=cat.id)
                dests.append(cdest)
            gdest = None
            if grp is not None:
                gkey = f"g{grp.id}"
                gdest = by_key.get(gkey)
                if gdest is None:
                    gdest = by_key[gkey] = Dest("group", text(grp.labels, lang), grp.code,
                                                chip_for_group(grp.id), key=gkey, target_id=grp.id)
                    cdest.groups.append(gdest)
        else:
            ckey = f"x{cat.id}"
            cdest = by_key.get(ckey)
            if cdest is None:
                wanted = _name(cat.labels, lang)
                same = next((c for c in target_cats if _name(c.labels, lang) == wanted), None)
                if same is not None and f"c{same.id}" in by_key:
                    cdest = by_key[f"c{same.id}"]          # one row per target category
                elif same is not None:
                    cdest = Dest("category", text(same.labels, lang), same.code, chip_for_cat(same.id),
                                 key=f"c{same.id}", target_id=same.id, source=cat)
                    by_key[cdest.key] = cdest
                else:
                    near = [c for c in target_cats if wanted and _name(c.labels, lang) and
                            (wanted in _name(c.labels, lang) or _name(c.labels, lang) in wanted)]
                    choice = choices.get(f"near_{cat.id}", "create")
                    chosen = next((c for c in near if choice == f"use:{c.id}"), None)
                    if chosen is not None and f"c{chosen.id}" in by_key:
                        cdest = by_key[f"c{chosen.id}"]
                        cdest.near, cdest.near_choice, cdest.source = near, choice, cat
                    elif chosen is not None:
                        cdest = Dest("category", text(chosen.labels, lang), chosen.code, chip_for_cat(chosen.id),
                                     key=f"c{chosen.id}", target_id=chosen.id, source=cat, near=near,
                                     near_choice=choice)
                        by_key[cdest.key] = cdest
                    else:
                        cdest = Dest("category", text(cat.labels, lang), _free_cat_code(target_cats, cat.code),
                                     NEW, key=ckey, source=cat, near=near, near_choice="create")
                if all(d is not cdest for d in dests):
                    dests.append(cdest)
                by_key[ckey] = cdest
            gdest = None
            if grp is not None:
                gkey = f"x{cat.id}g{grp.id}"
                gdest = by_key.get(gkey)
                if gdest is None:
                    existing_group = None
                    if cdest.target_id is not None:
                        wanted = _name(grp.labels, lang)
                        existing_group = next((g for g in db.scalars(select(QuestionGroup).where(
                            QuestionGroup.category_id == cdest.target_id)).all()
                            if _name(g.labels, lang) == wanted), None)
                    if existing_group is not None and f"g{existing_group.id}" in by_key:
                        gdest = by_key[f"g{existing_group.id}"]
                    elif existing_group is not None:
                        gdest = Dest("group", text(existing_group.labels, lang), existing_group.code,
                                     chip_for_group(existing_group.id), key=f"g{existing_group.id}",
                                     target_id=existing_group.id, source=grp)
                        by_key[gdest.key] = gdest
                    else:
                        code = grp.code
                        if code and cdest.target_id is not None and db.scalar(select(QuestionGroup.id).where(
                                QuestionGroup.category_id == cdest.target_id, QuestionGroup.code == code)):
                            code = None
                        gdest = Dest("group", text(grp.labels, lang), code, NEW, key=gkey, source=grp)
                    by_key[gkey] = gdest
                    if all(g is not gdest for g in cdest.groups):
                        cdest.groups.append(gdest)
        cdest.count += 1
        if gdest is not None:
            gdest.count += 1
        placements[q.id] = (cdest, gdest)
    # Existing / added destinations first, then the new ones (sheet 11), each in tree order.
    dests.sort(key=lambda d: (d.kind == "plain", d.chip == NEW))
    return Plan(dests, placements, skipped)


def _free_cat_code(target_cats: list[QuestionCategory], code: str | None) -> str | None:
    if code and any(c.code == code for c in target_cats):
        return None
    return code


def _clone(db: Session, q: Question, target: Stage, key: str, position: int) -> Question:
    """A copy of ``q`` in ``target`` (every field that defines the question; no link key)."""
    copy = Question(key=key, type=q.type, required=q.required, position=position, hidden=q.hidden,
                    labels=dict(q.labels or {}), min=q.min, max=q.max,
                    prompt_hint=dict(q.prompt_hint) if q.prompt_hint else None,
                    min_label=dict(q.min_label) if q.min_label else None,
                    max_label=dict(q.max_label) if q.max_label else None,
                    scale_labels={str(value): dict(labels) for value, labels in (q.scale_labels or {}).items()}
                    if q.scale_labels else None, max_length=q.max_length,
                    options=[dict(o, label=dict(o.get("label") or {})) for o in (q.options or [])]
                    if q.options is not None else None,
                    stage_id=target.id, max_days_back=q.max_days_back, created_at=utcnow(),
                    roles=list(question_roles(q)), allow_na=q.allow_na,
                    change_labels=dict(q.change_labels) if q.change_labels else None,
                    unit_key=q.unit_key, unit_labels=dict(q.unit_labels) if q.unit_labels else None,
                    decimals=q.decimals, chart_direction=q.chart_direction,
                    yes_no_labels={a: dict(v) for a, v in q.yes_no_labels.items()} if q.yes_no_labels else None,
                    matrix_rows=[dict(row, label=dict(row.get("label") or {})) for row in (q.matrix_rows or [])]
                    if q.matrix_rows is not None else None,
                    matrix_columns=[dict(col, label=dict(col.get("label") or {}))
                                    for col in (q.matrix_columns or [])]
                    if q.matrix_columns is not None else None)
    db.add(copy)
    return copy


def execute(db: Session, target: Stage, questions: list[Question], lang: str, *,
            choices: dict[str, str] | None = None, link_to_originals: bool = False) -> dict[str, Any]:
    """Copy ``questions`` (in this order) into ``target``. Returns the batch record (also stored for Undo).
    Caller commits."""
    result = plan(db, target, questions, lang, choices)
    created_cats: list[int] = []
    created_groups: list[int] = []
    added_cats: list[int] = []
    added_groups: list[int] = []
    resolved: dict[str, int] = {}

    def ensure_category(dest: Dest) -> int:
        if dest.key in resolved:
            return resolved[dest.key]
        if dest.target_id is None:
            src = dest.source
            cat = H.create_category(db, target.campaign_id, labels=dict(src.labels or {}), code=dest.code,
                                    direction=src.direction, description=dict(src.description)
                                    if src.description else None)
            dest.target_id = cat.id
            created_cats.append(cat.id)
        if db.get(StageCategory, (target.id, dest.target_id)) is None:
            H.select_category(db, target, dest.target_id)
            if dest.target_id not in created_cats:
                added_cats.append(dest.target_id)
        resolved[dest.key] = dest.target_id
        return dest.target_id

    def ensure_group(dest: Dest, category_id: int) -> int:
        if dest.key in resolved:
            return resolved[dest.key]
        if dest.target_id is None:
            src = dest.source
            grp = H.create_group(db, category_id, labels=dict(src.labels or {}), code=dest.code,
                                 direction=src.direction,
                                 description=dict(src.description) if src.description else None)
            dest.target_id = grp.id
            created_groups.append(grp.id)
        if db.get(StageGroup, (target.id, dest.target_id)) is None:
            H.select_group(db, target, dest.target_id)
            if dest.target_id not in created_groups:
                added_groups.append(dest.target_id)
        resolved[dest.key] = dest.target_id
        return dest.target_id

    taken = set(db.scalars(select(Question.key)).all())
    position = db.scalar(select(func.max(Question.position)).where(Question.stage_id == target.id)) or 0
    copies: list[int] = []
    linked = 0
    sources: list[int] = []
    for q in questions:
        if q.id not in result.placements:
            continue
        cdest, gdest = result.placements[q.id]
        category_id = group_id = None
        if cdest is not None and cdest.kind == "category":
            category_id = ensure_category(cdest)
            if gdest is not None:
                group_id = ensure_group(gdest, category_id)
        key = qstore.unique_slug(q.key, taken)
        taken.add(key)
        position += 1
        copy = _clone(db, q, target, key, position)
        copy.category_id, copy.group_id = category_id, group_id
        db.flush()
        copies.append(copy.id)
        if q.stage_id not in sources:
            sources.append(q.stage_id)
        if link_to_originals and q.stage_id != target.id and q.type in CHART_TYPES and q.type != "matrix" and \
                q.stage.campaign_id == target.campaign_id:      # links never cross projects
            try:
                links.link(db, copy, [q])
                linked += 1
            except links.LinkError:
                pass
    # Headings follow the source questionnaires: shown there → shown here for the copied structure.
    by_id = {q.id: q for q in questions}
    for qid, (cdest, gdest) in result.placements.items():
        src = by_id[qid].stage
        if cdest is not None and cdest.kind == "category" and src is not None and src.show_categories:
            target.show_categories = True
        if gdest is not None and src is not None and src.show_groups:
            target.show_groups = True
    stamps = {"copies": {str(q.id): [q.key, _stamp(q.created_at)] for q in
                         db.scalars(select(Question).where(Question.id.in_(copies or [-1]))).all()},
              "categories": {str(c.id): _stamp(c.created_at) for c in db.scalars(select(QuestionCategory).where(
                  QuestionCategory.id.in_(created_cats or [-1]))).all()},
              "groups": {str(g.id): _stamp(g.created_at) for g in db.scalars(select(QuestionGroup).where(
                  QuestionGroup.id.in_(created_groups or [-1]))).all()}}
    record = {"stage": target.id, "copies": copies, "created_categories": created_cats, "stamps": stamps,
              "created_groups": created_groups, "added_categories": added_cats, "added_groups": added_groups,
              "sources": sources, "linked": linked, "skipped": result.skipped, "undone": False}
    record["id"] = None
    if copies:
        # Batch ids come from their own counter (question ids are reused by SQLite after an Undo).
        counter = db.get(Setting, BATCH_COUNTER)
        if counter is None:
            counter = Setting(key=BATCH_COUNTER, value="0")
            db.add(counter)
        batch_id = int(counter.value or 0) + 1
        counter.value = str(batch_id)
        db.add(Setting(key=f"{BATCH_PREFIX}{batch_id}", value=json.dumps({k: v for k, v in record.items() if k != "id"})))
        db.flush()
        record["id"] = batch_id
    return record


def _stamp(value) -> str:
    return value.isoformat() if value is not None else ""


def _batch_question(db: Session, record: dict, qid: int, stage_id: int) -> Question | None:
    """The copy ``qid`` only if it is still the very row this batch created (same stage, key and creation time):
    SQLite reuses ids, so a later question with the same id is never touched."""
    q = db.get(Question, qid)
    stamp = (record.get("stamps") or {}).get("copies", {}).get(str(qid))
    if q is None or q.stage_id != stage_id or stamp is None:
        return None
    return q if [q.key, _stamp(q.created_at)] == list(stamp) else None


def _batch_item(db: Session, record: dict, model, kind: str, item_id: int):
    row = db.get(model, item_id)
    stamp = (record.get("stamps") or {}).get(kind, {}).get(str(item_id))
    return row if row is not None and stamp is not None and _stamp(row.created_at) == stamp else None


def load_batch(db: Session, batch_id: int, stage_id: int) -> dict[str, Any] | None:
    row = db.get(Setting, f"{BATCH_PREFIX}{int(batch_id)}")
    if row is None:
        return None
    try:
        record = json.loads(row.value)
    except ValueError:
        return None
    if record.get("stage") != stage_id:
        return None
    record["id"] = int(batch_id)
    return record


class UndoError(ValueError):
    pass


def undo(db: Session, batch_id: int, stage: Stage, lang: str = "en") -> dict[str, Any]:
    """Delete the copies of a batch (only while none has answers), the categories/groups it created and the
    selections it added, after leaving their link groups. Caller commits."""
    record = load_batch(db, batch_id, stage.id)
    if record is None or record.get("undone"):
        raise UndoError("not_found")
    copies = [q for q in (_batch_question(db, record, qid, stage.id) for qid in record["copies"]) if q is not None]
    counts = qstore.answer_counts(db)
    if any(counts.get(q.key) for q in copies):
        raise UndoError("answered")
    for q in copies:
        links.unlink(db, q)
    for q in copies:
        db.delete(q)
    db.flush()
    removed_cats: list[str] = []
    for gid in record.get("created_groups", []) + record.get("added_groups", []):
        grp = db.get(QuestionGroup, gid)
        if grp is None or db.scalar(select(Question.id).where(Question.stage_id == stage.id,
                                                             Question.group_id == gid).limit(1)):
            continue
        row = db.get(StageGroup, (stage.id, gid))
        if row is not None:
            db.delete(row)
        db.flush()
        if gid in record.get("created_groups", []) and _batch_item(db, record, QuestionGroup, "groups", gid) \
                is not None and not db.scalar(
                select(Question.id).where(Question.group_id == gid).limit(1)) and not db.scalar(
                select(StageGroup.stage_id).where(StageGroup.group_id == gid).limit(1)):
            db.delete(grp)
    db.flush()
    for cid in record.get("created_categories", []) + record.get("added_categories", []):
        cat = db.get(QuestionCategory, cid)
        if cat is None or db.scalar(select(Question.id).where(Question.stage_id == stage.id,
                                                             Question.category_id == cid).limit(1)):
            continue
        group_ids = list(db.scalars(select(QuestionGroup.id).where(QuestionGroup.category_id == cid)).all())
        if group_ids and db.scalar(select(StageGroup.group_id).where(StageGroup.stage_id == stage.id,
                                                                     StageGroup.group_id.in_(group_ids)).limit(1)):
            continue
        row = db.get(StageCategory, (stage.id, cid))
        if row is not None:
            db.delete(row)
        db.flush()
        if cid in record.get("created_categories", []) and _batch_item(
                db, record, QuestionCategory, "categories", cid) is not None and not group_ids and not db.scalar(
                select(Question.id).where(Question.category_id == cid).limit(1)) and not db.scalar(
                select(StageCategory.stage_id).where(StageCategory.category_id == cid).limit(1)):
            removed_cats.append(text(cat.labels, lang))
            db.delete(cat)
    db.flush()
    record["undone"] = True
    record["undone_count"] = len(copies)
    record["removed_categories"] = removed_cats
    setting = db.get(Setting, f"{BATCH_PREFIX}{int(batch_id)}")
    stored = {k: v for k, v in record.items() if k != "id"}
    setting.value = json.dumps(stored)
    db.flush()
    return record


# --------------------------------------------------------------------------- duplicate a questionnaire

def eligible_emails(db: Session, settings, project_id: int) -> set[str]:
    from . import roles as R
    return {account.email for account, _role in R.eligible_respondents(db, settings, project_id)}


def duplicate_stage(db: Session, source: Stage, target_project: Campaign, name: str, lang: str, settings,
                    ) -> tuple[Stage, list[str]]:
    """A draft copy of ``source`` in ``target_project``: same questions and structure, respondents (in another
    project only those who are members there — the others are returned as dropped), frequency, reminders and
    per-person schedules of the kept respondents; no dates, no submissions. Caller commits."""
    labels = {code: "" for code in ("fr", "lt", "en")}
    labels.update({k: v for k, v in (source.name or {}).items() if k in labels})
    labels[lang] = name
    if not labels.get("fr"):
        labels["fr"] = name
    stage = Stage(campaign_id=target_project.id,
                  position=(db.scalar(select(func.max(Stage.position)).where(
                      Stage.campaign_id == target_project.id)) or 0) + 1,
                  name=labels, start_date=None, end_date=None, periodicity=source.periodicity,
                  school_days_only=source.school_days_only, reminders_on=source.reminders_on,
                  reminder_time=source.reminder_time, instruction=dict(source.instruction or {}),
                  thanks=dict(source.thanks or {}), late_days=source.late_days,
                  max_reminders=source.max_reminders, due_weekday=source.due_weekday,
                  period_mode=source.period_mode, max_days_back=source.max_days_back,
                  show_categories=source.show_categories,
                  show_groups=source.show_groups, setup_state="draft", wizard_step=0)
    db.add(stage)
    db.flush()
    from .routes_q9 import set_stage_mode
    set_stage_mode(db, stage.id, "manual")
    respondents = [row.email for row in source.respondents]
    if target_project.id == source.campaign_id:
        kept, dropped = respondents, []
    else:
        allowed = eligible_emails(db, settings, target_project.id)
        kept = [e for e in respondents if e in allowed]
        dropped = [e for e in respondents if e not in allowed]
    for email in kept:
        db.add(StageRespondent(stage_id=stage.id, email=email))
    latest: dict[tuple[str, str], ScheduleVersion] = {}
    for version in db.scalars(select(ScheduleVersion).where(ScheduleVersion.stage_id == source.id)
                              .order_by(ScheduleVersion.effective_from, ScheduleVersion.id)).all():
        latest[(version.email, version.row_key)] = version
    for (email, _row), version in latest.items():
        if email in kept:
            db.add(ScheduleVersion(stage_id=stage.id, email=email, subject_id=version.subject_id,
                                   row_key=version.row_key, effective_from=version.effective_from,
                                   weekdays=list(version.weekdays or []), time_mode=version.time_mode,
                                   exact_time=version.exact_time, reminder_delay=version.reminder_delay))
    db.flush()
    from .hierarchy import ordered_questions
    questions = ordered_questions(db, source.id)
    if target_project.id == source.campaign_id:
        # Same project: the same structure (shared categories/groups) in the same questionnaire order.
        for row in db.scalars(select(StageCategory).where(StageCategory.stage_id == source.id)).all():
            db.add(StageCategory(stage_id=stage.id, category_id=row.category_id, position=row.position))
        for row in db.scalars(select(StageGroup).where(StageGroup.stage_id == source.id)).all():
            db.add(StageGroup(stage_id=stage.id, group_id=row.group_id, position=row.position))
        db.flush()
    execute(db, stage, questions, lang)
    stage.show_categories, stage.show_groups = source.show_categories, source.show_groups
    # A duplicate is not an undoable "Reuse" copy.
    for row in db.scalars(select(Setting).where(Setting.key.like(f"{BATCH_PREFIX}%"))).all():
        try:
            if json.loads(row.value).get("stage") == stage.id:
                db.delete(row)
        except (ValueError, AttributeError):
            continue
    db.flush()
    # v9.15.1: the copy never carries a place whose role its questions do not ask (a source's leftover, or a
    # person with another role in the target project) — reported like any other dropped respondent.
    from .answering import silent_places
    db.expire(stage, ["respondents"])
    for email in silent_places(db, stage):
        db.query(StageRespondent).filter_by(stage_id=stage.id, email=email).delete()
        db.query(ScheduleVersion).filter_by(stage_id=stage.id, email=email).delete()
        dropped.append(email)
    db.flush()
    db.expire(stage, ["respondents"])
    return stage, dropped
