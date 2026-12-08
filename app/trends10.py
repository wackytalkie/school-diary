"""Round-10 Trends explorer: one card per selected item (question linked set, group, category).

Rules (r10/briefs/charts-notes.md):
- A question card is the question's *linked set* (``links.group_key`` / ``core9.linked_identity``):
  the same question in every questionnaire that asks it.  The role filter only decides which
  lines are drawn; a selected wording never hides the other roles' wordings.
- Group/category cards average their Scale questions (each question counts equally).  Change,
  Number, Yes/No and Choice questions are never averaged into a group; they are question cards.
- Spread = lowest to highest single answer (group cards: per-submission group score).
- "On one chart": one line per item = the mean of the selected roles' averages.
- Differences between roles and Compare two periods replace the old perception gap and
  before/after charts.

The module is FastAPI-free: routes pass the authorised records; templates get plain dicts with
precomputed SVG geometry.
"""
from __future__ import annotations

import math

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Callable, Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import campaigns as C, charts7 as D, datefmt, weekly as W
from .db import Campaign, ProjectMember, Question, StageRespondent
from .offdays import calendar_for
from .roles import PARENT, STUDENT, TEACHER, norm

ROLES = (TEACHER, PARENT, STUDENT)
ROLE_COLOUR = {TEACHER: 3, PARENT: 2, STUDENT: 1}          # approved d14: green ●, orange ▲, blue ■
ROLE_MARKER = {TEACHER: "circle", PARENT: "triangle", STUDENT: "square"}
ITEM_COLOURS = (5, 6, 8, 7, 9, 11)                          # never a role colour (purple, teal, brown …)
ONE_CHART_MAX = 6
MIN_ANSWERS = 3                                              # per period, Compare two periods
NOTICEABLE_SHARE = 0.25                                      # Differences: 1 point on a 0–4 scale
NO_CLEAR_SHARE = 0.075                                       # Compare two periods: 0.3 on a 0–4 scale
MINUS = "−"
EN_DASH = "–"
TYPE_ORDER = ("scale_0_4", "scale_1_5", "scale_0_3", "matrix", "change", "number", "duration", "yesno", "choice")
LINEABLE = ("scale", "matrix", "change", "number", "duration", "yesno")
VIEWS_BY_KIND = {
    "scale": ("over_time", "gap", "before_after", "heatmap", "weekday", "ranking"),
    "change": ("over_time", "gap", "before_after"),
    "number": ("over_time", "gap", "before_after", "heatmap"),
    "duration": ("over_time", "gap", "before_after", "heatmap"),
    "matrix": ("over_time", "during_day"),
    "yesno": ("over_time", "gap", "before_after", "heatmap", "weekday", "ranking"),
    "choice": ("over_time", "weekday"),
}
GROUP_VIEWS = ("over_time", "gap", "before_after")

# Geometry of the three plot sizes (mockup sheets 20–29).
GEOMETRY = {
    "wide": {"W": 800, "H": 285, "L": 60, "R": 760, "T": 30, "B": 245, "XL": 270, "fs": 11, "off": 9,
             "cap": 2.5},
    "narrow": {"W": 400, "H": 230, "L": 34, "R": 392, "T": 14, "B": 196, "XL": 216, "fs": 11, "off": 6,
               "cap": 2.5},
    "compact": {"W": 400, "H": 176, "L": 34, "R": 392, "T": 14, "B": 146, "XL": 166, "fs": 11, "off": 6,
                "cap": 2.5},
}


# ------------------------------------------------------------------ formatting

def _q(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def fmt(value: float | None, kind: str = "scale", lang: str = "en", *, signed: bool | None = None,
        decimals: int | None = None) -> str:
    """One decimal, no trailing ".0", typographic minus; Change values are signed."""
    if value is None:
        return "—"
    if kind == "duration":
        from .questions import format_duration
        return format_duration(round(float(value) * 60), lang)
    if decimals:
        text = f"{Decimal(str(value)):.{decimals}f}"
    else:
        text = D._fmt_num(abs(value), "en")
        value = _q(value)
    if signed is None:
        signed = kind == "change"
    number = text.lstrip("-")
    if value < 0 and number not in ("0", "0.0"):
        out = MINUS + number
    elif signed and value > 0:
        out = "+" + number
    else:
        out = number
    return out if lang == "en" else out.replace(".", ",")


def _common_scale_labels(questions: Sequence[Question], lang: str) -> dict[int, str]:
    """Effective point labels when all selected questions use the same wording."""
    maps = []
    for question in questions:
        if question.type not in ("scale", "matrix") or question.min is None or question.max is None:
            continue
        explicit = question.scale_labels or {}
        labels = {}
        for point in range(int(question.min), int(question.max) + 1):
            raw = explicit.get(str(point)) or {}
            label = str(raw.get(lang) or raw.get("fr") or "")
            if not label and point == question.min:
                raw = question.min_label or {}
                label = str(raw.get(lang) or raw.get("fr") or "")
            if not label and point == question.max:
                raw = question.max_label or {}
                label = str(raw.get(lang) or raw.get("fr") or "")
            labels[point] = label
        maps.append(labels)
    return maps[0] if maps and all(labels == maps[0] for labels in maps[1:]) else {}


def _point_text(value: float | None, kind: str, lang: str, labels: Mapping[int, str] | None = None,
                *, decimals: int | None = None) -> str:
    text = fmt(value, kind, lang, decimals=decimals)
    if kind == "scale" and value is not None and float(value).is_integer():
        label = (labels or {}).get(int(value), "")
        if label:
            return f"{text} · {label}"
    return text


def _join_names(names: Sequence[str], t) -> str:
    names = [name for name in names if name]
    if len(names) <= 1:
        return "".join(names)
    return t("r10t.join_and", head=", ".join(names[:-1]), last=names[-1])


# ------------------------------------------------------------------ answer types

def type_key(kind: str, scale_min: float | None = None, scale_max: float | None = None) -> str:
    if kind == "scale":
        lo = int(scale_min if scale_min is not None else 1)
        hi = int(scale_max if scale_max is not None else 5)
        return f"scale_{lo}_{hi}"
    if kind in ("choice", "checks", "moment", "subject"):
        return "choice"
    return kind


def question_type_key(question: Question) -> str:
    return type_key(question.type, question.min, question.max)


def type_label(key: str, t) -> str:
    if key.startswith("scale_"):
        _s, lo, hi = key.split("_")
        return t("r10t.type.scale", min=lo, max=hi)
    return t(f"r10t.type.{key}")


def type_order(key: str) -> tuple[int, str]:
    if key == "scale":
        return (0, key)
    if key.startswith("number:"):
        key = "number"
    return (TYPE_ORDER.index(key) if key in TYPE_ORDER else
            len(TYPE_ORDER) - 4 if key.startswith("scale_") else len(TYPE_ORDER), key)


def valid_type_key(raw: str) -> str:
    raw = (raw or "").strip()[:20]
    if raw in ("matrix", "change", "number", "duration", "yesno", "choice"):
        return raw
    parts = raw.split("_")
    if len(parts) == 3 and parts[0] == "scale" and all(p.lstrip("-").isdigit() for p in parts[1:]):
        return raw
    return ""


# ------------------------------------------------------------------ linked sets and items

@dataclass
class LinkedSet:
    key: str
    questions: list[Question]
    kind: str
    type_key: str

    @property
    def first(self) -> Question:
        return self.questions[0]


@dataclass
class Item:
    kind: str                     # question | group | category
    ident: str                    # card id suffix: q<id>, group:<id>, category:<id>
    title: str
    code: str
    questions: list[Question]
    link: LinkedSet | None = None
    picked: Question | None = None
    type_key: str = ""
    empty_reason: dict | None = None
    hierarchy_id: int | None = None


def _label(row, lang: str) -> str:
    labels = getattr(row, "labels", None) or {}
    return labels.get(lang) or labels.get("fr") or labels.get("en") or getattr(row, "key", "")


def chartable_questions(project: Campaign) -> list[Question]:
    live = {stage.id for stage in D.live_stages(project)}
    return [question for question in D.project_questions(project)
            if question.type in D.CHART_TYPES and not question.hidden and question.stage_id in live]


def linked_sets(questions: Sequence[Question]) -> dict[str, LinkedSet]:
    sets: dict[str, LinkedSet] = {}
    for question in questions:
        key = D._indicator_key(question)
        if key not in sets:
            sets[key] = LinkedSet(key, [], question.type, question_type_key(question))
        sets[key].questions.append(question)
    return sets


def hierarchy_maps(db: Session, project: Campaign, lang: str) -> tuple[dict[int, dict], dict[int, dict]]:
    return D._hierarchy_rows(db, project.id, lang)


def question_code(question: Question, codes: Mapping[int, str]) -> str:
    return codes.get(question.id, "")


def question_codes(db: Session, project: Campaign, questions: Sequence[Question]) -> dict[int, str]:
    """Display codes ("A.1.3", "F.1") as the picker shows them, when the label carries one."""
    out = {}
    for question in questions:
        for lang in ("en", "fr", "lt"):
            text = (question.labels or {}).get(lang) or ""
            head, sep, _rest = text.partition(" · ")
            if sep and head and len(head) <= 12 and head[0].isalnum():
                out[question.id] = head
                break
    return out


def split_code(text: str) -> tuple[str, str]:
    head, sep, rest = text.partition(" · ")
    if sep and head and len(head) <= 12 and any(ch.isdigit() for ch in head):
        return head, rest
    return "", text


def build_items(query: D.DynamicsQuery, sets: Mapping[str, LinkedSet], questions: Sequence[Question],
                cats: Mapping[int, dict], groups: Mapping[int, dict], lang: str, t,
                labels: Mapping[int, str]) -> list[Item]:
    """The selected items in selection order: groups, categories, questions (one card each).

    Non-scale questions of a selected group/category are question cards of their own.
    An answer-type filter narrows each item (never widens the selection)."""
    by_id = {question.id: question for question in questions}
    if query.empty_selection:
        return []
    items: list[Item] = []
    seen_links: set[str] = set()
    atype = query.answer_type

    def add_question(question: Question, *, explicit: bool) -> None:
        link = sets.get(D._indicator_key(question))
        if link is None or link.key in seen_links:
            return
        seen_links.add(link.key)
        code, text = split_code(labels.get(question.id) or _label(question, lang))
        item = Item("question", f"q{question.id}", f"{code} · {text}" if code else text, code,
                    list(link.questions), link, question, link.type_key)
        if atype and link.type_key != atype:
            if not explicit:
                return
            item.empty_reason = {"code": "type", "types": {link.type_key: 1}}
        items.append(item)

    def add_hierarchy(level: str, hid: int, meta: dict) -> None:
        members = [question for question in questions
                   if (question.group_id if level == "group" else question.category_id) == hid]
        scale = [question for question in members if question.type == "scale"]
        if atype:
            picked = [question for question in scale if question_type_key(question) == atype]
        else:
            picked = scale
        code, text = split_code(meta["label"])
        item = Item(level, f"{level}:{hid}", meta["label"], code, picked,
                    type_key=(question_type_key(picked[0]) if picked and len(
                        {question_type_key(q) for q in picked}) == 1 else "scale_mixed" if picked else ""),
                    hierarchy_id=hid)
        others = [question for question in members if question.type != "scale"]
        other_matches = [question for question in others
                         if not atype or question_type_key(question) == atype]
        if picked:
            items.append(item)
        elif atype and not other_matches:
            counts: dict[str, int] = defaultdict(int)
            for key in dict.fromkeys(D._indicator_key(question) for question in members):
                if key in sets:
                    counts[sets[key].type_key] += 1
            item.empty_reason = {"code": "type", "types": dict(counts)}
            items.append(item)
        for question in other_matches:
            add_question(question, explicit=False)

    explicit = bool(query.groups or query.categories or query.questions)
    if not explicit and not atype:
        # Nothing selected and no type: the whole project — one card per group, per category for its
        # questions outside groups, and per question outside every category or of another type.
        for gid, meta in groups.items():
            if any(q.group_id == gid for q in questions):
                add_hierarchy("group", gid, meta)
        for cid, meta in cats.items():
            direct = [q for q in questions if q.category_id == cid and q.group_id is None]
            scale = [q for q in direct if q.type == "scale"]
            if scale:
                code, _text = split_code(meta["label"])
                keys = {question_type_key(q) for q in scale}
                items.append(Item("category", f"category:{cid}", meta["label"], code, scale,
                                  type_key=next(iter(keys)) if len(keys) == 1 else "scale_mixed",
                                  hierarchy_id=cid))
            for question in direct:
                if question.type != "scale":
                    add_question(question, explicit=False)
        for question in questions:
            if question.category_id is None:
                add_question(question, explicit=False)
        return items
    if not explicit and atype:
        # Nothing selected: the whole project counts.  Scale types give one card per group
        # (and per category for questions outside groups); other types one card per question.
        if atype.startswith("scale_"):
            for gid, meta in groups.items():
                if any(q.group_id == gid and question_type_key(q) == atype for q in questions):
                    add_hierarchy("group", gid, meta)
            for cid, meta in cats.items():
                if any(q.category_id == cid and q.group_id is None and question_type_key(q) == atype
                       for q in questions):
                    item_questions = [q for q in questions if q.category_id == cid and q.group_id is None
                                      and question_type_key(q) == atype]
                    code, _text = split_code(meta["label"])
                    items.append(Item("category", f"category:{cid}", meta["label"], code, item_questions,
                                      type_key=atype, hierarchy_id=cid))
            for question in questions:
                if question.category_id is None and question_type_key(question) == atype:
                    add_question(question, explicit=False)
        else:
            for question in questions:
                if question_type_key(question) == atype:
                    add_question(question, explicit=False)
        return items
    for gid in query.groups:
        if gid in groups:
            add_hierarchy("group", gid, groups[gid])
    for cid in query.categories:
        if cid in cats:
            add_hierarchy("category", cid, cats[cid])
    for qid in query.questions:
        if qid in by_id:
            add_question(by_id[qid], explicit=True)
    return items


# ------------------------------------------------------------------ context

@dataclass
class Ctx:
    db: Session
    project: Campaign
    query: D.DynamicsQuery
    lang: str
    t: Callable
    today: date
    tz: Any
    window: D.Window
    slots: list
    units: list
    scope_records: list            # authorised, role/author/... filters, all dates, no hierarchy filter
    all_records: list              # authorised, no filters at all (asked-to roles, empty-state counts)
    scope_roles: list[str]
    stage_roles: dict[int, list[str]]
    stage_titles: dict[int, str]
    labels: dict[int, str]
    viewer_teacher: bool = False
    urls: dict = field(default_factory=dict)


def stage_roles(db: Session, project: Campaign, records: Sequence[D.AnswerRecord]) -> dict[int, list[str]]:
    """Who answers each questionnaire: its respondents' project roles (records as a fallback)."""
    members = {norm(row.email): row.role for row in db.scalars(select(ProjectMember).where(
        ProjectMember.project_id == project.id)).all()}
    out: dict[int, set[str]] = defaultdict(set)
    stage_ids = [stage.id for stage in project.stages]
    if stage_ids:
        from .answering import answering_pairs          # v9.15.1: a silent place asks its role nothing
        for stage_id, email in answering_pairs(db, list(project.stages)):
            role = members.get(norm(email))
            if role in ROLES:
                out[stage_id].add(role)
    for record in records:
        if record.stage_id not in out:
            out.setdefault(record.stage_id, set())
        if not out[record.stage_id] or record.role in out[record.stage_id]:
            out[record.stage_id].add(record.role)
    return {sid: [role for role in ROLES if role in roles] for sid, roles in out.items()}


def asked_roles(ctx: Ctx, questions: Sequence[Question]) -> list[str]:
    roles: set[str] = set()
    for question in questions:
        explicit = [role for role in (question.roles or []) if role in ROLES]
        stage = ctx.stage_roles.get(question.stage_id) or []
        roles.update(stage or explicit)
    if ctx.viewer_teacher:
        roles.discard(STUDENT)
    return [role for role in ROLES if role in roles]


def role_name(role: str, t) -> str:
    return t(f"r8d.role.{role}")


# ------------------------------------------------------------------ series values

@dataclass
class Point:
    slot: int
    value: float
    n: int
    lo: float | None
    hi: float | None


def _numeric(record: D.AnswerRecord) -> float | None:
    return D._numeric(record)


def _normalise(record: D.AnswerRecord, value: float) -> float:
    if record.scale_max > record.scale_min:
        return 100.0 * (value - record.scale_min) / (record.scale_max - record.scale_min)
    return value


def series_key(record: D.AnswerRecord, lines: str) -> tuple[str, str]:
    if lines == "combined":
        return "all", ""
    if lines == "subject":
        return f"subject:{record.subject_id or 0}", record.subject_label
    return f"role:{record.role}", record.role


def question_points(records: Sequence[D.AnswerRecord], slots: Sequence, *, normalised: bool = False
                    ) -> dict[int, Point]:
    """Average (``D.averaging_units``), count and lowest–highest single answer per slot."""
    buckets: dict[int, list[tuple[D.AnswerRecord, float]]] = defaultdict(list)
    for record in records:
        value = _numeric(record)
        index = D._slot_index(slots, record.day)
        if value is None or index is None:
            continue
        buckets[index].append((record, _normalise(record, value) if normalised else value))
    return {index: Point(index, _mean(pairs), len(pairs), min(value for _r, value in pairs),
                         max(value for _r, value in pairs))
            for index, pairs in buckets.items()}


def _mean(pairs: Sequence[tuple[D.AnswerRecord, float]]) -> float:
    units = D.averaging_units(pairs)
    return sum(units) / len(units)


def group_points(records: Sequence[D.AnswerRecord], slots: Sequence, *, normalised: bool) -> dict[int, Point]:
    """Each question counts equally; spread = lowest–highest per-submission group score."""
    by_slot_q: dict[int, dict[int, list[tuple[D.AnswerRecord, float]]]] = defaultdict(lambda: defaultdict(list))
    by_slot_entry: dict[int, dict[int, list[float]]] = defaultdict(lambda: defaultdict(list))
    for record in records:
        value = _numeric(record)
        index = D._slot_index(slots, record.day)
        if value is None or index is None:
            continue
        value = _normalise(record, value) if normalised else value
        by_slot_q[index][record.question_id].append((record, value))
        by_slot_entry[index][record.entry_id].append(value)
    out = {}
    for index, per_question in by_slot_q.items():
        means = [_mean(pairs) for pairs in per_question.values()]
        scores = [sum(values) / len(values) for values in by_slot_entry[index].values()]
        out[index] = Point(index, sum(means) / len(means), sum(len(v) for v in per_question.values()),
                           min(scores), max(scores))
    return out


def equal_mean(points_by_series: Sequence[dict[int, Point]], records: Sequence[D.AnswerRecord],
               slots: Sequence, *, normalised: bool = False) -> dict[int, Point]:
    """Mean of the series averages (each series counts equally); spread over all single answers."""
    raw = question_points(records, slots, normalised=normalised)
    out = {}
    for index in sorted({i for points in points_by_series for i in points}):
        values = [points[index].value for points in points_by_series if index in points]
        n = sum(points[index].n for points in points_by_series if index in points)
        lo = raw[index].lo if index in raw else None
        hi = raw[index].hi if index in raw else None
        out[index] = Point(index, sum(values) / len(values), n, lo, hi)
    return out


# ------------------------------------------------------------------ geometry helpers

def _x_labels(slots: Sequence, geo: dict, t, *, labels: Sequence[str] | None = None,
              x_of: Callable[[int], float]) -> list[dict]:
    fs = geo["fs"]
    gap = fs * 0.8
    ext = []
    for index, slot in enumerate(slots):
        text = labels[index] if labels is not None else (getattr(slot, "axis_label", "") or slot.label)
        today = bool(getattr(slot, "today", False))
        width = len(text) * fs * (0.62 if today else 0.55)
        x = x_of(index)
        anchor = "end" if x + width / 2 > geo["W"] - 2 else "start" if x - width / 2 < 2 else "middle"
        ax = geo["W"] - 2 if anchor == "end" else 2 if anchor == "start" else x
        left = ax - width if anchor == "end" else ax if anchor == "start" else ax - width / 2
        ext.append({"x": round(ax, 1), "anchor": anchor, "l": left, "r": left + width, "text": text,
                    "today": today, "future": bool(getattr(slot, "future", False))})
    today_ext = next((e for e in ext if e["today"]), None)
    last = -1e9
    shown = []
    for index, e in enumerate(ext):
        keep = e["today"] or ((index == 0 or e["l"] >= last + gap) and (
            today_ext is None or e["r"] + gap <= today_ext["l"] or e["l"] >= today_ext["r"] + gap))
        if keep:
            shown.append(e)
            last = e["r"]
    return shown


def _ticks(lo: float, hi: float, kind: str) -> list[float]:
    if kind in ("scale", "change") and hi - lo <= 10 and float(lo).is_integer():
        return [float(v) for v in range(int(lo), int(hi) + 1)]
    if kind == "percent":
        return [0.0, 25.0, 50.0, 75.0, 100.0]
    return [float(v) for v in D._nice_ticks(lo, hi)]


def _tick_text(value: float, kind: str, lang: str, t, *, words: bool, percent: bool, unit: str) -> str:
    if kind == "change":
        number = fmt(value, "change", lang)
        if words:
            word = {2: "much_better", 1: "better", 0: "no_change", -1: "worse", -2: "much_worse"}.get(int(value))
            return f"{number} {t('r10t.change.' + word)}" if word else number
        return number
    if kind == "duration":
        text = f"{value:.1f}" if lang == "en" else f"{value:.1f}".replace(".", ",")
        return f"{text} h"
    text = fmt(value, "scale", lang)
    return text + ("%" if percent else "")


# ------------------------------------------------------------------ time chart (lines / bars)

def time_plot(series: list[dict], slots: Sequence, *, size: str, chart: str, kind: str, lo: float,
              hi: float, ticks: list[float], tick_words: bool, percent: bool, spread: bool,
              direction: str, lang: str, t, unit: str = "", end_labels: bool = True,
              optional: Sequence[dict] = (), slot_labels: Sequence[str] | None = None,
              point_label: Callable[[dict, dict], str] | None = None, right: float | None = None) -> dict:
    geo = dict(GEOMETRY[size])
    if right is not None:
        geo["R"] = right
    if kind == "change" and tick_words:
        geo["L"] = 112
    elif unit and size == "wide":
        geo["L"] = 72
    elif percent and size != "wide":
        geo["L"] = 42          # "100%" fits left of the plot on small cards
    n = max(len(slots), 1)
    step = (geo["R"] - geo["L"]) / n
    span = max(hi - lo, 0.1)
    plot_h = geo["B"] - geo["T"]

    def x(index: float) -> float:
        return round(geo["L"] + (index + 0.5) * step, 1)

    def y(value: float) -> float:
        return round(geo["B"] - (value - lo) * plot_h / span, 1)

    out: dict[str, Any] = {"geo": geo, "zones": [], "grid": [], "ticks": [], "bands": [], "whiskers": [],
                           "segments": [], "markers": [], "bars": [], "end_labels": [], "off": [],
                           "zero": None, "classes": "r10-change" if kind == "change" else ""}
    zero_y = y(0) if kind == "change" else None
    if kind == "change":
        better_above = direction != "lower"
        top = {"x": geo["L"], "y": geo["T"], "w": geo["R"] - geo["L"], "h": round(zero_y - geo["T"], 1)}
        bottom = {"x": geo["L"], "y": zero_y, "w": geo["R"] - geo["L"], "h": round(geo["B"] - zero_y, 1)}
        if direction in ("higher", "lower"):
            out["zones"] = [dict(top, cls="r10-better-zone" if better_above else "r10-worse-zone"),
                            dict(bottom, cls="r10-worse-zone" if better_above else "r10-better-zone")]
        out["zero"] = {"x1": geo["L"], "x2": geo["R"], "y": zero_y}
    for band in optional:
        x1 = geo["L"] + band["start_slot"] * step
        x2 = geo["L"] + (band["end_slot"] + 1) * step
        out["off"].append({"x": round(x1, 1), "w": round(max(x2 - x1, 2), 1), "y": geo["T"] - 2,
                           "h": plot_h + 2, "kind": band["kind"], "label": band["label"],
                           "cx": round((x1 + x2) / 2, 1), "ty": geo["T"] + 11})
    for value in ticks:
        yy = y(value)
        is_zero = kind == "change" and value == 0
        if not is_zero:
            out["grid"].append({"x1": geo["L"], "x2": geo["R"], "y": yy})
        out["ticks"].append({"x": geo["L"] - 8, "y": round(yy + 4, 1), "zero": is_zero,
                             "text": _tick_text(value, kind, lang, t, words=tick_words, percent=percent,
                                                unit=unit)})
    count = max(len(series), 1)
    # Week summaries (always last in ``series``) are hollow circles beside the points of the days.
    solid = [item for item in series if not item.get("hollow")]
    if chart == "bars":
        barw = min(step * 0.72 / count, 32 if size == "wide" else 26)
        for item in series:
            for p in item["points"]:
                bx = geo["L"] + p["slot"] * step + step * 0.14 + item["index"] * barw
                base = zero_y if zero_y is not None else geo["B"]
                py = y(p["value"])
                height = abs(py - base)
                cls = "r10-up" if p["value"] > 0 else "r10-down" if p["value"] < 0 else "r10-flat"
                if height < 1.2:
                    height = 1.2
                    top_y = base - 0.6
                else:
                    top_y = min(py, base)
                out["bars"].append({"x": round(bx, 1), "y": round(top_y, 1), "w": round(max(barw - 2, 2), 1),
                                    "h": round(height, 1), "colour": item["colour"], "cls": cls,
                                    "css": item.get("css", ""), "hollow": bool(item.get("hollow")),
                                    "title": point_label(item, p) if point_label else ""})
                cx = round(bx + max(barw - 2, 2) / 2, 1)
                if spread and p.get("lo") is not None and p["hi"] > p["lo"]:
                    out["whiskers"].append(_whisker(cx, y(p["lo"]), y(p["hi"]), item["colour"], geo["cap"],
                                                    item.get("css", "")))
    else:
        count = max(len(solid), 1)
        single = len(solid) == 1
        for item in solid:
            offset = (item["index"] - (count - 1) / 2) * geo["off"]
            pts = item["points"]
            if spread and single and size != "compact":
                run: list[dict] = []
                for p in pts + [None]:
                    if p is not None and p.get("lo") is not None and (not run or p["slot"] == run[-1]["slot"] + 1):
                        run.append(p)
                        continue
                    if len(run) >= 2:
                        upper = " ".join(f"{x(q['slot'])},{y(q['hi'])}" for q in run)
                        lower = " ".join(f"{x(q['slot'])},{y(q['lo'])}" for q in reversed(run))
                        out["bands"].append({"points": f"{upper} {lower}", "colour": item["colour"],
                                             "css": item.get("css", "")})
                    elif len(run) == 1 and run[0]["hi"] > run[0]["lo"]:
                        q = run[0]
                        out["whiskers"].append(_whisker(x(q["slot"]), y(q["lo"]), y(q["hi"]),
                                                        item["colour"], geo["cap"], item.get("css", "")))
                    run = [p] if p is not None and p.get("lo") is not None else []
            elif spread:
                for p in pts:
                    if p.get("lo") is not None and p["hi"] > p["lo"]:
                        out["whiskers"].append(_whisker(round(x(p["slot"]) + offset, 1), y(p["lo"]),
                                                        y(p["hi"]), item["colour"], geo["cap"], item.get("css", "")))
        for position, item in enumerate(item for item in series if item.get("hollow")):
            first_dx, next_dx = (14, 11) if size == "wide" else (8, 7)
            dx = (first_dx if solid else 0) + position * next_dx
            pts = item["points"]
            for left, right in zip(pts, pts[1:]):
                if any(getattr(slot, "optional", None) for slot in slots[left["slot"]:right["slot"] + 1]):
                    continue
                out["segments"].append({
                    "x1": round(x(left["slot"]) + dx, 1), "y1": y(left["value"]),
                    "x2": round(x(right["slot"]) + dx, 1), "y2": y(right["value"]),
                    "colour": item["colour"], "css": item.get("css", ""), "style": "wk-summary"})
            for p in pts:
                out["markers"].append({"x": round(x(p["slot"]) + dx, 1), "y": y(p["value"]), "marker": "hollow",
                                       "r": 5 if size == "wide" else 4, "colour": item["colour"],
                                       "css": item.get("css", ""),
                                       "title": point_label(item, p) if point_label else ""})
        for item in solid:
            pts = item["points"]
            for left, right in zip(pts, pts[1:]):
                covered = slots[left["slot"]:right["slot"] + 1]
                if any(getattr(slot, "optional", None) for slot in covered):
                    continue
                bridge = right["slot"] - left["slot"] > 1
                out["segments"].append({
                    "x1": x(left["slot"]), "y1": y(left["value"]), "x2": x(right["slot"]),
                    "y2": y(right["value"]), "colour": item["colour"], "css": item.get("css", ""),
                    "style": "dotted" if bridge else ("series-dotted" if item.get("dashed") else "solid")})
            for p in pts:
                out["markers"].append({"x": x(p["slot"]), "y": y(p["value"]), "marker": item["marker"],
                                       "colour": item["colour"], "css": item.get("css", ""),
                                       "title": point_label(item, p) if point_label else ""})
        if end_labels and size == "wide":
            out["end_labels"] = _end_labels(solid or series, x, y, geo, count, spread, percent)
    out["x_labels"] = _x_labels(slots, geo, t, labels=slot_labels, x_of=lambda i: x(i))
    return out


def _whisker(cx: float, y_lo: float, y_hi: float, colour: int, cap: float, css: str = "") -> dict:
    return {"x": cx, "y1": y_hi, "y2": y_lo, "cx1": round(cx - cap, 1), "cx2": round(cx + cap, 1),
            "colour": colour, "css": css}


def _end_labels(series: list[dict], x, y, geo: dict, count: int, spread: bool, percent: bool) -> list[dict]:
    """Labels right of the last point, clear of the whiskers, kept in value order without overlap."""
    by_slot: dict[int, list[dict]] = defaultdict(list)
    for item in series:
        if item["points"]:
            by_slot[item["points"][-1]["slot"]].append(item)
    out = []
    for slot, items in by_slot.items():
        ordered = sorted(items, key=lambda it: it["points"][-1]["value"], reverse=True)
        natural = [y(it["points"][-1]["value"]) - 2 for it in ordered]
        placed: list[float] = []
        for yy in natural:
            placed.append(max(yy, placed[-1] + 11) if placed else yy)
        overflow = placed[-1] - (geo["B"] + 2) if placed else 0
        if overflow > 0:
            placed = [v - overflow for v in placed]
        clear = (count - 1) / 2 * geo["off"] + 6 if spread else 0
        for it, yy in zip(ordered, placed):
            last = it["points"][-1]
            text = it.get("end_text") or (last["label"] + ("%" if percent else ""))
            out.append({"x": round(x(slot) + 10 + clear, 1), "y": round(yy, 1), "text": text,
                        "colour": it["colour"], "css": it.get("css", "")})
    return out


# ------------------------------------------------------------------ glyphs

def glyph(marker: str, colour: int, *, dashed: bool = False, bars: bool = False, hollow: bool = False) -> dict:
    return {"marker": marker, "colour": colour, "dashed": dashed, "bars": bars, "hollow": hollow}


# ------------------------------------------------------------------ weekly questionnaires (Round 12)

def weekly_switch(ctx: Ctx, questions: Sequence[Question]) -> dict | None:
    """"Days / Week summaries / Both, side by side" — only when the card draws on a weekly questionnaire."""
    weekly = {stage.id for stage in ctx.project.stages if W.is_weekly(stage)}
    picked = set(ctx.query.questionnaires)
    if not any(q.stage_id in weekly and (not picked or q.stage_id in picked)
               and any(role in ctx.scope_roles for role in (ctx.stage_roles.get(q.stage_id) or ctx.scope_roles))
               for q in questions):
        return None
    return {"value": ctx.query.weekly_view,
            "options": [{"value": value, "label": ctx.t(f"wk.trends.{value}")} for value in D.WEEKLY_VIEWS]}


def weekly_shown(ctx: Ctx, records: Sequence[D.AnswerRecord]) -> list[D.AnswerRecord]:
    return D.weekly_records(records, ctx.query.weekly_view, ctx.window.step)


# ------------------------------------------------------------------ cards

def _range_text(lo: float | None, hi: float | None, n: int, kind: str, lang: str, t,
                normalised: bool = False) -> str:
    if lo is None or n == 0:
        return ""
    unit = "%" if normalised else ""
    if hi == lo:
        return t("r10t.cell.all", value=fmt(lo, kind, lang) + unit)
    if kind == "change":
        return t("r10t.cell.range_to", lo=fmt(lo, kind, lang), hi=fmt(hi, kind, lang))
    return t("r10t.cell.range", lo=fmt(lo, kind, lang) + unit, hi=fmt(hi, kind, lang) + unit)


def _answers_text(n: int, t, lang: str) -> str:
    from .routes_trends9 import _pl  # local import: shared plural helper
    return _pl(t, lang, "r10t.cell.answers", n)


def scope_label(ctx: Ctx, roles: Sequence[str]) -> str:
    return ", ".join(role_name(role, ctx.t) for role in roles)


def card_badge(kind: str, key: str, direction: str, t, *, normalised: bool = False, unit: str = "") -> str:
    if normalised:
        base = t("r10t.badge.normalised")
    elif kind == "number":
        return t("r10t.badge.number", unit=unit) if unit else t("r10t.type.number")
    elif kind == "duration":
        return t("r10t.type.duration")
    elif kind == "yesno":
        return t("r10t.badge.yesno")
    else:
        base = type_label(key, t)
    if kind == "change":
        word = ("r10t.badge.change_above" if direction == "higher" else
                "r10t.badge.change_below" if direction == "lower" else "")
        return f"{base} · {t(word)}" if word else base
    word = ("r10t.badge.higher" if direction == "higher" else
            "r10t.badge.lower" if direction == "lower" else "")
    return f"{base} · {t(word)}" if word else base


def _direction(records: Sequence[D.AnswerRecord], questions: Sequence[Question], ctx: Ctx) -> str:
    values = {record.direction for record in records}
    if not values:
        values = set(ctx.urls.get("_directions", {}).get(q.id, "higher") for q in questions)
    return next(iter(values)) if len(values) == 1 else "none"


def _semantic(delta: float, direction: str) -> str:
    if abs(delta) < 1e-9 or direction not in ("higher", "lower"):
        return "flat"
    better = delta > 0 if direction == "higher" else delta < 0
    return "better" if better else "worse"


def build_series(ctx: Ctx, item: Item, records: Sequence[D.AnswerRecord], lines: str, *,
                 normalised: bool, slots: Sequence | None = None) -> list[dict]:
    slots = ctx.slots if slots is None else slots
    t = ctx.t
    grouped: dict[str, list[D.AnswerRecord]] = defaultdict(list)
    names: dict[str, str] = {}
    for record in records:
        key, raw = series_key(record, lines)
        name = (role_name(raw, t) if key.startswith("role:") else
                t("r10t.lines.all_roles") if key == "all" else raw)
        if record.weekly_scope == W.SCOPE_WEEK:
            # Week summaries are a line of their own, never averaged with the days.
            key, name = key + D.WEEK_SERIES, t("wk.trends.series", name=name)
        grouped[key].append(record)
        names[key] = name
    order = sorted(grouped, key=lambda key: (key.endswith(D.WEEK_SERIES), *(
        D._series_order(key, names[key]) if key.startswith("role:") else (9, names[key].casefold()))))
    out = []
    used: set[int] = set()
    colours: dict[str, int] = {}
    for index, full_key in enumerate(order):
        rows = grouped[full_key]
        key, hollow = full_key.removesuffix(D.WEEK_SERIES), full_key.endswith(D.WEEK_SERIES)
        if item.kind in ("group", "category"):
            points = group_points(rows, slots, normalised=normalised)
        else:
            points = question_points(rows, slots, normalised=normalised)
        if key.startswith("role:"):
            role = key[5:]
            colour, marker, dashed = ROLE_COLOUR.get(role, 10), ROLE_MARKER.get(role, "circle"), role == PARENT
        elif key == "all":
            colour, marker, dashed = 10, "circle", False
        else:
            colour = colours.get(key) or (
                next(c for c in (4, 5, 6, 7, 8, 9, 11, 12, 10) if c not in used) if len(used) < 9 else 10)
            marker, dashed = "circle", False
        used.add(colour)
        colours[key] = colour
        if hollow:
            marker, dashed = "circle", False
        out.append({"key": full_key, "name": names[full_key], "colour": colour, "marker": marker,
                    "dashed": dashed, "hollow": hollow,
                    "index": index, "points_map": points, "css": f"s{index + 1}"})
    return out


def _points_list(series: list[dict], kind: str, lang: str, normalised: bool, decimals: int = 0,
                 slots: Sequence | None = None, scale_labels: Mapping[int, str] | None = None) -> None:
    for item in series:
        pts = []
        for index in sorted(item["points_map"]):
            p = item["points_map"][index]
            pts.append({"slot": index, "value": p.value, "n": p.n, "lo": p.lo, "hi": p.hi,
                        "label": _point_text(p.value, kind, lang, scale_labels,
                                             decimals=decimals or None),
                        "date": _slot_name(slots, index) if slots is not None and index < len(slots) else ""})
        item["points"] = pts


def numbers_table(ctx: Ctx, series: list[dict], slots: Sequence, kind: str, *, normalised: bool,
                  row_title: str, decimals: int = 0, unit: str = "",
                  scale_labels: Mapping[int, str] | None = None) -> dict:
    t, lang = ctx.t, ctx.lang
    shown = [index for index, slot in enumerate(slots) if not getattr(slot, "future", False)]
    head = [{"label": getattr(slots[index], "axis_label", "") or slots[index].label,
             "today": bool(getattr(slots[index], "today", False))} for index in shown]
    rows = []
    for item in series:
        cells = []
        for index in shown:
            p = item["points_map"].get(index)
            if p is None:
                cells.append({"empty": True})
                continue
            value = _point_text(p.value, kind, lang, scale_labels,
                                decimals=decimals or None) + ("%" if normalised else "")
            if kind == "yesno":
                value = f"{round(p.value)} %"
            cells.append({"value": value, "answers": _answers_text(p.n, t, lang),
                          "range": "" if kind == "yesno" else _range_text(p.lo, p.hi, p.n, kind, lang, t,
                                                                         normalised)})
        rows.append({"name": item["name"], "full": item.get("full") or item["name"],
                     "glyph": glyph(item["marker"], item["colour"],
                                                            dashed=item.get("dashed", False),
                                                            bars=item.get("bars", False),
                                                            hollow=item.get("hollow", False)),
                     "cells": cells})
    return {"head": head, "rows": rows, "row_title": row_title, "long": len(shown) > 6,
            "cols": len(shown)}


def not_in_average(ctx: Ctx, records: Sequence[D.AnswerRecord], slots: Sequence, stage_ids: set[int],
                   roles: Sequence[str], *, by: str = "role", codes: Mapping[int, str] | None = None) -> list[dict]:
    """Per period: "Can't assess" answers and expected-but-missing submissions per role."""
    t = ctx.t
    cant: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for record in records:
        if record.value != "na":
            continue
        index = D._slot_index(slots, record.day)
        if index is None:
            continue
        label = (codes or {}).get(record.question_id, "") if by == "question" else role_name(record.role, t)
        cant[index][label or role_name(record.role, t)] += 1
    out = []
    for index, slot in enumerate(slots):
        if getattr(slot, "future", False):
            continue
        missing = []
        # The current week counts only days that are already due (today is still open).
        last_due = min(slot.end, ctx.today - timedelta(days=1))
        for role in roles:
            if last_due < slot.start:
                break
            done, due = D.completion_total(ctx.units, stage_ids=stage_ids or None, roles={role},
                                           subject_ids=set(ctx.query.subjects) or None,
                                           date_from=slot.start, date_to=last_due)
            if due - done > 0:
                missing.append(f"{role_name(role, t)} · {due - done}")
        order = [role_name(role, t) for role in ROLES]
        cant_list = [f"{label} · {n}" for label, n in sorted(
            cant[index].items(), key=lambda kv: (order.index(kv[0]) if kv[0] in order else 9, kv[0]))]
        out.append({"label": getattr(slot, "axis_label", "") or slot.label,
                    "today": bool(getattr(slot, "today", False)),
                    "cant": cant_list, "missing": missing})
    return out


def linked_rows(ctx: Ctx, questions: Sequence[Question], records: Sequence[D.AnswerRecord], *,
                codes: Mapping[int, str] | None = None, prefix_code: bool = False) -> list[dict]:
    t, lang = ctx.t, ctx.lang
    counts: dict[int, int] = defaultdict(int)
    for record in records:
        if ctx.window.start <= record.day <= ctx.window.end and _numeric(record) is not None:
            counts[record.question_id] += 1
    rows = []
    for question in sorted(questions, key=lambda q: (
            min((D.ROLE_ORDER.get(r, 9) for r in (ctx.stage_roles.get(q.stage_id) or ["x"])), default=9),
            q.stage_id or 0, q.position, q.id)):
        roles = [role for role in (ctx.stage_roles.get(question.stage_id) or []) if role in ctx.scope_roles]
        if not roles:
            continue
        code, text = split_code(_label(question, lang))
        asked = ", ".join(role_name(role, t) for role in roles)
        if prefix_code:
            asked = f"{(codes or {}).get(question.id) or code} · {asked}".strip(" ·")
        rows.append({"asked": asked, "questionnaire": ctx.stage_titles.get(question.stage_id, ""),
                     "wording": text, "answers": counts.get(question.id, 0)})
    return rows


def _table_hint(ctx: Ctx, kind: str, questions: Sequence[Question], *, normalised: bool, long: bool,
                weekly: bool, unit: str = "") -> str:
    t, lang = ctx.t, ctx.lang
    per = t("r10t.per.week" if weekly else "r10t.per.month")
    that = t("r10t.that.week" if weekly else "r10t.that.month")
    if kind == "change":
        text = t("r10t.hint.change", per=per, that=that)
    elif kind == "yesno":
        text = t("r10t.hint.yesno", per=per)
    elif kind == "number":
        text = t("r10t.hint.number", per=per, unit=unit, that=that)
    elif normalised:
        text = t("r10t.hint.normalised", per=per, that=that)
    else:
        first = questions[0] if questions else None
        lo = int(first.min if first is not None and first.min is not None else 1)
        hi = int(first.max if first is not None and first.max is not None else 5)
        point_labels = _common_scale_labels([first] if first else [], lang)
        lo_label = point_labels.get(lo, "")
        hi_label = point_labels.get(hi, "")
        anchors = t("r10t.hint.anchors", lo=lo, lo_label=lo_label, hi=hi, hi_label=hi_label) \
            if lo_label and hi_label else ""
        text = t("r10t.hint.scale", per=per, lo=lo, hi=hi, anchors=anchors, that=that)
    if long:
        text += " " + t("r10t.hint.scroll")
    return text


def _kpis(ctx: Ctx, combined: dict[int, Point], records: Sequence[D.AnswerRecord], kind: str, direction: str,
          stage_ids: set[int], roles: Sequence[str], normalised: bool, decimals: int = 0,
          value_roles: Sequence[str] | None = None) -> list[dict]:
    """``value_roles``: the roles behind the average when it is fewer than the card's roles."""
    t, lang = ctx.t, ctx.lang
    occupied = sorted(combined)
    latest = combined[occupied[-1]] if occupied else None
    previous = combined[occupied[-2]] if len(occupied) > 1 else None
    unit = "%" if normalised else ""
    now_value = "—" if latest is None else (
        f"{round(latest.value)} %" if kind == "yesno" else fmt(latest.value, kind, lang, decimals=decimals or None) + unit)
    week = ctx.window.step == "week"
    slot = ctx.slots[occupied[-1]] if occupied else None
    prev_slot = ctx.slots[occupied[-2]] if len(occupied) > 1 else None
    caption = ""
    if slot is not None:
        caption = (t("r7e.week_of", date=datefmt.day(slot.start, t)) if week else
                   getattr(slot, "axis_label", "") or slot.label)
        named = roles if value_roles is None else value_roles
        if named:
            caption += " · " + scope_label(ctx, named)
    delta = None
    if latest is not None and previous is not None:
        delta = _q(latest.value - previous.value)
    tone = _semantic(delta, direction) if delta is not None else "flat"
    if delta is None:
        change_value = "—"
    elif abs(delta) < 1e-9:
        change_value = "→ 0"
    else:
        change_value = ("↑ " if delta > 0 else "↓ ") + (
            ("+" if delta > 0 else "−") + fmt(abs(delta), "duration", lang) if kind == "duration" else
            fmt(delta, "change", lang, signed=True) + unit)
    answers = sum(1 for record in records if ctx.window.start <= record.day <= ctx.window.end
                  and _numeric(record) is not None)
    # Completion counts the days already due (today is still open), like "Missing answers".
    done, due = D.completion_total(ctx.units, stage_ids=stage_ids or None, roles=set(roles) or None,
                                   subject_ids=set(ctx.query.subjects) or None,
                                   date_to=ctx.today - timedelta(days=1))
    return [
        {"label": t("r10t.kpi.now_change" if kind == "change" else "r10t.kpi.now_yes" if kind == "yesno"
                    else "r10t.kpi.now"), "value": now_value, "caption": caption, "tone": ""},
        {"label": t("r10t.kpi.vs_week" if week else "r10t.kpi.vs_period"), "value": change_value,
         "caption": (t("r7e.vs_week_of", date=datefmt.day(prev_slot.start, t)) if week and prev_slot
                     else t("r7e.vs_previous")),
         "tone": "up" if tone == "better" else "down" if tone == "worse" else ""},
        {"label": t("r7d.kpi_answers"), "value": str(answers), "caption": ctx.window.label, "tone": ""},
        {"label": t("r7d.kpi_completion"), "value": f"{round(100 * done / due) if due else 0} %",
         "caption": t("r7e.of_expected"), "tone": "warn" if due and done / due < .8 else ""},
    ]


def _latest_strip(series: list[dict], kind: str, direction: str, lang: str, normalised: bool,
                  bars: bool, decimals: int = 0) -> list[dict]:
    out = []
    for item in series:
        occupied = sorted(item["points_map"])
        if not occupied:
            continue
        last = item["points_map"][occupied[-1]]
        prev = item["points_map"][occupied[-2]] if len(occupied) > 1 else None
        delta = _q(_q(last.value) - _q(prev.value)) if prev is not None else None
        tone = _semantic(delta, direction) if delta is not None else "flat"
        out.append({"name": item["name"],
                    "glyph": glyph(item["marker"], item["colour"], dashed=item.get("dashed", False), bars=bars,
                                   hollow=item.get("hollow", False)),
                    "value": (f"{round(last.value)} %" if kind == "yesno" else
                              fmt(last.value, kind, lang, decimals=decimals or None) + ("%" if normalised else "")),
                    "delta": None if delta is None else (
                        "→ 0" if abs(delta) < 1e-9 else ("↑ " if delta > 0 else "↓ ") + fmt(abs(delta), "scale", lang)),
                    "tone": tone})
    return out


def _month_slots(ctx: Ctx) -> list:
    """Weekly slots folded into months (a week belongs to the month of its Thursday)."""
    months: dict[tuple[int, int], list] = {}
    for slot in ctx.slots:
        thursday = slot.start - timedelta(days=slot.start.weekday()) + timedelta(days=3)
        months.setdefault((thursday.year, thursday.month), []).append(slot)
    out = []
    for (year, month), slots in months.items():
        out.append(D.Slot(f"m:{year}-{month}", slots[0].start, slots[-1].end,
                          ctx.t(f"r9t.month_short.{month}"), today=any(s.today for s in slots),
                          future=all(s.future for s in slots),
                          axis_label=ctx.t(f"r9t.month_short.{month}")))
    return out


def _optional_bands(slots: Sequence) -> list[dict]:
    return D._optional_bands(slots)


def _sources_caption(ctx: Ctx, item: Item, roles: Sequence[str]) -> str:
    t = ctx.t
    stage_ids = list(dict.fromkeys(q.stage_id for q in item.questions))
    names = scope_label(ctx, roles)
    if item.kind == "question" and len(stage_ids) > 1:
        head = t("r10t.same_question", n=len(stage_ids))
    elif item.kind == "question":
        head = t("r10t.from_questionnaire", name=ctx.stage_titles.get(stage_ids[0], "") if stage_ids else "")
    else:
        from .routes_trends9 import _pl
        head = _pl(t, ctx.lang, "r10t.questions_in", len(item.questions))
    return " · ".join(part for part in (head, names, ctx.window.label) if part)


# ------------------------------------------------------------------ public: build the explorer

def card_controls(ctx: Ctx, card_id: str, view: str, views: Sequence[str], chart: str | None,
                  view_param: str, chart_param: str) -> dict:
    t = ctx.t
    return {"view": view, "views": [{"value": v, "label": t(f"r10t.view.{v}")} for v in views],
            "chart": chart, "charts": [{"value": v, "label": t(f"r10t.chart.{v}")} for v in ("lines", "bars")],
            "view_param": view_param, "chart_param": chart_param}


def item_view(ctx: Ctx, item: Item) -> str:
    q = ctx.query
    if item.kind == "question" and item.picked is not None:
        picked = q.chart_type_for(item.picked.id)
    else:
        picked = q.item_view_for(item.ident)
    allowed = item_views(ctx, item)
    if picked in allowed:
        return picked
    return q.view_as if q.view_as in allowed else "over_time"


def item_views(ctx: Ctx, item: Item) -> tuple[str, ...]:
    views = GROUP_VIEWS if item.kind != "question" else VIEWS_BY_KIND.get(
        "choice" if item.type_key == "choice" else item.link.kind if item.link else "scale", ("over_time",))
    if ctx.viewer_teacher:
        views = tuple(v for v in views if v != "gap")
    return views


def item_chart(ctx: Ctx, item: Item) -> str:
    picked = ctx.query.aggregate_chart_type_for(item_chart_id(item))
    if picked in D.CHART_SCALE:
        return picked
    if item.type_key == "change" or (item.link and item.link.kind == "yesno"):
        return "bars"
    return "lines"


def item_chart_id(item: Item) -> str:
    if item.kind == "question" and item.picked is not None:
        return f"q:{item.picked.id}"
    return item.ident


def item_records(ctx: Ctx, item: Item, records: Sequence[D.AnswerRecord] | None = None) -> list[D.AnswerRecord]:
    rows = ctx.scope_records if records is None else records
    if item.kind == "question" and item.link is not None:
        return [r for r in rows if r.indicator_key == item.link.key]
    ids = {q.id for q in item.questions}
    return [r for r in rows if r.question_id in ids]


def _lines_mode(ctx: Ctx, item: Item, records: Sequence[D.AnswerRecord]) -> tuple[str, bool]:
    lines = ctx.query.line_mode_for(item.ident)
    if lines not in ("role", "subject", "combined"):
        lines = "role"
    subjects_ok = any(r.role == TEACHER for r in records) and TEACHER in ctx.scope_roles
    if lines == "subject" and not subjects_ok:
        lines = "role"
    return lines, subjects_ok


def empty_reason(ctx: Ctx, item: Item, records: Sequence[D.AnswerRecord]) -> dict | None:
    """Why an item gives no chart, in the order role → type → period → respondent."""
    t = ctx.t
    if item.empty_reason:
        return item.empty_reason
    asked = asked_roles(ctx, item.questions)
    in_scope = [role for role in asked if role in ctx.scope_roles]
    if asked and not in_scope:
        window_rows = [r for r in ctx.all_records if r.question_id in {q.id for q in item.questions}
                       and ctx.window.start <= r.day <= ctx.window.end and r.role in asked
                       and _numeric(r) is not None]
        return {"code": "role", "asked": asked, "count": len(window_rows)}
    current = [r for r in records if ctx.window.start <= r.day <= ctx.window.end]
    if not current:
        if ctx.query.authors:
            return {"code": "respondent"}
        before = [r.day for r in records if r.day < ctx.window.start]
        return {"code": "period", "last": max(before) if before else None}
    return None


def explain_empty(ctx: Ctx, item: Item, reason: dict) -> dict:
    """Plain sentence + fix buttons for an empty item (26a, 26b)."""
    t, lang, urls = ctx.t, ctx.lang, ctx.urls
    code = reason["code"]
    name = item.title
    if code == "role":
        asked = reason["asked"]
        stages = [ctx.stage_titles.get(q.stage_id, "") for q in item.questions
                  if any(r in asked for r in (ctx.stage_roles.get(q.stage_id) or []))]
        add = urls["with_roles"](asked)
        actions = [{"label": t("r10t.empty.include", role=_join_names([role_name(r, t) for r in asked], t)),
                    "url": add, "primary": True},
                   {"label": t("r10t.empty.choose_other"), "url": urls["refine"], "primary": False}]
        lines = [{"html_parts": [("b", name), ("", t("r10t.empty.role_only_1")),
                                 ("b", _join_names([role_name(r, t) for r in asked], t)),
                                 ("", t("r10t.empty.role_only_2", questionnaires=", ".join(dict.fromkeys(stages)),
                                        roles=scope_label(ctx, ctx.scope_roles)))]}]
        if reason.get("count"):
            from .routes_trends9 import _pl
            when = (t("r10t.when.last4") if ctx.query.period == "4_weeks" else
                    t("r10t.when.range", period=ctx.window.label))
            lines.append({"text": _pl(t, lang, "r10t.empty.role_count", reason["count"],
                                      roles=_join_names([role_name(r, t) for r in asked], t), when=when)})
        return {"lines": lines, "actions": actions}
    if code == "type":
        types = reason.get("types") or {}
        atype = ctx.query.answer_type
        total = sum(types.values())
        actions = []
        if len(types) == 1:
            only = next(iter(types))
            text = (t("r10t.empty.type_only", type=type_label(only, t)) if total == 1 else
                    t("r10t.empty.type_all", n=total, type=type_label(only, t)))
            actions.append({"label": t("r10t.empty.show_type", type=type_label(only, t)),
                            "url": urls["with_type"](only), "primary": True})
        else:
            text = t("r10t.empty.type_mixed", types=", ".join(
                f"{type_label(k, t)} ({v})" for k, v in sorted(types.items(), key=lambda kv: type_order(kv[0]))))
        actions.append({"label": t("r10t.empty.all_types"), "url": urls["with_type"](""),
                        "primary": not actions})
        return {"lines": [{"html_parts": [("b", name), ("", t("r10t.empty.type_none", type=type_label(atype, t))),
                                          ("", " " + text)]}], "actions": actions}
    if code == "respondent":
        return {"lines": [{"text": t("r10t.empty.respondent", name=name)}],
                "actions": [{"label": t("r10t.empty.all_respondents"), "url": urls["without_authors"],
                             "primary": True}]}
    last = reason.get("last")
    lines = [{"text": t("r10t.empty.period", name=name, period=ctx.window.label)}]
    if last:
        lines.append({"text": t("r10t.empty.period_last", date=datefmt.day(last, t, year=True))})
    return {"lines": lines, "actions": [
        {"label": t("r10t.empty.all_dates"), "url": urls["with_period"]("all"), "primary": True},
        {"label": t("r10t.empty.questionnaire_period"), "url": urls["with_period"]("questionnaire"),
         "primary": False}]}


# Empty reasons with a fix of their own (include a role, change the type, all respondents); every
# other reason is "no answers in the period".
OWN_FIX_REASONS = ("role", "type", "respondent")


def _question_count(item: Item) -> int:
    """Questions an item stands for: a question card is its linked set (one question), a group or
    category card counts its distinct linked questions."""
    if item.kind == "question":
        return 1
    return len(item.questions) or 1


def period_notice_block(ctx: Ctx, items: Sequence[Item], empties: Sequence[tuple[Item, dict]], *,
                        every: bool) -> dict:
    """One notice for every selected item without answers in the period: the count of questions,
    "Show all dates" / "Show questionnaire period" once and the items in a collapsed list."""
    from .routes_trends9 import _pl
    t, lang, urls = ctx.t, ctx.lang, ctx.urls
    n = sum(_question_count(item) for item, _reason in empties)
    total = sum(_question_count(item) for item in items)
    if every:
        title = _pl(t, lang, "r10t.empty.period_all", n, period=ctx.window.label)
    else:
        title = _pl(t, lang, "r10t.empty.period_notice", n, total=total, period=ctx.window.label)
    rows = [{"name": item.title,
             "last": (t("r10t.empty.period_last", date=datefmt.day(reason["last"], t, year=True))
                      if reason.get("last") else "")} for item, reason in empties]
    return {"title": title, "rows": rows, "every": every, "actions": [
        {"label": t("r10t.empty.all_dates"), "url": urls["with_period"]("all"), "primary": True},
        {"label": t("r10t.empty.questionnaire_period"), "url": urls["with_period"]("questionnaire"),
         "primary": False}]}


def reason_notice_block(ctx: Ctx, items: Sequence[Item], empties: Sequence[tuple[Item, dict]], code: str, *,
                        every: bool) -> dict:
    """The same compact notice for items that give no chart for one shared reason (owner, 2026-12-07):
    wrong answer type, roles not in the view, or the chosen respondent did not answer.  One sentence with the
    count of questions, the fix once and the items in a collapsed list with what each of them is."""
    from .routes_trends9 import _pl
    t, lang, urls = ctx.t, ctx.lang, ctx.urls
    n = sum(_question_count(item) for item, _reason in empties)
    total = sum(_question_count(item) for item in items)
    rows: list[dict] = []
    if code == "type":
        atype = type_label(ctx.query.answer_type, t)
        title = (_pl(t, lang, "r10t.empty.type_all_notice", n, type=atype) if every else
                 _pl(t, lang, "r10t.empty.type_notice", n, total=total, type=atype))
        for item, reason in empties:
            types = reason.get("types") or {}
            rows.append({"name": item.title, "last": ", ".join(
                type_label(k, t) for k in sorted(types, key=type_order))})
        actions = [{"label": t("r10t.empty.all_types"), "url": urls["with_type"](""), "primary": True}]
    elif code == "role":
        roles = scope_label(ctx, ctx.scope_roles)
        title = (_pl(t, lang, "r10t.empty.role_all_notice", n, roles=roles) if every else
                 _pl(t, lang, "r10t.empty.role_notice", n, total=total, roles=roles))
        asked_all: list[str] = []
        for item, reason in empties:
            asked = list(reason.get("asked") or [])
            asked_all += [role for role in asked if role not in asked_all]
            rows.append({"name": item.title, "last": t("r10t.empty.asked_to", roles=_join_names(
                [role_name(r, t) for r in asked], t))})
        asked_all = [role for role in ROLES if role in asked_all]
        actions = [{"label": t("r10t.empty.include", role=_join_names([role_name(r, t) for r in asked_all], t)),
                    "url": urls["with_roles"](asked_all), "primary": True},
                   {"label": t("r10t.empty.choose_other"), "url": urls["refine"], "primary": False}]
    else:
        title = (_pl(t, lang, "r10t.empty.respondent_all_notice", n) if every else
                 _pl(t, lang, "r10t.empty.respondent_notice", n, total=total))
        rows = [{"name": item.title, "last": ""} for item, _reason in empties]
        actions = [{"label": t("r10t.empty.all_respondents"), "url": urls["without_authors"], "primary": True}]
    return {"title": title, "rows": rows, "every": every, "actions": actions, "code": code}


def _value_params(item: Item, records: Sequence[D.AnswerRecord]) -> tuple[str, float, float, bool, str, int]:
    """kind, lo, hi, raw-switch available, unit label, decimals."""
    kind = item.link.kind if item.kind == "question" and item.link else "scale"
    if kind in ("choice", "checks", "moment", "subject"):
        kind = "choice"
    ranges = {(q.min if q.min is not None else (-2 if q.type == "change" else 1),
               q.max if q.max is not None else (2 if q.type == "change" else 5)) for q in item.questions}
    unit = next((r.unit_label for r in records if r.unit_label), "")
    decimals = max((int(q.decimals or 0) for q in item.questions), default=0) if kind == "number" else 0
    if kind == "change":
        return kind, -2.0, 2.0, False, unit, 0
    if kind == "yesno":
        return kind, 0.0, 100.0, False, unit, 0
    if kind == "number":
        values = [v for r in records if (v := _numeric(r)) is not None]
        mins = [q.min for q in item.questions if q.min is not None]
        maxs = [q.max for q in item.questions if q.max is not None]
        lo = float(min(mins)) if mins else (min(values) if values else 0.0)
        hi = float(max(maxs)) if maxs else (max(values) if values else 1.0)
        if hi <= lo:
            hi = lo + 1
        ticks = D._nice_ticks(lo, hi)
        return kind, float(ticks[0]), float(ticks[-1]), False, unit, decimals
    if kind == "duration":
        values = [v for r in records if (v := _numeric(r)) is not None]
        # Owner, 2026-12-07: the axis follows the answers (sleep around 8 h is not squeezed into 0–24 h); one hour
        # of headroom each side, never outside 0–24 h; the question's own bounds only when there is no answer yet.
        if values:
            lo, hi = max(0.0, math.floor(min(values)) - 1.0), min(24.0, math.ceil(max(values)) + 1.0)
        else:
            mins = [q.min / 60 for q in item.questions if q.min is not None]
            maxs = [q.max / 60 for q in item.questions if q.max is not None]
            lo, hi = (float(min(mins)) if mins else 0.0), (float(max(maxs)) if maxs else 24.0)
        if hi <= lo:
            hi = lo + 1
        ticks = [t for t in D._nice_ticks(lo, hi) if 0.0 <= t <= 24.0] or [lo, hi]
        return kind, float(ticks[0]), float(ticks[-1]), False, "", 0
    lo, hi = (min(r[0] for r in ranges), max(r[1] for r in ranges)) if ranges else (1, 5)
    return kind, float(lo), float(hi), len(ranges) == 1, unit, 0


def over_time_card(ctx: Ctx, item: Item, records: Sequence[D.AnswerRecord], *, compact: bool,
                   number: int) -> dict:
    t, lang, q = ctx.t, ctx.lang, ctx.query
    kind, lo, hi, raw_ok, unit, decimals = _value_params(item, records)
    switch = weekly_switch(ctx, item.questions)
    records = weekly_shown(ctx, records)
    group = item.kind in ("group", "category")
    normalised = group and not (q.value_mode_for(item.ident) == "raw" and raw_ok)
    if group and not raw_ok:
        normalised = True
    if normalised:
        lo, hi = 0.0, 100.0
    lines, subjects_ok = _lines_mode(ctx, item, records)
    chart = item_chart(ctx, item)
    direction = _direction(records, item.questions, ctx)
    roles_present = [role for role in ROLES if any(r.role == role for r in records)]
    roles = [role for role in ctx.scope_roles if role in asked_roles(ctx, item.questions)] or roles_present
    window_records = [r for r in records if ctx.window.start <= r.day <= ctx.window.end]
    series = build_series(ctx, item, window_records, lines, normalised=normalised)
    value_labels = _common_scale_labels(item.questions, lang) if kind == "scale" and not normalised else {}
    _points_list(series, kind, lang, False, decimals, ctx.slots, value_labels)
    for s in series:
        s["bars"] = chart == "bars"
    # The "now" figure is one average: days only when there are any, otherwise the summaries.
    averaged = [s for s in series if not s["hollow"]] or series
    averaged_records = D.without_summaries(window_records)
    combined = equal_mean([s["points_map"] for s in averaged], averaged_records, ctx.slots,
                          normalised=normalised) \
        if not group else equal_mean([s["points_map"] for s in averaged], [], ctx.slots)
    percent = normalised or kind == "yesno"
    ticks = _ticks(lo, hi, "percent" if percent else kind)

    def label(it: dict, p: dict) -> str:
        rng = _range_text(p.get("lo"), p.get("hi"), p["n"], kind, lang, t, normalised)
        extra = f"n {p['n']}" + (f", {rng}" if rng else "")
        return f"{it['name']} · {_slot_name(ctx.slots, p['slot'])}: {p['label']}{'%' if percent else ''} ({extra})"

    spread = q.spread and kind != "yesno"
    optional = _optional_bands(ctx.slots)
    plots = {}
    sizes = ("compact",) if compact else ("wide", "narrow")
    by_month = None
    for size in sizes:
        use_slots, use_series, labels = ctx.slots, series, None
        if size in ("compact", "narrow") and kind == "change" and len(ctx.slots) > 8 and ctx.window.step == "week":
            use_slots = _month_slots(ctx)
            use_series = build_series(ctx, item, window_records, lines, normalised=normalised, slots=use_slots)
            _points_list(use_series, kind, lang, False, decimals, scale_labels=value_labels)
            by_month = True
        plots[size] = time_plot(use_series, use_slots, size=size, chart=chart, kind=kind, lo=lo, hi=hi,
                                ticks=ticks, tick_words=size == "wide" and kind == "change", percent=percent,
                                spread=spread, direction=direction, lang=lang, t=t, unit=unit,
                                optional=_optional_bands(use_slots) if use_slots is ctx.slots else (),
                                point_label=lambda it, p, s=use_slots: (
                                    f"{it['name']} · {_slot_name(s, p['slot'])}: {p['label']}"
                                    f"{'%' if percent else ''} (n {p['n']}"
                                    + (f", {_range_text(p.get('lo'), p.get('hi'), p['n'], kind, lang, t, normalised)}"
                                       if _range_text(p.get('lo'), p.get('hi'), p['n'], kind, lang, t, normalised) else "")
                                    + ")"))
    stage_ids = {question.stage_id for question in item.questions}
    weekly = ctx.window.step == "week"
    table = numbers_table(ctx, series, ctx.slots, kind, normalised=normalised,
                          row_title=t("r10t.row.subject" if lines == "subject" else
                                      "r10t.row.series" if lines == "combined" else "r10t.row.role"),
                          decimals=decimals, scale_labels=value_labels)
    linked = linked_rows(ctx, item.questions, records, prefix_code=group,
                         codes=ctx.urls.get("_codes", {}))
    card = {
        "type": "over_time", "id": f"dyn-{item.ident.replace(':', '-')}", "item": item.ident,
        "anchor": f"chart-{item.ident.replace(':', '-')}",
        "title": item.title, "kicker": t("r9t.chart_n", n=number) if compact else "",
        "caption": _sources_caption(ctx, item, roles),
        "compact_hint": " · ".join(part for part in (
            scope_label(ctx, roles), type_label(item.type_key, t) if item.type_key and not item.type_key.endswith("mixed")
            and not normalised else t("r10t.badge.normalised") if normalised else "",
            unit if kind == "number" else "",
            t("r10t.by_month_hint") if by_month else "") if part),
        "badge": card_badge(kind, item.type_key, direction, t, normalised=normalised, unit=unit),
        "controls": card_controls(ctx, item.ident, "over_time", item_views(ctx, item), chart,
                                  _view_param(item), f"atype[{item_chart_id(item)}]"),
        "lines": {"value": lines, "subjects": subjects_ok, "label": t("r10t.bars_label" if chart == "bars"
                                                                       else "r10t.lines_label")},
        "value_toggle": group, "value_mode": "normalised" if normalised else "raw", "raw_ok": raw_ok,
        "spread_toggle": kind != "yesno", "spread": spread, "weekly": switch,
        "kpis": [] if compact else _kpis(
            ctx, combined, records, kind, direction, stage_ids, roles, normalised, decimals,
            [role for role in roles if any(r.role == role for r in averaged_records)] if switch else None),
        "latest": [] if compact else _latest_strip(series, kind, direction, lang, normalised, chart == "bars",
                                                   decimals),
        "plots": plots, "chart": chart,
        "legend": [{"name": s["name"], "css": s["css"], "glyph": glyph(s["marker"], s["colour"],
                                                                        dashed=s.get("dashed", False),
                                                                        bars=chart == "bars",
                                                                        hollow=s["hollow"])} for s in series],
        "note": t("wk.trends.note") if switch else _note(ctx, kind, chart, spread, len(series), item, direction),
        "table": table, "table_hint": _table_hint(ctx, kind, item.questions, normalised=normalised,
                                                  long=table["long"], weekly=weekly, unit=unit),
        "na": not_in_average(ctx, records, ctx.slots, stage_ids, roles),
        "na_head": t("r10t.na.week" if weekly else "r10t.na.period"),
        "linked": linked, "linked_title": t("r10t.linked.title_group" if group else "r10t.linked.title"),
        "linked_first": t("r10t.linked.question_role" if group else "r10t.linked.asked_to"),
        "series": [{"key": s["key"], "name": s["name"], "points": s["points"]} for s in series],
        "kind": kind, "empty": not any(s["points"] for s in series), "compact": compact,
        "by_month": bool(by_month),
    }
    return card


def _view_param(item: Item) -> str:
    if item.kind == "question" and item.picked is not None:
        return f"type[{item.picked.id}]"
    return f"aview[{item.ident}]"


def _slot_name(slots: Sequence, index: int) -> str:
    slot = slots[index]
    return getattr(slot, "axis_label", "") or slot.label


def _note(ctx: Ctx, kind: str, chart: str, spread: bool, nseries: int, item: Item, direction: str) -> str:
    t = ctx.t
    parts = []
    if kind == "change" and chart == "bars":
        parts.append(t("r10t.note.change_bars"))
    elif nseries:
        parts.append(t("r10t.note.point"))
    if spread:
        week = ctx.window.step == "week"
        if nseries == 1 and chart == "lines":
            parts.append(t("r10t.note.band_week" if week else "r10t.note.band_period"))
        else:
            parts.append(t("r10t.note.whisker_week" if week else "r10t.note.whisker_period"))
    return " ".join(parts)


# ------------------------------------------------------------------ Differences between roles

def differences_card(ctx: Ctx, item: Item, records: Sequence[D.AnswerRecord], *, compact: bool,
                     number: int) -> dict:
    t, lang = ctx.t, ctx.lang
    kind, lo, hi, raw_ok, unit, decimals = _value_params(item, records)
    group = item.kind in ("group", "category")
    normalised = group and not (ctx.query.value_mode_for(item.ident) == "raw" and raw_ok)
    if normalised:
        lo, hi = 0.0, 100.0
    asked = asked_roles(ctx, item.questions)
    roles_title = _join_names([role_name(r, t) for r in [r for r in asked if r in ctx.scope_roles] or asked], t)
    base = {"type": "gap", "id": f"dyn-{item.ident.replace(':', '-')}", "item": item.ident, "number": number,
            "anchor": f"chart-{item.ident.replace(':', '-')}", "kicker": item.title,
            "title": t("r10t.gap.title", roles=roles_title), "compact": compact,
            "controls": card_controls(ctx, item.ident, "gap", item_views(ctx, item), None, _view_param(item),
                                      f"atype[{item_chart_id(item)}]"),
            "badge": card_badge(kind, item.type_key, _direction(records, item.questions, ctx), t,
                                normalised=normalised, unit=unit), "kind": kind}
    if len(asked) < 2:
        stages = ", ".join(dict.fromkeys(ctx.stage_titles.get(q.stage_id, "") for q in item.questions))
        base.update(title=t("r10t.gap.nothing_title"),
                    kicker=f"{item.title} · {t('r10t.view.gap')}",
                    nothing={"parts": [("b", item.title), ("", t("r10t.gap.asked_only_1")),
                                       ("b", _join_names([role_name(r, t) for r in asked], t)),
                                       ("", f" ({stages}).")],
                             "hint": t("r10t.gap.asked_only_hint"),
                             "actions": [{"label": t("r10t.gap.show_over_time"),
                                          "url": ctx.urls["with_view"](item, "over_time"), "primary": True}]
                             + ([{"label": t("r10t.gap.link_similar"), "url": ctx.urls["link_url"](item),
                                  "primary": False}] if ctx.urls.get("link_url") and item.picked else [])})
        return base
    in_scope = [role for role in asked if role in ctx.scope_roles]
    if len(in_scope) < 2:
        base.update(nothing={"parts": [("", t("r10t.gap.pick_two"))], "hint": "",
                             "actions": [{"label": t("r10t.gap.include_all"),
                                          "url": ctx.urls["with_roles"](asked), "primary": True}]})
        return base
    window_records = [r for r in D.weekly_records(records, "both", ctx.window.step)
                      if ctx.window.start <= r.day <= ctx.window.end and r.role in in_scope]
    series = build_series(ctx, item, window_records, "role", normalised=normalised)
    threshold = NOTICEABLE_SHARE * (hi - lo)
    periods = []
    for index, slot in enumerate(ctx.slots):
        values = [(s, s["points_map"][index]) for s in series if index in s["points_map"]]
        if not values:
            periods.append(None)
            continue
        vals = [_q(p.value) for _s, p in values]
        diff = _q(max(vals) - min(vals)) if len(values) > 1 else None
        top = [s["name"] for s, p in values if _q(p.value) == max(vals)]
        bottom = [s["name"] for s, p in values if _q(p.value) == min(vals)]
        periods.append({"index": index, "values": values, "diff": diff,
                        "big": diff is not None and diff >= threshold - 1e-9,
                        "top": top, "bottom": bottom})
    real = [p for p in periods if p and p["diff"] is not None]
    summary = None
    if real:
        best = max(real, key=lambda p: (p["diff"], p["index"]))
        pair = [(s, p) for s, p in best["values"] if s["name"] in (best["top"][0], best["bottom"][-1])]
        hi_s = next(s for s, p in best["values"] if s["name"] == best["top"][0])
        lo_s = next(s for s, p in best["values"] if s["name"] == best["bottom"][-1])
        hi_v = fmt(hi_s["points_map"][best["index"]].value, kind, lang)
        lo_v = fmt(lo_s["points_map"][best["index"]].value, kind, lang)
        others = [p["diff"] for p in real if p is not best]
        apart = _apart(best["diff"], normalised, t, lang)
        summary = {"head": t("r10t.gap.biggest", period=_slot_name(ctx.slots, best["index"])),
                   "text": t("r10t.gap.biggest_text", hi=hi_s["name"], hi_v=hi_v, lo=lo_s["name"], lo_v=lo_v,
                             apart=apart)
                   + ((" " + t("r10t.gap.others_week" if ctx.window.step == "week" else "r10t.gap.others_period",
                                within=fmt(max(others), "scale", lang) + (" %" if normalised else "")))
                      if others else "")}
    plots = {}
    for size in (("narrow",) if compact else ("wide", "narrow")):
        plots[size] = _gap_plot(ctx, series, periods, size, lo, hi, kind, normalised, lang, t)
    shown_idx = {i for i, slot in enumerate(ctx.slots) if not getattr(slot, "future", False)}
    table_rows = []
    for s in series:
        cells = []
        for index in sorted(shown_idx):
            p = s["points_map"].get(index)
            cells.append({"empty": True} if p is None else {
                "value": fmt(p.value, kind, lang) + ("%" if normalised else ""), "n": p.n,
                "few": p.n < MIN_ANSWERS,
                "answers": _answers_text(p.n, t, lang) + (" · " + t("r10t.few") if p.n < MIN_ANSWERS else "")})
        table_rows.append({"name": s["name"], "glyph": glyph(s["marker"], s["colour"], dashed=s["dashed"]),
                           "cells": cells})
    diff_cells = []
    for p in periods:
        if not p or p["diff"] is None:
            diff_cells.append({"empty": True})
            continue
        diff_cells.append({"value": fmt(p["diff"], "scale", lang) + ("%" if normalised else ""), "big": p["big"],
                           "top": t("r10t.gap.highest", names=", ".join(p["top"])),
                           "bottom": t("r10t.gap.lowest", names=", ".join(p["bottom"]))})
    weekly = ctx.window.step == "week"
    base.update({
        "caption": " · ".join(x for x in (_sources_caption(ctx, item, []), ) if x),
        "summary": summary, "plots": plots,
        "legend": [{"name": s["name"], "glyph": glyph(s["marker"], s["colour"], dashed=s["dashed"])} for s in series],
        "note": t("r10t.gap.note", threshold=_amount(threshold, normalised, t, lang)),
        "table": {"head": [{"label": _slot_name(ctx.slots, i), "today": bool(getattr(s, "today", False))}
                           for i, s in enumerate(ctx.slots) if i in shown_idx], "rows": table_rows,
                  "diff": [c for i, c in enumerate(diff_cells) if i in shown_idx],
                  "row_title": t("r10t.row.role"), "long": len(shown_idx) > 6, "cols": len(shown_idx)},
        "table_hint": t("r10t.gap.hint", per=t("r10t.per.week" if weekly else "r10t.per.month"),
                        scale=_scale_words(item, normalised, t), threshold=_amount(threshold, normalised, t, lang)),
        "empty": not real and not any(p for p in periods),
        "series": [{"key": s["key"], "name": s["name"], "points": [
            {"slot": i, "label": fmt(p.value, kind, lang), "n": p.n, "date": _slot_name(ctx.slots, i)}
            for i, p in sorted(s["points_map"].items())]} for s in series],
    })
    return base


def _scale_words(item: Item, normalised: bool, t) -> str:
    if normalised:
        return t("r10t.scale_words.percent")
    first = item.questions[0] if item.questions else None
    if first is not None and first.type == "change":
        return t("r10t.scale_words.change")
    lo = int(first.min if first is not None and first.min is not None else 1)
    hi = int(first.max if first is not None and first.max is not None else 5)
    return t("r10t.scale_words.scale", lo=lo, hi=hi)


def _amount(value: float, normalised: bool, t, lang: str) -> str:
    """"1 point", "0.8 points", "25 %"."""
    if normalised:
        return t("r10t.gap.amount_percent", n=fmt(value, "scale", lang))
    key = "r10t.gap.amount_one" if abs(_q(value) - 1) < 1e-9 else "r10t.gap.amount_many"
    return t(key, n=fmt(value, "scale", lang))


def _apart(value: float, normalised: bool, t, lang: str) -> str:
    return t("r10t.gap.apart", amount=_amount(value, normalised, t, lang))


def _gap_plot(ctx: Ctx, series: list[dict], periods: list, size: str, lo: float, hi: float, kind: str,
              normalised: bool, lang: str, t) -> dict:
    geo = dict(GEOMETRY["wide" if size == "wide" else "narrow"])
    if size == "wide":
        geo["R"] = 700
    n = max(len(ctx.slots), 1)
    step = (geo["R"] - geo["L"]) / n
    span = max(hi - lo, 0.1)
    plot_h = geo["B"] - geo["T"]
    barw = 40 if size == "wide" else 26
    off = 11 if size == "wide" else 7
    r = 5.5 if size == "wide" else 4.5
    sq = 10 if size == "wide" else 8

    def x(i):
        return geo["L"] + (i + 0.5) * step

    def y(v):
        return round(geo["B"] - (v - lo) * plot_h / span, 1)

    out = {"geo": geo, "grid": [], "ticks": [], "bars": [], "markers": []}
    for value in _ticks(lo, hi, "percent" if normalised else kind):
        out["grid"].append({"x1": geo["L"], "x2": geo["R"], "y": y(value)})
        out["ticks"].append({"x": geo["L"] - 8, "y": round(y(value) + 4, 1),
                             "text": _tick_text(value, kind, lang, t, words=False, percent=normalised, unit="")})
    count = len(series)
    for p in periods:
        if not p:
            continue
        cx = x(p["index"])
        ys = [y(pt.value) for _s, pt in p["values"]]
        if p["diff"] is not None:
            top, bottom = min(ys) - 7, max(ys) + 7
            out["bars"].append({"x": round(cx - barw / 2, 1), "y": round(top, 1), "w": barw,
                                "h": round(bottom - top, 1), "big": p["big"],
                                "lx": round(cx + barw / 2 + 6, 1), "ly": round((top + bottom) / 2 + 4, 1),
                                "label": fmt(p["diff"], "scale", lang) + ("%" if normalised else "")})
        for s, pt in p["values"]:
            mx = round(cx + (s["index"] - (count - 1) / 2) * off, 1)
            out["markers"].append({"x": mx, "y": y(pt.value), "marker": s["marker"], "colour": s["colour"],
                                   "few": pt.n < MIN_ANSWERS, "r": r, "sq": sq,
                                   "title": f"{s['name']} · {_slot_name(ctx.slots, p['index'])}: "
                                            f"{fmt(pt.value, kind, lang)}{'%' if normalised else ''} "
                                            f"({_answers_text(pt.n, t, lang)})"})
    out["x_labels"] = _x_labels(ctx.slots, geo, t, x_of=lambda i: round(x(i), 1))
    return out


# ------------------------------------------------------------------ Compare two periods

def period_presets(ctx: Ctx) -> list[dict]:
    t, today, project = ctx.t, ctx.today, ctx.project
    cal = calendar_for(ctx.db, project)
    presets = []
    for holiday in sorted(cal.vacations, key=lambda h: h.start):
        if project.start_date and holiday.end < project.start_date:
            continue
        if holiday.start > today:
            continue
        name = (holiday.name or {}).get(ctx.lang) or (holiday.name or {}).get("fr") or t("r7e.holidays")
        before_end = holiday.start - timedelta(days=1)
        presets.append({"value": f"before:{holiday.id}", "label": t("r7e.before_named", name=name),
                        "start": before_end - timedelta(days=27), "end": before_end, "holiday_end": holiday.end})
        after_start = holiday.end + timedelta(days=1)
        while after_start.weekday() >= 5:          # whole school weeks: start on the Monday
            after_start += timedelta(days=1)
        if after_start <= today:
            presets.append({"value": f"after:{holiday.id}", "label": t("r7e.after_named", name=name),
                            "start": after_start, "end": min(today, after_start + timedelta(days=27)),
                            "holiday_end": holiday.end})
    start = project.start_date or ctx.window.start
    presets.append({"value": "first4", "label": t("r10t.period.first4"), "start": start,
                    "end": min(today, start + timedelta(days=27))})
    this_monday = today - timedelta(days=today.weekday())
    last4_start = this_monday - timedelta(days=21)
    presets.append({"value": "prev4", "label": t("r10t.period.prev4"), "start": last4_start - timedelta(days=28),
                    "end": last4_start - timedelta(days=1)})
    presets.append({"value": "last4", "label": t("r10t.period.last4"), "start": last4_start, "end": today})
    stages = [s for s in D.live_stages(project) if s.start_date]
    sequential = len(stages) > 1 and all(
        (a.end_date or today) < b.start_date for a, b in zip(sorted(stages, key=lambda s: s.start_date),
                                                            sorted(stages, key=lambda s: s.start_date)[1:]))
    if sequential:
        for stage in stages:
            presets.append({"value": f"q:{stage.id}", "label": C.stage_title(stage, ctx.lang),
                            "start": stage.start_date, "end": min(stage.end_date or today, today)})
    presets.append({"value": "custom", "label": t("r10t.period.custom"), "start": None, "end": None})
    return presets


def resolve_periods(ctx: Ctx) -> tuple[dict, dict, list[dict]]:
    q = ctx.query
    presets = period_presets(ctx)
    by_value = {p["value"]: p for p in presets}
    holidays = [p for p in presets if p["value"].startswith("after:")]
    if holidays:
        last_after = holidays[-1]
        default_a = by_value.get("before:" + last_after["value"].split(":", 1)[1])
        default_b = last_after
    else:
        default_a, default_b = by_value["prev4"], by_value["last4"]

    def pick(raw: str, start: date | None, end: date | None, default: dict) -> dict:
        if not raw and start and end:
            raw = "custom"
        if raw == "custom":
            s, e = start or default["start"], end or default["end"]
            if s and e and s > e:
                s, e = e, s
            return {"value": "custom", "label": ctx.t("r10t.period.custom"), "start": s, "end": e}
        chosen = by_value.get(raw)
        if chosen is None or chosen["value"] == "custom":
            chosen = default
        return dict(chosen)

    a = pick(q.a, q.a_from, q.a_to, default_a)
    b = pick(q.b, q.b_from, q.b_to, default_b)
    # A plain a_from/a_to URL that equals a preset shows that preset's name.
    for period in (a, b):
        if period["value"] == "custom":
            same = next((p for p in presets if p["value"] != "custom" and p["start"] == period["start"]
                         and p["end"] == period["end"]), None)
            if same is not None and not ((period is a and q.a == "custom") or (period is b and q.b == "custom")):
                period.update(value=same["value"], label=same["label"])
    for period in (a, b):
        period["dates"] = datefmt.range_(period["start"], period["end"], ctx.t) if period["start"] else ""
        period["days"] = (period["end"] - period["start"]).days + 1 if period["start"] else 0
    return a, b, presets


def periods_card(ctx: Ctx, item: Item, records: Sequence[D.AnswerRecord], *, compact: bool, number: int) -> dict:
    t, lang = ctx.t, ctx.lang
    kind, lo, hi, raw_ok, unit, decimals = _value_params(item, records)
    group = item.kind in ("group", "category")
    normalised = group and not (ctx.query.value_mode_for(item.ident) == "raw" and raw_ok)
    if normalised:
        lo, hi = 0.0, 100.0
    direction = _direction(records, item.questions, ctx)
    a, b, presets = resolve_periods(ctx)
    asked = asked_roles(ctx, item.questions)
    roles = [role for role in asked if role in ctx.scope_roles]
    no_clear = NO_CLEAR_SHARE * (hi - lo)

    def stats(role: str | None, period: dict) -> tuple[float | None, int]:
        rows = [r for r in records if (role is None or r.role == role)
                and period["start"] and period["start"] <= r.day <= period["end"]]
        if group:
            pts = group_points(rows, [D.Slot("p", period["start"], period["end"], "")], normalised=normalised) \
                if period["start"] else {}
            p = pts.get(0)
            return (p.value, p.n) if p else (None, 0)
        pairs = [(r, v) for r in rows if (v := _numeric(r)) is not None]
        return (_mean(pairs), len(pairs)) if pairs else (None, 0)

    rows = []
    for role in roles:
        av, an = stats(role, a)
        bv, bn = stats(role, b)
        rows.append(_period_row(role_name(role, t), role, av, an, bv, bn, kind, direction, no_clear, lang, t,
                                normalised))
    usable = [row for row in rows if row["ok"]]
    if usable:
        av = _q(sum(_q(row["a"]) for row in usable) / len(usable))
        bv = _q(sum(_q(row["b"]) for row in usable) / len(usable))
        all_row = _period_row(t("r10t.lines.all_roles"), None, av, sum(r["an"] for r in usable), bv,
                              sum(r["bn"] for r in usable), kind, direction, no_clear, lang, t, normalised,
                              force_ok=True)
        if len(usable) < len(rows):
            all_row["sub"] = t("r10t.periods.only", roles=_join_names([r["name"] for r in usable], t))
            all_row["partial"] = True
        else:
            all_row["sub"] = t("r10t.periods.equal")
    else:
        all_row = _period_row(t("r10t.lines.all_roles"), None, None, 0, None, 0, kind, direction, no_clear,
                              lang, t, normalised)
        all_row["sub"] = ""
    notices = []
    for period, which, other in ((a, "A", "b"), (b, "B", "a")):
        few = [row for row in rows if (row["an"] if which == "A" else row["bn"]) < MIN_ANSWERS]
        total = sum((row["an"] if which == "A" else row["bn"]) for row in rows)
        if not period["start"]:
            continue
        if total == 0:
            notices.append({"strong": t("r10t.periods.no_answers", period=period["label"]), "text": "",
                            "action": _period_fix(ctx, which, a, b)})
            continue
        short = period["days"] < 7
        if short or few:
            strong = (t("r10t.periods.short_few", which=which, days=period["days"]) if short and few else
                      t("r10t.periods.short", which=which, days=period["days"]) if short else
                      t("r10t.periods.few", which=which))
            text = " ".join(t("r10t.periods.few_role", role=row["name"],
                              n=(row["an"] if which == "A" else row["bn"]), min=MIN_ANSWERS) for row in few)
            notices.append({"strong": strong, "text": text, "action": _period_fix(ctx, which, a, b)})
    plots = {}
    for size in (("narrow",) if compact else ("wide", "narrow")):
        plots[size] = _periods_plot(rows, all_row, size, lo, hi, kind, normalised, lang, t, a, b)
    caption = _sources_caption(ctx, item, roles).replace(" · " + ctx.window.label, "")
    return {"type": "before_after", "id": f"dyn-{item.ident.replace(':', '-')}", "item": item.ident, "number": number,
            "anchor": f"chart-{item.ident.replace(':', '-')}", "kicker": item.title,
            "title": t("r10t.periods.title"), "caption": caption, "compact": compact,
            "badge": card_badge(kind, item.type_key, direction, t, normalised=normalised, unit=unit),
            "controls": card_controls(ctx, item.ident, "before_after", item_views(ctx, item), None,
                                      _view_param(item), f"atype[{item_chart_id(item)}]"),
            "a": a, "b": b, "presets": presets, "rows": rows, "all": all_row, "notices": notices, "plots": plots,
            "hint": t("r10t.periods.hint", scale=_scale_words(item, normalised, t),
                      clear=fmt(no_clear, "scale", lang) + ("%" if normalised else ""), min=MIN_ANSWERS),
            "kind": kind, "empty": not rows,
            "series": [{"key": row["role"] or "all", "name": row["name"], "points": []} for row in rows]}


def _period_fix(ctx: Ctx, which: str, a: dict, b: dict) -> dict | None:
    t = ctx.t
    if which == "B" and b["value"] != "last4":
        return {"label": t("r10t.periods.use_last4_b"), "url": ctx.urls["with_periods"](b="last4")}
    if which == "A" and a["value"] != "prev4":
        return {"label": t("r10t.periods.use_prev4_a"), "url": ctx.urls["with_periods"](a="prev4")}
    return None


def _period_row(name: str, role: str | None, av, an, bv, bn, kind: str, direction: str, no_clear: float,
                lang: str, t, normalised: bool, force_ok: bool = False) -> dict:
    ok = force_ok or (an >= MIN_ANSWERS and bn >= MIN_ANSWERS)
    change = _q(_q(bv) - _q(av)) if av is not None and bv is not None else None
    if change is None:
        verdict, tone = (t("r10t.periods.no_data"), "flat")
    elif not ok:
        verdict, tone = t("r10t.periods.too_few"), "flat"
    elif abs(change) < no_clear - 1e-9:
        verdict, tone = t("r10t.periods.no_clear"), "flat"
    else:
        sem = _semantic(change, direction)
        verdict = t("r10t.periods.better") if sem == "better" else t("r10t.periods.worse") if sem == "worse" \
            else t("r10t.periods.changed")
        tone = "up" if sem == "better" else "down" if sem == "worse" else "flat"
    unit = "%" if normalised else ""
    return {"name": name, "role": role, "a": av, "b": bv, "an": an, "bn": bn, "ok": ok and change is not None,
            "a_label": fmt(av, kind, lang) + (unit if av is not None else ""),
            "b_label": fmt(bv, kind, lang) + (unit if bv is not None else ""),
            "change": change, "change_label": fmt(change, "change", lang) + (unit if change is not None else ""),
            "verdict": verdict, "tone": tone,
            "short_verdict": (f"{fmt(change, 'change', lang)}{unit} · {verdict}" if ok and change is not None
                              and tone != "flat" else verdict if ok or change is None
                              else t("r10t.periods.too_few_short")),
            "colour": ROLE_COLOUR.get(role, 10) if role else 10,
            "glyph": glyph(ROLE_MARKER.get(role, "circle"), ROLE_COLOUR.get(role, 10), dashed=role == PARENT)
            if role else None,
            "a_answers": _answers_text(an, t, lang) + (" · " + t("r10t.few") if role and an < MIN_ANSWERS else ""),
            "b_answers": _answers_text(bn, t, lang) + (" · " + t("r10t.few") if role and bn < MIN_ANSWERS else "")}


def _periods_plot(rows: list[dict], all_row: dict, size: str, lo: float, hi: float, kind: str,
                  normalised: bool, lang: str, t, a: dict, b: dict) -> dict:
    wide = size == "wide"
    if wide:
        W, x0, x1, first, step = 1080, 190.0, 860.0, 57.0, 46.0
    else:
        W, x0, x1, first, step = 400, 12.0, 300.0, 72.0, 62.0
    span = max(hi - lo, 0.1)

    def x(v):
        return round(x0 + (v - lo) * (x1 - x0) / span, 1)

    entries = []
    yy = first
    for row in rows:
        entries.append((row, yy))
        yy += step
    sep = yy - step + (23 if wide else 31)
    all_y = sep + (25 if wide else 31)
    entries.append((all_row, all_y))
    height = all_y + (29 if wide else 30) + (12 if all_row.get("sub") and wide else 0)
    out = {"W": W, "H": round(height), "grid": [], "rows": [], "sep": {"x2": W - 8, "y": sep}}
    ticks = _ticks(lo, hi, "percent" if normalised else kind)
    for value in ticks:
        out["grid"].append({"x": x(value), "y2": round(height - 4), "text": _tick_text(
            value, kind, lang, t, words=False, percent=normalised, unit="")})
    for row, y in entries:
        item = {"name": row["name"], "sub": row.get("sub", "") if row.get("partial") else "",
                "colour": row["colour"],
                "ny": round(y + 4 if wide else y - 18, 1), "y": y, "verdict": row["short_verdict"],
                "tone": row["tone"], "vx": W - 8, "vy": round(y + 4, 1)}
        if row["a"] is not None:
            item["ax"] = x(row["a"])
            item["a_label"] = row["a_label"]
        if row["b"] is not None:
            item["bx"] = x(row["b"])
            item["b_label"] = row["b_label"]
        if row["a"] is not None and row["b"] is not None:
            forward = row["b"] >= row["a"]
            mid = (item["ax"] + item["bx"]) / 2
            d = 3 if forward else -3
            item["arrow"] = f"M {mid - d:.1f} {y - 5:.1f} L {mid + d:.1f} {y:.1f} L {mid - d:.1f} {y + 5:.1f}" \
                if abs(item["bx"] - item["ax"]) > 14 else ""
            item["a_anchor"] = "end" if forward else "start"
            item["b_anchor"] = "start" if forward else "end"
            item["alx"] = round(item["ax"] - 9 if forward else item["ax"] + 9, 1)
            item["blx"] = round(item["bx"] + 9 if forward else item["bx"] - 9, 1)
        elif row["a"] is not None:
            item["a_anchor"], item["alx"] = "end", round(item["ax"] - 9, 1)
        elif row["b"] is not None:
            item["b_anchor"], item["blx"] = "start", round(item["bx"] + 9, 1)
        item["titles"] = (f"{a['label']}: {row['a_label']}", f"{b['label']}: {row['b_label']}")
        out["rows"].append(item)
    return out


# ------------------------------------------------------------------ "On one chart"

def compatibility(items: Sequence[Item]) -> tuple[bool, dict[str, list[Item]]]:
    kinds: dict[str, list[Item]] = defaultdict(list)
    for item in items:
        key = item.type_key
        if item.kind != "question" and key.startswith("scale"):
            key = "scale"
        if key.startswith("scale_"):
            key = "scale"
        if item.link is not None and item.link.kind == "number":
            unit = item.link.first.unit_key or ""
            key = f"number:{unit}"
        kinds[key].append(item)
    ok = len(kinds) == 1 and not any(k in ("choice", "matrix") for k in kinds)
    return ok, kinds


def kind_label(key: str, items: Sequence[Item], ctx: Ctx) -> str:
    t = ctx.t
    if key == "scale":
        keys = {i.type_key for i in items if i.type_key.startswith("scale_")}
        return type_label(next(iter(keys)), t) if len(keys) == 1 else t("r10t.type.scale_any")
    if key.startswith("number:"):
        unit = next((r.unit_label for r in ctx.scope_records if r.unit_key == key[7:] and r.unit_label), "")
        return t("r10t.badge.number", unit=unit) if unit else t("r10t.type.number")
    return type_label(key, t)


def one_chart_card(ctx: Ctx, items: Sequence[Item]) -> dict:
    t, lang = ctx.t, ctx.lang
    all_rows = []
    per_item = []
    ranges = set()
    for item in items:
        recs = item_records(ctx, item)
        all_rows.append(recs)
        ranges |= {(q.min, q.max) for q in item.questions if q.type == "scale"}
    first = items[0]
    kind, lo, hi, _raw, unit, decimals = _value_params(first, all_rows[0])
    group_any = any(i.kind != "question" for i in items)
    normalised = kind == "scale" and (len(ranges) > 1 or (group_any and ctx.query.value_mode != "raw"))
    if normalised:
        lo, hi = 0.0, 100.0
    elif kind == "scale" and ranges:
        lo = float(min(r[0] if r[0] is not None else 1 for r in ranges))
        hi = float(max(r[1] if r[1] is not None else 5 for r in ranges))
    roles = [r for r in ctx.scope_roles if any(r in asked_roles(ctx, i.questions) for i in items)]
    chart = ctx.query.aggregate_chart_type_for("one:selection") or ("bars" if kind == "change" else "lines")
    series = []
    codes = []
    combined_records = []
    switch = weekly_switch(ctx, [q for item in items for q in item.questions])
    all_rows = [weekly_shown(ctx, recs) for recs in all_rows]
    lines = []
    for hollow in (False, True):         # the lines of the days first, then those of the week summaries
        for position, (item, recs) in enumerate(zip(items, all_rows)):
            part = [r for r in recs if (r.weekly_scope == W.SCOPE_WEEK) == hollow]
            if part or not (hollow or recs):
                lines.append((position, item, part, hollow))
    for index, (position, item, recs, hollow) in enumerate(lines):
        window = [r for r in recs if ctx.window.start <= r.day <= ctx.window.end]
        combined_records.extend(window)
        by_role = build_series(ctx, item, window, "role", normalised=normalised)
        if item.kind == "question":
            mean = equal_mean([s["points_map"] for s in by_role], window, ctx.slots, normalised=normalised)
        else:
            mean = equal_mean([s["points_map"] for s in by_role], [], ctx.slots)
            for i, p in mean.items():
                gp = group_points(window, ctx.slots, normalised=normalised).get(i)
                if gp:
                    p.lo, p.hi = gp.lo, gp.hi
        code = item.code or item.title
        codes.append(code)
        name = item.title
        if hollow:
            code, name = (t("wk.trends.series", name=text) for text in (code, name))
        series.append({"key": f"item:{item.ident}" + (D.WEEK_SERIES if hollow else ""), "name": name,
                       "short": code, "hollow": hollow,
                       "colour": ITEM_COLOURS[position % len(ITEM_COLOURS)], "marker": "circle", "dashed": False,
                       "index": index, "points_map": mean, "css": f"s{index + 1}"})
    shorts = [s["short"] for s in series]
    if len(set(shorts)) < len(shorts):
        # Codes are per questionnaire: two different questions can share one ("A.1.1").  Then the
        # end labels and table rows use the (shortened) wording instead.
        for s in series:
            s["short"] = s["name"] if len(s["name"]) <= 32 else s["name"][:31].rstrip() + "…"
            s["end_code"] = ""
    value_labels = _common_scale_labels([q for selected in items for q in selected.questions], lang) \
        if kind == "scale" and not normalised else {}
    _points_list(series, kind, lang, normalised, decimals, ctx.slots, value_labels)
    for s in series:
        if s["points"]:
            code = s.get("end_code", s["short"])
            s["end_text"] = f"{s['points'][-1]['label']}{'%' if normalised else ''} {code}".strip()
    direction = _direction([r for rows in all_rows for r in rows], [q for i in items for q in i.questions], ctx)
    percent = normalised
    spread = ctx.query.spread and kind != "yesno"
    plots = {}
    for size in ("wide", "narrow"):
        plots[size] = time_plot(series, ctx.slots, size=size, chart=chart, kind=kind, lo=lo, hi=hi,
                                ticks=_ticks(lo, hi, "percent" if percent else kind),
                                tick_words=size == "wide" and kind == "change", percent=percent, spread=spread,
                                direction=direction, lang=lang, t=t, unit=unit, optional=_optional_bands(ctx.slots),
                                point_label=lambda it, p: f"{it['name']} · {_slot_name(ctx.slots, p['slot'])}: "
                                                          f"{p['label']}{'%' if percent else ''} (n {p['n']})",
                                right=690 if size == "wide" else None)   # room for "3.6 B.2.2" end labels
        if size == "wide":
            labelled = [s for s in series if not s["hollow"] and s["points"]] or series
            plots[size]["end_labels"] = _end_labels(labelled, lambda i: round(
                plots[size]["geo"]["L"] + (i + 0.5) * (plots[size]["geo"]["R"] - plots[size]["geo"]["L"])
                / max(len(ctx.slots), 1), 1), lambda v: round(
                plots[size]["geo"]["B"] - (v - lo) * (plots[size]["geo"]["B"] - plots[size]["geo"]["T"])
                / max(hi - lo, .1), 1), plots[size]["geo"], len(labelled), spread, percent)
    role_words = _join_names([role_name(r, t) for r in roles], t)
    stage_ids = {q.stage_id for i in items for q in i.questions}
    from .routes_trends9 import _pl
    title = (_pl(t, lang, "r10t.one.title_avg", len(items), roles=", ".join(role_name(r, t) for r in roles))
             if len(roles) > 1 else _pl(t, lang, "r10t.one.title_role", len(items),
                                        roles=role_words))
    table = numbers_table(ctx, [dict(s, name=s["short"], full=s["name"]) for s in series], ctx.slots, kind,
                          normalised=normalised,
                          row_title=t("r10t.row.question"), decimals=decimals, scale_labels=value_labels)
    linked = []
    question_codes = {}
    for item in items:
        for q in item.questions:
            question_codes[q.id] = item.code or split_code(item.title)[0]
    for item, recs in zip(items, all_rows):
        linked.extend(linked_rows(ctx, item.questions, recs, codes=question_codes, prefix_code=True))
    sources = _join_names([role_name(r, t).lower() if i else role_name(r, t) for i, r in enumerate(roles)], t)
    na_codes = {q.id: question_codes.get(q.id, "") for i in items for q in i.questions}
    weekly = ctx.window.step == "week"
    return {
        "type": "one", "id": "dyn-one-selection", "item": "one:selection", "anchor": "chart-one-selection",
        "title": title, "caption": " · ".join(x for x in (t("r10t.one.sources", roles=sources), ctx.window.label) if x),
        "badge": card_badge(kind, first.type_key if not normalised else "", direction, t, normalised=normalised,
                            unit=unit),
        "controls": {"view": "over_time", "views": [], "chart": chart,
                     "charts": [{"value": v, "label": t(f"r10t.chart.{v}")} for v in ("lines", "bars")],
                     "view_param": "", "chart_param": "atype[one:selection]"},
        "lines": None, "value_toggle": False, "spread_toggle": kind != "yesno", "spread": spread,
        "kpis": [], "latest": [], "plots": plots, "chart": chart,
        "legend": [{"name": s["name"], "css": s["css"], "glyph": glyph("circle", s["colour"], bars=chart == "bars",
                                                                       hollow=s["hollow"])}
                   for s in series], "weekly": switch,
        "note": " ".join(text for text in (
            t("r10t.one.note_roles", roles=role_words) if len(roles) > 1 else t("r10t.one.note_role"),
            t("wk.trends.note") if switch else "") if text),
        "table": table, "table_hint": t("r10t.one.hint_roles", roles=role_words, scale=_scale_words(first, normalised, t),
                                        both=t("r10t.one.from_two") if len(roles) == 2 else
                                        t("r10t.one.from_many", count=t(f"r10t.num.{len(roles)}")
                                          if 2 <= len(roles) <= 6 else str(len(roles))))
        if len(roles) > 1 else t("r10t.one.hint_role", scale=_scale_words(first, normalised, t)),
        "na": not_in_average(ctx, combined_records, ctx.slots, stage_ids, roles, by="question", codes=na_codes),
        "na_head": t("r10t.na.week" if weekly else "r10t.na.period"),
        "linked": linked, "linked_title": t("r10t.linked.title_one"), "linked_first": t("r10t.linked.question_role"),
        "series": [{"key": s["key"], "name": s["name"], "points": s["points"]} for s in series],
        "kind": kind, "empty": not any(s["points"] for s in series), "compact": False, "by_month": False,
        "kicker": "", "compact_hint": "",
    }


# ------------------------------------------------------------------ legacy views inside a new card

def legacy_view_card(ctx: Ctx, item: Item, records: Sequence[D.AnswerRecord], view: str, *, compact: bool,
                     number: int) -> dict:
    """Heatmap / By weekday / Ranking / choice over time keep their established charts."""
    t, lang, q = ctx.t, ctx.lang, ctx.query
    switch = weekly_switch(ctx, item.questions) if view == "over_time" else None
    if view == "over_time":
        records = weekly_shown(ctx, records)
    elif view == "weekday":
        records = [r for r in records if r.weekly_scope != W.SCOPE_WEEK]      # a whole week has no weekday
    else:
        records = D.weekly_records(records, "both", ctx.window.step)
    window_records = [r for r in records if ctx.window.start <= r.day <= ctx.window.end]
    title = item.title
    query = replace(q, compare="role")
    if view == "heatmap":
        chart = D._heatmap_chart(window_records, ctx.slots, query, title, lang, t)
    elif view == "weekday":
        chart = D._weekday_chart(window_records, query, title, lang, t)
    elif view == "ranking":
        school_weeks = D.previous_school_week_starts(ctx.db, ctx.project, ctx.window)
        old = [r for r in records if r.day - timedelta(days=r.day.weekday()) in school_weeks]
        chart = D._ranking_chart(window_records, old, query, title, lang, t)
    else:
        kind = item.link.kind if item.link else "choice"
        chart = D._time_chart(window_records, ctx.slots, query, title, kind, lang, t, mark_summaries=True)
    D.annotate_chart_series(chart, t)
    chart["empty"] = not D.chart_has_data(chart)
    chart["id"] = f"dyn-{item.ident.replace(':', '-')}"
    return {"type": "legacy", "id": chart["id"], "item": item.ident, "anchor": f"chart-{item.ident.replace(':', '-')}",
            "title": title, "kicker": t("r9t.chart_n", n=number) if compact else "", "legacy": chart,
            "caption": _sources_caption(ctx, item, [r for r in ctx.scope_roles
                                                    if r in asked_roles(ctx, item.questions)]),
            "badge": "", "compact": compact, "weekly": switch, "note": t("wk.trends.note") if switch else "",
            "controls": card_controls(ctx, item.ident, view, item_views(ctx, item), None, _view_param(item),
                                      f"atype[{item_chart_id(item)}]"),
            "kind": chart.get("question_kind", "scale"), "empty": chart["empty"],
            "series": [{"key": s.get("key"), "name": s.get("name"), "points": s.get("points", [])}
                       for s in chart.get("series", [])]}


def matrix_card(ctx: Ctx, item: Item, records: Sequence[D.AnswerRecord], view: str, *, compact: bool,
                number: int) -> dict:
    """Matrix-specific cards retain cell axes instead of treating cells as role series."""
    question = item.picked or item.questions[0]
    rows = question.matrix_rows or []
    columns = question.matrix_columns or []
    picked_row = ctx.query.matrix_row_for(question.id)
    if picked_row not in {str(row.get("id")) for row in rows}:
        picked_row = ""
    switch = weekly_switch(ctx, item.questions) if view == "over_time" else None
    shown = weekly_shown(ctx, records) if view == "over_time" else D.without_summaries(records)
    scoped = [record for record in shown if not picked_row or record.matrix_row_key == picked_row]
    window_records = [record for record in scoped if ctx.window.start <= record.day <= ctx.window.end]
    series: list[dict] = []
    slots = ctx.slots
    if view == "during_day":
        slots = [D.Slot(f"matrix:{col.get('id')}", ctx.window.start, ctx.window.end,
                        _label_obj(col, ctx.lang), axis_label=_label_obj(col, ctx.lang))
                 for col in columns]
        selected_rows = ([row for row in rows if str(row.get("id")) == picked_row] if picked_row else [None])
        for index, row in enumerate(selected_rows):
            source = window_records if row is None else [r for r in window_records
                                                          if r.matrix_row_key == row.get("id")]
            points: dict[int, Point] = {}
            for col_index, col in enumerate(columns):
                pairs = [(record, value) for record in source if record.matrix_column_key == col.get("id")
                         if (value := _numeric(record)) is not None]
                values = [value for _record, value in pairs]
                if values:
                    points[col_index] = Point(col_index, _mean(pairs), len(values), min(values), max(values))
            series.append({"key": "all" if row is None else str(row.get("id")),
                           "name": ctx.t("r10t.matrix.all_rows") if row is None else _label_obj(row, ctx.lang),
                           "colour": ITEM_COLOURS[index % len(ITEM_COLOURS)], "marker": "circle",
                           "dashed": False, "index": index, "points_map": points, "css": f"s{index + 1}"})
    else:
        for hollow in (False, True):     # the lines of the days first, then those of the week summaries
            part = [record for record in window_records if (record.weekly_scope == W.SCOPE_WEEK) == hollow]
            if not part and (hollow or window_records):
                continue
            for position, col in enumerate(columns):
                source = [record for record in part if record.matrix_column_key == col.get("id")]
                index, name = len(series), _label_obj(col, ctx.lang)
                series.append({"key": str(col.get("id")) + (D.WEEK_SERIES if hollow else ""),
                               "name": ctx.t("wk.trends.series", name=name) if hollow else name,
                               "colour": ITEM_COLOURS[position % len(ITEM_COLOURS)], "marker": "circle",
                               "dashed": False, "hollow": hollow, "index": index,
                               "points_map": question_points(source, slots), "css": f"s{index + 1}"})
    value_labels = _common_scale_labels([question], ctx.lang)
    _points_list(series, "scale", ctx.lang, False, 0, slots, value_labels)
    lo = float(question.min if question.min is not None else 0)
    hi = float(question.max if question.max is not None else 4)
    plots = {}
    for size in (("compact",) if compact else ("wide", "narrow")):
        plots[size] = time_plot(series, slots, size=size, chart="lines", kind="scale", lo=lo, hi=hi,
                                ticks=_ticks(lo, hi, "scale"), tick_words=False, percent=False,
                                spread=ctx.query.spread, direction=_direction(records, item.questions, ctx),
                                lang=ctx.lang, t=ctx.t,
                                point_label=lambda line, p, s=slots: f"{line['name']} · {_slot_name(s, p['slot'])}: {p['label']} (n {p['n']})")
    table = numbers_table(ctx, series, slots, "scale", normalised=False,
                          row_title=ctx.t("r10t.matrix.row" if view == "during_day" else
                                          "r10t.matrix.time_point"), scale_labels=value_labels)
    row_options = [{"value": "", "label": ctx.t("r10t.matrix.all_rows")}] + [
        {"value": str(row.get("id")), "label": _label_obj(row, ctx.lang)} for row in rows]
    return {
        "type": view, "id": f"dyn-{item.ident.replace(':', '-')}", "item": item.ident,
        "anchor": f"chart-{item.ident.replace(':', '-')}", "title": item.title,
        "kicker": ctx.t("r9t.chart_n", n=number) if compact else "", "caption": _sources_caption(ctx, item, []),
        "compact_hint": ctx.t("r10t.type.matrix"), "badge": ctx.t("r10t.type.matrix"),
        "controls": card_controls(ctx, item.ident, view, item_views(ctx, item), None,
                                  _view_param(item), f"atype[{item_chart_id(item)}]"),
        "matrix_rows": {"param": f"mrow[{question.id}]", "value": picked_row,
                         "options": row_options, "label": ctx.t("r10t.matrix.rows")},
        "lines": None, "value_toggle": False, "spread_toggle": True, "spread": ctx.query.spread,
        "kpis": [], "latest": [], "plots": plots, "chart": "lines",
        "legend": [{"name": line["name"], "css": line["css"],
                    "glyph": glyph("circle", line["colour"], hollow=line.get("hollow", False))}
                   for line in series],
        "weekly": switch, "note": ctx.t("wk.trends.note") if switch else "",
        "table": table, "table_hint": ctx.t("r10t.matrix.table_hint"),
        "series": [{"key": line["key"], "name": line["name"], "points": line["points"]} for line in series],
        "kind": "matrix", "empty": not any(line["points"] for line in series), "compact": compact,
        "by_month": False,
    }


def _label_obj(obj: Mapping[str, Any], lang: str) -> str:
    labels = obj.get("label") or {}
    return str(labels.get(lang) or labels.get("fr") or labels.get("en") or obj.get("id") or "")


def build_card(ctx: Ctx, item: Item, *, compact: bool, number: int) -> dict:
    records = item_records(ctx, item)
    view = item_view(ctx, item)
    kind = item.link.kind if item.link else "scale"
    if view != "over_time":
        # Only Over time has the Days / Week summaries switch; the other views use one kind per role.
        records = D.one_weekly_kind(records)
    if kind == "matrix":
        return matrix_card(ctx, item, records, view, compact=compact, number=number)
    if kind in ("choice", "checks", "moment", "subject"):
        return legacy_view_card(ctx, item, records, "over_time" if view == "over_time" else view,
                                compact=compact, number=number)
    if view == "gap":
        return differences_card(ctx, item, records, compact=compact, number=number)
    if view == "before_after":
        return periods_card(ctx, item, records, compact=compact, number=number)
    if view in ("heatmap", "weekday", "ranking"):
        return legacy_view_card(ctx, item, records, view, compact=compact, number=number)
    return over_time_card(ctx, item, records, compact=compact, number=number)


# ------------------------------------------------------------------ public entry point

def type_counts(sets: Mapping[str, LinkedSet], items: Sequence[Item] | None,
                questions: Sequence[Question]) -> dict[str, int]:
    """Linked sets per answer type inside the selection (the whole project when nothing is chosen)."""
    if items is None:
        keys = list(sets)
    else:
        keys = []
        for item in items:
            if item.kind == "question" and item.link is not None:
                keys.append(item.link.key)
            else:
                hid = item.hierarchy_id
                level = item.kind
                keys.extend(D._indicator_key(q) for q in questions
                            if (q.group_id if level == "group" else q.category_id) == hid)
    counts: dict[str, int] = defaultdict(int)
    for key in dict.fromkeys(keys):
        if key in sets:
            counts[sets[key].type_key] += 1
    return dict(counts)


def item_type_counts(items: Sequence[Item]) -> dict[str, int]:
    """Question counts using the same identity as the rendered cards.

    A picked linked set is one question card.  A hierarchy card contains each questionnaire's
    wording, which is also what its source caption reports.
    """
    counts: dict[str, int] = defaultdict(int)
    for item in items:
        if item.kind == "question":
            if item.type_key:
                counts[item.type_key] += 1
            continue
        for question in item.questions:
            counts[question_type_key(question)] += 1
    return dict(counts)


def selection_type_counts(db: Session, project: Campaign, query: D.DynamicsQuery,
                          lang: str, t) -> dict[str, int]:
    """Counts for the unfiltered selection, shared by every Trends lens."""
    questions = chartable_questions(project)
    sets = linked_sets(questions)
    cats, groups = hierarchy_maps(db, project, lang)
    labels = {q.id: _label(q, lang) for q in questions}
    untyped = replace(query, answer_type="", empty_selection=False)
    return item_type_counts(build_items(untyped, sets, questions, cats, groups, lang, t, labels))


def explorer(db: Session, project: Campaign, query: D.DynamicsQuery, broad_records: Sequence[D.AnswerRecord],
             today: date, tz, lang: str, t, *, scope_roles: Sequence[str], urls: dict,
             viewer_teacher: bool = False, open_id: str | None = None) -> dict[str, Any]:
    window = D.resolve_window(project, query, today)
    window = replace(window, label=(t("r9t.range_to_today", start=datefmt.day(window.start, t))
                                    if window.end >= today > window.start else
                                    datefmt.range_(window.start, window.end, t)))
    slots = D.slots_for(db, project, window, lang, t, today)
    units = D.completion_units(db, project, window, tz, today)
    unscoped = replace(query, categories=(), groups=(), questions=(), question_keys=())
    scope_records = D._filter_records(list(broad_records), unscoped)
    questions = chartable_questions(project)
    sets = linked_sets(questions)
    cats, grps = hierarchy_maps(db, project, lang)
    labels = {q.id: _label(q, lang) for q in questions}
    codes = {q.id: split_code(labels[q.id])[0] for q in questions}
    ctx = Ctx(db, project, query, lang, t, today, tz, window, slots, units, scope_records, list(broad_records),
              list(scope_roles), stage_roles(db, project, broad_records),
              {stage.id: C.stage_title(stage, lang, numbered=False) for stage in project.stages}, labels,
              viewer_teacher=viewer_teacher, urls=dict(urls))
    ctx.urls["_codes"] = codes
    # Linked sets read Teacher wording first, then Parent, then Student (as the picker rows).
    rank = {sid: min((D.ROLE_ORDER.get(role, 9) for role in roles), default=9)
            for sid, roles in ctx.stage_roles.items()}
    questions = sorted(questions, key=lambda q: (rank.get(q.stage_id, 9), q.stage_id or 0, q.position, q.id))
    for link in sets.values():
        link.questions.sort(key=lambda q: (rank.get(q.stage_id, 9), q.stage_id or 0, q.position, q.id))
    items = build_items(query, sets, questions, cats, grps, lang, t, labels)
    explicit = bool(query.groups or query.categories or query.questions)
    count_items = build_items(replace(query, answer_type=""), sets, questions, cats, grps, lang, t, labels)
    counts = item_type_counts(count_items)
    if query.answer_type and query.answer_type not in counts:
        counts[query.answer_type] = 0
    project_counts = selection_type_counts(
        db, project, replace(query, categories=(), groups=(), questions=(), question_keys=()), lang, t)
    if query.answer_type and query.answer_type not in project_counts:
        project_counts[query.answer_type] = 0
    chartable = [item for item in items if not item.empty_reason]
    empties: list[tuple[Item, dict]] = []
    ready: list[Item] = []
    for item in items:
        records = item_records(ctx, item)
        reason = empty_reason(ctx, item, records)
        if reason:
            empties.append((item, reason))
        else:
            ready.append(item)
    explain = None
    one_items: list[Item] = []
    show_one = query.show_as == "one" and len(chartable) >= 2
    if show_one:
        ok, kinds = compatibility(chartable)
        if query.one_type and query.one_type in kinds and len(kinds[query.one_type]) >= 2 \
                and query.one_type not in ("choice", "matrix"):
            one_items = list(kinds[query.one_type])
        elif ok:
            one_items = list(chartable)
        if one_items and len(one_items) > ONE_CHART_MAX:
            explain = {"title": t("r10t.one.too_many_title"),
                       "text": t("r10t.one.too_many", max=ONE_CHART_MAX, n=len(one_items)),
                       "groups": [], "actions": [{"label": t("r10t.one.keep_separate"),
                                                  "url": urls["show_as"]("separate"), "primary": True}]}
            one_items = []
        elif not one_items:
            from .routes_trends9 import _pl
            groups_list = [{"label": kind_label(key, members, ctx),
                            "names": ", ".join(m.title for m in members)}
                           for key, members in sorted(kinds.items(), key=lambda kv: type_order(kv[0]))]
            best_key, best = max(((k, v) for k, v in kinds.items() if k not in ("choice", "matrix")),
                                 key=lambda kv: (len(kv[1]), -type_order(kv[0])[0]), default=(None, []))
            actions = []
            if best_key and len(best) >= 2:
                actions.append({"label": _pl(t, lang, "r10t.one.put_subset", len(best),
                                             kind=_kind_noun(best_key, best, ctx)),
                                "url": urls["show_as"]("one", best_key), "primary": True})
            actions.append({"label": t("r10t.one.keep_separate"), "url": urls["show_as"]("separate"),
                            "primary": not actions})
            explain = {"title": _pl(t, lang, "r10t.one.impossible_title", len(chartable)),
                       "text": t("r10t.one.impossible", kinds=t(f"r10t.num.{len(kinds)}") if 2 <= len(kinds) <= 6
                                 else str(len(kinds))),
                       "groups": groups_list, "actions": actions}
    cards: list[dict] = []
    one_ids = {item.ident for item in one_items}
    separate = [item for item in ready if item.ident not in one_ids]
    total = (1 if one_items else 0) + len(separate)
    compact = total > 1
    number = 0
    if one_items:
        number += 1
        card = one_chart_card(ctx, one_items)
        card["compact"] = False
        cards.append(card)
    for item in separate:
        number += 1
        card_id = f"dyn-{item.ident.replace(':', '-')}"
        # "Open chart" shows one card of a multi-card result in full (KPIs, controls, numbers).
        cards.append(build_card(ctx, item, compact=compact and card_id != open_id, number=number))
    empty_card = None
    notice = []
    period_notice = None
    # Items with no answers in the period are ONE compact notice (Fix 11): "17 of 29 selected
    # questions have no answers in …", the two period buttons once and a collapsed list.
    # The same for a wrong answer type, roles outside the view and the chosen respondent (owner, 2026-12-07).
    period_empties = [(item, reason) for item, reason in empties if reason["code"] not in OWN_FIX_REASONS]
    reason_notices = []
    listed = empties
    single_question_empty = (not cards and len(empties) == 1 and
                             _question_count(empties[0][0]) == 1)
    if not single_question_empty:
        if period_empties:
            period_notice = period_notice_block(ctx, items, period_empties,
                                                every=not cards and len(period_empties) == len(empties))
        for code in OWN_FIX_REASONS:
            group = [(item, reason) for item, reason in empties if reason["code"] == code]
            if group:
                reason_notices.append(reason_notice_block(ctx, items, group, code,
                                                          every=not cards and len(group) == len(empties)))
        listed = []
    for item, reason in listed:
        entry = dict(explain_empty(ctx, item, reason), name=item.title)
        notice.append(entry)
    if not cards and len(notice) == 1 and period_notice is None:
        empty_card = notice.pop()
    for card in cards:
        card.setdefault("snapshot", False)
        card["r10"] = True
    return {"window": window, "slots": slots, "charts": cards, "timeline_charts": cards, "snapshot_charts": [],
            "items": items, "ready": ready, "empties": empties, "notice": notice, "empty_card": empty_card,
            "period_notice": period_notice, "reason_notices": reason_notices,
            "explain": explain, "one": bool(one_items), "one_items": one_items,
            "type_counts": counts, "project_type_counts": project_counts, "sets": sets, "ctx": ctx,
            "show_as_available": len(chartable) >= 2,
            "completion": (0, 0), "optional": [], "optional_bands": [], "truncated": False,
            "value_mode": query.value_mode, "value_mode_availability": None, "query": query}


def _kind_noun(key: str, items: Sequence[Item], ctx: Ctx) -> str:
    t = ctx.t
    if key == "scale":
        return t("r10t.kind_noun.scale")
    if key == "change":
        return t("r10t.kind_noun.change")
    if key.startswith("number"):
        return t("r10t.kind_noun.number")
    if key == "yesno":
        return t("r10t.kind_noun.yesno")
    return kind_label(key, items, ctx)


def tree_annotations(sets: Mapping[str, LinkedSet], ctx: Ctx) -> dict[str, dict]:
    """Per linked set: answer type and "Asked to … · N questionnaires" for the picker rows."""
    t = ctx.t
    out = {}
    for key, link in sets.items():
        stages = list(dict.fromkeys(q.stage_id for q in link.questions))
        roles = asked_roles(ctx, link.questions)
        info = ""
        if len(stages) > 1:
            wordings = {split_code(_label(q, ctx.lang))[1] for q in link.questions}
            info = t("r10t.tree.asked_many" if len(wordings) > 1 else "r10t.tree.asked_same",
                     roles=", ".join(role_name(r, t) for r in roles), n=len(stages))
        out[key] = {"type": link.type_key, "info": info}
    return out


def bridge_card(db: Session, project: Campaign, query: D.DynamicsQuery, records: Sequence[D.AnswerRecord],
                indicator_key: str, today: date, tz, lang: str, t, view: str, *, viewer_teacher: bool = False,
                urls: Mapping[str, Any] | None = None) -> dict | None:
    """Differences between roles / Compare two periods for a question card of the other lenses
    (Compare roles): the same redesigned card as in Over time, never the old gap/before-after."""
    questions = chartable_questions(project)
    sets = linked_sets(questions)
    link = sets.get(indicator_key)
    if link is None:
        return None
    window = D.resolve_window(project, query, today)
    window = replace(window, label=(t("r9t.range_to_today", start=datefmt.day(window.start, t))
                                    if window.end >= today > window.start else
                                    datefmt.range_(window.start, window.end, t)))
    slots = D.slots_for(db, project, window, lang, t, today)
    units = D.completion_units(db, project, window, tz, today)
    scope_roles = [role for role in ROLES if not query.roles or role in query.roles]
    if viewer_teacher:
        scope_roles = [role for role in scope_roles if role != STUDENT]
    labels = {q.id: _label(q, lang) for q in questions}
    ctx = Ctx(db, project, query, lang, t, today, tz, window, slots, units, list(records), list(records),
              scope_roles, stage_roles(db, project, records),
              {stage.id: C.stage_title(stage, lang, numbered=False) for stage in project.stages}, labels,
              viewer_teacher=viewer_teacher, urls=dict(urls or {}))
    first = link.first
    code, text = split_code(labels.get(first.id, ""))
    item = Item("question", f"q{first.id}", f"{code} · {text}" if code else text, code, list(link.questions),
                link, first, link.type_key)
    noop = lambda *args, **kwargs: "#"  # noqa: E731 - fix links are Over-time features
    for key in ("with_roles", "with_view", "with_periods", "show_as", "with_type", "with_period"):
        ctx.urls.setdefault(key, noop)
    item_rows = [r for r in records if r.indicator_key == indicator_key]
    if view == "gap":
        card = differences_card(ctx, item, item_rows, compact=False, number=1)
    else:
        card = periods_card(ctx, item, item_rows, compact=False, number=1)
    card["controls"]["views"] = [v for v in card["controls"]["views"]
                                 if v["value"] in D.VALID_TYPES_BY_QUESTION.get(first.type, ("over_time",))
                                 or v["value"] in ("gap", "before_after")]
    card["r10"] = True
    return card
