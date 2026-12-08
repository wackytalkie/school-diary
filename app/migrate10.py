"""Round 10 data migration: one link model.

Every legacy ``indicator_id`` series and every ``link_key`` group become one
link group (``link_key``), one group per project (links never cross projects).  Groups that intersect (a question in an indicator
series that also carries a link key) are merged.  Within a merged group the
largest compatible set is kept, with at most one question per questionnaire;
the other questions are left unlinked and reported.  Link keys without a
partner are cleared, and ``indicator_id`` is cleared everywhere, so nothing
reads a stale second model.  Guarded by the ``migration_r10_links_complete``
marker; running it again changes nothing.
"""
from __future__ import annotations

import logging
from collections import Counter, defaultdict
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import links
from .db import Question, Setting, Stage
from .questions import CHART_TYPES

log = logging.getLogger(__name__)

MIGRATION_KEY = "migration_r10_links_complete"


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[int, int] = {}

    def find(self, x: int) -> int:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def _signature(q: Question) -> tuple:
    if q.type == "scale":
        return (q.type, q.min, q.max)
    if q.type == "number":
        return (q.type, q.unit_key or None)
    if q.type in links.OPTION_TYPES_COMPARED:
        return (q.type, links._option_signature(q.options))
    return (q.type,)


def _keep(component: list[Question]) -> list[Question]:
    """Largest compatible, one-per-questionnaire subset (deterministic)."""
    chartable = [q for q in component if q.type in CHART_TYPES]
    by_sig: dict[tuple, list[Question]] = defaultdict(list)
    for q in sorted(chartable, key=lambda r: r.id):
        by_sig[_signature(q)].append(q)
    best: list[Question] = []
    for rows in by_sig.values():
        seen: set[int] = set()
        kept = []
        for q in rows:
            if q.stage_id is not None and q.stage_id in seen:
                continue
            if q.stage_id is not None:
                seen.add(q.stage_id)
            kept.append(q)
        if len(kept) > len(best) or (len(kept) == len(best) and kept and best
                                     and kept[0].id < best[0].id):
            best = kept
    return best if len(best) > 1 else []


def plan(db: Session) -> dict[str, Any]:
    """Compute the target groups without writing: {question_id: key or None}, dropped ids.

    Round-9 identities that are preserved (``core9.linked_identity`` was ``link_key or key``, and Trends
    always reads one project):
    - same ``indicator_id`` **within one project**;
    - same non-empty ``link_key`` **within one project**;
    - a question whose ``link_key`` equals another question's storage ``key`` (that question having no
      link_key) in the same project.

    Links exist only within one project (owner, 2026-12-06): a legacy series or key shared by several
    projects is split into one group per project, each with its own key; nothing within a project is lost.
    """
    project_of = dict(db.execute(select(Stage.id, Stage.campaign_id)).all())
    rows = list(db.scalars(select(Question).where(
        (Question.indicator_id.is_not(None)) | (Question.link_key.is_not(None)))
        .order_by(Question.id)).all())
    keyed = {links.group_key(q) for q in rows} - {None}
    if keyed:
        seen = {q.id for q in rows}
        rows += [q for q in db.scalars(select(Question).where(
            Question.key.in_(keyed), Question.link_key.is_(None)).order_by(Question.id)).all()
            if q.id not in seen]
        rows.sort(key=lambda q: q.id)

    def project(q: Question):
        return project_of.get(q.stage_id)

    uf = _UnionFind()
    first_by_indicator: dict[tuple, int] = {}
    first_by_key: dict[tuple, int] = {}
    for q in rows:
        uf.find(q.id)
        if q.indicator_id is not None:
            uf.union(first_by_indicator.setdefault((project(q), q.indicator_id), q.id), q.id)
        key = links.group_key(q)
        if key is not None:
            uf.union(first_by_key.setdefault((project(q), key), q.id), q.id)
    for q in rows:     # Round-9 fallback identity: link_key == another question's key (same project)
        if links.group_key(q) is None and (project(q), q.key) in first_by_key:
            uf.union(first_by_key[(project(q), q.key)], q.id)
    components: dict[int, list[Question]] = defaultdict(list)
    for q in rows:
        components[uf.find(q.id)].append(q)
    keys_by_project: dict[Any, set[str]] = defaultdict(set)
    for qkey, stage_id in db.execute(select(Question.key, Question.stage_id)).all():
        keys_by_project[project_of.get(stage_id)].add(qkey)
    target: dict[int, str | None] = {q.id: None for q in rows}
    dropped: list[int] = []
    used_keys: set[str] = set()

    def free(value: str, group_keys: set[str], projects: set) -> bool:
        # A target key must not be another group's key, nor the storage key of a question outside the
        # group in one of the group's projects (linked_identity falls back to the storage key, and
        # Trends reads one project, so those two would merge there).
        if value in used_keys:
            return False
        return value in group_keys or not any(value in keys_by_project[p] for p in projects)

    for root in sorted(components):
        component = components[root]
        kept = _keep(component)
        if len(component) > 1:
            dropped.extend(q.id for q in component if q not in kept)
        if not kept:
            continue
        group_keys = {q.key for q in kept}
        projects = {project(q) for q in kept}
        existing = Counter(k for k in (links.group_key(q) for q in kept) if k)
        candidates = [k for k, _n in sorted(existing.items(), key=lambda item: (-item[1], item[0]))]
        key = next((k for k in candidates if free(k, group_keys, projects)), None)
        if key is None:
            seed = min((q.indicator_id for q in kept if q.indicator_id is not None),
                       default=min(q.id for q in kept))
            base = (f"{candidates[0][:52]}_p{project(kept[0])}" if candidates
                    else f"{links.AUTO_PREFIX}{seed}")
            key, n = base, 1
            while not free(key, group_keys, projects):
                n += 1
                key = f"{base}_{n}"
        used_keys.add(key)
        for q in kept:
            target[q.id] = key
    return {"target": target, "dropped": sorted(dropped), "rows": rows}


def migrate(db: Session, *, force: bool = False) -> dict[str, Any]:
    """Run once (marker). Returns stats: groups, linked, cleared, dropped (question ids left unlinked)."""
    stats: dict[str, Any] = {"groups": 0, "linked": 0, "cleared": 0, "dropped": [], "marker": 0}
    marker = db.get(Setting, MIGRATION_KEY)
    if marker is not None and marker.value == "1" and not force:
        return stats
    result = plan(db)
    groups: set[str] = set()
    for q in result["rows"]:
        key = result["target"][q.id]
        if key is not None:
            groups.add(key)
            stats["linked"] += 1
        elif q.link_key is not None:
            stats["cleared"] += 1
        q.link_key = key
        q.indicator_id = None
    stats["groups"] = len(groups)
    stats["dropped"] = result["dropped"]
    if result["dropped"]:
        log.warning("round-10 link migration: questions left unlinked (incompatible or same "
                    "questionnaire): %s", result["dropped"])
    if marker is None:
        db.add(Setting(key=MIGRATION_KEY, value="1"))
    else:
        marker.value = "1"
    stats["marker"] = 1
    db.flush()
    log.info("round-10 link migration: %d groups, %d linked questions, %d keys cleared",
             stats["groups"], stats["linked"], stats["cleared"])
    return stats
