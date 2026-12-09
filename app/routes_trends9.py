"""Round-9 guided Trends and reader Trends routes."""
from __future__ import annotations

import csv
import io
from collections import defaultdict
from dataclasses import replace
from typing import Any, Iterator, Mapping
from urllib.parse import urlencode

from baltcore_auth import Account
from baltcore_auth.mail import plural_form
from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import flash
from . import access, audit, auth, campaigns as C, charts7 as D, datefmt, trends10 as T10
from .db import Campaign, QuestionCategory, QuestionGroup, SavedChartView
from .i18n import request_lang
from .qorder import question_sort_key
from .roles import TEACHER
from .security import CSRF_FIELD, csrf_valid, get_csrf_token

router = APIRouter()


def _db(request: Request) -> Iterator[Session]:
    db = request.app.state.sessionmaker()
    try:
        yield db
    finally:
        db.close()


def _user(request: Request, db: Session = Depends(_db)):
    user = auth.current_user(request, db, request.app.state.auth, request.app.state.settings)
    request.state.user = user
    if user is None:
        raise request.app.state.ctx.LoginRequired()
    get_csrf_token(request.session)
    return user


async def _csrf_form(request: Request) -> dict[str, list[str]]:
    form = await request.form()
    if not csrf_valid(request.session, form.get(CSRF_FIELD)):
        raise request.app.state.ctx.Denied(auth.FORBIDDEN)
    return {key: form.getlist(key) for key in form.keys() if key != CSRF_FIELD}


def _first(form: Mapping[str, list[str]], key: str, default: str = "") -> str:
    return str((form.get(key) or [default])[0]).strip()


def _checked(form: Mapping[str, list[str]], key: str) -> bool:
    return _first(form, key).lower() in ("1", "on", "true", "yes")


def _project(request: Request, db: Session, user, cid: int | None, *, admin: bool) -> Campaign:
    if cid is None:
        raw = request.query_params.get("project") or request.query_params.get("campaign")
        try:
            cid = int(raw) if raw else None
        except (TypeError, ValueError):
            cid = None
    if cid is None and not admin:
        cid = next((project_id for project_id in access.visible_project_ids(db, user.email)
                    if D.has_chart_access(db, project_id, user.email)), None)
    project = db.get(Campaign, cid) if cid else None
    if project is None:
        raise request.app.state.ctx.NotFound()
    if admin:
        access.require_manage(db, project.id, user.email)
    elif not access.is_unmigrated_legacy(db, project.id) and not D.has_chart_access(db, project.id, user.email):
        raise access.AccessError("charts_required")
    return project


def _pl(t, lang: str, key: str, n: int, **kw) -> str:
    """Plural-aware Trends text: ``key_one|_few|_many`` in the r9t catalogs."""
    return t(f"{key}_{plural_form(lang, n)}", n=n, **kw)


def _owner_labels(db: Session, views: list[SavedChartView], email: str, t,
                  lang: str = "en") -> None:
    emails = {view.owner_email for view in views}
    accounts = {row.email: row for row in db.scalars(select(Account).where(
        Account.email.in_(emails))).all()} if emails else {}
    for view in views:
        account = accounts.get(view.owner_email)
        view.owner_label = (t("r9t.you") if view.owner_email == email else
                            account.name if account is not None and account.name else view.owner_email)
        params = view.params or {}
        refinements = sum(len(params.get(name) or ()) for name in
                          ("categories", "groups", "questions", "authors", "roles"))
        period_key = params.get("period", "4_weeks")
        period = t("r9t.period.four_weeks") if period_key == "4_weeks" else \
            t("r9t.period.questionnaire") if period_key == "questionnaire" else \
            t("r9t.period.all") if period_key == "all" else str(period_key)
        view.r9_refinement_summary = (
            t("r9t.saved_no_refinements", period=period) if not refinements else
            _pl(t, lang, "r9t.saved_refinements", refinements, period=period))


def _lens_query(query: D.DynamicsQuery, lens: str, options: Mapping[str, list[dict]]) -> D.DynamicsQuery:
    if lens == "roles":
        return replace(query, view_as="over_time", compare="role")
    if lens == "time":
        # A category-only or question-only refinement is already a selection; the first
        # group is only the starting point when nothing at all is selected.
        # An answer-type filter with nothing selected means the whole project (R10 sheet 21b).
        groups = (query.groups if query.groups or query.categories or query.questions
                  or query.answer_type or query.empty_selection else
                  tuple(item["value"] for item in options.get("groups", ())[:1]))
        compare = query.compare if query.compare in ("role", "subject", "combined") else "role"
        return replace(query, view_as="over_time", compare=compare, groups=groups,
                       separate_selections=True)
    if lens == "heatmap":
        return replace(query, view_as="heatmap", compare="role", step="week")
    if lens == "dose":
        # The tree refinement (e.g. C · Physical well-being) narrows the well-being side.
        return replace(query, view_as="over_time", compare="role")
    if lens == "overview":
        return replace(query, view_as="over_time", compare="questionnaire")
    return query


def _overview_cards(project: Campaign, records: list[D.AnswerRecord], dyn: dict,
                    lang: str, t) -> list[dict[str, Any]]:
    """Questionnaire-level start cards: completion context, latest score and change."""
    cards = []
    slots = dyn.get("slots", ())
    for stage in D.live_stages(project):
        rows = [row for row in records if row.stage_id == stage.id]
        numeric = [row for row in D.without_summaries(rows) if row.kind == "scale"
                   and isinstance(row.value, (int, float)) and not isinstance(row.value, bool)
                   and row.scale_max > row.scale_min]
        by_slot = []
        for slot in slots:
            values = D.averaging_units([
                (row, 100 * (float(row.value) - row.scale_min) / (row.scale_max - row.scale_min))
                for row in numeric if slot.start <= row.day <= slot.end])
            by_slot.append(sum(values) / len(values) if values else None)
        observed = [value for value in by_slot if value is not None]
        latest = observed[-1] if observed else None
        change = observed[-1] - observed[-2] if len(observed) > 1 else None
        directions = {row.direction for row in numeric}
        semantic_change = (-change if change is not None and directions == {"lower"} else
                           change if change is not None and directions == {"higher"} else None)
        cards.append({
            "title": C.stage_title(stage, lang),
            "answers": len({row.entry_id for row in rows}),
            "latest": round(latest) if latest is not None else None,
            "change": round(change, 1) if change is not None else None,
            "tone": ("up" if semantic_change is not None and semantic_change > 0 else
                     "down" if semantic_change is not None and semantic_change < 0 else ""),
            "period": (slots[-1].axis_label or datefmt.day(slots[-1].start, t)) if slots else "",
        })
    return cards


def _reader_summary(project: Campaign, query: D.DynamicsQuery, records: list[D.AnswerRecord],
                    dyn: dict, db: Session, request: Request, lang: str, t,
                    viewer_role: str, user, scope_roles: list[str] | None = None) -> dict[str, Any]:
    """Compact reader result required by sheets 25–26, separate from the admin explorer."""
    today = request.app.state.ctx.today()
    scope_window = D.resolve_window(project, query, today)
    scoped_records = [row for row in D._filter_records(records, query)
                      if scope_window.start <= row.day <= scope_window.end]
    signals = []
    for chart in dyn.get("timeline_charts", ()):  # saved/default selection curates this list
        if chart.get("kind") not in ("lines", "bars"):
            continue
        # One signal averages the lines of a chart: never days together with week summaries.
        lines = [series for series in chart.get("series", ()) if not series.get("hollow")]
        points = [point for series in (lines or chart.get("series", ())) for point in series.get("points", ())]
        values_by_slot: dict[int, list[float]] = {}
        for point in points:
            if isinstance(point.get("value"), (int, float)):
                values_by_slot.setdefault(int(point["slot"]), []).append(float(point["value"]))
        bars = [sum(values) / len(values) for _slot, values in sorted(values_by_slot.items())]
        if not bars:
            continue
        delta = bars[-1] - bars[0] if len(bars) > 1 else 0.0
        direction_values = {series.get("direction") for series in chart.get("series", ())}
        if direction_values == {"worse"}:
            delta = -delta
        elif direction_values != {"better"}:
            # A neutral or mixed direction has no semantic "improving/watch"
            # decision.  It can still be shown as a steady informational signal.
            delta = 0.0
        number = bool(chart.get("number_chart"))
        raw_change = bars[-1] - bars[0] if len(bars) > 1 else 0.0
        if number:
            # A number series (e.g. mg) is judged relative to its own size, never as a %.
            moved = abs(raw_change) > 0.05 * max(abs(value) for value in bars)
            if direction_values in ({"better"}, {"worse"}):
                state = ("improving" if delta > 0 else "watch") if moved else "steady"
            else:
                # No better/worse direction: say it changed instead of calling it steady.
                state = "changed" if moved else "steady"
        else:
            state = "improving" if delta > 1 else "watch" if delta < -1 else "steady"
        top = max(abs(value) for value in bars) or 1.0
        signals.append({
            "number": number, "unit": chart.get("unit_label", "") if number else "",
            "latest": round(bars[-1], 1),
            "title": chart.get("title", ""), "state": state,
            "value": round(delta, 1) if state != "steady" else round(bars[-1], 1),
            "bars": bars[-4:],
            # Bar heights: % values as they are; number values relative to their largest week.
            "heights": [(100 * value / top) if number else value for value in bars[-4:]],
            "first": D._fmt_num(bars[0], lang), "last": D._fmt_num(bars[-1], lang),
            "chart_roles": _signal_roles(chart, scoped_records),
            "sources": chart.get("r9_meta", {}).get("sources", ""),
            "roles": chart.get("r9_meta", {}).get("roles", ""),
            "roles_short": "",
            "answers": chart.get("r9_meta", {}).get("answers", len(points)),
            "direction": chart.get("r9_meta", {}).get("direction", ""),
            "anchor": f"chart-{chart.get('question_id') or chart.get('id', '')}",
        })
    signals_total = len(signals)
    signals_expanded = request.query_params.get("signals") == "all"
    if not signals_expanded:
        signals = signals[:READER_SIGNALS]
    scope_set = list(scope_roles or [])
    for signal in signals:
        roles = [role for role in D.ROLES if role in signal["chart_roles"]] or scope_set
        signal["roles_short"] = (t("r9t.signal.all_roles", n=len(roles))
                                 if len(roles) > 1 and set(roles) == set(scope_set) and not query.roles else
                                 ", ".join(t(f"r8d.role.{role}") for role in roles) or signal["roles"])
    signal_items = [(key, value) for key, value in request.query_params.multi_items()
                    if key != "signals"]
    if not signals_expanded:
        signal_items.append(("signals", "all"))
    heat_query = replace(query, view_as="heatmap", step="week")
    heat_records = D._filter_records(records, heat_query)
    heat_window = D.resolve_window(project, heat_query, today)
    heat_slots = D.slots_for(db, project, heat_window, lang, t, today)
    heat_current = [row for row in heat_records
                    if heat_window.start <= row.day <= heat_window.end]
    heatmap = D._r8_event_heatmap(
        db, project, heat_query, heat_current, heat_slots, heat_window, lang, t,
        viewer_email=user.email, viewer_role=viewer_role, viewer_is_admin=False)
    heatmap_rows_total = len(heatmap.get("rows", ())) if heatmap else 0
    missing = _missed_submissions(heatmap.get("rows", ()) if heatmap else ())
    heatmap_expanded = request.query_params.get("heatmap_rows") == "all"
    if heatmap:
        heatmap["expand_groups"] = heatmap_expanded
        # The reader card has its own "Show all rows (N)" for the authorised table.
        heatmap["rows_action_outside"] = True
    if heatmap and not heatmap_expanded and heatmap["rows"]:
        # Reader Trends is a summary. Respect the curated/default filters, then
        # show one representative row from the first respondent/questionnaire
        # pair. The complete authorised table remains one ordinary GET away.
        first = heatmap["rows"][0]
        pair = (first["respondent_id"], first["stage_id"])
        pair_rows = [row for row in heatmap["rows"]
                     if (row["respondent_id"], row["stage_id"]) == pair]
        aggregate = next((row for row in pair_rows if row.get("row_kind") == "aggregate"), None)
        heatmap["rows"] = [aggregate or pair_rows[0]]
    heatmap_items = [(key, value) for key, value in request.query_params.multi_items()
                     if key != "heatmap_rows"]
    heatmap_items.append(("heatmap_rows", "compact" if heatmap_expanded else "all"))
    ordered_stages = D.live_stages(project)
    selected_stage_ids = set(query.questionnaires) or {stage.id for stage in ordered_stages}
    # The same roles as the scope chips and the status line (not only the roles that
    # happen to have answers in the window).
    selected_roles = list(scope_roles) if scope_roles is not None else (
        list(query.roles) if query.roles else sorted({row.role for row in scoped_records}))
    return {
        "signals": signals, "heatmap": heatmap,
        "signals_total": signals_total, "signals_expanded": signals_expanded,
        "signals_url": _url("/reader/charts", signal_items) + "#reader-signals",
        "heatmap_rows_total": heatmap_rows_total,
        "heatmap_expanded": heatmap_expanded,
        "heatmap_rows_url": _url("/reader/charts", heatmap_items) + "#reader-heatmap",
        "questionnaires": [C.stage_title(stage, lang) for stage in ordered_stages
                           if stage.id in selected_stage_ids],
        "roles": selected_roles, "missing": missing,
        "answers": len({row.entry_id for row in scoped_records}),
        "period": datefmt.range_(scope_window.start, scope_window.end, t),
    }


def _drop_implied_tree_selection(query: D.DynamicsQuery, tree: list[dict]) -> D.DynamicsQuery:
    """A tree round trip submits parents and questions that the chosen groups already imply.

    Ticking group A.1 keeps category A ticked (indeterminate) and A.1's questions ticked;
    they narrow nothing beyond A.1, so they are dropped instead of turning into extra chips.
    """
    changes: dict[str, tuple] = {}
    group_category = {group["id"]: category["id"] for category in tree for group in category["groups"]}
    groups, categories = set(query.groups), set(query.categories)
    if groups and categories and {group_category.get(gid) for gid in groups} <= categories:
        changes["categories"] = ()
        categories = set()
    if query.questions:
        implied = set()
        for category in tree:
            category_on = not categories or category["id"] in categories
            for group in category["groups"]:
                if category_on and (not groups or group["id"] in groups):
                    implied |= {question["id"] for question in group["questions"]}
            if category_on and not groups:
                implied |= {question["id"] for question in category["questions"]}
        if set(query.questions) == implied:
            changes["questions"] = ()
    return replace(query, **changes) if changes else query


def _explorer_selection(query: D.DynamicsQuery, options: Mapping[str, list[dict]], lens: str,
                        project: Campaign, admin: bool, path: str, t, lang: str, *,
                        r10: dict | None = None, request: Request | None = None) -> dict | None:
    """The Over-time "Explorer selection" panel (sheets 20–26): what is selected, in one plain
    sentence, the "Show as" switch for two or more items and a no-JS "Refine selection" link."""
    if lens != "time" or not (query.groups or query.categories or query.questions or query.answer_type):
        return None
    names = []
    kinds = {"groups": 0, "categories": 0, "questions": 0}
    for field in ("groups", "categories", "questions"):
        chosen = set(getattr(query, field))
        for option in options.get(field, ()):
            if option["value"] in chosen:
                names.append(option["label"].rsplit(" › ", 1)[-1])
                kinds[field] += 1
    if r10 is not None:
        items = r10["items"]
        kinds = {"groups": sum(i.kind == "group" for i in items if i.ident.startswith("group:")
                               and int(i.ident[6:]) in query.groups),
                 "categories": sum(i.kind == "category" for i in items if i.ident.startswith("category:")
                                   and int(i.ident[9:]) in query.categories),
                 "questions": sum(i.kind == "question" and i.picked is not None and i.picked.id in query.questions
                                  for i in items)}
        if not (query.groups or query.categories or query.questions):
            kinds = {"groups": sum(i.kind == "group" for i in items),
                     "categories": sum(i.kind == "category" for i in items),
                     "questions": sum(i.kind == "question" for i in items)}
    parts = [_pl(t, lang, f"r9t.explorer.n_{field}", n) for field, n in kinds.items() if n]
    what = ", ".join(parts) or _pl(t, lang, "r9t.explorer.n_questions", 0)
    items_state = _state_items(query, lens, project, admin)
    refine_url = _url(path, items_state + [("picker", "1")]) + "#dyn-panel"
    if r10 is None:
        return {"names": names, "summary": ", ".join(parts), "sentence": t("r9t.explorer.selected", what=what),
                "refine_url": refine_url, "show_as": None}
    ctx = r10["ctx"]
    names = [item.title for item in r10["items"]]
    scope = [t(f"r8d.role.{role}") for role in ctx.scope_roles]
    items = r10["items"]
    total = len(items)
    single_question = total == 1 and items[0].kind == "question"
    if single_question:
        asked = [role for role in T10.asked_roles(ctx, items[0].questions) if role in ctx.scope_roles]
        sentence = (t("r10t.sel.asked_to", what=what,
                      roles=T10._join_names([t(f"r8d.role.{r}") for r in asked], t))
                    if asked else t("r10t.sel.parts", parts=" · ".join([what] + [", ".join(scope)])))
    else:
        bits = [what]
        types = {item.type_key for item in items if item.type_key}
        if query.answer_type:
            bits.append(t("r10t.sel.answer_type", type=T10.type_label(query.answer_type, t)))
        elif len(types) == 1 and not next(iter(types)).endswith("mixed"):
            bits.append(T10.type_label(next(iter(types)), t))
        bits.append(", ".join(scope))
        sentence = t("r10t.sel.parts", parts=" · ".join(bit for bit in bits if bit))
    show_as = None
    if r10.get("show_as_available"):
        base = [(key, value) for key, value in items_state if key not in ("show_as", "one")]
        show_as = {"value": "one" if r10["one"] else "separate",
                   "separate_url": _url(path, base + [("show_as", "separate")]) + "#dyn-panel",
                   "one_url": _url(path, base + [("show_as", "one")]) + "#dyn-panel"}
    return {"names": names, "summary": ", ".join(parts), "sentence": sentence, "refine_url": refine_url,
            "show_as": show_as}


def _r10_urls(path: str, query: D.DynamicsQuery, lens: str, project: Campaign, admin: bool,
              request: Request, t) -> dict[str, Any]:
    """Fix-action links for empty states, the type chips and "On one chart" (plain GET links)."""
    base = _state_items(query, lens, project, admin)

    def without(*fields: str) -> list[tuple[str, Any]]:
        return [(key, value) for key, value in base if key not in fields]

    def with_roles(roles: list[str]) -> str:
        current = list(query.roles) or []
        merged = [role for role in T10.ROLES if role in current or role in roles] if current else []
        return _url(path, without("roles") + [("roles", role) for role in merged]) + "#dyn-panel"

    def with_type(value: str) -> str:
        return _url(path, without("type") + ([("type", value)] if value else [])) + "#dyn-panel"

    def with_period(value: str) -> str:
        return _url(path, without("period", "from", "to", "move") + [("period", value)]) + "#dyn-panel"

    def show_as(value: str, kind: str = "") -> str:
        items = without("show_as", "one") + [("show_as", value)]
        if kind:
            items.append(("one", kind))
        return _url(path, items) + "#dyn-panel"

    def with_view(item, view: str) -> str:
        key = T10._view_param(item)
        return _url(path, without(key) + [(key, view)]) + f"#chart-{item.ident.replace(':', '-')}"

    def with_periods(**sides: str) -> str:
        drop = []
        for side in sides:
            drop += [side, f"{side}_from", f"{side}_to"]
        return _url(path, without(*drop) + list(sides.items())) + "#dyn-panel"

    def link_url(item) -> str:
        return f"/admin/questions/{item.picked.id}/edit?link=1#link-similar"

    return {"with_roles": with_roles, "with_type": with_type, "with_period": with_period,
            "without_authors": _url(path, without("authors")) + "#dyn-panel",
            "refine": _url(path, base + [("picker", "1")]) + "#dyn-panel",
            "show_as": show_as, "with_view": with_view, "with_periods": with_periods, "link_url": link_url,
            "period_words": {"4_weeks": t("r9t.period.four_weeks"), "all": t("r9t.period.all"),
                             "questionnaire": t("r9t.period.questionnaire")}.get(query.period, "")}


def _lens_type_keys(project: Campaign, lens: str, questions=None) -> set[str]:
    """Answer types the lens can genuinely chart; unavailable chips are never offered."""
    allowed_kinds = {
        "overview": {"scale"},
        "heatmap": set(D.EVENT_HEATMAP_TYPES),
        "dose": {"scale", "number"},
    }.get(lens, set(D.CHART_TYPES))
    if questions is None:
        questions = D.project_questions(project)
    live = {stage.id for stage in D.live_stages(project)}
    return {T10.question_type_key(question) for question in questions
            if question.type in allowed_kinds and not question.hidden and question.stage_id in live}


def _r10_type_chips(counts: Mapping[str, int], project_counts: Mapping[str, int],
                    query: D.DynamicsQuery, lens: str, project: Campaign, admin: bool,
                    path: str, t, request: Request) -> dict[str, Any]:
    """Answer-type chips: the filter bar counts the selection, the picker counts the project."""
    base = [(key, value) for key, value in _state_items(query, lens, project, admin) if key != "type"]

    def chips(counts: Mapping[str, int], picker: bool) -> list[dict]:
        extra = [("picker", "1")] if picker else []
        out = [{"key": "", "label": t("r10t.type.all"), "count": None, "active": not query.answer_type,
                "url": _url(path, base + extra) + "#dyn-panel"}]
        for key in sorted(counts, key=T10.type_order):
            out.append({"key": key, "label": T10.type_label(key, t), "count": counts[key],
                        "active": key == query.answer_type,
                        "url": _url(path, base + [("type", key)] + extra) + "#dyn-panel"})
        return out

    total = sum(v for k, v in project_counts.items())
    return {"bar": chips(counts, False), "picker": chips(project_counts, True),
            "active": query.answer_type,
            "picker_note": (t("r10t.tree.showing_only", type=T10.type_label(query.answer_type, t),
                              n=project_counts.get(query.answer_type, 0), total=total)
                            if query.answer_type else ""),
            "note_template": t("r10t.tree.showing_only", type="%1", n="%2", total=total),
            "total": total}


def _r10_periods_label(a: dict, b: dict, t) -> str:
    starts = [p["start"] for p in (a, b) if p.get("start")]
    ends = [p["end"] for p in (a, b) if p.get("end")]
    if not starts:
        return ""
    start, end = min(starts), max(ends)
    text = datefmt.range_(start, end, t)
    # The status strip uses the short form without the year when both ends share it ("28 Sep–29 Nov").
    if start.year == end.year:
        text = text.replace(f" {end.year}", "")
    return text


READER_SIGNALS = 3


def _signal_roles(chart: Mapping[str, Any], records: list[D.AnswerRecord]) -> set[str]:
    """The roles a signal really draws on (a parent-only dose question is not "all 3 roles")."""
    keys = {str(series.get("key", "")) for series in chart.get("series", ())}
    roles = {key[5:] for key in keys if key.startswith("role:")}
    if roles:
        return roles
    if chart.get("number_chart"):
        return {row.role for row in records if row.kind == "number"
                and (row.unit_key or row.unit_label) in (chart.get("unit_key"), chart.get("unit_label"))}
    question_id = chart.get("question_id")
    if question_id:
        return {row.role for row in records if row.question_id == question_id}
    return set()


def _missed_submissions(rows) -> int:
    """Missed expected submissions: the status row of each respondent/questionnaire pair.

    Question sub-rows repeat the same missed event once per question, so summing every
    row counted one missed lesson fourteen times.  A week of a weekly questionnaire that was
    only answered after its catch-up counts as missed too, once (late answers do not count).
    """
    main: dict[tuple, dict] = {}
    for row in rows:
        key = (row.get("respondent_id"), row.get("stage_id"))
        if key not in main or row.get("row_kind") == "aggregate":
            main[key] = row
    return sum(tile.get("state") == "missed" or bool(tile.get("missed_week")) for row in main.values()
               for tiles in row.get("cells", {}).values() for tile in tiles)


def _tree(db: Session, project: Campaign, lang: str,
          stage_rank: Mapping[int, int] | None = None, *,
          questions=None) -> list[dict[str, Any]]:
    hierarchy = list(db.execute(select(QuestionCategory, QuestionGroup).outerjoin(
        QuestionGroup, QuestionGroup.category_id == QuestionCategory.id).where(
        QuestionCategory.project_id == project.id).order_by(QuestionCategory.position,
                                                              QuestionCategory.id,
                                                              QuestionGroup.position,
                                                              QuestionGroup.id)).all())
    categories = list(dict.fromkeys(row[0] for row in hierarchy))
    groups = list(dict.fromkeys(row[1] for row in hierarchy if row[1] is not None))
    questions = list(questions) if questions is not None else D.project_questions(project)

    def label(row) -> str:
        labels = getattr(row, "labels", None) or {}
        text = labels.get(lang) or labels.get("fr") or getattr(row, "key", "")
        code = getattr(row, "code", None)
        return f"{code} · {text}" if code else text

    stage_titles = {stage.id: C.stage_title(stage, lang) for stage in project.stages}
    role_rank = dict(stage_rank or {})
    # A linked row is labelled with its Teacher wording first, then Parent, then Student.
    questions = sorted(questions, key=lambda q: (role_rank.get(q.stage_id, 9), q.stage_id or 0,
                                                 q.position, q.id))

    def entries(rows) -> list[dict[str, Any]]:
        """Tree rows.  The same linked question asked in several questionnaires (one per role, each
        in its own wording) is ONE row: choosing it selects the linked set for every role.  Its label
        is the first wording; identical labels that are *not* linked keep separate rows named by
        their questionnaire."""
        merged: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = D._indicator_key(row)
            order = question_sort_key(row)
            item = merged.setdefault(key, {
                "id": row.id, "ids": [], "label": label(row), "source": "",
                "stage_id": row.stage_id, "link": key, "atype": T10.question_type_key(row),
                # Code order (A.1.2 before A.1.10; uncoded after); the same code in several
                # questionnaires keeps the Teacher → Parent → Student questionnaire order.
                "_order": (order[0], order[1], role_rank.get(row.stage_id, 9), row.stage_id or 0,
                           order[2], order[3])})
            item["ids"].append(row.id)
        items = sorted(merged.values(), key=lambda item: item.pop("_order"))
        texts = [item["label"] for item in items]
        for item in items:
            item["question_count"] = len(item["ids"])
            if texts.count(item["label"]) > 1:
                item["source"] = stage_titles.get(item["stage_id"], "")
        return items

    def chartable(question) -> bool:
        return question.type in D.CHART_TYPES and not question.hidden

    groups_by_category: dict[int, list[dict]] = {}
    for group in groups:
        rows = entries([question for question in questions if question.group_id == group.id
                        and chartable(question)])
        groups_by_category.setdefault(group.category_id, []).append({
            "id": group.id, "label": label(group), "count": len(rows), "questions": rows,
        })
    tree = []
    for category in categories:
        direct = entries([question for question in questions
                          if question.category_id == category.id and question.group_id is None
                          and chartable(question)])
        category_groups = groups_by_category.get(category.id, [])
        links = {row["link"] for row in direct} | {row["link"] for group in category_groups
                                                   for row in group["questions"]}
        tree.append({"id": category.id, "label": label(category), "count": len(links),
                     "groups": category_groups, "questions": direct})
    unplaced = entries([question for question in questions if question.category_id is None
                        and chartable(question)])
    if unplaced:
        # Questions outside every category: one "Without category" node (R10 sheet 21a).
        tree.insert(0, {"id": None, "label": {"en": "Without category", "fr": "Sans catégorie",
                                                "lt": "Be kategorijos"}.get(lang, "Without category"),
                        "count": len(unplaced), "groups": [], "questions": unplaced})
    return tree


def _mark_tree(tree: list[dict], query: D.DynamicsQuery, lens: str = "", *,
               everything: bool = False) -> dict[str, Any]:
    """Tick state of every tree row and node for the current selection (Fix 11, approved rule):
    a question row is ticked when the selection includes it; a group or category is ticked when all
    its questions are, indeterminate ("mixed") when some are and unticked when none are.

    Over time: every selected question, group and category is its own card, so a row is ticked
    when it, its group or its category is selected (nothing explicit + an answer type = the whole
    project).  Elsewhere the tree narrows: category AND group AND question.

    Returns the picker summary using the same question-count semantics as the cards."""
    picked = set(query.questions)
    explicit = bool(query.categories or query.groups or query.questions)
    on_count = total = 0
    all_on = True

    def active(row: dict) -> bool:
        return not query.answer_type or row["atype"] == query.answer_type

    def row_on(row: dict, category_id, group_id) -> bool:
        if not active(row):
            return False
        ids = set(row["ids"])
        if everything:
            return True
        if lens == "time":
            if not explicit:
                # Legacy links can select the Over-time view through ``compare`` without a
                # Round-9 ``lens`` parameter.  They chart the whole project, so their picker
                # must submit that same all-question selection rather than an empty tree.
                return True
            return bool(ids & picked) or (group_id is not None and group_id in query.groups) or (
                category_id is not None and category_id in query.categories)
        return ((not query.categories or category_id in query.categories)
                and (not query.groups or group_id in query.groups)
                and (not picked or bool(ids & picked)))

    def state(rows: list[dict]) -> str:
        rows = [row for row in rows if active(row)]
        ticked = sum(row["on"] for row in rows)
        return "on" if rows and ticked == len(rows) else "mixed" if ticked else "off"

    for category in tree:
        rows = list(category["questions"])
        for row in category["questions"]:
            row["picked"] = bool(picked & set(row["ids"]))
            row["on"] = row_on(row, category["id"], None)
            row["via_parent"] = bool(row["on"] and category["id"] in query.categories)
        for group in category["groups"]:
            for row in group["questions"]:
                row["picked"] = bool(picked & set(row["ids"]))
                row["on"] = row_on(row, category["id"], group["id"])
                row["via_parent"] = bool(row["on"] and (group["id"] in query.groups or
                                                         category["id"] in query.categories))
            group["state"] = state(group["questions"])
            group["any_picked"] = any(row["picked"] for row in group["questions"])
            group["visible_count"] = sum(row["question_count"] for row in group["questions"] if active(row))
            rows.extend(group["questions"])
        category["state"] = state(rows)
        category["any_picked"] = any(row["picked"] for row in rows)
        category["visible_count"] = sum(row["question_count"] for row in rows if active(row))
        active_rows = [row for row in rows if active(row)]
        on_count += sum((row["question_count"] if row["via_parent"] else 1)
                        for row in active_rows if row["on"])
        total += sum(row["question_count"] for row in active_rows)
        if active_rows:
            all_on = all_on and all(row["on"] for row in active_rows)
    return {"on": on_count, "total": total, "all": all_on and total > 0}


def _tree_type_counts(tree: list[dict], query: D.DynamicsQuery) -> dict[str, int]:
    """Question counts per type from the already-loaded picker tree.

    Parent identities count every questionnaire wording represented by their card; an
    explicitly selected linked row is one question card.  Keeping this calculation on the
    loaded tree avoids re-querying categories and groups twice on every non-explorer lens.
    """
    if query.empty_selection:
        return {}
    counts: dict[str, int] = defaultdict(int)
    explicit = bool(query.categories or query.groups or query.questions)
    picked = set(query.questions)
    for category in tree:
        direct = list(category["questions"])
        grouped = [(group, list(group["questions"])) for group in category["groups"]]
        all_rows = direct + [row for _group, rows in grouped for row in rows]
        if not explicit:
            for row in all_rows:
                counts[row["atype"]] += row["question_count"]
            continue
        if category["id"] in query.categories:
            for row in all_rows:
                counts[row["atype"]] += row["question_count"]
        for group, rows in grouped:
            if group["id"] in query.groups:
                for row in rows:
                    counts[row["atype"]] += row["question_count"]
        for row in all_rows:
            if picked.intersection(row["ids"]):
                counts[row["atype"]] += 1
    return dict(counts)


def _picker_label(summary: Mapping[str, int], t, lang: str) -> str:
    """The question picker toggle counts questions: "All questions", "12 questions", "1 question"."""
    if summary.get("all"):
        return t("r9t.all_questions")
    return _pl(t, lang, "r9t.n_questions", summary["on"])


def _tree_selection(tree: list[dict], request: Request, query: D.DynamicsQuery, lens: str,
                    project: Campaign) -> D.DynamicsQuery:
    """The selection a submitted question tree stands for (Fix 11).

    Question rows are the truth; a parent box only changes them when it changed: without
    JavaScript the tree also submits which parents were rendered ticked (``tree_was``), so a
    parent ticked now and not before ticks all its questions, a parent unticked now and ticked
    before unticks them (with JavaScript the boxes cascade live and ``tree_was`` is disabled).

    Over time: a fully ticked category is one card, else a fully ticked group is one card, else
    each ticked question.  Other lenses narrow (category AND group), so the selection becomes the
    one filter that means exactly the ticked questions."""
    params = request.query_params
    now_cats = set(params.getlist("categories")) | set(params.getlist("cat"))
    now_groups = set(params.getlist("groups")) | set(params.getlist("grp"))
    now_rows = set(params.getlist("questions")) | set(params.getlist("question"))
    was = set(params.getlist("tree_was"))
    selected_before = set(params.getlist("tree_selected"))
    explicit_parent = set(params.getlist("tree_explicit"))
    on: dict[int, bool] = {}

    def active(row: dict) -> bool:
        return not query.answer_type or row["atype"] == query.answer_type

    def cascade(rows: list[dict], key: str, now: bool) -> None:
        rows = [row for row in rows if active(row)]
        if now and key not in was:
            on.update((id(row), True) for row in rows)
        elif not now and key in was:
            on.update((id(row), False) for row in rows)

    for category in tree:
        rows = list(category["questions"]) + [row for group in category["groups"]
                                              for row in group["questions"]]
        for row in rows:
            on[id(row)] = active(row) and str(row["id"]) in now_rows
        cascade(rows, f"c{category['id']}", str(category["id"]) in now_cats)
        for group in category["groups"]:
            cascade(group["questions"], f"g{group['id']}", str(group["id"]) in now_groups)
    active_rows = [row for category in tree
                   for row in list(category["questions"]) +
                   [row for group in category["groups"] for row in group["questions"]]
                   if active(row)]
    any_on = any(on[id(row)] for row in active_rows)
    every = bool(active_rows) and all(on[id(row)] for row in active_rows)
    categories: list[int] = []
    groups: list[int] = []
    rows_on: list[dict] = []
    for category in tree:
        rows = list(category["questions"]) + [row for group in category["groups"]
                                              for row in group["questions"]]
        visible = [row for row in rows if active(row)]
        cat_key = f"c{category['id']}"
        category_identity = (cat_key in explicit_parent or cat_key in selected_before or
                             (str(category["id"]) in now_cats and cat_key not in was))
        if (category["id"] is not None and visible and all(on[id(row)] for row in visible)
                and category_identity):
            categories.append(category["id"])
            continue
        for group in category["groups"]:
            visible_group = [row for row in group["questions"] if active(row)]
            if visible_group and all(on[id(row)] for row in visible_group):
                groups.append(group["id"])
            else:
                rows_on.extend(row for row in visible_group if on[id(row)])
        rows_on.extend(row for row in category["questions"] if active(row) and on[id(row)])
    questions: list[int] = [row["id"] for row in rows_on]
    if lens != "time":
        if every or not any_on:
            categories, groups, questions = [], [], []
        elif not rows_on and not groups:
            pass  # whole categories: the category filter
        elif not rows_on and all(not category["questions"] for category in tree
                                 if category["id"] in categories):
            # Whole groups (a whole category is all its groups): the group filter.
            groups += [group["id"] for category in tree if category["id"] in categories
                       for group in category["groups"] if group["questions"]]
            categories = []
        else:
            categories, groups = [], []
            questions = [qid for category in tree
                         for row in list(category["questions"]) + [r for g in category["groups"]
                                                                   for r in g["questions"]]
                         if on[id(row)] for qid in row["ids"]]
    by_id = {question.id: question for question in D.project_questions(project)}
    questions = list(dict.fromkeys(qid for qid in questions if qid in by_id))
    return replace(query, categories=tuple(categories), groups=tuple(groups), questions=tuple(questions),
                   question_keys=tuple(dict.fromkeys(D._indicator_key(by_id[qid]) for qid in questions)),
                   empty_selection=not any_on)


def _url(path: str, items: list[tuple[str, Any]]) -> str:
    clean = [(key, str(value)) for key, value in items if value not in (None, "")]
    return path + (f"?{urlencode(clean, doseq=True)}" if clean else "")


def _state_items(query: D.DynamicsQuery, lens: str, project: Campaign, admin: bool) -> list[tuple[str, Any]]:
    items: list[tuple[str, Any]] = [] if admin else [("project", project.id)]
    items.append(("lens", lens))
    for key, value in query.params().items():
        if isinstance(value, list):
            items.extend((key, item) for item in value)
        else:
            items.append((key, value))
    return items


HIERARCHY_CHIP_LIMIT = 4


def _chips(query: D.DynamicsQuery, options: Mapping[str, list[dict]], lens: str,
           project: Campaign, admin: bool, path: str, t,
           shown_roles: list[str] | None = None) -> list[dict[str, str]]:
    base = _state_items(query, lens, project, admin)
    chips: list[dict[str, str]] = []

    def add(field: str, label: str, replacement: list[Any]):
        items = [(key, item) for key, item in base if key != field]
        items.extend((field, item) for item in replacement)
        chips.append({"field": field, "label": label, "url": _url(path, items)})

    hierarchy = [(field, option) for field in ("groups", "categories", "questions")
                 for option in options.get(field, ())
                 if option["value"] in set(getattr(query, field))]
    if len(hierarchy) > HIERARCHY_CHIP_LIMIT:
        # A long explicit selection is one summary chip, not a wall of chips.
        items = [(key, item) for key, item in base
                 if key not in ("categories", "groups", "questions")]
        chips.append({"field": "hierarchy",
                      "label": t("r9t.chip.selected_items", n=len(hierarchy)),
                      "url": _url(path, items)})
    else:
        for field, option in hierarchy:
            # "A · Learning … › A.1 · Attention" → the chip names the group itself.
            label = option["label"].rsplit(" › ", 1)[-1]
            add(field, label,
                [value for value in getattr(query, field) if value != option["value"]])
    available_roles = [item["value"] for item in options.get("roles", ())]
    effective_roles = list(query.roles) if query.roles else available_roles
    if shown_roles is not None:
        # The Dose lens charts only the matched role; its chip names that role alone.
        effective_roles = list(shown_roles)
    role_labels = {item["value"]: item["label"] for item in options.get("roles", ())}
    # A chosen respondent is narrower than the role list: show the respondent chip
    # instead of every (unchosen) role.
    for role in ([] if query.authors and not query.roles else effective_roles):
        add("roles", role_labels.get(role, role.title()),
            [value for value in effective_roles if value != role])
    author_labels = {str(item["value"]): item["label"] for item in options.get("authors", ())}
    for author in query.authors:
        add("authors", author_labels.get(str(author), str(author)),
            [value for value in query.authors if value != author])
    period_labels = {
        "this_week": t("r9t.period.this_week"), "4_weeks": t("r9t.period.four_weeks"),
        "questionnaire": t("r9t.period.questionnaire"), "all": t("r9t.period.all"),
        "custom": t("r9t.period.custom"),
    }
    items = [(key, item) for key, item in base if key not in ("period", "current_period")]
    items.append(("period", "all"))
    chips.append({"field": "period", "label": period_labels.get(query.period, query.period),
                  "url": _url(path, items)})
    return chips


def _lens_links(path: str, project: Campaign, admin: bool) -> list[dict[str, str]]:
    prefix = [] if admin else [("project", project.id)]
    configs = [
        ("overview", [("period", "4_weeks"), ("compare", "questionnaire")]),
        ("roles", [("period", "4_weeks"), ("compare", "role")]),
        # No compare here: the Over-time "Lines: Roles/Subjects" choice persists per session.
        ("time", [("period", "4_weeks")]),
        ("heatmap", [("period", "4_weeks"), ("view_as", "heatmap"), ("step", "week")]),
        ("dose", [("period", "4_weeks")]),
    ]
    return [{"key": key, "url": _url(path, prefix + [("lens", key)] + params)}
            for key, params in configs]


def _chart_meta(chart: dict, records: list[D.AnswerRecord], roles: list[str], t) -> None:
    sources = [band.get("label", "") for band in chart.get("questionnaire_sources", ())]
    count = sum(point.get("n", 0) for series in chart.get("series", ())
                for point in series.get("points", ()))
    chart["r9_meta"] = {
        "sources": ", ".join(source for source in sources if source) or t("r9t.sources.current"),
        "roles": ", ".join(roles) or t("r9t.roles.none"),
        "answers": count if count else len(records),
        "direction": chart.get("direction_rule") or t("r9t.direction.higher"),
    }


PRESENTATION_SESSION_KEY = "r9t_presentation"
PRESENTATION_LIMIT = 60  # per project; the session is a signed cookie, keep it small


def _remember_presentation(request: Request, project: Campaign, lens: str | None,
                           query: D.DynamicsQuery) -> dict[str, str]:
    """Store this request's explicit chart presentation choices in the session (per project)
    and return the project's remembered choices.  Only values the strict URL parser accepted
    (``query``) are stored.  A new session starts with the defaults."""
    store = dict(request.session.get(PRESENTATION_SESSION_KEY) or {})
    mine = dict(store.get(str(project.id)) or {})
    explicit = set(request.query_params.keys())
    chosen: dict[str, str] = {}
    for qid, value in query.chart_types:
        if f"type[{qid}]" in explicit:
            chosen[f"type[{qid}]"] = value
    for chart_id, value in query.aggregate_chart_types:
        if f"atype[{chart_id}]" in explicit:
            chosen[f"atype[{chart_id}]"] = value
    for item_id, value in query.aggregate_views:
        if f"aview[{item_id}]" in explicit:
            chosen[f"aview[{item_id}]"] = value
    for item_id, value in query.item_value_modes:
        if f"vmode[{item_id}]" in explicit:
            chosen[f"vmode[{item_id}]"] = value
    for qid, value in query.matrix_row_modes:
        if f"mrow[{qid}]" in explicit:
            chosen[f"mrow[{qid}]"] = value
    for item_id, value in query.item_line_modes:
        if f"lines[{item_id}]" in explicit:
            chosen[f"lines[{item_id}]"] = value
    if "spread" in explicit:
        chosen["spread"] = "1" if query.spread else "0"
    if "weekly" in explicit:
        chosen["weekly"] = query.weekly_view
    if "show_as" in explicit:
        chosen["show_as"] = query.show_as
    if "value_mode" in explicit:
        chosen["value_mode"] = query.value_mode
    if "compare" in explicit and lens == "time" and query.compare in ("role", "subject", "combined"):
        chosen["compare"] = query.compare
    if request.query_params.get("dose_mode") in ("direction", "actual", "wellbeing"):
        chosen["dose_mode"] = request.query_params["dose_mode"]
    changed = False
    for key, value in chosen.items():
        if mine.get(key) != value:
            mine.pop(key, None)
            mine[key] = value
            changed = True
    if changed:
        while len(mine) > PRESENTATION_LIMIT:
            mine.pop(next(iter(mine)))
        store[str(project.id)] = mine
        request.session[PRESENTATION_SESSION_KEY] = store
    return mine


def _apply_presentation(query: D.DynamicsQuery, request: Request, project: Campaign,
                        remembered: Mapping[str, str], lens: str | None) -> D.DynamicsQuery:
    """Fill presentation choices the URL does not state from the session (URL wins)."""
    explicit = set(request.query_params.keys())
    types, atypes = dict(query.chart_types), dict(query.aggregate_chart_types)
    aviews = dict(query.aggregate_views)
    vmodes = dict(query.item_value_modes)
    mrows = dict(query.matrix_row_modes)
    line_modes = dict(query.item_line_modes)
    changes: dict[str, Any] = {}
    for key, value in remembered.items():
        if key in explicit:
            continue
        if key.startswith("type["):
            types.setdefault(int(key[5:-1]), value)
        elif key.startswith("atype["):
            atypes.setdefault(key[6:-1], value)
        elif key.startswith("aview["):
            aviews.setdefault(key[6:-1], value)
        elif key.startswith("vmode["):
            vmodes.setdefault(key[6:-1], value)
        elif key.startswith("mrow["):
            mrows.setdefault(int(key[5:-1]), value)
        elif key.startswith("lines["):
            line_modes.setdefault(key[6:-1], value)
        elif key == "spread":
            changes["spread"] = value != "0"
        elif key == "weekly":
            changes["weekly_view"] = value if value in D.WEEKLY_VIEWS else "days"
        elif key == "show_as" and "show_as" not in explicit and "one" not in explicit:
            changes["show_as"] = value if value in ("one", "separate") else "separate"
        elif key == "value_mode":
            changes["value_mode"] = value
        elif key == "compare" and lens == "time":
            changes["compare"] = value
    changes["chart_types"] = tuple(types.items())
    changes["aggregate_chart_types"] = tuple(atypes.items())
    changes["aggregate_views"] = tuple(aviews.items())
    changes["item_value_modes"] = tuple((key, value) for key, value in vmodes.items() if value in D.VALUE_MODES)
    changes["matrix_row_modes"] = tuple(mrows.items())
    changes["item_line_modes"] = tuple((key, value) for key, value in line_modes.items()
                                       if value in ("role", "subject", "combined"))
    return replace(query, **changes)


def _form_state(request: Request, lens: str, project: Campaign, admin: bool) -> list[tuple[str, str]]:
    """Every state parameter of the current page (lens, filters, view, open chart, chart page …)
    for the per-chart forms; each form drops only the setting it changes."""
    items = [(key, value) for key, value in request.query_params.multi_items()
             if key not in ("lens", "project")]
    head = [] if admin else [("project", str(project.id))]
    return head + [("lens", lens)] + items


def _anchor(chart: Mapping[str, Any]) -> str:
    """The element id ``dyn/_charts.html`` gives a chart card."""
    return f"chart-{chart['question_id']}" if chart.get("question_id") else str(chart.get("id", ""))


def _view_model(request: Request, db: Session, project: Campaign, user, *, admin: bool,
                paginate: bool = True) -> dict[str, Any]:
    lang, t = request_lang(request), request.app.state.ctx.t_for(request)
    path = f"/admin/projects/{project.id}/charts" if admin else "/reader/charts"
    views = D.visible_views(db, project.id, user.email, lang)
    _owner_labels(db, views, user.email, t, lang)
    # The curated project default is the reader's landing result.  Project admins keep the
    # five guided entry cards so they can choose an analysis lens deliberately.
    project_default = None if admin else D.default_view(db, project.id)
    query, selected, modified = D.query_from_saved_view(
        request.query_params, project, views, project_default)
    member = access.membership(db, project.id, user.email)
    viewer_role = "admin" if admin else member.role if member is not None else user.role
    if viewer_role == TEACHER and query.view_as == "gap":
        query = replace(query, view_as="over_time",
                        chart_types=tuple(item for item in query.chart_types if item[1] != "gap"))
    raw_lens = (request.query_params.get("lens") or
                (str((selected.params or {}).get("lens")) if selected is not None
                 and (selected.params or {}).get("lens") else None))
    has_analysis_state = any(key in request.query_params for key in D.DYNAMICS_SETTING_KEYS)
    # Chart presentation choices (type, value mode, lines, dose mode) persist for the session.
    presentation = _remember_presentation(request, project, raw_lens, query)
    if selected is None:
        query = _apply_presentation(query, request, project, presentation, raw_lens)
    lens = raw_lens or (
        "heatmap" if query.view_as == "heatmap" else "roles" if query.compare == "role" else
        "time" if has_analysis_state or query.categories or query.groups or query.questions else "overview")
    project_questions = D.project_questions(project)
    lens_types = _lens_type_keys(project, lens, project_questions)
    if query.answer_type and query.answer_type not in lens_types:
        query = replace(query, answer_type="")
    # Round 9 starts at four weeks. An explicitly opened saved analysis or an
    # explicit period is authoritative and may intentionally restore another range.
    if request.query_params.get("view") is None and not any(
            key in request.query_params for key in ("period", "current_period", "from", "to")):
        query = replace(query, period="4_weeks")
    if request.query_params.get("manage"):
        return {
            "project": project, "project_name": C.campaign_name(project, lang), "admin": admin,
            "chart_admin": admin, "viewer_role": viewer_role,
            "dyn": {"charts": [], "timeline_charts": [], "snapshot_charts": []}, "dq": query,
            "filter_options": {}, "tree": [], "saved_views": views, "selected_view": selected,
            "view_modified": modified, "unrestored": [], "lens": lens,
            "lens_links": _lens_links(path, project, admin), "entry": False,
            "status": "", "status_count": 0, "status_reason": "", "chips": [],
            "base_items": [], "trends_path": path, "reader": not admin,
        }
    broad = replace(query, compare="role", subjects=(), roles=(), questionnaires=(), authors=(), moments=(),
                    weekdays=(), categories=(), groups=(), questions=(), schedule_times=(),
                    time_of_day=(), answer_type="", empty_selection=False)
    broad_records = D.answer_records(
        db, project, broad, request.app.state.settings.tz, lang, t,
        viewer_email=user.email, viewer_role=viewer_role, viewer_is_admin=admin)
    D.prime_live_stages(project, {row.stage_id for row in broad_records})
    options = D.filter_options(broad_records, project, lang, t)
    options["before_after"] = D.before_after_options(db, project, lang, t)
    # In the Over-time lens every selected group/category is its own chart card, so
    # "every group" is an explicit, meaningful selection (one card per group) rather
    # than "no filter".  A single respondent is likewise an explicit refinement.
    keep = {"authors"} | ({"categories", "groups"} if lens == "time" else set())
    query = D.normalize_full_selection(
        query, {key: value for key, value in options.items() if key not in keep})
    # Linked rows read Teacher wording first: rank each questionnaire by the roles that answer it.
    stage_rank: dict[int, int] = {}
    for stage_id, role in {(row.stage_id, row.role) for row in broad_records}:
        stage_rank[stage_id] = min(stage_rank.get(stage_id, 9), D.ROLE_ORDER.get(role, 9))
    tree = _tree(db, project, lang, stage_rank, questions=project_questions)
    if request.query_params.get("tree") == "1":
        query = _tree_selection(tree, request, query, lens, project)
    if lens != "time":
        query = _drop_implied_tree_selection(query, tree)
    if raw_lens:
        query = _lens_query(query, lens, options)
    # The tree shows the selection the charts use; "Reset" without JavaScript shows it all ticked.
    tree_reset = request.query_params.get("tree_reset") == "1"
    picker_query = (replace(query, categories=(), groups=(), questions=(), answer_type="", roles=(),
                            authors=(), period="4_weeks") if tree_reset else query)
    picker_summary = _mark_tree(tree, picker_query, lens, everything=tree_reset)
    records = D._filter_records(broad_records, query)
    r10 = None
    if (admin and lens == "time" and query.compare in ("role", "subject", "combined")
            and query.view_as in ("over_time", "gap", "before_after")):
        # Round 10 explorer: one card per selected question (its linked set), group or category.
        role_values = [item["value"] for item in options.get("roles", ())]
        scope_roles = [role for role in T10.ROLES if role in (list(query.roles) or role_values)]
        if query.authors and not query.roles:
            scope_roles = [TEACHER]
        r10 = T10.explorer(
            db, project, query, broad_records, request.app.state.ctx.today(),
            request.app.state.settings.tz, lang, t, scope_roles=scope_roles,
            urls=_r10_urls(path, query, lens, project, admin, request, t),
            viewer_teacher=viewer_role == TEACHER, open_id=request.query_params.get("open"))
        dyn = r10
    else:
        dyn = D.build_charts(
            db, project, query, records, request.app.state.ctx.today(), request.app.state.settings.tz,
            lang, t, allow_gap=viewer_role != TEACHER, viewer_email=user.email,
            viewer_role=viewer_role, viewer_is_admin=admin)
    if lens == "dose":
        unrefined = replace(query, categories=(), groups=(), questions=(), question_keys=(),
                            answer_type="", empty_selection=False)
        wellbeing_records = records
        if query.answer_type == "number":
            wellbeing_records = D._filter_records(
                broad_records, replace(query, answer_type="", empty_selection=False))
        direction = D.build_dose_wellbeing_chart(
            D._filter_records(broad_records, unrefined), dyn["slots"], query, lang, t,
            mode=request.query_params.get("dose_mode") or presentation.get("dose_mode") or "direction",
            wellbeing_records=wellbeing_records)
        dyn["charts"] = [direction] if direction is not None else []
        dyn["timeline_charts"], dyn["snapshot_charts"] = list(dyn["charts"]), []
    overview_cards = (_overview_cards(project, records, dyn, lang, t)
                      if admin and lens == "overview" and not query.empty_selection else [])
    if admin and lens == "overview" and raw_lens == "overview":
        dyn["charts"] = []
        dyn["timeline_charts"], dyn["snapshot_charts"] = [], []
    opened = None
    open_id = request.query_params.get("open")
    page_items = [(key, value) for key, value in request.query_params.multi_items()
                  if key not in ("open", "chart_page")]
    if open_id and paginate:
        # "Open chart" shows one card of a multi-chart result in full (KPI tiles,
        # value/lines switches, numbers) with a way back to the page it came from.
        all_charts = list(dyn.get("charts") or [])
        index = next((i for i, chart in enumerate(all_charts) if chart.get("id") == open_id), None)
        if index is not None:
            page = index // D.CHART_PAGE_SIZE + 1
            opened = {"n": index + 1, "total": len(all_charts),
                      "back_url": _url(path, page_items + ([("chart_page", page)] if page > 1 else []))
                      + "#" + _anchor(all_charts[index])}
            dyn["charts"] = [all_charts[index]]
            dyn["timeline_charts"] = [chart for chart in dyn["charts"] if not chart.get("snapshot")]
            dyn["snapshot_charts"] = [chart for chart in dyn["charts"] if chart.get("snapshot")]
    if paginate and admin and (lens != "overview" or raw_lens != "overview"):
        dyn = D.paginate_charts(dyn, request.query_params, path)
    pager = None
    if paginate and not opened and dyn.get("charts_total", 0) > len(dyn.get("charts") or ()):
        page = dyn.get("charts_page", 1)
        pager = {"from": dyn["charts_shown_from"], "to": dyn["charts_shown_to"],
                 "total": dyn["charts_total"], "page": page,
                 "prev_url": (_url(path, page_items + ([("chart_page", page - 1)] if page > 2 else []))
                              + "#chart-more") if page > 1 else None,
                 "prev_n": D.CHART_PAGE_SIZE,
                 "next_url": dyn["charts_more"]["url"] if dyn.get("charts_more") else None,
                 "next_n": dyn["charts_more"]["next"] if dyn.get("charts_more") else 0}
    for chart in dyn.get("charts") or ():
        if chart.get("id"):
            chart["r9_open_url"] = _url(path, page_items + [("open", chart["id"])])
    role_labels = {item["value"]: item["label"] for item in options.get("roles", ())}
    effective_roles = (list(query.roles) if query.roles else
                       [TEACHER] if query.compare in ("subject", "teacher") else
                       list(role_labels))
    if query.authors and not query.roles:
        effective_roles = [role for role in role_labels if role == TEACHER] or [TEACHER]
    if lens == "dose" and dyn.get("charts"):
        effective_roles = [dyn["charts"][0]["matched_role"]]
    rendered_roles = [role_labels.get(role, role.title()) for role in effective_roles]
    author_labels = {str(item["value"]): item["label"] for item in options.get("authors", ())}
    chosen_authors = [author_labels.get(str(author), str(author)) for author in query.authors]
    if lens == "heatmap" and len(chosen_authors) == 1:
        # One chosen respondent: the card names that person (mockup dyn-15).
        person = chosen_authors[0].split(" · ", 1)[0]
        for chart in dyn.get("charts", ()):
            if chart.get("kind") == "event_heatmap":
                chart["title"] = t("r9t.heat.person_title", name=person)
    for chart in dyn.get("charts", ()):
        if chart.get("type_form_params") is not None:
            chart["type_form_params"] = [item for item in chart["type_form_params"]
                                         if item.get("name") != "lens"] + [
                                             {"name": "lens", "values": [lens]}]
        _chart_meta(chart, records, rendered_roles, t)
    entry = bool(admin and selected is None and not any(
        key in request.query_params for key in D.DYNAMICS_SETTING_KEYS | {"lens", "view"}))
    if entry:
        pager = None
    chart_count = (5 if entry else len(overview_cards) if admin and lens == "overview" and raw_lens == "overview"
                   else dyn.get("charts_total", len(dyn.get("charts", ()))) )
    status_roles = " · ".join([", ".join(rendered_roles) or t("r9t.roles.none")] + chosen_authors)
    periods_only = bool(r10 and r10["charts"] and all(card.get("type") == "before_after"
                                                       for card in r10["charts"]))
    period = {"4_weeks": t("r9t.period.four_weeks"), "this_week": t("r9t.period.this_week"),
              "all": t("r9t.period.all"), "questionnaire": t("r9t.period.questionnaire"),
              "custom": dyn["window"].label}.get(query.period, dyn["window"].label)
    if periods_only:
        first_card = r10["charts"][0]
        period = _r10_periods_label(first_card["a"], first_card["b"], t)
    selection_type_counts = (dict(r10["type_counts"]) if r10 else
                             _tree_type_counts(tree, query))
    project_type_counts = (dict(r10["project_type_counts"]) if r10 else
                           _tree_type_counts(tree, replace(
                               query, categories=(), groups=(), questions=(), question_keys=(),
                               empty_selection=False)))
    selection_type_counts = {key: value for key, value in selection_type_counts.items()
                             if key in lens_types}
    project_type_counts = {key: value for key, value in project_type_counts.items()
                           if key in lens_types}
    if query.answer_type and query.answer_type in lens_types:
        selection_type_counts.setdefault(query.answer_type, 0)
        project_type_counts.setdefault(query.answer_type, 0)
    type_chips = (_r10_type_chips(selection_type_counts, project_type_counts, query, lens,
                                  project, admin, path, t, request) if admin else None)
    model = {
        "project": project, "project_name": C.campaign_name(project, lang), "admin": admin,
        "chart_admin": admin, "viewer_role": viewer_role, "dyn": dyn, "dq": query,
        "filter_options": options, "tree": tree, "saved_views": views,
        "selected_view": selected, "view_modified": modified,
        "unrestored": D.unrestored_saved_items(selected, project, options),
        "lens": "" if entry else lens, "lens_links": _lens_links(path, project, admin), "entry": entry,
        "status": _pl(t, lang, "r9t.status", chart_count, roles=status_roles, period=period),
        "pl": lambda key, n, **kw: _pl(t, lang, key, n, **kw),
        "status_count": chart_count,
        "status_reason": (t("r9t.reason.overview") if entry else
                          t("r10t.reason.one") if r10 is not None and r10["one"] and chart_count == 1 else
                          t("r9t.dose.matched_reason", roles=status_roles)
                          if lens == "dose" and dyn.get("charts") else
                          t("r9t.reason.heatmap_respondent")
                          if lens == "heatmap" and query.authors else
                          t(f"r9t.reason.{lens}")),
        "chips": [chip for chip in _chips(query, options, lens, project, admin, path, t,
                                          shown_roles=(effective_roles if lens == "dose" and dyn.get("charts")
                                                       else None))
                  if not (periods_only and chip["field"] == "period")],
        "base_items": _state_items(query, lens, project, admin), "trends_path": path,
        "reader": not admin, "overview_cards": overview_cards,
        "opened": opened, "pager": pager,
        "form_state": _form_state(request, lens, project, admin),
        "explorer_selection": _explorer_selection(query, options, lens, project, admin, path, t, lang,
                                                  r10=r10, request=request),
        "r10": r10,
        "r10_types": type_chips,
        "r10_tree": (T10.tree_annotations(r10["sets"], r10["ctx"]) if r10 else {}),
        "picker_open": request.query_params.get("picker") == "1" or tree_reset or query.empty_selection,
        "pq": picker_query, "tree_reset": tree_reset,
        "picker_label": _picker_label(picker_summary, t, lang),
        "picker_reset_url": _url(path, [(key, value) for key, value in request.query_params.multi_items()
                                        if key not in ("picker", "tree_reset")]
                                 + [("picker", "1"), ("tree_reset", "1")]) + "#dyn-panel",
        "pinned_lenses": {str((view.params or {}).get("lens", ""))
                           for view in views if (view.params or {}).get("_pinned")},
    }
    if not admin:
        model["reader_summary"] = _reader_summary(
            project, query, broad_records, dyn, db, request, lang, t, viewer_role, user,
            scope_roles=effective_roles)
        summary = model["reader_summary"]
        model["status"] = (_pl(t, lang, "r9t.reader.status_all", len(summary["signals"]),
                               roles=status_roles, period=period)
                           if len(summary["signals"]) == summary["signals_total"] else
                           t("r9t.reader.status_part", n=len(summary["signals"]),
                             total=summary["signals_total"], roles=status_roles, period=period))
        model["reader_scope_chips"] = [chip for chip in model["chips"]
                                       if chip["field"] == "roles"]
        model["reader_filters_url"] = _url(path, _state_items(
            query, lens, project, admin) + [("filters", "1")]) + "#reader-filters"
    return model


def _render(request: Request, user, model: dict[str, Any]):
    """Reuse one shared navigation model instead of rebuilding it in layout blocks."""
    nav_builder = request.app.state.templates.env.globals.get("r7_nav_context")
    if nav_builder is not None:
        nav7 = nav_builder(request, user)
        model["nav7"] = nav7
        model["r7_nav_context"] = lambda _request, _user: nav7
    return request.app.state.ctx.render(request, "trends9/page.html", model)


@router.get("/admin/projects/{cid}/charts", name="r9_project_trends")
def project_trends(request: Request, cid: int, user=Depends(_user), db: Session = Depends(_db)):
    project = _project(request, db, user, cid, admin=True)
    return _render(request, user, _view_model(request, db, project, user, admin=True))


@router.get("/reader/charts", name="r9_reader_trends")
def reader_trends(request: Request, user=Depends(_user), db: Session = Depends(_db)):
    raw_project = request.query_params.get("project") or request.query_params.get("campaign")
    if raw_project is None:
        accessible_ids = sorted(project_id for project_id in
                                access.visible_project_ids(db, user.email)
                                if D.has_chart_access(db, project_id, user.email))
        if not accessible_ids:
            raise request.app.state.ctx.Denied("charts_required")
        if len(accessible_ids) > 1:
            return request.app.state.ctx.redirect("/projects")
        project = _project(request, db, user, accessible_ids[0], admin=False)
    else:
        project = _project(request, db, user, None, admin=False)
    return _render(request, user, _view_model(request, db, project, user, admin=False))


@router.get("/projects/{cid}/dynamics.csv")
def trends_csv(request: Request, cid: int, user=Depends(_user), db: Session = Depends(_db)):
    is_admin = access.can_manage_project(db, cid, user.email)
    project = _project(request, db, user, cid, admin=is_admin)
    model = _view_model(request, db, project, user, admin=is_admin, paginate=False)["dyn"]
    rows = D.csv_rows(model)
    stream = io.StringIO(newline="")
    csv.writer(stream).writerows(rows)
    # r16 w6: the export records itself (rows without the header line, the view's query as the filter)
    audit.record_export(db, "data.export_csv", actor_email=user.email, what="trends", fmt="CSV",
                        rows=max(0, len(rows) - 1), filter_text=audit.export_filter(dict(request.query_params)),
                        project_id=project.id)
    db.commit()
    return Response(stream.getvalue(), media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="trends-{cid}.csv"'})


def _target(project: Campaign, admin: bool) -> str:
    return (f"/admin/projects/{project.id}/charts" if admin else
            f"/reader/charts?project={project.id}")


def _editable(db: Session, project: Campaign, vid: int) -> SavedChartView:
    row = db.get(SavedChartView, vid)
    if row is None or row.project_id != project.id:
        raise LookupError
    return row


@router.post("/projects/{cid}/dynamics/views")
async def save_analysis(request: Request, cid: int, user=Depends(_user), db: Session = Depends(_db)):
    form = await _csrf_form(request)
    project = _project(request, db, user, cid, admin=False)
    admin = access.can_manage_project(db, cid, user.email)
    try:
        params = D.parse_query(request.query_params, project).params()
        params["lens"] = request.query_params.get("lens") or "overview"
        if _checked(form, "pinned"):
            params["_pinned"] = True
        row = D.save_view(db, cid, user.email, _first(form, "name"),
                          params,
                          shared=_first(form, "scope") == "shared",
                          is_default=_checked(form, "is_default"), admin=admin)
        db.commit()
    except (ValueError, PermissionError) as exc:
        db.rollback()
        return request.app.state.ctx.redirect(_target(project, admin) +
                                               ("&" if not admin else "?") +
                                               f"view_error={exc}")
    flash.saved(request)  # Round 13: "Saved at HH:MM" on the next page
    return request.app.state.ctx.redirect(_target(project, admin) +
                                           ("&" if not admin else "?") + f"view={row.id}")


@router.post("/projects/{cid}/dynamics/views/{vid}/overwrite")
async def overwrite_analysis(request: Request, cid: int, vid: int, user=Depends(_user),
                             db: Session = Depends(_db)):
    form = await _csrf_form(request)
    project = _project(request, db, user, cid, admin=False)
    admin = access.can_manage_project(db, cid, user.email)
    target = _target(project, admin)
    try:
        row = _editable(db, project, vid)
    except LookupError:
        raise request.app.state.ctx.NotFound()
    forbidden = ("project_admin_required" if row.shared and not admin else
                 "view_forbidden" if not row.shared and row.owner_email != user.email else "")
    if forbidden:
        return request.app.state.ctx.redirect(target + ("&" if not admin else "?") +
                                               f"view_error={forbidden}")
    if not _checked(form, "confirm"):
        state = [(key, value) for key, value in request.query_params.multi_items()
                 if key not in ("view", "confirm_overwrite", "project", "campaign")]
        suffix = "&" + urlencode(state, doseq=True) if state else ""
        return request.app.state.ctx.redirect(target + ("&" if not admin else "?") +
                                               f"view={vid}&confirm_overwrite={vid}{suffix}")
    try:
        params = D.parse_query(request.query_params, project).params()
        params["lens"] = request.query_params.get("lens") or (row.params or {}).get("lens", "overview")
        if (row.params or {}).get("_pinned"):
            params["_pinned"] = True
        D.overwrite_view(db, row, user.email,
                         params, admin=admin)
        db.commit()
    except LookupError:
        raise request.app.state.ctx.NotFound()
    flash.saved(request)  # Round 13: "Saved at HH:MM" on the next page
    return request.app.state.ctx.redirect(target + ("&" if not admin else "?") + f"view={vid}")


@router.post("/projects/{cid}/dynamics/views/{vid}/rename")
async def rename_analysis(request: Request, cid: int, vid: int, user=Depends(_user),
                          db: Session = Depends(_db)):
    form = await _csrf_form(request)
    project = _project(request, db, user, cid, admin=False)
    admin = access.can_manage_project(db, cid, user.email)
    try:
        D.rename_view(db, _editable(db, project, vid), user.email, _first(form, "name"), admin=admin)
        db.commit()
    except LookupError:
        raise request.app.state.ctx.NotFound()
    except (ValueError, PermissionError) as exc:
        db.rollback()
        return request.app.state.ctx.redirect(_target(project, admin) +
                                               ("&" if not admin else "?") +
                                               f"manage=1&view_error={exc}")
    flash.saved(request)  # Round 13: "Saved at HH:MM" on the next page
    return request.app.state.ctx.redirect(_target(project, admin) +
                                           ("&" if not admin else "?") + "manage=1")


@router.post("/projects/{cid}/dynamics/views/{vid}/delete")
async def delete_analysis(request: Request, cid: int, vid: int, user=Depends(_user),
                          db: Session = Depends(_db)):
    await _csrf_form(request)
    project = _project(request, db, user, cid, admin=False)
    admin = access.can_manage_project(db, cid, user.email)
    try:
        D.delete_view(db, _editable(db, project, vid), user.email, admin=admin)
        db.commit()
    except LookupError:
        raise request.app.state.ctx.NotFound()
    except (ValueError, PermissionError) as exc:
        db.rollback()
        return request.app.state.ctx.redirect(_target(project, admin) +
                                               ("&" if not admin else "?") +
                                               f"view_error={exc}")
    return request.app.state.ctx.redirect(_target(project, admin))


@router.post("/projects/{cid}/dynamics/views/{vid}/default")
async def default_analysis(request: Request, cid: int, vid: int, user=Depends(_user),
                           db: Session = Depends(_db)):
    await _csrf_form(request)
    project = _project(request, db, user, cid, admin=True)
    try:
        D.set_default_view(db, _editable(db, project, vid), admin=True)
        db.commit()
    except LookupError:
        raise request.app.state.ctx.NotFound()
    return request.app.state.ctx.redirect(_target(project, True))


@router.post("/projects/{cid}/dynamics/views/{vid}/pin")
async def pin_analysis(request: Request, cid: int, vid: int, user=Depends(_user),
                       db: Session = Depends(_db)):
    await _csrf_form(request)
    project = _project(request, db, user, cid, admin=False)
    admin = access.can_manage_project(db, cid, user.email)
    try:
        row = _editable(db, project, vid)
        if not (row.owner_email == user.email or (admin and row.shared)):
            raise PermissionError("view_forbidden")
        params = dict(row.params or {})
        if params.pop("_pinned", None) is None:
            params["_pinned"] = True
        row.params = params
        db.commit()
    except LookupError:
        raise request.app.state.ctx.NotFound()
    except PermissionError as exc:
        db.rollback()
        return request.app.state.ctx.redirect(_target(project, admin) +
                                               ("&" if not admin else "?") +
                                               f"manage=1&view_error={exc}")
    return request.app.state.ctx.redirect(_target(project, admin) +
                                           ("&" if not admin else "?") + "manage=1")
