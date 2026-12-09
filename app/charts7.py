"""Round-7 Dynamics query model, datasets, permissions and saved views.

The module is intentionally independent from FastAPI.  Routes pass a
``QueryParams``-like object and templates receive plain dictionaries.  All
filtering and chart arithmetic therefore remains testable without a browser or
JavaScript.
"""
from __future__ import annotations

import hashlib
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from math import ceil, floor, log10
from statistics import median
from types import SimpleNamespace
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session, selectinload

from . import (access, analytics8 as A8, anonymity, campaigns as C, core9, fill as F,
               links, lists, periods as P, qstore, schedules as S, weekly as W)
from .qorder import question_sort_key
from .db import (AccountPref, Campaign, Entry, ListItem, NoLesson, ProjectChartAccess,
                 ProjectMember, ProjectTeacherSubject, Question, QuestionCategory,
                 QuestionGroup, SavedChartView, ScheduleVersion, Stage,
                 StageCategory, StageGroup, StageRespondent, User, utcnow)
from . import datefmt
from .offdays import calendar_for
from .questions import CHART_TYPES, display_value
from .roles import PARENT, STUDENT, TEACHER, norm

_log = logging.getLogger(__name__)

MAX_SLOTS = 400
MAX_FILTER_VALUES = 64
MAX_SAVED_PARAMS = 128
MAX_VIEW_NAME = 60

# Twelve evenly separated hue families.  CSS ``.c1`` … ``.c12`` uses the
# same values; keeping the catalogue here makes its size and distinctness
# testable instead of hiding the data in presentation-only rules.
SERIES_PALETTE = (
    # ordered for contrast: neighbours in assignment order differ in hue and lightness
    "#2F6FDE", "#F08A24", "#1A9E5C", "#D7263D", "#8E5BD9", "#17A2B8", "#E05AA8", "#8C5A3C", "#A3A321", "#5B6472", "#4E2A84", "#F2C12E",
)

VIEW_AS = ("over_time", "heatmap", "weekday", "ranking", "before_after", "gap")
COMPARE = ("role", "subject", "teacher", "questionnaire", "moment", "weekday",
           "category", "group", "question", "combined")
PERIODS = ("this_week", "4_weeks", "questionnaire", "all", "custom")
STEPS = ("auto", "day", "week", "month", "questionnaire")
MEASURES = ("average", "median", "spread")
Y_AXES = ("full", "fitted")
CHART_SCALE = ("lines", "bars")
CHART_YESNO = ("bars", "lines")
CHART_CHOICE = ("stacked", "lines")
ROLES = (TEACHER, PARENT, STUDENT)
VALID_TYPES_BY_QUESTION = {
    "scale": VIEW_AS,
    "change": ("over_time",),
    "number": ("over_time", "heatmap"),
    "duration": ("over_time", "heatmap"),
    "matrix": ("over_time",),
    "yesno": VIEW_AS[:-1],
    "choice": ("over_time", "weekday"),
    "checks": ("over_time", "weekday"),
    "moment": ("over_time", "weekday"),
    "subject": ("over_time", "weekday"),
}
DYNAMICS_SETTING_KEYS = frozenset({
    "view_as", "va", "current_view_as", "compare", "period", "current_period", "step", "measure", "show",
    "subjects", "subj", "roles", "role", "questionnaires", "q", "authors", "au",
    "moments", "mo", "weekdays", "wd", "from", "to", "move", "ct", "chart_scale",
    "chart_yesno", "chart_choice", "band", "count", "answers_count", "small", "y",
    "y_axis", "opt", "include_optional", "trend", "compl", "completion", "a", "b",
    "a_from", "a_to", "b_from", "b_to", "categories", "cat", "groups", "grp",
    "questions", "question", "value_mode", "schedule_times", "schedule_time", "time_of_day", "tod",
    "type", "show_as", "one", "spread", "lines", "weekly",
})

VALUE_MODES = ("normalised", "raw")
# Round 12: which answers of weekly questionnaires the Over-time cards draw.
WEEKLY_VIEWS = ("days", "summaries", "both")
SCHEDULE_MODES = ("morning", "afternoon", "evening", "exact")
EVENT_HEATMAP_TYPES = ("scale", "change", "number", "duration", "yesno")


def _one(qp, *names: str, default: str = "") -> str:
    for name in names:
        value = qp.get(name) if hasattr(qp, "get") else None
        if value not in (None, ""):
            return str(value)
    return default


def _many(qp, *names: str) -> list[str]:
    for name in names:
        if hasattr(qp, "getlist"):
            values = [str(x) for x in qp.getlist(name)]
        else:
            raw = qp.get(name, []) if isinstance(qp, Mapping) else []
            values = [str(x) for x in (raw if isinstance(raw, (list, tuple, set)) else [raw])]
        values = [x for x in values if x != ""]
        if values:
            return values[:MAX_FILTER_VALUES]
    return []


def _choice(raw: str, allowed: Sequence[str], default: str) -> str:
    return raw if raw in allowed else default


def _day(raw: str) -> date | None:
    try:
        return date.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def _ids(values: Iterable[str], allowed: set[int] | None = None, *,
         allow_none: bool = False) -> tuple[int, ...]:
    """Positive ids; with ``allow_none`` also 0, the "No subject"/"No time of day" option."""
    out = []
    for raw in values:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if (value > 0 or (allow_none and value == 0)) and (allowed is None or value in allowed) and value not in out:
            out.append(value)
    return tuple(out[:MAX_FILTER_VALUES])


def _bool(qp, *names: str, default: bool = False) -> bool:
    values = _many(qp, *names)
    if not values:
        return default
    return any(raw.lower() in ("1", "on", "true", "yes") for raw in values)


@dataclass(frozen=True)
class DynamicsQuery:
    view_as: str = "over_time"
    compare: str = "role"
    subjects: tuple[int, ...] = ()
    roles: tuple[str, ...] = ()
    questionnaires: tuple[int, ...] = ()
    authors: tuple[str, ...] = ()
    moments: tuple[int, ...] = ()
    weekdays: tuple[int, ...] = ()
    categories: tuple[int, ...] = ()
    groups: tuple[int, ...] = ()
    questions: tuple[int, ...] = ()
    value_mode: str = "normalised"
    schedule_times: tuple[str, ...] = ()
    time_of_day: tuple[int, ...] = ()
    period: str = "all"
    date_from: date | None = None
    date_to: date | None = None
    move: int = 0
    step: str = "auto"
    measure: str = "average"
    band: bool = False
    answers_count: bool = False
    chart_scale: str = "lines"
    chart_yesno: str = "bars"
    chart_choice: str = "stacked"
    small: bool = False
    y_axis: str = "full"
    include_optional: bool = True
    trend: bool = False
    completion: bool = False
    a: str = ""
    b: str = ""
    a_from: date | None = None
    a_to: date | None = None
    b_from: date | None = None
    b_to: date | None = None
    # Stable immutable representation of URL fields ``type[question_id]``.
    chart_types: tuple[tuple[int, str], ...] = ()
    # Synthetic hierarchy charts use stable string ids (``category:12`` or
    # ``group:34``), because their ids are not Question primary keys.
    aggregate_chart_types: tuple[tuple[str, str], ...] = ()
    # Over-time lens only (not a URL field): every selected group and category is its own
    # selection (A.1 + A.2 + B → three cards).  Elsewhere categories and groups intersect.
    separate_selections: bool = False
    # Round 10.  Link identities of the selected questions (not a URL field): a question
    # selection means its whole linked set, even for roles that do not answer the picked
    # wording (F.1 Teacher wording + role Student shows the Student answers).
    question_keys: tuple[str, ...] = ()
    # Answer-type filter chip ("" = all; scale_0_4, change, number, yesno, choice …).
    answer_type: str = ""
    # Several selected items: separate cards or "On one chart" (show_as=one).  ``one_type``
    # narrows "On one chart" to one compatible kind; the other items stay separate cards.
    show_as: str = "separate"
    one_type: str = ""
    # Spread (lowest–highest answer) on the cards; remembered for the session.
    spread: bool = True
    # Card view of group/category/one-chart cards: ``aview[group:12]`` = over_time|gap|before_after.
    aggregate_views: tuple[tuple[str, str], ...] = ()
    # Round 10 fixes: Normalised / Average (raw) per card — ``vmode[group:12]`` changes only that card;
    # ``value_mode`` stays the page default.
    item_value_modes: tuple[tuple[str, str], ...] = ()
    # Matrix row selected independently on each question card ("" = all rows).
    matrix_row_modes: tuple[tuple[int, str], ...] = ()
    # Lines (Roles / Subjects / Combined) per card. ``compare`` remains the page default.
    item_line_modes: tuple[tuple[str, str], ...] = ()
    # A submitted tree with no matching question selected is intentionally empty.  It is
    # presentation state, not a URL/saved-view field; ``tree=1`` reconstructs it on each request.
    empty_selection: bool = False
    # Round 12, URL field ``weekly``: day questionnaires, week summaries or both side by side.
    # Saved analyses from before the switch have no such field and mean "days".
    weekly_view: str = "days"

    def value_mode_for(self, item_id: str) -> str:
        return next((value for key, value in self.item_value_modes if key == item_id), self.value_mode)

    def line_mode_for(self, item_id: str) -> str:
        return next((value for key, value in self.item_line_modes if key == item_id), self.compare)

    def chart_type_for(self, question_id: int) -> str | None:
        return next((value for qid, value in self.chart_types if qid == question_id), None)

    def aggregate_chart_type_for(self, chart_id: str) -> str | None:
        return next((value for key, value in self.aggregate_chart_types if key == chart_id), None)

    def item_view_for(self, item_id: str) -> str | None:
        return next((value for key, value in self.aggregate_views if key == item_id), None)

    def matrix_row_for(self, question_id: int) -> str:
        return next((value for qid, value in self.matrix_row_modes if qid == question_id), "")

    def params(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "view_as": self.view_as, "compare": self.compare, "period": self.period,
            "step": self.step, "measure": self.measure, "chart_scale": self.chart_scale,
            "chart_yesno": self.chart_yesno, "chart_choice": self.chart_choice,
            "y_axis": self.y_axis, "value_mode": self.value_mode,
        }
        for key in ("subjects", "roles", "questionnaires", "authors", "moments", "weekdays",
                    "categories", "groups", "questions", "schedule_times", "time_of_day"):
            values = getattr(self, key)
            if values:
                out[key] = list(values)
        for key in ("band", "answers_count", "small", "trend", "completion"):
            if getattr(self, key):
                out[key] = "1"
        out["include_optional"] = "1" if self.include_optional else "0"
        if self.date_from:
            out["from"] = self.date_from.isoformat()
        if self.date_to:
            out["to"] = self.date_to.isoformat()
        if self.a:
            out["a"] = self.a
        if self.b:
            out["b"] = self.b
        for key in ("a_from", "a_to", "b_from", "b_to"):
            value = getattr(self, key)
            if value:
                out[key] = value.isoformat()
        if self.move:
            out["move"] = str(self.move)
        for question_id, chart_type in self.chart_types:
            out[f"type[{question_id}]"] = chart_type
        for chart_id, chart_type in self.aggregate_chart_types:
            out[f"atype[{chart_id}]"] = chart_type
        for item_id, view in self.aggregate_views:
            out[f"aview[{item_id}]"] = view
        for item_id, mode in self.item_value_modes:
            out[f"vmode[{item_id}]"] = mode
        for question_id, row_key in self.matrix_row_modes:
            if row_key:
                out[f"mrow[{question_id}]"] = row_key
        for item_id, mode in self.item_line_modes:
            out[f"lines[{item_id}]"] = mode
        if self.answer_type:
            out["type"] = self.answer_type
        if self.show_as == "one":
            out["show_as"] = "one"
            if self.one_type:
                out["one"] = self.one_type
        if not self.spread:
            out["spread"] = "0"
        if self.weekly_view != "days":
            out["weekly"] = self.weekly_view
        return out

    def query_string(self, **extra) -> str:
        data = self.params()
        data.update(extra)
        return urlencode(data, doseq=True)


def parse_query(qp, project: Campaign | None = None) -> DynamicsQuery:
    """Strictly parse the public URL model; unknown values fall back safely."""
    stage_ids = {s.id for s in project.stages} if project else None
    subjects = _ids(_many(qp, "subjects", "subj"), allow_none=True)
    questionnaires = _ids(_many(qp, "questionnaires", "q", "stage"), stage_ids)
    moments = _ids(_many(qp, "moments", "mo"), allow_none=True)
    try:
        project_db = object_session(project) if project is not None else None
    except Exception:
        project_db = None
    category_ids = ({row.id for row in project_db.scalars(select(QuestionCategory).where(
        QuestionCategory.project_id == project.id)).all()}
                    if project is not None and project_db is not None else None)
    group_ids = ({row.id for row in project_db.scalars(select(QuestionGroup).join(
        QuestionCategory, QuestionGroup.category_id == QuestionCategory.id).where(
        QuestionCategory.project_id == project.id)).all()}
                 if project is not None and project_db is not None else None)
    categories = _ids(_many(qp, "categories", "cat"), category_ids)
    groups = _ids(_many(qp, "groups", "grp"), group_ids)
    schedule_times = tuple(dict.fromkeys(
        value for value in _many(qp, "schedule_times", "schedule_time")
        if value in SCHEDULE_MODES))
    time_of_day = _ids(_many(qp, "time_of_day", "tod"), allow_none=True)
    weekdays = []
    for raw in _many(qp, "weekdays", "wd"):
        try:
            value = int(raw)
        except ValueError:
            continue
        if 0 <= value <= 6 and value not in weekdays:
            weekdays.append(value)
    roles = tuple(x for x in _many(qp, "roles", "role") if x in ROLES)
    authors = tuple(dict.fromkeys(_many(qp, "authors", "au")))[:MAX_FILTER_VALUES]
    move_raw = _one(qp, "move")
    try:
        move = max(-120, min(120, int(move_raw or 0)))
    except ValueError:
        move = 0
    chart_alias = _one(qp, "ct")
    date_from, date_to = _day(_one(qp, "from")), _day(_one(qp, "to"))
    view_as = _choice(_one(qp, "view_as", "va"), VIEW_AS, "over_time")
    current_view_as = _choice(_one(qp, "current_view_as"), VIEW_AS, view_as)
    switching_to_heatmap = view_as == "heatmap" and current_view_as != "heatmap"
    clicked_period = _one(qp, "period")
    default_period = "4_weeks" if view_as == "heatmap" else "all"
    period = (_choice(clicked_period, PERIODS, default_period) if clicked_period else
              "custom" if date_from and date_to else
              default_period if switching_to_heatmap else
              _choice(_one(qp, "current_period"), PERIODS, default_period))
    raw_step = _one(qp, "step")
    if switching_to_heatmap and raw_step == "auto":
        raw_step = "week"
    default_step = "week" if view_as == "heatmap" and not raw_step else "auto"
    raw_a, raw_b = _one(qp, "a")[:80], _one(qp, "b")[:80]
    questions = ({q.id: q for q in project_questions(project)} if project is not None else {})
    chart_types = []
    aggregate_chart_types = []
    keys = qp.keys() if hasattr(qp, "keys") else ()
    for key in keys:
        raw_key = str(key)
        if not (raw_key.startswith("type[") and raw_key.endswith("]") and raw_key[5:-1].isdigit()):
            continue
        question_id = int(raw_key[5:-1])
        question = questions.get(question_id)
        value = _one(qp, raw_key)
        # Round 10: a card's View select also offers Differences between roles and Compare two
        # periods for Change / Number questions (trends10.VIEWS_BY_KIND).
        allowed_views = set(VALID_TYPES_BY_QUESTION.get(question.type, ())) if question is not None else set()
        if question is not None:
            from . import trends10 as T10
            allowed_views |= set(T10.VIEWS_BY_KIND.get(
                "choice" if question.type in ("choice", "checks", "moment", "subject") else question.type, ()))
        if (question is not None and value in allowed_views
                and question_id not in {qid for qid, _ in chart_types}):
            chart_types.append((question_id, value))
    for key in keys:
        raw_key = str(key)
        if not (raw_key.startswith("atype[") and raw_key.endswith("]")):
            continue
        chart_id = raw_key[6:-1]
        kind, _, raw_id = chart_id.partition(":")
        allowed_id = ((kind == "category" and (raw_id in ("compare", "selection") or
                       raw_id.isdigit() and int(raw_id) in (category_ids or set()))) or
                      (kind == "group" and (raw_id in ("compare", "selection") or
                       raw_id.isdigit() and int(raw_id) in (group_ids or set()))) or
                      (kind == "dose" and raw_id == "wellbeing") or
                      kind in ("change", "trend") or
                      (kind == "q" and raw_id.isdigit() and int(raw_id) in questions) or
                      (kind == "one" and raw_id == "selection") or
                      (kind == "number" and raw_id in {
                          str(question.unit_key) for question in questions.values()
                          if question.type == "number" and question.unit_key}))
        value = _one(qp, raw_key)
        if allowed_id and value in CHART_SCALE and chart_id not in {item[0] for item in aggregate_chart_types}:
            aggregate_chart_types.append((chart_id, value))
    aggregate_views = []
    for key in keys:
        raw_key = str(key)
        if not (raw_key.startswith("aview[") and raw_key.endswith("]")):
            continue
        item_id = raw_key[6:-1]
        kind, _, raw_id = item_id.partition(":")
        allowed_id = ((kind == "group" and raw_id.isdigit() and int(raw_id) in (group_ids or set())) or
                      (kind == "category" and raw_id.isdigit() and int(raw_id) in (category_ids or set())))
        value = _one(qp, raw_key)
        if allowed_id and value in ("over_time", "gap", "before_after") \
                and item_id not in {item[0] for item in aggregate_views}:
            aggregate_views.append((item_id, value))
    item_value_modes = []
    for key in keys:
        raw_key = str(key)
        if not (raw_key.startswith("vmode[") and raw_key.endswith("]")):
            continue
        item_id = raw_key[6:-1]
        kind, _, raw_id = item_id.partition(":")
        allowed_id = ((kind == "group" and raw_id.isdigit() and int(raw_id) in (group_ids or set())) or
                      (kind == "category" and raw_id.isdigit() and int(raw_id) in (category_ids or set())))
        value = _one(qp, raw_key)
        if allowed_id and value in VALUE_MODES and item_id not in {item[0] for item in item_value_modes}:
            item_value_modes.append((item_id, value))
    matrix_row_modes = []
    for key in keys:
        raw_key = str(key)
        if not (raw_key.startswith("mrow[") and raw_key.endswith("]") and raw_key[5:-1].isdigit()):
            continue
        question_id = int(raw_key[5:-1])
        question = questions.get(question_id)
        value = _one(qp, raw_key)[:60]
        allowed = {str(row.get("id")) for row in (question.matrix_rows or [])} if question is not None \
            and question.type == "matrix" else set()
        if value in allowed and question_id not in {qid for qid, _ in matrix_row_modes}:
            matrix_row_modes.append((question_id, value))
    item_line_modes = []
    for key in keys:
        raw_key = str(key)
        if not (raw_key.startswith("lines[") and raw_key.endswith("]")):
            continue
        item_id = raw_key[6:-1]
        kind, _, raw_id = item_id.partition(":")
        allowed_id = ((kind == "group" and raw_id.isdigit() and int(raw_id) in (group_ids or set())) or
                      (kind == "category" and raw_id.isdigit() and int(raw_id) in (category_ids or set())) or
                      (item_id.startswith("q") and item_id[1:].isdigit()
                       and int(item_id[1:]) in questions))
        value = _one(qp, raw_key)
        if allowed_id and value in ("role", "subject", "combined") \
                and item_id not in {item[0] for item in item_line_modes}:
            item_line_modes.append((item_id, value))
    # Round 10: Compare two periods picks its default periods itself (the most recent holiday,
    # else the previous and the last 4 weeks); questionnaires are never a silent default.
    question_ids = _ids(_many(qp, "questions", "question"), set(questions))
    from . import trends10 as T10
    answer_type = T10.valid_type_key(_one(qp, "type", "answer_type"))
    one_type = _one(qp, "one")[:24]
    return DynamicsQuery(
        view_as=view_as,
        compare=_choice(_one(qp, "compare"), COMPARE, "role"),
        subjects=subjects, roles=roles, questionnaires=questionnaires, authors=authors,
        moments=moments, weekdays=tuple(weekdays), categories=categories, groups=groups,
        questions=question_ids,
        question_keys=tuple(_indicator_key(questions[qid]) for qid in question_ids),
        answer_type=answer_type,
        show_as="one" if _one(qp, "show_as") == "one" else "separate",
        one_type=one_type,
        spread=_one(qp, "spread") != "0",
        weekly_view=_choice(_one(qp, "weekly"), WEEKLY_VIEWS, "days"),
        aggregate_views=tuple(aggregate_views[:MAX_FILTER_VALUES]),
        item_value_modes=tuple(item_value_modes[:MAX_FILTER_VALUES]),
        matrix_row_modes=tuple(matrix_row_modes[:MAX_FILTER_VALUES]),
        item_line_modes=tuple(item_line_modes[:MAX_FILTER_VALUES]),
        value_mode=_choice(_one(qp, "value_mode"), VALUE_MODES, "normalised"),
        schedule_times=schedule_times, time_of_day=time_of_day,
        period=period, date_from=date_from, date_to=date_to, move=move,
        step=_choice(raw_step, STEPS, default_step),
        measure=_choice(_one(qp, "measure", "show"), MEASURES, "average"),
        band=_bool(qp, "band"), answers_count=_bool(qp, "answers_count", "count"),
        chart_scale=_choice(_one(qp, "chart_scale", default=chart_alias), CHART_SCALE, "lines"),
        chart_yesno=_choice(_one(qp, "chart_yesno", default=chart_alias), CHART_YESNO, "bars"),
        chart_choice=_choice(_one(qp, "chart_choice", default=chart_alias), CHART_CHOICE, "stacked"),
        small=_bool(qp, "small"), y_axis=_choice(_one(qp, "y_axis", "y"), Y_AXES, "full"),
        include_optional=_bool(qp, "include_optional", "opt", default=True),
        trend=_bool(qp, "trend"), completion=_bool(qp, "completion", "compl"),
        a=raw_a, b=raw_b,
        a_from=_day(_one(qp, "a_from")), a_to=_day(_one(qp, "a_to")),
        b_from=_day(_one(qp, "b_from")), b_to=_day(_one(qp, "b_to")),
        chart_types=tuple(chart_types[:MAX_FILTER_VALUES]),
        aggregate_chart_types=tuple(aggregate_chart_types[:MAX_FILTER_VALUES]),
    )


def project_questions(project: Campaign | None) -> list[Question]:
    """Questions already attached to this session, without a query per stage."""
    if project is None:
        return []
    try:
        db = object_session(project)
    except Exception:  # small pure-test project doubles are intentionally unmapped
        db = None
    stage_ids = [stage.id for stage in live_stages(project)]     # Round 13: never a draft's questions
    if not stage_ids or db is None:
        return []
    return list(db.scalars(select(Question).where(Question.stage_id.in_(stage_ids))).all())


# ------------------------------------------------------------------ access

def chart_policy(db: Session, project_id: int) -> dict[str, bool]:
    row = db.get(ProjectChartAccess, project_id)
    return {"reader": True if row is None else bool(row.readers),
            "teacher": False if row is None else bool(row.teachers),
            "parent": False if row is None else bool(row.parents),
            "student": False if row is None else bool(row.student)}


def has_chart_access(db: Session, project_id: int, email: str | None) -> bool:
    if access.is_owner(db, email):
        return True
    member = access.membership(db, project_id, email)
    if member is None:
        return False
    if member.is_admin:
        return True
    if member.trends_access is not None:
        return bool(member.trends_access)
    policy = chart_policy(db, project_id)
    if member.role == "reader" or member.read_access:
        return policy["reader"]
    return policy.get(member.role, False)


def set_chart_policy(db: Session, project_id: int, *, readers: bool, teachers: bool,
                     parents: bool, student: bool) -> ProjectChartAccess:
    row = db.get(ProjectChartAccess, project_id)
    if row is None:
        row = ProjectChartAccess(project_id=project_id)
        db.add(row)
    row.readers, row.teachers, row.parents, row.student = (
        bool(readers), bool(teachers), bool(parents), bool(student))
    row.updated_at = utcnow()
    db.flush()
    # Access loss deletes personal views immediately; shared views survive.
    for member in db.scalars(select(ProjectMember).where(ProjectMember.project_id == project_id)).all():
        if not has_chart_access(db, project_id, member.email):
            db.execute(delete(SavedChartView).where(
                SavedChartView.project_id == project_id,
                SavedChartView.owner_email == member.email,
                SavedChartView.shared.is_(False)))
    return row


# ---------------------------------------------------------------- saved views

def visible_views(db: Session, project_id: int, email: str, lang: str = "fr") -> list[SavedChartView]:
    email = norm(email)
    views = list(db.scalars(select(SavedChartView).where(
        SavedChartView.project_id == project_id,
        (SavedChartView.shared.is_(True) | (SavedChartView.owner_email == email)))
        .order_by(SavedChartView.is_default.desc(), SavedChartView.shared.desc(),
                  SavedChartView.name, SavedChartView.id)).all())
    questions = list(db.scalars(select(Question).join(Stage).where(
        Stage.campaign_id == project_id)).all())
    replacements = {
        question.key: ((question.labels or {}).get(lang) or (question.labels or {}).get("fr") or "")
        for question in questions
    }
    for view in views:
        display_name = view.name
        for key in sorted(replacements, key=len, reverse=True):
            display_name = display_name.replace(key, replacements[key])
        view.display_name = " ".join(display_name.split()) or "—"
    return views


def default_view(db: Session, project_id: int) -> SavedChartView | None:
    return db.scalar(select(SavedChartView).where(
        SavedChartView.project_id == project_id, SavedChartView.shared.is_(True),
        SavedChartView.is_default.is_(True)).order_by(SavedChartView.id).limit(1))


def query_from_saved_view(qp, project: Campaign, views: Sequence[SavedChartView],
                          default: SavedChartView | None = None
                          ) -> tuple[DynamicsQuery, SavedChartView | None, bool]:
    """Resolve URL state while retaining the loaded view as an editable baseline."""
    raw_view = qp.get("view")
    selected = next((view for view in views if str(view.id) == str(raw_view)), None)
    explicit = (any(key in qp for key in DYNAMICS_SETTING_KEYS)
                or any(str(key).startswith(("type[", "atype[", "aview[", "vmode[", "mrow[", "lines["))
                       for key in qp.keys()))
    if selected is None and raw_view is None and not explicit:
        selected = default
    source = qp if explicit else selected.params if selected is not None else qp
    query = parse_query(source, project)
    baseline = parse_query(selected.params, project) if selected is not None else None
    return query, selected, bool(baseline is not None and query != baseline)


def unrestored_saved_items(view: SavedChartView | None, project: Campaign,
                           options: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[dict[str, str]]:
    """Describe every saved filter value that is no longer available.

    Parsing intentionally drops stale ids for safety.  This companion report
    preserves the user's understanding of what was dropped instead of
    silently widening the result.
    """
    if view is None:
        return []
    aliases = {
        "questionnaires": "questionnaires", "q": "questionnaires",
        "categories": "categories", "cat": "categories",
        "groups": "groups", "grp": "groups",
        "questions": "questions", "question": "questions",
        "subjects": "subjects", "subj": "subjects",
        "roles": "roles", "role": "roles",
        "authors": "authors", "au": "authors",
        "moments": "moments", "mo": "moments",
        "weekdays": "weekdays", "wd": "weekdays",
        "schedule_times": "schedule_times", "schedule_time": "schedule_times",
        "time_of_day": "time_of_day", "tod": "time_of_day",
    }
    out: list[dict[str, str]] = []
    for raw_field, raw_values in (view.params or {}).items():
        field = aliases.get(str(raw_field))
        if field is None:
            continue
        available = {str(item.get("value")): str(item.get("label") or item.get("value"))
                     for item in options.get(field, ())}
        values = raw_values if isinstance(raw_values, (list, tuple)) else [raw_values]
        for value in values:
            if str(value) not in available:
                out.append({"field": field, "value": str(value), "reason": "unavailable"})
    return out


def save_view(db: Session, project_id: int, email: str, name: str, params: Mapping[str, Any],
              *, shared: bool = False, is_default: bool = False, admin: bool = False) -> SavedChartView:
    if not has_chart_access(db, project_id, email):
        raise PermissionError("charts_required")
    name = " ".join((name or "").split())[:MAX_VIEW_NAME]
    if not name:
        raise ValueError("name_required")
    if (shared or is_default) and not admin:
        raise PermissionError("project_admin_required")
    if is_default:
        shared = True
        for old in db.scalars(select(SavedChartView).where(
                SavedChartView.project_id == project_id, SavedChartView.is_default.is_(True))).all():
            old.is_default = False
    safe = dict(list(dict(params).items())[:MAX_SAVED_PARAMS])
    row = SavedChartView(project_id=project_id, owner_email=norm(email), name=name,
                         shared=bool(shared), is_default=bool(is_default), params=safe,
                         created_at=utcnow(), updated_at=utcnow())
    db.add(row)
    try:
        db.flush()
    except IntegrityError as exc:
        raise ValueError("name_exists") from exc
    return row


def overwrite_view(db: Session, row: SavedChartView, email: str, params: Mapping[str, Any],
                   *, admin: bool = False) -> None:
    """Replace a loaded view's complete setup without changing its identity."""
    if row.shared:
        if not admin:
            raise PermissionError("project_admin_required")
    elif norm(row.owner_email) != norm(email):
        raise PermissionError("view_forbidden")
    row.params = dict(list(dict(params).items())[:MAX_SAVED_PARAMS])
    row.updated_at = utcnow()
    db.flush()


def _view_editable(row: SavedChartView, email: str, admin: bool) -> bool:
    return norm(row.owner_email) == norm(email) or bool(admin and row.shared)


def rename_view(db: Session, row: SavedChartView, email: str, name: str, *, admin: bool = False) -> None:
    if not _view_editable(row, email, admin):
        raise PermissionError("view_forbidden")
    name = " ".join((name or "").split())[:MAX_VIEW_NAME]
    if not name:
        raise ValueError("name_required")
    row.name, row.updated_at = name, utcnow()
    try:
        db.flush()
    except IntegrityError as exc:
        raise ValueError("name_exists") from exc


def delete_view(db: Session, row: SavedChartView, email: str, *, admin: bool = False) -> None:
    if not _view_editable(row, email, admin):
        raise PermissionError("view_forbidden")
    if row.is_default:
        raise ValueError("default_view")
    db.delete(row)
    db.flush()


def set_default_view(db: Session, row: SavedChartView, *, admin: bool) -> None:
    if not admin or not row.shared:
        raise PermissionError("project_admin_required")
    for old in db.scalars(select(SavedChartView).where(
            SavedChartView.project_id == row.project_id, SavedChartView.is_default.is_(True))).all():
        old.is_default = False
    row.is_default, row.updated_at = True, utcnow()
    db.flush()


# ---------------------------------------------------------------- data model

@dataclass(frozen=True)
class AnswerRecord:
    entry_id: int
    day: date
    stage_id: int
    stage_name: str
    question_id: int
    indicator_key: str
    title: str
    kind: str
    value: Any
    role: str
    email: str
    author_key: str
    author_label: str
    anonymous: bool
    subject_id: int | None
    subject_label: str
    subject_explicit: bool
    moment_id: int | None
    moment_label: str
    weekday: int
    optional: bool
    option_labels: Mapping[str, str] = field(default_factory=dict)
    scale_min: int = 1
    scale_max: int = 5
    question_key: str = ""
    # Round 10: the question's link group (``links.group_key``), None when unlinked.
    link_id: str | None = None
    category_id: int | None = None
    group_id: int | None = None
    period_key: str | None = None
    completed_at: datetime | None = None
    unit_key: str | None = None
    unit_label: str = ""
    decimals: int = 0
    number_min: float | None = None
    number_max: float | None = None
    # Canonical Round-9 direction.  Keep it on the authorised record so every
    # downstream presentation decision uses the same resolver.
    direction: str = "higher"
    matrix_row_key: str | None = None
    matrix_row_label: str = ""
    matrix_column_key: str | None = None
    matrix_column_label: str = ""
    # Round 12: "day" or "week" for an answer of a weekly questionnaire, "" for every other one.
    weekly_scope: str = ""


# ------------------------------------------------------------ weekly questionnaires (Round 12)

def weekly_records(records: Sequence[AnswerRecord], view: str, step: str = "week") -> list[AnswerRecord]:
    """The answers an Over-time card draws for the chosen switch position.

    Answers of other questionnaires always stay.  A week summary has no day, so a daily axis
    never shows one, whatever the switch says.
    """
    drop = {W.SCOPE_WEEK} if view == "days" else {W.SCOPE_DAY} if view == "summaries" else set()
    if step == "day":
        drop.add(W.SCOPE_WEEK)
    return [row for row in records if row.weekly_scope not in drop]


def without_summaries(records: Sequence[AnswerRecord]) -> list[AnswerRecord]:
    """One figure for several answers never mixes days and week summaries: the days win."""
    days = [row for row in records if getattr(row, "weekly_scope", "") != W.SCOPE_WEEK]
    return days or list(records)


def one_weekly_kind(records: Sequence[AnswerRecord], compare: str = "role") -> list[AnswerRecord]:
    """For the views without the Days / Week summaries switch: days, and week summaries only for a
    line that has no day answers at all (a questionnaire answered for whole weeks only)."""
    def line(row: AnswerRecord):
        who = (row.role if compare in ("role", "subject", "combined") else
               row.author_key if compare == "teacher" else
               row.stage_id if compare == "questionnaire" else "")
        what = (row.category_id if row.kind == "scale" and row.category_id is not None
                else row.indicator_key)
        return who, what

    if not any(row.weekly_scope == W.SCOPE_WEEK for row in records):
        return list(records)
    with_days = {line(row) for row in records if row.weekly_scope != W.SCOPE_WEEK}
    return [row for row in records
            if row.weekly_scope != W.SCOPE_WEEK or line(row) not in with_days]


def averaging_units(pairs: Iterable[tuple[AnswerRecord, float]]) -> list[float]:
    """Values that count equally in an average.

    Weekly questionnaires: a respondent's answers are averaged per week, then over the weeks of
    the period, so one respondent is one value however many days they filled in.  Every answer
    of the other questionnaires stays its own value, as before.
    """
    units: list[float] = []
    weeks: dict[str, dict[date, list[float]]] = defaultdict(lambda: defaultdict(list))
    for row, value in pairs:
        if getattr(row, "weekly_scope", ""):
            weeks[row.email][W.monday_of(row.day)].append(value)
        else:
            units.append(value)
    for by_week in weeks.values():
        means = [sum(values) / len(values) for values in by_week.values()]
        units.append(sum(means) / len(means))
    return units


@dataclass(frozen=True)
class WeekUnit:
    """One expected week of one respondent in a weekly questionnaire."""
    email: str
    monday: date
    start: date
    end: date
    due: date
    until: date | None          # last catch-up day, only for a week without a questionnaire
    has_entries: bool
    on_time: bool


def weekly_units(db: Session, stage: Stage, people: Mapping[str, User | None],
                 entries: Iterable[Entry], start: date, end: date, today: date, cal,
                 cancelled: date | None) -> list[WeekUnit]:
    """The expected weeks that touch ``start``–``end``, by the rules of ``weekly.completion``: an off
    week is optional, a week counts from its due day or from its first questionnaire, and however
    many questionnaires it has it is one week.  ``on_time`` is always ``weekly.week_state``'s."""
    filled: dict[tuple[int, date], list[Entry]] = defaultdict(list)
    for entry in entries:
        if entry.stage_id == stage.id and (parsed := W.parse_key(entry.period_key or "")) is not None:
            filled[(entry.user_id, W.monday_of(parsed[1]))].append(entry)
    out = []
    for monday in W.expected_weeks(stage, min(end, today)):
        first = max(monday, stage.start_date or monday)
        last = min(monday + timedelta(days=6), stage.end_date or date.max)
        if last < start or first > end or W.off_kind(db, stage, monday, cal):
            continue
        for email, user in people.items():
            has = user is not None and (user.id, monday) in filled
            if cancelled is not None and last >= cancelled and not has:
                continue
            due = W.effective_due(db, stage, monday, email, cal)
            if not has and due > today:
                continue
            until = W.catchup_end(db, stage, monday, email, cal)
            # Same rule as weekly.week_state: on time when one questionnaire of the week was sent by the
            # catch-up end (computed here from the already loaded entries instead of one query per week).
            on_time = has and any(W.sent_day(entry) <= until for entry in filled[(user.id, monday)])
            out.append(WeekUnit(email, monday, first, last, due, None if has else until, has, on_time))
    return out


def _label(item: ListItem | None, lang: str) -> str:
    return lists.label(item, lang) if item else ""


def _fmt_num(value: float | int | None, lang: str = "en") -> str:
    if value is None:
        return "—"
    s = str(Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
    if s.endswith(".0"):
        s = s[:-2]
    return s if lang == "en" else s.replace(".", ",")


def _fmt_change(value: float | int | None, lang: str = "en") -> str:
    text = _fmt_num(value, lang)
    return f"+{text}" if value is not None and value > 0 else text


def _fmt_fixed(value: float | int | None, decimals: int, lang: str = "en") -> str:
    if value is None:
        return "—"
    text = f"{Decimal(str(value)):.{decimals}f}"
    return text if lang == "en" else text.replace(".", ",")


def _event_tile_level(question_type: str, value: Any, minimum: float | int | None,
                      maximum: float | int | None, direction: str = "better") -> int | None:
    """Map one event answer to the fixed five-band heatmap palette."""
    if value == "na" or value is None:
        return None
    if direction == "none":
        return None
    if question_type == "yesno":
        level = 5 if value is True else 1 if value is False else None
        return 6 - level if level is not None and direction == "worse" else level
    if question_type == "change":
        lo, hi = -2.0, 2.0
    elif question_type in ("scale", "number", "duration"):
        if (not isinstance(value, (int, float)) or isinstance(value, bool)
                or minimum is None or maximum is None or maximum <= minimum):
            return None
        lo, hi = float(minimum), float(maximum)
    else:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    position = max(0.0, min(1.0, (float(value) - lo) / (hi - lo)))
    level = max(1, min(5, floor(1.5 + 4 * position)))
    return 6 - level if direction == "worse" else level


def _role(entry: Entry, member: ProjectMember | None) -> str:
    return entry.author_role if entry.author_role in ROLES else (member.role if member and member.role in ROLES
                                                                  else TEACHER)


def _explicit_list_answer(entry: Entry, questions: Sequence[Question], kind: str) -> int | None:
    for question in questions:
        if question.type != kind:
            continue
        raw = (entry.answers or {}).get(question.key)
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
    return None


def answer_records(db: Session, project: Campaign, query: DynamicsQuery, tz, lang: str, t,
                   *, viewer_email: str, viewer_role: str, viewer_is_admin: bool) -> list[AnswerRecord]:
    stages = live_stages(project)                                 # Round 13: a draft's answers stay out
    stage_ids = {s.id for s in stages}
    questions = list(db.scalars(select(Question).where(Question.stage_id.in_(stage_ids))).all()) if stage_ids else []
    direction_rows = db.execute(select(
        QuestionCategory.id, QuestionCategory.direction,
        QuestionGroup.id, QuestionGroup.direction).outerjoin(
        QuestionGroup, QuestionGroup.category_id == QuestionCategory.id).where(
        QuestionCategory.project_id == project.id)).all()
    category_directions = {category_id: category_direction
                           for category_id, category_direction, _group_id, _group_direction
                           in direction_rows}
    group_directions = {group_id: group_direction
                        for _category_id, _category_direction, group_id, group_direction
                        in direction_rows if group_id is not None}
    direction_by_question = {question.id: core9.effective_direction({
        "chart_direction": question.chart_direction,
        "group_direction": group_directions.get(question.group_id),
        "category_direction": category_directions.get(question.category_id),
    }) for question in questions}
    q_by_stage: dict[int, list[Question]] = defaultdict(list)
    for question in questions:
        q_by_stage[question.stage_id].append(question)
    list_options = qstore.list_options(db)
    qdict = {q.id: qstore.to_dict(q, list_options) for q in questions}
    # Link identities once per question, not once per answer (perf: heatmap budget test).
    indicator_keys = {q.id: _indicator_key(q) for q in questions}
    link_ids = {q.id: links.group_key(q) for q in questions}
    entries = list(db.scalars(select(Entry).where(Entry.stage_id.in_(stage_ids))
                              .options(selectinload(Entry.user), selectinload(Entry.stage))).all()) \
        if stage_ids else []
    members = {norm(row.email): row for row in db.scalars(select(ProjectMember).where(
        ProjectMember.project_id == project.id)).all()}
    assigned: dict[str, list[int]] = defaultdict(list)
    for row in db.scalars(select(ProjectTeacherSubject).where(
            ProjectTeacherSubject.project_id == project.id)
            .order_by(ProjectTeacherSubject.email, ProjectTeacherSubject.position)).all():
        assigned[norm(row.email)].append(row.subject_id)
    item_ids: set[int] = set()
    for entry in entries:
        if entry.subject_id:
            item_ids.add(entry.subject_id)
        for question in q_by_stage.get(entry.stage_id, ()):
            if question.type in ("subject", "moment"):
                raw = (entry.answers or {}).get(question.key)
                if isinstance(raw, int) and not isinstance(raw, bool):
                    item_ids.add(raw)
    item_ids.update(subject_id for values in assigned.values() for subject_id in values)
    items = {x.id: x for x in db.scalars(select(ListItem).where(ListItem.id.in_(item_ids))).all()} if item_ids else {}
    cal = calendar_for(db, project)
    anon_cache = anonymity.AnonCache(db)
    entry_emails = {norm(entry.user.email) for entry in entries}
    anon_cache._prefs = {row.email: row for row in db.scalars(select(AccountPref).where(
        AccountPref.email.in_(entry_emails))).all()} if entry_emails else {}
    out: list[AnswerRecord] = []
    for entry in entries:
        stage = entry.stage
        if stage is None:
            continue
        day = entry.observed_on or F.entry_day(entry, tz)
        if stage.periodicity == P.ONCE and stage.start_date is not None:
            day = stage.start_date
        parsed = W.parse_key(entry.period_key or "") if W.is_weekly(stage) else None
        scope = parsed[0] if parsed else ""
        if scope == W.SCOPE_WEEK:
            # Its Monday can lie before a questionnaire that starts in the middle of the week.
            day = max(parsed[1], stage.start_date or parsed[1])
        member = members.get(norm(entry.user.email))
        role = _role(entry, member)
        if viewer_role == TEACHER and role == STUDENT:
            continue                         # teachers never see self-assessment
        sqs = q_by_stage.get(stage.id, ())
        if stage.periodicity == S.CUSTOM and entry.subject_id:
            subject_id, explicit = entry.subject_id, True
        elif (explicit_id := _explicit_list_answer(entry, sqs, "subject")) is not None:
            subject_id, explicit = explicit_id, True
        elif role == TEACHER and len(assigned.get(norm(entry.user.email), ())) == 1:
            subject_id, explicit = assigned[norm(entry.user.email)][0], False
        else:
            subject_id, explicit = None, False
        subject_label = _label(items.get(subject_id), lang) \
            if subject_id else t("r7d.no_subject")
        moment_id = _explicit_list_answer(entry, sqs, "moment")
        moment_label = _label(items.get(moment_id), lang) \
            if moment_id else t("r7d.no_moment")
        author = anonymity.author_display(
            db, entry, anonymity.ADMIN_VIEW if viewer_is_admin else anonymity.READER_VIEW,
            role=role, subject_id=subject_id, subject_label=subject_label,
            t=t, lang=lang, cache=anon_cache)
        optional = (W.off_kind(db, stage, parsed[1], cal) is not None if scope == W.SCOPE_WEEK else
                    cal.day_kind(day, school_days_only=stage.school_days_only) is not None)
        if optional and not query.include_optional:
            continue
        for question in sqs:
            if question.type not in CHART_TYPES or question.key not in (entry.answers or {}):
                continue
            data = qdict[question.id]
            option_labels = {
                str(option["id"]): (option.get("label", {}).get(lang)
                                     or option.get("label", {}).get("fr")
                                     or str(option["id"]))
                for option in data.get("options", [])
            }
            raw_answer = entry.answers[question.key]
            matrix_values = []
            if question.type == "matrix" and isinstance(raw_answer, dict):
                row_by_id = {row["id"]: row for row in data.get("matrix_rows", [])}
                col_by_id = {col["id"]: col for col in data.get("matrix_columns", [])}
                for row in data.get("matrix_rows", []):
                    for col in data.get("matrix_columns", []):
                        cell_key = f"{row['id']}|{col['id']}"
                        if cell_key in raw_answer:
                            matrix_values.append((raw_answer[cell_key], row["id"],
                                                  (row.get("label") or {}).get(lang, ""), col["id"],
                                                  (col.get("label") or {}).get(lang, "")))
            else:
                matrix_values = [(raw_answer, None, "", None, "")]
            for answer_value, matrix_row_key, matrix_row_label, matrix_col_key, matrix_col_label in matrix_values:
                out.append(AnswerRecord(
                entry.id, day, stage.id, C.stage_title(stage, lang), question.id,
                indicator_keys[question.id],
                data["label"][lang], question.type, answer_value, role,
                norm(entry.user.email), author.key, author.label, author.anonymous,
                subject_id, subject_label, explicit, moment_id, moment_label,
                # A week summary has no weekday (it is not a Monday answer).
                -1 if scope == W.SCOPE_WEEK else day.weekday(), optional,
                option_labels,
                float(data.get("min") if data.get("min") is not None else (-2 if question.type == "change" else 1)),
                float(data.get("max") if data.get("max") is not None else (2 if question.type == "change" else 5)),
                question.key, link_ids[question.id], question.category_id, question.group_id,
                entry.period_key, entry.created_at,
                question.unit_key, (data.get("unit_labels") or {}).get(lang, ""),
                int(question.decimals or 0),
                float(question.min) if question.type in ("number", "duration") and question.min is not None else None,
                float(question.max) if question.type in ("number", "duration") and question.max is not None else None,
                direction_by_question[question.id], matrix_row_key, matrix_row_label,
                matrix_col_key, matrix_col_label, scope))
    if not viewer_is_admin:
        # Equal privacy-safe labels still need to be distinguishable in the
        # chart and its CSV.  Number only duplicate labels, in opaque-key order.
        duplicate_keys: dict[str, list[str]] = defaultdict(list)
        for record in out:
            if record.anonymous and record.author_key not in duplicate_keys[record.author_label]:
                duplicate_keys[record.author_label].append(record.author_key)
        numbered = {key: f"{label} · {index}"
                    for label, keys in duplicate_keys.items() if len(keys) > 1
                    for index, key in enumerate(sorted(keys), 1)}
        out = [replace(record, author_label=numbered.get(record.author_key, record.author_label))
               for record in out]
    return _filter_records(out, query)


def _hierarchy_match(category_id: int | None, group_id: int | None,
                     categories: set[int] | Sequence[int], groups: set[int] | Sequence[int],
                     separate: bool = False) -> bool:
    """Whether a question/answer belongs to the selected categories and groups.

    ``separate`` (Over-time lens): groups A.1, A.2 plus category B mean "A.1, A.2 and B",
    three chart cards.  Otherwise the tree narrows: category AND group.
    """
    if separate and (categories or groups):
        return (category_id in categories) or (group_id in groups)
    return ((not categories or category_id in categories)
            and (not groups or group_id in groups))


def _filter_records(records: list[AnswerRecord], q: DynamicsQuery) -> list[AnswerRecord]:
    if q.empty_selection:
        return []
    subjects, roles, stages = set(q.subjects), set(q.roles), set(q.questionnaires)
    authors, moments, weekdays = set(q.authors), set(q.moments), set(q.weekdays)
    categories, groups = set(q.categories), set(q.groups)
    question_ids = set(q.questions)
    # The linked set comes from the selected Question rows (their link identity), never from
    # the records that survived the role filter: F.1 in the Teacher wording + role Student
    # must still show the Student answers of the linked group.
    linked_indicators = set(q.question_keys) or {
        record.indicator_key for record in records if record.question_id in question_ids}
    return [r for r in records
            if (q.compare not in ("teacher", "subject") or r.role == TEACHER)
            if (not subjects or (r.subject_id or 0) in subjects)
            and (not roles or r.role in roles)
            and (not stages or r.stage_id in stages)
            and (not authors or r.author_key in authors)
            and (not moments or (r.moment_id or 0) in moments)
            and (not weekdays or r.weekday in weekdays)
            and _hierarchy_match(r.category_id, r.group_id, categories, groups,
                                 q.separate_selections)
            and (not question_ids or r.indicator_key in linked_indicators)
            and (not q.answer_type or _record_type_key(r) == q.answer_type)]


def _record_type_key(record: AnswerRecord) -> str:
    """The public answer-type key without importing Trends at module import time."""
    if record.kind == "scale":
        lo = int(record.scale_min)
        hi = int(record.scale_max)
        return f"scale_{lo}_{hi}"
    if record.kind in ("choice", "checks", "moment", "subject"):
        return "choice"
    return record.kind


def _question_type_key(question: Question) -> str:
    if question.type == "scale":
        return f"scale_{int(question.min if question.min is not None else 1)}_{int(question.max if question.max is not None else 5)}"
    if question.type in ("choice", "checks", "moment", "subject"):
        return "choice"
    return question.type


CHART_PAGE_SIZE = 12


def paginate_charts(model: dict[str, Any], query_params: Mapping[str, Any], path: str) -> dict[str, Any]:
    """Render one bounded page of chart cards.

    Page 2 contains cards 13–24 rather than the first 24 again.  The normal
    link therefore stays light without JavaScript; the small enhancement may
    append that bounded fragment to the cards already in the browser.
    """
    charts = list(model.get("charts") or [])
    try:
        page = max(1, min(100, int(query_params.get("chart_page") or 1)))
    except (TypeError, ValueError):
        page = 1
    offset = CHART_PAGE_SIZE * (page - 1)
    limit = offset + CHART_PAGE_SIZE
    model["charts_total"] = len(charts)
    shown = charts[offset:limit]
    model["charts"] = shown
    model["timeline_charts"] = [chart for chart in shown if not chart.get("snapshot")]
    model["snapshot_charts"] = [chart for chart in shown if chart.get("snapshot")]
    model["charts_page"] = page
    model["charts_shown_from"] = offset + 1 if shown else 0
    model["charts_shown_to"] = offset + len(shown)
    if len(charts) > limit:
        items = [(key, value) for key, value in getattr(query_params, "multi_items", lambda: list(query_params.items()))()
                 if key != "chart_page"]
        items.append(("chart_page", str(page + 1)))
        model["charts_more"] = {"shown": offset + len(shown), "total": len(charts),
                                "next": min(CHART_PAGE_SIZE, len(charts) - limit),
                                "url": f"{path}?{urlencode(items)}#chart-more"}
    else:
        model["charts_more"] = None
    return model


def normalize_full_selection(query: "DynamicsQuery", options: Mapping[str, Sequence[Mapping[str, Any]]]) -> "DynamicsQuery":
    """A filter that selects every offered option is no filter at all.

    The form always submits every checked box, so one click (e.g. on a period button)
    turned "all categories/groups/roles…" into an explicit list and silently switched the
    page into the narrowed mode (one aggregate chart, missing roles). Normalising here keeps
    the default state stable whatever the user clicks.
    """
    changes = {}
    for field in ("subjects", "roles", "questionnaires", "authors", "moments", "weekdays",
                  "categories", "groups", "questions"):
        selected = getattr(query, field, ())
        offered = {row["value"] for row in options.get(field, ())}
        if selected and offered and offered <= set(selected):
            changes[field] = ()
    return replace(query, **changes) if changes else query


def filter_options(records: Sequence[AnswerRecord], project: Campaign, lang: str = "en", t=None) -> dict[str, list[dict]]:
    def unique(key, label, source=None):
        vals = {(key(r), label(r)) for r in (records if source is None else source)}
        return [{"value": v, "label": l} for v, l in sorted(vals, key=lambda x: str(x[1]).lower())]
    author_groups: dict[str, dict[str, Any]] = {}
    for record in records:
        if record.role != TEACHER:
            continue
        row = author_groups.setdefault(record.author_key, {
            "value": record.author_key, "name": record.author_label, "subjects": set(),
            "anonymous": record.anonymous})
        if record.subject_label:
            row["subjects"].add(record.subject_label)
    author_options = []
    for row in author_groups.values():
        subjects = ", ".join(sorted(row["subjects"], key=str.lower))
        label = row["name"] if row["anonymous"] or not subjects else f"{row['name']} · {subjects}"
        author_options.append({"value": row["value"], "label": label})
    author_options.sort(key=lambda row: row["label"].lower())
    moments = unique(lambda r: r.moment_id or 0, lambda r: r.moment_label)
    order_words = {
        "fr": ("matin", "après-midi", "soir"),
        "lt": ("rytas", "popietė", "vakaras"),
        "en": ("morning", "afternoon", "evening"),
    }.get(lang, ("morning", "afternoon", "evening"))
    moment_order = {label.casefold(): index for index, label in enumerate(order_words)}
    # Every time-of-day value present in the data is offered (known parts of the day first):
    # an option missing from the list would be silently dropped by the form's default submit.
    for row in moments:
        if not row["label"]:
            row["label"] = t("r7d.no_moment") if t else "No time of day"
    moments.sort(key=lambda row: (row["value"] == 0,
                                  moment_order.get(row["label"].casefold(), len(moment_order)),
                                  row["label"].casefold()))
    try:
        db = object_session(project)
    except Exception:  # pure helpers also accept the lightweight project doubles used by callers
        db = None
    categories = list(db.scalars(select(QuestionCategory).where(
        QuestionCategory.project_id == project.id).order_by(QuestionCategory.position,
                                                             QuestionCategory.id)).all()) if db else []
    groups = list(db.scalars(select(QuestionGroup).join(
        QuestionCategory, QuestionGroup.category_id == QuestionCategory.id).where(
        QuestionCategory.project_id == project.id).order_by(QuestionCategory.position,
                                                              QuestionGroup.position,
                                                              QuestionGroup.id)).all()) if db else []
    category_by_id = {row.id: row for row in categories}
    if db is not None:
        configured_moments = [
            {"value": int(option["id"]),
             "label": (option.get("label", {}).get(lang)
                       or option.get("label", {}).get("fr") or str(option["id"]))}
            for option in qstore.list_options(db)["moment"]
        ]
    else:
        configured_moments = [row for row in moments if row["value"] != 0]
    if not any(row["value"] == 0 for row in configured_moments):
        configured_moments.append({"value": 0,
                                   "label": t("r7d.no_moment") if t else "No time of day"})

    def hierarchy_label(code: str | None, labels: Mapping[str, str] | None) -> str:
        label = (labels or {}).get(lang) or (labels or {}).get("fr") or ""
        return f"{code} · {label}" if code else label

    return {
        "subjects": unique(lambda r: r.subject_id or 0, lambda r: r.subject_label),
        # One role vocabulary everywhere (Teacher, Parent, Student), in that order.
        "roles": sorted(unique(lambda r: r.role, lambda r: t(f"r8d.role.{r.role}") if t else r.role.title()),
                        key=lambda row: ROLE_ORDER.get(row["value"], len(ROLE_ORDER))),
        "questionnaires": [{"value": s.id, "label": C.tr(s.name, lang) or str(s.position)}
                            for s in live_stages(project)],
        "authors": author_options,
        "moments": moments,
        "weekdays": [{"value": day, "label": t(f"weekday.{day}") if t else str(day)}
                     for day in range(5)],
        "categories": [{"value": row.id, "label": hierarchy_label(row.code, row.labels)}
                       for row in categories],
        "groups": [{"value": row.id,
                    "label": (f"{hierarchy_label(category_by_id[row.category_id].code, category_by_id[row.category_id].labels)}"
                              f" › {hierarchy_label(row.code, row.labels)}")}
                   for row in groups if row.category_id in category_by_id],
        "questions": [{"value": question.id,
                       "label": ((question.labels or {}).get(lang)
                                 or (question.labels or {}).get("fr") or question.key)}
                      for question in project_questions(project)
                      if question.type in CHART_TYPES and not question.hidden],
        "schedule_times": [{"value": value, "label": t(f"r8d.schedule.{value}") if t else value.title()}
                           for value in SCHEDULE_MODES],
        "time_of_day": configured_moments,
    }


# ---------------------------------------------------------------- periods/slots

@dataclass(frozen=True)
class Window:
    start: date
    end: date
    previous_start: date
    previous_end: date
    step: str
    label: str
    # The request's "today" the window was resolved against (the app clock),
    # so helpers that only receive the window never fall back to the real date.
    today: date | None = field(default=None, compare=False)


def _project_end(project: Campaign, today: date) -> date:
    if project.start_date is None:
        explicit_dates = [value for stage in project.stages
                          for value in (stage.start_date, stage.end_date) if value is not None]
        return max([today, *explicit_dates])
    return C.campaign_end(project) or max(today, project.start_date)


def _questionnaire_window(project: Campaign, today: date, picked: tuple[int, ...]) -> tuple[date, date]:
    stages = [s for s in live_stages(project) if not picked or s.id in picked]
    current = next((s for s in stages if s.start_date and s.start_date <= today <= (s.end_date or today)), None)
    stage = current or (stages[-1] if stages else None)
    return ((stage.start_date, stage.end_date or today) if stage and stage.start_date
            else (project.start_date or today, _project_end(project, today)))


def live_stages(project: Campaign) -> list[Stage]:
    """Launched questionnaires only (Round 13, lifecycle13): drafts never appear in Trends, answered or not."""
    return [stage for stage in C.ordered_stages(project)
            if getattr(stage, "setup_state", "ready") == "ready"]


def prime_live_stages(project: Campaign, answered_stage_ids: set[int]) -> None:
    """Kept for callers: :func:`live_stages` no longer looks at answers, so there is nothing to seed."""
    return None

def resolve_window(project: Campaign, q: DynamicsQuery, today: date) -> Window:
    end_all = _project_end(project, today)
    if q.period == "this_week":
        start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=6)
    elif q.period == "4_weeks":
        # Four calendar-week columns, capped at today rather than including
        # unseen days from the remainder of the current week.
        end = today
        start = today - timedelta(days=today.weekday() + 21)
    elif q.period == "questionnaire":
        start, end = _questionnaire_window(project, today, q.questionnaires)
    elif q.period == "custom" and q.date_from and q.date_to:
        start, end = sorted((q.date_from, q.date_to))
    else:
        start, end = project.start_date or today, end_all
    project_start = project.start_date or start or today
    start, end = max(project_start, start), min(max(end_all, today), end)
    if start > end:
        start = end
    length = max(1, (end - start).days + 1)
    if q.move and q.period in ("this_week", "4_weeks", "custom"):
        shift = timedelta(days=length * q.move)
        start, end = start + shift, end + shift
    step = q.step
    if step == "auto":
        step = ("day" if q.period == "this_week"
                else "month" if length > 183 else "week")
    previous_end = start - timedelta(days=1)
    previous_start = previous_end - timedelta(days=length - 1)
    return Window(start, end, previous_start, previous_end, step,
                  f"{start.strftime('%d.%m.%Y')}–{end.strftime('%d.%m.%Y')}", today)


@dataclass
class Slot:
    key: str
    start: date
    end: date
    label: str
    sub: str = ""
    optional: str | None = None
    optional_label: str = ""
    expected: bool = False
    holiday_weeks: int = 0
    today: bool = False
    future: bool = False
    axis_label: str = ""
    today_offset: int | None = None


def _week_range_label(day: date, t) -> str:
    """Calendar week of ``day`` as the chart axes name it: "9–15 Nov", "30 Nov–6 Dec"."""
    monday = day - timedelta(days=day.weekday())
    sunday = monday + timedelta(days=6)

    def month(value: date) -> str:
        return t(f"r9t.month_short.{value.month}")

    if monday.month == sunday.month:
        return f"{monday.day}–{sunday.day} {month(sunday)}"
    return f"{monday.day} {month(monday)}–{sunday.day} {month(sunday)}"


def _month_end(day: date) -> date:
    nxt = date(day.year + (day.month == 12), day.month % 12 + 1, 1)
    return nxt - timedelta(days=1)


def slots_for(db: Session, project: Campaign, window: Window, lang: str, t,
              today: date | None = None) -> list[Slot]:
    today = today or window.today or date.today()
    cal, slots = calendar_for(db, project), []
    d = window.start
    while d <= window.end and len(slots) < MAX_SLOTS:
        if window.step == "day":
            start = end = d
            nxt = d + timedelta(days=1)
            label, sub = d.strftime("%d.%m"), t(f"weekday.{d.weekday()}")[:3]
        elif window.step == "month":
            start, end = d, min(_month_end(d), window.end)
            nxt = end + timedelta(days=1)
            label, sub = t(f"month.{d.month}")[:3].title(), ""
        elif window.step == "questionnaire":
            stages = [s for s in live_stages(project) if s.start_date and
                      s.start_date <= window.end and (s.end_date or window.end) >= window.start]
            for stage in stages[:MAX_SLOTS]:
                s, e = max(stage.start_date, window.start), min(stage.end_date or window.end, window.end)
                slots.append(Slot(f"q:{stage.id}", s, e, str(stage.position), C.stage_title(stage, lang),
                                  expected=e < today, today=s <= today <= e, future=s > today))
            break
        else:
            end = min(d + timedelta(days=6 - d.weekday()), window.end)
            start, nxt = d, end + timedelta(days=1)
            label, sub = d.strftime("%d.%m"), ""
        axis_label = _week_range_label(start, t) if window.step == "week" else ""
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        school_days = [x for x in days if x.weekday() < 5]
        school_kinds = [cal.day_kind(x, True) for x in school_days]
        if window.step == "day":
            optional = cal.day_kind(start, True)
        elif school_kinds and all(school_kinds):
            # A weekly/monthly slot is optional when every school day in it is
            # optional.  Weekend days do not turn a holiday week into a mixed,
            # apparently missed period.
            optional = ("vac" if any(x == "vac" for x in school_kinds)
                        else "absent" if any(x == "absent" for x in school_kinds)
                        else "ferie")
        else:
            optional = None
        labels = {"vac": t("r7d.holidays"), "ferie": t("r7d.public_holiday"),
                  "absent": t("r7d.absent"), "weekend": t("r7d.weekend")}
        mondays = {x - timedelta(days=x.weekday()) for x in school_days}
        school_weeks = {m for m in mondays if all(
            cal.day_kind(m + timedelta(days=i), True) in ("vac", "ferie") for i in range(5))}
        slots.append(Slot(start.isoformat(), start, end, label, sub, optional,
                          labels.get(optional, ""), expected=end < today and not optional,
                          holiday_weeks=len(school_weeks), today=start <= today <= end,
                          future=start > today, axis_label=axis_label,
                          today_offset=(today - start).days if start <= today <= end else None))
        d = nxt
    return slots


def _slot_index(slots: Sequence[Slot], day: date) -> int | None:
    return next((i for i, slot in enumerate(slots) if slot.start <= day <= slot.end), None)


ROLE_ORDER = {TEACHER: 0, PARENT: 1, STUDENT: 2}
WEEK_SERIES = "~week"          # suffix of the key of a series that holds week summaries


def _series_order(key: str, label: str) -> tuple[int, str]:
    """Role series read Teacher, Parent, Student (mockups); others alphabetically."""
    if key.startswith("role:"):
        return ROLE_ORDER.get(key[5:].removesuffix(WEEK_SERIES), len(ROLE_ORDER)), label.casefold()
    return len(ROLE_ORDER), label.casefold()


def _series_key(r: AnswerRecord, compare: str, t=None) -> tuple[str, str]:
    if compare == "question":
        return (f"q:{r.question_id}", r.title) if r.kind == "number" else (r.indicator_key, r.title)
    if compare == "subject":
        return f"subject:{r.subject_id or 0}", r.subject_label
    if compare == "teacher":
        return r.author_key, r.author_label
    if compare == "questionnaire":
        return f"stage:{r.stage_id}", r.stage_name
    if compare == "moment":
        return f"moment:{r.moment_id or 0}", r.moment_label
    if compare == "weekday":
        return f"weekday:{r.weekday}", t(f"weekday.{r.weekday}") if t else str(r.weekday)
    return f"role:{r.role}", t(f"r8d.role.{r.role}") if t else r.role.title()


def _metric(values: Sequence[float], measure: str) -> float | None:
    if not values:
        return None
    return float(median(values)) if measure == "median" else sum(values) / len(values)


def _numeric(record: AnswerRecord) -> float | None:
    if record.kind == "duration" and isinstance(record.value, int) and not isinstance(record.value, bool):
        return float(record.value) / 60.0
    if record.kind in ("scale", "matrix", "change", "number") and isinstance(record.value, (int, float)) \
            and not isinstance(record.value, bool):
        return float(record.value)
    if record.kind == "yesno" and isinstance(record.value, bool):
        return 100.0 if record.value else 0.0
    return None


def _moving_average(values: Sequence[float | None]) -> list[float | None]:
    out = []
    for i, value in enumerate(values):
        vals = [x for x in values[max(0, i - 2):i + 1] if x is not None]
        out.append(sum(vals) / len(vals) if len(vals) >= 2 else value)
    return out


def _series_colour(key: str, fallback: int) -> int:
    """Return a stable fallback colour for a semantic series.

    Full page rendering subsequently resolves collisions with
    :func:`_assign_page_colours`; this pure fallback keeps standalone chart
    helpers deterministic too.
    """
    # Choice questions use the option as their colour identity.  The same
    # answer (for example "Calm") must therefore keep its colour when the
    # compared entity changes from Parents to Student.  Other question kinds
    # keep the compared entity as their identity.
    colour_key = _colour_identity(key)
    return {f"role:{TEACHER}": 1, f"role:{PARENT}": 3,
            f"role:{STUDENT}": 5}.get(
                colour_key,
                int.from_bytes(hashlib.sha256(colour_key.encode("utf-8")).digest()[:2], "big")
                % len(SERIES_PALETTE) + 1)


def _colour_identity(key: str) -> str:
    """The entity whose colour must stay stable across the whole page."""
    key = key.removesuffix(WEEK_SERIES)       # summaries wear the colour of their days
    if key in ROLES:
        return f"role:{key}"
    return key.split("|", 1)[1] if "|" in key else key


def _assign_page_colours(charts: Sequence[dict[str, Any]]) -> dict[str, int]:
    """Colour semantic identities consistently without chart-local clashes.

    Identities that occur together form a small graph.  A deterministic
    greedy colouring makes every such pair different (up to the 12-colour
    catalogue), while the same identity retains one colour in every chart.
    """
    neighbours: dict[str, set[str]] = defaultdict(set)
    for chart in charts:
        identities = list(dict.fromkeys(
            _colour_identity(str(item.get("key") or item.get("name") or ""))
            for item in chart.get("series", ())
        ))
        for identity in identities:
            neighbours.setdefault(identity, set()).update(x for x in identities if x != identity)
    ordered = sorted(neighbours, key=lambda key: (
        -len(neighbours[key]), hashlib.sha256(key.encode("utf-8")).hexdigest(), key))
    assigned: dict[str, int] = {}
    for identity in ordered:
        occupied = {assigned[key] for key in neighbours[identity] if key in assigned}
        assigned[identity] = next((colour for colour in range(1, len(SERIES_PALETTE) + 1)
                                   if colour not in occupied),
                                  _series_colour(identity, 1))
    for chart in charts:
        by_key = {}
        by_name = {}
        for item in chart.get("series", ()):
            identity = _colour_identity(str(item.get("key") or item.get("name") or ""))
            item["colour"] = assigned.get(identity, _series_colour(identity, 1))
            by_key[item.get("key")] = item["colour"]
            by_name[item.get("name")] = item["colour"]
        for bar in chart.get("bars", ()):
            bar["colour"] = by_key.get(bar.get("key"), by_name.get(bar.get("series"), bar.get("colour", 1)))
        for row in chart.get("rows", ()):
            if row.get("key") in by_key:
                row["colour"] = by_key[row["key"]]
    return assigned


def _pin_number_colours(series: Sequence[dict[str, Any]], avoid: set[int] = frozenset()) -> None:
    """Number questions keep one colour on every page (d14 Chart 1 = d16 dose chart).

    The colour comes from the question's identity alone; a clash inside one chart moves to the
    next free colour deterministically.
    """
    used = set(avoid)
    for item in sorted((x for x in series if str(x.get("key", "")).startswith("q:")),
                       key=lambda x: str(x.get("key"))):
        colour = _series_colour(str(item["key"]), 1)
        while colour in used and len(used) < len(SERIES_PALETTE):
            colour = colour % len(SERIES_PALETTE) + 1
        item["colour"] = colour
        used.add(colour)


def _assign_local_colours(series: Sequence[dict[str, Any]]) -> None:
    """Give distinct semantic identities distinct colours in one chart."""
    identities = list(dict.fromkeys(
        _colour_identity(str(item.get("key") or item.get("name") or "")) for item in series))
    colours = {identity: index % len(SERIES_PALETTE) + 1
               for index, identity in enumerate(identities)}
    for item in series:
        identity = _colour_identity(str(item.get("key") or item.get("name") or ""))
        item["colour"] = colours[identity]


def _label_offsets(series: list[dict], y_min: float, y_max: float) -> None:
    """Spread colliding end labels at the same x position, keeping their vertical order.

    Geometry = ``dyn/_charts.html`` full time chart (plot y 30…245, 11px labels).  Labels are
    stacked top-down in value order, so the highest line always has the topmost label.
    """
    top, bottom, gap = 30.0, 245.0, 16.0
    span = max(.1, y_max - y_min)
    by_slot: dict[int, list[dict]] = defaultdict(list)
    for item in series:
        if item.get("last"):
            by_slot[item["last"]["slot"]].append(item)
    for items in by_slot.values():
        ordered = sorted(items, key=lambda x: x["last"]["value"], reverse=True)
        natural = [bottom - (item["last"]["value"] - y_min) * (bottom - top) / span - 7
                   for item in ordered]
        placed: list[float] = []
        for y in natural:
            placed.append(max(y, placed[-1] + gap) if placed else y)
        overflow = placed[-1] - (bottom - 2) if placed else 0
        if overflow > 0:  # pushed below the plot: shift the stack up, still in order
            placed = [y - overflow for y in placed]
        for item, y, picked in zip(ordered, natural, placed):
            point = item["last"]
            point["show_label"] = picked >= top - 4
            point["label_dy"] = round(picked - y, 2)


def _segments(points: list[dict], slots: Sequence[Slot], dotted_series: bool = False) -> list[dict]:
    segments = []
    for left, right in zip(points, points[1:]):
        covered = slots[left["slot"]:right["slot"] + 1]
        if any(slot.optional for slot in covered):
            continue
        bridge = right["slot"] - left["slot"] > 1
        segments.append({"from": left, "to": right,
                         "style": "dotted" if bridge else ("series-dotted" if dotted_series else "solid"),
                         "grey": bool(bridge and dotted_series)})
    return segments


def _nice_ticks(lo: float, hi: float, *, target_intervals: int = 5) -> list[int | float]:
    """Return human-scale ticks enclosing an arbitrary numeric range."""
    lo, hi = float(lo), float(hi)
    if hi <= lo:
        hi = lo + 1.0
    rough = (hi - lo) / max(1, target_intervals)
    magnitude = 10 ** floor(log10(rough))
    fraction = rough / magnitude
    nice_fraction = (1 if fraction <= 1 else 2 if fraction <= 2 else
                     2.5 if fraction <= 2.5 else 5 if fraction <= 5 else 10)
    step = nice_fraction * magnitude
    tick_lo = floor(lo / step) * step
    tick_hi = ceil(hi / step) * step
    count = int(round((tick_hi - tick_lo) / step))

    def clean(value: float) -> int | float:
        value = round(value, 12)
        return int(value) if value.is_integer() else value

    return [clean(tick_lo + index * step) for index in range(count + 1)]


def _normalised_rows(rows: Sequence[AnswerRecord]) -> list[AnswerRecord]:
    """Scale answers on the 0–100 axis (the "Normalised (%)" value mode)."""
    return [replace(row, value=100.0 * (float(row.value) - row.scale_min) / (row.scale_max - row.scale_min),
                    scale_min=0, scale_max=100)
            if row.kind == "scale" and isinstance(row.value, (int, float))
            and not isinstance(row.value, bool) and row.scale_max > row.scale_min else row
            for row in rows]


def _slot_caption(slot: Slot, window: Window, t, *, wrap: bool = True) -> str:
    """A period caption in the one date family (D30): "week of 30 Nov", "3 Dec", month name."""
    if window.step == "week":
        day = datefmt.day(slot.start - timedelta(days=slot.start.weekday()), t)
        return t("r7e.week_of", date=day) if wrap else day
    if window.step == "day":
        return datefmt.day(slot.start, t)
    return slot.label


def _kpi(records: Sequence[AnswerRecord], previous: Sequence[AnswerRecord], completion: tuple[int, int],
         lang: str, all_period: bool, t) -> list[dict]:
    vals, old = (averaging_units([(r, x) for r in without_summaries(rows) if (x := _numeric(r)) is not None])
                 for rows in (records, previous))
    now, before = _metric(vals, "average"), _metric(old, "average")
    change = None if now is None or before is None else now - before
    if change is not None:
        # sign and arrow follow the displayed (rounded) value: never "↓ -0"
        change = float(Decimal(str(change)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)) or 0.0
    directions = {getattr(record, "direction", "higher") for record in records}
    semantic_change = (-change if change is not None and directions == {"lower"} else
                       change if change is not None and directions == {"higher"} else None)
    done, due = completion
    return [
        {"label": t("r7d.kpi_average_all" if all_period else "r7d.kpi_average_now"), "value": _fmt_num(now, lang),
         "tone": "", "caption": ""},
        {"label": t("r7d.kpi_change"), "value": "—" if change is None else f"{'↑ +' if change > 0 else '↓ ' if change < 0 else ''}{_fmt_num(change, lang)}",
         "tone": "up" if semantic_change and semantic_change > 0 else
                 "down" if semantic_change and semantic_change < 0 else "", "caption": ""},
        {"label": t("r7d.kpi_answers"), "value": str(len(records)), "tone": "", "caption": ""},
        {"label": t("r7d.kpi_completion"), "value": f"{round(100 * done / due) if due else 0} %",
         "tone": "warn" if due and done / due < .8 else "", "caption": t("r7e.of_expected")},
    ]


def _view_kpis(chart: dict, latest: Sequence[AnswerRecord], previous: Sequence[AnswerRecord],
               completion: tuple[int, int], window: Window, lang: str, all_period: bool, t,
               all_current: Sequence[AnswerRecord] | None = None,
               current_caption: str = "", previous_caption: str = "") -> list[dict]:
    items = _kpi(latest, previous, completion, lang, all_period, t)
    date_caption = window.label
    items[0]["caption"] = current_caption or date_caption
    items[1]["caption"] = previous_caption or t("r7e.vs_previous")
    all_current = all_current if all_current is not None else latest
    items[2]["value"] = str(len(all_current))
    items[2]["caption"] = date_caption
    if latest and latest[0].kind == "yesno":
        yes = [r for r in latest if isinstance(r.value, bool)]
        items[0].update(label=t("r7e.yes_now"),
                        value=(f"{round(100 * sum(r.value for r in yes) / len(yes))} %" if yes else "—"))
    elif latest and latest[0].kind in ("choice", "checks", "moment", "subject"):
        choices = [str(x) for r in latest
                   for x in (r.value if isinstance(r.value, list) else [r.value])]
        frequent = Counter(choices).most_common(1)
        label = "—"
        if frequent:
            raw = frequent[0][0]
            label = next((r.option_labels.get(raw) for r in latest if raw in r.option_labels), raw)
        items[0].update(label=t("r7e.most_frequent_now"), value=label)
    if chart.get("kind") == "weekday" and chart.get("bars"):
        by_day = defaultdict(list)
        for bar in chart["bars"]:
            by_day[bar["weekday"]].append(bar["value"])
        means = {day: sum(values) / len(values) for day, values in by_day.items() if values}
        if len(means) < 2:
            items[0].update(label=t("r7e.lowest_day"), value="—",
                            caption=t("r7e.need_two_weekdays"))
            items[1].update(label=t("r7e.highest_day"), value="—", tone="",
                            caption=t("r7e.need_two_weekdays"))
        else:
            low, high = min(means, key=means.get), max(means, key=means.get)
            items[0].update(label=t("r7e.lowest_day"), value=t(f"weekday.{low}")[:3],
                            caption=t("r7e.lowest_day_caption"))
            items[1].update(label=t("r7e.highest_day"), value=t(f"weekday.{high}")[:3], tone="",
                            caption=t("r7e.highest_day_caption"))
    elif chart.get("kind") == "before_after":
        bvals = [row["b"] for row in chart["rows"] if row["b"] is not None]
        diffs = [row["difference"] for row in chart["rows"] if row["difference"] is not None]
        items[0].update(label=t("r7e.average_b"), value=_fmt_num(_metric(bvals, "average"), lang),
                        caption=chart.get("b_label", ""))
        items[1].update(value=_fmt_num(_metric(diffs, "average"), lang), caption=t("r7e.b_vs_a"))
        items[2].update(value=f"{sum(row['a'] is not None for row in chart['rows'])} / "
                              f"{sum(row['b'] is not None for row in chart['rows'])}", caption=t("r7e.a_b"))
    elif chart.get("kind") == "gap" and chart.get("rows"):
        biggest = max(chart["rows"], key=lambda row: row["gap"])
        items[0].update(label=t("r7e.biggest_gap"), value=_fmt_num(biggest["gap"], lang),
                        caption=biggest["name"])
        student = [row["values"].get(STUDENT) for row in chart["rows"]]
        teachers = [row["values"].get(TEACHER) for row in chart["rows"]]
        pairs = [(s, teacher) for s, teacher in zip(student, teachers) if s is not None and teacher is not None]
        delta = _metric([s - teacher for s, teacher in pairs], "average")
        items[1].update(label=t("r7e.student_vs_teachers"), value=_fmt_num(delta, lang), tone="",
                        caption=t("r7e.average_indicators", n=len(pairs)))
    return items


def _optional_bands(slots: Sequence[Slot]) -> list[dict]:
    bands: list[dict] = []
    for idx, slot in enumerate(slots):
        if not slot.optional:
            continue
        if bands and bands[-1]["kind"] == slot.optional and bands[-1]["end_slot"] + 1 == idx:
            bands[-1]["end_slot"] = idx
            bands[-1]["end"] = slot.end
        else:
            bands.append({"start_slot": idx, "end_slot": idx, "start": slot.start, "end": slot.end,
                          "kind": slot.optional, "label": slot.optional_label})
    return bands


def _indicator_key(question: Question) -> str:
    return f"linked:{core9.linked_identity(question)}"


def _role_concept_key(record: AnswerRecord) -> str:
    """Return the Compare-roles card identity for an authorised answer."""
    if record.kind == "scale":
        if record.group_id is not None:
            return f"role-group:{record.group_id}"
        if record.category_id is not None:
            return f"role-category:{record.category_id}"
    return f"role-{record.kind}:{record.indicator_key}"


def _role_concept_title(indicator: str, rows: Sequence[AnswerRecord],
                        categories: Mapping[int, dict], groups: Mapping[int, dict], t) -> str:
    source = None
    if indicator.startswith("role-group:"):
        source = groups.get(int(indicator.rsplit(":", 1)[1]))
    elif indicator.startswith("role-category:"):
        source = categories.get(int(indicator.rsplit(":", 1)[1]))
    # Only hierarchy concepts receive the explicit "by role" title. Legacy
    # ungrouped questions still form a valid one-question concept, and keeping
    # their authored title also preserves the recurring-before-snapshot sort.
    if source is None:
        return rows[0].title
    label = source.get("label") or rows[0].title
    if " · " in label:
        label = label.split(" · ", 1)[1]
    return t("r9t.by_role", name=label)


def _subject_concept_title(indicator: str, rows: Sequence[AnswerRecord],
                           categories: Mapping[int, dict], groups: Mapping[int, dict], t) -> str:
    """Return the same concept identity with an explicit subject comparison title."""
    source = None
    if indicator.startswith("role-group:"):
        source = groups.get(int(indicator.rsplit(":", 1)[1]))
    elif indicator.startswith("role-category:"):
        source = categories.get(int(indicator.rsplit(":", 1)[1]))
    label = (source or {}).get("label") or rows[0].title
    if " · " in label:
        label = label.split(" · ", 1)[1]
    return t("r9t.by_subject", name=label)


def _legacy_direction(value: str) -> str:
    """Adapter for the established chart helpers' better/worse vocabulary."""
    return "worse" if value == "lower" else "better" if value == "higher" else "none"


def _questionnaire_bands(project: Campaign, slots: Sequence[Slot], window: Window,
                         lang: str, stage_ids: set[int] | None = None, t=None) -> list[dict]:
    """Questionnaire segments relevant to one chart, capped at two lanes."""
    out = []
    for stage in live_stages(project):
        if stage_ids is not None and stage.id not in stage_ids:
            continue
        if project.start_date is None and stage.start_date is None:
            # A dateless draft has no segment to place on the time axis yet.
            continue
        dates = C.stage_dates(stage)
        if dates.start > window.end or (dates.end or window.end) < window.start:
            continue
        start = max(dates.start, window.start)
        once = stage.periodicity == P.ONCE
        end = start if once else min(dates.end or window.end, window.end)
        label = C.stage_title(stage, lang).removeprefix(f"{stage.position}. ")
        date_label = (datefmt.range_(dates.start, dates.end or dates.start, t) if t else
                      f"{dates.start.strftime('%d.%m.%Y')}–"
                      f"{(dates.end or dates.start).strftime('%d.%m.%Y')}")
        out.append({"label": label,
                    "display_label": label if len(label) <= 15 else label[:14].rstrip() + "…",
                    "date_label": date_label, "title": f"{label} · {date_label}",
                    "colour": len(out) % len(SERIES_PALETTE) + 1,
                    "start": start, "end": end, "start_slot": _slot_index(slots, start),
                    "end_slot": _slot_index(slots, end), "once": once})
    lane_ends: list[int] = []
    for band in sorted(out, key=lambda item: (item["start_slot"] is None,
                                               item["start_slot"] or 0,
                                               item["end_slot"] or 0)):
        start_slot = band["start_slot"] if band["start_slot"] is not None else 0
        end_slot = band["end_slot"] if band["end_slot"] is not None else start_slot
        lane = next((index for index, occupied_to in enumerate(lane_ends[:2])
                     if occupied_to < start_slot), min(len(lane_ends), 1))
        if lane == len(lane_ends):
            lane_ends.append(end_slot)
        else:
            lane_ends[lane] = max(lane_ends[lane], end_slot)
        band["lane"] = lane
        band["strip_y"] = 22 + lane * 23
    return out


def _questionnaires_cover_window(bands: Sequence[Mapping[str, Any]], slots: Sequence[Slot]) -> bool:
    """True when every visible questionnaire spans the complete rendered axis."""
    last = len(slots) - 1
    return bool(bands and slots) and all(
        band.get("start_slot") == 0 and band.get("end_slot") == last for band in bands
    )


@dataclass(frozen=True)
class CompletionUnit:
    stage_id: int
    role: str
    subject_id: int | None
    done: int
    due: int
    day: date | None = None
    end_day: date | None = None


def completion_units(db: Session, project: Campaign, window: Window, tz,
                     today: date | None = None) -> list[CompletionUnit]:
    """Build one bulk completion snapshot for all charts in a request.

    The old implementation asked the schedule service about every day of
    every participant once per chart.  On the demo project that was thousands
    of tiny ``no_lesson``/entry queries.  This snapshot loads the same source
    rows in bounded queries and performs the date arithmetic in memory.
    """
    today = today or window.today or date.today()
    end = min(window.end, today)
    # Round 13: only launched questionnaires expect answers; a draft is never "missed".
    stages = [stage for stage in project.stages if stage.start_date
              and stage.archived_at is None and (stage.setup_state or "ready") == "ready"
              and stage.start_date <= window.end
              and (not stage.end_date or stage.end_date >= window.start)]
    if not stages or end < window.start:
        return []
    stage_ids = {stage.id for stage in stages}
    members = {norm(row.email): row for row in db.scalars(select(ProjectMember).where(
        ProjectMember.project_id == project.id)).all()}
    respondent_rows = list(db.scalars(select(StageRespondent).where(
        StageRespondent.stage_id.in_(stage_ids))).all())
    from .answering import answering_pairs
    answering = {(sid, norm(email)) for sid, email in answering_pairs(db, stages)}   # v9.16.1
    respondents: dict[int, set[str]] = defaultdict(set)
    for row in respondent_rows:
        if (row.stage_id, norm(row.email)) in answering:
            respondents[row.stage_id].add(norm(row.email))
    emails = {email for values in respondents.values() for email in values}
    users = {norm(row.email): row for row in db.scalars(select(User).where(
        func.lower(User.email).in_(emails))).all()} if emails else {}
    entries = list(db.scalars(select(Entry).where(Entry.stage_id.in_(stage_ids))).all())
    filled = {(entry.stage_id, entry.user_id, entry.period_key) for entry in entries}
    # r16: an entry stored before a daily <-> once change answers the matching period, as on Today and in the
    # completion grid (fill.matched_key); stored keys are never rewritten.
    stage_by_id = {stage.id: stage for stage in stages}
    cross = {(entry.stage_id, entry.user_id, key) for entry in entries
             if (key := F.matched_key(stage_by_id[entry.stage_id], entry)) is not None}
    if cross:
        _log.info("r16 frequency match: completion counts %d period(s) answered under the previous frequency",
                  len(cross - filled))
    filled |= cross
    assigned = {(norm(row.email), row.subject_id) for row in db.scalars(
        select(ProjectTeacherSubject).where(ProjectTeacherSubject.project_id == project.id)).all()}
    custom_ids = {stage.id for stage in stages if stage.periodicity == S.CUSTOM}
    versions = list(db.scalars(select(ScheduleVersion).where(
        ScheduleVersion.stage_id.in_(custom_ids)).order_by(
            ScheduleVersion.stage_id, ScheduleVersion.email, ScheduleVersion.subject_id,
            ScheduleVersion.effective_from)).all()) if custom_ids else []
    by_row: dict[tuple[int, str, int | None], list[ScheduleVersion]] = defaultdict(list)
    for version in versions:
        email = norm(version.email)
        if email in respondents.get(version.stage_id, ()) and (
                version.subject_id is None or (email, version.subject_id) in assigned):
            by_row[(version.stage_id, email, version.subject_id)].append(version)
    no_lessons = {(row.stage_id, norm(row.email), row.subject_id, row.day) for row in db.scalars(
        select(NoLesson).where(NoLesson.stage_id.in_(custom_ids),
                               NoLesson.day >= window.start, NoLesson.day <= end)).all()} \
        if custom_ids else set()
    cal = calendar_for(db, project)
    totals: dict[tuple[int, str, int | None, date, date], list[int]] = defaultdict(lambda: [0, 0])
    for stage in stages:
        if stage.periodicity == S.CUSTOM:
            lo, hi = max(window.start, stage.start_date), min(end, stage.end_date or end)
            for (stage_id, email, subject_id), row_versions in by_row.items():
                if stage_id != stage.id or email not in users:
                    continue
                member = members.get(email)
                role = member.role if member is not None else TEACHER
                active_index = 0
                day = lo
                while day <= hi:
                    while (active_index + 1 < len(row_versions)
                           and row_versions[active_index + 1].effective_from <= day):
                        active_index += 1
                    version = row_versions[active_index]
                    expected = (version.effective_from <= day and day.weekday() in version.weekdays
                                and day.weekday() < 5 and not cal.day_off(day, school_days_only=True))
                    if expected and (stage.id, email, subject_id, day) not in no_lessons:
                        key = (stage.id, role, subject_id, day, day)
                        totals[key][1] += 1
                        totals[key][0] += int((stage.id, users[email].id,
                                              S.period_key(day, subject_id)) in filled)
                    day += timedelta(days=1)
            continue
        if W.is_weekly(stage):
            people = {email: users[email] for email in respondents.get(stage.id, ()) if email in users}
            for unit in weekly_units(db, stage, people, entries, window.start, end, today, cal,
                                     C.cancelled_on(project, tz)):
                member = members.get(unit.email)
                key = (stage.id, member.role if member is not None else TEACHER, None,
                       max(unit.start, window.start), min(unit.end, window.end))
                totals[key][1] += 1
                totals[key][0] += int(unit.on_time)
            continue
        sd = C.stage_dates(stage)
        for period, optional, cancelled in F.period_flags(db, sd, end, tz, cal):
            if period.end < window.start or period.start > window.end or optional:
                continue
            for email in respondents.get(stage.id, ()):
                user, member = users.get(email), members.get(email)
                if user is None:
                    continue
                has = (stage.id, user.id, period.key) in filled
                if cancelled and not has:
                    continue
                key = (stage.id, member.role if member is not None else TEACHER, None,
                       max(period.start, window.start), min(period.end, window.end))
                totals[key][1] += 1
                totals[key][0] += int(has)
    return [CompletionUnit(stage_id, role, subject_id, values[0], values[1], day, end_day)
            for (stage_id, role, subject_id, day, end_day), values in totals.items()]


def completion_total(units: Sequence[CompletionUnit], *, stage_ids: set[int] | None = None,
                     roles: set[str] | None = None,
                     subject_ids: set[int] | None = None,
                     date_from: date | None = None,
                     date_to: date | None = None) -> tuple[int, int]:
    picked = [unit for unit in units
              if (stage_ids is None or unit.stage_id in stage_ids)
              and (roles is None or unit.role in roles)
              and (subject_ids is None or unit.subject_id is None or unit.subject_id in subject_ids)
              and (date_from is None or unit.day is None or (unit.end_day or unit.day) >= date_from)
              and (date_to is None or unit.day is None or unit.day <= date_to)]
    return sum(unit.done for unit in picked), sum(unit.due for unit in picked)


def _previous_records(records: Sequence[AnswerRecord], window: Window) -> list[AnswerRecord]:
    # ``answer_records`` contains all project dates; this helper is useful when callers pass the unwindowed list.
    return [r for r in records if window.previous_start <= r.day <= window.previous_end]


def previous_school_week_starts(db: Session, project: Campaign, window: Window) -> set[date]:
    """Mondays of the previous N school weeks, excluding holiday-only weeks."""
    cal = calendar_for(db, project)
    current_mondays = {d - timedelta(days=d.weekday()) for d in
                       (window.start + timedelta(days=i) for i in range((window.end-window.start).days + 1))
                       if d.weekday() < 5 and not cal.day_off(d, True)}
    needed = max(1, len(current_mondays))
    monday = window.start - timedelta(days=window.start.weekday() + 7)
    picked = []
    while len(picked) < needed and len(picked) < MAX_SLOTS:
        if any(not cal.day_off(monday + timedelta(days=i), True) for i in range(5)):
            picked.append(monday)
        monday -= timedelta(days=7)
    return set(picked)


def _hierarchy_rows(db: Session, project_id: int, lang: str) -> tuple[dict[int, dict], dict[int, dict]]:
    """Load the shared library once for chart labels, direction, and breadcrumbs."""
    categories = list(db.scalars(select(QuestionCategory).where(
        QuestionCategory.project_id == project_id).order_by(QuestionCategory.position,
                                                             QuestionCategory.id)).all())
    groups = list(db.scalars(select(QuestionGroup).join(
        QuestionCategory, QuestionGroup.category_id == QuestionCategory.id).where(
        QuestionCategory.project_id == project_id).order_by(QuestionCategory.position,
                                                              QuestionGroup.position,
                                                              QuestionGroup.id)).all())

    def label(row) -> str:
        text = (row.labels or {}).get(lang) or (row.labels or {}).get("fr") or ""
        return f"{row.code} · {text}" if row.code else text

    cats = {row.id: {"id": row.id, "label": label(row), "direction": row.direction,
                     "code": row.code or ""} for row in categories}
    grps = {row.id: {"id": row.id, "label": label(row), "direction": row.direction,
                     "code": row.code or "", "category_id": row.category_id,
                     "breadcrumb": f"{cats[row.category_id]['label']} › {label(row)}"}
            for row in groups if row.category_id in cats}
    return cats, grps


def _r8_question_input(question: Question, answers: dict[str, list[Any]]) -> dict[str, Any]:
    return {"id": str(question.id), "type": question.type, "min": question.min,
            "max": question.max,
            "link_id": links.group_key(question),
            "answers": answers}


def _r8_chart_form(query: DynamicsQuery, chart_id: str, selected: str, t) -> tuple[list[dict], list[dict]]:
    links = [{"value": value, "label": t(f"r8d.chart.{value}")}
             for value in CHART_SCALE]
    params = [{"name": name, "values": value if isinstance(value, list) else [value]}
              for name, value in query.params().items() if name != f"atype[{chart_id}]"
              ]
    return links, params


def _r8_aggregate_charts(db: Session, project: Campaign, query: DynamicsQuery,
                         records: Sequence[AnswerRecord], slots: Sequence[Slot],
                         lang: str, t, *,
                         hierarchy: tuple[dict[int, dict], dict[int, dict]] | None = None
                         ) -> list[dict[str, Any]]:
    """Build rule-7 category/group charts from the already-authorized record set."""
    cats, grps = hierarchy or _hierarchy_rows(db, project.id, lang)
    questions = {q.id: q for q in project_questions(project)}
    question_directions = {qid: _legacy_direction(core9.effective_direction({
        "chart_direction": question.chart_direction,
        "group_direction": (grps.get(question.group_id) or {}).get("direction"),
        "category_direction": (cats.get(question.category_id) or {}).get("direction"),
    })) for qid, question in questions.items()}
    ordinary = [row for row in records if row.kind == "scale"]
    if not ordinary:
        return []

    targets: list[tuple[str, int | None, dict]] = []
    if query.compare == "category":
        targets = [("category", None, {"label": t("r8d.categories"), "direction": "better",
                                       "compare_hierarchy": True})]
    elif query.compare == "group":
        targets = [("group", None, {"label": t("r8d.groups"), "direction": "better",
                                    "compare_hierarchy": True})]
    elif query.groups or query.categories:
        targets = [("group", gid, {"label": grps[gid]["label"],
                                    "direction": grps[gid]["direction"],
                                    "compare_hierarchy": False})
                   for gid in query.groups if gid in grps]
        if query.separate_selections or not query.groups:
            # Over time: every selected category is a card too (beside the groups).
            targets += [("category", cid, {"label": cats[cid]["label"],
                                            "direction": cats[cid]["direction"],
                                            "compare_hierarchy": False})
                        for cid in query.categories if cid in cats]
    else:
        return []

    charts: list[dict[str, Any]] = []
    for level, target_id, meta in targets:
        selected_rows = [row for row in ordinary if target_id is None or
                         (row.category_id == target_id if level == "category" else row.group_id == target_id)]
        if not selected_rows:
            continue
        series_answers: dict[str, dict[int, dict[str, list[Any]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(list)))
        # Equal weight per respondent of weekly questionnaires (``averaging_units``).
        unit_pairs: dict[tuple[str, int, str], list[tuple[AnswerRecord, float]]] = defaultdict(list)
        series_stage_ids: dict[str, set[int]] = defaultdict(set)
        series_rows: dict[str, list[AnswerRecord]] = defaultdict(list)
        labels: dict[str, str] = {}
        directions: dict[str, str] = {}
        for row in selected_rows:
            slot_index = _slot_index(slots, row.day)
            if slot_index is None:
                continue
            if meta.get("compare_hierarchy"):
                hierarchy_id = row.category_id if level == "category" else row.group_id
                hierarchy = cats.get(hierarchy_id) if level == "category" else grps.get(hierarchy_id)
                if hierarchy is None:
                    continue
                series_id = f"{level}:{hierarchy_id}"
                labels[series_id] = hierarchy["label"]
                row_directions = {question_directions.get(item.question_id,
                                                           _legacy_direction(item.direction))
                                  for item in selected_rows
                                  if ((item.category_id if level == "category" else item.group_id)
                                      == hierarchy_id)}
                directions[series_id] = (next(iter(row_directions))
                                         if len(row_directions) == 1 else "none")
            else:
                series_id, label = _series_key(row, query.compare, t)
                labels[series_id] = label
                existing = directions.get(series_id)
                resolved = question_directions.get(row.question_id, _legacy_direction(row.direction))
                directions[series_id] = resolved if existing in (None, resolved) else "none"
            series_stage_ids[series_id].add(row.stage_id)
            series_rows[series_id].append(row)
            series_answers[series_id][row.question_id][slots[slot_index].key].append(row.value)
            if row.weekly_scope and (number := _numeric(row)) is not None:
                unit_pairs[(series_id, row.question_id, slots[slot_index].key)].append((row, number))
        plain_series: dict[str, list[dict]] = {}
        for series_id, by_question in series_answers.items():
            # Availability and the theoretical raw axis use the complete
            # structural composition, not only questions answered in this
            # window. Empty questions therefore remain in the roster.
            for question in questions.values():
                if (question.type == "scale" and question.stage_id in series_stage_ids[series_id]
                        and _hierarchy_match(question.category_id, question.group_id,
                                             query.categories, query.groups,
                                             query.separate_selections)
                        and (target_id is None or
                             (question.category_id if level == "category" else question.group_id)
                             == target_id)
                        and (not meta.get("compare_hierarchy") or
                             (question.category_id if level == "category" else question.group_id)
                             == int(series_id.split(":", 1)[1]))):
                    by_question[question.id]
            plain_series[series_id] = [
                {**_r8_question_input(questions[qid], answers),
                 "units": {slot_key: averaging_units(unit_pairs[(series_id, qid, slot_key)])
                           for slot_key in answers if (series_id, qid, slot_key) in unit_pairs}}
                for qid, answers in by_question.items() if qid in questions]
        if not plain_series:
            continue
        availability = A8.value_mode_availability(plain_series)
        mode = query.value_mode if query.value_mode == "normalised" or availability["raw"] else "normalised"
        aggregate = A8.category_group_values(plain_series, [slot.key for slot in slots], mode=mode)
        chart_id = f"{level}:{'compare' if meta.get('compare_hierarchy') else target_id or 'selection'}"
        selected_type = query.aggregate_chart_type_for(chart_id) or query.chart_scale
        series = []
        data_rows = []
        from . import trends10 as T10
        for index, series_id in enumerate(sorted(plain_series, key=lambda key: _series_order(key, labels[key])), 1):
            points = []
            # Round 10 spread: lowest–highest per-submission group score of this series and period.
            spread = T10.group_points(series_rows.get(series_id, ()), slots, normalised=mode == "normalised")
            for slot_index, slot in enumerate(slots):
                point = aggregate["series"][series_id][slot.key]
                if point["value"] is not None:
                    extent = spread.get(slot_index)
                    points.append({"slot": slot_index, "value": point["value"],
                                   "label": _fmt_num(point["value"], lang),
                                   "n": point["numeric_answers"], "date": slot.label,
                                   "lo": extent.lo if extent else None, "hi": extent.hi if extent else None})
            # Arrow = the last period against the period before it (not first vs last).
            sign = (A8.direction_aware_trend_sign(
                points[-2]["value"] if len(points) >= 2 else None,
                points[-1]["value"] if points else None, directions[series_id])
                    if directions[series_id] in ("better", "worse") else None)
            raw_delta = ((points[-1]["value"] - points[-2]["value"])
                         if len(points) >= 2 else None)
            delta_sign = (1 if raw_delta is not None and raw_delta > 0 else
                          -1 if raw_delta is not None and raw_delta < 0 else
                          0 if raw_delta is not None else None)
            series.append({"key": series_id, "name": labels[series_id],
                           "colour": _series_colour(series_id, index), "points": points,
                           # Roles stay distinguishable without colour (mockups, colour-blind
                           # users): Teacher ● solid, Parent ▲ dashed, Student ■.
                           "segments": _segments(points, slots, series_id == f"role:{PARENT}"),
                           "last": points[-1] if points else None, "bar_index": index - 1,
                           "marker": ("triangle" if series_id == f"role:{PARENT}" else
                                      "square" if series_id == f"role:{STUDENT}" else "circle"),
                           "direction": directions[series_id],
                           "trend_sign": sign, "delta_sign": delta_sign})
        for slot in slots:
            values = []
            complete = linked = None
            cant_assess = 0
            for series_id in sorted(plain_series, key=lambda key: _series_order(key, labels[key])):
                point = aggregate["series"][series_id][slot.key]
                values.append({"series": labels[series_id],
                               "value": _fmt_num(point["value"], lang),
                               "answers": point["numeric_answers"],
                               "answered_questions": point["answered_questions"],
                               "eligible_questions": point["eligible_questions"]})
                cant_assess += point["cant_assess"]
                complete = point["complete_linked_questions"]
                linked = point["linked_questions"]
            data_rows.append({"period": slot.label, "values": values,
                              "complete_linked_questions": complete,
                              "linked_questions": linked, "cant_assess": cant_assess})
        links, form_params = _r8_chart_form(query, chart_id, selected_type, t)
        raw_range = availability.get("raw_range")
        y_min, y_max = ((raw_range or (0.0, 1.0)) if mode == "raw" else (0.0, 100.0))
        chart = {"kind": selected_type, "question_kind": "scale", "title": meta["label"],
                 "subtitle": (t("r8d.raw_description") if mode == "raw" else
                              t("r8d.normalised_description")),
                 "series": series, "slots": list(slots), "data": data_rows,
                 "y_min": float(y_min), "y_max": float(y_max), "full_min": float(y_min),
                 "full_max": float(y_max), "percent": mode == "normalised",
                 "series_count": len(series), "no_answers": [], "small": False,
                 "show_answers": True, "id": f"dyn-r8-{level}-{target_id or 'compare'}",
                 "question_id": None, "aggregate_chart_id": chart_id,
                 "selected_type": selected_type, "valid_types": CHART_SCALE,
                 "type_links": links, "type_form_params": form_params,
                 "availability": availability, "value_mode": mode,
                 "value_toggle": True,
                 "compare_toggle": query.view_as == "over_time"
                 and query.compare in ("role", "subject"),
                 "raw_reason": availability.get("raw_reason"), "raw_range": raw_range,
                 "optional_bands": _optional_bands(slots), "questionnaire_bands": [],
                 "questionnaire_band_height": 0, "questionnaire_sources": [],
                 "source_caption": None, "kpi": [], "holiday_notes": [],
                 "completion_series": [], "snapshot": False, "empty": not any(
                     item["points"] for item in series), "r8_aggregate": True,
                 "spread_on": query.spread, "spread_toggle": True,
                 "direction_rule": t("r9t.direction." + (
                     "lower" if {item["direction"] for item in series} == {"worse"} else
                     "higher" if {item["direction"] for item in series} == {"better"} else "none"))}
        _label_offsets(series, float(y_min), float(y_max))
        annotate_chart_series(chart, t)
        charts.append(chart)
    return charts


def _r8_change_chart(query: DynamicsQuery, rows: Sequence[AnswerRecord], slots: Sequence[Slot],
                     lang: str, t) -> dict[str, Any] | None:
    change_rows = [row for row in rows if row.kind == "change"]
    if not change_rows:
        return None
    chart_id = "change:selected"
    selected_type = query.aggregate_chart_type_for(chart_id) or query.chart_scale
    change_query = replace(query, compare="question", chart_scale=selected_type,
                           measure="average", band=False, trend=False, y_axis="full")
    chart = _time_chart(change_rows, slots, change_query, t("r8d.change_title"), "change", lang, t)
    links, form_params = _r8_chart_form(query, chart_id, selected_type, t)
    chart.update({"id": "dyn-r8-change", "question_id": None,
                  "aggregate_chart_id": chart_id, "selected_type": selected_type,
                  "valid_types": CHART_SCALE, "type_links": links,
                  "type_form_params": form_params, "subtitle": t("r8d.change_description"),
                  "optional_bands": _optional_bands(slots), "questionnaire_bands": [],
                  "questionnaire_band_height": 0, "questionnaire_sources": [],
                  "source_caption": None, "kpi": [], "holiday_notes": [],
                  "completion_series": [], "snapshot": False, "zero_axis": True,
                  "fixed_change_axis": True, "empty": not chart_has_data(chart)})
    annotate_chart_series(chart, t)
    return chart


def _r8_number_charts(query: DynamicsQuery, rows: Sequence[AnswerRecord], slots: Sequence[Slot],
                      lang: str, t) -> list[dict[str, Any]]:
    """One Lines/Bars chart per stable unit identity."""
    by_unit: dict[str, list[AnswerRecord]] = defaultdict(list)
    for row in rows:
        if row.kind == "number" and row.unit_key:
            by_unit[row.unit_key].append(row)
    charts = []
    for unit_key, unit_rows in sorted(by_unit.items()):
        chart_id = f"number:{unit_key}"
        selected_type = query.aggregate_chart_type_for(chart_id) or query.chart_scale
        number_query = replace(query, compare="question", chart_scale=selected_type,
                               measure="average", band=False, trend=False)
        question_titles = {row.question_id: row.title for row in unit_rows}
        title = (next(iter(question_titles.values())) if len(question_titles) == 1
                 else t("r8n.dyn.title", unit=unit_rows[0].unit_label))
        chart = _time_chart(unit_rows, slots, number_query, title, "number", lang, t)
        links, form_params = _r8_chart_form(query, chart_id, selected_type, t)
        for index, slot in enumerate(slots):
            chart["data"][index]["cant_assess"] = sum(
                row.value == "na" and _slot_index(slots, row.day) == index for row in unit_rows)
        chart.update({"id": f"dyn-r8-number-{unit_key}", "question_id": None,
                      "aggregate_chart_id": chart_id, "selected_type": selected_type,
                      "valid_types": CHART_SCALE, "type_links": links,
                      "type_form_params": form_params,
                      "subtitle": t("r8n.dyn.description", unit=unit_rows[0].unit_label),
                      "optional_bands": _optional_bands(slots), "questionnaire_bands": [],
                      "questionnaire_band_height": 0, "questionnaire_sources": [],
                      "source_caption": None, "kpi": [], "holiday_notes": [],
                      "completion_series": [], "snapshot": False, "number_chart": True,
                      "unit_label": unit_rows[0].unit_label,
                      "empty": not chart_has_data(chart)})
        annotate_chart_series(chart, t)
        charts.append(chart)
    return charts


def _r8_trend_chart(query: DynamicsQuery, rows: Sequence[AnswerRecord], slots: Sequence[Slot],
                    lang: str, t) -> dict[str, Any] | None:
    """Axis-free mixed-type comparison: only direction over time is comparable."""
    mixed = [row for row in one_weekly_kind(rows, "question") if row.kind in ("scale", "change", "number")]
    kinds = {row.kind for row in mixed}
    if len(kinds) < 2 or not ("number" in kinds or kinds >= {"scale", "change"}):
        return None
    buckets: dict[tuple[str, int], list[float]] = defaultdict(list)
    names: dict[str, str] = {}
    records_by_key: dict[str, list[AnswerRecord]] = defaultdict(list)
    for row in mixed:
        slot = _slot_index(slots, row.day)
        value = _numeric(row)
        if slot is None or value is None:
            continue
        key, base_name = _series_key(row, "question", t)
        suffix = f" · {row.unit_label}" if row.kind == "number" and row.unit_label else ""
        names[key] = base_name + suffix
        records_by_key[key].append(row)
        buckets[(key, slot)].append(value)
    series = []
    for index, key in enumerate(sorted(names, key=lambda item: names[item].casefold()), 1):
        raw_points = [(slot_index, sum(values) / len(values)) for slot_index in range(len(slots))
                      if (values := buckets.get((key, slot_index)))]
        sample = records_by_key[key][0]
        observed = [value for _slot, value in raw_points]
        lo = (sample.number_min if sample.kind == "number" else sample.scale_min)
        hi = (sample.number_max if sample.kind == "number" else sample.scale_max)
        if lo is None:
            lo = min(observed, default=0.0)
        if hi is None:
            hi = max(observed, default=float(lo) + 1.0)
        span = max(1e-12, float(hi) - float(lo))
        points = [{"slot": slot_index, "value": 100.0 * (raw_value - float(lo)) / span,
                   "label": "", "n": len(values), "date": slots[slot_index].label,
                   "show_label": False}
                  for slot_index, raw_value in raw_points
                  for values in [buckets.get((key, slot_index), ())]]
        series.append({"key": key, "name": f"{names[key]} · {t('r8d.trend_suffix')}",
                       "colour": _series_colour(key, index), "points": points,
                       "segments": _segments(points, slots, False),
                       "last": None, "bar_index": index - 1, "marker": "circle"})
    chart = {"kind": "lines", "question_kind": "scale", "title": t("r8d.trend_title"),
             "subtitle": t("r8d.trend_description"), "series": series, "slots": list(slots),
             "data": [], "y_min": 0.0, "y_max": 100.0, "full_min": 0.0, "full_max": 100.0,
             "percent": False, "series_count": len(series), "no_answers": [], "small": False,
             "id": "dyn-r8-trend", "question_id": None, "selected_type": "lines",
             "valid_types": (), "type_links": [], "type_form_params": [], "trend_only": True,
             "hide_y_axis": True, "optional_bands": _optional_bands(slots),
             "questionnaire_bands": [], "questionnaire_band_height": 0,
             "questionnaire_sources": [], "source_caption": None, "kpi": [],
             "holiday_notes": [], "completion_series": [], "snapshot": False,
             "empty": not any(item["points"] for item in series)}
    annotate_chart_series(chart, t)
    return chart


def _r8_custom_expectations(stage: Stage, email: str, subject_id: int | None,
                            start: date, end: date, versions: Sequence[ScheduleVersion],
                            no_lessons: set[tuple[int, str, date, int | None]], cal
                            ) -> list[dict[str, Any]]:
    """Batch equivalent of ``schedules.expected_days`` for Dynamics.

    The core API has only a per-participant helper which queries ``no_lesson``
    for every candidate day.  Dynamics preloads those rows and schedule
    versions, then applies the same effective-version, weekday, school-day,
    subject and period-key rules here to stay within the r7ui query budget.
    """
    if stage.start_date is None:
        return []
    relevant = sorted((row for row in versions if row.stage_id == stage.id
                       and norm(row.email) == norm(email) and row.subject_id == subject_id),
                      key=lambda row: (row.effective_from, row.id))
    lo, hi = max(start, stage.start_date), min(end, stage.end_date or end)
    out = []
    day = lo
    while day <= hi:
        active = next((row for row in reversed(relevant) if row.effective_from <= day), None)
        absent = (stage.id, norm(email), day, subject_id) in no_lessons
        if (active is not None and day.weekday() in active.weekdays and day.weekday() < 5
                and not cal.day_off(day, school_days_only=True) and not absent):
            out.append({"respondent_id": norm(email), "stage_id": stage.id,
                        "period_key": S.period_key(day, subject_id), "event_date": day,
                        "event_time": (time.fromisoformat(active.exact_time)
                                       if active.time_mode == "exact" and active.exact_time else None),
                        "subject_id": subject_id, "schedule_mode": active.time_mode,
                        "period_start": day, "period_end": day})
        day += timedelta(days=1)
    return out


def _r8_event_heatmap(db: Session, project: Campaign, query: DynamicsQuery,
                      records: Sequence[AnswerRecord], slots: Sequence[Slot],
                      window: Window, lang: str, t, *, viewer_email: str,
                      viewer_role: str, viewer_is_admin: bool) -> dict[str, Any] | None:
    """Use rule-8 events and existing schedule contracts for hierarchy heatmaps."""
    if query.view_as != "heatmap":
        return None
    # Day heatmaps align Monday–Friday columns; weekends remain axis gaps, not
    # response cells. Weekly slots keep every event tile in chronological order.
    slots = [slot for slot in slots if window.step != "day" or slot.start.weekday() < 5]
    stages = {stage.id: stage for stage in project.stages}
    questions = project_questions(project)
    eligible_question_ids = {
        question.id for question in questions
        if not query.empty_selection
        if (not query.questionnaires or question.stage_id in query.questionnaires)
        and _hierarchy_match(question.category_id, question.group_id,
                             query.categories, query.groups, query.separate_selections)
        and question.type in EVENT_HEATMAP_TYPES
        and (not query.answer_type or _question_type_key(question) == query.answer_type)
    }
    stage_ids = [stage.id for stage in project.stages]
    category_selections = list(db.scalars(select(StageCategory).where(
        StageCategory.stage_id.in_(stage_ids)).order_by(
        StageCategory.stage_id, StageCategory.position, StageCategory.category_id)).all())
    group_selections = list(db.scalars(select(StageGroup).where(
        StageGroup.stage_id.in_(stage_ids)).order_by(
        StageGroup.stage_id, StageGroup.position, StageGroup.group_id)).all())
    categories_by_stage: dict[int, list[int]] = defaultdict(list)
    groups_by_stage_category: dict[tuple[int, int], list[int]] = defaultdict(list)
    group_categories = {question.group_id: question.category_id for question in questions
                        if question.group_id is not None and question.category_id is not None}
    for selection in category_selections:
        categories_by_stage[selection.stage_id].append(selection.category_id)
    for selection in group_selections:
        category_id = group_categories.get(selection.group_id)
        if category_id is not None:
            groups_by_stage_category[(selection.stage_id, category_id)].append(selection.group_id)

    selected_questions = []
    for stage in project.stages:
        stage_questions = [question for question in questions
                           if question.stage_id == stage.id and question.id in eligible_question_ids]
        by_place: dict[tuple[int | None, int | None], list[Question]] = defaultdict(list)
        for question in stage_questions:
            by_place[(question.category_id, question.group_id)].append(question)
        for placed in by_place.values():
            placed.sort(key=question_sort_key)  # code order: A.1.2 before A.1.10, uncoded after
        ordered = list(by_place.get((None, None), ()))
        for category_id in categories_by_stage.get(stage.id, ()):
            ordered.extend(by_place.get((category_id, None), ()))
            for group_id in groups_by_stage_category.get((stage.id, category_id), ()):
                ordered.extend(by_place.get((category_id, group_id), ()))
        seen = {question.id for question in ordered}
        ordered.extend(sorted((question for question in stage_questions if question.id not in seen),
                              key=question_sort_key))
        selected_questions.extend(ordered)
    if not selected_questions:
        return None
    by_stage: dict[int, list[Question]] = defaultdict(list)
    for question in selected_questions:
        by_stage[question.stage_id].append(question)
    list_options = qstore.list_options(db)
    question_data = {q.key: qstore.to_dict(q, list_options) for q in selected_questions}
    labels = {q.id: question_data[q.key]["label"][lang] for q in selected_questions}
    visible_pairs = {(norm(row.email), row.stage_id) for row in records}
    # A respondent with no completed event still needs Missed tiles.  Add the
    # existing stage assignments while retaining role/privacy labels from the
    # authorized answer records whenever available.
    respondents = list(db.scalars(select(StageRespondent).where(
        StageRespondent.stage_id.in_(by_stage))).all()) if by_stage else []
    from .answering import answering_pairs                                  # v9.16.1: no Missed for a silent place
    answering = {(sid, norm(email)) for sid, email in answering_pairs(
        db, [questions[0].stage for questions in by_stage.values() if questions])} if by_stage else set()
    visible_pairs.update((norm(row.email), row.stage_id) for row in respondents
                         if (row.stage_id, norm(row.email)) in answering)
    label_by_pair = {(row.email, row.stage_id): row.author_label for row in records}
    role_by_pair = {(row.email, row.stage_id): row.role for row in records}
    members = {norm(row.email): row.role for row in db.scalars(select(ProjectMember).where(
        ProjectMember.project_id == project.id)).all()}
    respondent_emails = {email for email, _stage_id in visible_pairs}
    users = {norm(row.email): row for row in db.scalars(select(User).where(
        User.email.in_(respondent_emails))).all()} if respondent_emails else {}
    anon_cache = anonymity.AnonCache(db)
    anon_cache._prefs = {row.email: row for row in db.scalars(select(AccountPref).where(
        AccountPref.email.in_(respondent_emails))).all()} if respondent_emails else {}
    candidates = []
    for email, stage_id in sorted(visible_pairs, key=lambda pair: (
            role_by_pair.get(pair, members.get(pair[0], TEACHER)),
            label_by_pair.get(pair, pair[0]), pair[1])):
        if stage_id not in by_stage or stage_id not in stages:
            continue
        role = role_by_pair.get((email, stage_id), members.get(email, TEACHER))
        if viewer_role == TEACHER and role == STUDENT:
            continue
        if query.compare == "teacher" and role != TEACHER:
            continue
        if query.roles and role not in query.roles:
            continue
        identity = users.get(email)
        if identity is None:
            safe_name = email if viewer_is_admin else t(f"r8d.role.{role}")
            identity = SimpleNamespace(email=email, name=safe_name, role=role)
        display = anonymity.author_display(
            db, identity, anonymity.ADMIN_VIEW if viewer_is_admin else anonymity.READER_VIEW,
            role=role, t=t, lang=lang, cache=anon_cache)
        if query.authors and display.key not in query.authors:
            continue
        candidates.append({"respondent_id": email, "stage_id": stage_id, "role": role,
                           "label": label_by_pair.get((email, stage_id), display.label),
                           "author_key": display.key, "anonymous": display.anonymous,
                           "questionnaire_label": C.stage_title(stages[stage_id], lang),
                           "fixed_weekdays": (stages[stage_id].periodicity == P.DAILY and
                                              stages[stage_id].school_days_only),
                           "daily_layout": stages[stage_id].periodicity == P.DAILY,
                           # Daily and per-lesson events sit in their weekday column; weekly
                           # and free submissions span their week.
                           "day_columns": stages[stage_id].periodicity in (P.DAILY, P.CUSTOM),
                           "expected_weekdays": (tuple(range(5))
                                                 if stages[stage_id].school_days_only
                                                 else tuple(range(7)))
                                                if stages[stage_id].periodicity == P.DAILY else (),
                           "questions": [{"id": q.key,
                                          "label": (f"{labels[q.id]} · "
                                                    f"{(q.unit_labels or {}).get(lang) or (q.unit_labels or {}).get('fr')}"
                                                    if q.type == "number" and
                                                    ((q.unit_labels or {}).get(lang) or
                                                     (q.unit_labels or {}).get("fr")) else labels[q.id]),
                                          "code": labels[q.id].split(" · ", 1)[0]}
                                         for q in by_stage[stage_id]],
                           "aggregate_label": t("r8d.group_value")})
    if not viewer_is_admin:
        duplicate_keys: dict[str, list[str]] = defaultdict(list)
        for candidate in candidates:
            if (candidate["anonymous"] and
                    candidate["author_key"] not in duplicate_keys[candidate["label"]]):
                duplicate_keys[candidate["label"]].append(candidate["author_key"])
        numbered = {key: f"{label} · {index}"
                    for label, keys in duplicate_keys.items() if len(keys) > 1
                    for index, key in enumerate(sorted(keys), 1)}
        for candidate in candidates:
            candidate["label"] = numbered.get(candidate["author_key"], candidate["label"])
    row_groups = []
    for candidate in candidates:
        candidate.pop("author_key", None)
        candidate.pop("anonymous", None)
        row_groups.append(candidate)
    if not row_groups:
        return None
    expectations: list[dict[str, Any]] = []
    no_lessons = {(row.stage_id, norm(row.email), row.day, row.subject_id)
                  for row in db.scalars(select(NoLesson).where(
                      NoLesson.stage_id.in_(by_stage), NoLesson.day >= window.start,
                      NoLesson.day <= window.end)).all()}
    schedule_versions = list(db.scalars(select(ScheduleVersion).where(
        ScheduleVersion.stage_id.in_(by_stage)).order_by(
        ScheduleVersion.stage_id, ScheduleVersion.email, ScheduleVersion.subject_id,
        ScheduleVersion.effective_from, ScheduleVersion.id)).all())
    cal = calendar_for(db, project)
    stage_ids = set(by_stage)
    entries = list(db.scalars(select(Entry).where(Entry.stage_id.in_(stage_ids))
                              .options(selectinload(Entry.user))).all()) if stage_ids else []
    today = window.today or date.today()
    cancelled = C.cancelled_on(project, ZoneInfo("Europe/Vilnius"))
    late_weeks: set[tuple[str, int, date]] = set()
    for group in row_groups:
        stage = stages[group["stage_id"]]
        email = group["respondent_id"]
        if (stage.setup_state or "ready") != "ready":
            continue          # Round 13: a draft questionnaire expects nothing (its stored answers still show)
        if stage.periodicity == S.CUSTOM:
            subject_ids = sorted({row.subject_id for row in schedule_versions
                                  if row.stage_id == stage.id and norm(row.email) == email},
                                 key=lambda value: value or 0)
            for subject_id in subject_ids:
                expectations.extend(_r8_custom_expectations(
                    stage, email, subject_id, window.start, window.end,
                    schedule_versions, no_lessons, cal))
        elif W.is_weekly(stage):
            # One expected week however many questionnaires it has.  A week with a questionnaire
            # needs no tile of its own: a late one carries the mark (``missed_week`` below).
            for unit in weekly_units(db, stage, {email: users.get(email)}, entries, window.start,
                                     window.end, today, cal, cancelled):
                if unit.has_entries:
                    if not unit.on_time:
                        late_weeks.add((email, stage.id, unit.monday))
                    continue
                expectations.append({
                    "respondent_id": email, "stage_id": stage.id, "period_key": W.week_key(unit.monday),
                    "event_date": min(max(unit.due, unit.start, window.start), unit.end, window.end),
                    "event_time": None, "subject_id": None, "schedule_mode": None,
                    "open": today <= unit.until, "period_start": unit.start, "period_end": unit.end})
        else:
            periodic = A8.periodic_expectations(
                {"id": stage.id, "periodicity": stage.periodicity,
                 "start_date": stage.start_date, "end_date": stage.end_date,
                 "school_days_only": stage.school_days_only}, [email],
                window.start, window.end)
            expectations.extend(event for event in periodic
                                if not cal.day_off(event["event_date"], stage.school_days_only))
    completed = []
    for entry in entries:
        email = norm(entry.user.email)
        if (email, entry.stage_id) not in visible_pairs:
            continue
        day = entry.observed_on or entry.created_at.date()
        stage = stages[entry.stage_id]
        parsed = W.parse_key(entry.period_key or "") if W.is_weekly(stage) else None
        if parsed and parsed[0] == W.SCOPE_WEEK:
            if window.step == "day":
                continue                      # a week summary is never shown as a day
            day = max(parsed[1], stage.start_date or parsed[1])
        if not window.start <= day <= window.end:
            continue
        late = parsed is not None and W.is_late(db, entry)
        week = (email, entry.stage_id, W.monday_of(parsed[1])) if parsed else None
        # A week with late questionnaires only is still a missed week, counted once.
        missed_week = week in late_weeks
        late_weeks.discard(week)
        moment = next((q for q in questions if q.stage_id == entry.stage_id and q.type == "moment"), None)
        moment_value = (entry.answers or {}).get(moment.key) if moment else None
        completed.append({"respondent_id": email, "stage_id": entry.stage_id,
                          # r16: matched across a daily <-> once change, so the period is not also "missed"
                          "period_key": F.matched_key(stage, entry) or entry.period_key,
                          "subject_id": entry.subject_id,
                          "entry_id": entry.id,
                          "at": datetime.combine(day, entry.created_at.time()),
                          "event_date": day, "time_of_day": moment_value,
                          "late": late, "missed_week": missed_week,
                          "answers": entry.answers or {}})
    aggregate_questions = None
    eligible_links_by_slot = None
    if query.categories or query.groups:
        aggregate_questions = [{"id": q.key, "type": q.type, "min": q.min, "max": q.max,
                                "link_id": links.group_key(q)}
                               for q in selected_questions]
        if query.value_mode == "raw":
            series_ids: set[str] = set()
            present: dict[tuple[str, str], set[str]] = defaultdict(set)
            for record in records:
                if record.kind != "scale" or record.link_id is None or _numeric(record) is None:
                    continue
                slot_index = _slot_index(slots, record.day)
                if slot_index is None:
                    continue
                series_id, _label = _series_key(record, query.compare, t)
                series_ids.add(series_id)
                present[(slots[slot_index].key, record.link_id)].add(series_id)
            link_ids = {links.group_key(q) for q in selected_questions
                        if q.type == "scale" and links.group_key(q) is not None}
            eligible_links_by_slot = {
                slot.key: {link for link in link_ids
                           if present.get((slot.key, link), set()) == series_ids}
                for slot in slots
            }
    slot_dicts = [{"key": slot.key, "start": slot.start, "end": slot.end,
                   "label": slot.label, "axis_label": slot.axis_label, "sub": slot.sub,
                   "today_offset": slot.today_offset,
                   "today": slot.today, "optional": slot.optional, "optional_label": slot.optional_label,
                   "weekday_labels": ([t(f"weekday_short.{(slot.start + timedelta(days=offset)).weekday()}")
                                        for offset in range((slot.end - slot.start).days + 1)]
                                       if window.step == "week"
                                       and any(group.get("day_columns") for group in row_groups) else [])}
                  for slot in slots]
    heatmap = A8.build_heatmap(
        slot_dicts, row_groups, expectations, completed,
        schedule_modes=set(query.schedule_times) or None,
        time_of_day_values=set(query.time_of_day) or None,
        aggregate_questions=aggregate_questions, aggregate_mode=query.value_mode,
        eligible_links_by_slot=eligible_links_by_slot, today=window.today or date.today())
    direction_rows = db.execute(select(
        QuestionCategory.id, QuestionCategory.direction,
        QuestionGroup.id, QuestionGroup.direction).outerjoin(
        QuestionGroup, QuestionGroup.category_id == QuestionCategory.id).where(
        QuestionCategory.project_id == project.id)).all()
    category_directions = {category_id: category_direction
                           for category_id, category_direction, _group_id, _group_direction
                           in direction_rows}
    group_directions = {group_id: group_direction
                        for _category_id, _category_direction, group_id, group_direction
                        in direction_rows if group_id is not None}
    question_directions = {question.id: _legacy_direction(core9.effective_direction({
        "chart_direction": question.chart_direction,
        "group_direction": group_directions.get(question.group_id),
        "category_direction": category_directions.get(question.category_id),
    })) for question in selected_questions}
    for row in heatmap["rows"]:
        row["group_key"] = f"{row['respondent_id']}:{row['stage_id']}"
        question = next((q for q in selected_questions if q.key == row["question_id"]), None)
        if question is not None:
            direction = question_directions[question.id]
        else:
            selected_directions = {
                question_directions[item.id]
                for item in selected_questions
                if _hierarchy_match(item.category_id, item.group_id,
                                    query.categories, query.groups, query.separate_selections)
            }
            direction = next(iter(selected_directions)) if len(selected_directions) == 1 else "none"
        row["direction"] = direction
        aggregate_scales = [item for item in (aggregate_questions or ())
                            if item.get("type") == "scale"
                            and item.get("min") is not None and item.get("max") is not None]
        aggregate_min = (sum(float(item["min"]) for item in aggregate_scales) / len(aggregate_scales)
                         if aggregate_scales else None)
        aggregate_max = (sum(float(item["max"]) for item in aggregate_scales) / len(aggregate_scales)
                         if aggregate_scales else None)
        for tiles in row["cells"].values():
            for tile in tiles:
                value = tile.get("value")
                tile["label"] = (t("r8d.cant_assess_short") if tile.get("cant_assess") else
                                 _fmt_fixed(value, int(question.decimals or 0), lang)
                                 if question and question.type == "number" and isinstance(value, (int, float)) else
                                 _fmt_change(value, lang)
                                 if question and question.type == "change" and
                                 isinstance(value, (int, float)) and not isinstance(value, bool) else
                                 _fmt_num(value, lang)
                                 if question and question.type == "scale" and
                                 isinstance(value, (int, float)) and not isinstance(value, bool) else
                                 (str(round(value)) if query.value_mode == "normalised" else _fmt_num(value, lang))
                                 if question is None and isinstance(value, (int, float)) and not isinstance(value, bool) else
                                 display_value(question_data.get(question.key) if question else None,
                                               value, lang, t)
                                 if tile["state"] == "completed" else "")
                tile["percent"] = (row["row_kind"] == "aggregate" and query.value_mode == "normalised"
                                   and not tile.get("cant_assess")
                                   and isinstance(value, (int, float)) and not isinstance(value, bool))
                if tile.get("cant_assess"):
                    tile["level"] = None
                    tile["neutral_value"] = True
                elif question is not None:
                    tile["level"] = _event_tile_level(
                        question.type, value, question.min, question.max, direction)
                    tile["neutral_value"] = tile["state"] == "completed" and tile["level"] is None
                elif row["row_kind"] == "aggregate":
                    minimum, maximum = ((0, 100) if tile["percent"] else
                                        (aggregate_min, aggregate_max))
                    tile["level"] = _event_tile_level(
                        "scale", value, minimum, maximum, direction)
                    tile["neutral_value"] = tile["state"] == "completed" and tile["level"] is None
                else:
                    tile["level"] = None
    sources = _questionnaire_bands(project, slots, window, lang, set(by_stage), t)
    questionnaires_full_period = _questionnaires_cover_window(sources, slots)
    questionnaire_band_height = (0 if questionnaires_full_period else
                                 69 if any(band["lane"] for band in sources) else
                                 46 if sources else 0)
    scale_ranges = sorted({(question.min, question.max) for question in selected_questions
                           if question.type == "scale"
                           and question.min is not None and question.max is not None})
    scale_badge = (t("r7e.scale_range", min=scale_ranges[0][0], max=scale_ranges[0][1])
                   if len(scale_ranges) == 1 else
                   t("r8d.scale_ranges", ranges=" / ".join(
                       f"{minimum}–{maximum}" for minimum, maximum in scale_ranges))
                   if scale_ranges else "")
    units = list(dict.fromkeys(
        (question.unit_labels or {}).get(lang) or (question.unit_labels or {}).get("fr")
        for question in selected_questions if question.type == "number"
        if (question.unit_labels or {}).get(lang) or (question.unit_labels or {}).get("fr")))
    unit_badge = (t("r8d.unit", unit=units[0]) if len(units) == 1 else
                  t("r8d.units", units=" / ".join(units)) if units else "")
    value_badge = " · ".join(part for part in (scale_badge, unit_badge) if part)
    if not value_badge and any(question.type == "change" for question in selected_questions):
        value_badge = t("r8d.change_axis")
    if not value_badge and any(question.type == "yesno" for question in selected_questions):
        value_badge = t("r7e.percent_yes")
    return {"kind": "event_heatmap", "title": t("r8d.heatmap_title"),
            "subtitle": t("r8d.heatmap_description"), "id": "dyn-r8-heatmap",
            "question_id": None, "series": [], "data": [], "kpi": [],
            "slots": heatmap["slots"], "rows": heatmap["rows"], "roles": heatmap["roles"],
            "value_badge": value_badge,
            "value_mode": query.value_mode, "snapshot": False, "empty": not heatmap["rows"],
            "valid_types": (), "type_links": [], "type_form_params": [],
            "questionnaire_bands": sources,
            "questionnaire_band_height": questionnaire_band_height,
            "questionnaires_full_period": questionnaires_full_period,
            "questionnaire_sources": sources, "source_caption": None,
            "holiday_notes": [{"period": slot.label, "weeks": slot.holiday_weeks} for slot in slots
                              if slot.holiday_weeks and window.step in ("month", "questionnaire")],
            "completion_series": [], "optional_bands": _optional_bands(slots),
            "long_period": len(slots) > 4, "very_long_period": len(slots) > 8}


def build_charts(db: Session, project: Campaign, query: DynamicsQuery, records: list[AnswerRecord],
                 today: date, tz, lang: str, t, *, allow_gap: bool = True,
                 viewer_email: str = "", viewer_role: str = "reader",
                 viewer_is_admin: bool = False) -> dict[str, Any]:
    window = resolve_window(project, query, today)
    # D30 date family; a window that ends today says so (the axis marks that week TODAY).
    window = replace(window, label=(t("r9t.range_to_today", start=datefmt.day(window.start, t))
                                    if window.end == today and window.start < today else
                                    datefmt.range_(window.start, window.end, t)))
    # These lenses have no Days / Week summaries switch: one kind per line, never both in one average.
    event_records = [r for r in records if window.start <= r.day <= window.end]
    all_records = weekly_records(one_weekly_kind(records, query.compare), "both", window.step)
    current = [r for r in all_records if window.start <= r.day <= window.end]
    previous = _previous_records(all_records, window)
    slots = slots_for(db, project, window, lang, t, today)
    completion_snapshot = completion_units(db, project, window, tz, today)
    completion = completion_total(completion_snapshot)
    hierarchy_view = bool(query.categories or query.groups or query.compare in ("category", "group"))
    hierarchy = _hierarchy_rows(db, project.id, lang)
    aggregate_charts = _r8_aggregate_charts(
        db, project, query, current, slots, lang, t, hierarchy=hierarchy)
    if query.compare in ("role", "subject"):
        for chart in aggregate_charts:
            chart_id = str(chart.get("aggregate_chart_id") or "")
            level, _, raw_id = chart_id.partition(":")
            try:
                target_id = int(raw_id)
            except ValueError:
                continue
            scoped_current = [row for row in current if
                              (row.group_id if level == "group" else row.category_id) == target_id]
            scoped_previous = [row for row in previous if
                               (row.group_id if level == "group" else row.category_id) == target_id]
            label = chart.get("title", "")
            if " · " in label:
                label = label.split(" · ", 1)[1]
            chart["title"] = t(
                "r9t.by_subject" if query.compare == "subject" else "r9t.by_role", name=label)
            occupied = sorted({index for row in scoped_current
                               if (index := _slot_index(slots, row.day)) is not None})
            latest_slot = slots[occupied[-1]] if occupied else None
            latest = ([row for row in scoped_current
                       if latest_slot.start <= row.day <= latest_slot.end]
                      if latest_slot is not None else [])
            stage_ids = {row.stage_id for row in scoped_current}
            completion_roles = ({TEACHER} if query.compare == "subject" else
                                set(query.roles) or None)
            chart_completion = completion_total(
                completion_snapshot, stage_ids=stage_ids or None,
                roles=completion_roles, subject_ids=set(query.subjects) or None)
            # Change = the last period against the period before it (the same comparison as the
            # per-role arrows), in the chart's value mode (normalised % or raw average).
            previous_slot = slots[occupied[-2]] if len(occupied) > 1 else None
            last_previous = ([row for row in scoped_current
                              if previous_slot.start <= row.day <= previous_slot.end]
                             if previous_slot is not None else [])
            normalised = chart.get("value_mode") == "normalised"
            chart["kpi"] = _view_kpis(
                chart, _normalised_rows(latest) if normalised else latest,
                _normalised_rows(last_previous) if normalised else last_previous,
                chart_completion, window, lang, False, t,
                scoped_current, _slot_caption(latest_slot, window, t) if latest_slot else "",
                (t("r7e.vs_week_of", date=_slot_caption(previous_slot, window, t, wrap=False))
                 if previous_slot is not None and window.step == "week" else ""))
            if normalised and chart["kpi"] and chart["kpi"][0]["value"] != "—":
                chart["kpi"][0]["value"] += " %"

    aggregate_availability = next((chart.get("availability") for chart in aggregate_charts), None)
    effective_query = (replace(query, value_mode="normalised")
                       if query.value_mode == "raw" and aggregate_availability
                       and not aggregate_availability.get("raw") else query)
    event_heatmap = (_r8_event_heatmap(db, project, effective_query, event_records, slots,
                                       window, lang, t, viewer_email=viewer_email,
                                       viewer_role=viewer_role,
                                       viewer_is_admin=viewer_is_admin)
                     if query.view_as == "heatmap" else None)
    r8_charts = [event_heatmap] if event_heatmap is not None else aggregate_charts
    combined_change = (_r8_change_chart(query, current, slots, lang, t)
                       if query.view_as != "heatmap" and
                       (hierarchy_view or query.compare == "question") else None)
    trend_chart = (_r8_trend_chart(query, current, slots, lang, t)
                   if query.view_as == "over_time" and query.compare == "question"
                   and not hierarchy_view else None)
    number_charts = (_r8_number_charts(query, current, slots, lang, t)
                     if query.view_as != "heatmap" and trend_chart is None else [])
    groups: dict[str, list[AnswerRecord]] = defaultdict(list)
    if query.view_as != "heatmap" and not hierarchy_view and trend_chart is None:
        for record in current:
            if combined_change is not None and record.kind == "change":
                continue
            if number_charts and record.kind == "number":
                continue
            indicator = (_role_concept_key(record)
                         if query.compare in ("role", "subject") else record.indicator_key)
            groups[indicator].append(record)
    stage_by_id = {stage.id: stage for stage in project.stages}
    source_stage_ids: dict[str, set[int]] = defaultdict(set)
    for question in project_questions(project):
        if question.stage_id in stage_by_id:
            source_stage_ids[_indicator_key(question)].add(question.stage_id)
    charts = list(r8_charts)
    if trend_chart is not None:
        charts.append(trend_chart)
    charts.extend(number_charts)
    if combined_change is not None:
        charts.append(combined_change)
    for gi, (indicator, rows) in enumerate(groups.items(), 1):
        title, kind = rows[0].title, rows[0].kind
        if query.compare == "role":
            title = _role_concept_title(indicator, rows, hierarchy[0], hierarchy[1], t)
        elif query.compare == "subject":
            title = _subject_concept_title(indicator, rows, hierarchy[0], hierarchy[1], t)
        question_id = rows[0].question_id
        valid_types = VALID_TYPES_BY_QUESTION.get(kind, ("over_time",))
        if kind in ("change", "number"):
            # Round 10: the redesigned comparisons work for Change and Number questions too.
            valid_types = tuple(dict.fromkeys(valid_types + ("gap", "before_after")))
        if not allow_gap:
            valid_types = tuple(value for value in valid_types if value != "gap")
        relevant_stage_ids = source_stage_ids.get(indicator) or {row.stage_id for row in rows}
        if query.questionnaires:
            relevant_stage_ids &= set(query.questionnaires)
        source_stages = [stage_by_id[stage_id] for stage_id in relevant_stage_ids
                         if stage_id in stage_by_id]
        snapshot = bool(source_stages and
                        all(stage.periodicity == P.ONCE for stage in source_stages))
        override = query.chart_type_for(question_id)
        chart_view = ("snapshot" if snapshot else
                      override or (query.view_as if query.view_as in valid_types else "over_time"))
        if chart_view == "gap" and not (any(x.role == STUDENT for x in rows)
                                        and any(x.role in (TEACHER, PARENT) for x in rows)):
            chart_view = "over_time"
        # Compare-roles is a comparison of one linked concept across role-specific
        # questionnaires.  Normalise each scale to 0–100 by default; the card's
        # Average (raw) control restores the original values.
        chart_rows = rows
        raw_ranges = {(row.scale_min, row.scale_max) for row in rows if row.kind == "scale"}
        raw_available = len(raw_ranges) <= 1
        role_value_mode = query.value_mode if raw_available else "normalised"
        if query.compare in ("role", "subject") and role_value_mode == "normalised" and kind == "scale":
            # Every scale row moves to the 0–100 axis, including unanswered/"can't assess"
            # rows: the axis must never keep a raw 0–4 range from a non-numeric first row.
            chart_rows = [replace(row,
                                  value=(100.0 * (float(row.value) - row.scale_min) /
                                         (row.scale_max - row.scale_min)),
                                  scale_min=0, scale_max=100)
                          if isinstance(row.value, (int, float)) and not isinstance(row.value, bool)
                          and row.scale_max > row.scale_min else
                          replace(row, scale_min=0, scale_max=100) if row.kind == "scale" else row
                          for row in rows]
        if not snapshot and chart_view in ("gap", "before_after"):
            # Round 10: the redesigned "Differences between roles" / "Compare two periods" card.
            from . import trends10 as T10
            bridged = T10.bridge_card(db, project, query, all_records, rows[0].indicator_key, today, tz,
                                      lang, t, chart_view, viewer_teacher=viewer_role == TEACHER)
            if bridged is not None:
                bridged.update({"id": f"dyn-q{question_id}", "question_id": question_id,
                                "selected_type": chart_view, "snapshot": False,
                                "anchor": f"chart-{question_id}"})
                bridged["controls"]["view_param"] = f"type[{question_id}]"
                charts.append(bridged)
                continue
        if snapshot:
            chart = _snapshot_chart(chart_rows, query, title, kind, lang, t)
        elif chart_view == "gap":
            chart = _gap_chart(chart_rows, t)
        elif chart_view == "heatmap":
            chart = _heatmap_chart(chart_rows, slots, query, title, lang, t)
        elif chart_view == "weekday":
            chart = _weekday_chart([r for r in chart_rows if r.weekly_scope != W.SCOPE_WEEK],
                                   query, title, lang, t)
        elif chart_view == "ranking":
            school_weeks = previous_school_week_starts(db, project, window)
            old_rows = [r for r in all_records if r.indicator_key == rows[0].indicator_key
                        and r.day - timedelta(days=r.day.weekday()) in school_weeks]
            chart = _ranking_chart(chart_rows, old_rows, query, title, lang, t)
        elif chart_view == "before_after":
            chart = _before_after_chart(project, all_records, rows[0].indicator_key,
                                        query, title, lang, t, db=db, today=today)
        else:
            chart = _time_chart(chart_rows, slots, query, title, kind, lang, t)
        chart["id"] = f"dyn-q{question_id}"
        chart["question_id"] = question_id
        chart["selected_type"] = chart_view
        resolved_directions = {row.direction for row in rows}
        chart["direction_rule"] = t(
            "r9t.direction." + (next(iter(resolved_directions))
                                 if len(resolved_directions) == 1 else "none"))
        chart["value_mode"] = (role_value_mode
                               if query.compare in ("role", "subject") else query.value_mode)
        chart["value_toggle"] = bool(query.compare in ("role", "subject") and kind == "scale")
        chart["compare_toggle"] = bool(query.view_as == "over_time" and kind == "scale"
                                       and query.compare in ("role", "subject"))
        if chart["value_toggle"]:
            chart["availability"] = {"normalised": True, "raw": raw_available}
            chart["raw_reason"] = "" if raw_available else t("r8d.raw_unavailable")
        chart["value_badge"] = (t("r8d.normalised") if chart["value_toggle"]
                                and chart["value_mode"] == "normalised" else
                                t("r9t.average_raw") if chart["value_toggle"] else
                                chart.get("value_badge"))
        chart["valid_types"] = () if snapshot else valid_types
        chart["type_links"] = [{"value": value, "label": t(f"r10t.view.{value}"),
                                "query": query.query_string(**{f"type[{question_id}]": value})}
                               for value in (() if snapshot else valid_types)]
        chart["type_form_params"] = [
            {"name": name, "values": value if isinstance(value, list) else [value]}
            for name, value in query.params().items()
            if name != f"type[{question_id}]"
        ]
        chart["optional_bands"] = _optional_bands(slots)
        chart["snapshot"] = snapshot
        chart["range_label"] = window.label
        chart["previous_range_label"] = datefmt.range_(window.previous_start, window.previous_end, t)
        occupied = sorted({idx for row in rows if (idx := _slot_index(slots, row.day)) is not None})
        latest_slot = slots[occupied[-1]] if occupied else None
        latest = ([row for row in rows if latest_slot.start <= row.day <= latest_slot.end]
                  if latest_slot is not None else [])
        if query.period == "all" and len(occupied) > 1:
            previous_slot = slots[occupied[-2]]
            kpi_previous = [row for row in rows if previous_slot.start <= row.day <= previous_slot.end]
        else:
            kpi_previous = previous
        previous_indicator = (kpi_previous if chart_view == "gap" else
                              [r for r in kpi_previous if r.indicator_key == rows[0].indicator_key])
        completion_scope = {
            "stage_ids": {row.stage_id for row in rows},
            "roles": ({TEACHER} if query.compare == "subject" else set(query.roles) or None),
            "subject_ids": set(query.subjects) or None,
        }
        chart_completion = completion_total(completion_snapshot, **completion_scope)
        current_caption = _slot_caption(latest_slot, window, t, wrap=False) if latest_slot else ""
        previous_caption = (_slot_caption(previous_slot, window, t, wrap=False)
                            if query.period == "all" and len(occupied) > 1 else "")
        if window.step == "week" and current_caption:
            current_caption = t("r7e.week_of", date=current_caption)
            if query.compare == "role":
                current_caption += " · " + t("r7e.all_roles")
            if previous_caption:
                previous_caption = t("r7e.vs_week_of", date=previous_caption)
        chart["kpi"] = _view_kpis(chart, latest, previous_indicator, chart_completion, window,
                                  lang, False, t, rows,
                                  current_caption, previous_caption)
        sources = _questionnaire_bands(project, slots, window, lang, relevant_stage_ids, t)
        chart["questionnaire_sources"] = sources
        chart["source_caption"] = sources[0] if len(sources) == 1 else None
        chart["questionnaires_full_period"] = (
            len(sources) > 1 and not snapshot and _questionnaires_cover_window(sources, slots))
        chart["questionnaire_bands"] = sources if len(sources) > 1 and not snapshot else []
        chart["questionnaire_band_height"] = (
            69 if any(band["lane"] for band in chart["questionnaire_bands"]) else
            46 if chart["questionnaire_bands"] else 0)
        if query.completion and chart_view == "over_time":
            chart["completion_series"] = [
                {"period": slot.label, "done": done, "expected": due,
                 "optional": slot.optional, "future": slot.future,
                 "value": (round(100 * done / due)
                           if due and not slot.future and not slot.optional else None)}
                for slot in slots
                for done, due in [completion_total(
                    completion_snapshot, date_from=slot.start, date_to=slot.end,
                    **completion_scope)]
            ]
        chart["holiday_notes"] = [
            {"period": slot.label, "weeks": slot.holiday_weeks} for slot in slots
            if slot.holiday_weeks and window.step in ("month", "questionnaire")]
        chart["empty"] = not chart_has_data(chart)
        annotate_chart_series(chart, t)
        charts.append(chart)
    charts.sort(key=lambda chart: chart.get("snapshot", False))
    _assign_page_colours(charts)
    for chart in charts:
        if chart.get("number_chart"):
            _pin_number_colours(chart.get("series", ()))
    optional = [{"start": s.start, "end": s.end, "kind": s.optional,
                 "label": s.optional_label} for s in slots if s.optional]
    availability = aggregate_availability or next((chart.get("availability") for chart in charts
                                                   if chart.get("r8_aggregate")), None)
    return {"query": query, "window": window, "slots": slots, "charts": charts,
            "timeline_charts": [chart for chart in charts if not chart["snapshot"]],
            "snapshot_charts": [chart for chart in charts if chart["snapshot"]],
            "completion": completion, "optional": optional, "optional_bands": _optional_bands(slots),
            "truncated": len(slots) >= MAX_SLOTS,
            "value_mode_availability": availability,
            "value_mode": next((chart.get("value_mode") for chart in charts
                                if chart.get("r8_aggregate")), effective_query.value_mode)}


def build_dose_wellbeing_chart(records: Sequence[AnswerRecord], slots: Sequence[Slot],
                               query: DynamicsQuery, lang: str, t, *,
                               mode: str = "direction",
                               wellbeing_records: Sequence[AnswerRecord] | None = None
                               ) -> dict[str, Any] | None:
    """Build the Q12 direction-only comparison without implying a shared unit axis.

    ``wellbeing_records`` narrows the well-being side to the refined questionnaire
    tree (e.g. category C · Physical well-being); the dose side stays the number
    question wherever it lives in the tree.
    """
    number_rows = [row for row in one_weekly_kind(records)
                   if row.kind == "number" and row.direction in ("higher", "lower")]
    scale_rows = [row for row in (records if wellbeing_records is None else wellbeing_records)
                  if row.kind == "scale" and row.direction in ("higher", "lower")]
    if not number_rows or not scale_rows:
        return None
    roles_with_number = {row.role for row in number_rows}
    roles_with_scale = {row.role for row in scale_rows}
    matched_roles = roles_with_number & roles_with_scale
    if not matched_roles:
        return None
    role = next((candidate for candidate in (PARENT, TEACHER, STUDENT)
                 if candidate in matched_roles), sorted(matched_roles)[0])
    number_rows = [row for row in number_rows if row.role == role]
    scale_rows = without_summaries([row for row in scale_rows if row.role == role])
    unit_groups: dict[str, list[AnswerRecord]] = defaultdict(list)
    for row in number_rows:
        unit_groups[row.unit_key or row.unit_label or "number"].append(row)
    unit_key, number_rows = max(unit_groups.items(), key=lambda item: len(item[1]))
    dose_directions = {row.direction for row in number_rows}
    if len(dose_directions) != 1:
        return None
    # One number question per dose line: averaging "Prescribed dose" with "Dose actually taken"
    # would chart a value nobody entered.  A question picked in the tree wins; otherwise the
    # most-answered one (ties: the later question, e.g. "taken" after "prescribed").
    by_question = Counter(row.question_id for row in number_rows)
    picked = [qid for qid in by_question if qid in set(query.questions)]
    dose_question = (max(picked, key=lambda qid: (by_question[qid], qid)) if picked else
                     max(by_question, key=lambda qid: (by_question[qid], qid)))
    number_rows = [row for row in number_rows if row.question_id == dose_question]
    dose_title = next((row.title for row in number_rows if row.title), "")
    unit_label = next((row.unit_label for row in number_rows if row.unit_label), unit_key)
    dose_question_ids = [dose_question]

    dose_actual: list[float | None] = []
    wellbeing_actual: list[float | None] = []
    answer_counts: list[tuple[int, int]] = []
    for slot in slots:
        dose = [(row, value) for row in number_rows if slot.start <= row.day <= slot.end
                if (value := _numeric(row)) is not None]
        wellbeing = [(row, 100.0 - normalised if row.direction == "lower" else normalised)
                     for row in scale_rows if slot.start <= row.day <= slot.end
                     for value in [_numeric(row)]
                     if value is not None and row.scale_max > row.scale_min
                     for normalised in [100.0 * (value - row.scale_min) /
                                        (row.scale_max - row.scale_min)]]
        dose_actual.append(_metric(averaging_units(dose), "average"))
        wellbeing_actual.append(_metric(averaging_units(wellbeing), "average"))
        answer_counts.append((len(dose), len(wellbeing)))
    observed_dose = [value for value in dose_actual if value is not None]
    dose_min = min(observed_dose, default=0.0)
    dose_max = max(observed_dose, default=dose_min)

    def direction_value(value: float | None) -> float | None:
        if value is None:
            return None
        if dose_max == dose_min:
            return 50.0
        normalised = 100.0 * (value - dose_min) / (dose_max - dose_min)
        return 100.0 - normalised if dose_directions == {"lower"} else normalised

    dose_points = [{"slot": index, "value": direction_value(value),
                    "label": _fmt_num(value, lang), "n": answer_counts[index][0],
                    "date": slots[index].label}
                   for index, value in enumerate(dose_actual) if value is not None]
    dose_actual_points = [{"slot": index, "value": value,
                           "label": _fmt_num(value, lang), "n": answer_counts[index][0],
                           "date": slots[index].label}
                          for index, value in enumerate(dose_actual) if value is not None]
    wellbeing_points = [{"slot": index, "value": value, "label": _fmt_num(value, lang),
                         "n": answer_counts[index][1], "date": slots[index].label}
                        for index, value in enumerate(wellbeing_actual) if value is not None]
    direction_series = [
        {"key": (f"q:{dose_question_ids[0]}" if len(dose_question_ids) == 1 else "dose"),
         "name": (f"{dose_title} · {unit_label}" if dose_title else t("r9t.dose.series", unit=unit_label)),
         "colour": 1,
         "points": dose_points, "segments": _segments(dose_points, slots, False),
         "marker": "circle", "unit": unit_label, "bar_index": 0},
        {"key": "wellbeing", "name": t("r9t.dose.wellbeing"), "colour": 3,
         "points": wellbeing_points, "segments": _segments(wellbeing_points, slots, False),
         "marker": "square", "unit": t("r9t.dose.normalised_unit"), "bar_index": 1},
    ]
    mode = mode if mode in {"direction", "actual", "wellbeing"} else "direction"
    if mode == "actual":
        series = [{**direction_series[0], "points": dose_actual_points,
                   "segments": _segments(dose_actual_points, slots, False)}]
        y_min, y_max = dose_min, dose_max
        if y_min == y_max:
            y_min, y_max = y_min - 1.0, y_max + 1.0
        value_badge = t("r9t.dose.series", unit=unit_label)
    elif mode == "wellbeing":
        series = [direction_series[1]]
        y_min, y_max = 0.0, 100.0
        value_badge = t("r9t.dose.wellbeing")
    else:
        series = direction_series
        y_min, y_max = 0.0, 100.0
        value_badge = t("r9t.dose.direction_only")
    data = []
    for index, slot in enumerate(slots):
        values = []
        if dose_actual[index] is not None:
            values.append({"series": t("r9t.dose.actual"),
                           "value": _fmt_num(dose_actual[index], lang),
                           "answers": answer_counts[index][0], "unit": unit_label})
        if wellbeing_actual[index] is not None:
            values.append({"series": t("r9t.dose.wellbeing"),
                           "value": _fmt_num(wellbeing_actual[index], lang),
                           "answers": answer_counts[index][1],
                           "unit": t("r9t.dose.normalised_unit")})
        data.append({"period": slot.label, "values": values})
    selected_type = query.aggregate_chart_type_for("dose:wellbeing") or query.chart_scale
    selected_type = selected_type if selected_type in CHART_SCALE else "lines"
    chart = {
        "id": "dyn-dose-wellbeing", "kind": selected_type, "question_kind": "number",
        "title": t("r9t.dose.title"), "subtitle": t("r9t.dose.subtitle"),
        "series": series, "slots": list(slots), "data": data,
        "y_min": y_min, "y_max": y_max, "full_min": y_min, "full_max": y_max,
        "percent": False, "series_count": len(series), "no_answers": [], "small": False,
        "question_id": None, "aggregate_chart_id": "dose:wellbeing",
        "selected_type": selected_type, "valid_types": CHART_SCALE,
        "type_links": [{"value": value, "label": t(f"r8d.chart.{value}")} for value in CHART_SCALE],
        "type_form_params": (_r8_chart_form(query, "dose:wellbeing", selected_type, t)[1] +
                             [{"name": "dose_mode", "values": [mode]}]),
        "optional_bands": _optional_bands(slots), "questionnaire_bands": [],
        "questionnaire_band_height": 0, "questionnaire_sources": [], "source_caption": None,
        "kpi": [], "holiday_notes": [], "completion_series": [], "snapshot": False,
        "empty": not series or not any(item["points"] for item in series),
        "direction_only": True, "dose_mode": mode, "dose_unit": unit_label,
        # Direction mode: two units never share one axis — the dose keeps its own mg axis on
        # the left (in its series colour) and well-being its % axis on the right.
        "dual_axis": _dose_dual_axis(dose_min, dose_max, dose_directions == {"lower"}, unit_label,
                                     lang) if mode == "direction" else None,
        "hide_y_axis": False,
        "value_badge": value_badge, "matched_role": role,
        "direction_rule": t("r9t.dose.direction_rule"),
    }
    annotate_chart_series(chart, t)
    # The dose line wears its number question's page-independent colour (as in Compare roles).
    _pin_number_colours(series)
    for item in series:
        if not str(item.get("key", "")).startswith("q:"):
            dose_colours = {x["colour"] for x in series if str(x.get("key", "")).startswith("q:")}
            item["colour"] = next(c for c in (3, 5, 1, 2, 4, 6) if c not in dose_colours)
    if chart["dual_axis"] and len(series) == 2:
        # Each axis wears the colour its series actually got on the page.
        chart["dual_axis"]["left_colour"] = series[0]["colour"]
        chart["dual_axis"]["right_colour"] = series[1]["colour"]
    return chart


def _dose_dual_axis(dose_min: float, dose_max: float, lower_is_better: bool, unit: str,
                    lang: str) -> dict[str, Any]:
    """Tick labels for the direction-only dose chart: plot value 0–100 ↔ real mg / well-being %."""
    ticks = []
    for value in (0, 25, 50, 75, 100):
        if dose_max == dose_min:
            mg = dose_min if value == 50 else None
        else:
            share = (100 - value if lower_is_better else value) / 100
            mg = dose_min + share * (dose_max - dose_min)
        ticks.append({"value": value, "left": "" if mg is None else f"{_fmt_num(mg, lang)} {unit}",
                      "right": f"{value}%"})
    return {"ticks": ticks, "left_colour": 1, "right_colour": 3}


def chart_has_data(chart: Mapping[str, Any]) -> bool:
    kind = chart.get("kind")
    if kind == "snapshot":
        return bool(chart.get("series"))
    if kind in ("lines", "bars", "stacked"):
        return any(series.get("points") for series in chart.get("series", ()))
    if kind == "spread":
        return bool(chart.get("spread"))
    if kind == "heatmap":
        return any(cell.get("value") is not None for cell in chart.get("cells", ()))
    if kind == "weekday":
        return bool(chart.get("bars"))
    if kind == "ranking":
        return bool(chart.get("rows"))
    if kind == "before_after":
        return any(row.get("a") is not None or row.get("b") is not None for row in chart.get("rows", ()))
    if kind == "gap":
        return any(any(value is not None for value in row.get("values", {}).values())
                   for row in chart.get("rows", ()))
    return False


def annotate_chart_series(chart: dict[str, Any], t=None) -> None:
    """Attach stable classes and grouped legend rows used by CSS-only toggles."""
    kind = chart.get("kind")
    if kind == "heatmap":
        series = [{"key": row["key"], "name": row["name"],
                   "colour": _series_colour(row["key"], index)}
                  for index, row in enumerate(chart.get("rows", ()), 1)]
    elif kind == "ranking":
        series = [{"key": row["key"], "name": row["name"],
                   "colour": _series_colour(row["key"], index)}
                  for index, row in enumerate(chart.get("rows", ()), 1)]
    elif kind == "before_after":
        series = [{"key": row["key"], "name": row["name"],
                   "colour": _series_colour(row["key"], index)}
                  for index, row in enumerate(chart.get("rows", ()), 1)]
    elif kind == "gap":
        candidates = [
            {"key": STUDENT, "name": t("r8d.role.student") if t else "Student",
             "colour": _series_colour(f"role:{STUDENT}", 1), "marker": "square"},
            {"key": TEACHER, "name": t("r8d.role.teacher") if t else "Teacher",
             "colour": _series_colour(f"role:{TEACHER}", 2), "marker": "circle"},
            {"key": PARENT, "name": t("r8d.role.parent") if t else "Parent",
             "colour": _series_colour(f"role:{PARENT}", 3), "marker": "triangle"},
        ]
        series = [item for item in candidates if any(
            row.get("values", {}).get(item["key"]) is not None for row in chart.get("rows", ()))]
    else:
        series = list(chart.get("series") or [])
    _assign_local_colours(series)
    by_key = {}
    groups: list[dict[str, Any]] = []
    for index, item in enumerate(series, 1):
        item["css_index"] = index
        item["css_class"] = f"s{index}"
        by_key[item.get("key")] = item
        name = str(item.get("name") or "")
        if "|" in str(item.get("key") or "") and " · " in name:
            group_name, option = name.rsplit(" · ", 1)
        else:
            group_name, option = name, ""
        group = next((row for row in groups if row["name"] == group_name), None)
        if group is None:
            group = {"name": group_name, "series": []}
            groups.append(group)
        item["chip_label"] = option or name
        group["series"].append(item)
    chart["series"] = series
    grouped = any(len(group["series"]) > 1 or
                  (group["series"] and group["series"][0]["chip_label"] != group["name"])
                  for group in groups)
    if len(series) <= 4:
        for item in series:
            item["chip_label"] = item["name"]
        grouped = False
    if not grouped:
        groups = [{"name": "", "series": series}]
    # Pack the actual legend blocks into estimated 900 px rendered lines.
    # Groups share lines and a very wide group can continue on the next line;
    # this mirrors wrapping chips rather than counting logical groups.
    lines: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    used = 0
    for group in groups:
        remaining = list(group["series"])
        header_width = len(group["name"]) * 7 + 32 if group["name"] else 8
        total_width = header_width + sum(
            47 + len(str(item["chip_label"])) * 7 for item in remaining)
        if current and total_width <= 900 and used + total_width > 900:
            lines.append(current)
            current, used = [], 0
        while remaining:
            fragment: list[dict[str, Any]] = []
            fragment_width = header_width
            while remaining:
                chip_width = 47 + len(str(remaining[0]["chip_label"])) * 7
                if fragment and used + fragment_width + chip_width > 900:
                    break
                if not fragment and current and used + fragment_width + chip_width > 900:
                    lines.append(current)
                    current, used = [], 0
                fragment.append(remaining.pop(0))
                fragment_width += chip_width
            current.append({"name": group["name"], "series": fragment})
            used += fragment_width
            if remaining:
                lines.append(current)
                current, used = [], 0
    if current:
        lines.append(current)
    preview_lines = lines[:2]
    more_lines = lines[2:]
    preview_groups = [group for line in preview_lines for group in line]
    more_groups = [group for line in more_lines for group in line]
    chart["legend_groups"] = groups
    chart["legend_preview_groups"] = preview_groups
    chart["legend_more_groups"] = more_groups
    chart["legend_collapsed"] = bool(more_groups)
    chart["legend_preview_lines"] = preview_lines
    chart["legend_more_lines"] = more_lines
    chart["legend_hidden_count"] = sum(len(group["series"]) for group in more_groups)
    chart["legend_flat"] = not grouped
    if kind == "heatmap":
        for row in chart.get("rows", ()):
            row["css_class"] = by_key[row["key"]]["css_class"]
        for cell in chart.get("cells", ()):
            cell["css_class"] = by_key[cell["row"]]["css_class"]
    elif kind == "weekday":
        by_name = {item["name"]: item for item in series}
        for bar in chart.get("bars", ()):
            bar["css_class"] = by_name[bar["series"]]["css_class"]
    elif kind in ("ranking", "before_after"):
        for row in chart.get("rows", ()):
            row["css_class"] = by_key[row["key"]]["css_class"]
            row["colour"] = by_key[row["key"]]["colour"]


def _snapshot_chart(rows: Sequence[AnswerRecord], q: DynamicsQuery,
                    title: str, kind: str, lang: str, t=None) -> dict:
    """Compact, axis-free summary for indicators found only in ONCE stages."""
    buckets: dict[str, list[float]] = defaultdict(list)
    labels: dict[str, str] = {}
    dates: dict[str, set[date]] = defaultdict(set)
    option_kind = kind in ("choice", "checks", "moment", "subject")
    options = sorted({str(option) for row in rows for option in
                      (set(row.option_labels) or
                       {str(x) for x in (row.value if isinstance(row.value, list) else [row.value])
                        if x not in (None, "")})}) if option_kind else []
    for row in rows:
        key, label = _series_key(row, q.compare, t)
        value = _numeric(row)
        if value is not None:
            labels[key] = label
            buckets[key].append(value)
            dates[key].add(row.day)
            continue
        if not option_kind:
            continue
        picked = {str(x) for x in (row.value if isinstance(row.value, list) else [row.value])}
        for option in options:
            option_key = f"{key}|{option}"
            option_label = next((candidate.option_labels.get(option) for candidate in rows
                                 if candidate.option_labels.get(option)), option)
            labels[option_key] = (option_label if q.compare == "role" and
                                  len({candidate.role for candidate in rows}) == 1
                                  else f"{label} · {option_label}")
            buckets[option_key].append(100.0 if option in picked else 0.0)
            dates[option_key].add(row.day)
    series = []
    for index, key in enumerate(sorted(labels, key=lambda value: labels[value].lower()), 1):
        value = _metric(buckets[key], q.measure)
        if value is None or option_kind and value <= 0:
            continue
        ordered_dates = sorted(dates[key])
        date_label = (datefmt.range_(ordered_dates[0], ordered_dates[-1], t) if t else
                      ordered_dates[0].strftime("%d.%m.%Y") if len(ordered_dates) == 1 else
                      f"{ordered_dates[0].strftime('%d.%m.%Y')}–"
                      f"{ordered_dates[-1].strftime('%d.%m.%Y')}")
        series.append({"key": key, "name": labels[key], "value": value,
                       "label": (_fmt_change(value, lang) if kind == "change" else
                                 _fmt_fixed(value, rows[0].decimals, lang) if kind == "number" and rows else
                                 _fmt_num(value, lang)),
                       "date": date_label,
                       "colour": _series_colour(key, index),
                       "marker": "triangle" if key == f"role:{PARENT}" else
                                 "square" if key == f"role:{STUDENT}" else "circle"})
    full_min = float((rows[0].number_min if rows[0].number_min is not None else 0)
                     if kind == "number" and rows else
                     rows[0].scale_min if kind in ("scale", "change") and rows else 0)
    full_max = float((rows[0].number_max if rows[0].number_max is not None else
                      max((item["value"] for item in series), default=1))
                     if kind == "number" and rows else
                     rows[0].scale_max if kind in ("scale", "change") and rows else 100)
    _assign_local_colours(series)
    return {"kind": "snapshot", "question_kind": kind, "title": title,
            "series": series, "data": [], "y_min": full_min, "y_max": full_max,
            "full_min": full_min, "full_max": full_max,
            "percent": kind not in ("scale", "change", "number"), "empty": not series,
            "unit_key": rows[0].unit_key if kind == "number" and rows else None,
            "unit_label": rows[0].unit_label if kind == "number" and rows else ""}


def _time_chart(rows: Sequence[AnswerRecord], slots: Sequence[Slot], q: DynamicsQuery,
                title: str, kind: str, lang: str, t=None, *, mark_summaries: bool = False) -> dict:
    """``mark_summaries``: week summaries are always their own hollow series (cards with the weekly
    switch); otherwise only when the chart also has day questionnaires of a weekly questionnaire."""
    buckets: dict[tuple[str, int], list[float]] = defaultdict(list)
    labels: dict[str, str] = {}
    precisions: dict[str, int] = {}
    dist: dict[tuple[str, int], Counter] = defaultdict(Counter)
    # The answers behind each average; ``buckets`` keeps the counts and the lowest–highest answer.
    pairs: dict[tuple[str, int], list[tuple[AnswerRecord, float]]] = defaultdict(list)
    # Days and week summaries on one chart are separate series, never one average.
    scopes = {r.weekly_scope for r in rows}
    split = W.SCOPE_WEEK in scopes and (mark_summaries or W.SCOPE_DAY in scopes)
    for r in rows:
        idx = _slot_index(slots, r.day)
        if idx is None:
            continue
        key, label = _series_key(r, q.compare, t)
        if split and r.weekly_scope == W.SCOPE_WEEK:
            key += WEEK_SERIES
            label = t("wk.trends.series", name=label) if t else f"{label} · week summaries"
        value = _numeric(r)
        if value is not None:
            labels[key] = label
            precisions[key] = r.decimals
            buckets[(key, idx)].append(value)
            pairs[(key, idx)].append((r, value))
            dist[(key, idx)][r.value] += 1
        elif kind in ("choice", "checks", "moment", "subject"):
            picked = r.value if isinstance(r.value, list) else [r.value]
            options = set(r.option_labels) or {
                str(x) for rr in rows
                for x in (rr.value if isinstance(rr.value, list) else [rr.value])
            }
            for option in options:
                opt_key = f"{key}|{option}"
                option_label = r.option_labels.get(str(option), str(option))
                labels[opt_key] = option_label if q.compare == "role" and len({x.role for x in rows}) == 1 \
                    and not split else f"{label} · {option_label}"
                share = 100.0 if str(option) in {str(x) for x in picked} else 0.0
                buckets[(opt_key, idx)].append(share)
                pairs[(opt_key, idx)].append((r, share))
    series = []
    for n, key in enumerate(sorted(labels, key=lambda x: _series_order(x, labels[x])), 1):
        values = [_metric(averaging_units(pairs.get((key, idx), ())), q.measure) for idx in range(len(slots))]
        points = [{"slot": idx, "value": value,
                   "label": (_fmt_change(value, lang) if kind == "change" else
                             _fmt_fixed(value, precisions.get(key, 0), lang) if kind == "number" else
                             _fmt_num(value, lang)),
                   "n": len(buckets.get((key, idx), ())), "date": slots[idx].label,
                   # Round 10 spread: lowest–highest single answer in the period.
                   "lo": (min(buckets[(key, idx)]) if kind in ("scale", "change", "number")
                          and buckets.get((key, idx)) else None),
                   "hi": (max(buckets[(key, idx)]) if kind in ("scale", "change", "number")
                          and buckets.get((key, idx)) else None)}
                  for idx, value in enumerate(values) if value is not None]
        role_dotted = key == f"role:{PARENT}"
        item = {"key": key, "name": labels[key], "colour": _series_colour(key, n),
                "hollow": WEEK_SERIES in key,
                "points": points, "segments": _segments(points, slots, role_dotted),
                "last": points[-1] if points else None, "bar_index": n - 1,
                "marker": "triangle" if key == f"role:{PARENT}" else
                          "square" if key == f"role:{STUDENT}" else "circle"}
        if q.measure == "spread":
            item["distribution"] = [{"slot": i, "counts": dict(dist.get((key, i), {}))}
                                    for i in range(len(slots)) if dist.get((key, i))]
        if q.trend:
            trend = _moving_average(values)
            item["trend"] = [{"slot": i, "value": value, "label": _fmt_num(value, lang)}
                              for i, value in enumerate(trend) if value is not None]
        if q.band:
            item["band"] = [{"slot": i, "min": min(v), "max": max(v)}
                            for i in range(len(slots)) if (v := buckets.get((key, i)))]
        if not (kind in ("choice", "checks", "moment", "subject") and
                not any(point["value"] > 0 for point in points)):
            series.append(item)
    no_answers = [i for i, slot in enumerate(slots) if slot.expected and
                  not any((key, i) in buckets for key in labels)]
    chart_type = (q.chart_scale if kind in ("scale", "change", "number") else q.chart_yesno if kind == "yesno"
                  else q.chart_choice)
    stack_groups: list[str] = []
    if q.measure == "spread" and kind == "scale":
        y_min, y_max = 0.0, 100.0
    elif chart_type == "stacked":
        stack_groups = sorted({item["key"].split("|", 1)[0] for item in series})
        cumulative: dict[tuple[str, int], float] = defaultdict(float)
        for item in series:
            group = item["key"].split("|", 1)[0]
            item["stack_group"] = stack_groups.index(group)
            for point in item["points"]:
                point["stack_bottom"] = cumulative[(group, point["slot"])]
                cumulative[(group, point["slot"])] += point["value"]
    data_rows = []
    for i, slot in enumerate(slots):
        data_rows.append({"period": slot.label, "values": [
            {"series": s["name"], "value": next((p["label"] for p in s["points"] if p["slot"] == i), "—"),
             "answers": next((p["n"] for p in s["points"] if p["slot"] == i), 0)} for s in series]})
    all_values = [p["value"] for s in series for p in s["points"]]
    if kind == "number" and rows:
        configured_min = min((row.number_min for row in rows if row.number_min is not None), default=None)
        configured_max = max((row.number_max for row in rows if row.number_max is not None), default=None)
        observed_min = min(all_values, default=0.0)
        observed_max = max(all_values, default=1.0)
        padding = max(.1, (observed_max - observed_min) * .12)
        full_min = float(configured_min if configured_min is not None else observed_min - padding)
        full_max = float(configured_max if configured_max is not None else observed_max + padding)
        if full_max <= full_min:
            full_max = full_min + 1.0
    else:
        full_min = float(rows[0].scale_min if kind in ("scale", "change") and rows else 0)
        full_max = float(rows[0].scale_max if kind in ("scale", "change") and rows else 100)
    if chart_type == "stacked":
        y_min, y_max = 0.0, 100.0
    elif q.y_axis == "fitted" and all_values:
        padding = max(.1, (max(all_values) - min(all_values)) * .12)
        y_min = max(full_min, min(all_values) - padding)
        y_max = min(full_max, max(all_values) + padding)
        if y_max - y_min < .5:
            y_min, y_max = max(full_min, y_min - .25), min(full_max, y_max + .25)
    else:
        y_min, y_max = full_min, full_max
    if q.measure == "spread" and kind == "scale":
        y_min, y_max = 0.0, 100.0
    y_ticks = _nice_ticks(y_min, y_max) if kind == "number" else []
    if y_ticks:
        y_min, y_max = float(y_ticks[0]), float(y_ticks[-1])
    _assign_local_colours(series)
    _label_offsets(series, y_min, y_max)
    spread = []
    if q.measure == "spread" and kind == "scale":
        for idx, slot in enumerate(slots):
            counts = Counter(r.value for r in rows if _slot_index(slots, r.day) == idx
                             and isinstance(r.value, int) and not isinstance(r.value, bool))
            total = sum(counts.values())
            if total:
                cumulative = 0.0
                values = []
                for value in range(int(full_min), int(full_max) + 1):
                    percent = 100 * counts[value] / total
                    values.append({"value": value, "percent": round(percent, 2),
                                   "bottom": round(cumulative, 2),
                                   "label": f"{round(percent)} %"})
                    cumulative += percent
                spread.append({"slot": idx, "date": slot.label, "n": total,
                               "values": values})
    if q.measure == "spread" and kind == "scale":
        data_rows = [{"period": column["date"], "values": [
            {"series": str(part["value"]), "value": part["label"], "answers": column["n"]}
            for part in column["values"]]} for column in spread]
    return {"kind": "spread" if q.measure == "spread" else chart_type, "question_kind": kind,
            "spread_on": q.spread and kind in ("scale", "change", "number") and q.measure != "spread",
            "spread_toggle": kind in ("scale", "change", "number") and q.measure != "spread",
            "title": title, "series": series, "slots": slots, "no_answers": no_answers,
            "small": bool(q.small or len(series) > 5 or (q.measure == "spread" and len(series) > 1)),
            "auto_small": len(series) > 5, "data": data_rows,
            "completion_over_time": q.completion, "show_answers": q.answers_count,
            "y_min": y_min, "y_max": y_max, "full_min": full_min, "full_max": full_max,
            "percent": kind not in ("scale", "change", "number"), "series_count": len(series), "spread": spread,
            "unit_key": rows[0].unit_key if kind == "number" and rows else None,
            "unit_label": rows[0].unit_label if kind == "number" and rows else "",
            "y_ticks": y_ticks,
            "spread_legend": list(range(int(full_min), int(full_max) + 1)),
            "stack_group_count": len(stack_groups)}


def _heatmap_chart(rows: Sequence[AnswerRecord], slots: Sequence[Slot], q: DynamicsQuery,
                   title: str, lang: str, t=None) -> dict:
    buckets: dict[tuple[str, int], list[float]] = defaultdict(list)
    labels = {}
    for r in rows:
        idx, value = _slot_index(slots, r.day), _numeric(r)
        if idx is None or value is None:
            continue
        key, label = _series_key(r, q.compare, t)
        labels[key] = label
        buckets[(key, idx)].append(value)
    cells = []
    for key in sorted(labels, key=lambda x: labels[x].lower()):
        for idx, slot in enumerate(slots):
            value = _metric(buckets.get((key, idx), ()), q.measure)
            cells.append({"row": key, "slot": idx, "value": value, "label": _fmt_num(value, lang),
                          "state": "optional" if slot.optional else "value" if value is not None
                          else "missed" if slot.expected else "today" if slot.today else "none",
                          "blue": None if value is None else max(1, min(5, round(value))),
                          "weekday": t(f"weekday.{slot.start.weekday()}") if t else str(slot.start.weekday())})
    percent = bool(rows and rows[0].kind == "yesno")
    return {"kind": "heatmap", "title": title,
            "rows": [{"key": k, "name": labels[k]} for k in sorted(labels, key=lambda x: labels[x].lower())],
            "slots": slots, "cells": cells, "blue_scale": not percent, "data": cells,
            "question_kind": rows[0].kind if rows else "scale", "percent": percent}


def _weekday_chart(rows: Sequence[AnswerRecord], q: DynamicsQuery, title: str, lang: str, t=None) -> dict:
    buckets: dict[tuple[str, int], list[float]] = defaultdict(list)
    labels = {}
    option_kind = bool(rows and rows[0].kind in ("choice", "checks", "moment", "subject"))
    all_options = sorted({str(option) for row in rows for option in
                          (set(row.option_labels) or
                           {str(x) for x in (row.value if isinstance(row.value, list) else [row.value])
                            if x not in (None, "")})})
    for r in rows:
        value = _numeric(r)
        key, label = _series_key(r, q.compare, t)
        if value is not None:
            labels[key] = label
            buckets[(key, r.weekday)].append(value)
        elif option_kind:
            picked = {str(x) for x in (r.value if isinstance(r.value, list) else [r.value])}
            for option in all_options:
                option_key = f"{key}|{option}"
                option_label = next((row.option_labels.get(option) for row in rows
                                     if row.option_labels.get(option)), option)
                labels[option_key] = (option_label if q.compare == "role" and
                                      len({row.role for row in rows}) == 1 else f"{label} · {option_label}")
                buckets[(option_key, r.weekday)].append(100.0 if option in picked else 0.0)
    ordered_keys = sorted(labels, key=lambda x: labels[x].lower())
    if option_kind:
        ordered_keys = [key for key in ordered_keys if any(
            (_metric(buckets.get((key, day), ()), q.measure) or 0) > 0 for day in range(5))]
    identities = list(dict.fromkeys(_colour_identity(key) for key in ordered_keys))
    local_colours = {identity: index % len(SERIES_PALETTE) + 1
                     for index, identity in enumerate(identities)}
    colours = {key: local_colours[_colour_identity(key)] for key in ordered_keys}
    bars = [{"key": key, "series": labels[key], "weekday": day,
             "weekday_label": t(f"weekday.{day}") if t else str(day),
             "colour": colours[key],
             "value": _metric(buckets[(key, day)], q.measure),
             "label": _fmt_num(_metric(buckets[(key, day)], q.measure), lang),
             "n": len(buckets[(key, day)])}
            for key in ordered_keys for day in range(5)
            if buckets.get((key, day))]
    series_names = [labels[k] for k in ordered_keys]
    series_gap = min(2.0, 40.0 / max(len(ordered_keys) - 1, 1))
    bar_width = min(24.0, (140 - series_gap * max(len(ordered_keys) - 1, 0)) /
                    max(len(ordered_keys), 1))
    group_width = len(ordered_keys) * bar_width + max(len(ordered_keys) - 1, 0) * series_gap
    for bar in bars:
        series_index = ordered_keys.index(bar["key"])
        bar["width"] = round(bar_width, 2)
        bar["x"] = round(70 + bar["weekday"] * 180 + (140 - group_width) / 2
                         + series_index * (bar_width + series_gap), 2)
        bar["label_x"] = round(bar["x"] + bar_width / 2, 2)
        bar["show_label"] = bool(bar["value"] and len(ordered_keys) <= 4)
    percent = bool(rows and (rows[0].kind == "yesno" or option_kind))
    data_rows = []
    for day in range(5):
        values = []
        for key in ordered_keys:
            bar = next((item for item in bars
                        if item["series"] == labels[key] and item["weekday"] == day), None)
            values.append({"series": labels[key],
                           "value": ((bar["label"] + (" %" if percent else "")) if bar else
                                     (t("r7e.not_their_day") if t else "not their day")),
                           "answers": bar["n"] if bar else 0})
        data_rows.append({"period": t(f"weekday.{day}") if t else str(day), "values": values})
    legend = [{"key": key, "name": labels[key], "colour": colours[key],
               "marker": "triangle" if key == f"role:{PARENT}" else
                         "square" if key == f"role:{STUDENT}" else "circle"}
              for index, key in enumerate(ordered_keys, 1)]
    return {"kind": "weekday", "title": title, "bars": bars, "data": data_rows,
            "series": legend,
            "series_names": series_names, "series_count": len(series_names),
            "compare": q.compare,
            "question_kind": rows[0].kind if rows else "scale", "percent": percent,
            "show_answers": q.answers_count,
            "y_min": 0.0 if percent else float(rows[0].scale_min if rows else 1),
            "y_max": 100.0 if percent else float(rows[0].scale_max if rows else 5)}


def _ranking_chart(rows: Sequence[AnswerRecord], previous: Sequence[AnswerRecord], q: DynamicsQuery,
                   title: str, lang: str, t=None) -> dict:
    current, old, labels = defaultdict(list), defaultdict(list), {}
    for collection, target in ((rows, current), (previous, old)):
        for r in collection:
            value = _numeric(r)
            if value is None:
                continue
            key, label = _series_key(r, q.compare, t)
            labels[key] = label
            target[key].append(value)
    ranked = []
    for key, vals in current.items():
        value, before = _metric(vals, q.measure), _metric(old.get(key, ()), q.measure)
        change = None if before is None else value - before
        percent = bool(rows and rows[0].kind == "yesno")
        ranked.append({"key": key, "name": labels[key], "value": value,
                       "label": _fmt_num(value, lang) + (" %" if percent else ""),
                       "change": change, "change_label": "—" if change is None else _fmt_num(change, lang),
                       "n": len(vals), "low_n": len(vals) < 3})
    ranked.sort(key=lambda x: (-x["value"], x["name"].lower()))
    return {"kind": "ranking", "title": title, "rows": ranked, "data": ranked,
            "comparison": "previous school weeks", "percent": bool(rows and rows[0].kind == "yesno"),
            "question_kind": rows[0].kind if rows else "scale",
            "y_min": 0 if rows and rows[0].kind == "yesno" else rows[0].scale_min if rows else 1,
            "y_max": 100 if rows and rows[0].kind == "yesno" else rows[0].scale_max if rows else 5}


def before_after_options(db: Session, project: Campaign, lang: str, t) -> list[dict]:
    out = [{"value": f"q:{stage.id}", "label": C.stage_title(stage, lang), "kind": "questionnaire"}
           for stage in C.ordered_stages(project)]
    cal = calendar_for(db, project)
    for holiday in cal.vacations:
        name = holiday.name.get(lang) or holiday.name.get("fr") or t("r7e.holidays")
        out.extend([
            {"value": f"before:{holiday.id}", "label": t("r7e.before_named", name=name), "kind": "holiday"},
            {"value": f"after:{holiday.id}", "label": t("r7e.after_named", name=name), "kind": "holiday"},
        ])
    out.append({"value": "custom", "label": t("r7e.custom_range"), "kind": "custom"})
    return out


def _ab_ranges(db: Session, project: Campaign, q: DynamicsQuery, today: date, lang: str, t
               ) -> tuple[tuple[date, date], tuple[date, date], str, str]:
    stages = C.ordered_stages(project)
    cal = calendar_for(db, project)

    def picked_range(raw: str, fallback: int, custom_from: date | None, custom_to: date | None):
        sid = int(raw.removeprefix("q:")) if raw.startswith("q:") and raw[2:].isdigit() else None
        picked = next((s for s in stages if s.id == sid), None) or (stages[fallback] if stages else None)
        if raw.startswith("before:") or raw.startswith("after:"):
            hid = raw.split(":", 1)[1]
            holiday = next((x for x in cal.vacations if str(x.id) == hid), None)
            if holiday is not None:
                name = holiday.name.get(lang) or holiday.name.get("fr") or t("r7e.holidays")
                if raw.startswith("before:"):
                    end = holiday.start - timedelta(days=1)
                    return end - timedelta(days=27), end, t("r7e.before_named", name=name)
                start = holiday.end + timedelta(days=1)
                return start, min(today, start + timedelta(days=27)), t("r7e.after_named", name=name)
        if raw == "custom" and custom_from and custom_to:
            start, end = sorted((custom_from, custom_to))
            return start, end, t("r7e.custom_range")
        if picked:
            dates = C.stage_dates(picked)
            return dates.start, dates.end or dates.start, C.stage_title(picked, lang)
        fallback = project.start_date or today
        return fallback, fallback, "—"
    a = picked_range(q.a, -2 if len(stages) > 1 else -1, q.a_from, q.a_to)
    b = picked_range(q.b, -1, q.b_from, q.b_to)
    return (a[0], a[1]), (b[0], b[1]), a[2], b[2]


def _before_after_chart(project: Campaign, records: Sequence[AnswerRecord], indicator: str,
                        q: DynamicsQuery, title: str, lang: str, t=None, *,
                        db: Session | None = None, today: date | None = None) -> dict:
    db = db or object_session(project)
    if db is None:
        raise ValueError("detached_project")
    today = today or _project_end(project, project.start_date or date.today())
    ar, br, al, bl = _ab_ranges(db, project, q, today, lang, t)
    a, b, labels = defaultdict(list), defaultdict(list), {}
    for r in records:
        if r.indicator_key != indicator:
            continue
        value = _numeric(r)
        if value is None:
            continue
        key, label = _series_key(r, q.compare, t)
        labels[key] = label
        if ar[0] <= r.day <= ar[1]:
            a[key].append(value)
        if br[0] <= r.day <= br[1]:
            b[key].append(value)
    rows = []
    for key in sorted(set(a) | set(b), key=lambda x: labels[x].lower()):
        av, bv = _metric(a.get(key, ()), q.measure), _metric(b.get(key, ()), q.measure)
        diff = None if av is None or bv is None else bv - av
        rows.append({"key": key, "name": labels[key], "a": av, "b": bv,
                     "a_label": _fmt_num(av, lang), "b_label": _fmt_num(bv, lang),
                     "difference": diff, "difference_label": _fmt_num(diff, lang),
                     "highlight": diff is not None and abs(diff) >= .5})
    values = [v for row in rows for v in (row["a"], row["b"]) if v is not None]
    return {"kind": "before_after", "title": title, "rows": rows, "a_label": al,
            "b_label": bl, "a_range": ar, "b_range": br, "threshold": .5, "data": rows,
            "question_kind": next((r.kind for r in records if r.indicator_key == indicator), "scale"),
            "y_min": min((r.scale_min for r in records if r.indicator_key == indicator), default=1),
            "y_max": max((r.scale_max for r in records if r.indicator_key == indicator), default=5),
            "values": values}


def _gap_chart(rows: Sequence[AnswerRecord], t=None) -> dict:
    indicators: dict[str, list[AnswerRecord]] = defaultdict(list)
    for record in rows:
        indicators[record.indicator_key].append(record)
    data = []
    for records in indicators.values():
        by_role = defaultdict(list)
        for record in records:
            value = _numeric(record)
            if value is not None:
                by_role[record.role].append(value)
        values = {role: _metric(by_role.get(role, ()), "average")
                  for role in (STUDENT, TEACHER, PARENT)}
        present = [value for value in values.values() if value is not None]
        gap = max(present) - min(present) if len(present) > 1 else 0
        data.append({"name": records[0].title, "values": values, "gap": gap,
                     "highlight": gap >= .6,
                     "n": {role: len(by_role.get(role, ())) for role in (STUDENT, TEACHER, PARENT)}})
    data.sort(key=lambda row: row["name"].lower())
    values = [value for row in data for value in row["values"].values() if value is not None]
    low = max(1, (min(values) - .5) if values else 1)
    high = min(5, (max(values) + .5) if values else 5)
    chart_title = t("r7d.perception_gap") if callable(t) else (t or "Perception gap")
    return {"kind": "gap", "title": chart_title, "question_kind": "scale",
            "rows": data, "threshold": .6, "data": data, "y_min": low, "y_max": high}


# ---------------------------------------------------------------- export

def csv_rows(vm: Mapping[str, Any]) -> list[list[str]]:
    """Flatten exactly the numbers shown by the current view."""
    header = ["chart", "view", "series", "period", "weekday", "value", "answers",
              "A", "B", "difference", "student", "teachers", "parents", "gap", "change",
              "unit", "direction_rule"]
    out = [header]

    def add(*values):
        row = [str(value) if value is not None else "" for value in values]
        out.append(row + [""] * (len(header) - len(row)))

    for chart in vm.get("charts", []):
        kind = chart.get("kind", "")
        if chart.get("r10") and chart.get("type") == "before_after":
            # Round 10 "Compare two periods": one line per role and "All roles".
            for row in list(chart.get("rows", [])) + [chart.get("all") or {}]:
                if row:
                    add(chart.get("kicker", ""), "compare_two_periods", row.get("name", ""),
                        "", "", "", f"{row.get('an', 0)} / {row.get('bn', 0)}",
                        row.get("a_label", ""), row.get("b_label", ""), row.get("change_label", ""),
                        "", "", "", "", row.get("verdict", ""))
            continue
        if chart.get("r10") and chart.get("type") == "legacy":
            chart = chart["legacy"]
            kind = chart.get("kind", "")
        if kind == "spread":
            for column in chart.get("spread", []):
                for part in column["values"]:
                    add(chart["title"], kind, part["value"], column["date"], "",
                        part["label"], column["n"], "", "", "", "", "", "", "", "")
        elif kind == "weekday":
            for row in chart.get("data", []):
                for value in row.get("values", []):
                    add(chart["title"], kind, value.get("series", ""), row.get("period", ""),
                        row.get("period", ""), value.get("value", ""), value.get("answers", ""),
                        "", "", "", "", "", "", "", "")
        elif chart.get("series"):
            for series in chart["series"]:
                for point in series.get("points", []):
                    add(chart["title"], kind, series["name"], point.get("date", ""), "",
                        point["label"], point.get("n", ""), "", "", "", "", "", "", "", "",
                        series.get("unit", ""), chart.get("direction_rule", ""))
        elif kind == "heatmap":
            labels = {x["key"]: x["name"] for x in chart["rows"]}
            slots = chart["slots"]
            for cell in chart["cells"]:
                if cell["value"] is not None:
                    slot = slots[cell["slot"]]
                    add(chart["title"], kind, labels[cell["row"]], slot.label,
                        cell.get("weekday", ""), cell["label"], "", "", "", "", "", "", "", "", "")
        elif kind == "before_after":
            for row in chart.get("rows", []):
                add(chart["title"], kind, row.get("name", ""), "", "", "", "",
                    row.get("a_label", ""), row.get("b_label", ""), row.get("difference_label", ""),
                    "", "", "", "", "")
        elif kind == "gap":
            for row in chart.get("rows", []):
                values = row.get("values", {})
                add(chart["title"], kind, row.get("name", ""), "", "", "", "", "", "", "",
                    _fmt_num(values.get(STUDENT)), _fmt_num(values.get(TEACHER)),
                    _fmt_num(values.get(PARENT)), _fmt_num(row.get("gap")), "")
        elif kind == "ranking":
            for row in chart.get("rows", []):
                add(chart["title"], kind, row.get("name", ""), chart.get("range_label", ""), "",
                    row.get("label", ""), row.get("n", ""), "", "", "", "", "", "", "",
                    row.get("change_label", ""))
        else:
            for row in chart.get("data", []):
                add(chart["title"], kind, row.get("name") or row.get("series") or "",
                    row.get("period", ""), row.get("weekday_label", ""),
                    row.get("label") or row.get("value") or "", row.get("n", ""),
                    "", "", "", "", "", "", "", row.get("change_label", ""))
    return out
