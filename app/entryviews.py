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
from . import periods as P
from . import qstore
from .anonymity import ADMIN_VIEW, OWNER_VIEW, READER_VIEW, AnonCache, AuthorView, author_view
from .db import Entry, Stage
from .fill import can_edit, entry_day
from .questions import answers_display
from .roles import ADMIN, PARENT, READER, entry_author_role, read_campaign_ids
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
    editable: bool = False            # owner view only
    answers: dict = field(default_factory=dict)


def period_label(stage: Stage | None, key: str | None, t) -> str:
    if stage is None or not key or key in (P.FREE_KEY, P.ONCE_KEY):
        return ""
    if "-W" in key:
        return t("viz.week_short", n=int(key[-2:]))
    try:
        return date.fromisoformat(key.partition("#")[0]).strftime("%d.%m")
    except ValueError:
        return key


def _view(db, e: Entry, questions, lang, t, tz, view: str, role_cache: dict, settings, today: date | None,
          owner=None, anon: AnonCache | None = None) -> EntryView5:
    av = author_view(db, e, entry_author_role(db, e, settings, role_cache), view, t, lang, anon)
    stage = e.stage
    created = to_local(e.created_at, tz)
    updated = to_local(e.updated_at, tz) if e.updated_at and e.updated_at != e.created_at else None
    pl = period_label(stage, e.period_key, t)
    sname = C.tr(stage.name, lang) if stage is not None else ""
    badge = f"{sname} · {pl}" if pl else sname
    day = entry_day(e, tz)
    editable = False
    if owner is not None and today is not None:
        editable = can_edit(db, e, owner.id, owner.email, owner.role, today)
    return EntryView5(
        id=e.id, entry=e, author=av, day=day, created_local=created, updated_local=updated,
        campaign_name=C.campaign_name(stage.campaign, lang) if stage is not None else "",
        stage_title=C.stage_title(stage, lang) if stage is not None else "", period_label=pl, badge=badge,
        observed_differs=day != created.date(), answers_display=answers_display(questions, e.answers or {}, lang, t),
        editable=editable, answers=dict(e.answers or {}))


def list_entries(db: Session, viewer, f: EntryFilters, lang: str, t, tz, settings, today: date | None = None,
                 as_reader: bool = False) -> list[EntryView5]:
    """Entries the viewer may see, filtered, newest day first. ``viewer`` = CurrentUser (role admin → every
    entry with real authors; reader → entries of granted, non-draft campaigns with the anonymity rules;
    teacher / student / parent → own entries, ``editable`` computed). ``as_reader`` (R6.3): a parent's reader
    tabs — entries of the campaigns granted to her, reader rules (her own entries included, signed)."""
    q = select(Entry).options(selectinload(Entry.user), selectinload(Entry.stage))
    reader_mode = viewer.role == READER or (as_reader and viewer.role == PARENT)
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
            return []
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
    owner = viewer if view == OWNER_VIEW else None
    out = []
    for e in rows:
        d = entry_day(e, tz)
        if (f.date_from and d < f.date_from) or (f.date_to and d > f.date_to):
            continue
        v = _view(db, e, questions, lang, t, tz, view, cache, settings, today, owner, anon)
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
