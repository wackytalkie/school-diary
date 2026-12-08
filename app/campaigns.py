"""Campaigns and stages (R5.1, R5.2, R5.6): dates, states, status transitions, editing rules, respondents,
readers, question copy and "Même indicateur" links.

Dates: round 7 stores an explicit inclusive start and end on every stage; stages may overlap.

Stage state at local date ``today``: ``upcoming`` (today < start), ``current``, ``done`` (today > end).
Campaign status: ``draft`` (until Planifier) → ``scheduled`` → ``running`` (start reached) → ``finished`` (last
stage ended). :func:`refresh_statuses` applies the transitions (called by the scheduler every minute and by
:func:`schedule_campaign`).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import periods as P
from . import qstore
from .db import (Campaign, Entry, Question, Stage,
                 StageRespondent, utcnow)
from .questions import CHART_TYPES, LANGS
from .roles import eligible_respondents, norm

DRAFT, SCHEDULED, RUNNING, FINISHED, CANCELLED = "draft", "scheduled", "running", "finished", "cancelled"
STATUSES = (DRAFT, SCHEDULED, RUNNING, FINISHED, CANCELLED)
CANCELLABLE = (SCHEDULED, RUNNING)          # R6.5: "Annuler la campagne" on a scheduled or running campaign
UPCOMING, CURRENT, DONE = "upcoming", "current", "done"
NAME_MAX = 120
TEXT_MAX = 5000
LEGACY_STAGE_KEY = "legacy_stage_id"


# --------------------------------------------------------------------------- labels

def tr(labels: dict | None, lang: str) -> str:
    """Return the requested label, then the first available translation.

    Round 9 creates content in the current UI language, so French is no
    longer guaranteed to exist on a new draft.  Keeping French first in the
    fallback order preserves the historical behaviour for existing rows.
    """
    labels = labels or {}
    return ((labels.get(lang) or "").strip() or
            next(((labels.get(code) or "").strip() for code in ("fr", "lt", "en")
                  if (labels.get(code) or "").strip()), ""))


def labels_in(form: dict, prefix: str) -> dict[str, str]:
    """Form fields ``<prefix>_fr/_lt/_en`` -> labels dict (stripped)."""
    def first(name):
        v = (form.get(name) or [""])[0]
        return v.strip() if isinstance(v, str) else ""
    return {lang: first(f"{prefix}_{lang}") for lang in LANGS}


def check_labels(labels: dict, prefix: str, errors: dict, required: bool, max_len: int) -> None:
    if required and not labels.get("fr"):
        errors[f"{prefix}_fr"] = "error.required"
    elif not labels.get("fr") and (labels.get("lt") or labels.get("en")):
        errors[f"{prefix}_fr"] = "error.required"
    for lang in LANGS:
        if len(labels.get(lang) or "") > max_len:
            errors[f"{prefix}_{lang}"] = "error.too_long"


# --------------------------------------------------------------------------- schedule / dates

@dataclass
class StageDates:
    stage: Stage
    start: date
    end: date | None       # None = open-ended

    def state(self, today: date) -> str:
        return stage_state(self.start, self.end, today)


def stage_state(start: date, end: date | None, today: date) -> str:
    if today < start:
        return UPCOMING
    if end is not None and today > end:
        return DONE
    return CURRENT


def ordered_stages(campaign: Campaign) -> list[Stage]:
    # NULL exists only transiently in direct test/legacy construction; the migration materialises it at startup.
    return sorted(campaign.stages, key=lambda s: (s.start_date or campaign.start_date or date.max,
                                                   s.position, s.id))


def schedule(campaign: Campaign) -> list[StageDates]:
    """Stages by explicit start then position. NULL starts get the pre-R7 fallback for transient rows."""
    out, cursor = [], campaign.start_date
    for st in sorted(campaign.stages, key=lambda s: (s.position, s.id)):
        start = st.start_date or cursor
        # A dateless Project can contain a draft Questionnaire.  It has no
        # calendar position until either the Project or Questionnaire is
        # dated, so calendar consumers simply omit it.
        if start is None:
            continue
        out.append(StageDates(st, start, st.end_date))
        cursor = (st.end_date or start) + timedelta(days=1)
    return sorted(out, key=lambda sd: (sd.start, sd.stage.position, sd.stage.id))


def name_sort_key(name: str) -> str:
    """Project lists sort by name ignoring case, punctuation and dashes ("Demo — term" < "Demo well-being")."""
    return "".join(ch for ch in (name or "").casefold() if ch.isalnum())


def live_stage_ids(db, stages) -> set[int]:
    """Launched, non-archived questionnaires.

    Stored answers deliberately do not make a draft live.  History, reader and
    export queries read those entries directly; this helper is only for live
    schedules, completion expectations and timelines.
    """
    return {st.id for st in stages if getattr(st, "archived_at", None) is None and
            getattr(st, "setup_state", "ready") == "ready"}


def live_schedule(db, campaign: Campaign) -> list[StageDates]:
    """:func:`schedule` without draft questionnaires (see :func:`live_stage_ids`)."""
    live = live_stage_ids(db, campaign.stages)
    return [sd for sd in schedule(campaign) if sd.stage.id in live]


def collecting_schedule(campaign: Campaign) -> list[StageDates]:
    """Dated questionnaires eligible for collection and scheduler mail."""
    return [sd for sd in schedule(campaign) if sd.stage.archived_at is None and
            getattr(sd.stage, "setup_state", "ready") == "ready"]


def stage_dates(stage: Stage) -> StageDates:
    return next(sd for sd in schedule(stage.campaign) if sd.stage.id == stage.id)


def campaign_end(campaign: Campaign) -> date | None:
    # A questionnaire added after launch stays a draft and cannot extend the
    # project, postpone final mail, or keep completion expectations open.
    sch = collecting_schedule(campaign)
    if not sch or any(sd.end is None for sd in sch):
        return None
    return max(sd.end for sd in sch)


def current_stage(campaign: Campaign, today: date) -> StageDates | None:
    """First running stage in display order (compatibility helper); use :func:`current_stages` for all."""
    if campaign.status in (DRAFT,):
        return None
    return next((sd for sd in collecting_schedule(campaign)
                 if sd.state(today) == CURRENT), None)


def current_stages(campaign: Campaign, today: date) -> list[StageDates]:
    """All simultaneously running stages, in start/position order."""
    if campaign.status == DRAFT:
        return []
    return [sd for sd in collecting_schedule(campaign) if sd.state(today) == CURRENT]


def stage_periods(sd: StageDates, today: date | None = None) -> list[P.Period]:
    """All periods of a stage; open-ended stages are generated up to ``today``."""
    if sd.stage.periodicity == P.WEEKLY:
        from . import weekly
        return [P.Period(weekly.week_key(monday), max(monday, sd.start),
                         min(monday + timedelta(days=6), sd.end) if sd.end is not None
                         else monday + timedelta(days=6))
                # Preserve the historical contract: ``today`` only bounds an
                # open-ended questionnaire; a dated questionnaire returns its
                # complete schedule (fill grids and charts include future weeks).
                for monday in weekly.expected_weeks(sd.stage, None if sd.end is not None else today)]
    return P.stage_periods(sd.start, sd.end, sd.stage.periodicity, sd.stage.school_days_only, until=today)


def period_at(sd: StageDates, day: date) -> P.Period | None:
    return P.period_at(sd.start, sd.end, sd.stage.periodicity, sd.stage.school_days_only, day)


def stage_title(stage: Stage, lang: str, numbered: bool | None = None) -> str:
    """"2. Suivi hebdomadaire" (the number is added automatically — mockup 27); single-stage campaigns are not
    numbered unless ``numbered`` is True."""
    name = tr(stage.name, lang)
    if numbered is None:
        numbered = len(stage.campaign.stages) > 1
    return f"{stage.position}. {name}" if numbered else name


def campaign_name(c: Campaign, lang: str) -> str:
    return tr(c.name, lang)


# --------------------------------------------------------------------------- status transitions

def refresh_statuses(db: Session, today: date) -> list[tuple[Campaign, str, str]]:
    """scheduled → running when the start is reached; running/scheduled → finished after the last stage end.
    Returns [(campaign, old, new)]. Caller commits."""
    changed = []
    for c in db.scalars(select(Campaign).where(Campaign.status.in_((SCHEDULED, RUNNING)))).all():
        old = c.status
        end = campaign_end(c)
        sch = collecting_schedule(c)
        new = old
        if sch and end is not None and today > end:
            new = FINISHED
        elif sch and today >= min(sd.start for sd in sch):
            new = RUNNING
        if new != old:
            c.status = new
            changed.append((c, old, new))
    db.flush()
    return changed


# --------------------------------------------------------------------------- campaign CRUD

def parse_date(raw: str | None) -> date | None:
    try:
        return date.fromisoformat((raw or "").strip())
    except ValueError:
        return None


def validate_campaign_form(form: dict, campaign: Campaign | None, today: date, db: Session | None = None
                           ) -> tuple[dict, dict, dict]:
    """Nouvelle campagne / Modifier la campagne (screen 79; round 6 screens 128–131): name FR/LT/EN, start date,
    ``public_holidays`` (lt | fr, default lt), ``holiday_series`` (series id or "" = none; default for a new campaign
    = the first series, assumption 78). Returns (values for re-render, errors, data). The start date can only
    change while the campaign has not started (draft / scheduled) and must keep the first stage's end ≥ start.
    ``db`` is needed to validate the series id (omitted → series field ignored)."""
    errors: dict[str, str] = {}
    names = labels_in(form, "name")
    check_labels(names, "name", errors, required=True, max_len=NAME_MAX)
    raw = ((form.get("start_date") or [""])[0] or "").strip() if isinstance((form.get("start_date") or [""])[0], str) else ""
    values = {**{f"name_{k}": v for k, v in names.items()}, "start_date": raw}
    start = parse_date(raw)
    started = campaign is not None and campaign.status in (RUNNING, FINISHED)
    if started:
        start = campaign.start_date
        values["start_date"] = start.isoformat() if start else ""
    elif start is None:
        errors["start_date"] = "error.required" if not raw else "error.invalid"
    elif campaign is None or start != campaign.start_date:
        if start < today:
            errors["start_date"] = "error.past"
        elif campaign is not None:
            stages = ordered_stages(campaign)
            if stages and stages[0].end_date is not None and stages[0].end_date < start:
                errors["start_date"] = "error.after_first_end"
    if campaign is not None and campaign.status == CANCELLED:
        errors["form"] = "error.cancelled"
    data: dict[str, Any] = {"name": names, "start_date": start}
    raw_pub = str((form.get("public_holidays") or [""])[0] or "").strip()
    pub = raw_pub or (campaign.public_holidays if campaign is not None else "lt")
    if pub not in ("lt", "fr"):
        errors["public_holidays"] = "error.invalid"
    values["public_holidays"] = pub
    data["public_holidays"] = pub
    if db is not None:
        from . import holidays as H
        from .db import HolidaySeries
        if "holiday_series" in form:
            raw_ser = str((form.get("holiday_series") or [""])[0] or "").strip()
            if raw_ser == "":
                ser = None
            elif raw_ser.isdigit() and len(raw_ser) < 19 and db.get(HolidaySeries, int(raw_ser)) is not None:
                ser = int(raw_ser)
            else:
                ser, errors["holiday_series"] = None, "error.invalid"
        elif campaign is not None:
            ser = campaign.holiday_series_id
        else:
            first = H.default_series(db)
            ser = first.id if first is not None else None
        values["holiday_series"] = "" if ser is None else str(ser)
        data["holiday_series_id"] = ser
    return values, errors, data


def create_campaign(db: Session, data: dict) -> Campaign:
    """New campaign = Brouillon (assumption 33). Caller commits."""
    c = Campaign(name=dict(data["name"]), start_date=data["start_date"], status=DRAFT, final_thanks={},
                 created_at=utcnow(), public_holidays=data.get("public_holidays", "lt"),
                 holiday_series_id=data.get("holiday_series_id"))
    db.add(c)
    db.flush()
    return c


def update_campaign(db: Session, c: Campaign, data: dict) -> None:
    if c.status == CANCELLED:
        raise ValueError("cancelled campaigns are read-only")
    c.name = dict(data["name"])
    if c.status in (DRAFT, SCHEDULED):
        c.start_date = data["start_date"]
    # assumption 68: changing the holiday choices recalculates reminders / fill, never entries
    if "public_holidays" in data:
        c.public_holidays = data["public_holidays"]
    if "holiday_series_id" in data:
        c.holiday_series_id = data["holiday_series_id"]
    db.flush()


def editable(c: Campaign) -> bool:
    """Cancelled campaigns are read-only (assumption 49); finished ones keep only their texts/readers."""
    return c.status != CANCELLED


def cancelled_on(c: Campaign, tz) -> date | None:
    """Local day of the cancellation (None when not cancelled)."""
    if c.status != CANCELLED or c.cancelled_at is None:
        return None
    from .views import to_local
    return to_local(c.cancelled_at, tz).date()


def cancel_campaign(db: Session, c: Campaign, form: dict, ack: bool, now) -> dict:
    """R6.5 "Annuler la campagne": only scheduled / running; requires the "J'ai compris" checkbox (``ack``,
    assumption 48); optional message ``message_fr/lt/en``. Status → cancelled (irreversible): filling and every
    scheduled mail stop, one cancellation mail per respondent is sent by the scheduler, entries are kept.
    Returns errors ({} on success). Caller commits."""
    errors: dict[str, str] = {}
    if c.status not in CANCELLABLE:
        errors["form"] = "error.not_cancellable"
    if not ack:
        errors["ack"] = "error.ack_required"
    msg = labels_in(form, "message")
    for lang in LANGS:
        if len(msg[lang]) > TEXT_MAX:
            errors[f"message_{lang}"] = "error.too_long"
    if not msg["fr"] and (msg["lt"] or msg["en"]):
        errors["message_fr"] = "error.required"
    if errors:
        return errors
    c.status = CANCELLED
    c.cancelled_at = now.replace(tzinfo=None) if getattr(now, "tzinfo", None) else now
    c.cancel_message = msg if msg["fr"] else None
    db.flush()
    return {}


def set_final_thanks(db: Session, c: Campaign, form: dict) -> dict:
    """Remerciements finaux (FR required). Returns errors; caller commits when empty."""
    errors: dict[str, str] = {}
    labels = labels_in(form, "final")
    check_labels(labels, "final", errors, required=True, max_len=TEXT_MAX)
    if not errors:
        c.final_thanks = labels
        db.flush()
    return errors


def schedule_problems(db: Session, c: Campaign, today: date) -> list[dict]:
    """Why "Planifier" is not possible yet: [{code, stage_id|None}] (empty = OK). Codes: no_stages, past_start,
    no_end, end_before_start, no_respondents, no_questions, no_final_thanks."""
    probs: list[dict] = []
    if c.status != DRAFT:
        return [{"code": "not_draft", "stage_id": None}]
    # Project launch validates only questionnaires which have explicitly been
    # launched. Other questionnaires remain drafts and are not project blockers.
    sch = collecting_schedule(c)
    if c.start_date is None:
        probs.append({"code": "dates_required", "stage_id": None})
    if not sch:
        probs.append({"code": "no_stages", "stage_id": None})
    if c.start_date is not None and c.start_date < today:
        probs.append({"code": "past_start", "stage_id": None})
    for sd in sch:
        st = sd.stage
        if sd.end is None:
            probs.append({"code": "no_end", "stage_id": st.id})
        if c.start_date is not None and sd.start < c.start_date:
            probs.append({"code": "start_before_campaign", "stage_id": st.id})
        if sd.end is not None and sd.end < sd.start:
            probs.append({"code": "end_before_start", "stage_id": st.id})
        if not st.respondents:
            probs.append({"code": "no_respondents", "stage_id": st.id})
        if st.periodicity == P.CUSTOM:
            from .schedules import schedule_rows
            for row in schedule_rows(db, st):
                if row["disabled"]:
                    probs.append({"code": "no_subjects", "stage_id": st.id, "email": row["email"]})
                elif not row["enabled"]:
                    probs.append({"code": "no_schedule", "stage_id": st.id, "email": row["email"],
                                  "subject_id": row["subject_id"]})
        visible = list(db.scalars(select(Question).where(Question.stage_id == st.id,
                                                         Question.hidden.is_(False))).all())
        if not visible:
            probs.append({"code": "no_questions", "stage_id": st.id})
        else:   # R6.2: every role answering the stage needs at least one visible question of its own
            from . import access
            from .roles import TEACHER, roles_map
            rmap = roles_map(db)
            modern = access.project_has_members(db, st.campaign_id)
            respondent_roles = {
                (access.role_for(db, st.campaign_id, r.email) if modern else rmap.get(r.email, TEACHER))
                for r in st.respondents
            }
            for role in sorted(x for x in respondent_roles if x):
                if not any(role in question_roles(q) for q in visible):
                    probs.append({"code": "no_questions_role", "stage_id": st.id, "role": role})
    if not (c.final_thanks or {}).get("fr"):
        probs.append({"code": "no_final_thanks", "stage_id": None})
    return probs


def schedule_campaign(db: Session, c: Campaign, today: date) -> list[dict]:
    """Planifier: draft → scheduled (→ running immediately when the start is today). Returns problems (nothing
    changed when non-empty). Caller commits."""
    probs = schedule_problems(db, c, today)
    if probs:
        return probs
    c.status = SCHEDULED
    db.flush()
    refresh_statuses(db, today)
    return []


# --------------------------------------------------------------------------- stages

PER_CHOICES = P.PERIODICITIES


def stage_has_entries(db: Session, stage: Stage) -> bool:
    """Whether the questionnaire has its first answer, using an existence query rather than loading entries."""
    return db.scalar(select(Entry.id).where(Entry.stage_id == stage.id).limit(1)) is not None


def frequency_locked(db: Session, sd: StageDates, today: date, *, has_entries: bool | None = None) -> bool:
    """Frequency-derived fields lock on the first answer; finished questionnaires remain locked as before."""
    st = sd.state(today) if sd.stage.campaign.status != DRAFT else UPCOMING
    if sd.stage.campaign.status in (FINISHED, CANCELLED) or sd.stage.campaign.archived_at is not None:
        return True
    answered = stage_has_entries(db, sd.stage) if has_entries is None else has_entries
    return st == DONE or (st != UPCOMING and answered)


def stage_editable_fields(db: Session, sd: StageDates, today: date,
                          *, has_entries: bool | None = None) -> dict[str, bool]:
    """What the stage editor may change; deletion/end-date rules are independent of answer-based locking."""
    st = sd.state(today) if sd.stage.campaign.status != DRAFT else UPCOMING
    schedule_locked = frequency_locked(db, sd, today, has_entries=has_entries)
    return {
        "start_date": not schedule_locked,
        "end_date": st != DONE,
        "periodicity": not schedule_locked,
        "school_days_only": not schedule_locked,
        "delete": not (stage_has_entries(db, sd.stage) if has_entries is None else has_entries),
        "move": False,
    }


def new_stage_values(c: Campaign, today: date) -> dict[str, Any]:
    """Defaults of the add form. Start remains a normal editable field and overlap is allowed. ``today`` is the
    app clock's local (Vilnius) day — never the server's wall clock."""
    sch = schedule(c)
    start = ((sch[-1].end + timedelta(days=1)) if sch and sch[-1].end
             else c.start_date or today)
    values: dict[str, Any] = {f"name_{l}": "" for l in LANGS}
    values.update({f"instruction_{l}": "" for l in LANGS})
    values.update({f"thanks_{l}": "" for l in LANGS})
    values.update({"start_date": start.isoformat(), "end_date": (start + timedelta(days=6)).isoformat(),
                   "periodicity": P.WEEKLY, "school_days_only": True, "reminders_on": True,
                   "late_days": "3", "max_reminders": "2", "respondents": [], "start": start})
    return values


def stage_values(sd: StageDates) -> dict[str, Any]:
    st = sd.stage
    values: dict[str, Any] = {}
    for prefix, labels in (("name", st.name), ("instruction", st.instruction), ("thanks", st.thanks)):
        for l in LANGS:
            values[f"{prefix}_{l}"] = (labels or {}).get(l, "") or ""
    values.update({"start_date": sd.start.isoformat(), "end_date": st.end_date.isoformat() if st.end_date else "",
                   "periodicity": st.periodicity,
                   "school_days_only": bool(st.school_days_only), "reminders_on": bool(st.reminders_on),
                   "late_days": str(st.late_days), "max_reminders": str(st.max_reminders),
                   "respondents": sorted(r.email for r in st.respondents), "start": sd.start})
    return values


def stage_form_vm(db: Session, campaign: Campaign, sd: StageDates | None, today: date, settings) -> dict[str, Any]:
    """Project-scoped editor controls shared by respondent pickers and schedules.

    New questionnaires always expose an editable explicit start date; existing
    ones follow ``stage_editable_fields``.  The respondent list contains only
    members of this project whose project role can answer questionnaires.
    """
    editable = (stage_editable_fields(db, sd, today) if sd is not None else {
        "start_date": True, "end_date": True, "periodicity": True,
        "school_days_only": True, "delete": False, "move": False,
    })
    respondents = eligible_respondents(db, settings, campaign.id)
    return {"editable": editable, "respondents": respondents,
            "respondent_emails": {norm(account.email) for account, _role in respondents}}


def validate_stage_form(db: Session, form: dict, campaign: Campaign, sd: StageDates | None, today: date,
                        settings) -> tuple[dict, dict, dict]:
    """Questionnaire editor values/errors/data. Frequency-derived fields lock on the first answer."""
    def first(name):
        v = (form.get(name) or [""])[0]
        return v.strip() if isinstance(v, str) else ""

    errors: dict[str, str] = {}
    data: dict[str, Any] = {}
    names = labels_in(form, "name")
    check_labels(names, "name", errors, required=True, max_len=NAME_MAX)
    instruction = labels_in(form, "instruction")
    check_labels(instruction, "instruction", errors, required=False, max_len=TEXT_MAX)
    thanks = labels_in(form, "thanks")
    check_labels(thanks, "thanks", errors, required=False, max_len=TEXT_MAX)
    data.update(name=names, instruction=instruction, thanks=thanks)

    if campaign.status == CANCELLED:
        errors["form"] = "error.cancelled"
    if sd is None:
        start = parse_date(first("start_date")) or new_stage_values(campaign, today)["start"]
        state = UPCOMING
        editable_per = True
    else:
        proposed_start = parse_date(first("start_date"))
        state = sd.state(today) if campaign.status != DRAFT else UPCOMING
        editable_per = not frequency_locked(db, sd, today)
        start = proposed_start if editable_per and proposed_start is not None else sd.start
    editable_dates = state != DONE

    raw_start = first("start_date") or start.isoformat()
    raw_end = first("end_date")
    per = first("periodicity") if editable_per else sd.stage.periodicity
    school = first("school_days_only").lower() in ("1", "on", "true", "yes") if editable_per \
        else bool(sd.stage.school_days_only)
    reminders = first("reminders_on").lower() in ("1", "on", "true", "yes")
    picked = sorted({norm(v) for v in form.get("respondents", []) if isinstance(v, str) and v.strip()})
    def positive_int(field: str, default: int) -> int:
        try:
            value = int(first(field) or default)
        except ValueError:
            value = 0
        if not 0 <= value <= 366:
            errors[field] = "error.out_of_range"
        return value
    late_days = positive_int("late_days", 3)
    max_reminders = positive_int("max_reminders", 2)
    values = {**{f"name_{l}": names[l] for l in LANGS}, **{f"instruction_{l}": instruction[l] for l in LANGS},
              **{f"thanks_{l}": thanks[l] for l in LANGS}, "start_date": raw_start, "end_date": raw_end,
              "periodicity": per, "late_days": str(late_days), "max_reminders": str(max_reminders),
              "school_days_only": school, "reminders_on": reminders, "respondents": picked, "start": start}

    if per not in PER_CHOICES:
        errors["periodicity"] = "error.invalid"
    parsed_start = parse_date(raw_start)
    if editable_per:
        if parsed_start is None:
            errors["start_date"] = "error.required" if not raw_start else "error.invalid"
        elif campaign.start_date is not None and parsed_start < campaign.start_date:
            errors["start_date"] = "error.start_before_campaign"
        else:
            start = parsed_start
            values["start"] = start
    else:
        start = sd.start
        values["start_date"] = start.isoformat()
    end = None
    if editable_dates:
        end = parse_date(raw_end)
        legacy_open = sd is not None and sd.end is None and campaign.is_legacy
        if legacy_open and raw_end == "":
            end = None
        elif end is None:
            errors["end_date"] = "error.required" if not raw_end else "error.invalid"
        elif end < start:
            errors["end_date"] = "error.end_before_start"
        elif state == CURRENT and end < today:
            errors["end_date"] = "error.end_past"
    else:
        end = sd.end
        values["end_date"] = end.isoformat() if end else ""
    data.update(start_date=start, end_date=end, periodicity=per, school_days_only=school,
                reminders_on=reminders, late_days=late_days, max_reminders=max_reminders)

    eligible = {norm(a.email) for a, _role in eligible_respondents(db, settings, campaign.id)}
    if any(e not in eligible for e in picked):
        errors["respondents"] = "error.invalid"
    elif not picked:
        errors["respondents"] = "error.no_respondents"
    data["respondents"] = picked
    return values, errors, data


def create_stage(db: Session, campaign: Campaign, data: dict) -> Stage:
    pos = (max((s.position for s in campaign.stages), default=0)) + 1
    # Created complete through the legacy form/API: live, not a wizard draft.
    st = Stage(position=pos, created_at=utcnow(), setup_state="ready", wizard_step=5)
    campaign.stages.append(st)
    db.flush()
    apply_stage(db, st, data)
    return st


def apply_stage(db: Session, st: Stage, data: dict) -> None:
    st.name = dict(data["name"])
    st.instruction = dict(data["instruction"])
    st.thanks = dict(data["thanks"])
    st.start_date = data["start_date"]
    st.end_date = data["end_date"]
    st.periodicity = data["periodicity"]
    st.school_days_only = bool(data["school_days_only"])
    st.reminders_on = bool(data["reminders_on"])
    st.late_days = data.get("late_days", 3)
    st.max_reminders = data.get("max_reminders", 2)
    set_respondents(db, st, data["respondents"])
    db.flush()


def _answering_emails(db: Session, stage: Stage) -> list[str]:
    from .answering import answering_emails
    return answering_emails(db, stage)


class SilentPlaceError(ValueError):
    """v9.16.1: someone would be ticked whose role the questionnaire asks nothing (``emails``)."""

    code = "silent_place"                                  # wizard: r9q.error.silent_place

    def __init__(self, emails):
        super().__init__("error.silent_place")
        self.emails = sorted(emails)


def set_respondents(db: Session, st: Stage, emails: list[str]) -> None:
    want = {norm(e) for e in emails if norm(e)}
    from . import access
    if access.project_has_members(db, st.campaign_id):
        valid = {m.email for m in access.memberships_for_project(db, st.campaign_id)
                 if m.role in access.RESPONDENT_ROLES}
        if not want <= valid:
            raise ValueError("error.invalid")
        # v9.16.1: a NEW place for a role the questionnaire asks nothing is refused (existing ones may stay
        # until they are unticked; a questionnaire without questions yet accepts everyone).
        from .answering import role_asked
        new = want - {r.email for r in st.respondents}
        silent = {email for email in new if not role_asked(db, st, access.role_for(db, st.campaign_id, email))}
        if silent:
            raise SilentPlaceError(silent)
    have = {r.email: r for r in st.respondents}
    for email, row in have.items():
        if email not in want:
            st.respondents.remove(row)
    for email in sorted(want - set(have)):
        st.respondents.append(StageRespondent(stage_id=st.id, email=email, added_at=utcnow()))
    db.flush()


def delete_stage(db: Session, st: Stage, today: date) -> str | None:
    """Delete a questionnaire with no entries, regardless of dates/project lifecycle.

    Cancelled or archived projects are read-only and archived questionnaires must be restored first.
    Returns an error key or None (deleted; positions renumbered). Caller commits."""
    c = st.campaign
    if c.status == CANCELLED or c.archived_at is not None:
        return "error.cancelled"
    if st.archived_at is not None:
        return "error.archived"
    if db.scalar(select(func.count(Entry.id)).where(Entry.stage_id == st.id)):
        return "error.stage_has_entries"
    for q in db.scalars(select(Question).where(Question.stage_id == st.id)).all():
        unlink_indicator(db, q)
        db.delete(q)
    # Load and delete the respondents before the stage: an unloaded delete-orphan collection would be loaded
    # during the flush itself ("Failed to add object to the flush context").
    st.respondents.clear()  # delete-orphan removes the rows once; the stage's cascade then finds nothing left
    db.flush()
    from .lifecycle10 import delete_stage_settings
    delete_stage_settings(db, [st.id])
    c.stages.remove(st)
    db.delete(st)
    db.flush()
    for i, s in enumerate(ordered_stages(c), start=1):
        s.position = i
    db.flush()
    return None


def stage_rows(db: Session, c: Campaign, today: date) -> list[dict]:
    """Rows of the campaign page "Étapes" table (screen 25)."""
    counts = dict(db.execute(select(Question.stage_id, func.count(Question.id))
                             .where(Question.hidden.is_(False)).group_by(Question.stage_id)).all())
    rows = []
    sch = schedule(c)
    for i, sd in enumerate(sch):
        state = sd.state(today) if c.status != DRAFT else UPCOMING
        if c.status == CANCELLED and state != DONE:
            state = CANCELLED                      # "Annulée" (assumption 49): nothing movable / editable
        overlaps = [other.stage.position for other in sch if other.stage.id != sd.stage.id and sd.end is not None
                    and other.end is not None and sd.start <= other.end and other.start <= sd.end]
        rows.append({
            "stage": sd.stage, "id": sd.stage.id, "pos": sd.stage.position, "start": sd.start, "end": sd.end,
            "days": (sd.end - sd.start).days + 1 if sd.end else None,
            "n_periods": len(stage_periods(sd)) if sd.end else None,
            "periodicity": sd.stage.periodicity, "school_days_only": bool(sd.stage.school_days_only),
            "reminders_on": bool(sd.stage.reminders_on),
            "n_respondents": len(_answering_emails(db, sd.stage)),           # v9.15.1: silent places do not count
            "n_questions": counts.get(sd.stage.id, 0), "state": state,
            "overlaps": overlaps,
            "overlap_position": overlaps[0] if overlaps else None,
        })
    return rows


# --------------------------------------------------------------------------- questions per stage

def stage_questions(db: Session, stage_id: int) -> list[dict]:
    return qstore.load_all(db, stage_id)


def has_date_question(db: Session, stage_id: int, exclude_id: int | None = None) -> bool:
    q = select(func.count(Question.id)).where(Question.stage_id == stage_id, Question.type == "date")
    if exclude_id is not None:
        q = q.where(Question.id != exclude_id)
    return bool(db.scalar(q))


def question_roles(q) -> tuple[str, ...]:
    """"Qui répond" of a question (Question row or question dict), in the order teacher, parent, student.
    NULL (rows created outside the services; the startup migration fills existing ones) = every role."""
    from .roles import ANSWER_ROLES
    raw = q.roles if hasattr(q, "roles") else q.get("roles")
    out = tuple(r for r in ANSWER_ROLES if r in (raw or ()))
    return out or ANSWER_ROLES


def stage_respondent_roles(db: Session, stage: Stage) -> list[str]:
    """Roles among the stage's respondents, ordered teacher, parent, student."""
    from .roles import ANSWER_ROLES, TEACHER, roles_map
    rmap = roles_map(db)
    have = {rmap.get(r.email, TEACHER) for r in stage.respondents}
    return [r for r in ANSWER_ROLES if r in have]


def default_roles(db: Session, stage: Stage) -> list[str]:
    """Default "Qui répond" of a new question: the stage's respondent roles, else teacher."""
    return stage_respondent_roles(db, stage) or ["teacher"]


def can_add_type(db: Session, stage_id: int, qtype: str) -> str | None:
    """None when allowed, else an error key (``error.one_date`` — at most one Date d'observation per stage)."""
    if qtype == "date" and has_date_question(db, stage_id):
        return "error.one_date"
    return None


def create_question(db: Session, stage: Stage, qtype: str, data: dict) -> Question:
    position = (db.scalar(select(func.max(Question.position)).where(Question.stage_id == stage.id)) or 0) + 1
    q = Question(key=data["key"], type=qtype, position=position, hidden=False, stage_id=stage.id,
                 min=data.get("min"), max=data.get("max"), roles=list(data.get("roles") or default_roles(db, stage)))
    qstore.apply(q, data)
    db.add(q)
    db.flush()
    return q


# --------------------------------------------------------------------------- "Même indicateur"

def _option_signature(options) -> tuple:
    from .links import _option_signature as signature
    return signature(options)


def proposed_incompatibility(qtype: str, data: dict, other: Question) -> str | None:
    """Compatibility of unsaved editor values with a candidate question."""
    if qtype not in CHART_TYPES or qtype == "matrix" or other.type != qtype:
        return "other_type"
    if qtype == "scale" and (data.get("min"), data.get("max")) != (other.min, other.max):
        return "other_scale"
    if qtype == "number" and data.get("unit_key") != other.unit_key:
        return "other_unit"
    if qtype in ("choice", "checks") and (_option_signature(data.get("options"))
                                          != _option_signature(other.options)):
        return "other_options"
    return None


def unlink_indicator(db: Session, q: Question) -> None:
    """Leave the link group; a group left with a single question is dissolved."""
    from . import links
    links.unlink(db, q)


# --------------------------------------------------------------------------- lists

def legacy_stage(db: Session) -> Stage | None:
    """The migrated free stage of "Journal de suivi" (teacher "Nouvelle entrée" opens it — assumption 16)."""
    raw = qstore.get_setting(db, LEGACY_STAGE_KEY, "")
    st = db.get(Stage, int(raw)) if raw.isdigit() else None
    return st


def all_campaigns(db: Session) -> list[Campaign]:
    order = {DRAFT: 2, SCHEDULED: 1, RUNNING: 0, FINISHED: 3, CANCELLED: 4}
    cs = list(db.scalars(select(Campaign)).all())
    # running and finished: newest start first; scheduled and drafts: soonest first
    cs.sort(key=lambda c: (order.get(c.status, 9),
                           -c.start_date.toordinal() if c.start_date is not None and
                           c.status in (RUNNING, FINISHED, CANCELLED)
                           else c.start_date.toordinal() if c.start_date is not None else date.max.toordinal(),
                           c.id))
    return cs


def campaign_summaries(db: Session, today: date, lang: str) -> list[dict]:
    """Campagnes list (screens 23–24): one dict per campaign, running first, then scheduled, drafts, finished.
    ``rate`` = (done, due) of the current periodic stage (answers received / expected so far: closed periods +
    the current one once filled), None for free stages (``entries`` = number of entries then)."""
    from .fill import stage_fill_totals
    out = []
    for c in all_campaigns(db):
        sch = schedule(c)
        live_sch = live_schedule(db, c)
        from .answering import answering_pairs          # v9.15.1: silent places do not count
        respondents = {email for _sid, email in answering_pairs(db, [sd.stage for sd in sch])}
        currents = current_stages(c, today) if c.status == RUNNING else []
        cur = currents[0] if currents else None
        rate = None
        entries = None
        opt = 0
        if currents:
            done = due = 0
            periodic = False
            free_entries = 0
            for running in currents:
                if running.stage.periodicity == P.FREE:
                    free_entries += db.scalar(select(func.count(Entry.id)).where(
                        Entry.stage_id == running.stage.id)) or 0
                else:
                    periodic = True
                    d, u, o = stage_fill_totals(db, running, today, with_optional=True)
                    done, due, opt = done + d, due + u, opt + o
            rate = (done, due) if periodic else None
            entries = free_entries if free_entries or not periodic else None
        elif c.status in (FINISHED, CANCELLED):
            done = due = 0
            for sd in live_sch:
                if sd.stage.periodicity != P.FREE:
                    d, u, o = stage_fill_totals(db, sd, today, with_optional=True)
                    done, due, opt = done + d, due + u, opt + o
            rate = (done, due) if due else None
        roles = respondent_role_counts(db, respondents)
        out.append({"campaign": c, "id": c.id, "name": campaign_name(c, lang), "status": c.status,
                    "start": c.start_date, "end": campaign_end(c),
                    "open_ended": bool(sch) and any(sd.end is None for sd in sch),
                    "n_stages": len(sch), "n_respondents": len(respondents), "is_legacy": bool(c.is_legacy),
                    "current": cur, "currents": currents,
                    "current_title": stage_title(cur.stage, lang) if cur else None,
                    "rate": rate, "entries": entries, "optional_filled": opt, "role_counts": roles,
                    "public_holidays": c.public_holidays, "holiday_series_id": c.holiday_series_id})
    return out


def respondent_role_counts(db: Session, emails) -> dict[str, int]:
    """{teacher: n, parent: n, student: n} — campaign meta "5 enseignants · 1 parent" (assumption 65)."""
    from .roles import ANSWER_ROLES, TEACHER, roles_map
    rmap = roles_map(db)
    out = {r: 0 for r in ANSWER_ROLES}
    for e in emails:
        r = rmap.get(e, TEACHER)
        if r in out:
            out[r] += 1
    return out
