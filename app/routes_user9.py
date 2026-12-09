"""Round-9 respondent and reader journeys.

The public URLs intentionally replace their Round-5/7 counterparts.  This
module owns complete server-rendered fallbacks; ``fill9.js`` only improves the
same forms and links.
"""
from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta
from math import ceil
from typing import Any, Iterator

from fastapi import BackgroundTasks, Depends, APIRouter, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import flash
from . import access, audit, auth, campaigns as C, core9, datefmt, fill as F, lifecycle13, lists, mailer, projects, qstore, scheduler
from . import periods as P
from . import schedules as S
from . import weekly
from .db import Absence, Campaign, Entry, FillDraft, ScheduleVersion, Stage, StageRespondent, Student
from .entryviews import EntryFilters, list_entries, week_range, weekly_period
from .i18n import request_lang
from .questions import (answers_to_form_values, date_question, localize, validate_answers, with_fixed_date,
                        without_date_question)
from .roles import PARENT, READER, RESPONDENT_ROLES, STUDENT, TEACHER, norm, read_campaign_ids
from .security import get_csrf_token
from .views import to_local

router = APIRouter()


# Dependencies are local because this router is imported while ``main`` is
# still being initialised.  The shared RouteContext is available by request
# time and remains the authority for exceptions, rendering, clock and CSRF.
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


def _respondent(request: Request, user=Depends(_user), db: Session = Depends(_db)):
    user = user.as_respondent()
    # Account roles describe the person's default role, not current Project
    # access.  Retained Entries deliberately survive membership removal, so
    # every respondent route must require a live respondent membership.
    has_membership = any(row.role in RESPONDENT_ROLES for row in access.memberships(db, user.email))
    if not has_membership and not (user.role in RESPONDENT_ROLES and not access.has_modern_projects(db)):
        raise request.app.state.ctx.Denied("forbidden")
    return user


def _reader(request: Request, user=Depends(_user), db: Session = Depends(_db)):
    if not read_campaign_ids(db, user.email):
        raise request.app.state.ctx.Denied("forbidden")
    return user


def _ctx(request: Request):
    return request.app.state.ctx


def _render(request: Request, name: str, data: dict | None = None, status: int = 200):
    payload = dict(data or {})
    # Keep the worker-owned overlay catalog distinct in templates.  The
    # production translator is the same callable; the separate name prevents
    # legacy base-catalog audits from treating overlay keys as missing base
    # translations before the Round-9 catalogs are eventually consolidated.
    payload["r9t"] = _ctx(request).translations.translator(request_lang(request))
    # plural-aware texts (keys *_one / *_few / *_many), same helper as the admin pages
    from baltcore_auth.mail import plural_form
    lang_code = request_lang(request)
    payload["pl"] = lambda key, n, **kw: payload["r9t"](f"{key}_{plural_form(lang_code, n)}", n=n, **kw)
    base_nav = request.app.state.templates.env.globals.get("r7_nav_context")
    if base_nav is not None:
        def respondent_nav(nav_request, nav_user):
            model = base_nav(nav_request, nav_user)
            if not model.get("project_id") and payload.get("project_id"):
                model["project_id"] = payload["project_id"]
            if (not model.get("project_id") and not model.get("owner") and
                    len(model.get("projects", ())) == 1):
                model["project_id"] = model["projects"][0]["id"]
            for item in model.get("projects", []):
                if item.get("is_admin"):
                    continue
                if item.get("role") in RESPONDENT_ROLES:
                    item["url"] = f"/fill?project={item['id']}"
                elif item.get("url", "").startswith("/reader/"):
                    item["url"] = f"/reader?project={item['id']}"
            return model
        payload["r7_nav_context"] = respondent_nav
    return _ctx(request).render(request, name, payload, status)


def _first(form: dict[str, list], name: str, default: str = "") -> str:
    value = (form.get(name) or [default])[0]
    return value if isinstance(value, str) else default


def _parse_id(raw: Any, maximum: int) -> int | None:
    try:
        value = int(str(raw))
    except (TypeError, ValueError):
        return None
    return value if 0 < value <= maximum else None


def _parse_day(raw: Any) -> date | None:
    try:
        return date.fromisoformat(str(raw)) if raw else None
    except ValueError:
        return None


def _lang(request: Request):
    lang = request_lang(request)
    return lang, _ctx(request).translations.translator(lang)


def _day_text(day: date, t, *, with_year: bool = False) -> str:
    """D30 date family: "Thu 3 Dec" (the year only when it is not the current context's)."""
    return datefmt.weekday(day, t)


def _date_time(value: datetime, request: Request) -> str:
    _lang_code, t = _lang(request)
    local = to_local(value, _ctx(request).settings.tz)
    return datefmt.moment(local, t)


def _deadline(entry: Entry, request: Request) -> str:
    _lang_code, t = _lang(request)
    day = F.edit_until(entry)
    if day is None:
        return t("r9r.deadline.open")
    return datefmt.moment(datetime.combine(day, datetime.min.time().replace(hour=23, minute=59)), t)


def _project_role(db: Session, project_id: int, user) -> str | None:
    member = access.membership(db, project_id, user.email)
    if member is not None:
        return member.role
    return user.answer_role if access.is_unmigrated_legacy(db, project_id) else None


def _stage(db: Session, request: Request, sid: int, user) -> tuple[Stage, str]:
    st = db.get(Stage, sid) if 0 < sid <= _ctx(request).max_db_id else None
    if (st is None or st.campaign is None or st.campaign.status == C.DRAFT or
            st.archived_at is not None or not lifecycle13.is_launched(st)):
        raise _ctx(request).NotFound()
    role = _project_role(db, st.campaign_id, user)
    if role not in RESPONDENT_ROLES or db.get(StageRespondent, (st.id, norm(user.email))) is None:
        raise _ctx(request).Denied("forbidden")
    from . import answering
    if not answering.answers(db, st, norm(user.email)):     # v9.16.1: nothing here for this role
        raise _ctx(request).NotFound()
    return st, role


def _slot(db: Session, request: Request, st: Stage, role: str, user,
          form: dict[str, list] | None = None) -> tuple[str, date, int | None, Entry | None]:
    today = _ctx(request).today()
    if st.periodicity == P.CUSTOM:
        day = _parse_day(request.query_params.get("day") or _first(form or {}, "observed_on"))
        subject_id = _parse_id(request.query_params.get("subject_id") or _first(form or {}, "subject_id"),
                               _ctx(request).max_db_id)
        if day is None or (role == TEACHER and subject_id is None):
            raise _ctx(request).NotFound()
        expected = S.expected_days(db, st, user.email, day, day, subject_id)
        if not expected:
            # Legacy no-JS posts carry the slot only in hidden form fields.
            # Final creation still re-checks the real open-day schedule; here
            # we only need a stable draft key and any already-saved entry.
            if form is not None:
                existing = F.period_entry(db, st.id, user.id, S.period_key(day, subject_id))
                return core9.draft_slot_key(day, subject_id), day, subject_id, existing
            raise _ctx(request).NotFound()
        item = expected[0]
        existing = S.entry_for(db, item)
        if existing is None and (today > item.possible_until or S.no_lesson_for(db, item) is not None):
            raise _ctx(request).Denied("closed")
        return core9.draft_slot_key(day, subject_id), day, subject_id, existing
    sd = C.stage_dates(st)
    state = F.period_state(db, sd, user.id, today, _ctx(request).settings.tz)
    if st.periodicity == P.FREE:
        return core9.draft_slot_key(today), today, None, None
    if state.period is None:
        raise _ctx(request).Denied("closed")
    return core9.draft_slot_key(state.period.start), state.period.start, None, state.entry


# ---- Round 12: the day or week a weekly questionnaire is for

def _is_weekly(st: Stage) -> bool:
    return weekly.is_weekly(st)


def _questions(db: Session, st: Stage, role: str | None, stored: dict | None = None) -> list[dict]:
    """The questions a respondent is asked (weekly: the period choice replaces the date question)."""
    raw = F.form_questions(db, st.id, stored=stored, role=role)
    return without_date_question(raw) if _is_weekly(st) else raw


def _plural(t, lang: str, key: str, n: int) -> str:
    from baltcore_auth.mail import plural_form
    return t(f"{key}_{plural_form(lang, n)}", n=n)


def _week_rows(request: Request, db: Session, st: Stage, user) -> dict[str, list]:
    if st.campaign.status not in (C.RUNNING, C.FINISHED) or st.campaign.archived_at is not None:
        return {weekly.SCOPE_DAY: [], weekly.SCOPE_WEEK: []}
    return weekly.choices(db, st, user.id, _ctx(request).today())


def _all_choices(rows: dict[str, list]) -> list:
    return rows[weekly.SCOPE_DAY] + rows[weekly.SCOPE_WEEK]


def _period_slot(key: str) -> str:
    """Draft slot of a period key ("" when it is not a weekly key)."""
    parsed = weekly.parse_key(key)
    if parsed is None:
        return ""
    scope, start, _end = parsed
    return core9.draft_slot_key_week(start) if scope == weekly.SCOPE_WEEK else core9.draft_slot_key(start)


def _current_choices(rows: dict[str, list]) -> tuple[Any, Any]:
    """(today, this week) among the offered periods, None when not offered."""
    return (next((row for row in rows[weekly.SCOPE_DAY] if row.today), None),
            next((row for row in rows[weekly.SCOPE_WEEK] if row.this_week), None))


def _default_choice(rows: dict[str, list]):
    """Today, else this week, else the first free period; a taken one only when nothing is free."""
    offered = [row for row in (*_current_choices(rows), *_all_choices(rows)) if row is not None]
    return next((row for row in offered if not row.taken), offered[0] if offered else None)


def _week_drafts(db: Session, st: Stage, user, rows: dict[str, list]) -> list[tuple[Any, FillDraft]]:
    """Questionnaires in progress for periods that can still be sent, latest first."""
    free = {_period_slot(row.key): row for row in _all_choices(rows) if not row.taken}
    drafts = db.scalars(select(FillDraft).where(FillDraft.account_email == norm(user.email),
                                                FillDraft.stage_id == st.id)).all()
    return sorted(((free[draft.slot_key], draft) for draft in drafts if draft.slot_key in free),
                  key=lambda pair: pair[1].updated_at, reverse=True)


def _week_draft(drafts: list[tuple[Any, FillDraft]], monday: date, today: date,
                shown: set[date]) -> tuple[Any, FillDraft | None]:
    """The draft continued from the card of one week. A draft for an older week that has no card of its own
    is continued from the current week's card."""
    for choice, draft in drafts:
        own = weekly.monday_of(choice.start)
        if own == monday or (monday == weekly.monday_of(today) and own not in shown):
            return choice, draft
    return None, None


def _week_choice(request: Request, db: Session, st: Stage, user, rows: dict[str, list], key: str):
    """The period a page is opened for: the one in the link, else the questionnaire in progress, else the default."""
    if key:
        parsed = weekly.parse_key(key)
        if parsed is None:
            raise _ctx(request).NotFound()
        choice = next((row for row in _all_choices(rows) if row.key == key), None)
        if choice is None and F.period_entry(db, st.id, user.id, key) is not None:
            choice = weekly.Choice(*parsed, key, True, False, False)
    else:
        today = _ctx(request).today()
        shown = {state.monday for state in weekly.today_states(db, st, user.id, today)}
        choice, _draft = _week_draft(_week_drafts(db, st, user, rows), weekly.monday_of(today), today, shown)
        choice = choice or _default_choice(rows)
    if choice is None:
        raise _ctx(request).Denied("closed")
    return choice


def _posted_period(request: Request, db: Session, st: Stage, user, rows: dict[str, list],
                   form: dict[str, list]) -> tuple[Any, str, str]:
    """(choice, key of the period the page was opened for, error). Nothing in the form is trusted: the period must
    be one ``weekly.choices`` offers (mode, range, stage dates) and still be free."""
    offered = {row.key: row for row in _all_choices(rows)}
    if not offered:
        raise _ctx(request).Denied("closed")
    if any(name in form for name in ("period_scope", "period_day", "period_week")):      # the first screen
        scope = _first(form, "period_scope")
        key = _first(form, f"period_{scope}") if scope in (weekly.SCOPE_DAY, weekly.SCOPE_WEEK) else ""
        source = _first(form, "period_from")
        source = source if weekly.parse_key(source) else ""
        choice = offered.get(key)
        if not key:
            return None, source, "required"
        if choice is None or choice.scope != scope:
            return None, source, "unavailable"
        if choice.taken and key != source:
            return None, source, "taken"
        return choice, source or key, ""
    key = _first(form, "period") or request.query_params.get("period") or ""
    if not key:                                   # one-shot clients: today, or this week when days are not offered
        today, this_week = _current_choices(rows)
        choice = today if rows[weekly.SCOPE_DAY] else this_week
        if choice is None:
            raise _ctx(request).Denied("closed")
        return choice, choice.key, ""
    parsed = weekly.parse_key(key)
    if parsed is None:
        return None, "", "unavailable"
    choice = offered.get(key)
    if choice is None and F.period_entry(db, st.id, user.id, key) is not None:
        choice = weekly.Choice(*parsed, key, True, False, False)
    return choice, key, "" if choice is not None else "unavailable"


def _move_draft(db: Session, user, st: Stage, source: str, target: str) -> str:
    """The period was changed: its answers move with it. "joined" = the new period already had a questionnaire in
    progress and this page had nothing saved; "conflict" = both have answers, so neither is touched."""
    old = core9.load_draft(db, user.email, st.id, source)
    new = core9.load_draft(db, user.email, st.id, target)
    if new is not None and new.answers:
        if old is not None and old.answers:
            return "conflict"
        if old is not None:
            db.delete(old)
            db.commit()
        return "joined"
    if old is not None:
        moved = core9.save_draft(db, user.email, st.id, target, old.answers or {}, old.updated_at)
        moved.review_requested_at = old.review_requested_at
        db.delete(old)
        db.commit()
    return "moved"


def _period_card(st: Stage, rows: dict[str, list], chosen, student: bool, lang: str, t) -> dict[str, Any]:
    """The "This questionnaire is for" card of the first screen (mockup 5)."""
    today, this_week = _current_choices(rows)
    monday = weekly.monday_of(chosen.start)
    options = []
    for scope, current in ((weekly.SCOPE_DAY, today), (weekly.SCOPE_WEEK, this_week)):
        offered = rows[scope]
        if not offered:
            continue
        # The list that is not the chosen one points at the same week, then at today / this week.
        near = next((row for row in offered if not row.taken and weekly.monday_of(row.start) == monday), None)
        free = next((row for row in offered if not row.taken), None)
        same_week = current is not None and weekly.monday_of(current.start) == monday
        selected = chosen if chosen.scope == scope else (
            current if same_week and not current.taken else near or free)
        items = []
        for row in offered:
            plain = week_range(row.start, row.end, t) if scope == weekly.SCOPE_WEEK else datefmt.weekday(row.start, t)
            if row.taken:
                label = t("wk.resp.period.opt_sent", date=plain)
            elif scope == weekly.SCOPE_WEEK:
                label = week_range(row.start, row.end, t, year=True)
                label = t("wk.resp.period.opt_this_week", date=label) if row.this_week else label
            elif row.today:
                full = f"{t('r9a.fmt.wd.' + str(row.start.weekday()))} {datefmt.day(row.start, t, year=True)}"
                label = t("wk.resp.period.opt_today", date=full)
            else:
                label = plain
            items.append({"key": row.key, "label": label, "taken": row.taken,
                          "selected": selected is not None and row.key == selected.key})
        help_text = t(f"wk.resp.period.{'student.' if student else ''}{scope}_help")
        if scope == weekly.SCOPE_DAY and st.max_days_back:
            help_text += " " + _plural(t, lang, "wk.resp.period.back", st.max_days_back)
        options.append({"scope": scope, "title": t(f"wk.resp.period.{scope}"),
                        "select_label": t(f"wk.resp.period.{scope}_select"), "items": items, "help": help_text,
                        "checked": chosen.scope == scope, "disabled": free is None})
    mode = "choice" if len(options) > 1 else options[0]["scope"] if options else "choice"
    return {"options": options, "help": t(f"wk.resp.period.help_{mode}")}


def _sectionize(raw_questions: list[dict], lang: str, t, fallback_name: str = "") -> list[dict[str, Any]]:
    """Turn hierarchy headings into short respondent sections."""
    def human(labels: dict) -> str:
        label = str(labels[lang])
        prefix, marker, remainder = label.partition(" · ")
        return remainder if marker and prefix == prefix.strip() else label

    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    pending_group: dict | None = None
    for item in raw_questions:
        if item["type"] == "r8_category":
            current = {"name": human(item["label"]), "description": item.get("description", {}).get(lang, ""),
                       "items": [], "raw": []}
            sections.append(current)
            pending_group = None
            continue
        if item["type"] == "r8_group":
            if current is None:
                current = {"name": human(item["label"]),
                           "description": item.get("description", {}).get(lang, ""), "items": [], "raw": []}
                sections.append(current)
                pending_group = None
            else:
                pending_group = item
            continue
        if current is None:
            # Ungrouped questions before the first category form a "General" section
            # (the questionnaire name stays the name only when it is the sole section).
            current = {"name": t("r9r.section.general"), "description": "", "ungrouped": True,
                       "items": [], "raw": []}
            sections.append(current)
        if pending_group is not None:
            current["items"].append({**pending_group, "label": human(pending_group["label"])})
            pending_group = None
        current["raw"].append(item)
        current["items"].append(localize([item], lang)[0])
    if len(sections) == 1 and sections[0].get("ungrouped"):
        sections[0]["name"] = fallback_name or t("r9r.section.questions")
    if not sections:
        sections = [{"name": fallback_name or t("r9r.section.questions"), "description": "",
                     "items": [], "raw": []}]
    for index, section in enumerate(sections):
        section["index"] = index
        section["questions"] = [x for x in section["items"] if x["type"] != "r8_group"]
        section["required"] = sum(bool(q["required"]) for q in section["raw"])
        section["parts"] = _split_parts(section)
    return sections


PART_SIZE = 6   # decision 8: a section with more questions is shown in parts of at most 6


def _split_parts(section: dict) -> list[dict[str, Any]]:
    """Balanced parts of a long section (10 questions → 5 + 5).  A part repeats the group
    heading of its first question, so a part that starts inside a group is still labelled."""
    questions = section["raw"]
    count = max(1, ceil(len(questions) / PART_SIZE))
    size = max(1, ceil(len(questions) / count))
    parts: list[dict[str, Any]] = [{"items": [], "raw": [], "heading": None} for _ in range(count)]
    heading = None
    asked = 0
    raw_iter = iter(questions)
    for item in section["items"]:
        if item["type"] == "r8_group":
            heading = item
            continue
        part = parts[min(asked // size, count - 1)]
        if heading is not None and part["heading"] is not heading:
            part["items"].append(heading)
            part["heading"] = heading
        part["items"].append(item)
        part["raw"].append(next(raw_iter))
        asked += 1
    return parts


def _answered(question: dict, answer: Any) -> bool:
    """Use the respondent progress rule, including complete matrices only."""
    if answer in (None, "", []):
        return False
    if question.get("type") != "matrix":
        return True
    if not isinstance(answer, dict):
        return False
    cells = {f"{row['id']}|{column['id']}"
             for row in question.get("matrix_rows", [])
             for column in question.get("matrix_columns", [])}
    return bool(cells) and all(answer.get(cell) not in (None, "", []) for cell in cells)


def _decorate_sections(sections: list[dict], answers: dict) -> None:
    for section in sections:
        section["answered"] = sum(_answered(q, answers.get(q["id"])) for q in section["raw"])
        section["required_answered"] = sum(
            bool(q["required"]) and _answered(q, answers.get(q["id"])) for q in section["raw"])
        section["complete"] = section["required_answered"] == section["required"]


def _resume_target(sections: list[dict], answers: dict) -> tuple[int, int, str | None]:
    """Return section, part and anchor for the next answer in questionnaire order."""
    for required in (True, False):
        for section in sections:
            for part_index, part in enumerate(section["parts"]):
                for question in part["raw"]:
                    if bool(question["required"]) == required and not _answered(
                            question, answers.get(question["id"])):
                        return section["index"], part_index, question["id"]
    last_section = sections[-1]
    return last_section["index"], len(last_section["parts"]) - 1, None


def _partial_answers(questions: list[dict], form: dict[str, list], today: date) -> tuple[dict, dict]:
    answers: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for question in questions:
        qid = question["id"]
        fields = ({key: value for key, value in form.items()
                   if key == qid or key.startswith(f"{qid}__")}
                  if question.get("type") in ("matrix", "duration") else
                  ({qid: form[qid]} if qid in form else {}))
        if not fields:
            # Browsers omit unchecked checkboxes.  For a multi-answer control
            # on the submitted section, omission means "clear all", not
            # "leave the previous draft/edit value unchanged".
            if question.get("type") == "checks":
                answers[qid] = None
            continue
        parsed, problem = validate_answers([{**question, "required": False}], fields, today=today)
        if problem:
            errors.update(problem)
        elif qid in parsed:
            answers[qid] = parsed[qid]
        else:
            answers[qid] = None
    return answers, errors


def _merge_draft(db: Session, user, st: Stage, slot_key: str, questions: list[dict],
                 form: dict[str, list], now: datetime, today: date, *,
                 keep_saved: bool = False) -> tuple[dict, dict]:
    """``keep_saved``: the page was not showing this draft, so its empty fields do not clear saved answers."""
    row = core9.load_draft(db, user.email, st.id, slot_key)
    merged = dict(row.answers or {}) if row is not None else {}
    parsed, errors = _partial_answers(questions, form, today)
    if keep_saved:
        parsed = {key: value for key, value in parsed.items() if value is not None}
    for key, value in parsed.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    if errors:
        # Re-render every valid field exactly as submitted while keeping the
        # invalid field's error.  Do not persist a partially invalid section.
        return merged, errors
    row = core9.merge_draft(db, user.email, st.id, slot_key, parsed, now)
    db.commit()
    return dict(row.answers or {}), {}


def preview_roles(db: Session, st: Stage) -> list[str]:
    """Respondent roles which have at least one visible real question."""
    return [role for role in (TEACHER, PARENT, STUDENT)
            if any(q["type"] not in ("r8_category", "r8_group")
                   for q in F.form_questions(db, st.id, role=role))]


def _preview_lesson(db: Session, st: Stage, role: str, today: date) -> tuple[date, int | None, str]:
    """Use the first real teacher schedule and its next occurrence."""
    if st.periodicity != P.CUSTOM or role != TEACHER:
        return today, None, ""
    first = db.scalars(select(ScheduleVersion).where(
        ScheduleVersion.stage_id == st.id, ScheduleVersion.subject_id.is_not(None))
        .order_by(ScheduleVersion.id)).first()
    if first is None:
        return today, None, ""
    start = max(today, st.start_date or today)
    end = st.end_date or (start + timedelta(days=366))
    upcoming = S.expected_days(db, st, first.email, start, end, first.subject_id)
    if upcoming:
        return upcoming[0].day, first.subject_id, first.email
    # An ended schedule has no "next" lesson. Keep an actual scheduled date
    # when one exists; otherwise omit lesson context rather than inventing it.
    historical = S.expected_days(db, st, first.email, st.start_date, end, first.subject_id) \
        if st.start_date is not None else []
    return ((historical[0].day, first.subject_id, first.email) if historical else (today, None, ""))


def _form_model(request: Request, db: Session, user, st: Stage, role: str, *,
                section_index: int | None = None, errors: dict | None = None,
                values: dict | None = None, mode: str = "new", entry: Entry | None = None,
                changed: set[str] | None = None, part_index: int = 0,
                period: str = "", period_from: str = "", period_error: str = "") -> dict[str, Any]:
    """``period`` (weekly): the period a posted page resolved to; the link's ``period`` otherwise."""
    lang, t = _lang(request)
    raw = _questions(db, st, role, stored=(entry.answers if entry else None))
    sections = _sectionize(raw, lang, t, C.tr(st.name, lang))
    slot_key = ""
    expected_day = _ctx(request).today()
    subject_id = None
    existing = entry
    draft = None
    period_rows = period_choice = None
    if _is_weekly(st) and mode == "new":
        period_rows = _week_rows(request, db, st, user)
        period_choice = _week_choice(request, db, st, user, period_rows,
                                     period or request.query_params.get("period") or "")
        slot_key = _period_slot(period_choice.key)
        existing = F.period_entry(db, st.id, user.id, period_choice.key) if period_choice.taken else None
        draft = core9.load_draft(db, user.email, st.id, slot_key)
        stored = dict(draft.answers or {}) if draft else {}
        updated_at = draft.updated_at if draft else None
    elif _is_weekly(st) and mode == "preview":
        # a questionnaire that has not started (or is over) is previewed as on its first (last) day
        sample = max(expected_day, st.start_date or expected_day)
        period_rows = weekly.choices(db, st, None, min(sample, st.end_date or sample))
        period_choice = _default_choice(period_rows)
        stored, updated_at, existing = {}, None, None
    elif mode == "preview":
        expected_day, subject_id, preview_email = _preview_lesson(db, st, role, expected_day)
        stored = F.new_form_values(db, st.id, preview_email, role, expected_day)
        if subject_id is not None:
            for question in raw:
                if question["type"] == "subject":
                    stored[question["id"]] = subject_id
        updated_at = None
        existing = None
    elif mode == "new":
        slot_key, expected_day, subject_id, existing = _slot(db, request, st, role, user)
        draft = core9.load_draft(db, user.email, st.id, slot_key)
        stored = dict(draft.answers or {}) if draft else F.new_form_values(db, st.id, user.email, role, expected_day)
        updated_at = draft.updated_at if draft else None
    else:
        stored = dict(entry.answers or {}) if entry else {}
        updated_at = entry.updated_at if entry else None
    if values is not None:
        stored = dict(values)
    _decorate_sections(sections, stored)
    count = sum(_answered(q, stored.get(q["id"])) for section in sections for q in section["raw"])
    total = sum(len(section["raw"]) for section in sections)
    required_total = sum(section["required"] for section in sections)
    required_done = sum(section["required_answered"] for section in sections)
    if section_index is not None and not 0 <= section_index < len(sections):
        raise _ctx(request).NotFound()
    current = sections[section_index] if section_index is not None else None
    if current is not None and not 0 <= part_index < len(current["parts"]):
        raise _ctx(request).NotFound()
    part = current["parts"][part_index] if current is not None else None
    parts_before = sum(len(row["parts"]) for row in sections[:current["index"]]) if current is not None else 0
    project = st.campaign
    student_row = db.get(Student, project.student_id) if project.student_id else None
    subject = lists.valid_item(db, lists.SUBJECT, subject_id, allow_hidden=True) if subject_id else None
    first_screen = current is not None and current["index"] == 0 and part_index == 0
    period_view = weekly_period(st, period_choice.key if period_choice else entry.period_key if entry else "", t)
    period_key = period_choice.key if period_choice is not None and mode == "new" else ""
    return {
        # Round 12: ``period`` = what this weekly questionnaire is for; ``period_card`` = the choice (first screen)
        "weekly": _is_weekly(st), "period": period_view, "period_key": period_key,
        "period_from": period_from or period_key,
        "period_error": t(f"wk.resp.period.err_{period_error}") if period_error else "",
        "period_other": "",
        "period_card": (_period_card(st, period_rows, period_choice, role == STUDENT, lang, t)
                        if period_choice is not None and first_screen else None),
        "stage": st, "project": project, "project_id": project.id, "role": role,
        "title": C.tr(st.name, lang), "project_name": C.campaign_name(project, lang),
        "instruction": C.tr(st.instruction or {}, lang).strip(),
        "student_label": student_row.label if student_row else "",
        # weekly: the first screen carries the choice itself, every other screen names the chosen period
        "day_text": (period_view["label"] if period_view is not None and not (first_screen and mode != "edit")
                     else _day_text(expected_day, t, with_year=True)),
        "subject_label": lists.label(subject, lang) if subject else "",
        "slot_key": slot_key, "sections": sections, "current": current,
        # decision 8: long sections are shown part by part (?part=N, form field "part")
        "part": part, "part_index": part_index,
        "parts_total": len(current["parts"]) if current is not None else 0,
        "global_part": parts_before + part_index + 1,
        "global_parts": sum(len(row["parts"]) for row in sections),
        "questions": raw,
        "section_index": section_index, "values": answers_to_form_values(stored),
        "stored": stored, "errors": errors or {}, "answered": count, "total": total,
        "required_done": required_done, "required_total": required_total,
        "percent": round(100 * count / total) if total else 100,
        "draft_updated": updated_at, "draft": draft,
        "review_requested": bool(draft and draft.review_requested_at),
        "student": role == STUDENT, "parent": role == PARENT,
        # resp-03: lesson questionnaires get the compact status strip and section list
        "teacher_form": role == TEACHER and mode in ("new", "preview"),
        "draft_time": (to_local(updated_at, _ctx(request).settings.tz).strftime("%H:%M")
                       if updated_at is not None and mode == "new" else ""),
        "required_percent": round(100 * required_done / required_total) if required_total else 100,
        "mode": mode, "entry": entry, "existing": existing, "changed": changed or set(),
        "query_suffix": (f"role={role}" if mode == "preview" else
                         f"period={period_key}" if period_key else
                         f"day={expected_day.isoformat()}&subject_id={subject_id}" if subject_id else ""),
        "form_path": (f"/admin/stages/{st.id}/preview/frame" if mode == "preview" else f"/fill/{st.id}"),
        "preview_mode": mode == "preview", "preview_roles": preview_roles(db, st) if mode == "preview" else [],
        # editing a past submission (resp-17): the saved values, to show "Changed" + "Previous answer: …"
        "original_values": answers_to_form_values(dict(entry.answers or {})) if mode == "edit" and entry else {},
        "previous": _previous_answers(raw, entry, lang, t) if mode == "edit" and entry else {},
    }


def _previous_answers(questions: list[dict], entry: Entry, lang: str, t) -> dict[str, str]:
    from .questions import display_value
    stored = entry.answers or {}
    return {q["id"]: (display_value(q, stored[q["id"]], lang, t)
                      if stored.get(q["id"]) not in (None, "", []) else "")
            for q in questions if q["type"] not in ("r8_category", "r8_group")}


# ---------------------------------------------------------------- Today

@router.get("/")
def home(request: Request, db: Session = Depends(_db)):
    """Role-shaped Round-9 home, including the single-Project reader start."""
    user = auth.current_user(request, db, request.app.state.auth, request.app.state.settings)
    request.state.user = user
    if user is None:
        return request.app.state.auth.login_page(request)
    if access.is_owner(db, user.email):
        return _ctx(request).redirect("/admin/projects")
    memberships = access.memberships(db, user.email)
    readable = _reader_projects(db, user)
    if (len(memberships) == 1 and memberships[0].role == READER and
            not memberships[0].is_admin and len(readable) == 1):
        return _ctx(request).redirect(f"/reader?project={readable[0].id}")
    if (memberships or
            (access.has_modern_projects(db) and
             not access.current_answer_project_ids(db, user.email))):
        return _ctx(request).redirect("/projects")
    legacy_home = "/admin" if user.is_admin else {
        READER: "/reader", STUDENT: "/student", PARENT: "/parent",
    }.get(user.role, "/entries")
    return _ctx(request).redirect(legacy_home)

@router.get("/projects")
def project_switcher(request: Request, user=Depends(_user), db: Session = Depends(_db)):
    """Round-9 project destinations: fill first, reader start for read-only cards."""
    lang, t = _lang(request)
    today = _ctx(request).today()
    overview = F.fill_overview(db, user.email, user.answer_role, today, _ctx(request).settings.tz)
    counts = {group["project"].id: group["open_count"] for group in overview["groups"]}
    cards = []
    # Round 13: a member of a project that has nothing open for them yet is told so (not "no project").
    has_membership = False
    for pid in access.visible_project_ids(db, user.email):
        project = db.get(Campaign, pid)
        if project is None:
            continue
        member = access.membership(db, pid, user.email)
        has_membership = has_membership or (member is not None and project.archived_at is None)
        manager = access.can_manage_project(db, pid, user.email)
        if project.status == C.DRAFT and not manager:
            continue
        role = "owner" if access.is_owner(db, user.email) else member.role if member else "owner"
        student = db.get(Student, project.student_id) if project.student_id else None
        archived = project.archived_at is not None
        if manager:
            action, url = "manage", f"/admin/projects/{pid}"
        elif archived and access.can_read_project(db, pid, user.email):
            # Round 10: an archived project is read-only; respondents with results access read it.
            action, url = "read", f"/reader?project={pid}"
        elif archived:
            continue          # archived projects leave the respondents' home
        elif role in RESPONDENT_ROLES:
            action, url = "open", f"/fill?project={pid}"
        elif access.can_read_project(db, pid, user.email):
            action, url = "read", f"/reader?project={pid}"
        else:
            continue
        end = C.campaign_end(project)
        cards.append({
            "project": project, "student": student, "student_label": student.label if student else "",
            "name": C.campaign_name(project, lang), "role": role,
            "role_label": t(f"r7b.role.{role}") if role != "owner" else "",
            "owner_label": t("r7b.role.owner") if role == "owner" else "",
            "is_admin": manager and role != "owner", "owner": role == "owner",
            "status_label": t(f"r7b.status.{project.status}"),
            "start_text": datefmt.range_(project.start_date, end, t) if project.start_date else "",
            "end_text": "",
            "open_count": counts.get(pid, 0), "action": action, "url": url, "archived": archived,
        })
    cards.sort(key=lambda card: (not bool(card["open_count"]),
                                 card["project"].start_date is None,
                                 card["project"].start_date or date.max, card["project"].id))
    archived_cards = [card for card in cards if card["archived"]]
    cards = [card for card in cards if not card["archived"]]
    if len(cards) == 1 and cards[0]["action"] == "read" and not archived_cards:
        return _ctx(request).redirect(cards[0]["url"])
    return _render(request, "user5/projects.html", {
        "cards": cards, "archived_cards": archived_cards, "has_membership": has_membership,
        "can_create": projects.can_create_project(db, user.email),
        "open_count": overview["open_count"],
        "open_projects": sum(bool(number) for number in counts.values()), "nav_active": "projects",
    })

def _weekly_card(request: Request, db: Session, raw: dict, user, card: dict, choice, rows: dict,
                 lang: str, t) -> dict:
    """Round 12: badge, text and action of one weekly card (mockups 3–4). ``choice`` = period of the questionnaire
    in progress, if any. A week that is entirely off keeps the ordinary "optional" card."""
    st, week, today = raw["stage"], raw["week_state"], _ctx(request).today()
    this_monday = weekly.monday_of(today)
    student = card["role"] == STUDENT
    mode = st.period_mode if st.period_mode in (weekly.MODE_DAY, weekly.MODE_WEEK) else weekly.MODE_CHOICE
    if choice is not None:
        card["href"] += f"?period={choice.key}"
    elif week.monday < this_monday:
        # open on that week: its summary when offered, else its latest day that can still be sent
        free = [row for row in rows[weekly.SCOPE_WEEK] + rows[weekly.SCOPE_DAY]
                if not row.taken and weekly.monday_of(row.start) == week.monday]
        if free:
            card["href"] += f"?period={free[0].key}"
    if week.state == "off":
        card["counted"] = False
        return card
    badge, tone, optional, view = "", "neutral", True, False
    text = note = ""
    action = t("wk.resp.card.fill")
    if week.state == "due":
        badge, tone, optional = t("r9r.due_today"), "accent", False
        until = (t("wk.resp.card.accepted_until", date=datefmt.weekday(week.until, t)) if week.until > today
                 else t("wk.resp.card.accepted_today"))
        text = f"{_plural(t, lang, 'wk.resp.card.minutes', card['minutes'])} · {until}"
        action = t("r9r.student.start" if student else "r9r.start_questionnaire")
    elif week.state == "overdue":
        which = ("this_week" if week.monday == this_monday else
                 "last_week" if week.monday == this_monday - timedelta(days=7) else "old_week")
        until = (t("wk.resp.card.until", date=datefmt.weekday(week.until, t)) if week.until > today
                 else t("wk.resp.card.until_today"))
        badge, tone, optional = t(f"wk.resp.card.{which}", until=until), "warn", False
        text, action = t(f"wk.resp.card.{which}_text"), t(f"wk.resp.card.fill_{which}")
        if which != "this_week":
            card["title"] = f"{card['title']} · {week_range(week.monday, week.sunday, t)}"
    elif week.state == "done" and week.sent_today is not None:
        badge, tone, optional, view = t("wk.resp.card.sent_today"), "ok", False, True
        if week.monday < this_monday:             # an earlier week, sent today in its catch-up
            card["title"] = f"{card['title']} · {week_range(week.monday, week.sunday, t)}"
            text = t("wk.resp.card.sent_past")
        else:
            more = mode != weekly.MODE_WEEK and (st.end_date is None or today < st.end_date)
            text = t("wk.resp.card.sent_more" if more else "wk.resp.card.sent_done")
        until = F.edit_until(week.sent_today)
        label = weekly_period(st, week.sent_today.period_key, t)["label"]
        note = (t("wk.resp.card.edit_today", period=label) if until <= today
                else t("wk.resp.card.edit_until", period=label, date=datefmt.weekday(until, t)))
    elif week.state == "done":
        badge, tone = t("wk.resp.card.week_done"), "ok"
        summary_sent = any(row.taken and row.this_week for row in rows[weekly.SCOPE_WEEK])
        if mode == weekly.MODE_WEEK:
            text, view = t("wk.resp.card.sent_done"), True
        else:
            text = t(f"wk.resp.card.{'student.' if student else ''}"
                     f"done_{'day' if mode == weekly.MODE_DAY or summary_sent else 'choice'}")
    else:                                         # before the due day
        badge = t(f"wk.resp.card.due_{week.due.weekday()}")
        beside_overdue = any(row.state == "overdue" or row.monday < this_monday for row in raw["weekly_states"])
        text = (t("wk.resp.card.upcoming_range", range=week_range(week.monday, week.sunday, t)) if beside_overdue
                else t(f"wk.resp.card.upcoming_{mode}"))
    if choice is not None and not view:
        action = t("r9r.continue_questionnaire")
        if optional:                              # no progress bar on optional cards: say what is in progress
            text = (f"{weekly_period(st, choice.key, t)['label']} · "
                    f"{t('r9r.answers_count', done=card['answered'], total=card['total'])}")
    card.update({"optional": week.state if optional else None, "counted": not optional,
                 "week": {"badge": badge, "tone": tone, "text": text, "view": view, "note": note,
                          "action": t("r9r.view") if view else action}})
    return card


def _ordinary_card(request: Request, db: Session, raw: dict, user, lang: str, t) -> dict:
    st = raw["stage"]
    state = raw["state"]
    draft = choice = None
    week = raw.get("week_state")
    if week is not None:
        rows = _week_rows(request, db, st, user)
        choice, draft = _week_draft(_week_drafts(db, st, user, rows), week.monday, _ctx(request).today(),
                                    {row.monday for row in raw["weekly_states"]})
    elif state.period is not None:
        draft = core9.load_draft(db, user.email, st.id, core9.draft_slot_key(state.period.start))
    questions = _questions(db, st, raw.get("role", user.answer_role))
    actual = [question for question in questions if question["type"] not in ("r8_category", "r8_group")]
    # the same sections the questionnaire page shows (ungrouped questions form a "General" section)
    section_count = len(_sectionize(questions, lang, t, C.tr(st.name, lang)))
    role = raw.get("role", user.answer_role)
    seconds = 15 if role == STUDENT else 10
    minutes = max(1, ceil(len(actual) * seconds / 60))
    optional_title = ""
    optional_reason = ""
    if state.optional and state.state == F.DUE:
        if state.optional == "absent":
            optional_title = t("off.absent_short" if role == STUDENT else "off.absent")
        else:
            optional_title = F.off_title(db, state, t, lang, False)
        reason_key = {"vac": "vac", "ferie": "ferie"}.get(state.optional, "absent")
        optional_reason = t(("c6u.st_opt_" if role == STUDENT else "c6u.opt_") + reason_key)
    answered = sum(_answered(question, (draft.answers or {}).get(question["id"]))
                   for question in actual) if draft else 0
    card = {"stage": st, "title": C.tr(st.name, lang), "state": state.state, "week": None, "counted": None,
            "href": f"/fill/{st.id}", "entry_id": state.entry.id if state.entry else None,
            "answered": answered, "total": len(actual),
            "percent": round(100 * answered / len(actual)) if actual else 100,
            "sections": section_count, "draft": draft, "minutes": minutes,
            "project": raw.get("project"), "role": role,
            "optional": state.optional if state.state == F.DUE else None,
            "optional_label": t("c6u.opt_pill", title=optional_title) if optional_title else "",
            "optional_reason": optional_reason}
    return _weekly_card(request, db, raw, user, card, choice, rows, lang, t) if week is not None else card


def day_part(hour: int) -> str:
    """r16 greeting: 05:00-11:59 morning, 12:00-17:59 afternoon, 18:00-04:59 evening (local hour)."""
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 18:
        return "afternoon"
    return "evening"


def _due_sentence(t, lang: str, role: str, due: int, done: int) -> str:
    """r16: the sentence under the parent / student greeting counts the cards shown as due (it was fixed text)."""
    prefix = f"r9r17t.{'student' if role == STUDENT else 'parent'}."
    if due == 0:
        return t(prefix + ("all_done" if done else "none"))
    if due == 1:
        return t(prefix + "single")
    return _plural(t, lang, prefix + "due", due)


def _today_model(request: Request, db: Session, user) -> dict[str, Any]:
    lang, t = _lang(request)
    today = _ctx(request).today()
    overview = F.fill_overview(db, user.email, user.answer_role, today, _ctx(request).settings.tz)
    requested = _parse_id(request.query_params.get("project"), _ctx(request).max_db_id)
    if request.query_params.get("project") and requested is None:
        raise _ctx(request).NotFound()
    if requested is not None and not access.can_see_project(db, requested, user.email):
        raise _ctx(request).Denied("forbidden")
    groups = []
    total = done = 0
    for group in overview["groups"]:
        project = group["project"]
        member = access.membership(db, project.id, user.email)
        if member is None or member.role not in RESPONDENT_ROLES:
            continue
        group["role"] = member.role
        if requested is not None and project.id != requested:
            continue
        cards, lessons, late = [], [], []
        for raw in group["cards"]:
            if raw["kind"] == S.CUSTOM:
                for email, subject_id in S.participant_rows(db, raw["stage"]):
                    if email != norm(user.email):
                        continue
                    # Earlier lessons that are still open count in the "Today (N)" tab
                    # (nav.py → fill.fill_overview "late" rows), so they are listed here too.
                    for expected in S.open_window_days(db, raw["stage"], email, today, subject_id):
                        subject = lists.valid_item(db, lists.SUBJECT, subject_id, allow_hidden=True)
                        entry = S.entry_for(db, expected)
                        no_lesson = S.no_lesson_for(db, expected)
                        questions = [q for q in F.form_questions(db, raw["stage"].id, role=group["role"])
                                     if q["type"] not in ("r8_category", "r8_group")]
                        draft = core9.load_draft(
                            db, user.email, raw["stage"].id,
                            core9.draft_slot_key(expected.day, subject_id))
                        draft_answered = sum(
                            _answered(question, (draft.answers or {}).get(question["id"]))
                            for question in questions) if draft else 0
                        draft_time = (to_local(draft.updated_at, _ctx(request).settings.tz).strftime("%H:%M")
                                      if draft else "")
                        if expected.day != today:
                            # still fillable (or marked "No lesson" and still undoable), as in fill_overview
                            if entry is None and today <= expected.possible_until:
                                late.append({
                                    "stage": raw["stage"], "day": expected.day, "subject_id": subject_id,
                                    "subject": lists.label(subject, lang) if subject else "",
                                    "time": S.sending_time(expected.version).strftime("%H:%M"),
                                    "day_label": datefmt.weekday(expected.day, t),
                                    "until": datefmt.weekday(expected.possible_until, t),
                                    "no_lesson": no_lesson,
                                    "draft": draft, "answered": draft_answered,
                                    "total": len(questions), "draft_time": draft_time,
                                    "percent": (round(100 * draft_answered / len(questions))
                                                if questions else 100),
                                    "href": (f"/fill/{raw['stage'].id}?day={expected.day.isoformat()}"
                                             f"&subject_id={subject_id}")})
                            continue
                        question_total = len(questions)
                        lessons.append({
                            "stage": raw["stage"], "day": expected.day, "subject_id": subject_id,
                            "subject": lists.label(subject, lang) if subject else "",
                            "time": S.sending_time(expected.version).strftime("%H:%M"),
                            "entry": entry, "no_lesson": no_lesson,
                            "draft": draft, "answered": draft_answered,
                            "draft_time": draft_time,
                            "percent": (round(100 * draft_answered / question_total)
                                        if question_total else 100),
                            "saved_time": (to_local(entry.updated_at or entry.created_at, _ctx(request).settings.tz).strftime("%H:%M")
                                           if entry is not None else ""),
                            "total": question_total, "minutes": max(1, ceil(question_total * 10 / 60)),
                            "href": f"/fill/{raw['stage'].id}?day={expected.day.isoformat()}&subject_id={subject_id}",
                        })
                        total += 1
                        done += entry is not None or no_lesson is not None
            else:
                card = _ordinary_card(request, db, raw, user, lang, t)
                card["draft_time"] = (to_local(card["draft"].updated_at, _ctx(request).settings.tz).strftime("%H:%M")
                                      if card["draft"] else "")
                cards.append(card)
                counted = card["counted"]         # weekly: due, in catch-up or sent today
                if counted is None:
                    counted = card["state"] in (F.DUE, F.FILLED) and not card["optional"]
                if counted:
                    total += 1
                    done += card["state"] == F.FILLED
        if cards or lessons or late:
            student = group.get("student")
            groups.append({"project": project, "name": C.campaign_name(project, lang),
                           "student_label": student.label if student else "", "role": group["role"],
                           "cards": cards, "lessons": sorted(lessons, key=lambda x: (x["time"], x["subject"])),
                           "late": sorted(late, key=lambda x: (x["day"], x["time"], x["subject"]))})
    selected_id = requested or (groups[0]["project"].id if len(groups) == 1 else None)
    own_views = list_entries(db, user, EntryFilters(campaign_id=selected_id), lang, t,
                             _ctx(request).settings.tz, _ctx(request).settings,
                             today=_ctx(request).today()) if selected_id else []
    monday = today - timedelta(days=today.weekday())
    week_stage = overview.get("week_stage")
    week_source = overview.get("week", []) if (
        not selected_id or week_stage is None or week_stage.campaign_id == selected_id) else []
    raw_week = {item["day"]: item for item in week_source}
    week = []
    for index in range(5):
        day = monday + timedelta(days=index)
        raw_day = raw_week.get(day, {})
        state = raw_day.get("state", "none")
        if not raw_week:
            # a week summary is stored on its Monday but says nothing about that day
            answered_days = {view.day for view in own_views
                             if view.weekly is None or view.weekly["scope"] == weekly.SCOPE_DAY}
            state = "done" if day in answered_days else "today" if day == today else "none"
        description_key = ("c6u.ws_abs" if state.startswith("abs") else "c6u.ws_off" if state.startswith("off")
                           else "r9r.week.missed" if state == "missed" else "")
        week.append({"day": day, "label": t(f"weekday.{index}")[:1].upper(),
                     "state": state, "done": state == "done", "today": state.endswith("today"),
                     "description": t(description_key, day=_day_text(day, t)) if description_key else ""})
    recent = own_views[0] if own_views else None
    coming = None
    if groups:
        for card in groups[0]["cards"]:
            st = card["stage"]
            if st.periodicity == P.DAILY and st.end_date and today < st.end_date:
                coming = {"title": C.tr(st.name, lang), "day": today + timedelta(days=1),
                          "time": P.effective_reminder_time(st).strftime("%H:%M")}
                break
    # Results cards stay in the context of the page: when a project is opened (?project=)
    # only that project's results are offered (other projects are one click away in the
    # project switcher); the cross-project Today (no project) lists every readable project.
    readable = [m for m in access.memberships(db, user.email) if m.role in RESPONDENT_ROLES and
                (requested is None or m.project_id == requested) and
                core9.member_capabilities(m.project_id, user.email, db)["submissions"]]
    local_now = to_local(_ctx(request).now(), _ctx(request).settings.tz)
    return {"groups": groups, "today": today, "today_text": _day_text(today, t, with_year=True),
            "done": done, "total": total, "percent": round(100 * done / total) if total else 100,
            # r16: greeting by the time of day in the app's zone; the sentence counts the cards shown as due
            "greeting_key": f"r9r17t.hello.{day_part(local_now.hour)}",
            "due_text": _due_sentence(t, lang, user.answer_role, total - done, done),
            "project_id": selected_id, "week": week, "coming": coming, "recent": recent,
            "recent_text": ("" if recent is None else recent.weekly["label"]
                            if recent.weekly and recent.weekly["scope"] == weekly.SCOPE_WEEK
                            else _day_text(recent.day, t)),
            "role": user.answer_role, "student": user.answer_role == STUDENT,
            "parent": user.answer_role == PARENT, "teacher": user.answer_role == TEACHER,
            "results_projects": [(m.project_id, C.campaign_name(db.get(Campaign, m.project_id), lang))
                                 for m in readable if db.get(Campaign, m.project_id) is not None],
            "notice": request.query_params.get("no_lesson") == "marked"}


@router.get("/fill")
def today_page(request: Request, user=Depends(_respondent), db: Session = Depends(_db)):
    return _render(request, "user9/today.html", _today_model(request, db, user))


@router.get("/student")
def student_today(request: Request, user=Depends(_respondent), db: Session = Depends(_db)):
    if user.answer_role != STUDENT:
        raise _ctx(request).Denied("forbidden")
    return _render(request, "user9/today.html", _today_model(request, db, user))


@router.get("/parent")
def parent_today(request: Request, user=Depends(_respondent), db: Session = Depends(_db)):
    if user.answer_role != PARENT:
        raise _ctx(request).Denied("forbidden")
    return _render(request, "user9/today.html", _today_model(request, db, user))


@router.post("/fill/{sid}/no-lesson")
async def no_lesson(request: Request, sid: int, user=Depends(_respondent), db: Session = Depends(_db)):
    st, role = _stage(db, request, sid, user)
    if role != TEACHER:
        raise _ctx(request).Denied("forbidden")
    form = await _ctx(request).read_form(request)
    day = _parse_day(_first(form, "day"))
    subject_id = _parse_id(_first(form, "subject_id"), _ctx(request).max_db_id)
    if st.periodicity != P.CUSTOM or day is None or subject_id is None:
        raise _ctx(request).NotFound()
    if _first(form, "confirm") != "1":
        lang, t = _lang(request)
        subject = lists.valid_item(db, lists.SUBJECT, subject_id, allow_hidden=True)
        return _render(request, "user9/no_lesson_confirm.html", {
            "stage": st, "day": day, "day_text": _day_text(day, t, with_year=True),
            "subject_id": subject_id, "subject": lists.label(subject, lang) if subject else ""})
    _row, error = S.mark_no_lesson(db, st, user.email, day, subject_id, _ctx(request).today(), role=role)
    if error:
        raise _ctx(request).Denied(error)
    db.commit()
    return _ctx(request).redirect(f"/fill?project={st.campaign_id}&no_lesson=marked")


@router.post("/fill/{sid}/no-lesson/undo")
async def undo_no_lesson(request: Request, sid: int, user=Depends(_respondent), db: Session = Depends(_db)):
    st, role = _stage(db, request, sid, user)
    form = await _ctx(request).read_form(request)
    day = _parse_day(_first(form, "day"))
    subject_id = _parse_id(_first(form, "subject_id"), _ctx(request).max_db_id)
    if day is None or subject_id is None:
        raise _ctx(request).NotFound()
    error = S.unmark_no_lesson(db, st, user.email, day, subject_id, _ctx(request).today(), role=role)
    if error:
        raise _ctx(request).Denied(error)
    db.commit()
    return _ctx(request).redirect(f"/fill?project={st.campaign_id}")


# ---------------------------------------------------------------- fill / draft / review

@router.get("/fill/{sid}")
def fill_page(request: Request, sid: int, user=Depends(_respondent), db: Session = Depends(_db)):
    st, role = _stage(db, request, sid, user)
    section_value = _parse_id(request.query_params.get("section"), 10_000)
    section = section_value - 1 if section_value else None
    part = (_parse_id(request.query_params.get("part"), 1_000) or 1) - 1
    model = _form_model(request, db, user, st, role, section_index=section,
                        part_index=part if section is not None else 0)
    if model["existing"] is not None:
        from .questions import answers_display
        entry = model["existing"]
        lang, t = _lang(request)
        questions = F.form_questions(db, entry.stage_id, stored=entry.answers, role=role)
        return _render(request, "user9/submission_view.html", {
            "entry": entry, "title": C.tr(st.name, lang), "project_id": st.campaign_id,
            "answers": answers_display(questions, entry.answers or {}, lang, t),
            "answer_sections": _grouped_answers(db, entry, lang, t),
            "deadline": _deadline(entry, request), "period": model["period"],
            "editable": F.can_edit(db, entry, user.id, user.email, role, _ctx(request).today())})
    if ("section" not in request.query_params and "part" not in request.query_params and
            model["draft"] is not None):
        target_section, target_part, question_id = _resume_target(model["sections"], model["stored"])
        query = f"section={target_section + 1}&part={target_part + 1}"
        if model["query_suffix"]:
            query += f"&{model['query_suffix']}"
        anchor = f"#q-{question_id}" if question_id else ""
        return _ctx(request).redirect(f"/fill/{sid}?{query}{anchor}")
    # weekly: the period is chosen on the first screen, so it opens with its questions for every role (mockup 5)
    if section is None and role == PARENT and len(model["sections"]) > 1 and not model["weekly"]:
        model = _form_model(request, db, user, st, role, section_index=0)
        model["show_parent_overview"] = True
    elif section is None:
        model = _form_model(request, db, user, st, role, section_index=0, period=model["period_key"])
    return _render(request, "user9/fill.html", model)


def _period_problem(request: Request, db: Session, user, st: Stage, role: str, rows: dict, problem: str,
                    source: str, target: str, action: str, questions: list[dict], form: dict[str, list]):
    """The chosen period was refused: keep what was typed with the period the page was opened for, and ask again."""
    _lang_code, t = _lang(request)
    if source and (any(row.key == source for row in _all_choices(rows)) or
                   core9.load_draft(db, user.email, st.id, _period_slot(source)) is not None):
        values, errors = _merge_draft(db, user, st, _period_slot(source), questions, form,
                                      _ctx(request).now(), _ctx(request).today())
    else:
        values, errors = _partial_answers(questions, form, _ctx(request).today())
    if action == "autosave":
        return JSONResponse({"ok": False, "error": "period", "message": t(f"wk.resp.period.err_{problem}")},
                            status_code=422)
    shown = next((row for row in _all_choices(rows) if row.key == source and not row.taken), _default_choice(rows))
    model = _form_model(request, db, user, st, role, section_index=0, errors=errors, values=values,
                        period=shown.key, period_from=source, period_error=problem)
    if problem == "in_progress":
        model["period_other"] = f"/fill/{st.id}?period={target}"
    return _render(request, "user9/fill.html", model, status=422)


@router.post("/fill/{sid}")
async def fill_post(request: Request, sid: int, background: BackgroundTasks,
                    user=Depends(_respondent), db: Session = Depends(_db)):
    st, role = _stage(db, request, sid, user)
    form = await _ctx(request).read_form(request)
    is_weekly = _is_weekly(st)
    period_rows: dict[str, list] = {}
    period = period_from = period_error = ""
    if is_weekly:
        period_rows = _week_rows(request, db, st, user)
        choice, period_from, period_error = _posted_period(request, db, st, user, period_rows, form)
        period = choice.key if choice is not None else ""
        slot_key, subject_id = _period_slot(period), None
        expected_day = choice.start if choice is not None else _ctx(request).today()
        existing = F.period_entry(db, st.id, user.id, period) if choice is not None and choice.taken else None
    else:
        slot_key, expected_day, subject_id, existing = _slot(db, request, st, role, user, form)
    requested_action = _first(form, "action") or None
    if existing is not None:
        if requested_action == "autosave":
            return JSONResponse({"ok": False, "error": "submitted"}, status_code=409)
        return _ctx(request).redirect(f"/entries/{existing.id}/view")
    explicit_action = requested_action
    action = explicit_action or "submit"
    lang, t = _lang(request)
    raw = _questions(db, st, role)
    if explicit_action is None:
        allowed = {q["id"] for q in raw if q["type"] not in ("r8_category", "r8_group")}
        known = {q["id"] for q in _questions(db, st, None)
                 if q["type"] not in ("r8_category", "r8_group")}
        denied = sorted((set(form) & known) - allowed)
        if denied:
            submitted = {key: values if len(values) > 1 else values[0]
                         for key, values in form.items() if key != "csrf_token"}
            model = _form_model(request, db, user, st, role, section_index=0,
                                values=submitted, period=period)
            model.update({"review_errors": {key: "invalid" for key in denied},
                          "unresolved": [], "query": ""})
            return _render(request, "user9/review.html", model, status=422)
    sections = _sectionize(raw, lang, t, C.tr(st.name, lang))
    section_value = _parse_id(_first(form, "section"), len(sections))
    section_index = section_value - 1 if section_value else None
    part_index = 0
    if section_index is not None:
        parts = sections[section_index]["parts"]
        part_index = min(max((_parse_id(_first(form, "part"), len(parts)) or 1) - 1, 0), len(parts) - 1)
    # only the posted part's questions: an unchecked checkbox list elsewhere is not "cleared"
    section_questions = sections[section_index]["parts"][part_index]["raw"] if section_index is not None else []
    joined = False
    if is_weekly:
        if not period_error and _period_slot(period_from) != slot_key:
            moved = _move_draft(db, user, st, _period_slot(period_from), slot_key)
            joined = moved == "joined"
            period_error = "in_progress" if moved == "conflict" else ""
        if period_error:
            return _period_problem(request, db, user, st, role, period_rows, period_error, period_from, period,
                                   action, section_questions, form)
    if section_index is not None:
        merged, partial_errors = _merge_draft(
            db, user, st, slot_key, section_questions, form, _ctx(request).now(), _ctx(request).today(),
            keep_saved=joined)
        if partial_errors:
            if action == "review":
                core9.request_draft_review(db, user.email, st.id, slot_key, _ctx(request).now())
                db.commit()
            if action == "autosave":
                return JSONResponse({"ok": False, "errors": partial_errors}, status_code=422)
            return _render(request, "user9/fill.html", _form_model(
                request, db, user, st, role, section_index=section_index,
                errors=partial_errors, values=merged, part_index=part_index, period=period), status=422)
    elif explicit_action:
        draft = core9.load_draft(db, user.email, st.id, slot_key)
        merged = dict(draft.answers or {}) if draft else {}
    else:
        merged, partial_errors = _merge_draft(
            db, user, st, slot_key, [q for q in raw if q["type"] not in ("r8_category", "r8_group")],
            form, _ctx(request).now(), _ctx(request).today())
        if partial_errors:
            model = _form_model(request, db, user, st, role, section_index=0,
                                errors=partial_errors, values=merged, period=period)
            return _render(request, "user9/fill.html", model, status=422)
    # A scheduled lesson owns its date and subject.  They are displayed as
    # lesson context rather than editable questionnaire fields, but remain
    # stored as ordinary answers for exports and existing data consumers.
    if st.periodicity == P.CUSTOM:
        for question in raw:
            if question["type"] == "date":
                merged[question["id"]] = expected_day.isoformat()
            elif question["type"] == "subject" and subject_id is not None:
                merged[question["id"]] = subject_id
        core9.save_draft(db, user.email, st.id, slot_key, merged, _ctx(request).now())
        db.commit()
    if action == "review":
        core9.request_draft_review(db, user.email, st.id, slot_key, _ctx(request).now())
        db.commit()
    if action == "autosave":
        saved_at = to_local(_ctx(request).now(), _ctx(request).settings.tz).strftime("%H:%M")
        reply = {"ok": True, "saved_at": saved_at}
        if is_weekly:
            reply["period"] = period              # where the draft now lives: the page's next save starts there
            if joined:                            # the chosen period had saved answers this page does not show
                reply["open"] = f"/fill/{sid}?section=1&part=1&period={period}"
        return JSONResponse(reply)
    query = (f"period={period}" if is_weekly else
             f"day={expected_day.isoformat()}&subject_id={subject_id}" if subject_id else "")
    extra = f"&{query}" if query else ""
    if section_index is not None and action in ("continue", "back"):
        last_part = len(sections[section_index]["parts"]) - 1
        if action == "back" and part_index > 0:
            return _ctx(request).redirect(f"/fill/{sid}?section={section_index + 1}&part={part_index}{extra}")
        if action == "continue" and part_index < last_part:
            return _ctx(request).redirect(f"/fill/{sid}?section={section_index + 1}&part={part_index + 2}{extra}")
    if action == "continue" and section_index is not None and section_index + 1 < len(sections):
        return _ctx(request).redirect(f"/fill/{sid}?section={section_index + 2}{extra}")
    if action in ("save", "continue", "back"):
        part_query = f"&part={part_index + 1}" if part_index else ""
        target = (f"/fill/{sid}?section={section_index + 1 if section_index is not None else 1}"
                  f"{part_query}&saved=1{extra}")
        return _ctx(request).redirect(target)
    submit_questions = raw
    if is_weekly:
        # the date question is not asked: its answer is the chosen day, or the Monday of the chosen week
        submit_questions = with_fixed_date(F.form_questions(db, st.id, role=role), expected_day)
        asked_date = date_question(submit_questions)
        if asked_date is not None:
            merged = {**merged, asked_date["id"]: expected_day.isoformat()}
    all_form = {key: value if isinstance(value, list) else [value]
                for key, value in answers_to_form_values(merged).items()}
    _answers, errors = validate_answers(submit_questions, all_form, today=_ctx(request).today())
    if errors:
        # A matrix reports cell-level problems.  Return directly to the part
        # containing it so every missing/invalid cell is marked beside its
        # own radio group; ordinary questions keep the established review
        # summary flow below.
        matrix_qid = next((key for key, value in errors.items() if isinstance(value, dict)), None)
        if matrix_qid is not None:
            for matrix_section, section_row in enumerate(sections):
                for matrix_part, part_row in enumerate(section_row["parts"]):
                    if any(q["id"] == matrix_qid for q in part_row["raw"]):
                        return _render(request, "user9/fill.html", _form_model(
                            request, db, user, st, role, section_index=matrix_section,
                            errors=errors, values=merged, part_index=matrix_part, period=period), status=422)
        by_section = []
        for index, section_row in enumerate(sections):
            problem_ids = [q["id"] for q in section_row["raw"] if q["id"] in errors]
            if problem_ids:
                first_part = next(number for number, part_row in enumerate(section_row["parts"], 1)
                                  if any(q["id"] == problem_ids[0] for q in part_row["raw"]))
                missing = sum(1 for qid in problem_ids if errors[qid] == "required")
                by_section.append({"index": index + 1, "name": section_row["name"],
                                   "count": len(problem_ids), "first": problem_ids[0],
                                   "part": first_part,
                                   # Round 15: an answer that is there but no longer passes is "to correct"
                                   "missing": missing, "fix": len(problem_ids) - missing})
        model = _form_model(request, db, user, st, role, period=period)
        model.update({"review_errors": errors, "unresolved": by_section, "query": query})
        return _render(request, "user9/review.html", model, status=422)
    if action == "review":
        model = _form_model(request, db, user, st, role, period=period)
        model.update({"review_errors": {}, "unresolved": [], "query": query})
        return _render(request, "user9/review.html", model)
    if is_weekly:
        core9.save_draft(db, user.email, st.id, slot_key, merged, _ctx(request).now())
        db.commit()
    try:
        entry = core9.promote_draft_to_entry(
            db, user.email, st.id, slot_key, user_id=user.id, role=role,
            now_utc=_ctx(request).now(), tz=_ctx(request).settings.tz, questions=submit_questions)
    except F.FillError as exc:
        if not is_weekly:
            raise
        if exc.entry_id is not None:              # sent from another tab or device meanwhile
            return _ctx(request).redirect(f"/entries/{exc.entry_id}/view")
        raise _ctx(request).Denied("closed")
    except core9.DraftValidationError as exc:
        model = _form_model(request, db, user, st, role, errors=exc.errors, period=period)
        return _render(request, "user9/review.html", {**model, "review_errors": exc.errors,
                                                       "unresolved": [], "query": query}, status=422)
    state = request.app.state
    background.add_task(mailer.notify_new_entry, state.sessionmaker, _ctx(request).settings,
                        state.translations, state.mail_sender, qstore.load_all, entry.id)
    # Keep the pre-R9 one-shot POST contract for old clients.  New R9 forms
    # always send an explicit action and land on the confirmation sheet.
    if explicit_action is None:
        return _ctx(request).redirect("/fill")
    return _ctx(request).redirect(f"/entries/{entry.id}/saved")


# ---------------------------------------------------------------- own submissions / edit / confirmation

def _own_entries(request: Request, db: Session, user) -> list:
    raw_project = request.query_params.get("project")
    project_id = _parse_id(raw_project, _ctx(request).max_db_id) if raw_project else None
    if raw_project and (project_id is None or not access.can_see_project(db, project_id, user.email)):
        raise _ctx(request).Denied("forbidden")
    lang, t = _lang(request)
    return list_entries(db, user, EntryFilters(campaign_id=project_id), lang, t,
                        _ctx(request).settings.tz, _ctx(request).settings, today=_ctx(request).today())


ENTRY_PAGE = 20


def _page_number(request: Request) -> int:
    try:
        return max(1, min(10_000, int(request.query_params.get("page", "1"))))
    except ValueError:
        return 1


def _entry_when(view, today: date, t) -> str:
    """Submission moment as in the round-9 lists: "Today · 08:42", "Yesterday · 19:18",
    "Tuesday · 19:25" within the last week, the short date otherwise."""
    created = view.created_local
    day = created.date()
    if day == today:
        label = t("r9r.today.word")
    elif day == today - timedelta(days=1):
        label = t("r9r.yesterday")
    elif today - timedelta(days=6) <= day < today:
        label = t(f"weekday.{day.weekday()}")
    else:
        label = _day_text(day, t)
    return t("r9r.when", day=label, time=created.strftime("%H:%M"))


def _entry_rows(db: Session, views: list, lang: str, t, today: date, reader=None) -> list[dict]:
    """Display fields shared by the respondent and reader submission lists: the plain
    questionnaire name (+ lesson subject) and the relative submission moment. ``reader`` (the viewer of a
    reader list) adds the "Sent late" mark; a respondent's own list never has it."""
    subjects: dict[int, str] = {}
    rows = []
    for view in views:
        stage = view.entry.stage
        title = C.tr(stage.name, lang) if stage is not None else view.stage_title
        subject_id = view.entry.subject_id
        if subject_id:
            if subject_id not in subjects:
                item = lists.valid_item(db, lists.SUBJECT, subject_id, allow_hidden=True)
                subjects[subject_id] = lists.label(item, lang) if item else ""
            if subjects[subject_id]:
                title = f"{title} · {subjects[subject_id]}"
        rows.append({"view": view, "title": title or t("r9r.submission"), "period": view.weekly,
                     "late": t("wk.label.late") if reader is not None and view.sent_late(db, reader.id) else "",
                     "when": _entry_when(view, today, t)})
    return rows


@router.get("/entries")
def my_submissions(request: Request, user=Depends(_respondent), db: Session = Depends(_db)):
    views = _own_entries(request, db, user)
    lang, t = _lang(request)
    today = _ctx(request).today()
    page = _page_number(request)
    shown = views[:page * ENTRY_PAGE]
    rows = _entry_rows(db, shown, lang, t, today)
    archived = _archived_project_ids(db, [row["view"].entry for row in rows])
    for row in rows:
        row["deadline"] = _deadline(row["view"].entry, request)
        # Round 10 (owner): own submissions of an archived project stay readable, never editable.
        row["archived"] = _entry_project_id(row["view"].entry) in archived
        if row["archived"]:
            row["view"].editable = False
    raw_project = request.query_params.get("project")
    project = db.get(Campaign, _parse_id(raw_project, _ctx(request).max_db_id)) if raw_project else None
    from .entryviews import group_by_day
    return _render(request, "user9/submissions.html", {
        "rows": rows, "days": group_by_day(views), "thanks": [], "cards": [],
        "total": len(views), "has_more": len(shown) < len(views), "next_page": page + 1,
        "next_anchor": views[len(shown)].id if len(shown) < len(views) else None,
        "project_id": project.id if project else None,
        "project_name": C.campaign_name(project, lang) if project else "",
        "can_delete": user.role == TEACHER,
        "project_archived": bool(project is not None and project.archived_at is not None),
    })


def _entry_project_id(entry: Entry) -> int | None:
    return entry.stage.campaign_id if entry.stage is not None else None


def _archived_project_ids(db: Session, entries) -> set[int]:
    ids = {pid for pid in (_entry_project_id(entry) for entry in entries) if pid is not None}
    if not ids:
        return set()
    return set(db.scalars(select(Campaign.id).where(Campaign.id.in_(ids),
                                                    Campaign.archived_at.is_not(None))).all())


def _own_entry(request: Request, db: Session, user, entry_id: int, *, editable: bool = False) -> Entry:
    entry = db.get(Entry, entry_id) if 0 < entry_id <= _ctx(request).max_db_id else None
    if entry is None or entry.user_id != user.id:
        raise _ctx(request).NotFound()
    stage = entry.stage or (C.legacy_stage(db) if not access.has_modern_projects(db) else None)
    if stage is None:
        raise _ctx(request).NotFound()
    role = _project_role(db, stage.campaign_id, user)
    if role not in RESPONDENT_ROLES:
        raise _ctx(request).Denied("forbidden")
    if editable and stage.campaign is not None and stage.campaign.archived_at is not None:
        raise _ctx(request).Denied("archived")
    if editable and not F.can_edit(db, entry, user.id, user.email, role, _ctx(request).today()):
        raise _ctx(request).Denied("closed")
    return entry


@router.get("/entries/{entry_id}/saved")
def saved(request: Request, entry_id: int, user=Depends(_respondent), db: Session = Depends(_db)):
    entry = _own_entry(request, db, user, entry_id)
    lang, _t = _lang(request)
    role = _project_role(db, entry.stage.campaign_id, user)
    questions = _questions(db, entry.stage, role, stored=entry.answers)
    total = sum(question["type"] not in ("r8_category", "r8_group") for question in questions)
    asked_date = date_question(F.form_questions(db, entry.stage_id, role=role)) if _is_weekly(entry.stage) else None
    answers = len(entry.answers or {}) - bool(asked_date and asked_date["id"] in (entry.answers or {}))
    return _render(request, "user9/confirmation.html", {
        "entry": entry, "title": C.tr(entry.stage.name, lang),
        "answers": answers, "total": total,
        "saved_at": _date_time(entry.updated_at, request), "deadline": _deadline(entry, request),
        "edited": request.query_params.get("edited") == "1", "project_id": entry.stage.campaign_id,
        "first_name": (user.name or "").split()[0] if (user.name or "").strip() else "",
        "next_task": _next_daily_task(entry.stage, _ctx(request).today(), lang, _t)})


def _next_daily_task(st: Stage, today: date, lang: str, t) -> dict | None:
    """The "Next" card of the confirmation (resp-16): same rule as Today's "Coming up" —
    a daily questionnaire that still runs tomorrow opens again at its reminder time."""
    if st.periodicity != P.DAILY or not st.end_date or today >= st.end_date:
        return None
    tomorrow = today + timedelta(days=1)
    weekday = t(f"weekday.{tomorrow.weekday()}")
    return {"title": C.tr(st.name, lang), "weekday": weekday if lang == "en" else weekday.lower(),
            "time": P.effective_reminder_time(st).strftime("%H:%M")}


def _grouped_answers(db: Session, entry, lang: str, t) -> dict:
    """The submission's answers with current headings, grouped by category (Round 12)."""
    from .entryviews import _answer_items, answer_sections
    return answer_sections(_answer_items(db, entry, qstore.load_all(db), lang, t))


@router.get("/entries/{entry_id}/view")
def view_submission(request: Request, entry_id: int, user=Depends(_respondent), db: Session = Depends(_db)):
    entry = _own_entry(request, db, user, entry_id)
    lang, t = _lang(request)
    from .questions import answers_display
    questions = F.form_questions(db, entry.stage_id, stored=entry.answers,
                                 role=_project_role(db, entry.stage.campaign_id, user))
    return _render(request, "user9/submission_view.html", {
        "entry": entry, "title": C.tr(entry.stage.name, lang),
        "project_id": entry.stage.campaign_id,
        "answers": answers_display(questions, entry.answers or {}, lang, t),
        "answer_sections": _grouped_answers(db, entry, lang, t),
        "deadline": _deadline(entry, request), "period": weekly_period(entry.stage, entry.period_key, t),
        "archived": entry.stage.campaign.archived_at is not None,
        "editable": entry.stage.campaign.archived_at is None and F.can_edit(
            db, entry, user.id, user.email, _project_role(db, entry.stage.campaign_id, user),
            _ctx(request).today())})


@router.get("/entries/{entry_id}/edit")
def edit_submission(request: Request, entry_id: int, user=Depends(_respondent), db: Session = Depends(_db)):
    entry = _own_entry(request, db, user, entry_id, editable=True)
    stage = entry.stage or C.legacy_stage(db)
    section = (_parse_id(request.query_params.get("section"), 10_000) or 1) - 1
    part = (_parse_id(request.query_params.get("part"), 1_000) or 1) - 1
    role = _project_role(db, stage.campaign_id, user)
    model = _form_model(request, db, user, stage, role, section_index=section,
                        mode="edit", entry=entry, part_index=part)
    model["entry_id"] = entry.id
    model["deadline"] = _deadline(entry, request)
    tz = _ctx(request).settings.tz
    model["submitted_time"] = to_local(entry.created_at, tz).strftime("%H:%M")
    model["edited_at"] = (_date_time(entry.updated_at, request)
                          if entry.updated_at and entry.updated_at != entry.created_at else "")
    return _render(request, "user9/edit.html", model)


@router.post("/entries/{entry_id}")
async def edit_submission_post(request: Request, entry_id: int, user=Depends(_respondent),
                               db: Session = Depends(_db)):
    entry = _own_entry(request, db, user, entry_id, editable=True)
    form = await _ctx(request).read_form(request)
    stage = entry.stage or C.legacy_stage(db)
    role = _project_role(db, stage.campaign_id, user)
    questions = _questions(db, stage, role, stored=entry.answers)
    # weekly: the stored date is the period the answer was sent for; an edit neither shows nor changes it
    asked_date = date_question(F.form_questions(db, stage.id, role=role)) if _is_weekly(stage) else None
    if asked_date is not None:
        form.pop(asked_date["id"], None)
    lang, t = _lang(request)
    sections = _sectionize(questions, lang, t, C.tr(stage.name, lang))
    if not _first(form, "action"):
        answers, errors = validate_answers(questions, form, today=_ctx(request).today())
        if errors:
            section = 0
            submitted = {key: values if len(values) > 1 else values[0]
                         for key, values in form.items() if key != "csrf_token"}
            model = _form_model(request, db, user, stage, role, section_index=section,
                                errors=errors, values=submitted,
                                mode="edit", entry=entry)
            model["entry_id"] = entry.id
            model["deadline"] = _deadline(entry, request)
            return _render(request, "user9/edit.html", model, status=422)
        F.update_entry(db, entry, answers, _ctx(request).now(), _ctx(request).settings.tz, questions)
        return _ctx(request).redirect("/entries")
    section = (_parse_id(_first(form, "section"), len(sections)) or 1) - 1
    parts = sections[section]["parts"]
    part = min(max((_parse_id(_first(form, "part"), len(parts)) or 1) - 1, 0), len(parts) - 1)
    partial, partial_errors = _partial_answers(parts[part]["raw"], form, _ctx(request).today())
    merged = dict(entry.answers or {})
    if asked_date is not None:
        merged.pop(asked_date["id"], None)        # kept by update_entry with the other answers not asked here
    for key, value in partial.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    all_form = {key: value if isinstance(value, list) else [value]
                for key, value in answers_to_form_values(merged).items()}
    answers, errors = validate_answers(questions, all_form, today=_ctx(request).today())
    errors.update(partial_errors)
    changed = {key for key, value in answers.items() if (entry.answers or {}).get(key) != value}
    if errors:
        model = _form_model(request, db, user, stage, role, section_index=section,
                            errors=errors, values=merged, mode="edit", entry=entry, changed=changed,
                            part_index=part)
        model["entry_id"] = entry.id
        model["deadline"] = _deadline(entry, request)
        return _render(request, "user9/edit.html", model, status=422)
    F.update_entry(db, entry, answers, _ctx(request).now(), _ctx(request).settings.tz, questions)
    if not _first(form, "action"):
        return _ctx(request).redirect("/entries")
    if _first(form, "action") in ("continue", "back"):     # move between parts of a long section
        target = part + 1 if _first(form, "action") == "continue" else part - 1
        target = min(max(target, 0), len(parts) - 1)
        return _ctx(request).redirect(f"/entries/{entry.id}/edit?section={section + 1}&part={target + 1}")
    return _ctx(request).redirect(f"/entries/{entry.id}/saved?edited=1")


# ---------------------------------------------------------------- parent absences

def _absence_project(request: Request, db: Session, user, raw: Any = None) -> tuple[Campaign, bool]:
    supplied = raw if raw is not None else request.query_params.get("project")
    pid = _parse_id(supplied, _ctx(request).max_db_id)
    if supplied not in (None, "") and pid is None:
        raise _ctx(request).NotFound()
    memberships = access.memberships(db, user.email)
    if pid is None:
        pid = next((m.project_id for m in memberships if m.role == PARENT), None)
    if pid is None:
        pid = next((m.project_id for m in memberships if m.is_admin), None)
    if pid is None:
        raise _ctx(request).Denied("forbidden")
    project = db.get(Campaign, pid) if pid else None
    if project is None or project.student_id is None:
        raise _ctx(request).NotFound()
    member = access.membership(db, project.id, user.email)
    manager = access.can_manage_project(db, project.id, user.email)
    if not manager and (member is None or member.role != PARENT):
        raise _ctx(request).Denied("forbidden")
    return project, manager


def _absence_model(request: Request, db: Session, user, *, values=None, errors=None, project=None) -> dict:
    from baltcore_auth import Account
    from .anonymity import AnonCache
    from . import holidays as H
    if project is None:
        project, manager = _absence_project(request, db, user)
    else:
        manager = access.can_manage_project(db, project.id, user.email)
    lang, t = _lang(request)
    absences = H.list_absences(db, project.student_id)
    emails = {row.created_by for row in absences}
    accounts = {row.email: row for row in db.scalars(select(Account).where(Account.email.in_(emails))).all()} \
        if emails else {}
    rows = []
    anon = AnonCache(db)
    for row in absences:
        account = accounts.get(row.created_by)
        actor = account.name if account and account.name else row.created_by
        if anon.is_anonymous(row.created_by, row.created_by_role or TEACHER):
            actor = anon.label(row.created_by, t, lang)
        rows.append({"row": row, "actor": actor, "recorded": _date_time(row.created_at, request),
                     # one form for the whole list (N10): "18 Nov 2026" / "5–6 Oct 2026"
                     "from": datefmt.range_(row.start, row.end, t),
                     "to": "",
                     "can_change": manager,
                     "can_edit": manager or _parent_may_edit(row, user, _ctx(request).today())})
    student = db.get(Student, project.student_id)
    student_label = student.label.split(" · ", 1)[0] if student else ""
    if lang == "fr":
        first = next((char.lower() for char in student_label if char.isalpha()), "")
        title_key = "r9r.abs.title_vowel" if first in "aàâäeéèêëiîïoôöuùûüyÿh" else "r9r.abs.title"
    elif lang == "en":
        title_key = "r9r.abs.title_s" if student_label.rstrip().lower().endswith("s") else "r9r.abs.title"
    else:
        title_key = "r9r.abs.title"
    return {"project": project, "project_id": project.id, "manager": manager, "rows": rows,
            "project_name": C.campaign_name(project, lang),
            "student_label": student_label, "absence_title": t(title_key, student=student_label),
            "today_year": _ctx(request).today().year,
            "values": values or {}, "errors": errors or {},
            "min_day": H.absence_window_start(_ctx(request).today()), "max_days": H.PARENT_MAX_DAYS,
            "show_form": request.query_params.get("new") != "0" or bool(errors)}


@router.get("/absences")
def absences_page(request: Request, user=Depends(_user), db: Session = Depends(_db)):
    return _render(request, "user9/absences.html", _absence_model(request, db, user))


@router.post("/absences")
async def absences_add(request: Request, background: BackgroundTasks,
                       user=Depends(_user), db: Session = Depends(_db)):
    from . import holidays as H
    form = await _ctx(request).read_form(request)
    project, manager = _absence_project(request, db, user, _first(form, "project"))
    if not manager and _project_role(db, project.id, user) != PARENT:
        raise _ctx(request).Denied("forbidden")
    if not _first(form, "end"):
        form["end"] = [_first(form, "start")]
    by_role = "admin" if manager else "parent"
    values, errors, data = H.validate_absence_form(form, by_role, _ctx(request).today())
    note = _first(form, "note").strip()
    values["note"] = note
    if len(note) > 300:
        errors["note"] = "error.too_long"
    if errors:
        return _render(request, "user9/absences.html",
                       _absence_model(request, db, user, values=values, errors=errors, project=project), status=422)
    absence = H.add_absence(db, data, user.email, by_role, _ctx(request).now(), student_id=project.student_id)
    absence.note = note or None
    db.commit()
    if not manager:
        state = request.app.state
        background.add_task(scheduler.notify_parent_absence, state.sessionmaker, _ctx(request).settings,
                            state.translations, lambda settings, message: state.mail_sender(settings, message),
                            state.student_label, absence.id)
    flash.saved(request)  # Round 13: "Saved at HH:MM" on the next page
    return _ctx(request).redirect(f"/absences?project={project.id}")


def _parent_may_edit(row: Absence, user, today: date) -> bool:
    """A parent edits only an absence she recorded herself, and only while it is inside the
    window in which she could record it (start ≥ today − 14 days, same rule as adding)."""
    from . import holidays as H
    return (norm(row.created_by or "") == norm(user.email) and (row.created_by_role or "") == "parent"
            and row.start >= H.absence_window_start(today))


def _managed_absence(request: Request, db: Session, user, aid: int,
                     project_raw: Any = None, *, own_parent: bool = False) -> tuple[Campaign, Absence]:
    project, manager = _absence_project(request, db, user, project_raw)
    row = db.get(Absence, aid) if 0 < aid <= _ctx(request).max_db_id else None
    if manager:
        if row is None or row.student_id != project.student_id:
            raise _ctx(request).NotFound()
        return project, row
    if not own_parent:
        raise _ctx(request).Denied("forbidden")
    if row is None or row.student_id != project.student_id:
        raise _ctx(request).NotFound()
    if not _parent_may_edit(row, user, _ctx(request).today()):
        raise _ctx(request).Denied("forbidden")
    return project, row


@router.get("/absences/{aid}/edit")
def absence_edit(request: Request, aid: int, user=Depends(_user), db: Session = Depends(_db)):
    project, row = _managed_absence(request, db, user, aid, own_parent=True)
    return _render(request, "user9/absence_edit.html", {
        "project": project, "project_id": project.id, "row": row,
        "project_name": C.campaign_name(project, _lang(request)[0]),
        "values": {"start": row.start.isoformat(), "end": row.end.isoformat(), "category": row.category,
                   "note": row.note or ""},
        "errors": {}, **_absence_limits(request, db, project, user),
    })


def _absence_limits(request: Request, db: Session, project: Campaign, user) -> dict:
    """Values the absence error messages and the parent's date picker need."""
    from . import holidays as H
    return {"manager": access.can_manage_project(db, project.id, user.email),
            "min_day": H.absence_window_start(_ctx(request).today()), "max_days": H.PARENT_MAX_DAYS}


@router.post("/absences/{aid}")
async def absence_update(request: Request, aid: int, user=Depends(_user), db: Session = Depends(_db)):
    from . import holidays as H
    form = await _ctx(request).read_form(request)
    project, row = _managed_absence(request, db, user, aid, _first(form, "project"), own_parent=True)
    manager = access.can_manage_project(db, project.id, user.email)
    if not _first(form, "end"):
        form["end"] = [_first(form, "start")]
    values, errors, data = H.validate_absence_form(form, "admin" if manager else "parent",
                                                   _ctx(request).today())
    note = _first(form, "note").strip()
    values["note"] = note
    if len(note) > 300:
        errors["note"] = "error.too_long"
    if errors:
        return _render(request, "user9/absence_edit.html", {
            "project": project, "project_id": project.id, "row": row,
            "project_name": C.campaign_name(project, _lang(request)[0]),
            "values": values, "errors": errors, **_absence_limits(request, db, project, user),
        }, status=422)
    row.start, row.end, row.category, row.note = data["start"], data["end"], data["category"], note or None
    db.commit()
    flash.saved(request)  # Round 13: "Saved at HH:MM" on the next page
    return _ctx(request).redirect(f"/absences?project={project.id}")


@router.post("/absences/{aid}/delete")
async def absence_delete(request: Request, aid: int, user=Depends(_user), db: Session = Depends(_db)):
    from . import holidays as H
    form = await _ctx(request).read_form(request)
    project, row = _managed_absence(request, db, user, aid, _first(form, "project"))
    H.delete_absence(db, row)
    db.commit()
    return _ctx(request).redirect(f"/absences?project={project.id}")


# ---------------------------------------------------------------- reader start and Submissions

def _reader_projects(db: Session, user) -> list[Campaign]:
    ids = read_campaign_ids(db, user.email)
    rows = list(db.scalars(select(Campaign).where(Campaign.id.in_(ids), Campaign.status != C.DRAFT)).all()) if ids else []
    return sorted(rows, key=lambda c: (c.start_date is None, c.start_date or date.max, c.id), reverse=True)


def _pick_reader_project(request: Request, db: Session, user) -> Campaign:
    rows = _reader_projects(db, user)
    raw = request.query_params.get("project") or request.query_params.get("campaign")
    if raw:
        pid = _parse_id(raw, _ctx(request).max_db_id)
        project = next((row for row in rows if row.id == pid), None)
        if project is None:
            raise _ctx(request).Denied("forbidden")
        return project
    if rows:
        return rows[0]
    raise _ctx(request).NotFound()


@router.get("/reader")
def reader_start(request: Request, user=Depends(_reader), db: Session = Depends(_db)):
    projects_for_reader = _reader_projects(db, user)
    if not (request.query_params.get("project") or request.query_params.get("campaign")) and len(projects_for_reader) > 1:
        return _ctx(request).redirect("/projects")
    project = _pick_reader_project(request, db, user)
    lang, t = _lang(request)
    views = list_entries(db, user, EntryFilters(campaign_id=project.id), lang, t,
                         _ctx(request).settings.tz, _ctx(request).settings, as_reader=True)
    week_ago = _ctx(request).today() - timedelta(days=6)
    recent = [view for view in views if view.day >= week_ago]
    roles = {view.entry.author_role or TEACHER for view in recent}
    stages = C.ordered_stages(project) if project.start_date is not None else []
    student = db.get(Student, project.student_id) if project.student_id else None
    student_name = (student.name or "").split()[0] if student and (student.name or "").strip() else ""
    done = due = 0
    for stage in stages:
        d, n = F.stage_fill_totals(db, C.stage_dates(stage), _ctx(request).today(), _ctx(request).settings.tz)
        done, due = done + d, due + n
    return _render(request, "user9/reader_start.html", {
        "project": project, "project_id": project.id, "project_name": C.campaign_name(project, lang),
        "student_name": student_name,
        "submissions": len(recent), "roles": len(roles),
        "completion": round(100 * done / due) if due else 0,
        "latest": _relative_day(recent[0].day, _ctx(request).today(), t) if recent else t("r9r.reader.none")})


def _relative_day(day: date, today: date, t) -> str:
    if day == today:
        return t("r9r.today.word")
    if day == today - timedelta(days=1):
        return t("r9r.yesterday")
    return _day_text(day, t)


def _reader_entries_model(request: Request, db: Session, user) -> dict:
    project = _pick_reader_project(request, db, user)
    lang, t = _lang(request)
    sid = _parse_id(request.query_params.get("stage"), _ctx(request).max_db_id) \
        if request.query_params.get("stage") else None
    if request.query_params.get("stage") and sid is None:
        raise _ctx(request).NotFound()
    if sid is not None:
        selected_stage = db.get(Stage, sid)
        if selected_stage is None or selected_stage.campaign_id != project.id:
            raise _ctx(request).Denied("forbidden")
    role = request.query_params.get("role") or ""
    if role not in ("", TEACHER, PARENT, STUDENT):
        role = ""
    preset = request.query_params.get("range") or "7"
    today = _ctx(request).today()
    if preset == "30":
        start, end = today - timedelta(days=29), today
    elif preset == "all":
        start = end = None
    else:
        preset, start, end = "7", today - timedelta(days=6), today
    views = list_entries(db, user, EntryFilters(campaign_id=project.id, stage_id=sid,
                                                date_from=start, date_to=end), lang, t,
                         _ctx(request).settings.tz, _ctx(request).settings, as_reader=True)
    if role:
        views = [view for view in views if (view.entry.author_role or TEACHER) == role]
    page = _page_number(request)
    shown = views[:page * ENTRY_PAGE]
    return {"project": project, "project_id": project.id, "views": shown, "total": len(views),
            "all_views": views, "rows": _entry_rows(db, shown, lang, t, today, reader=user),
            "project_name": C.campaign_name(project, lang),
            "next_anchor": views[len(shown)].id if len(shown) < len(views) else None,
            "has_more": len(shown) < len(views), "next_page": page + 1,
            "stages": [(stage.id, C.tr(stage.name, lang)) for stage in C.ordered_stages(project)],
            "filter": {"stage": sid, "role": role, "range": preset},
            "stage_instruction": next((C.tr(stage.instruction or {}, lang).strip()
                                       for stage in C.ordered_stages(project) if stage.id == sid), ""),
            "scope": t("r9r.reader.scope", roles=t("r9r.reader.all_roles") if not role else t(f"r9r.role.{role}"),
                       period=t(f"r9r.range.{preset}"))}


@router.get("/reader/entries")
def reader_entries(request: Request, user=Depends(_reader), db: Session = Depends(_db)):
    if not (request.query_params.get("project") or request.query_params.get("campaign")) \
            and len(_reader_projects(db, user)) > 1:
        return _ctx(request).redirect("/projects")
    return _render(request, "user9/reader_entries.html", _reader_entries_model(request, db, user))


@router.get("/reader/entries.csv")
def reader_entries_csv(request: Request, user=Depends(_reader), db: Session = Depends(_db)):
    model = _reader_entries_model(request, db, user)
    output = io.StringIO(newline="")
    _lang_code, t = _lang(request)
    writer = csv.writer(output)
    # Round 12: period columns only when a weekly answer is exported, after the columns every export has
    with_periods = any(view.weekly for view in model["all_views"])
    writer.writerow([t("r9r.csv.date"), t("r9r.csv.questionnaire"), t("r9r.csv.respondent"),
                     t("r9r.csv.question"), t("r9r.csv.answer")]
                    + ([t("wk.label.csv_type"), t("wk.label.csv_start"), t("wk.label.csv_end"), t("wk.label.late")]
                       if with_periods else []))
    exported = 0
    for view in model["all_views"]:   # the export covers every filtered submission, not one page
        exported += 1
        period = [""] * 4 if with_periods else []
        if view.weekly:
            late = ("" if view.entry.user_id == user.id else
                    t("answer.yes") if view.sent_late(db, user.id) else t("answer.no"))
            period = [t(f"wk.label.scope_{view.weekly['scope']}"), view.weekly["start"].isoformat(),
                      view.weekly["end"].isoformat(), late]
        for item in view.answer_items:
            if item["kind"] == "answer":
                writer.writerow([view.day.isoformat(), view.stage_title, view.author.name,
                                 item["label"], item["value"]] + period)
    # r16 w6 (review 8): data leaving the app is logged; rows = submissions exported, project = the one the
    # reader model resolved (and access-checked) for this request.
    audit.record_export(db, "data.export_csv", actor_email=user.email, what="submissions", fmt="CSV",
                        rows=exported, filter_text=audit.export_filter(dict(request.query_params)),
                        project_id=model["project_id"])
    db.commit()
    return Response(output.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="submissions.csv"'})
