"""Entry lists of round 5 (admin Entrées 63, reader Entrées 82–85, teacher/student history 34–39): filtering
by campaign / stage / author / day (the entry's day = observation date), viewer-specific author display
(anonymity rules of app/anonymity.py) and grouping author → day.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import groupby
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from . import access, campaigns as C
from . import datefmt
from . import periods as P
from . import qstore
from . import weekly
from .anonymity import ADMIN_VIEW, OWNER_VIEW, READER_VIEW, AnonCache, AuthorView, author_view
from .db import Entry, ProjectTeacherSubject, Stage
from .fill import can_edit, entry_day
from .questions import answer_rows, answers_display, display_value
from .roles import ADMIN, READER, entry_author_role, read_campaign_ids
from .views import to_local


@dataclass
class EntryFilters:
    campaign_id: int | None = None
    stage_id: int | None = None
    author: str | None = None        # AuthorView.group_key ("u<user_id>", "anon:<label>", "student")
    date_from: date | None = None
    date_to: date | None = None
    anonymous_only: bool = False     # admin: only entries of anonymous profiles ("anonyme" badge)


@dataclass
class EntryView5:
    id: int
    entry: Entry
    author: AuthorView
    day: date                         # observation day (or local creation day)
    created_local: datetime
    updated_local: datetime | None
    campaign_name: str
    stage_title: str                  # "2. Suivi hebdomadaire" (numbered in multi-stage campaigns)
    period_label: str                 # "S2", "14.01", "" (once / free)
    badge: str                        # mockup badge: "Suivi hebdomadaire · S2" / "Journal de suivi"
    observed_differs: bool            # observation day ≠ creation day ("observé le 14.01 · saisi le …")
    answers_display: list[tuple[str, str]]
    answer_items: list[dict[str, str]] = field(default_factory=list)
    key_answers: list[dict[str, str]] = field(default_factory=list)
    answer_count: int = 0
    answer_sections: dict = field(default_factory=dict)
    editable: bool = False            # owner view only
    answers: dict = field(default_factory=dict)
    weekly: dict | None = None        # Round 12: weekly_period() of the entry; None unless weekly

    def sent_late(self, db: Session, viewer_id: int | None) -> bool:
        """Reader lists only (a calendar lookup, so asked per shown row). A respondent with results access never
        sees the mark on an answer of their own."""
        return self.weekly is not None and self.entry.user_id != viewer_id and weekly.is_late(db, self.entry)


def answer_sections(items: list[dict]) -> dict:
    """Split entry rows into the loose answers before the first category and one block per category.

    Each category block keeps its group headings and counts its answers, so a long
    submission reads as a few collapsible sections instead of one flat list.
    """
    loose: list[dict] = []
    sections: list[dict] = []
    for item in items:
        if item["kind"] == "category":
            sections.append({"label": item["label"], "items": [], "count": 0})
        elif sections:
            sections[-1]["items"].append(item)
            sections[-1]["count"] += item["kind"] == "answer"
        elif item["kind"] == "answer":
            loose.append(item)
        else:                                   # a group outside any category: keep it as a plain heading
            loose.append(item)
    return {"loose": loose, "sections": sections}


def _coded_label(row, lang: str) -> str:
    labels = row.labels or {}
    label = str(labels.get(lang) or labels.get("fr") or "")
    return f"{row.code} · {label}" if row.code else label


def _number_history_warning(q: dict | None, raw: Any, t) -> str:
    """Flag retained values that no longer satisfy the current number bounds."""
    if q is None or q.get("type") != "number" or isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return ""
    below = q.get("min") is not None and raw < q["min"]
    above = q.get("max") is not None and raw > q["max"]
    return t("r8n.history.out_of_range") if below or above else ""


def _answer_items(db: Session, entry: Entry, questions: list[dict], lang: str, t,
                  tree: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """Read-only entry rows with current R8 headings and current placement.

    Heading records are buffered until an answered question is found, so an
    optional unanswered section does not leave an orphan heading in a compact
    entry card.  Historical unknown keys stay visible after current questions.
    """
    answers = entry.answers or {}
    by_db_id = {q.get("db_id"): q for q in questions}
    by_key = {q["id"]: q for q in questions}
    out: list[dict[str, str]] = []
    used: set[str] = set()
    pending: list[dict[str, str]] = []
    if entry.stage_id is not None:
        if tree is None:
            from .hierarchy import questionnaire_tree
            tree = questionnaire_tree(db, entry.stage_id, include_hidden=True)
        for item in tree["items"]:
            if item["kind"] in ("category", "group"):
                row = item[item["kind"]]
                heading = {"kind": item["kind"], "label": _coded_label(row, lang), "value": ""}
                pending = ([heading] if item["kind"] == "category" else
                           [record for record in pending if record["kind"] == "category"] + [heading])
                continue
            q = by_db_id.get(item["question_id"])
            if q is None or q["id"] not in answers or answers[q["id"]] in (None, "", []):
                continue
            out.extend(pending)
            pending = []
            raw = answers[q["id"]]
            for label, value in answer_rows(q, raw, lang, t):
                if q["type"] == "change" and isinstance(raw, int) and not isinstance(raw, bool):
                    signed = f"+{raw}" if raw > 0 else str(raw)
                    value = f"{signed} · {value}"
                out.append({"kind": "answer", "label": label, "value": value,
                            "warning": _number_history_warning(q, raw, t)})
            used.add(q["id"])
    for key in sorted(set(answers) - used):
        raw = answers[key]
        if raw in (None, "", []):
            continue
        q = by_key.get(key)
        rows = answer_rows(q, raw, lang, t) if q else [(t("r8f.unknown_question"), display_value(q, raw, lang, t))]
        for label, value in rows:
            if q is not None and q["type"] == "change" and isinstance(raw, int) and not isinstance(raw, bool):
                signed = f"+{raw}" if raw > 0 else str(raw)
                value = f"{signed} · {value}"
            out.append({"kind": "answer", "label": label, "value": value,
                        "warning": _number_history_warning(q, raw, t)})
    return out


def period_label(stage: Stage | None, key: str | None, t) -> str:
    if stage is None or not key or key in (P.FREE_KEY, P.ONCE_KEY):
        return ""
    if "-W" in key:
        return t("viz.week_short", n=int(key[-2:]))
    try:
        return date.fromisoformat(key.partition("#")[0]).strftime("%d.%m")
    except ValueError:
        return key


def week_range(start: date, end: date, t, *, year: bool = False) -> str:
    """"23–29 Nov", "30 Nov–6 Dec"; with ``year`` the ordinary range of the date-format family."""
    if year:
        return datefmt.range_(start, end, t)
    mon1, mon2 = t(f"r9a.fmt.mon.{start.month}"), t(f"r9a.fmt.mon.{end.month}")
    if start.month == end.month:
        return t("wk.label.range_month", d1=start.day, d2=end.day, mon=mon1)
    return t("wk.label.range_months", d1=start.day, mon1=mon1, d2=end.day, mon2=mon2)


def weekly_period(stage: Stage | None, key: str | None, t) -> dict[str, Any] | None:
    """Round 12: {scope, start, end, label} of a weekly answer ("Day · Wed 2 Dec", "Week · 23–29 Nov · summary");
    None for every other periodicity."""
    parsed = weekly.parse_key(key or "") if stage is not None and weekly.is_weekly(stage) else None
    if parsed is None:
        return None
    scope, start, end = parsed
    label = (t("wk.label.week", range=week_range(start, end, t)) if scope == weekly.SCOPE_WEEK
             else t("wk.label.day", date=datefmt.weekday(start, t)))
    return {"scope": scope, "start": start, "end": end, "label": label}


def _view(db, e: Entry, questions, lang, t, tz, view: str, role_cache: dict, settings, today: date | None,
          owner=None, anon: AnonCache | None = None,
          tree_cache: dict[int, dict[str, Any]] | None = None) -> EntryView5:
    author_role = entry_author_role(db, e, settings, role_cache)
    av = author_view(db, e, author_role, view, t, lang, anon)
    stage = e.stage
    # Older retained entries may predate the subject snapshot column.  When the
    # teacher has exactly one subject in this project, that assignment is an
    # unambiguous safe fallback for the anonymous reader label.
    if av.anonymous and not e.subject_id and stage is not None and e.user is not None:
        subject_ids = list(db.scalars(select(ProjectTeacherSubject.subject_id).where(
            ProjectTeacherSubject.project_id == stage.campaign_id,
            ProjectTeacherSubject.email == e.user.email.lower())).all())
        if len(subject_ids) == 1:
            from .anonymity import anon_label, subject_item
            shown = anon_label(t, subject_item(db, subject_ids[0]), lang)
            av = AuthorView(shown, None, "anon", True, shown, f"anon:{shown}")
    created = to_local(e.created_at, tz)
    updated = to_local(e.updated_at, tz) if e.updated_at and e.updated_at != e.created_at else None
    pl = period_label(stage, e.period_key, t)
    sname = C.tr(stage.name, lang) if stage is not None else ""
    badge = f"{sname} · {pl}" if pl else sname
    day = entry_day(e, tz)
    editable = False
    if owner is not None and today is not None:
        editable = can_edit(db, e, owner.id, owner.email, owner.role, today)
    tree = None
    if e.stage_id is not None and tree_cache is not None:
        if e.stage_id not in tree_cache:
            from .hierarchy import questionnaire_tree
            tree_cache[e.stage_id] = questionnaire_tree(db, e.stage_id, include_hidden=True)
        tree = tree_cache[e.stage_id]
    answer_items = _answer_items(db, e, questions, lang, t, tree)
    key_answers = [item for item in answer_items if item["kind"] == "answer"][:3]
    return EntryView5(
        id=e.id, entry=e, author=av, day=day, created_local=created, updated_local=updated,
        campaign_name=C.campaign_name(stage.campaign, lang) if stage is not None else "",
        stage_title=C.stage_title(stage, lang) if stage is not None else "", period_label=pl, badge=badge,
        observed_differs=day != created.date(), answers_display=answers_display(questions, e.answers or {}, lang, t),
        answer_items=answer_items, key_answers=key_answers,
        answer_count=sum(item["kind"] == "answer" for item in answer_items),
        answer_sections=answer_sections(answer_items),
        editable=editable, answers=dict(e.answers or {}), weekly=weekly_period(stage, e.period_key, t))


def list_entries(db: Session, viewer, f: EntryFilters, lang: str, t, tz, settings, today: date | None = None,
                 as_reader: bool = False) -> list[EntryView5]:
    """Entries the viewer may see, filtered, newest day first. ``viewer`` = CurrentUser (role admin → every
    entry with real authors; reader → entries of granted, non-draft campaigns with the anonymity rules;
    teacher / student / parent → own entries, ``editable`` computed). ``as_reader`` (R6.3): a parent's reader
    tabs — entries of the campaigns granted to her, reader rules (her own entries included, signed)."""
    q = select(Entry).options(selectinload(Entry.user), selectinload(Entry.stage))
    # Reader routes are capability-based: an account may be a teacher in one
    # project and a reader in another.  The explicit route mode must therefore
    # win over the account-level role.
    reader_mode = viewer.role == READER or as_reader
    if reader_mode:
        cids = read_campaign_ids(db, viewer.email)
        if not cids:
            return []
        q = q.join(Stage, Entry.stage_id == Stage.id).where(Stage.campaign_id.in_(cids))
    elif viewer.role != ADMIN:
        # Past answers are retained after membership removal, but ordinary
        # respondents may only see answers from projects they currently
        # belong to.  Owners/admin/readers use their separate scoped paths.
        cids = access.current_answer_project_ids(db, viewer.email)
        if not cids:
            if access.has_modern_projects(db):
                return []
            q = q.where(Entry.user_id == viewer.id)
        else:
            q = q.outerjoin(Stage, Entry.stage_id == Stage.id).where(
                Entry.user_id == viewer.id,
                or_(Stage.campaign_id.in_(cids), Entry.stage_id.is_(None)))
    if f.stage_id is not None:
        q = q.where(Entry.stage_id == f.stage_id)
    elif f.campaign_id is not None:
        q = q.where(Entry.stage_id.in_(select(Stage.id).where(Stage.campaign_id == f.campaign_id)))
    rows = db.scalars(q).all()
    questions = qstore.load_all(db)
    view = ADMIN_VIEW if viewer.role == ADMIN else READER_VIEW if reader_mode else OWNER_VIEW
    cache: dict[str, str] = {}
    anon = AnonCache(db)
    tree_cache: dict[int, dict[str, Any]] = {}
    owner = viewer if view == OWNER_VIEW else None
    out = []
    for e in rows:
        d = entry_day(e, tz)
        if (f.date_from and d < f.date_from) or (f.date_to and d > f.date_to):
            continue
        v = _view(db, e, questions, lang, t, tz, view, cache, settings, today, owner, anon,
                  tree_cache)
        if f.author and v.author.group_key != f.author:
            continue
        if f.anonymous_only and not v.author.anonymous:
            continue
        out.append(v)
    out.sort(key=lambda v: (v.day, v.created_local, v.id), reverse=True)
    return out


def group_by_day(views: list[EntryView5]) -> list[tuple[date, list[EntryView5]]]:
    ordered = sorted(views, key=lambda v: (v.day, v.created_local, v.id), reverse=True)
    return [(d, list(items)) for d, items in groupby(ordered, key=lambda v: v.day)]


def group_by_author(views: list[EntryView5]) -> list[dict[str, Any]]:
    """[{key, author (AuthorView of the first entry), n, days: [(date, [EntryView5])]}]: people by name, then
    anonymous labels, then the student's self-assessment (reader view, mockup 82)."""
    groups: dict[str, list[EntryView5]] = {}
    for v in views:
        groups.setdefault(v.author.group_key, []).append(v)
    rank = {"person": 0, "parent": 1, "anon": 2, "student": 3}
    out = [{"key": k, "author": vs[0].author, "n": len(vs), "days": group_by_day(vs)} for k, vs in groups.items()]
    out.sort(key=lambda g: (rank.get(g["author"].kind, 0) if g["author"].email is None else 0,
                            g["author"].name.lower()))
    return out


def author_options(views: list[EntryView5]) -> list[tuple[str, str]]:
    """(group_key, label) for the "Auteur" filter select."""
    seen: dict[str, str] = {}
    for v in views:
        seen.setdefault(v.author.group_key, v.author.name)
    return sorted(seen.items(), key=lambda kv: kv[1].lower())
