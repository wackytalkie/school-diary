"""Round-9 questionnaire authoring.

This router is imported before :mod:`app.main` builds its ``RouteContext``.
Dependencies therefore resolve the context from ``request.app.state`` at
request time, keeping these replacement routes first in Starlette's order.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import replace
from datetime import date, time, timedelta
from typing import Any, Iterator
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import access, admins as Admins, audit, auth, campaigns as C, core9, hierarchy as H, nav as N, offdays, qstore
from . import flash, lifecycle13
from . import lists as L
from . import roles as R
from . import schedules as S
from . import weekly as W
from . import routes_admin8 as A8
from .db import (Campaign, Entry, Question, QuestionCategory,
                 QuestionGroup, Setting, Stage, StageCategory, StageGroup, User)
from .i18n import request_lang
from baltcore_auth.mail import plural_form
from .questions import CHANGE_VALUES, CHART_TYPES, LIST_TYPES, OPTION_TYPES, TYPES
from .roles import ANSWER_ROLES
from .security import get_csrf_token

router = APIRouter()

PERIODICITIES = ("once", "daily", "weekly", "custom")
WIZARD_STEPS = ("who", "questions", "structure", "schedule", "review")
MARKER_PREFIX = "r9q.stage."
DEFAULT_STAGE_NAMES = {
    "fr": "Questionnaire sans titre",
    "lt": "Klausimynas be pavadinimo",
    "en": "Untitled questionnaire",
}
DEFAULT_SCALE_LABELS = {
    "fr": ("Pas du tout", "Constamment"),
    "lt": ("Visai ne", "Nuolat"),
    "en": ("Not at all", "Consistently"),
}


# --------------------------------------------------------------------------- request helpers

def _db(request: Request) -> Iterator[Session]:
    db = request.app.state.sessionmaker()
    try:
        yield db
    finally:
        db.close()


def _positive_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if 0 < parsed < 2**63 else None


def _admin(request: Request, db: Session = Depends(_db)):
    """Project-scoped equivalent of the production admin dependency."""
    user = auth.current_user(request, db, request.app.state.auth,
                             request.app.state.settings)
    if user is None:
        raise HTTPException(303, headers={"Location": "/"})
    get_csrf_token(request.session)
    project_id: int | None = _positive_int(request.path_params.get("cid"))
    if project_id is None and request.path_params.get("sid") is not None:
        stage = db.get(Stage, _positive_int(request.path_params.get("sid")) or 0)
        if stage is None:
            raise HTTPException(404, "Not found")
        project_id = stage.campaign_id if stage is not None else None
    if project_id is None and request.path_params.get("qid") is not None:
        question = db.get(Question, _positive_int(request.path_params.get("qid")) or 0)
        if question is None:
            raise HTTPException(404, "Not found")
        stage = db.get(Stage, question.stage_id) if question is not None else None
        if stage is None:
            raise HTTPException(404, "Not found")
        project_id = stage.campaign_id if stage is not None else None
    if project_id is None or not access.can_manage_project(db, project_id, user.email):
        raise HTTPException(403, "forbidden")
    elevated = user if user.is_admin else replace(user, is_admin=True)
    request.state.user = elevated
    return elevated


async def _form(request: Request) -> dict[str, list]:
    return await request.app.state.ctx.read_form(request)



def _saved(request: Request, response):
    """Round 13: a successful Save shows "Saved at HH:MM" on the page it lands on."""
    flash.saved(request)
    return response

def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _first(form: dict[str, list], name: str, default: str = "") -> str:
    value = (form.get(name) or [default])[0]
    return value.strip() if isinstance(value, str) else default


def _parse_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value.strip())
    except (AttributeError, ValueError):
        return None


def _labels(value: str, lang: str) -> dict[str, str]:
    """Initial content uses the active language plus a legacy FR fallback."""
    value = value.strip()
    labels = {code: "" for code in ("fr", "lt", "en")}
    labels[lang] = value
    if lang != "fr":
        labels["fr"] = value
    return labels


def _text(labels: dict | None, lang: str) -> str:
    labels = labels or {}
    return str(labels.get(lang) or labels.get("fr") or next(
        (value for value in labels.values() if value), ""))


def _campaign(db: Session, cid: int) -> Campaign:
    row = db.get(Campaign, cid)
    if row is None:
        raise HTTPException(404, "Not found")
    return row


def _stage(db: Session, sid: int) -> Stage:
    row = db.get(Stage, sid)
    if row is None:
        raise HTTPException(404, "Not found")
    return row


def _question(db: Session, qid: int) -> Question:
    row = db.get(Question, qid)
    if row is None or row.stage is None:
        raise HTTPException(404, "Not found")
    return row


def _ensure_editable(project: Campaign) -> None:
    if not C.editable(project) or project.archived_at is not None:
        raise HTTPException(403, "forbidden")


def _ensure_stage_editable(stage: Stage) -> None:
    _ensure_editable(stage.campaign)
    if stage.archived_at is not None:
        raise HTTPException(403, "forbidden")


def _plural_for(request: Request):
    """Template helper pl(key, n): ``key`` + ``_one|_few|_many`` for the request language."""
    lang = request_lang(request)
    translate = request.app.state.translations.translator(lang)
    return lambda key, n, **kw: translate(f"{key}_{plural_form(lang, n)}", n=n, **kw)


def _render(request: Request, template: str, context: dict | None = None,
            status: int = 200):
    base = {"q9_css": True, "pl": _plural_for(request)}
    user = getattr(request.state, "user", None)
    if user is not None:
        respondent = user.as_respondent()
        with request.app.state.sessionmaker() as nav_db:
            base["nav7"] = N.nav_context(
                nav_db, account=user, email=user.email, role=respondent.role,
                is_admin=user.is_admin, is_reader=user.role in R.READ_ROLES,
                today=request.app.state.ctx.today(), tz=request.app.state.settings.tz,
                project_id=_positive_int(request.path_params.get("cid")),
                sid=_positive_int(request.path_params.get("sid")),
                qid=_positive_int(request.path_params.get("qid")),
            )
    base.update(context or {})
    return request.app.state.ctx.render(request, template, base, status)


def _respondents(db: Session, project_id: int, settings) -> list[dict[str, Any]]:
    """Use the production eligibility rules for modern and legacy Projects.

    In particular, legacy administrators marked "also parent" remain eligible
    Parent respondents, while other administrators and readers stay excluded.
    """
    eligible = R.eligible_respondents(db, settings, project_id)
    global_admins = Admins.admin_emails(db, settings)
    out = []
    for account, role in eligible:
        member = access.membership(db, project_id, account.email)
        out.append({
            "email": account.email,
            "role": role,
            "name": account.name or account.email,
            "is_admin": account.email in global_admins or bool(member and member.is_admin),
        })
    return out


def _respondent_groups(people: list[dict[str, Any]], selected: set[str],
                       asked: set[str] | None = None) -> list[dict[str, Any]]:
    """v9.16.1: ``asked`` = roles the questionnaire has visible questions for (empty: no question yet, every role
    may be ticked). A group outside it cannot be ticked; its ticked people are shown to be unticked."""
    return [{
        "role": role,
        "people": [person for person in people if person["role"] == role],
        "selected": sum(person["email"] in selected for person in people
                        if person["role"] == role),
        "asked": not asked or role in asked,
    } for role in ANSWER_ROLES]


def _asked_roles(db: Session, stage: Stage) -> set[str]:
    from . import answering
    return answering.asked_roles_by_stage(db, [stage.id]).get(stage.id, set())


def _question_rows(db: Session, stage: Stage, lang: str) -> list[dict[str, Any]]:
    out = []
    counts = qstore.answer_counts(db)
    for question in qstore.ordered(db, stage.id):
        out.append({
            "question": question,
            "q": question, "id": question.id, "key": question.key,
            "label": _text(question.labels, lang),
            "label_fr": (question.labels or {}).get("fr", ""),
            "type": question.type,
            "type_key": f"r9q.type.{question.type}",
            "roles": list(C.question_roles(question)),
            "unit": _text(question.unit_labels, lang) if question.type == "number" else "",
            "scale_range": (f"{question.min}–{question.max}" if question.type == "scale"
                            and question.min is not None and question.max is not None else ""),
            "placement": A8.placement_value(question),
            "required": bool(question.required), "hidden": bool(question.hidden),
            "answers": counts.get(question.key, 0),
        })
    return out


def _placements(db: Session, stage: Stage, lang: str) -> list[dict[str, Any]]:
    """Placement choices named as in admin-17: "Group · Category", "Category" (no codes)."""
    out = []
    for place in A8.placement_options(db, stage, lang):
        place = dict(place)
        if place["kind"] == "category":
            place["label"] = _text(db.get(QuestionCategory, place["category_id"]).labels, lang)
        elif place["kind"] == "group":
            group = db.get(QuestionGroup, place["group_id"])
            place["label"] = " · ".join((_text(group.labels, lang),
                                         _text(db.get(QuestionCategory, group.category_id).labels, lang)))
        out.append(place)
    return out


def _tree(db: Session, stage: Stage, lang: str) -> list[dict[str, Any]]:
    questions = _question_rows(db, stage, lang)
    plain = [row for row in questions if row["question"].category_id is None]
    result: list[dict[str, Any]] = [{"kind": "question", **row} for row in plain]
    for node in H.library_tree(db, stage.campaign_id):
        category = node["category"]
        selected = db.get(StageCategory, (stage.id, category.id))
        category_questions = [row for row in questions if
                              row["question"].category_id == category.id and
                              row["question"].group_id is None]
        groups = []
        for group in node["groups"]:
            group_questions = [row for row in questions if row["question"].group_id == group.id]
            if group_questions or db.get(StageGroup, (stage.id, group.id)):
                groups.append({"group": group, "label": _text(group.labels, lang), "code": group.code,
                               "questions": group_questions})
        if selected or category_questions or groups:
            result.append({"kind": "category", "category": category,
                           "label": _text(category.labels, lang), "code": category.code,
                           "questions": category_questions, "groups": groups,
                           "question_count": len(category_questions) + sum(
                               len(group["questions"]) for group in groups)})
    return result


def _new_stage(db: Session, project: Campaign, mode: str, lang: str,
               today: date) -> Stage:
    project_start, project_end, _source = core9.project_dates(project)
    start = project_start or today
    stage = Stage(
        campaign_id=project.id,
        position=(db.scalar(select(func.max(Stage.position)).where(
            Stage.campaign_id == project.id)) or 0) + 1,
        name=dict(DEFAULT_STAGE_NAMES),
        start_date=start,
        end_date=project_end or start + timedelta(days=6),
        periodicity="weekly", school_days_only=True, reminders_on=True,
        instruction={}, thanks={}, late_days=0, max_reminders=2,
        setup_state="draft", wizard_step=1 if mode == "guided" else 0,
    )
    db.add(stage)
    db.flush()
    set_stage_mode(db, stage.id, mode)
    return stage


def set_stage_mode(db: Session, stage_id: int, mode: str) -> None:
    """Upsert the guided/manual marker (a stale row of a deleted questionnaire with the same id may exist)."""
    row = db.get(Setting, f"{MARKER_PREFIX}{stage_id}")
    if row is None:
        db.add(Setting(key=f"{MARKER_PREFIX}{stage_id}", value=mode))
    else:
        row.value = mode


# --------------------------------------------------------------------------- path chooser and wizard

def _writable(project: Campaign) -> bool:
    """Questionnaire edits allowed: not cancelled (campaigns.editable) and not archived (read-only)."""
    return C.editable(project) and project.archived_at is None


def _local(request: Request, value):
    from datetime import timezone
    return value.replace(tzinfo=timezone.utc).astimezone(request.app.state.settings.tz)


def _person_name(db: Session, email: str) -> str:
    from baltcore_auth import Account
    account = db.scalar(select(Account).where(Account.email == email))
    if account is not None and account.name:
        return account.name
    user = db.scalar(select(User).where(User.email == email))
    return (user.name if user is not None and user.name else email)


# Round 13: the list shows drafts first; its header counts read "2 active · 1 scheduled · 1 draft".
LIST_ORDER = (lifecycle13.DRAFT, lifecycle13.ACTIVE, lifecycle13.SCHEDULED, lifecycle13.FINISHED)
COUNT_ORDER = (lifecycle13.ACTIVE, lifecycle13.SCHEDULED, lifecycle13.DRAFT, lifecycle13.FINISHED)
STATUS_BADGES = {lifecycle13.DRAFT: "warn", lifecycle13.ACTIVE: "ok"}          # the others are neutral


def _status_view(request: Request, stage: Stage) -> dict[str, str]:
    """The questionnaire's status (lifecycle13: launch + dates, never answers) as the list and the editor show it."""
    from . import datefmt
    translate = request.app.state.translations.translator(request_lang(request))
    key = lifecycle13.status(stage, request.app.state.ctx.today())
    start = stage.start_date or stage.campaign.start_date
    if key == lifecycle13.SCHEDULED and start is None:
        label = translate("r9u.status.scheduled_no_date")
    else:
        label = translate(f"r9s.status.{key}", date=datefmt.day(start, translate) if start else "")
    # A draft project shows nothing to respondents, whatever its questionnaires say.
    hidden = key in (lifecycle13.DRAFT, lifecycle13.ARCHIVED) or stage.campaign.status == C.DRAFT
    return {"key": key, "label": label, "badge": STATUS_BADGES.get(key, "neutral"),
            "hint": translate("r9q.manual.not_visible" if hidden else f"r9u.status_hint.{key}")}


def _launch_view(request: Request, db: Session, stage: Stage) -> dict[str, Any]:
    """What the launch block (q9/_launch.html: wizard step 5 and the Review tab) shows."""
    translate = request.app.state.translations.translator(request_lang(request))
    launched = lifecycle13.is_launched(stage)
    codes = [] if launched else lifecycle13.launch_problems(db, stage)
    problems = [translate(f"r9s.launch.problem.{code}") for code in codes]
    ended = lifecycle13.PROJECT_ENDED in codes          # nothing to choose: the project launches nothing any more
    if not launched and not ended and stage.campaign.start_date is None:
        problems.append(translate("r9q.blocker.dates_required"))
    today = request.app.state.ctx.today()
    return {"launched": launched, "problems": problems, "ready": not launched and not problems, "ended": ended,
            "now": stage.start_date is None or stage.start_date <= today}


def _launch(request: Request, db: Session, stage: Stage) -> bool:
    """Launch the questionnaire (and its draft project). False when something is missing: nothing is changed.
    A launched questionnaire stays as it is, so sending the form twice is harmless."""
    if lifecycle13.is_launched(stage):
        return True
    if stage.campaign.status in (C.FINISHED, C.CANCELLED):
        return False
    if stage.campaign.start_date is None:       # existing project readiness: a project runs only with dates
        return False
    return not lifecycle13.launch(db, stage, request.app.state.ctx.today())


def _list_rows(request: Request, db: Session, project: Campaign, lang: str) -> list[dict[str, Any]]:
    today = request.app.state.ctx.today()
    translate = request.app.state.translations.translator(lang)
    stages = list(db.scalars(select(Stage).where(Stage.campaign_id == project.id)
                             .order_by(Stage.position, Stage.id)).all())
    rows = []
    for stage in stages:
        archived = stage.archived_at is not None
        status = _status_view(request, stage)
        respondents = [row.email for row in stage.respondents]
        people = []
        for email in respondents:
            member = access.membership(db, project.id, email)
            people.append({"name": _person_name(db, email), "role": member.role if member else None})
        answer_count = db.scalar(select(func.count(Entry.id)).where(Entry.stage_id == stage.id)) or 0
        last = db.scalar(select(Entry).where(Entry.stage_id == stage.id).order_by(Entry.created_at.desc()).limit(1))
        last_view = None
        if last is not None:
            local = _local(request, last.created_at)
            clock = local.strftime("%H:%M")
            if local.date() == today:
                when = translate("r9q.r10.today_at", time=clock)
            elif local.date() == today - timedelta(days=1):
                when = translate("r9q.r10.yesterday_at", time=clock)
            else:
                from . import datefmt
                when = translate("r9q.r10.day_at", day=datefmt.day(local.date(), translate,
                                 year=local.year != today.year), time=clock)
            last_view = {"when": when, "who": _person_name(db, last.user.email) if last.user else ""}
        rows.append({"stage": stage, "name": _text(stage.name, lang), "status": status["key"],
                     "status_label": status["label"], "badge": status["badge"],
                     "questions": len(qstore.ordered(db, stage.id)), "people": people,
                     "roles": [r for r in ANSWER_ROLES if any(p["role"] == r for p in people)],
                     "last": last_view, "answers": answer_count, "archived": archived,
                     "archived_on": (_local(request, stage.archived_at).date()
                                     if stage.archived_at is not None else None),
                     "archived_by": _person_name(db, stage.archived_by) if stage.archived_by else "",
                     "continue_url": _continue_url(stage, db.get(Setting, f"{MARKER_PREFIX}{stage.id}")),
                     "weekday": _due_weekday(stage)})
    order = {key: index for index, key in enumerate(LIST_ORDER)}
    rows.sort(key=lambda row: (order.get(row["status"], 9), row["stage"].position, row["stage"].id))
    return rows


def _continue_url(stage: Stage, mode_row) -> str:
    """Draft "Continue setup": back where the user left — the wizard step or the manual editor."""
    if mode_row is not None and mode_row.value == "guided" and (stage.wizard_step or 0) >= 1:
        return f"/admin/stages/{stage.id}/setup/{min(max(stage.wizard_step, 1), 5)}"
    return f"/admin/stages/{stage.id}"


def _copy_targets(db: Session, request: Request, project: Campaign, lang: str) -> list[dict[str, Any]]:
    """Duplicate "Copy to": this project first, then every other project the user manages (not archived)."""
    user = request.state.user
    ids = access.managed_project_ids(db, user.email)
    others = [row for row in db.scalars(select(Campaign).where(Campaign.id.in_(ids or {-1}))).all()
              if row.id != project.id and _accepts_questionnaires(row)]
    others.sort(key=lambda row: (C.name_sort_key(_text(row.name, lang)), row.id))
    return [{"id": row.id, "name": _text(row.name, lang)} for row in others]


def _accepts_questionnaires(project: Campaign) -> bool:
    """New questionnaires (create / duplicate) only in active, not finished/cancelled/archived projects."""
    return project.archived_at is None and project.status not in (C.FINISHED, C.CANCELLED)


def _dropped_people(db: Session, request: Request, stage: Stage, target_id: int) -> list[str]:
    from . import reuse10
    if target_id == stage.campaign_id:
        return []
    allowed = reuse10.eligible_emails(db, request.app.state.settings, target_id)
    return [_person_name(db, row.email) for row in stage.respondents if row.email not in allowed]


@router.get("/admin/projects/{cid}/questionnaires")
def questionnaire_overview(request: Request, cid: int, _user=Depends(_admin),
                           db: Session = Depends(_db)):
    project = _campaign(db, cid)
    lang = request_lang(request)
    rows = _list_rows(request, db, project, lang)
    active_rows = [row for row in rows if not row["archived"]]
    archived_rows = [row for row in rows if row["archived"]]
    tab = "archived" if request.query_params.get("tab") == "archived" and archived_rows else "active"
    shown_rows = archived_rows if tab == "archived" else active_rows
    counts: dict[str, int] = {}
    for row in active_rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    targets = _copy_targets(db, request, project, lang)
    open_dup = _positive_int(request.query_params.get("duplicate"))
    open_to = _positive_int(request.query_params.get("to"))
    if open_to is not None and open_to not in {t["id"] for t in targets}:
        open_to = None
    dropped = {}
    for row in active_rows:
        if open_dup == row["stage"].id and open_to:
            dropped[row["stage"].id] = _dropped_people(db, request, row["stage"], open_to)
    notice = request.session.pop("q10_notice", None)
    return _render(request, "q9/overview.html", {"project": project,
        "project_name": _text(project.name, lang), "rows": shown_rows, "counts": counts,
        "active_count": len(active_rows), "archived_count": len(archived_rows), "tab": tab,
        "status_order": COUNT_ORDER,
        "writable": project.archived_at is None and project.status != C.CANCELLED,
        "can_create": _accepts_questionnaires(project),
        "can_duplicate": _writable(project), "targets": targets,
        "can_copy_here": _accepts_questionnaires(project),
        "open_dup": open_dup, "open_to": open_to, "dropped": dropped, "q10_notice": notice})


def _stage_action_context(request: Request, db: Session, stage: Stage, action: str) -> dict[str, Any]:
    lang = request_lang(request)
    answers = db.scalar(select(func.count(Entry.id)).where(Entry.stage_id == stage.id)) or 0
    return {"stage": stage, "project": stage.campaign,
            "project_name": _text(stage.campaign.name, lang), "stage_name": _text(stage.name, lang),
            "action": action, "answers": answers,
            "questions": len(qstore.ordered(db, stage.id))}


def _stage_project_writable(stage: Stage) -> bool:
    return stage.campaign.archived_at is None and stage.campaign.status != C.CANCELLED


@router.get("/admin/stages/{sid}/delete")
def questionnaire_delete_page(request: Request, sid: int, _user=Depends(_admin), db: Session = Depends(_db)):
    stage = _stage(db, sid)
    if not _stage_project_writable(stage) or stage.archived_at is not None or C.stage_has_entries(db, stage):
        raise HTTPException(403, "forbidden")
    return _render(request, "q9/questionnaire_action.html",
                   _stage_action_context(request, db, stage, "delete"))


@router.post("/admin/stages/{sid}/delete")
def questionnaire_delete(request: Request, sid: int, _user=Depends(_admin), form: dict = Depends(_form),
                         db: Session = Depends(_db)):
    stage = _stage(db, sid)
    project_id = stage.campaign_id
    if not _stage_project_writable(stage) or stage.archived_at is not None or C.stage_has_entries(db, stage):
        raise HTTPException(403, "forbidden")
    error = C.delete_stage(db, stage, request.app.state.ctx.today())
    if error:
        db.rollback()
        raise HTTPException(403, "forbidden")
    audit.record(db, "questionnaire.deleted", actor_email=request.state.user.email,
                 object_type="questionnaire", object_id=sid, object_label=_text(stage.name, "en"),
                 project_id=project_id)
    db.commit()
    return _redirect(f"/admin/projects/{project_id}/questionnaires")


@router.get("/admin/stages/{sid}/archive")
def questionnaire_archive_page(request: Request, sid: int, _user=Depends(_admin), db: Session = Depends(_db)):
    stage = _stage(db, sid)
    if not _stage_project_writable(stage) or stage.archived_at is not None or not C.stage_has_entries(db, stage):
        raise HTTPException(403, "forbidden")
    return _render(request, "q9/questionnaire_action.html",
                   _stage_action_context(request, db, stage, "archive"))


@router.post("/admin/stages/{sid}/archive")
def questionnaire_archive(request: Request, sid: int, _user=Depends(_admin), form: dict = Depends(_form),
                          db: Session = Depends(_db)):
    stage = _stage(db, sid)
    if not _stage_project_writable(stage) or stage.archived_at is not None or not C.stage_has_entries(db, stage):
        raise HTTPException(403, "forbidden")
    stage.archived_at = request.app.state.ctx.now()
    stage.archived_by = access.norm(request.state.user.email)
    audit.record(db, "questionnaire.archived", actor_email=request.state.user.email,
                 object_type="questionnaire", object_id=stage.id, object_label=_text(stage.name, "en"),
                 project_id=stage.campaign_id)
    db.commit()
    return _redirect(f"/admin/projects/{stage.campaign_id}/questionnaires?tab=archived")


@router.post("/admin/stages/{sid}/restore")
def questionnaire_restore(request: Request, sid: int, _user=Depends(_admin), form: dict = Depends(_form),
                          db: Session = Depends(_db)):
    stage = _stage(db, sid)
    if not _stage_project_writable(stage) or stage.archived_at is None:
        raise HTTPException(403, "forbidden")
    stage.archived_at = None
    stage.archived_by = None
    audit.record(db, "questionnaire.restored", actor_email=request.state.user.email,
                 object_type="questionnaire", object_id=stage.id, object_label=_text(stage.name, "en"),
                 project_id=stage.campaign_id)
    db.commit()
    return _redirect(f"/admin/projects/{stage.campaign_id}/questionnaires")


@router.get("/admin/stages/{sid}/duplicate/check")
def duplicate_check(request: Request, sid: int, _user=Depends(_admin), db: Session = Depends(_db)):
    """Fragment for the Duplicate popover: who will be left out in the chosen project (JS live update)."""
    stage = _stage(db, sid)
    target = _positive_int(request.query_params.get("project_id"))
    allowed = {t["id"] for t in _copy_targets(db, request, stage.campaign, request_lang(request))}
    names = _dropped_people(db, request, stage, target) if target in allowed else []
    return _render(request, "q9/_dup_warning.html", {"names": names,
        "target_name": next((t["name"] for t in _copy_targets(db, request, stage.campaign, request_lang(request))
                             if t["id"] == target), "")})


@router.post("/admin/stages/{sid}/duplicate")
def duplicate_post(request: Request, sid: int, _user=Depends(_admin), form: dict = Depends(_form),
                   db: Session = Depends(_db)):
    from . import reuse10
    stage = _stage(db, sid)
    project = stage.campaign
    if not _writable(project):
        raise HTTPException(403, "forbidden")
    lang = request_lang(request)
    name = _first(form, "name")[:120]
    raw_target = _first(form, "project_id")
    target_id = project.id if raw_target in ("", "this") else _positive_int(raw_target)
    allowed = {t["id"] for t in _copy_targets(db, request, project, lang)}
    if _accepts_questionnaires(project):
        allowed.add(project.id)
    if target_id not in allowed or not access.can_manage_project(db, target_id, request.state.user.email):
        raise HTTPException(403, "forbidden")
    if not name or _first(form, "check") == "1":
        query = urlencode({"duplicate": sid, "to": target_id if target_id != project.id else ""})
        return _redirect(f"/admin/projects/{project.id}/questionnaires?{query}#dup-{sid}")
    target = db.get(Campaign, target_id)
    copy, dropped = reuse10.duplicate_stage(db, stage, target, name, lang, request.app.state.settings)
    dropped_names = [_person_name(db, email) for email in dropped]
    audit.record(db, "questionnaire.copied", actor_email=request.state.user.email,
                 object_type="questionnaire", object_id=copy.id, object_label=name,
                 project_id=target.id, meta={"source_questionnaire_id": stage.id})
    db.commit()
    request.session["q10_notice"] = {"kind": "duplicated", "name": name, "stage": copy.id,
                                     "project": _text(target.name, lang), "dropped": dropped_names,
                                     "same": target.id == project.id}
    if target.id == project.id:
        return _redirect(f"/admin/stages/{copy.id}")
    return _redirect(f"/admin/projects/{project.id}/questionnaires")


@router.get("/admin/projects/{cid}/questionnaires/new")
def questionnaire_path(request: Request, cid: int, _user=Depends(_admin),
                       db: Session = Depends(_db)):
    project = _campaign(db, cid)
    return _render(request, "q9/path.html", {"project": project,
        "project_name": _text(project.name, request_lang(request))})


@router.post("/admin/projects/{cid}/questionnaires/new")
@router.post("/admin/projects/{cid}/questionnaires")
def questionnaire_start(request: Request, cid: int, _user=Depends(_admin),
                        form: dict = Depends(_form), db: Session = Depends(_db)):
    project = _campaign(db, cid)
    if project.status in (C.FINISHED, C.CANCELLED):
        raise HTTPException(403, "forbidden")
    mode = _first(form, "mode")
    if mode not in ("guided", "manual"):
        return questionnaire_path(request, cid, _user, db)
    stage = _new_stage(db, project, mode, request_lang(request),
                       request.app.state.ctx.today())
    audit.record(db, "questionnaire.created", actor_email=request.state.user.email,
                 object_type="questionnaire", object_id=stage.id, object_label=_text(stage.name, "en"),
                 project_id=project.id, meta={"mode": mode})
    db.commit()
    return _redirect(f"/admin/stages/{stage.id}/setup/1" if mode == "guided"
                     else f"/admin/stages/{stage.id}")


def _expected_count(db: Session, stage: Stage) -> int:
    return lifecycle13.expected_count(db, stage)


def _due_weekday(stage: Stage) -> int | None:
    """Configured due day of a weekly questionnaire (Monday = 0); None for the other frequencies."""
    return W.due_date(stage, date(2026, 1, 5)).weekday() if W.is_weekly(stage) else None


def _weekly_rule(db: Session, stage: Stage, today: date) -> dict[str, int] | None:
    """What the schedule means in an ordinary week, for the editor's summary: ``due`` and ``until`` weekdays and
    ``span``, the calendar days between them. The engine answers for real weeks (a due day without school moves,
    the catch-up skips weekends); the most frequent answer is taken, so one public holiday does not change it."""
    if not W.is_weekly(stage):
        return None
    this_week = W.monday_of(today)
    calendar = offdays.calendar_for(db, stage.campaign)
    weeks = [monday for monday in W.expected_weeks(stage, None if stage.end_date else today)
             if W.off_kind(db, stage, monday, calendar) is None]
    weeks = ([monday for monday in weeks if monday >= this_week] or weeks[-12:]
             or [this_week + timedelta(days=7 * n) for n in range(12)])[:12]
    spans = Counter()
    for monday in weeks:
        due = W.effective_due(db, stage, monday, None, calendar)
        spans[due.weekday(), (W.catchup_end(db, stage, monday) - due).days] += 1
    (due_day, span), _count = spans.most_common(1)[0]
    return {"due": due_day, "until": (due_day + span) % 7, "span": span}


WIZARD_LIST_LIMIT = 15
LIBRARY_OPEN_GROUPS = 12
LATE_DAY_OPTIONS = (0, 1, 3)
DAYS_BACK_OPTIONS = (7, 14, 21, 30)


def _wizard_context(request: Request, db: Session, stage: Stage, step: int, lang: str,
                    query=None) -> dict[str, Any]:
    settings = request.app.state.settings
    query = query or {}
    project = stage.campaign
    expected_count = _expected_count(db, stage)
    questions = _question_rows(db, stage, lang)
    frequency_choices, frequency_reason = _frequency_choices(db, stage, request.app.state.ctx.today())
    return {
        "frequency_choices": frequency_choices, "frequency_reason": frequency_reason,
        "stage": stage, "project": project,
        "project_name": _text(project.name, lang),
        "stage_name": _text(stage.name, lang), "step": step,
        "step_names": WIZARD_STEPS,
        "respondents": _respondents(db, project.id, settings),
        "selected_respondents": {row.email for row in stage.respondents},
        "asked_roles": _asked_roles(db, stage),                 # v9.15.1: roles the questions ask (empty: none yet)
        "questions": questions,
        "tree": _tree(db, stage, lang),
        # Long lists stay short: categories collapse and a plain list shows its first rows.
        "expand_tree": (query.get("tree") == "expanded" or
                        query.get("tree") != "collapsed" and len(questions) <= WIZARD_LIST_LIMIT),
        "list_limit": len(questions) if query.get("all") == "1" else WIZARD_LIST_LIMIT,
        "placements": _placements(db, stage, lang),
        "categories": H.library_tree(db, project.id),
        "expected_count": expected_count,
        # Q1: a step is "done" only when it really is complete, not merely because it comes
        # before the current one (structure is optional: done once passed with questions).
        "steps_done": [
            bool(stage.respondents),
            bool(questions),
            bool(questions) and (bool(stage.show_categories) or step > 3),
            bool(stage.start_date and stage.end_date and expected_count) and step > 4,
            False,
        ],
        "q_launch": _launch_view(request, db, stage) if step == 5 else None,
        "q_status": _status_view(request, stage),
        "due_weekday": _due_weekday(stage),
        # A value set in the Manual editor stays selectable: opening and saving this step must not change it.
        "late_options": sorted({*LATE_DAY_OPTIONS, stage.late_days}),
        "days_back_options": sorted({*DAYS_BACK_OPTIONS, stage.max_days_back}),
        "period_modes": PERIOD_MODES, "values": {}, "error_texts": {},
    }


@router.get("/admin/stages/{sid}/setup/{step}")
@router.get("/admin/stages/{sid}/wizard/{step}")
def wizard_get(request: Request, sid: int, step: int, _user=Depends(_admin),
               db: Session = Depends(_db)):
    stage = _stage(db, sid)
    _ensure_editable(stage.campaign)
    if step not in range(1, 6):
        raise HTTPException(404, "Not found")
    lang = request_lang(request)
    context = _wizard_context(request, db, stage, step, lang, request.query_params)
    if step == 3:
        context.update(_structure_step_extras(request, db, stage, lang))
    return _render(request, "q9/wizard.html", context)


def _structure_step_extras(request: Request, db: Session, stage: Stage, lang: str) -> dict[str, Any]:
    """Wizard step 3 (sheet 08): project categories to reuse, where each question is, the one-shot notice."""
    labels = {}
    for question in db.scalars(select(Question).where(Question.stage_id == stage.id)).all():
        if question.group_id:
            group = db.get(QuestionGroup, question.group_id)
            labels[question.id] = " ".join(part for part in (group.code, _text(group.labels, lang)) if part)
        elif question.category_id:
            category = db.get(QuestionCategory, question.category_id)
            labels[question.id] = " ".join(part for part in (category.code, _text(category.labels, lang)) if part)
    notice = _editor_notice(request, db, stage, lang, wizard=True)
    made = _positive_int(request.query_params.get("made_category"))
    return {"project_structure": _project_structure(db, stage, lang), "placement_labels": labels,
            "q10_toast": notice["q10_toast"], "made_category": made,
            "made_group": _positive_int(request.query_params.get("made_group"))}


DAILY_ONCE = ("daily", "once")


class FrequencyRefused(ValueError):
    """A frequency change the questionnaire no longer allows (wizard: r9q.error.frequency_locked)."""
    code = "frequency_locked"


def _frequency_choices(db: Session, stage: Stage, today: date,
                       *, has_entries: bool | None = None) -> tuple[tuple[str, ...], str | None]:
    """r16 w6 (owner decision 09.12, review 9): the frequencies the questionnaire may take now, and why it is limited.

    Before the first answer every change stays allowed. After it only daily <-> once (fill.matched_key keeps the
    stored answers counting across that pair only); a weekly or custom questionnaire keeps its frequency. An ended
    questionnaire, or one in a finished / cancelled / archived project, changes nothing."""
    try:
        dates = C.stage_dates(stage)
    except StopIteration:
        return PERIODICITIES, None
    if C.frequency_locked(db, dates, today, has_entries=False):
        return (), "ended"
    answered = C.stage_has_entries(db, stage) if has_entries is None else has_entries
    if not answered:
        return PERIODICITIES, None
    return (DAILY_ONCE if stage.periodicity in DAILY_ONCE else ()), "answers"


def _save_who(db: Session, stage: Stage, form: dict, lang: str, settings,
              *, allowed_periodicities: tuple[str, ...] = PERIODICITIES) -> None:
    name = _first(form, "name")
    if name:
        current = dict(stage.name or {})
        current[lang] = name
        if not current.get("fr"):
            current["fr"] = name
        stage.name = current
    periodicity = _first(form, "periodicity")
    if periodicity in PERIODICITIES and periodicity != stage.periodicity:
        if periodicity not in allowed_periodicities:
            raise FrequencyRefused(periodicity)
        stage.periodicity = periodicity
    valid = {row["email"] for row in _respondents(db, stage.campaign_id, settings)}
    picked = sorted({str(value).strip().lower() for value in form.get("respondents", [])
                     if str(value).strip().lower() in valid})
    C.set_respondents(db, stage, picked)


def _add_group(db: Session, stage: Stage, category_id: int, group_name: str) -> QuestionGroup:
    """Editor row action "Add group": a new group inside an existing category; no question moves."""
    category = db.get(QuestionCategory, category_id)
    if category is None or category.project_id != stage.campaign_id or not group_name:
        raise H.HierarchyError("invalid_placement")
    H.select_category(db, stage, category)
    group = H.create_group(db, category, labels={code: group_name for code in ("fr", "lt", "en")})
    H.select_group(db, stage, group)
    stage.show_groups = True
    return group


def _save_structure(db: Session, stage: Stage, form: dict, lang: str) -> dict[str, Any]:
    """"Create category" (editor popover, wizard step 3): use an existing project category (and optionally one
    of its groups, or a new group) or create a new category (optionally with a first group), add them to this
    questionnaire, then move the ticked questions there (wizard). Returns what happened for the notice:
    {category, group, category_new, group_new}."""
    category_name = _first(form, "category_name")
    group_name = _first(form, "group_name")
    choice = _first(form, "category_choice")
    existing_category = _positive_int(_first(form, "category_id"))
    group_raw = _first(form, "group_id")
    if choice == "new" or (not choice and existing_category is None):
        existing_category = None
    elif choice == "existing" and existing_category is None:
        raise H.HierarchyError("invalid_placement")
    result: dict[str, Any] = {"category": None, "group": None, "category_new": False, "group_new": False}
    if existing_category is not None:
        category = db.get(QuestionCategory, existing_category)
        if category is None or category.project_id != stage.campaign_id:
            raise H.HierarchyError("invalid_placement")
        H.select_category(db, stage, category)
        result["category"] = category
        group = None
        if group_raw.isdigit():
            group = db.get(QuestionGroup, int(group_raw))
            if group is None or group.category_id != category.id:
                raise H.HierarchyError("invalid_placement")
            H.select_group(db, stage, group)
            stage.show_groups = True
        elif group_name and group_raw in ("", "new"):
            group = _add_group(db, stage, category.id, group_name)
            result["group_new"] = True
        result["group"] = group
    else:
        if not category_name:
            raise H.HierarchyError("missing_name")
        # The round-8 hierarchy contract requires all three values on creation;
        # these identical fallbacks are refined later in each locale.
        category_labels = {code: category_name for code in ("fr", "lt", "en")}
        category = H.create_category(db, stage.campaign_id,
                                     labels=category_labels,
                                     code=_first(form, "category_code") or None,
                                     direction=_first(form, "direction") or "better")
        H.select_category(db, stage, category)
        result.update(category=category, category_new=True)
        group = None
        if group_name and group_raw in ("", "new"):
            group_labels = {code: group_name for code in ("fr", "lt", "en")}
            group = H.create_group(db, category, labels=group_labels,
                                   code=_first(form, "group_code") or None)
            H.select_group(db, stage, group)
            result.update(group=group, group_new=True)
        stage.show_groups = stage.show_groups or bool(group)
    selected_ids = {_positive_int(value) for value in form.get("question_ids", [])}
    selected_ids.discard(None)
    for question in db.scalars(select(Question).where(
            Question.stage_id == stage.id, Question.id.in_(selected_ids or {-1}))).all():
        H.move_question(db, question, category_id=category.id,
                        group_id=result["group"].id if result["group"] else None)
    stage.show_categories = True
    return result


def _structure_query(result: dict[str, Any]) -> str:
    parts = {"made_category": result["category"].id if result["category"] else "",
             "made_group": result["group"].id if result["group"] else "",
             "made": ("new_both" if result["category_new"] and result["group"] else
                      "new_category" if result["category_new"] else
                      "new_group" if result["group_new"] else "added")}
    return urlencode(parts)


PERIOD_MODES = (W.MODE_CHOICE, W.MODE_DAY, W.MODE_WEEK)
_WEEKLY_RANGES = {"due_weekday": (0, 6), "late_days": (0, 366), "max_reminders": (0, 366),
                  "max_days_back": (0, 366)}   # 0 = today / the current week only (kept from a migrated date question)


class WeeklyScheduleError(ValueError):
    """Refused weekly settings: ``fields`` = field → message key, ``values`` = what the form shows again."""

    def __init__(self, fields: dict[str, str], values: dict[str, Any]):
        super().__init__("invalid weekly schedule")
        self.fields, self.values = fields, values


def _weekly_settings(form: dict) -> dict[str, Any]:
    """Validated weekly settings of a schedule form; a field the form does not have keeps its stored value."""
    raw = {field: _first(form, field) for field in (*_WEEKLY_RANGES, "period_mode", "reminder_time",
                                                    "start_date", "end_date") if field in form}
    if "weekday" in form:                       # the guided setup's name of the due day
        raw.setdefault("due_weekday", _first(form, "weekday"))
    data: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for field, (low, high) in _WEEKLY_RANGES.items():
        if field not in raw:
            continue
        if not raw[field]:
            errors[field] = "error.required"
        elif not re.fullmatch(r"-?[0-9]{1,9}", raw[field]):
            errors[field] = "error.invalid"
        elif not low <= int(raw[field]) <= high:
            errors[field] = "error.out_of_range"
        else:
            data[field] = int(raw[field])
    if "period_mode" in raw:
        if raw["period_mode"] in PERIOD_MODES:
            data["period_mode"] = raw["period_mode"]
        else:
            errors["period_mode"] = "error.invalid"
    if raw.get("reminder_time") and not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", raw["reminder_time"]):
        errors["reminder_time"] = "error.invalid"
    if errors:
        values: dict[str, Any] = {**raw, "reminders_on": _first(form, "reminders_on") == "1"}
        if "school_breaks" in form:
            values["school_days_only"] = _first(form, "school_breaks") == "exclude"
        for field in ("due_weekday", "period_mode"):
            if field in errors:                 # a list cannot show an unknown value: back to the stored one
                values.pop(field, None)
        raise WeeklyScheduleError(errors, values)
    return data


def _save_schedule(stage: Stage, form: dict,
                   editable: dict[str, bool] | None = None) -> None:
    editable = editable or {"start_date": True, "end_date": True,
                            "school_days_only": True}
    if W.is_weekly(stage):
        for field, value in _weekly_settings(form).items():
            setattr(stage, field, value)
    start = _parse_date(_first(form, "start_date"))
    end = _parse_date(_first(form, "end_date"))
    if editable.get("start_date") and start is not None:
        stage.start_date = start
        if stage.campaign.start_date is None or start < stage.campaign.start_date:
            stage.campaign.start_date = start
    if (editable.get("end_date") and end is not None and
            (stage.start_date is None or end >= stage.start_date)):
        stage.end_date = end
    stage.reminders_on = _first(form, "reminders_on") == "1"
    reminder_time = _first(form, "reminder_time")
    if reminder_time:
        time.fromisoformat(reminder_time)
        stage.reminder_time = reminder_time
    if editable.get("school_days_only"):
        stage.school_days_only = _first(form, "school_breaks", "exclude") == "exclude"
    late = _first(form, "late_days")
    if late.isdigit() and 0 <= int(late) <= 366:
        stage.late_days = int(late)
    maximum = _first(form, "max_reminders")
    if maximum.isdigit() and 0 <= int(maximum) <= 366:
        stage.max_reminders = int(maximum)


@router.post("/admin/stages/{sid}/setup/{step}")
@router.post("/admin/stages/{sid}/wizard/{step}")
def wizard_post(request: Request, sid: int, step: int, _user=Depends(_admin),
                form: dict = Depends(_form), db: Session = Depends(_db)):
    stage = _stage(db, sid)
    _ensure_editable(stage.campaign)
    if step not in range(1, 6):
        raise HTTPException(404, "Not found")
    lang = request_lang(request)
    action = _first(form, "action", "continue")
    try:
        if step == 1:
            allowed, _reason = _frequency_choices(db, stage, request.app.state.ctx.today())
            _save_who(db, stage, form, lang, request.app.state.settings, allowed_periodicities=allowed)
        elif step == 3 and action == "structure":
            made = _save_structure(db, stage, form, lang)
            db.commit()
            return _redirect(f"/admin/stages/{stage.id}/setup/3?{_structure_query(made)}")
        elif step == 3 and action != "skip" and (_first(form, "category_name") or (
                _first(form, "category_choice") == "existing" and form.get("question_ids"))):
            _save_structure(db, stage, form, lang)
        elif step == 4:
            _save_schedule(stage, form)
    except WeeklyScheduleError as exc:
        db.rollback()
        translate = request.app.state.translations.translator(lang)
        return _render(request, "q9/wizard.html",
                       {**_wizard_context(request, db, _stage(db, sid), step, lang),
                        "error": "invalid", "values": exc.values,
                        "error_texts": {field: translate(key) for field, key in exc.fields.items()}}, 422)
    except (H.HierarchyError, ValueError) as exc:
        db.rollback()
        return _render(request, "q9/wizard.html",
                       {**_wizard_context(request, db, _stage(db, sid), step, lang),
                        "error": getattr(exc, "code", "invalid")}, 422)

    if step == 5 and action in ("create", "finish"):
        # "Keep as draft" changes nothing: a draft stays a draft and a launched questionnaire stays launched.
        if _first(form, "launch_choice", "draft") == "launch" and not _launch(request, db, stage):
            db.rollback()
            return _render(request, "q9/wizard.html",
                           {**_wizard_context(request, db, _stage(db, sid), 5, lang),
                            "launch_error": True}, 422)
        stage.wizard_step = 5
        db.commit()
        return _saved(request, _redirect(f"/admin/stages/{stage.id}"))

    if action == "back":
        target = max(1, step - 1)
    elif action == "save_exit":
        stage.wizard_step = step
        db.commit()
        return _saved(request, _redirect(f"/admin/projects/{stage.campaign_id}"))
    else:
        target = min(5, step + 1)
    stage.wizard_step = target
    db.commit()
    return _redirect(f"/admin/stages/{stage.id}/setup/{target}")


# --------------------------------------------------------------------------- manual editor and moves

def _stage_editor_state(request: Request, db: Session, stage: Stage,
                        *, has_entries: bool | None = None) -> tuple[str, dict[str, bool]]:
    try:
        dates = C.stage_dates(stage)
    except StopIteration:
        return C.UPCOMING, {"start_date": True, "end_date": True,
                            "periodicity": True, "school_days_only": True,
                            "delete": True, "move": False}
    editable = C.stage_editable_fields(db, dates, request.app.state.ctx.today(), has_entries=has_entries)
    # r16 (owner decision 09.12, review 9): after the first answer only daily <-> once may change (fill.matched_key keeps
    # the answers counting across that pair); "periodicity" = some change is still possible, the choices themselves
    # come from _frequency_choices. The start date and school-days locks stay answer-based.
    choices, _reason = _frequency_choices(db, stage, request.app.state.ctx.today(), has_entries=has_entries)
    editable["periodicity"] = bool(choices)
    state = (dates.state(request.app.state.ctx.today())
             if stage.campaign.status != C.DRAFT else C.UPCOMING)
    return state, editable


def _manual_context(request: Request, db: Session, stage: Stage,
                    *, errors: dict | None = None,
                    section_override: str | None = None) -> dict[str, Any]:
    lang = request_lang(request)
    moved = _positive_int(request.query_params.get("moved"))
    moved_question = db.get(Question, moved) if moved else None
    if moved_question is not None and moved_question.stage_id != stage.id:
        moved_question = None
    section = section_override or request.query_params.get("section", "questions")
    if section not in ("questions", "respondents", "schedule", "messages", "review"):
        section = "questions"
    selected = {row.email for row in stage.respondents}
    people = _respondents(db, stage.campaign_id, request.app.state.settings)
    has_answers = C.stage_has_entries(db, stage)
    state, editable = _stage_editor_state(request, db, stage, has_entries=has_answers)
    frequency_choices, frequency_reason = _frequency_choices(db, stage, request.app.state.ctx.today(),
                                                             has_entries=has_answers)
    try:
        schedule_start = C.stage_dates(stage).start
    except StopIteration:
        schedule_start = stage.start_date
    return {
        "stage": stage, "project": stage.campaign,
        "project_name": _text(stage.campaign.name, lang),
        "stage_name": _text(stage.name, lang),
        "stage_comment": _text(stage.instruction, lang),
        "stage_title": C.stage_title(stage, lang),
        "questions": _question_rows(db, stage, lang),
        "tree": _tree(db, stage, lang),
        "placements": _placements(db, stage, lang),
        "moved_question": moved_question,
        "moved_label": _text(moved_question.labels, lang) if moved_question else "",
        "undo_category": request.query_params.get("from_category", ""),
        "undo_group": request.query_params.get("from_group", ""),
        "section": section, "respondents": people,
        "respondent_groups": _respondent_groups(people, selected, _asked_roles(db, stage)),
        "selected_respondents": selected,
        "expected_count": _expected_count(db, stage),
        "due_weekday": _due_weekday(stage), "period_modes": PERIOD_MODES,
        "weekly_rule": (_weekly_rule(db, stage, request.app.state.ctx.today())
                        if section == "schedule" else None),
        "schedule_rows": S.schedule_rows(db, stage, request.app.state.settings),
        "today": request.app.state.ctx.today(), "has_answers": has_answers,
        "state": state, "editable": editable, "q_status": _status_view(request, stage),
        "frequency_choices": frequency_choices, "frequency_reason": frequency_reason,
        "q_launched": lifecycle13.is_launched(stage),
        "q_launch": _launch_view(request, db, stage) if section == "review" else None,
        "schedule_start": schedule_start,
        "open_ended": stage.end_date is None,
        "expand_tree": (request.query_params.get("tree") == "expanded" or
                        request.query_params.get("tree") != "collapsed" and
                        len(qstore.ordered(db, stage.id)) <= 15),
        "read_only": not _writable(stage.campaign) or stage.archived_at is not None,
        "questionnaire_archived": stage.archived_at is not None,
        "project_structure": _project_structure(db, stage, lang),
        **_editor_notice(request, db, stage, lang),
        "add_group_for": _positive_int(request.query_params.get("add_group")),
        "errors": errors or {},
        "error_texts": {}, "notice_text": "", "values": {},
    }

# Fields of the questionnaire settings form (campaigns.validate_stage_form) → editor section that shows them.
_STAGE_FIELD_SECTIONS = (
    ("respondents", ("respondents", "periodicity")),
    ("schedule", ("start_date", "end_date", "late_days", "max_reminders", "school_days_only",
                  "reminders_on", "schedule", "due_weekday", "period_mode", "max_days_back", "reminder_time")),
    ("messages", tuple(f"{field}_{code}" for field in ("name", "instruction", "thanks")
                       for code in ("fr", "lt", "en"))),
)


def stage_form_page(request: Request, db: Session, stage: Stage, *, values: dict | None,
                    errors: dict | None, notice: str | None = None, status: int = 200):
    """Re-render a refused questionnaire-settings POST (/admin/stages/{sid}, …/schedule, …/delete) in the
    current editor: the section holding the first invalid field, every error listed, the entered values kept."""
    errors = dict(errors or {})
    values = dict(values or {})
    section = next((name for name, fields in _STAGE_FIELD_SECTIONS if any(f in errors for f in fields)), None)
    if section is None:
        if values.get("schedule_bulk"):
            section = "respondents"
        elif notice and notice.startswith("r8a."):
            section = "questions"
        else:
            section = "review"
    context = _manual_context(request, db, stage, errors=errors, section_override=section)
    translate = request.app.state.translations.translator(request_lang(request))
    start = values.get("start")
    day = start.strftime("%d.%m.%Y") if isinstance(start, date) else ""
    context["error_texts"] = {field: translate(code, date=day) for field, code in errors.items()}
    context["notice_text"] = translate(notice) if notice else ""
    context["values"] = values
    if "respondents" in values:
        selected = set(values["respondents"])
        context["selected_respondents"] = selected
        context["respondent_groups"] = _respondent_groups(context["respondents"], selected,
                                                          _asked_roles(db, stage))
    return _render(request, "q9/editor.html" if section == "questions" else "q9/editor_section.html",
                   context, status)


def _join(translate, names: list[str]) -> str:
    names = [f"{name}" for name in names]
    if len(names) <= 1:
        return "".join(names)
    return translate("r9q.r10.list_and", items=", ".join(names[:-1]), last=names[-1])


def _editor_notice(request: Request, db: Session, stage: Stage, lang: str, *, wizard: bool = False) -> dict[str, Any]:
    """One-shot notices of the manual editor (copy / undo / structure created or removed / duplicated) and
    the rows to mark for this view: copied questions, new categories/groups."""
    from . import reuse10
    translate = request.app.state.translations.translator(lang)
    pl = _plural_for(request)
    query = request.query_params
    out: dict[str, Any] = {"q10_toast": None, "copied_ids": set(), "new_categories": set(), "new_groups": set(),
                           "fresh_categories": set(), "fresh_groups": set()}
    copied = _positive_int(query.get("copied"))
    if copied:
        record = reuse10.load_batch(db, copied, stage.id)
        if record is not None and not record.get("undone"):
            sources = [db.get(Stage, sid) for sid in record.get("sources", [])]
            sources = [row for row in sources if row is not None]
            parts = []
            if len(sources) == 1:
                parts.append(translate("r9q.r10.copied_from", project=_text(sources[0].campaign.name, lang),
                                       questionnaire=_text(sources[0].name, lang)))
            elif sources:
                parts.append(translate("r9q.r10.copied_from_many", n=len(sources)))
            created_groups = [db.get(QuestionGroup, gid) for gid in record.get("created_groups", [])]
            created_groups = [g for g in created_groups if g is not None]
            for cid in record.get("created_categories", []):
                category = db.get(QuestionCategory, cid)
                if category is None:
                    continue
                inside = [_text(g.labels, lang) for g in created_groups if g.category_id == cid]
                if len(inside) > 1:
                    parts.append(translate("r9q.r10.new_category_groups", name=_text(category.labels, lang),
                                           groups=_join(translate, inside)))
                elif inside:
                    parts.append(translate("r9q.r10.new_category_group", name=_text(category.labels, lang),
                                           group=inside[0]))
                else:
                    parts.append(translate("r9q.r10.new_category", name=_text(category.labels, lang)))
            for group in created_groups:
                if group.category_id not in record.get("created_categories", []):
                    parts.append(translate("r9q.r10.new_group_in", name=_text(group.labels, lang),
                                           category=_text(db.get(QuestionCategory, group.category_id).labels, lang)))
            if record.get("skipped"):
                parts.append(translate("r9q.r10.copy_skipped_date"))
            out["q10_toast"] = {"title": pl("r9q.r10.copied", len(record["copies"])), "text": " ".join(parts),
                             "undo": record["id"]}
            out["copied_ids"] = set(record["copies"])
            out["new_categories"] = set(record.get("created_categories", []))
            out["new_groups"] = set(record.get("created_groups", []))
    undone = _positive_int(query.get("undone"))
    if undone:
        record = reuse10.load_batch(db, undone, stage.id)
        if record is not None and record.get("undone"):
            names = record.get("removed_categories") or []
            count = record.get("undone_count", len(record.get("copies", [])))
            text_ = (pl("r9q.r10.undone_text_category", count, category=_join(translate, names)) if names
                     else pl("r9q.r10.undone_text", count))
            out["q10_toast"] = {"title": translate("r9q.r10.undone"), "text": text_}
    made = query.get("made")
    made_category = db.get(QuestionCategory, _positive_int(query.get("made_category")) or 0)
    made_group = db.get(QuestionGroup, _positive_int(query.get("made_group")) or 0)
    if made and made_category is not None and made_category.project_id == stage.campaign_id:
        cname = _text(made_category.labels, lang)
        gname = _text(made_group.labels, lang) if made_group is not None else ""
        if made == "new_both" and made_group is not None:
            notice = {"title": translate("r9q.r10.made_both"),
                      "text": translate("r9q.r10.made_both_text" + ("_wz" if wizard else ""), category=cname, group=gname)}
        elif made == "new_category":
            notice = {"title": translate("r9q.r10.made_category"),
                      "text": translate("r9q.r10.made_category_text" + ("_wz" if wizard else ""), category=cname)}
        elif made == "new_group" and made_group is not None:
            notice = {"title": translate("r9q.r10.made_group"),
                      "text": translate("r9q.r10.made_group_text" + ("_wz" if wizard else ""), group=gname, category=cname)}
        else:
            notice = {"title": translate("r9q.r10.made_added"),
                      "text": translate("r9q.r10.made_added_text" + ("_wz" if wizard else ""),
                                        name=f"{cname} › {gname}" if gname else cname)}
        out["q10_toast"] = notice
        if made in ("new_both", "new_category", "added"):
            out["fresh_categories"].add(made_category.id)
        if made_group is not None:
            out["fresh_groups"].add(made_group.id)
    removed = query.get("removed")
    if removed in ("category", "group"):
        name = query.get("removed_name", "")[:200]
        scope = "here" if query.get("removed_scope") == "here" else "project"
        out["q10_toast"] = {"title": translate(f"r9q.r10.removed_{removed}"),
                         "text": translate(f"r9q.r10.removed_{scope}", name=name)}
    notice = request.session.pop("q10_notice", None) if not out["q10_toast"] else None
    if notice and notice.get("kind") == "duplicated" and notice.get("stage") == stage.id:
        out["q10_toast"] = {"title": translate("r9q.r10.duplicated"),
                         "text": translate("r9q.r10.duplicated_text", name=notice.get("name", ""))}
    elif notice:
        request.session["q10_notice"] = notice
    return out


def _project_structure(db: Session, stage: Stage, lang: str) -> list[dict[str, Any]]:
    """Categories (and their groups) of the project for "Create category": existing ones can be reused."""
    used_categories = set(db.scalars(select(StageCategory.category_id).where(StageCategory.stage_id == stage.id)).all())
    used_groups = set(db.scalars(select(StageGroup.group_id).where(StageGroup.stage_id == stage.id)).all())
    return [{"id": node["category"].id, "code": node["category"].code,
             "label": _text(node["category"].labels, lang), "in_stage": node["category"].id in used_categories,
             "groups": [{"id": group.id, "code": group.code, "label": _text(group.labels, lang),
                         "in_stage": group.id in used_groups} for group in node["groups"]]}
            for node in H.library_tree(db, stage.campaign_id)]


@router.get("/admin/stages/{sid}")
def manual_editor(request: Request, sid: int, _user=Depends(_admin),
                  db: Session = Depends(_db)):
    stage = _stage(db, sid)
    lang = request_lang(request)
    if request.query_params.get("library") == "1":
        return request.app.state.ctx.render(request, "admin8/library_select.html", {
            "st": stage, "c": stage.campaign,
            "cname": _text(stage.campaign.name, lang),
            "stage_title": _text(stage.name, lang),
            "library": A8.selection_tree(db, stage, lang),
            "error": None, "error_key": None,
        })
    context = _manual_context(request, db, stage)
    section = context["section"]
    return _render(request, "q9/editor.html" if section == "questions" else
                   "q9/editor_section.html", context)


@router.post("/admin/stages/{sid}/manual")
def manual_save(request: Request, sid: int, _user=Depends(_admin),
                form: dict = Depends(_form), db: Session = Depends(_db)):
    stage = _stage(db, sid)
    _ensure_editable(stage.campaign)
    lang = request_lang(request)
    section = _first(form, "section", "questions")
    if section == "respondents":
        allowed, _reason = _frequency_choices(db, stage, request.app.state.ctx.today())
        try:
            _save_who(db, stage, form, lang, request.app.state.settings, allowed_periodicities=allowed)
        except C.SilentPlaceError:                       # v9.16.1: the page offers no such tick; nothing saved
            db.rollback()
            return _render(request, "q9/editor_section.html",
                           _manual_context(request, db, _stage(db, sid), errors={"respondents": "silent_place"},
                                           section_override="respondents"), 422)
        except FrequencyRefused:                         # r16 w6: a forged change the page does not offer
            db.rollback()
            return _render(request, "q9/editor_section.html",
                           _manual_context(request, db, _stage(db, sid), errors={"periodicity": "refused"},
                                           section_override="respondents"), 422)
    elif section == "schedule":
        _state, editable = _stage_editor_state(request, db, stage)
        try:
            _save_schedule(stage, form, editable)
        except WeeklyScheduleError as exc:
            db.rollback()
            return stage_form_page(request, db, _stage(db, sid), errors=exc.fields, values=exc.values, status=422)
        except ValueError:
            db.rollback()
            return _render(request, "q9/editor_section.html",
                           _manual_context(request, db, _stage(db, sid),
                                           errors={"schedule": "error.invalid"},
                                           section_override="schedule"), 422)
        if stage.periodicity == S.CUSTOM:
            try:
                count = min(max(int(_first(form, "schedule_count", "0")), 0), 1000)
            except ValueError:
                count = 0
            active_emails = []
            active_rows = []
            for index in range(count):
                prefix = f"schedule_{index}_"
                if _first(form, prefix + "active") != "1":
                    continue
                email = _first(form, prefix + "email").lower()
                raw_subject = _first(form, prefix + "subject_id")
                subject_id = int(raw_subject) if raw_subject.isdigit() else None
                active_rows.append((index, email, subject_id, {
                    "weekdays": form.get(prefix + "weekdays", []),
                    "time_mode": _first(form, prefix + "time_mode"),
                    "exact_time": _first(form, prefix + "exact_time"),
                    "reminder_delay": _first(form, prefix + "reminder_delay"),
                    "effective_from": _first(form, prefix + "effective_from"),
                }))
                if email and email not in active_emails:
                    active_emails.append(email)
            # v9.15.1: places that ask nothing are not schedule rows; saving a schedule never unticks them
            # (that is done in Respondents).
            from . import answering
            active_emails += [email for email in answering.silent_places(db, stage) if email not in active_emails]
            try:
                C.set_respondents(db, stage, active_emails)
            except C.SilentPlaceError:
                db.rollback()
                return _render(request, "q9/editor_section.html",
                               _manual_context(request, db, _stage(db, sid), errors={"respondents": "silent_place"},
                                               section_override="schedule"), 422)
            for index, email, subject_id, values in active_rows:
                _version, schedule_errors = S.save_schedule(
                    db, stage, email, subject_id, values,
                    request.app.state.ctx.today(), settings=request.app.state.settings)
                if schedule_errors:
                    db.rollback()
                    return _render(request, "q9/editor_section.html",
                                   _manual_context(request, db, _stage(db, sid),
                                                   errors={"schedule": next(iter(schedule_errors.values()))},
                                                   section_override="schedule"),
                                   422)
    elif section == "messages":
        names, instructions, thanks = {}, {}, {}
        for code in ("fr", "lt", "en"):
            names[code] = _first(form, f"name_{code}")
            instructions[code] = _first(form, f"instruction_{code}")
            thanks[code] = _first(form, f"thanks_{code}")
        too_long = {f"instruction_{code}": "r12.heading.error_comment_long"
                    for code, text in instructions.items() if len(text) > HEADING_COMMENT_MAX}
        if too_long:
            db.rollback()
            return stage_form_page(request, db, _stage(db, sid), errors=too_long,
                                   values={key: _first(form, key) for key in _STAGE_FIELD_SECTIONS[2][1]},
                                   status=422)
        if all(names.values()):
            stage.name = names
        stage.instruction, stage.thanks = instructions, thanks
    else:
        name = _first(form, "name")
        if name:
            labels = dict(stage.name or {})
            labels[lang] = name
            if not labels.get("fr"):
                labels["fr"] = name
            stage.name = labels
    # Round 13 (owner): saving edits never takes a launched questionnaire back to draft; a draft stays a draft.
    db.commit()
    return _saved(request, _redirect(f"/admin/stages/{stage.id}?section={section}"))


@router.post("/admin/stages/{sid}/launch")
def stage_launch(request: Request, sid: int, _user=Depends(_admin),
                 form: dict = Depends(_form), db: Session = Depends(_db)):
    """Review tab of the manual editor: launch the questionnaire, or keep it as a draft (nothing changes)."""
    stage = _stage(db, sid)
    _ensure_stage_editable(stage)
    launching = _first(form, "launch_choice", "launch") == "launch"
    if launching and not _launch(request, db, stage):
        db.rollback()
        return _render(request, "q9/editor_section.html",
                       _manual_context(request, db, _stage(db, sid), section_override="review"), 422)
    if launching:
        audit.record(db, "questionnaire.launched", actor_email=request.state.user.email,
                     object_type="questionnaire", object_id=stage.id, object_label=_text(stage.name, "en"),
                     project_id=stage.campaign_id)
    db.commit()
    return _saved(request, _redirect(f"/admin/stages/{stage.id}?section=review"))


HEADING_NAME_MAX, HEADING_COMMENT_MAX = 120, 500
HEADING_SECTIONS = ("questions", "respondents", "schedule", "messages", "review")


@router.post("/admin/stages/{sid}/heading")
def stage_heading(request: Request, sid: int, _user=Depends(_admin),
                  form: dict = Depends(_form), db: Session = Depends(_db)):
    """Rename the questionnaire / edit its respondent comment in the current language.

    Only texts change: the questionnaire keeps its id (links, answers, drafts, charts) and its
    launch state, so a running questionnaire is not sent back to draft.
    """
    stage = _stage(db, sid)
    _ensure_stage_editable(stage)
    lang = request_lang(request)
    back = _first(form, "back")
    back = back if back in HEADING_SECTIONS else "questions"
    raw_name = (form.get("name") or [""])[0]
    raw_comment = (form.get("comment") or [""])[0]
    name = " ".join(str(raw_name).split())
    comment = str(raw_comment).replace("\r\n", "\n").strip()
    errors = {}
    if not name:
        errors["name"] = "r12.heading.error_name"
    elif len(name) > HEADING_NAME_MAX:
        errors["name"] = "r12.heading.error_name_long"
    if len(comment) > HEADING_COMMENT_MAX:
        errors["comment"] = "r12.heading.error_comment_long"
    # Round 14: the other languages from the Translations block (only those the form sent).
    others: dict[str, tuple[str, str]] = {}
    raw_others: dict[str, str] = {}
    for code in ("fr", "lt", "en"):
        if code == lang or f"name_{code}" not in form:
            continue
        raw_others[f"name_{code}"] = (form.get(f"name_{code}") or [""])[0]
        raw_others[f"comment_{code}"] = (form.get(f"comment_{code}") or [""])[0]
        other_name = " ".join(str(raw_others[f"name_{code}"]).split())
        other_comment = str(raw_others[f"comment_{code}"]).replace("\r\n", "\n").strip()
        if len(other_name) > HEADING_NAME_MAX:
            errors[f"name_{code}"] = "r12.heading.error_name_long"
        if len(other_comment) > HEADING_COMMENT_MAX:
            errors[f"comment_{code}"] = "r12.heading.error_comment_long"
        others[code] = (other_name, other_comment)
    if errors:
        context = _manual_context(request, db, stage, section_override=back)
        context.update({"heading_errors": errors,
                        "heading_values": {"name": raw_name, "comment": raw_comment, **raw_others}})
        return _render(request, "q9/editor.html" if back == "questions" else "q9/editor_section.html",
                       context, 422)
    names = dict(stage.name or {})
    comments = dict(stage.instruction or {})
    names[lang] = name
    comments[lang] = comment
    for code, (other_name, other_comment) in others.items():
        names[code] = other_name
        comments[code] = other_comment
    if not names.get("fr"):
        names["fr"] = name                       # French is the fallback of every language: never empty
    stage.name = names
    stage.instruction = comments
    db.commit()
    return _saved(request, _redirect(f"/admin/stages/{stage.id}?section={back}"))


@router.post("/admin/stages/{sid}/structure")
def inline_structure(request: Request, sid: int, _user=Depends(_admin),
                     form: dict = Depends(_form), db: Session = Depends(_db)):
    stage = _stage(db, sid)
    _ensure_editable(stage.campaign)
    try:
        made = _save_structure(db, stage, form, request_lang(request))
        db.commit()
    except H.HierarchyError:
        db.rollback()
        return _redirect(f"/admin/stages/{sid}?structure_error=1")
    return _redirect(f"/admin/stages/{sid}?{_structure_query(made)}#questions")


@router.post("/admin/stages/{sid}/structure/delete")
def delete_structure_node(request: Request, sid: int, _user=Depends(_admin),
                          form: dict = Depends(_form), db: Session = Depends(_db)):
    """Delete an empty category or group from this questionnaire. When another questionnaire of the project
    still uses it (or has questions in it), it is only removed from this questionnaire's structure; otherwise
    it is deleted from the project (a category with its empty groups). Refused once a question is inside."""
    stage = _stage(db, sid)
    _ensure_editable(stage.campaign)
    kind, _sep, raw_id = _first(form, "node").partition(":")
    item_id = _positive_int(raw_id)
    back = (f"/admin/stages/{sid}/setup/3" if _first(form, "next") == "wizard"
            else f"/admin/stages/{sid}")
    model = QuestionCategory if kind == "category" else QuestionGroup if kind == "group" else None
    item = db.get(model, item_id) if model is not None and item_id else None
    category = item if kind == "category" else (db.get(QuestionCategory, item.category_id) if item else None)
    if item is None or category is None or category.project_id != stage.campaign_id:
        raise HTTPException(404, "Not found")
    group_ids = ([item.id] if kind == "group" else
                 list(db.scalars(select(QuestionGroup.id).where(QuestionGroup.category_id == item.id)).all()))
    here = select(Question.id).where(Question.stage_id == stage.id)
    here = (here.where(Question.group_id == item.id) if kind == "group"
            else here.where(Question.category_id == item.id))
    if db.scalar(here.limit(1)) is not None:
        sep = "&" if "?" in back else "?"
        return _redirect(f"{back}{sep}structure_error=not_empty")
    name = _text(item.labels, request_lang(request))
    if kind == "group":
        H.deselect_group(db, stage, item)
        used = (db.scalar(select(Question.id).where(Question.group_id == item.id).limit(1)) is not None or
                db.scalar(select(StageGroup.stage_id).where(StageGroup.group_id == item.id).limit(1)) is not None)
    else:
        H.deselect_category(db, stage, item)
        used = (db.scalar(select(Question.id).where(Question.category_id == item.id).limit(1)) is not None or
                db.scalar(select(StageCategory.stage_id).where(StageCategory.category_id == item.id).limit(1))
                is not None or
                db.scalar(select(StageGroup.stage_id).where(StageGroup.group_id.in_(group_ids or [-1])).limit(1))
                is not None)
    if not used:
        if kind == "group":
            H.delete_group(db, item)
        else:
            for group in db.scalars(select(QuestionGroup).where(QuestionGroup.id.in_(group_ids or [-1]))).all():
                db.delete(group)
            db.flush()
            H.delete_category(db, item)
    db.commit()
    sep = "&" if "?" in back else "?"
    return _redirect(f"{back}{sep}{urlencode({'removed': kind, 'removed_name': name, 'removed_scope': 'here' if used else 'project'})}")


@router.post("/admin/questions/{qid}/move-to")
def move_question(request: Request, qid: int, _user=Depends(_admin),
                  form: dict = Depends(_form), db: Session = Depends(_db)):
    question = _question(db, qid)
    _ensure_editable(question.stage.campaign)
    old_category, old_group = question.category_id, question.group_id
    try:
        category_id, group_id = A8.parse_placement(
            _first(form, "placement", "questionnaire"))
        H.move_question(db, question, category_id=category_id, group_id=group_id)
        db.commit()
    except H.HierarchyError:
        db.rollback()
        return _redirect(f"/admin/stages/{question.stage_id}?move_error=1")
    query = urlencode({"moved": qid, "from_category": old_category or "",
                       "from_group": old_group or ""})
    return _redirect(f"/admin/stages/{question.stage_id}?{query}")


# --------------------------------------------------------------------------- Reuse questions (Round 10)

def _ids(values) -> list[int]:
    out = []
    for raw in values or []:
        for part in str(raw).split(","):
            value = _positive_int(part.strip())
            if value is not None:
                out.append(value)
    return out


def _pk_i18n(request: Request, plurals: dict[str, str], plain: dict[str, str] | None = None) -> str:
    """Raw message templates for the picker script (plural forms one/few/many; {n}, {query} filled in JS)."""
    import json
    translate = request.app.state.translations.translator(request_lang(request))
    out = {f"{name}_{form}": translate(f"{key}_{form}") for name, key in plurals.items()
           for form in ("one", "few", "many")}
    out.update({name: translate(key) for name, key in (plain or {}).items()})
    return json.dumps(out, ensure_ascii=False)


TREE_I18N = {"match": "r9q.r10.tree.n_matches", "match_query": "r9q.r10.tree.n_match_query"}


def _reuse_context(request: Request, db: Session, stage: Stage, *, search: str, selected: set[int],
                   form: dict | None = None) -> dict[str, Any]:
    from . import reuse10, tree10
    lang = request_lang(request)
    user = request.state.user
    tree = tree10.build(db, user.email, lang, mode=tree10.REUSE, current_stage=stage, search=search,
                        selected=selected)
    if form is not None and _first(form, "js") != "1":
        new = tree10.apply_selection(tree, picked=_ids(form.get("pick")), picked_before=_ids(form.get("sel_was")),
                                     nodes=form.get("node", []), nodes_before=form.get("node_was", []))
        tree10.reselect(tree, new)
    order = tree10.selection_in_order(tree)
    questions = [tree.questions[qid].obj for qid in order]
    choices = {key: _first(form, key) for key in (form or {}) if key.startswith("near_")}
    plan = reuse10.plan(db, stage, questions, lang, choices)
    # Links stay inside one project (owner): the option exists only when every selected question comes from
    # this project, and then it is ON by default.
    other_project = any(q.stage.campaign_id != stage.campaign_id for q in questions)
    linkable = [] if other_project else [q for q in questions
                                         if q.type in CHART_TYPES and q.type != "matrix" and q.stage_id != stage.id]
    default_link = bool(linkable)
    link_copies = default_link
    if form is not None and _first(form, "link_shown") == "1":
        posted = _first(form, "link_copies") == "1"
        rendered_default = _first(form, "link_default") == "1"
        if posted != rendered_default:     # the user changed it: keep their choice
            link_copies = posted and bool(linkable)
    answering = set(C.stage_respondent_roles(db, stage))
    warnings = []
    for role in ANSWER_ROLES:
        # No respondents chosen yet = nothing to compare with (the roles follow when people are added).
        if role in answering or not stage.respondents:
            continue
        count = sum(1 for q in questions if q.id not in plan.skipped and role in C.question_roles(q))
        if count:
            warnings.append({"role": role, "count": count})
    return {"stage": stage, "project": stage.campaign, "project_name": _text(stage.campaign.name, lang),
            "stage_name": _text(stage.name, lang), "tree": tree, "selected_order": order,
            "plan": plan, "copy_count": len(order) - len(plan.skipped), "linkable": bool(linkable),
            "link_copies": link_copies, "link_default": default_link, "role_warnings": warnings,
            "search": tree.search, "pk_i18n": _pk_i18n(request, TREE_I18N)}


@router.get("/admin/stages/{sid}/reuse")
def reuse_page(request: Request, sid: int, _user=Depends(_admin), db: Session = Depends(_db)):
    stage = _stage(db, sid)
    _ensure_editable(stage.campaign)
    context = _reuse_context(request, db, stage, search=request.query_params.get("search", "")[:200],
                             selected=set(_ids(request.query_params.getlist("pick"))))
    return _render(request, "q9/reuse.html", context)


@router.post("/admin/stages/{sid}/reuse")
def reuse_post(request: Request, sid: int, _user=Depends(_admin), form: dict = Depends(_form),
               db: Session = Depends(_db)):
    from . import reuse10
    stage = _stage(db, sid)
    _ensure_editable(stage.campaign)
    action = _first(form, "action", "copy")
    search = "" if action == "clear_search" else _first(form, "search")[:200]
    context = _reuse_context(request, db, stage, search=search, selected=set(_ids(form.get("pick"))),
                             form=form)
    if action != "copy":
        return _render(request, "q9/reuse.html", context)
    if not context["copy_count"]:
        return _render(request, "q9/reuse.html", {**context, "error": "nothing_selected"}, 422)
    questions = [context["tree"].questions[qid].obj for qid in context["selected_order"]]
    choices = {key: _first(form, key) for key in form if key.startswith("near_")}
    record = reuse10.execute(db, stage, questions, request_lang(request), choices=choices,
                             link_to_originals=context["link_copies"])
    db.commit()
    return _redirect(f"/admin/stages/{stage.id}?copied={record['id']}#questions")


@router.post("/admin/stages/{sid}/reuse/{batch}/undo")
def reuse_undo(request: Request, sid: int, batch: int, _user=Depends(_admin), _form_data: dict = Depends(_form),
               db: Session = Depends(_db)):
    from . import reuse10
    stage = _stage(db, sid)
    _ensure_editable(stage.campaign)
    try:
        reuse10.undo(db, batch, stage, request_lang(request))
    except reuse10.UndoError as exc:
        db.rollback()
        if str(exc) == "not_found":
            raise HTTPException(404, "Not found")
        return _redirect(f"/admin/stages/{stage.id}?undo_error=answered#questions")
    db.commit()
    return _redirect(f"/admin/stages/{stage.id}?undone={batch}#questions")


# --------------------------------------------------------------------------- questions

def _type_rows(db: Session, stage: Stage) -> list[dict[str, Any]]:
    return [{"type": qtype, "k": qtype,
             "disabled": qtype == "date" and C.has_date_question(db, stage.id),
             "recommended": qtype == "scale"} for qtype in TYPES]


# Served through routes_admin9.guarded_question_* (lifecycle guard first); not a route itself.
def question_new(request: Request, sid: int, _user=Depends(_admin),
                 db: Session = Depends(_db)):
    stage = _stage(db, sid)
    _ensure_stage_editable(stage)
    qtype = qstore.valid_type(request.query_params.get("type"))
    if qtype is None:
        return _render(request, "q9/qtypes.html", {"stage": stage,
            "stage_name": _text(stage.name, request_lang(request)),
            "types": _type_rows(db, stage),
            "placement": request.query_params.get("placement") or ""})
    if C.can_add_type(db, stage.id, qtype):
        return _render(request, "q9/qtypes.html", {"stage": stage,
            "stage_name": _text(stage.name, request_lang(request)),
            "types": _type_rows(db, stage), "error": "one_date"}, 422)
    values = qstore.empty_values(qtype)
    values["roles"] = C.default_roles(db, stage)
    values["placement"] = request.query_params.get("placement") or "questionnaire"
    if qtype == "scale":
        values.update({"min": "0", "max": "4", "required": True, "allow_na": True})
        for code, labels in DEFAULT_SCALE_LABELS.items():
            values[f"min_label_{code}"], values[f"max_label_{code}"] = labels
    elif qtype == "matrix":
        values.update({"min": "0", "max": "4", "required": True, "allow_na": True,
                       "matrix_rows": qstore.blank_matrix_rows(3),
                       "matrix_columns": qstore.blank_matrix_rows(3, columns=True)})
    elif qtype == "change":
        values.update({"required": True, "allow_na": True})
    elif qtype == "yesno":
        values["required"] = True
        defaults = core9.effective_yes_no_labels({})
        for code in ("fr", "lt", "en"):
            values[f"yes_label_{code}"] = defaults["yes"][code]
            values[f"no_label_{code}"] = defaults["no"][code]
    elif qtype in ("number", "choice", "checks"):
        values["required"] = True
        if qtype == "number":
            # Q2: a new number question has no range until one is entered (the hint says so).
            values.update({"min": "", "max": ""})
    elif qtype == "duration":
        values.update({"required": True, "allow_na": True})
    elif qtype == "text":
        values["max_length"] = "500"
    if qtype == "checks":
        values["multiple"] = True
    options = qstore.blank_option_rows(3) if qtype in OPTION_TYPES else []
    return _question_form(request, db, stage, qtype, values, options, {})


LINK_ACTIONS = ("link_open", "link_search", "link_apply", "link_cancel", "link_clear")


def _meta_line(translate, q: Question, lang: str) -> str:
    """"Scale 0–4", "Change −2 to +2", "Number · mg" — the editor's wording of a question's answer type."""
    out = translate(f"r9q.type.{q.type}")
    if q.type == "scale" and q.min is not None and q.max is not None:
        out += f" {q.min}–{q.max}"
    elif q.type == "change":
        out += " " + translate("r9q.meta.change_range")
    elif q.type == "number":
        unit = _text(q.unit_labels, lang)
        if unit:
            out += f" · {unit}"
    elif q.type == "matrix" and q.min is not None and q.max is not None:
        out += f" {q.min}–{q.max}"
    elif q.type == "duration":
        out += " · h:min"
    return out


def _linked_rows(request: Request, db: Session, question: Question | None, adds: list[int],
                 unlinked: list[int], lang: str) -> tuple[list[dict[str, Any]], int]:
    """Rows of "Linked questions": the question's link group (minus pending Unlinks) plus the questions picked in
    "Link similar question" (saved with Save question; each joins alone — links.move_to_group). Questions in
    projects the user can't open are counted, not listed."""
    from . import links, tree10
    translate = request.app.state.translations.translator(lang)
    members: list[Question] = []
    seen = {question.id} if question is not None and question.id else set()
    if question is not None and question.id:
        for row in links.members(db, question):
            if row.id not in seen and row.id not in unlinked:
                members.append(row)
                seen.add(row.id)
    pending: set[int] = set()
    for target_id in adds:
        row = db.get(Question, target_id)
        if row is not None and row.id not in seen and row.id not in unlinked:
            members.append(row)
            seen.add(row.id)
            pending.add(row.id)
    visible = tree10.visible_project_ids(db, request.state.user.email)
    rows, hidden = [], 0
    for row in members:
        if row.stage is None or row.stage.campaign_id not in visible:
            hidden += 1
            continue
        roles = ", ".join(translate(f"r9q.role.{role}") for role in C.question_roles(row))
        rows.append({"id": row.id, "label": _text(row.labels, lang), "pending": row.id in pending,
                     "meta": " · ".join(part for part in (_text(row.stage.campaign.name, lang),
                                                          _text(row.stage.name, lang), roles,
                                                          _meta_line(translate, row, lang)) if part)})
    return rows, hidden


def _probe(stage: Stage, qtype: str, values: dict, question: Question | None,
           option_rows: list | None = None) -> Question:
    """A transient question with the form's current (unsaved) answer settings, for compatibility checks."""
    def number(name):
        try:
            return int(str(values.get(name, "")).strip())
        except ValueError:
            return None
    options = None
    if qtype in OPTION_TYPES:
        rows = [row for row in (option_rows or []) if any(row.get(f"label_{c}") for c in ("fr", "lt", "en"))]
        if rows:
            saved = {o.get("id"): o for o in (question.options or [])} if question is not None else {}
            options = [{"id": row.get("id") or f"new{index}",
                        "label": {c: row.get(f"label_{c}", "") for c in ("fr", "lt", "en")},
                        **({"hidden": saved[row["id"]].get("hidden")} if row.get("id") in saved and
                           "hidden" in saved[row["id"]] else {})}
                       for index, row in enumerate(rows)]
        elif question is not None:
            options = question.options
    unit_key = str(values.get("unit_key") or "") or (question.unit_key if question is not None else None)
    return Question(id=question.id if question is not None else None, key=question.key if question else "",
                    type=qtype, min=number("min") if qtype in ("scale", "matrix", "number") else None,
                    max=number("max") if qtype in ("scale", "matrix", "number") else None, unit_key=unit_key or None,
                    options=options, stage_id=stage.id, labels={}, position=0, required=False, hidden=False,
                    link_key=question.link_key if question is not None else None)


def _link_messages(request: Request, db: Session, tree, probe: Question, probe_label: str, probe_unit: str,
                   stage_names: dict[int, str], lang: str) -> None:
    """Muted note + full error (naming both questions and what to change) for every incompatible question;
    the "already linked to …" warning for a compatible question that is linked to other questions."""
    from . import links
    translate = request.app.state.translations.translator(lang)
    b_type = translate(f"r9q.type.{probe.type}")
    b_range = f"{probe.min}–{probe.max}" if probe.min is not None and probe.max is not None else ""
    for node in tree.questions.values():
        q = node.obj
        problem = node.meta.get("problem")
        node.meta["note"] = node.meta["error"] = ""
        node.meta["same_error"] = translate("r9q.r10.link.err_same", stage=stage_names.get(q.stage_id, ""))
        node.meta["warn"] = ""
        if node.meta.get("relink"):
            names = [translate("r9q.r10.link.warn_name", label=_text(other.labels, lang),
                               stage=stage_names.get(other.stage_id, ""))
                     for other in (db.get(Question, qid) for qid in node.meta.get("group_other_ids") or [])
                     if other is not None]
            node.meta["warn"] = translate("r9q.r10.link.warn_linked", a=node.label, names=", ".join(names))
        if not problem:
            continue
        code = problem[0]
        a = node.label
        if code == links.OTHER_TYPE:
            node.meta["note"] = translate("r9q.r10.link.note_type")
            node.meta["error"] = translate("r9q.r10.link.err_type", a=a, b=probe_label,
                                           a_type=translate(f"r9q.type.{q.type}"), b_type=b_type)
        elif code == links.OTHER_SCALE:
            a_range = f"{q.min}–{q.max}"
            node.meta["note"] = translate("r9q.r10.link.note_scale", range=a_range)
            if not node.meta.get("can_manage_other"):
                tail = "r9q.r10.link.err_scale_pick"
            elif node.meta.get("both_answered"):
                tail = "r9q.r10.link.err_scale_answered"
            else:
                tail = "r9q.r10.link.err_scale_change"
            node.meta["error"] = translate("r9q.r10.link.err_scale", a=a, b=probe_label, a_range=a_range,
                                           b_range=b_range) + " " + translate(tail, b_range=b_range)
        elif code == links.OTHER_UNIT:
            node.meta["note"] = translate("r9q.r10.link.note_unit")
            node.meta["error"] = translate("r9q.r10.link.err_unit", a_unit=_text(q.unit_labels, lang) or (q.unit_key or ""),
                                           b_unit=probe_unit or (probe.unit_key or ""))
        elif code == links.OTHER_OPTIONS:
            node.meta["note"] = translate("r9q.r10.link.note_options")
            node.meta["error"] = translate("r9q.r10.link.err_options")
        elif code == links.SAME_QUESTIONNAIRE:
            stage_name = stage_names.get(problem[1].get("stage_id"), "")
            node.meta["note"] = translate("r9q.r10.link.note_same")
            node.meta["error"] = translate("r9q.r10.link.err_same", stage=stage_name)


def _link_picker(request: Request, db: Session, stage: Stage, qtype: str, values: dict,
                 question: Question | None, linked_ids: set[int], picks: list[int], search: str,
                 lang: str, option_rows: list | None = None, relinks: list[int] | None = None) -> dict[str, Any]:
    from . import tree10
    probe = _probe(stage, qtype, values, question, option_rows)
    tree = tree10.build(db, request.state.user.email, lang, mode=tree10.LINK, current_stage=stage,
                        search=search, selected=picks, probe=probe, linked_ids=linked_ids)
    stage_names = {row.id: _text(row.name, lang) for row in db.scalars(select(Stage)).all()}
    probe_label = str(values.get(f"label_{lang}") or "").strip() or (
        _text(question.labels, lang) if question is not None else "")
    probe_unit = str(values.get(f"unit_label_{lang}") or "").strip()
    _link_messages(request, db, tree, probe, tree10.split_code(probe_label)[1], probe_unit, stage_names, lang)
    # Ticked questions: incompatible ones, and a second question of one questionnaire.
    bad: set[int] = set()
    same: set[int] = set()
    seen_stages: set[int] = set()
    for qid in tree10.selection_in_order(tree):
        node = tree.questions[qid]
        if node.meta.get("problem"):
            bad.add(qid)
            continue
        if node.meta["stage_id"] in seen_stages:
            bad.add(qid)
            same.add(qid)
        seen_stages.add(node.meta["stage_id"])
    # Ticked questions linked to other questions: only after "Unlink and link to this question".
    relinked = {qid for qid in (relinks or []) if qid in tree.selected and tree.questions[qid].meta.get("relink")}
    confirm = {qid for qid in tree.selected - bad if tree.questions[qid].meta.get("relink")} - relinked
    translate = request.app.state.translations.translator(lang)
    head = probe_label
    meta = _meta_line(translate, probe, lang) if probe.type else ""
    i18n = _pk_i18n(request, {**TREE_I18N, "selected": "r9q.r10.link.n_selected", "bad": "r9q.r10.link.n_bad",
                              "apply": "r9q.r10.link.apply_n", "confirm": "r9q.r10.link.n_confirm"},
                    {"none": "r9q.r10.link.none_selected", "apply_none": "r9q.r10.link.apply"})
    return {"tree": tree, "bad": bad, "same": same, "confirm": confirm, "relinked": relinked,
            "count": len(tree.selected), "head": head, "head_meta": meta,
            "search": tree.search, "pk_i18n": i18n}


def _pending_group_ids(db: Session, question: Question | None, values: dict) -> set[int]:
    """Ids of the questions the edited question is (to be) linked to: its link group minus pending Unlinks, plus
    the picked questions (each joins alone)."""
    from . import links
    linked_ids = {qid for qid in _ids(values.get("indicator_id") or []) if db.get(Question, qid) is not None}
    if question is not None:
        linked_ids |= {row.id for row in links.members(db, question)}
        linked_ids.discard(question.id)
    return linked_ids - set(_ids(values.get("unlinked") or []))


def _picker_for(request: Request, db: Session, stage: Stage, qtype: str, values: dict, options: list,
                question: Question | None, picks: list[int], search: str,
                relinks: list[int] | None = None) -> dict[str, Any]:
    lang = request_lang(request)
    linked_ids = _pending_group_ids(db, question, values)
    return _link_picker(request, db, stage, qtype, values, question, linked_ids, picks, search, lang, options,
                        relinks)


# Round 14: every error of the question form is named in the banner, linked to its field, and the field is marked
# (qform.html: mark(id) / mark_msg(id)). Other-language labels live in the Translations block ("tr-..." ids).
# Per-language fields: (label key, id in the current language, id of another language; {code} = fr/lt/en).
_QFORM_LANG_FIELDS = {"label": ("qform.question", "question-text", "label-{code}"),
                      "unit_label": ("qform.unit", "unit-label", "unit-label-{code}"),
                      "prompt_hint": ("qform.prompt_hint", "prompt-hint", "tr-prompt-hint-{code}"),
                      "min_label": ("qform.low_label", "min-label", "tr-min-label-{code}"),
                      "max_label": ("qform.high_label", "max-label", "tr-max-label-{code}"),
                      "yes_label": ("qform.yes_label", "yes-label", "tr-yes-label-{code}"),
                      "no_label": ("qform.no_label", "no-label", "tr-no-label-{code}")}
# French is filled from the current language when left empty: a missing French value then means the
# current-language field is empty — that is the field to point at.
_QFORM_FR_FROM_CURRENT = ("label", "unit_label", "min_label", "max_label")
_QFORM_FIELDS = {"decimals": ("qform.decimals", "decimals"), "unit_key": ("qform.unit_code", "unit-key"),
                 "key": ("qform.question", "question-text"), "max_days_back": ("qform.max_days_back", "max-days"),
                 "chart_direction": ("qform.chart_direction", "chart-direction-first"),
                 "roles": ("qform.who", "roles-first"), "placement": ("qform.position", "placement"),
                 "max_length": ("qform.answer_length", "text-size-short"),
                 "options": ("qform.answer_settings", "option-1"),
                 "matrix_row": ("qform.matrix_rows", "matrix-row-1"),
                 "matrix_col": ("qform.matrix_columns", "matrix-col-1"),
                 "duration_min_hours": ("qform.minimum", "duration-min-hours"),
                 "duration_max_hours": ("qform.maximum", "duration-max-hours"),
                 "indicator_id": ("qform.answer_settings", "link-similar")}
_QFORM_ADVANCED_IDS = ("label-", "unit-label-", "unit-key", "chart-direction-first", "tr-")


def _qform_errors(errors: dict, translate, editing_lang: str, values: dict,
                  qtype: str = "") -> tuple[list[dict], dict, bool]:
    """(banner rows, {field id: message}, open the Advanced block). Every row has a field to go to."""
    rows, marked = [], {}
    for key, code in errors.items():
        message = translate(code if "." in str(code) else f"error.{code}")
        target, label = None, None
        found = re.fullmatch(r"(label|unit_label|prompt_hint|min_label|max_label|yes_label|no_label)_(fr|lt|en)", key)
        scale = re.fullmatch(r"scale_label_(-?\d+)_(fr|lt|en)", key)
        change = re.fullmatch(r"change_label_(-?\d+)_(fr|lt|en)", key)
        if found:
            prefix, lang_code = found.groups()
            name_key, current_id, other_id = _QFORM_LANG_FIELDS[prefix]
            language = translate(f"r9q.language.{lang_code}")
            if lang_code == editing_lang:
                target, label = current_id, f"{translate('r9q.' + name_key)} · {language}"
            elif (lang_code == "fr" and prefix in _QFORM_FR_FROM_CURRENT and code == "error.required"
                  and not values.get(f"{prefix}_{editing_lang}")):
                target, label = current_id, translate("r9q." + name_key)
            else:
                target = other_id.format(code=lang_code)
                label = f"{translate('r9q.' + name_key)} · {language}"
        elif scale:
            point, lang_code = scale.groups()
            target = f"tr-scale-{point}-{lang_code}"
            label = f"{translate('r9q.qform.value_labels')} · {point} · {translate(f'r9q.language.{lang_code}')}"
        elif change:
            point, lang_code = change.groups()
            target = f"change-{point}" if lang_code == editing_lang else f"tr-change-{point}-{lang_code}"
            label = f"{translate('r9q.qform.value_labels')} · {point} · {translate(f'r9q.language.{lang_code}')}"
        elif key in ("min", "max"):
            target = (f"number-{key}" if qtype == "number" else key)
            label = translate("r9q.qform.minimum" if key == "min" else "r9q.qform.maximum")
        elif key in _QFORM_FIELDS:
            name_key, target = _QFORM_FIELDS[key]
            label = translate("r9q." + name_key)
        else:                                   # unknown key: still named; the form's first field is the way in
            target, label = "question-text", translate("r9q.qform.answer_settings")
        marked.setdefault(target, message)
        rows.append({"label": label, "message": message, "target": target})
    advanced = any(target.startswith(_QFORM_ADVANCED_IDS) for target in marked)
    return rows, marked, advanced


def _question_form(request: Request, db: Session, stage: Stage, qtype: str,
                   values: dict, options: list, errors: dict,
                   question: Question | None = None, status: int = 200, *,
                   link_open: bool = False, link_picks: list[int] | None = None, link_search: str = "",
                   link_error: str | None = None, link_relinks: list[int] | None = None):
    lang = request_lang(request)
    values = dict(values)
    values.setdefault("placement", A8.placement_value(question))
    adds = _ids(values.get("indicator_id") if isinstance(values.get("indicator_id"), list)
                else [values.get("indicator_id")] if values.get("indicator_id") else [])
    unlinked = _ids(values.get("unlinked") or [])
    linked_rows, linked_hidden = ([], 0)
    picker = None
    if qtype in CHART_TYPES and qtype != "matrix":
        linked_rows, linked_hidden = _linked_rows(request, db, question, adds, unlinked, lang)
        if link_open:
            picker = _picker_for(request, db, stage, qtype, values, options, question,
                                 link_picks or [], link_search, link_relinks)
    scale_preview = []
    if qtype in ("scale", "matrix"):
        try:
            lo, hi = int(values.get("min", "")), int(values.get("max", ""))
            if 2 <= hi - lo + 1 <= 10:
                scale_preview = list(range(lo, hi + 1))
        except (TypeError, ValueError):
            pass
    if qtype == "matrix":
        values.setdefault("matrix_rows", qstore.matrix_rows(question.matrix_rows) if question else
                          qstore.blank_matrix_rows(3))
        values.setdefault("matrix_columns", qstore.matrix_rows(question.matrix_columns, columns=True) if question else
                          qstore.blank_matrix_rows(3, columns=True))
    people = _respondents(db, stage.campaign_id, request.app.state.settings)
    selected = {row.email for row in stage.respondents}
    role_holders = {role: [person for person in people
                           if person["role"] == role and person["email"] in selected]
                    for role in ANSWER_ROLES}
    can_toggle = bool(question is None or qtype not in OPTION_TYPES or
                      core9.can_toggle_multiple(question))
    list_items = ([L.label(item, lang) for item in L.items(db, qtype, include_hidden=False)]
                  if qtype in LIST_TYPES else [])
    error_rows, marked, advanced_errors = _qform_errors(
        errors, request.app.state.translations.translator(lang), lang, values, qtype)
    return _render(request, "q9/qform.html", {
        "stage": stage, "question": question,
        "error_rows": error_rows, "marked": marked, "advanced_errors": advanced_errors,
        "stage_name": _text(stage.name, lang), "qtype": qtype,
        "values": values, "options": options, "errors": errors,
        "editing_lang": lang, "placements": _placements(db, stage, lang),
        "answer_roles": ANSWER_ROLES, "change_values": CHANGE_VALUES,
        "change_field": qstore.change_label_field, "option_types": OPTION_TYPES,
        "scale_label_field": qstore.scale_label_field,
        "list_types": LIST_TYPES, "chart_types": CHART_TYPES,
        "linked_rows": linked_rows, "linked_hidden": linked_hidden,
        "link_adds": adds, "link_unlinked": unlinked, "picker": picker, "link_error": link_error,
        "link_relinked": [qid for qid in _ids(values.get("relink") or []) if qid in adds],
        "scale_preview": scale_preview, "role_holders": role_holders,
        "list_items": list_items,
        "shape_editable": qstore.shape_editable(db, question) if question else True,
        "can_toggle_multiple": can_toggle,
        "mode": "edit" if question else "new",
        "question_id": question.id if question else None,
        "action": f"/admin/questions/{question.id}" if question else
                  f"/admin/stages/{stage.id}/questions",
    }, status)


def _parse_question(db: Session, request: Request, stage: Stage, qtype: str,
                    form: dict, existing: Question | None = None):
    # The compact form keeps the active-language question in the main field
    # and exposes the other translations in the advanced panel.  Copy those
    # visible advanced values into the established storage wire format.
    current_lang = request_lang(request)
    for code in ("fr", "lt", "en"):
        if code == current_lang:
            continue
        translated = _first(form, f"translation_{code}")
        if translated or f"translation_{code}" in form:
            form[f"label_{code}"] = [translated]
    A8.preserve_other_question_languages(form, current_lang)
    if qtype == "text":
        text_size = _first(form, "text_size")
        if text_size in ("short", "long"):
            form["max_length"] = ["500" if text_size == "short" else "5000"]
    if qtype == "date" and W.is_weekly(stage):
        # The questionnaire's own "Fill in back up to" applies: the question keeps its stored value.
        stored = existing.max_days_back if existing is not None else None
        form["max_days_back"] = ["" if stored is None else str(stored)]
    if current_lang != "fr":
        for prefix in ("min_label", "max_label"):
            current = _first(form, f"{prefix}_{current_lang}")
            if current and not _first(form, f"{prefix}_fr"):
                form[f"{prefix}_fr"] = [current]
        if qtype in ("scale", "matrix"):
            try:
                lo, hi = int(_first(form, "min")), int(_first(form, "max"))
            except ValueError:
                lo, hi = 1, 0
            for point in range(lo, hi + 1):
                current_field = qstore.scale_label_field(point, current_lang)
                french_field = qstore.scale_label_field(point, "fr")
                current = _first(form, current_field)
                if current and not _first(form, french_field):
                    form[french_field] = [current]
        if qtype == "matrix":
            for prefix in ("matrix_row_label", "matrix_col_label"):
                current = list(form.get(f"{prefix}_{current_lang}", []))
                french = list(form.get(f"{prefix}_fr", []))
                n = max(len(current), len(french))
                french += [""] * (n - len(french))
                for index in range(n):
                    if not str(french[index]).strip() and index < len(current):
                        french[index] = current[index]
                form[f"{prefix}_fr"] = french
    taken = set(db.scalars(select(Question.key)).all()) if existing is None else set()
    values, options, errors, data = qstore.parse_question_form(
        form, qtype, existing, taken,
        shape_editable=qstore.shape_editable(db, existing) if existing else None)
    placement = _first(form, "placement", A8.placement_value(existing))
    values["placement"] = placement
    try:
        category_id, group_id = A8.parse_placement(placement)
    except H.HierarchyError:
        category_id = group_id = None
        errors["placement"] = "invalid"
    return values, options, errors, data, category_id, group_id


def _link_state(form: dict, values: dict) -> None:
    """Carry the pending link changes of the form (picked questions, Unlinks) through re-renders."""
    values["indicator_id"] = list(dict.fromkeys(_ids(form.get("indicator_id"))))
    values["unlinked"] = list(dict.fromkeys(_ids(form.get("unlinked"))))
    # Picked questions confirmed with "Unlink and link to this question" (they leave their current links).
    values["relink"] = [qid for qid in dict.fromkeys(_ids(form.get("relink"))) if qid in values["indicator_id"]]


def _link_flow(request: Request, db: Session, stage: Stage, qtype: str, values: dict, options: list,
               form: dict, question: Question | None):
    """No-save actions of the "Linked questions" section: open / search / apply / cancel the "Link similar
    question" dialog and Unlink a row. Returns a response, or None for a normal save."""
    action = _first(form, "action")
    unlink_id = _positive_int(_first(form, "unlink"))
    confirm_id = _positive_int(_first(form, "link_confirm"))   # "Unlink and link to this question" without JS
    if confirm_id is not None and action not in LINK_ACTIONS:
        action = "link_search"
    if action not in LINK_ACTIONS and unlink_id is None:
        return None
    if qtype in OPTION_TYPES:
        options = options + qstore.blank_option_rows(max(0, 3 - len(options)))
    if unlink_id is not None and action not in LINK_ACTIONS:
        if unlink_id in values["indicator_id"]:
            values["indicator_id"].remove(unlink_id)
            if unlink_id in values["relink"]:
                values["relink"].remove(unlink_id)
        elif unlink_id not in values["unlinked"]:
            values["unlinked"].append(unlink_id)
        return _question_form(request, db, stage, qtype, values, options, {}, question)
    picks = _ids(form.get("link_pick"))
    relinks = list(dict.fromkeys(_ids(form.get("link_relink")) + ([confirm_id] if confirm_id else [])))
    search = "" if action == "link_clear" else _first(form, "link_search")[:200]
    if action == "link_cancel":
        return _question_form(request, db, stage, qtype, values, options, {}, question)
    if action == "link_apply":
        if qtype not in CHART_TYPES or qtype == "matrix":
            raise HTTPException(422, "invalid")
        picker = _picker_for(request, db, stage, qtype, values, options, question, picks, "", relinks)
        problem = ("nothing" if not picker["tree"].selected else "incompatible" if picker["bad"]
                   else "confirm" if picker["confirm"] else None)
        if problem:
            return _question_form(request, db, stage, qtype, values, options, {}, question, 422,
                                  link_open=True, link_picks=picks, link_search=search,
                                  link_error=problem, link_relinks=relinks)
        for qid in picks:
            if qid in picker["tree"].selected and qid not in values["indicator_id"]:
                values["indicator_id"].append(qid)
            if qid in picker["relinked"] and qid not in values["relink"]:
                values["relink"].append(qid)
            if qid in values["unlinked"]:
                values["unlinked"].remove(qid)
        return _question_form(request, db, stage, qtype, values, options, {}, question)
    return _question_form(request, db, stage, qtype, values, options, {}, question,
                          link_open=True, link_picks=picks, link_search=search, link_relinks=relinks)


def _link_errors(db: Session, question: Question, data: dict, targets: list[int],
                 unlinked: list[int]) -> dict[str, str]:
    """The form's new answer settings must stay compatible with every question it stays/gets linked to."""
    from . import links
    others: dict[int, Question] = {}
    for row in links.members(db, question):
        if row.id != question.id and row.id not in unlinked:
            others[row.id] = row
    stages = {row.stage_id for row in others.values()}
    for target_id in targets:
        target = db.get(Question, target_id)
        if target is None:
            return {"indicator_id": "invalid"}
        if target.id in others:
            continue
        if target.stage_id == question.stage_id or target.stage_id in stages:
            return {"indicator_id": "same_questionnaire"}
        stages.add(target.stage_id)
        others[target.id] = target          # joins alone (links.move_to_group)
    current = {"min": question.min, "max": question.max, "options": question.options,
               "unit_key": question.unit_key}
    for other in others.values():
        reason = C.proposed_incompatibility(question.type, {**current, **data}, other)
        if reason:
            field = ("max" if reason == "other_scale" else "options" if reason == "other_options"
                     else "unit_key" if reason == "other_unit" else "indicator_id")
            return {field: reason, "indicator_id": reason}
    return {}


def _allowed_link_targets(request: Request, db: Session, stage: Stage, qtype: str, values: dict,
                          options: list, question: Question | None) -> set[int]:
    """Questions this user may link to: exactly the selectable ones of the "Link similar question" tree
    (visible projects, not archived, chartable, not this questionnaire)."""
    picker = _picker_for(request, db, stage, qtype, values, options, question, [], "")
    return {qid for qid, node in picker["tree"].questions.items()} | (
        {row["id"] for row in _linked_rows(request, db, question, [], [], request_lang(request))[0]}
        if question is not None else set())


def _check_link_post(request: Request, db: Session, stage: Stage, qtype: str, values: dict, options: list,
                     question: Question | None) -> None:
    """Refuse forged link changes: picked targets must be in the user's link tree, Unlinks must be current
    members of the question's link group."""
    from . import links
    targets, unlinked = values.get("indicator_id") or [], values.get("unlinked") or []
    if targets and (qtype not in CHART_TYPES or qtype == "matrix" or not set(targets) <= _allowed_link_targets(
            request, db, stage, qtype, values, options, question)):
        raise HTTPException(422, "invalid link target")
    if unlinked:
        group = {row.id for row in links.members(db, question)} if question is not None else set()
        if not set(unlinked) <= group - {question.id if question is not None else None}:
            raise HTTPException(422, "invalid unlink")
    if targets:
        # A picked question linked to other questions leaves them only when that was confirmed in the dialog.
        pending = _pending_group_ids(db, question, values) | ({question.id} if question is not None else set())
        confirmed = set(values.get("relink") or [])
        for target_id in targets:
            target = db.get(Question, target_id)
            if target is None or target_id in confirmed or target_id in pending - set(targets):
                continue
            if any(row.id not in pending for row in links.members(db, target) if row.id != target_id):
                raise HTTPException(422, "link target is linked to other questions: not confirmed")


def _apply_links(db: Session, question: Question, targets: list[int], unlinked: list[int]) -> str | None:
    """Unlinks first (a row's question leaves the group; in a group of two this question leaves), then each
    picked question leaves its own group and joins this one (links.move_to_group — groups are never merged).
    Returns an error code or None."""
    from . import links
    for other_id in unlinked:
        group = links.members(db, question)
        other = next((row for row in group if row.id == other_id), None)
        if other is None:
            continue
        links.unlink(db, question if len(group) <= 2 else other)
    rows = [db.get(Question, qid) for qid in targets]
    rows = [row for row in rows if row is not None]
    if rows:
        try:
            links.move_to_group(db, question, rows)
        except links.LinkError as exc:
            return exc.code
    return None


# Served through routes_admin9.guarded_question_* (lifecycle guard first); not a route itself.
def question_create(request: Request, sid: int, _user=Depends(_admin),
                    form: dict = Depends(_form), db: Session = Depends(_db)):
    stage = _stage(db, sid)
    _ensure_editable(stage.campaign)
    qtype = qstore.valid_type(_first(form, "type"))
    if qtype is None or C.can_add_type(db, stage.id, qtype):
        return _render(request, "q9/qtypes.html", {"stage": stage,
            "stage_name": _text(stage.name, request_lang(request)),
            "types": _type_rows(db, stage), "error": "invalid"}, 422)
    if qtype in OPTION_TYPES and _first(form, "multiple_shown") == "1":
        qtype = "checks" if _first(form, "allow_multiple") == "1" else "choice"
    values, options, errors, data, category_id, group_id = _parse_question(db, request, stage, qtype, form)
    _link_state(form, values)
    if qtype == "matrix" and _first(form, "action") in ("add_matrix_row", "add_matrix_column"):
        key = "matrix_rows" if _first(form, "action") == "add_matrix_row" else "matrix_columns"
        # Keep every posted row of both lists, filled or still empty, and add one to the chosen list
        # (owner 2026-12-07: the empty template rows vanished on Add row / Add time point).
        for name, field in (("matrix_rows", "matrix_row_pos"), ("matrix_columns", "matrix_col_pos")):
            current = values.setdefault(name, [])
            wanted = len(form.get(field, [])) + (1 if name == key else 0)
            current.extend(qstore.blank_matrix_rows(max(wanted - len(current), 1 if name == key else 0),
                                                    columns=name == "matrix_columns"))
        return _question_form(request, db, stage, qtype, values, options, {}, status=200)
    if _first(form, "action") == "add_option" and qtype in OPTION_TYPES:
        wanted = len(form.get("opt_pos", [])) + 1
        options += qstore.blank_option_rows(max(1, wanted - len(options)))
        return _question_form(request, db, stage, qtype, values, options, {}, status=200)
    _check_link_post(request, db, stage, qtype, values, options, None)
    flow = _link_flow(request, db, stage, qtype, values, options, form, None)
    if flow is not None:
        return flow
    targets = values["indicator_id"]
    if errors:
        if qtype in OPTION_TYPES:
            options += qstore.blank_option_rows(max(0, 3 - len(options)))
        return _question_form(request, db, stage, qtype, values, options,
                              errors, status=422)
    question = C.create_question(db, stage, qtype, data)
    try:
        H.move_question(db, question, category_id=category_id, group_id=group_id)
        problem = _apply_links(db, question, targets, []) if targets and qtype in CHART_TYPES and qtype != "matrix" else None
        if problem:
            db.rollback()
            errors["indicator_id"] = problem
            return _question_form(request, db, stage, qtype, values, options, errors, status=422)
        db.commit()
    except H.HierarchyError:
        db.rollback()
        errors["placement"] = "invalid"
        return _question_form(request, db, stage, qtype, values, options,
                              errors, status=422)
    if _first(form, "action") == "save_add":
        return _saved(request, _redirect(f"/admin/stages/{stage.id}/questions/new"))
    target = (f"/admin/stages/{stage.id}/setup/2" if stage.setup_state == "draft" and
              (stage.wizard_step or 0) == 2 else f"/admin/stages/{stage.id}#questions")
    return _saved(request, _redirect(target))


# Served through routes_admin9.guarded_question_* (lifecycle guard first); not a route itself.
def question_edit(request: Request, qid: int, _user=Depends(_admin),
                  db: Session = Depends(_db)):
    question = _question(db, qid)
    _ensure_stage_editable(question.stage)
    options = qstore.option_rows(question.options) if question.type in OPTION_TYPES else []
    if question.type in OPTION_TYPES:
        # Blank rows only up to three rows in total; "Add option" adds more (admin-21).
        options += qstore.blank_option_rows(max(0, 3 - len(options)))
    values = qstore.question_values(question)
    values["placement"] = A8.placement_value(question)
    query = request.query_params
    return _question_form(request, db, question.stage, question.type,
                          values, options, {}, question,
                          link_open=query.get("link") == "1" and question.type in CHART_TYPES and question.type != "matrix",
                          link_picks=_ids(query.getlist("link_pick")),
                          link_relinks=_ids(query.getlist("link_relink")),
                          link_search=query.get("link_search", "")[:200])


# Served through routes_admin9.guarded_question_* (lifecycle guard first); not a route itself.
def question_update(request: Request, qid: int, _user=Depends(_admin),
                    form: dict = Depends(_form), db: Session = Depends(_db)):
    question = _question(db, qid)
    _ensure_editable(question.stage.campaign)
    original_type = question.type
    requested_type = original_type
    if original_type in OPTION_TYPES and _first(form, "multiple_shown") == "1":
        requested_type = (original_type if not core9.can_toggle_multiple(question) else
                          ("checks" if _first(form, "allow_multiple") == "1" else "choice"))
    values, options, errors, data, category_id, group_id = _parse_question(
        db, request, question.stage, original_type, form, question)
    values["multiple"] = requested_type == "checks"
    if original_type == "matrix" and _first(form, "action") in ("add_matrix_row", "add_matrix_column"):
        key = "matrix_rows" if _first(form, "action") == "add_matrix_row" else "matrix_columns"
        # Keep every posted row of both lists, filled or still empty, and add one to the chosen list
        # (owner 2026-12-07: the empty template rows vanished on Add row / Add time point).
        for name, field in (("matrix_rows", "matrix_row_pos"), ("matrix_columns", "matrix_col_pos")):
            current = values.setdefault(name, [])
            wanted = len(form.get(field, [])) + (1 if name == key else 0)
            current.extend(qstore.blank_matrix_rows(max(wanted - len(current), 1 if name == key else 0),
                                                    columns=name == "matrix_columns"))
        return _question_form(request, db, question.stage, original_type,
                              values, options, {}, question, 200)
    if _first(form, "action") == "add_option" and original_type in OPTION_TYPES:
        wanted = len(form.get("opt_pos", [])) + 1
        options += qstore.blank_option_rows(max(1, wanted - len(options)))
        return _question_form(request, db, question.stage, original_type,
                              values, options, {}, question, 200)
    _link_state(form, values)
    _check_link_post(request, db, question.stage, original_type, values, options, question)
    flow = _link_flow(request, db, question.stage, original_type, values, options, form, question)
    if flow is not None:
        return flow
    targets, unlinked = values["indicator_id"], values["unlinked"]
    if not errors and question.type in CHART_TYPES and question.type != "matrix":
        errors.update(_link_errors(db, question, data, targets, unlinked))
    if errors:
        if question.type in OPTION_TYPES:
            options += qstore.blank_option_rows(max(0, 3 - len(options)))
        return _question_form(request, db, question.stage, question.type,
                              values, options, errors, question, 422)
    if requested_type != original_type:
        try:
            core9.toggle_multiple(question)
        except ValueError:
            errors["multiple"] = "invalid"
            return _question_form(request, db, question.stage, original_type,
                                  values, options, errors, question, 422)
    qstore.apply(question, data)
    try:
        # parse_placement gives (None, group) for a group: compare the placement itself, so saving an unchanged
        # question never re-files it at the end of its group.
        if A8.placement_value(question) != (f"group:{group_id}" if group_id is not None else
                                            f"category:{category_id}" if category_id is not None
                                            else "questionnaire"):
            H.move_question(db, question, category_id=category_id, group_id=group_id)
        problem = _apply_links(db, question, targets, unlinked) if question.type in CHART_TYPES and question.type != "matrix" else None
        if problem:
            db.rollback()
            errors["indicator_id"] = problem
            return _question_form(request, db, question.stage, question.type,
                                  values, options, errors, question, 422)
        db.commit()
    except H.HierarchyError:
        db.rollback()
        errors["placement"] = "invalid"
        return _question_form(request, db, question.stage, question.type,
                              values, options, errors, question, 422)
    if _first(form, "action") == "save_add":
        return _saved(request, _redirect(f"/admin/stages/{question.stage_id}/questions/new"))
    return _saved(request, _redirect(f"/admin/stages/{question.stage_id}#questions"))


# --------------------------------------------------------------------------- cross-questionnaire library

@router.get("/admin/projects/{cid}/questionnaire-structure")
@router.get("/admin/projects/{cid}/questionnaires/structure")
def structure_library(request: Request, cid: int, _user=Depends(_admin),
                      db: Session = Depends(_db)):
    project = _campaign(db, cid)
    lang = request_lang(request)
    rows, totals = A8.library_rows(db, project.id, lang)
    show = request.query_params.get("show", "all")
    if show in ("categories", "groups"):
        wanted = "category" if show == "categories" else "group"
        rows = [row for row in rows if row["kind"] == wanted]
    elif show != "all":
        show = "all"
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for row in rows:
        if row["kind"] == "category":
            current = {"category": row, "groups": []}
            sections.append(current)
        elif current is not None:
            current["groups"].append(row)
    return _render(request, "q9/library.html", {"project": project,
        "project_name": _text(project.name, lang), "rows": rows,
        "sections": sections, "totals": totals, "show": show,
        # A short library opens fully (admin-23); a long one starts collapsed.
        "expand_tree": (request.query_params.get("tree") == "expanded" or
                        request.query_params.get("tree") != "collapsed" and
                        totals.get("groups", 0) <= LIBRARY_OPEN_GROUPS)})


@router.get("/admin/projects/{cid}/questionnaire-structure/{kind}/{item_id}")
def structure_item_get(request: Request, cid: int, kind: str, item_id: int,
                       _user=Depends(_admin), db: Session = Depends(_db)):
    project = _campaign(db, cid)
    model = QuestionCategory if kind == "category" else QuestionGroup if kind == "group" else None
    item = db.get(model, item_id) if model else None
    owner_id = (item.project_id if kind == "category" and item is not None else
                item.category.project_id if kind == "group" and item is not None else None)
    if item is None or owner_id != cid:
        raise HTTPException(404, "Not found")
    return _render(request, "q9/library_form.html", {"project": project,
        "project_name": _text(project.name, request_lang(request)), "item": item,
        "kind": kind, "categories": H.library_tree(db, cid), "error": None})


@router.post("/admin/projects/{cid}/questionnaire-structure/{kind}/{item_id}")
def structure_item_post(request: Request, cid: int, kind: str, item_id: int,
                        _user=Depends(_admin), form: dict = Depends(_form),
                        db: Session = Depends(_db)):
    project = _campaign(db, cid)
    _ensure_editable(project)
    model = QuestionCategory if kind == "category" else QuestionGroup if kind == "group" else None
    item = db.get(model, item_id) if model else None
    owner_id = (item.project_id if kind == "category" and item is not None else
                item.category.project_id if kind == "group" and item is not None else None)
    if item is None or owner_id != cid:
        raise HTTPException(404, "Not found")
    labels = {code: _first(form, f"label_{code}") for code in ("fr", "lt", "en")}
    descriptions = {code: _first(form, f"description_{code}") for code in ("fr", "lt", "en")}
    try:
        if kind == "category":
            H.update_category(db, item, labels=labels, code=_first(form, "code") or None,
                              direction=_first(form, "direction", "better"),
                              description=descriptions)
        else:
            H.update_group(db, item, labels=labels, code=_first(form, "code") or None,
                           direction=_first(form, "direction", "better"),
                           category_id=_positive_int(_first(form, "category_id")),
                           description=descriptions)
        db.commit()
    except H.HierarchyError as exc:
        db.rollback()
        return _render(request, "q9/library_form.html", {"project": project,
            "project_name": _text(project.name, request_lang(request)), "item": item,
            "kind": kind, "categories": H.library_tree(db, cid), "error": exc.code}, 422)
    return _saved(request, _redirect(f"/admin/projects/{cid}/questionnaire-structure"))
