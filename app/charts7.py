"""Round-7 Dynamics query model, datasets, permissions and saved views.

The module is intentionally independent from FastAPI.  Routes pass a
``QueryParams``-like object and templates receive plain dictionaries.  All
filtering and chart arithmetic therefore remains testable without a browser or
JavaScript.
"""
from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from statistics import median
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlencode

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session, selectinload

from . import access, anonymity, campaigns as C, fill as F, lists, periods as P, qstore, schedules as S
from .db import (AccountPref, Campaign, Entry, ListItem, NoLesson, ProjectChartAccess,
                 ProjectMember, ProjectTeacherSubject, Question, SavedChartView,
                 ScheduleVersion, Stage, StageRespondent, User, utcnow)
from .offdays import calendar_for
from .questions import CHART_TYPES
from .roles import PARENT, STUDENT, TEACHER, norm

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
COMPARE = ("role", "subject", "teacher", "questionnaire", "moment", "weekday")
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
    "yesno": VIEW_AS[:-1],
    "choice": ("over_time", "weekday"),
    "checks": ("over_time", "weekday"),
    "moment": ("over_time", "weekday"),
    "subject": ("over_time", "weekday"),
}
DYNAMICS_SETTING_KEYS = frozenset({
    "view_as", "va", "compare", "period", "current_period", "step", "measure", "show",
    "subjects", "subj", "roles", "role", "questionnaires", "q", "authors", "au",
    "moments", "mo", "weekdays", "wd", "from", "to", "move", "ct", "chart_scale",
    "chart_yesno", "chart_choice", "band", "count", "answers_count", "small", "y",
    "y_axis", "opt", "include_optional", "trend", "compl", "completion", "a", "b",
    "a_from", "a_to", "b_from", "b_to",
})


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

    def chart_type_for(self, question_id: int) -> str | None:
        return next((value for qid, value in self.chart_types if qid == question_id), None)

    def params(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "view_as": self.view_as, "compare": self.compare, "period": self.period,
            "step": self.step, "measure": self.measure, "chart_scale": self.chart_scale,
            "chart_yesno": self.chart_yesno, "chart_choice": self.chart_choice,
            "y_axis": self.y_axis,
        }
        for key in ("subjects", "roles", "questionnaires", "authors", "moments", "weekdays"):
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
    clicked_period = _one(qp, "period")
    period = (_choice(clicked_period, PERIODS, "all") if clicked_period else
              "custom" if date_from and date_to else
              _choice(_one(qp, "current_period"), PERIODS, "all"))
    view_as = _choice(_one(qp, "view_as", "va"), VIEW_AS, "over_time")
    raw_a, raw_b = _one(qp, "a")[:80], _one(qp, "b")[:80]
    questions = ({q.id: q for q in project_questions(project)} if project is not None else {})
    chart_types = []
    keys = qp.keys() if hasattr(qp, "keys") else ()
    for key in keys:
        raw_key = str(key)
        if not (raw_key.startswith("type[") and raw_key.endswith("]") and raw_key[5:-1].isdigit()):
            continue
        question_id = int(raw_key[5:-1])
        question = questions.get(question_id)
        value = _one(qp, raw_key)
        if (question is not None and value in VALID_TYPES_BY_QUESTION.get(question.type, ())
                and question_id not in {qid for qid, _ in chart_types}):
            chart_types.append((question_id, value))
    if view_as == "before_after" and project is not None:
        ordered = C.ordered_stages(project)
        if not raw_a and ordered:
            raw_a = f"q:{ordered[-2 if len(ordered) > 1 else -1].id}"
        if not raw_b and ordered:
            raw_b = f"q:{ordered[-1].id}"
    return DynamicsQuery(
        view_as=view_as,
        compare=_choice(_one(qp, "compare"), COMPARE, "role"),
        subjects=subjects, roles=roles, questionnaires=questionnaires, authors=authors,
        moments=moments, weekdays=tuple(weekdays),
        period=period, date_from=date_from, date_to=date_to, move=move,
        step=_choice(_one(qp, "step"), STEPS, "auto"),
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
    )


def project_questions(project: Campaign | None) -> list[Question]:
    """Questions already attached to this session, without a query per stage."""
    if project is None:
        return []
    db = object_session(project)
    stage_ids = [stage.id for stage in project.stages]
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

def visible_views(db: Session, project_id: int, email: str) -> list[SavedChartView]:
    email = norm(email)
    return list(db.scalars(select(SavedChartView).where(
        SavedChartView.project_id == project_id,
        (SavedChartView.shared.is_(True) | (SavedChartView.owner_email == email)))
        .order_by(SavedChartView.is_default.desc(), SavedChartView.shared.desc(),
                  SavedChartView.name, SavedChartView.id)).all())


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
                or any(str(key).startswith("type[") for key in qp.keys()))
    if selected is None and raw_view is None and not explicit:
        selected = default
    source = qp if explicit else selected.params if selected is not None else qp
    query = parse_query(source, project)
    baseline = parse_query(selected.params, project) if selected is not None else None
    return query, selected, bool(baseline is not None and query != baseline)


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


def _label(item: ListItem | None, lang: str) -> str:
    return lists.label(item, lang) if item else ""


def _fmt_num(value: float | int | None, lang: str = "en") -> str:
    if value is None:
        return "—"
    s = str(Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
    if s.endswith(".0"):
        s = s[:-2]
    return s if lang == "en" else s.replace(".", ",")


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


def answer_subject(db: Session, entry: Entry, role: str, stage_questions: Sequence[Question],
                   project_id: int) -> tuple[int | None, bool]:
    """Return the PLAN-ordered subject and whether it came from a question/entry.

    Parent/student answers intentionally stop before the author's assigned
    subject fallback (decision 11.5).
    """
    if entry.stage and entry.stage.periodicity == S.CUSTOM and entry.subject_id:
        return entry.subject_id, True
    explicit = _explicit_list_answer(entry, stage_questions, "subject")
    if explicit is not None:
        return explicit, True
    if role != TEACHER:
        return None, False
    subjects = access.teacher_subjects(db, project_id, entry.user.email)
    return (subjects[0].id, False) if len(subjects) == 1 else (None, False)


def _author(db: Session, entry, role: str, subject_id: int | None, subject_label: str,
            *, viewer_is_admin: bool, t, lang: str = "fr",
            cache: anonymity.AnonCache | None = None) -> tuple[str, str]:
    """Compatibility adapter; canonical identity remains ``author_display``."""
    source = entry if isinstance(entry, Entry) else getattr(entry, "user", entry)
    display = anonymity.author_display(
        db, source, anonymity.ADMIN_VIEW if viewer_is_admin else anonymity.READER_VIEW,
        role=role, subject_id=subject_id, subject_label=subject_label,
        t=t, lang=lang, cache=cache)
    return display.key, display.label


def answer_records(db: Session, project: Campaign, query: DynamicsQuery, tz, lang: str, t,
                   *, viewer_email: str, viewer_role: str, viewer_is_admin: bool) -> list[AnswerRecord]:
    stages = list(project.stages)
    stage_ids = {s.id for s in stages}
    questions = list(db.scalars(select(Question).where(Question.stage_id.in_(stage_ids))).all()) if stage_ids else []
    q_by_stage: dict[int, list[Question]] = defaultdict(list)
    for question in questions:
        q_by_stage[question.stage_id].append(question)
    list_options = qstore.list_options(db)
    qdict = {q.id: qstore.to_dict(q, list_options) for q in questions}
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
        optional = cal.day_kind(day, school_days_only=stage.school_days_only) is not None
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
            out.append(AnswerRecord(
                entry.id, day, stage.id, C.stage_title(stage, lang), question.id,
                f"i:{question.indicator_id}" if question.indicator_id else f"q:{question.id}",
                data["label"][lang], question.type, entry.answers[question.key], role,
                norm(entry.user.email), author.key, author.label, author.anonymous,
                subject_id, subject_label, explicit, moment_id, moment_label, day.weekday(), optional,
                option_labels, int(data.get("min") or 1), int(data.get("max") or 5)))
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


def _filter_records(records: list[AnswerRecord], q: DynamicsQuery) -> list[AnswerRecord]:
    subjects, roles, stages = set(q.subjects), set(q.roles), set(q.questionnaires)
    authors, moments, weekdays = set(q.authors), set(q.moments), set(q.weekdays)
    return [r for r in records
            if (q.compare != "teacher" or r.role == TEACHER)
            if (not subjects or (r.subject_id or 0) in subjects)
            and (not roles or r.role in roles)
            and (not stages or r.stage_id in stages)
            and (not authors or r.author_key in authors)
            and (not moments or (r.moment_id or 0) in moments)
            and (not weekdays or r.weekday in weekdays)]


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
    return {
        "subjects": unique(lambda r: r.subject_id or 0, lambda r: r.subject_label),
        "roles": unique(lambda r: r.role, lambda r: t(f"r7d.{r.role}") if t else r.role.title()),
        "questionnaires": [{"value": s.id, "label": C.tr(s.name, lang) or str(s.position)}
                            for s in C.ordered_stages(project)],
        "authors": author_options,
        "moments": moments,
        "weekdays": [{"value": day, "label": t(f"weekday.{day}") if t else str(day)}
                     for day in range(5)],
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


def _project_end(project: Campaign, today: date) -> date:
    return C.campaign_end(project) or max(today, project.start_date)


def _questionnaire_window(project: Campaign, today: date, picked: tuple[int, ...]) -> tuple[date, date]:
    stages = [s for s in C.ordered_stages(project) if not picked or s.id in picked]
    current = next((s for s in stages if s.start_date and s.start_date <= today <= (s.end_date or today)), None)
    stage = current or (stages[-1] if stages else None)
    return ((stage.start_date, stage.end_date or today) if stage and stage.start_date
            else (project.start_date, _project_end(project, today)))


def resolve_window(project: Campaign, q: DynamicsQuery, today: date) -> Window:
    end_all = _project_end(project, today)
    if q.period == "this_week":
        start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=6)
    elif q.period == "4_weeks":
        end = today - timedelta(days=today.weekday()) + timedelta(days=6)
        start = end - timedelta(days=27)
    elif q.period == "questionnaire":
        start, end = _questionnaire_window(project, today, q.questionnaires)
    elif q.period == "custom" and q.date_from and q.date_to:
        start, end = sorted((q.date_from, q.date_to))
    else:
        start, end = project.start_date, end_all
    start, end = max(project.start_date, start), min(max(end_all, today), end)
    if start > end:
        start = end
    length = max(1, (end - start).days + 1)
    if q.move and q.period in ("this_week", "4_weeks", "custom"):
        shift = timedelta(days=length * q.move)
        start, end = start + shift, end + shift
    step = q.step
    if step == "auto":
        step = ("day" if q.period == "this_week" or
                (q.view_as == "heatmap" and q.period == "4_weeks")
                else "month" if length > 183 else "week")
    previous_end = start - timedelta(days=1)
    previous_start = previous_end - timedelta(days=length - 1)
    return Window(start, end, previous_start, previous_end, step,
                  f"{start.strftime('%d.%m.%Y')}–{end.strftime('%d.%m.%Y')}")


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


def _month_end(day: date) -> date:
    nxt = date(day.year + (day.month == 12), day.month % 12 + 1, 1)
    return nxt - timedelta(days=1)


def slots_for(db: Session, project: Campaign, window: Window, lang: str, t,
              today: date | None = None) -> list[Slot]:
    today = today or date.today()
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
            stages = [s for s in C.ordered_stages(project) if s.start_date and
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
                          future=start > today))
        d = nxt
    return slots


def _slot_index(slots: Sequence[Slot], day: date) -> int | None:
    return next((i for i, slot in enumerate(slots) if slot.start <= day <= slot.end), None)


def _series_key(r: AnswerRecord, compare: str, t=None) -> tuple[str, str]:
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
    role_key = "teachers" if r.role == TEACHER else r.role
    return f"role:{r.role}", t(f"r7d.{role_key}") if t else r.role.title()


def _metric(values: Sequence[float], measure: str) -> float | None:
    if not values:
        return None
    return float(median(values)) if measure == "median" else sum(values) / len(values)


def _numeric(record: AnswerRecord) -> float | None:
    if record.kind == "scale" and isinstance(record.value, int) and not isinstance(record.value, bool):
        return float(record.value)
    if record.kind == "yesno" and isinstance(record.value, bool):
        return 100.0 if record.value else 0.0
    return None


def _option_values(records: Sequence[AnswerRecord]) -> list[tuple[str, str, float]]:
    """Expand choice/check answers to 0/100 option observations."""
    options = sorted({str(v) for r in records for v in
                      (r.value if isinstance(r.value, list) else [r.value]) if v not in (None, "")})
    out = []
    for r in records:
        picked = {str(x) for x in (r.value if isinstance(r.value, list) else [r.value])}
        for option in options:
            out.append((option, option, 100.0 if option in picked else 0.0))
    return out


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
    """Offset or suppress colliding end labels at the same x position."""
    span = max(.1, y_max - y_min)
    by_slot: dict[int, list[dict]] = defaultdict(list)
    for item in series:
        if item.get("last"):
            by_slot[item["last"]["slot"]].append(item)
    for items in by_slot.values():
        placed: list[float] = []
        for item in sorted(items, key=lambda x: x["last"]["value"], reverse=True):
            point = item["last"]
            y = 220 - (point["value"] - y_min) * 180 / span - 7
            picked = next((y + offset for offset in (0, -18, 18, -36, 36, -54, 54)
                           if 44 <= y + offset <= 218
                           and all(abs(y + offset - old) >= 16 for old in placed)), None)
            point["show_label"] = picked is not None
            point["label_dy"] = round((picked - y) if picked is not None else 0, 2)
            if picked is not None:
                placed.append(picked)


def _segments(points: list[dict], slots: Sequence[Slot], dotted_series: bool = False) -> list[dict]:
    segments = []
    for left, right in zip(points, points[1:]):
        between = slots[left["slot"] + 1:right["slot"]]
        if any(slot.optional for slot in between):
            continue
        bridge = right["slot"] - left["slot"] > 1
        segments.append({"from": left, "to": right,
                         "style": "dotted" if bridge else ("series-dotted" if dotted_series else "solid"),
                         "grey": bool(bridge and dotted_series)})
    return segments


def _kpi(records: Sequence[AnswerRecord], previous: Sequence[AnswerRecord], completion: tuple[int, int],
         lang: str, all_period: bool, t) -> list[dict]:
    vals, old = [x for r in records if (x := _numeric(r)) is not None], \
        [x for r in previous if (x := _numeric(r)) is not None]
    now, before = _metric(vals, "average"), _metric(old, "average")
    change = None if now is None or before is None else now - before
    if change is not None:
        # sign and arrow follow the displayed (rounded) value: never "↓ -0"
        change = float(Decimal(str(change)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)) or 0.0
    done, due = completion
    return [
        {"label": t("r7d.kpi_average_all" if all_period else "r7d.kpi_average_now"), "value": _fmt_num(now, lang),
         "tone": "", "caption": ""},
        {"label": t("r7d.kpi_change"), "value": "—" if change is None else f"{'↑ +' if change > 0 else '↓ ' if change < 0 else ''}{_fmt_num(change, lang)}",
         "tone": "up" if change and change > 0 else "down" if change and change < 0 else "", "caption": ""},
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
    return f"i:{question.indicator_id}" if question.indicator_id else f"q:{question.id}"


def _questionnaire_bands(project: Campaign, slots: Sequence[Slot], window: Window,
                         lang: str, stage_ids: set[int] | None = None) -> list[dict]:
    """Questionnaire segments relevant to one chart, capped at two lanes."""
    out = []
    for stage in C.ordered_stages(project):
        if stage_ids is not None and stage.id not in stage_ids:
            continue
        dates = C.stage_dates(stage)
        if dates.start > window.end or (dates.end or window.end) < window.start:
            continue
        start = max(dates.start, window.start)
        once = stage.periodicity == P.ONCE
        end = start if once else min(dates.end or window.end, window.end)
        label = C.stage_title(stage, lang).removeprefix(f"{stage.position}. ")
        date_label = (f"{dates.start.strftime('%d.%m.%Y')}–"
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
        band["strip_y"] = 14 + lane * 23
    return out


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
    today = today or date.today()
    end = min(window.end, today)
    stages = [stage for stage in project.stages if stage.start_date
              and stage.start_date <= window.end
              and (not stage.end_date or stage.end_date >= window.start)]
    if not stages or end < window.start:
        return []
    stage_ids = {stage.id for stage in stages}
    members = {norm(row.email): row for row in db.scalars(select(ProjectMember).where(
        ProjectMember.project_id == project.id)).all()}
    respondent_rows = list(db.scalars(select(StageRespondent).where(
        StageRespondent.stage_id.in_(stage_ids))).all())
    respondents: dict[int, set[str]] = defaultdict(set)
    for row in respondent_rows:
        respondents[row.stage_id].add(norm(row.email))
    emails = {email for values in respondents.values() for email in values}
    users = {norm(row.email): row for row in db.scalars(select(User).where(
        func.lower(User.email).in_(emails))).all()} if emails else {}
    entries = list(db.scalars(select(Entry).where(Entry.stage_id.in_(stage_ids))).all())
    filled = {(entry.stage_id, entry.user_id, entry.period_key) for entry in entries}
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


def completion_for_window(db: Session, project: Campaign, window: Window, tz,
                          today: date | None = None, *, stage_ids: set[int] | None = None,
                          roles: set[str] | None = None,
                          subject_ids: set[int] | None = None) -> tuple[int, int]:
    return completion_total(completion_units(db, project, window, tz, today),
                            stage_ids=stage_ids, roles=roles, subject_ids=subject_ids)


def completion_for_records(records: Sequence[AnswerRecord], slots: Sequence[Slot],
                           fallback: tuple[int, int]) -> tuple[int, int]:
    """Completion for the chart's filtered population and indicator.

    Expected units are the people (teacher × subject) who answer this
    indicator in the current filtered dataset.  This keeps a subject/role
    view from displaying the unrelated project-wide completion figure.
    """
    expected_slots = {index for index, slot in enumerate(slots) if slot.expected and not slot.optional}
    units = {(record.indicator_key, record.email,
              record.subject_id if record.role == TEACHER else None) for record in records}
    if not expected_slots or not units:
        return fallback
    filled = {(record.indicator_key, record.email,
               record.subject_id if record.role == TEACHER else None, slot_index)
              for record in records
              if (slot_index := _slot_index(slots, record.day)) in expected_slots}
    return len(filled), len(expected_slots) * len(units)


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


def previous_school_window(db: Session, project: Campaign, window: Window) -> tuple[date, date]:
    """Envelope used for the previous-school-weeks label."""
    picked = previous_school_week_starts(db, project, window)
    return (min(picked), max(picked) + timedelta(days=6)) if picked else (
        window.previous_start, window.previous_end)


def build_charts(db: Session, project: Campaign, query: DynamicsQuery, records: list[AnswerRecord],
                 today: date, tz, lang: str, t, *, allow_gap: bool = True) -> dict[str, Any]:
    window = resolve_window(project, query, today)
    all_records = records
    current = [r for r in all_records if window.start <= r.day <= window.end]
    previous = _previous_records(all_records, window)
    slots = slots_for(db, project, window, lang, t, today)
    completion_snapshot = completion_units(db, project, window, tz, today)
    completion = completion_total(completion_snapshot)
    groups: dict[str, list[AnswerRecord]] = defaultdict(list)
    for record in current:
        groups[record.indicator_key].append(record)
    stage_by_id = {stage.id: stage for stage in project.stages}
    source_stage_ids: dict[str, set[int]] = defaultdict(set)
    for question in project_questions(project):
        if question.stage_id in stage_by_id:
            source_stage_ids[_indicator_key(question)].add(question.stage_id)
    charts = []
    for gi, (indicator, rows) in enumerate(groups.items(), 1):
        title, kind = rows[0].title, rows[0].kind
        question_id = rows[0].question_id
        valid_types = VALID_TYPES_BY_QUESTION.get(kind, ("over_time",))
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
        if snapshot:
            chart = _snapshot_chart(rows, query, title, kind, lang, t)
        elif chart_view == "gap":
            chart = _gap_chart(rows, t)
        elif chart_view == "heatmap":
            chart = _heatmap_chart(rows, slots, query, title, lang, t)
        elif chart_view == "weekday":
            chart = _weekday_chart(rows, query, title, lang, t)
        elif chart_view == "ranking":
            school_weeks = previous_school_week_starts(db, project, window)
            old_rows = [r for r in all_records if r.indicator_key == rows[0].indicator_key
                        and r.day - timedelta(days=r.day.weekday()) in school_weeks]
            chart = _ranking_chart(rows, old_rows, query, title, lang, t)
        elif chart_view == "before_after":
            chart = _before_after_chart(project, all_records, rows[0].indicator_key,
                                        query, title, lang, t, db=db, today=today)
        else:
            chart = _time_chart(rows, slots, query, title, kind, lang, t)
        chart["id"] = f"dyn-q{question_id}"
        chart["question_id"] = question_id
        chart["selected_type"] = chart_view
        chart["valid_types"] = () if snapshot else valid_types
        chart["type_links"] = [{"value": value, "label": t(f"dyn.view.{value}"),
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
        chart["previous_range_label"] = f"{window.previous_start.strftime('%d.%m.%Y')}–{window.previous_end.strftime('%d.%m.%Y')}"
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
            "roles": set(query.roles) or None,
            "subject_ids": set(query.subjects) or None,
        }
        chart_completion = completion_total(completion_snapshot, **completion_scope)
        current_caption = latest_slot.label if latest_slot else ""
        previous_caption = previous_slot.label if query.period == "all" and len(occupied) > 1 else ""
        if window.step == "week" and current_caption:
            current_caption = t("r7e.week_of", date=current_caption)
            if query.compare == "role":
                current_caption += " · " + t("r7e.all_roles")
            if previous_caption:
                previous_caption = t("r7e.vs_week_of", date=previous_caption)
        chart["kpi"] = _view_kpis(chart, latest, previous_indicator, chart_completion, window,
                                  lang, False, t, rows,
                                  current_caption, previous_caption)
        sources = _questionnaire_bands(project, slots, window, lang, relevant_stage_ids)
        chart["questionnaire_sources"] = sources
        chart["source_caption"] = sources[0] if len(sources) == 1 else None
        chart["questionnaire_bands"] = sources if len(sources) > 1 and not snapshot else []
        chart["questionnaire_band_height"] = (
            61 if any(band["lane"] for band in chart["questionnaire_bands"]) else
            38 if chart["questionnaire_bands"] else 0)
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
    charts.sort(key=lambda chart: chart["snapshot"])
    _assign_page_colours(charts)
    optional = [{"start": s.start, "end": s.end, "kind": s.optional,
                 "label": s.optional_label} for s in slots if s.optional]
    return {"query": query, "window": window, "slots": slots, "charts": charts,
            "timeline_charts": [chart for chart in charts if not chart["snapshot"]],
            "snapshot_charts": [chart for chart in charts if chart["snapshot"]],
            "completion": completion, "optional": optional, "optional_bands": _optional_bands(slots),
            "truncated": len(slots) >= MAX_SLOTS}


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
            {"key": STUDENT, "name": t("r7d.student") if t else "Student",
             "colour": _series_colour(f"role:{STUDENT}", 1), "marker": "square"},
            {"key": TEACHER, "name": t("r7d.teachers") if t else "Teachers",
             "colour": _series_colour(f"role:{TEACHER}", 2), "marker": "circle"},
            {"key": PARENT, "name": t("r7d.parents") if t else "Parents",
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
        date_label = (ordered_dates[0].strftime("%d.%m.%Y") if len(ordered_dates) == 1 else
                      f"{ordered_dates[0].strftime('%d.%m.%Y')}–"
                      f"{ordered_dates[-1].strftime('%d.%m.%Y')}")
        series.append({"key": key, "name": labels[key], "value": value,
                       "label": _fmt_num(value, lang), "date": date_label,
                       "colour": _series_colour(key, index),
                       "marker": "triangle" if key == f"role:{PARENT}" else
                                 "square" if key == f"role:{STUDENT}" else "circle"})
    full_min = float(rows[0].scale_min if kind == "scale" and rows else 0)
    full_max = float(rows[0].scale_max if kind == "scale" and rows else 100)
    _assign_local_colours(series)
    return {"kind": "snapshot", "question_kind": kind, "title": title,
            "series": series, "data": [], "y_min": full_min, "y_max": full_max,
            "full_min": full_min, "full_max": full_max,
            "percent": kind != "scale", "empty": not series}


def _time_chart(rows: Sequence[AnswerRecord], slots: Sequence[Slot], q: DynamicsQuery,
                title: str, kind: str, lang: str, t=None) -> dict:
    buckets: dict[tuple[str, int], list[float]] = defaultdict(list)
    labels: dict[str, str] = {}
    dist: dict[tuple[str, int], Counter] = defaultdict(Counter)
    for r in rows:
        idx = _slot_index(slots, r.day)
        if idx is None:
            continue
        key, label = _series_key(r, q.compare, t)
        value = _numeric(r)
        if value is not None:
            labels[key] = label
            buckets[(key, idx)].append(value)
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
                    else f"{label} · {option_label}"
                buckets[(opt_key, idx)].append(100.0 if str(option) in {str(x) for x in picked} else 0.0)
    series = []
    for n, key in enumerate(sorted(labels, key=lambda x: labels[x].lower()), 1):
        values = [_metric(buckets.get((key, idx), ()), q.measure) for idx in range(len(slots))]
        points = [{"slot": idx, "value": value, "label": _fmt_num(value, lang),
                   "n": len(buckets.get((key, idx), ())), "date": slots[idx].label}
                  for idx, value in enumerate(values) if value is not None]
        role_dotted = key == f"role:{PARENT}"
        item = {"key": key, "name": labels[key], "colour": _series_colour(key, n),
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
    chart_type = (q.chart_scale if kind == "scale" else q.chart_yesno if kind == "yesno"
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
    full_min = float(rows[0].scale_min if kind == "scale" and rows else 0)
    full_max = float(rows[0].scale_max if kind == "scale" and rows else 100)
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
            "title": title, "series": series, "slots": slots, "no_answers": no_answers,
            "small": bool(q.small or len(series) > 5 or (q.measure == "spread" and len(series) > 1)),
            "auto_small": len(series) > 5, "data": data_rows,
            "completion_over_time": q.completion, "show_answers": q.answers_count,
            "y_min": y_min, "y_max": y_max, "full_min": full_min, "full_max": full_max,
            "percent": kind != "scale", "series_count": len(series), "spread": spread,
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
        return project.start_date, project.start_date, "—"
    a = picked_range(q.a, -2 if len(stages) > 1 else -1, q.a_from, q.a_to)
    b = picked_range(q.b, -1, q.b_from, q.b_to)
    return (a[0], a[1]), (b[0], b[1]), a[2], b[2]


def _before_after_chart(project: Campaign, records: Sequence[AnswerRecord], indicator: str,
                        q: DynamicsQuery, title: str, lang: str, t=None, *,
                        db: Session | None = None, today: date | None = None) -> dict:
    db = db or object_session(project)
    if db is None:
        raise ValueError("detached_project")
    today = today or _project_end(project, project.start_date)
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
              "A", "B", "difference", "student", "teachers", "parents", "gap", "change"]
    out = [header]

    def add(*values):
        out.append([str(value) if value is not None else "" for value in values])

    for chart in vm.get("charts", []):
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
                        point["label"], point.get("n", ""), "", "", "", "", "", "", "", "")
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
