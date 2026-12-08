"""Round 10 — the visibility tree shared by "Reuse questions" and "Link similar question".

Projects → Questionnaires → Categories → Groups → Questions, built for one user:
- listed projects = projects the user administers ∪ projects readable through reader grants
  (``access.managed_project_ids`` ∪ ``access.readable_project_ids``; the owner sees all), archived projects
  and projects without questions left out. Today reader grants are always for a whole project.
- order: the current project first, then by name; questionnaires, categories, groups and questions in
  their own order (questions outside a category before the categories).

The tree is always rendered complete (search hides rows, it never drops them) so the client can filter
live; the no-JS search uses the same rules on the server.

Selection (Reuse) is derived from the questions only — a parent is ticked when all its questions are,
partial when some are. :func:`apply_selection` turns a no-JS form post (question boxes + parent boxes +
the state they were rendered in) into the new question selection with the same rules as the client.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import access, links
from .db import Campaign, Question, QuestionCategory, QuestionGroup, Stage
from .questions import CHART_TYPES

CODE_RE = re.compile(r"^\s*([A-Z](?:\.\d+)+)\s*·\s*(.+)$", re.S)
REUSE, LINK = "reuse", "link"


def text(labels: dict | None, lang: str) -> str:
    labels = labels or {}
    return str(labels.get(lang) or labels.get("fr") or next((v for v in labels.values() if v), ""))


def split_code(label: str) -> tuple[str | None, str]:
    """"B.2.2 · I feel calm" → ("B.2.2", "I feel calm"); labels without an authored code stay whole."""
    match = CODE_RE.match(label or "")
    return (match.group(1), match.group(2).strip()) if match else (None, label or "")


def fold(value: str) -> str:
    """Case- and accent-insensitive form used by the search."""
    decomposed = unicodedata.normalize("NFKD", value or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def sort_key(value: str) -> str:
    """Name order that ignores accents and punctuation ("Demo — term" before "Demo well-being")."""
    return " ".join("".join(ch if ch.isalnum() else " " for ch in fold(value)).split())


def highlight(value: str, query: str) -> list[tuple[str, bool]]:
    """Split ``value`` into (text, matched) parts for the folded ``query`` (substring, every occurrence)."""
    if not query:
        return [(value, False)]
    folded_chars: list[tuple[str, int]] = []
    for index, ch in enumerate(value):
        for part in fold(ch):
            folded_chars.append((part, index))
    haystack = "".join(part for part, _ in folded_chars)
    needle = fold(query)
    if not needle:
        return [(value, False)]
    marks = [False] * len(value)
    start = haystack.find(needle)
    while start >= 0:
        for pos in range(start, start + len(needle)):
            marks[folded_chars[pos][1]] = True
        start = haystack.find(needle, start + len(needle))
    out: list[tuple[str, bool]] = []
    for ch, mark in zip(value, marks):
        if out and out[-1][1] == mark:
            out[-1] = (out[-1][0] + ch, mark)
        else:
            out.append((ch, mark))
    return out or [(value, False)]


def visible_project_ids(db: Session, email: str | None) -> set[int]:
    return access.managed_project_ids(db, email) | access.readable_project_ids(db, email)


@dataclass
class Node:
    kind: str
    key: str
    depth: int
    label: str
    code: str | None = None
    tag: str | None = None
    children: list["Node"] = field(default_factory=list)
    obj: Any = None
    # filled by finish()
    qids: list[int] = field(default_factory=list)            # every question below (selectable or not)
    selectable_ids: list[int] = field(default_factory=list)
    shown_ids: list[int] = field(default_factory=list)        # selectable and matching the search
    total: int = 0
    shown: int = 0
    linked: int = 0
    state: str = "none"
    open: bool = False
    hidden: bool = False
    name_match: bool = False
    parts: list[tuple[str, bool]] = field(default_factory=list)
    # questions only
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def is_question(self) -> bool:
        return self.kind == "question"

    def walk(self) -> Iterable["Node"]:
        yield self
        for child in self.children:
            yield from child.walk()


@dataclass
class Tree:
    mode: str
    roots: list[Node]
    search: str
    selected: set[int]
    matches: int
    match_projects: int
    hidden_selected: int
    questions: dict[int, Node]

    def walk(self) -> Iterable[Node]:
        for root in self.roots:
            yield from root.walk()


def _question_meta(q: Question, lang: str) -> dict[str, Any]:
    from .campaigns import question_roles
    unit = text(q.unit_labels, lang) if q.type == "number" else ""
    scale = f"{q.min}–{q.max}" if q.type == "scale" and q.min is not None and q.max is not None else ""
    return {"type": q.type, "scale": scale, "unit": unit, "roles": list(question_roles(q)),
            "hidden": bool(q.hidden), "required": bool(q.required)}


def build(db: Session, email: str | None, lang: str, *, mode: str, current_stage: Stage,
          search: str = "", selected: Iterable[int] = (), probe: Question | None = None,
          linked_ids: Iterable[int] = ()) -> Tree:
    """Build the tree for ``current_stage`` (the questionnaire being edited / holding the probe question).

    Reuse: every question; the edited questionnaire is listed (tag "this_questionnaire") with its own questions
    selectable (duplicate own questions); a Date question is not selectable when the target already has one.
    Link: chartable questions of the current project only (links never cross projects); the probe's own
    questionnaire is left out (two questions of one questionnaire never share a link group); each question
    carries its compatibility with ``probe``."""
    selected = {int(x) for x in selected}
    project_ids = visible_project_ids(db, email)
    if mode == LINK:
        # Owner (Round 10): questions are linked only within their own project.
        project_ids = project_ids & {current_stage.campaign_id}
    projects = [p for p in db.scalars(select(Campaign).where(Campaign.id.in_(project_ids or {-1}))).all()
                if p.archived_at is None]
    current_pid = current_stage.campaign_id
    projects.sort(key=lambda p: (p.id != current_pid, sort_key(text(p.name, lang)), p.id))
    pids = [p.id for p in projects]
    stages = list(db.scalars(select(Stage).where(Stage.campaign_id.in_(pids or [-1]))
                             .order_by(Stage.position, Stage.id)).all())
    stage_ids = [st.id for st in stages]
    q_query = select(Question).where(Question.stage_id.in_(stage_ids or [-1]))
    if mode == LINK:
        q_query = q_query.where(Question.type.in_(CHART_TYPES))
    all_questions = list(db.scalars(q_query).all())
    by_stage: dict[int, list[Question]] = {}
    for q in all_questions:
        by_stage.setdefault(q.stage_id, []).append(q)
    cats = {c.id: c for c in db.scalars(select(QuestionCategory).where(
        QuestionCategory.project_id.in_(pids or [-1]))).all()}
    groups = {g.id: g for g in db.scalars(select(QuestionGroup).where(
        QuestionGroup.category_id.in_(list(cats) or [-1]))).all()}
    from .hierarchy import ordered_questions_many

    target_has_date = mode == REUSE and bool(db.scalar(select(func.count(Question.id)).where(
        Question.stage_id == current_stage.id, Question.type == "date")))
    linked_ids = {int(x) for x in linked_ids}
    # Questionnaires already taken by the (to be) linked group: the probe's and its linked questions'.
    taken_stages = {row.stage_id for row in all_questions if row.id in linked_ids}
    if probe is not None:
        taken_stages.add(probe.stage_id)
    # Link groups by key (minus the probe): a ticked question that is already linked elsewhere leaves its group
    # alone (links.move_to_group) — its neighbours are named in the warning, never linked along.
    group_ids: dict[str, list[int]] = {}
    if mode == LINK:
        probe_id = probe.id if probe is not None else None
        for qid, key in db.execute(select(Question.id, Question.link_key).where(Question.link_key.is_not(None))
                                   .order_by(Question.id)).all():
            if key and qid != probe_id:
                group_ids.setdefault(key, []).append(qid)
    answer_keys = None
    managed = access.managed_project_ids(db, email)

    tree_order = ordered_questions_many(db, [st.id for st in stages if st.id in by_stage])
    roots: list[Node] = []
    question_nodes: dict[int, Node] = {}
    for project in projects:
        pnode = Node("project", f"p{project.id}", 0, text(project.name, lang),
                     tag="this_project" if project.id == current_pid else None, obj=project)
        for stage in [st for st in stages if st.campaign_id == project.id]:
            if mode == LINK and stage.id == current_stage.id:
                continue
            rows = by_stage.get(stage.id, [])
            is_current = mode == REUSE and stage.id == current_stage.id
            if not rows and not is_current:
                continue
            snode = Node("stage", f"s{stage.id}", 1, text(stage.name, lang),
                         tag="this_questionnaire" if is_current else None, obj=stage)
            wanted = {q.id for q in rows}
            ordered = [q for q in tree_order.get(stage.id, []) if q.id in wanted]
            cat_nodes: dict[int, Node] = {}
            grp_nodes: dict[int, Node] = {}
            for q in ordered:
                parent = snode
                if q.category_id is not None and q.category_id in cats:
                    cnode = cat_nodes.get(q.category_id)
                    if cnode is None:
                        cat = cats[q.category_id]
                        cnode = Node("category", f"s{stage.id}c{cat.id}", 2, text(cat.labels, lang),
                                     code=cat.code, obj=cat)
                        cat_nodes[cat.id] = cnode
                        snode.children.append(cnode)
                    parent = cnode
                    if q.group_id is not None and q.group_id in groups:
                        gnode = grp_nodes.get(q.group_id)
                        if gnode is None:
                            grp = groups[q.group_id]
                            gnode = Node("group", f"s{stage.id}g{grp.id}", 3, text(grp.labels, lang),
                                         code=grp.code, obj=grp)
                            grp_nodes[grp.id] = gnode
                            cnode.children.append(gnode)
                        parent = gnode
                code, label = split_code(text(q.labels, lang))
                qnode = Node("question", f"q{q.id}", parent.depth + 1, label, code=code, obj=q)
                qnode.meta = _question_meta(q, lang)
                qnode.meta["stage_id"] = stage.id
                qnode.meta["selectable"] = True
                if mode == REUSE and q.type == "date" and target_has_date:
                    qnode.meta["selectable"] = False
                    qnode.meta["reason"] = "date_taken"
                if mode == LINK and probe is not None:
                    key = links.group_key(q)
                    already = q.id in linked_ids
                    qnode.meta["linked"] = already
                    qnode.meta["selectable"] = not already
                    others = [] if already or not key else [
                        qid for qid in group_ids.get(key, []) if qid != q.id and qid not in linked_ids]
                    qnode.meta["group_others"] = len(others)
                    qnode.meta["group_other_ids"] = others
                    problem = None if already else links.compatibility(probe, q)
                    if problem is None and not already and q.stage_id in taken_stages:
                        problem = (links.SAME_QUESTIONNAIRE, {"stage_id": q.stage_id, "direct": True})
                    qnode.meta["problem"] = problem
                    # Compatible but linked to other questions: allowed after "Unlink and link to this question".
                    qnode.meta["relink"] = problem is None and bool(others)
                    if problem and problem[0] == links.OTHER_SCALE:
                        if answer_keys is None:
                            from .qstore import answer_counts
                            answer_keys = answer_counts(db)
                        qnode.meta["both_answered"] = bool(answer_keys.get(q.key)) and bool(
                            probe.key and answer_keys.get(probe.key))
                        qnode.meta["can_manage_other"] = stage.campaign_id in managed
                parent.children.append(qnode)
                question_nodes[q.id] = qnode
            pnode.children.append(snode)
        if any(n.is_question for n in pnode.walk()):
            roots.append(pnode)
    tree = Tree(mode, roots, search.strip(), selected & set(question_nodes), 0, 0, 0, question_nodes)
    _finish(tree)
    return tree


def _finish(tree: Tree) -> None:
    query = tree.search
    needle = fold(query)

    def visit(node: Node, ancestor_match: bool) -> None:
        node.name_match = bool(needle) and needle in fold(((node.code or "") + " " + node.label).strip())
        node.parts = highlight(node.label, query) if needle else [(node.label, False)]
        if node.is_question:
            q = node.obj
            node.qids = [q.id]
            if node.meta.get("selectable"):
                node.selectable_ids = [q.id]
            matched = not needle or ancestor_match or node.name_match
            node.hidden = not matched
            if matched and node.meta.get("selectable"):
                node.shown_ids = [q.id]
            node.total = 1
            node.shown = 1 if matched else 0
            node.linked = 1 if node.meta.get("linked") else 0
            return
        for child in node.children:
            visit(child, ancestor_match or node.name_match)
            node.qids += child.qids
            node.selectable_ids += child.selectable_ids
            node.shown_ids += child.shown_ids
            node.total += child.total
            node.shown += child.shown
            node.linked += child.linked
        node.hidden = bool(needle) and node.shown == 0
        ids = node.selectable_ids
        chosen = sum(1 for i in ids if i in tree.selected)
        node.state = "none" if not chosen else "all" if chosen == len(ids) else "partial"

    for root in tree.roots:
        visit(root, False)

    def open_flags(node: Node) -> bool:
        has_selected = any(i in tree.selected or tree.questions[i].meta.get("linked") for i in node.qids)
        for child in node.children:
            open_flags(child)
        if node.is_question:
            return has_selected
        node.open = (not node.hidden) if needle else has_selected
        return has_selected

    for root in tree.roots:
        open_flags(root)
    if needle:
        tree.matches = sum(1 for n in tree.questions.values() if not n.hidden)
        tree.match_projects = sum(1 for r in tree.roots if not r.hidden)
        tree.hidden_selected = sum(1 for i in tree.selected if tree.questions[i].hidden)


def selection_in_order(tree: Tree) -> list[int]:
    """Selected question ids in tree order (the copy order)."""
    return [n.obj.id for n in tree.walk() if n.is_question and n.obj.id in tree.selected]


def apply_selection(tree: Tree, *, picked: Iterable[int], picked_before: Iterable[int],
                    nodes: Iterable[str], nodes_before: Iterable[str]) -> set[int]:
    """New selection from a no-JS post.

    ``picked`` = ticked question boxes, ``picked_before`` = the selection the page was rendered with,
    ``nodes`` = ticked parent boxes (keys), ``nodes_before`` = parent boxes rendered ticked. Parent changes
    apply first (outer to inner): a newly ticked parent selects its shown questions (only the matching
    ones during a search), a newly unticked one clears them; then the question boxes the user changed win."""
    picked = {int(x) for x in picked}
    before = {int(x) for x in picked_before} & set(tree.questions)
    nodes, nodes_before = set(nodes), set(nodes_before)
    result = set(before)
    parents = sorted((n for n in tree.walk() if not n.is_question), key=lambda n: n.depth)
    for node in parents:
        if node.key in nodes and node.key not in nodes_before:
            result |= set(node.shown_ids)
        elif node.key in nodes_before and node.key not in nodes:
            result -= set(node.shown_ids)
    selectable = {i for i, n in tree.questions.items() if n.meta.get("selectable")}
    for qid in selectable:
        if qid in picked and qid not in before:
            result.add(qid)
        elif qid in before and qid not in picked:
            result.discard(qid)
    return result & selectable


def reselect(tree: Tree, selected: Iterable[int]) -> Tree:
    """Recompute parent states / open branches for a new selection."""
    tree.selected = {int(x) for x in selected} & set(tree.questions)
    for node in tree.walk():
        node.qids, node.selectable_ids, node.shown_ids = [], [], []
        node.total = node.shown = node.linked = 0
    _finish(tree)
    return tree
