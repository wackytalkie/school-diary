"""Round-7 custom participant schedules, teacher subjects and no-lesson marks."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time, timedelta
import re
from typing import Any, Iterable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import lists
from .db import (AccountSubject, Entry, NoLesson, ProjectTeacherSubject, ScheduleVersion,
                 Stage, StageRespondent, User, utcnow)
from .offdays import OffCalendar, calendar_for
from .roles import PARENT, STUDENT, TEACHER, norm, roles_map

CUSTOM = "custom"
TIME_MODES = ("morning", "afternoon", "evening", "exact")
MODE_TIMES = {"morning": time(12, 0), "afternoon": time(17, 0), "evening": time(20, 0)}
WEEKDAYS = tuple(range(5))


def teacher_subjects(db: Session, email: str, include_hidden: bool = True, project_id: int | None = None):
    """Assigned subjects in administrator order, project-local in round 7b."""
    email = norm(email)
    if project_id is None:
        rows = db.scalars(select(AccountSubject).where(AccountSubject.email == email)
                          .order_by(AccountSubject.position, AccountSubject.subject_id)).all()
    else:
        rows = db.scalars(select(ProjectTeacherSubject).where(
            ProjectTeacherSubject.project_id == project_id, ProjectTeacherSubject.email == email)
            .order_by(ProjectTeacherSubject.position, ProjectTeacherSubject.subject_id)).all()
        if not rows:
            from .db import ProjectMember
            if db.get(ProjectMember, (project_id, email)) is None:
                rows = db.scalars(select(AccountSubject).where(AccountSubject.email == email)
                                  .order_by(AccountSubject.position, AccountSubject.subject_id)).all()
    return [r.subject for r in rows if include_hidden or not r.subject.hidden]


def teacher_subject_ids(db: Session, email: str, project_id: int | None = None) -> list[int]:
    return [x.id for x in teacher_subjects(db, email, project_id=project_id)]


def set_teacher_subjects(db: Session, email: str, subject_ids: Iterable[int], *, admin: bool,
                         project_id: int | None = None) -> list:
    """Replace a teacher's ordered subjects. The route must pass ``admin=True`` after its admin check."""
    if not admin:
        raise PermissionError("admin_required")
    email = norm(email)
    wanted: list[int] = []
    for raw in subject_ids:
        try:
            sid = int(raw)
        except (TypeError, ValueError):
            raise ValueError("invalid_subject") from None
        if sid not in wanted:
            if lists.valid_item(db, lists.SUBJECT, sid, allow_hidden=True) is None:
                raise ValueError("invalid_subject")
            wanted.append(sid)
    model = ProjectTeacherSubject if project_id is not None else AccountSubject
    where = [model.email == email]
    if project_id is not None:
        where.append(model.project_id == project_id)
    for row in db.scalars(select(model).where(*where)).all():
        db.delete(row)
    db.flush()
    for pos, sid in enumerate(wanted, 1):
        row = AccountSubject(email=email, subject_id=sid, position=pos) if project_id is None else \
            ProjectTeacherSubject(project_id=project_id, email=email, subject_id=sid, position=pos)
        db.add(row)
    db.flush()
    return teacher_subjects(db, email, project_id=project_id)


def schedule_row_key(subject_id: int | None) -> str:
    return f"subject:{subject_id}" if subject_id is not None else "person"


def period_key(day: date, subject_id: int | None) -> str:
    return f"{day.isoformat()}#{subject_id}" if subject_id is not None else day.isoformat()


def parse_period_key(key: str | None) -> tuple[date | None, int | None]:
    raw, sep, subject = (key or "").partition("#")
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return None, None
    if not sep:
        return day, None
    return (day, int(subject)) if subject.isdigit() else (None, None)


def schedule_rows(db: Session, stage: Stage, settings=None) -> list[dict[str, Any]]:
    """Rows for the custom-schedule editor, one teacher×subject and one row for other respondent roles."""
    from baltcore_auth import Account
    rmap = roles_map(db)
    accounts = {norm(a.email): a for a in db.scalars(select(Account)).all()}
    out: list[dict[str, Any]] = []
    from .answering import answering_emails
    answering = set(answering_emails(db, stage))           # v9.16.1: places whose role the stage asks
    for respondent in sorted(stage.respondents, key=lambda r: r.email):
        email = norm(respondent.email)
        if email not in answering:
            continue
        from .access import membership
        member = membership(db, stage.campaign_id, email)
        role = member.role if member is not None else rmap.get(email, TEACHER)
        # Administrators answering as parents have no roles row. Their stage place is still a person row.
        if settings is not None:
            from .roles import respondent_role
            role = respondent_role(db, email, settings)
        subjects = teacher_subjects(db, email, project_id=stage.campaign_id) if role == TEACHER else [None]
        if role == TEACHER and not subjects:
            out.append({"email": email, "name": getattr(accounts.get(email), "name", "") or email,
                        "role": role, "subject": None, "subject_id": None, "row_key": "no-subject",
                        "enabled": False, "disabled": True, "version": None})
            continue
        for subject in subjects:
            sid = subject.id if subject is not None else None
            version = latest_version(db, stage.id, email, sid)
            out.append({"email": email, "name": getattr(accounts.get(email), "name", "") or email,
                        "role": role, "subject": subject, "subject_id": sid, "row_key": schedule_row_key(sid),
                        "enabled": version is not None, "disabled": False, "version": version})
    rank = {TEACHER: 0, STUDENT: 1, PARENT: 2}
    out.sort(key=lambda r: (rank.get(r["role"], 9), r["name"].lower(), r["subject_id"] or 0))
    return out


def versions(db: Session, stage_id: int, email: str, subject_id: int | None) -> list[ScheduleVersion]:
    return list(db.scalars(select(ScheduleVersion).where(
        ScheduleVersion.stage_id == stage_id, ScheduleVersion.email == norm(email),
        ScheduleVersion.row_key == schedule_row_key(subject_id))
        .order_by(ScheduleVersion.effective_from, ScheduleVersion.id)).all())


def latest_version(db: Session, stage_id: int, email: str, subject_id: int | None,
                   on: date | None = None) -> ScheduleVersion | None:
    q = select(ScheduleVersion).where(ScheduleVersion.stage_id == stage_id,
                                      ScheduleVersion.email == norm(email),
                                      ScheduleVersion.row_key == schedule_row_key(subject_id))
    if on is not None:
        q = q.where(ScheduleVersion.effective_from <= on)
    return db.scalars(q.order_by(ScheduleVersion.effective_from.desc(), ScheduleVersion.id.desc())).first()


def validate_schedule(values: dict[str, Any], stage: Stage, today: date, *, existing: bool
                      ) -> tuple[dict[str, Any], dict[str, str]]:
    """Validate one schedule row. UI field errors use weekdays/time_mode/exact_time/reminder_delay/effective_from."""
    errors: dict[str, str] = {}
    try:
        weekdays = sorted({int(x) for x in values.get("weekdays", [])})
    except (TypeError, ValueError):
        weekdays = []
    if not weekdays or any(x not in WEEKDAYS for x in weekdays):
        errors["weekdays"] = "error.schedule_weekdays"
    mode = str(values.get("time_mode") or "")
    if mode not in TIME_MODES:
        errors["time_mode"] = "error.invalid"
    exact = str(values.get("exact_time") or "").strip() or None
    if mode == "exact":
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", exact or ""):
            errors["exact_time"] = "error.invalid"
    try:
        delay = int(values.get("reminder_delay", 1))
    except (TypeError, ValueError):
        delay = 0
    if delay < 1 or delay > 366:
        errors["reminder_delay"] = "error.out_of_range"
    raw_effective = values.get("effective_from")
    if existing:
        if raw_effective in (None, ""):
            effective = today
        else:
            try:
                effective = date.fromisoformat(str(raw_effective))
            except ValueError:
                effective = None
                errors["effective_from"] = "error.invalid"
        if effective is not None and effective < today:
            errors["effective_from"] = "error.schedule_effective_past"
    else:
        effective = stage.start_date
    if effective is not None and stage.end_date is not None and effective > stage.end_date:
        errors["effective_from"] = "error.schedule_effective_after_end"
    return {"weekdays": weekdays, "time_mode": mode, "exact_time": exact if mode == "exact" else None,
            "reminder_delay": delay, "effective_from": effective}, errors


def save_schedule(db: Session, stage: Stage, email: str, subject_id: int | None, values: dict[str, Any],
                  today: date, *, existing_stage: bool = True, role: str | None = None,
                  settings=None) -> tuple[ScheduleVersion | None, dict[str, str]]:
    """Append a changed schedule version; an identical save is a no-op."""
    email = norm(email)
    from . import access
    if access.project_has_members(db, stage.campaign_id):
        member = access.membership(db, stage.campaign_id, email)
        if member is None or member.role not in access.RESPONDENT_ROLES:
            return None, {"row": "error.not_project_member"}
        role = member.role
    if db.get(StageRespondent, (stage.id, email)) is None:
        return None, {"row": "error.not_respondent"}
    if role is None and settings is not None:
        from .roles import respondent_role
        role = respondent_role(db, email, settings)
    role = role or roles_map(db).get(email, TEACHER)
    if role == TEACHER:
        if subject_id is None or subject_id not in teacher_subject_ids(
                db, email, project_id=stage.campaign_id):
            return None, {"subject_id": "error.invalid"}
    elif subject_id is not None:
        return None, {"subject_id": "error.invalid"}
    latest = latest_version(db, stage.id, email, subject_id)
    data, errors = validate_schedule(values, stage, today, existing=latest is not None)
    if errors:
        return None, errors
    prior = latest_version(db, stage.id, email, subject_id, data["effective_from"])
    comparable = ("weekdays", "time_mode", "exact_time", "reminder_delay")
    if prior is not None and all(getattr(prior, k) == data[k] for k in comparable):
        return prior, {}
    if prior is not None and prior.effective_from == data["effective_from"]:
        for key in comparable:
            setattr(prior, key, data[key])
        db.flush()
        return prior, {}
    row = ScheduleVersion(stage_id=stage.id, email=email, subject_id=subject_id,
                          row_key=schedule_row_key(subject_id), effective_from=data["effective_from"],
                          weekdays=data["weekdays"], time_mode=data["time_mode"], exact_time=data["exact_time"],
                          reminder_delay=data["reminder_delay"], created_at=utcnow())
    db.add(row)
    db.flush()
    return row, {}


def sending_time(version: ScheduleVersion) -> time:
    if version.time_mode == "exact":
        return time.fromisoformat(version.exact_time or "00:00")
    return MODE_TIMES[version.time_mode]


def is_school_day(cal: OffCalendar, day: date) -> bool:
    return day.weekday() < 5 and not cal.day_off(day, school_days_only=True)


def participant_school_day(db: Session, cal: OffCalendar, stage: Stage, email: str,
                           subject_id: int | None, day: date) -> bool:
    if not is_school_day(cal, day):
        return False
    if subject_id is None:
        return True
    return db.scalar(select(NoLesson.id).where(NoLesson.stage_id == stage.id,
                                                NoLesson.email == norm(email), NoLesson.day == day,
                                                NoLesson.subject_id == subject_id)) is None


def add_participant_school_days(db: Session, cal: OffCalendar, stage: Stage, email: str,
                                subject_id: int | None, day: date, amount: int) -> date:
    out, left = day, max(0, amount)
    while left:
        out += timedelta(days=1)
        if participant_school_day(db, cal, stage, email, subject_id, out):
            left -= 1
    return out


@dataclass(frozen=True)
class ExpectedDay:
    stage: Stage
    email: str
    day: date
    subject_id: int | None
    version: ScheduleVersion
    possible_until: date
    key: str


def expected_days(db: Session, stage: Stage, email: str, start: date, end: date,
                  subject_id: int | None = None, cal: OffCalendar | None = None) -> list[ExpectedDay]:
    """Expected custom days in a closed range, using the version active on each historical day."""
    if stage.archived_at is not None or stage.periodicity != CUSTOM or stage.start_date is None:
        return []
    email = norm(email)
    if subject_id is not None:
        assigned = {x.id for x in teacher_subjects(db, email, project_id=stage.campaign_id)}
        if subject_id not in assigned:
            return []
    cal = cal or calendar_for(db, stage.campaign)
    lo = max(start, stage.start_date)
    hi = min(end, stage.end_date or end)
    if hi < lo:
        return []
    vs = versions(db, stage.id, email, subject_id)
    out: list[ExpectedDay] = []
    d = lo
    while d <= hi:
        active = next((v for v in reversed(vs) if v.effective_from <= d), None)
        if active is not None and d.weekday() in active.weekdays and is_school_day(cal, d):
            out.append(ExpectedDay(stage, email, d, subject_id, active,
                                   add_participant_school_days(db, cal, stage, email, subject_id,
                                                               d, stage.late_days), period_key(d, subject_id)))
        d += timedelta(days=1)
    return out


def participant_rows(db: Session, stage: Stage) -> list[tuple[str, int | None]]:
    """Rows that have at least one stored version (history included)."""
    from .answering import answering_emails
    current = set(answering_emails(db, stage))              # v9.16.1: places whose role the stage asks
    return [row for row in db.execute(select(ScheduleVersion.email, ScheduleVersion.subject_id)
                           .where(ScheduleVersion.stage_id == stage.id)
                           .group_by(ScheduleVersion.email, ScheduleVersion.subject_id)
                           .order_by(ScheduleVersion.email, ScheduleVersion.subject_id)).all()
            if row[0] in current and (row[1] is None or row[1] in
                {x.id for x in teacher_subjects(db, row[0], project_id=stage.campaign_id)})]


def _user(db: Session, email: str) -> User | None:
    return db.scalars(select(User).where(func.lower(User.email) == norm(email)).order_by(User.id)).first()


def entry_for(db: Session, expected: ExpectedDay) -> Entry | None:
    user = _user(db, expected.email)
    if user is None:
        return None
    return db.scalar(select(Entry).where(Entry.stage_id == expected.stage.id, Entry.user_id == user.id,
                                         Entry.period_key == expected.key))


def no_lesson_for(db: Session, expected: ExpectedDay) -> NoLesson | None:
    if expected.subject_id is None:
        return None
    return db.scalar(select(NoLesson).where(NoLesson.stage_id == expected.stage.id,
                                             NoLesson.email == expected.email,
                                             NoLesson.day == expected.day,
                                             NoLesson.subject_id == expected.subject_id))


def earliest_open_day(db: Session, stage: Stage, email: str, today: date,
                      subject_id: int | None = None, cal: OffCalendar | None = None) -> date:
    """First day whose catch-up window (``possible_until``) still reaches ``today``.

    ``possible_until(d)`` is the ``late_days``-th participant school day after ``d``, so it
    reaches ``today`` exactly while fewer than ``late_days`` participant school days lie
    strictly between ``d`` and ``today``.  Walking back from ``today`` stops there, so callers
    that only need still-open days no longer scan the whole project from its first day.
    """
    floor = stage.start_date or today
    if today <= floor:
        return floor
    cal = cal or calendar_for(db, stage.campaign)
    late = max(0, stage.late_days or 0)
    day, between = today, 0
    while day > floor:
        count = between + (1 if day < today and
                           participant_school_day(db, cal, stage, email, subject_id, day) else 0)
        if count >= late:
            break
        between, day = count, day - timedelta(days=1)
    return day


def open_window_days(db: Session, stage: Stage, email: str, today: date,
                     subject_id: int | None = None) -> list[ExpectedDay]:
    """``expected_days`` through today, limited to days whose catch-up window is still open."""
    if stage.start_date is None:
        return []
    cal = calendar_for(db, stage.campaign)
    start = earliest_open_day(db, stage, email, today, subject_id, cal)
    return [e for e in expected_days(db, stage, email, start, today, subject_id, cal)
            if today <= e.possible_until]


def open_days(db: Session, stage: Stage, email: str, today: date,
              subject_id: int | None = None) -> list[ExpectedDay]:
    """Expected, unfilled, unmarked days from stage start through today whose catch-up window is open."""
    return [e for e in open_window_days(db, stage, email, today, subject_id)
            if today <= e.possible_until and entry_for(db, e) is None and no_lesson_for(db, e) is None]


def mark_no_lesson(db: Session, stage: Stage, email: str, day: date, subject_id: int, today: date,
                   *, role: str) -> tuple[NoLesson | None, str | None]:
    if role != TEACHER:
        return None, "error.teacher_only"
    matches = expected_days(db, stage, email, day, day, subject_id)
    if not matches:
        return None, "error.not_expected"
    expected = matches[0]
    if today > expected.possible_until:
        return None, "error.closed"
    if entry_for(db, expected) is not None:
        return None, "error.already_filled"
    current = no_lesson_for(db, expected)
    if current is not None:
        return current, None
    row = NoLesson(stage_id=stage.id, email=norm(email), day=day, subject_id=subject_id, created_at=utcnow())
    db.add(row)
    db.flush()
    return row, None


def unmark_no_lesson(db: Session, stage: Stage, email: str, day: date, subject_id: int, today: date,
                     *, role: str) -> str | None:
    if role != TEACHER:
        return "error.teacher_only"
    matches = expected_days(db, stage, email, day, day, subject_id)
    if not matches or today > matches[0].possible_until:
        return "error.closed"
    row = no_lesson_for(db, matches[0])
    if row is None:
        return "error.not_found"
    db.delete(row)
    db.flush()
    return None


def completion(db: Session, stage: Stage, email: str, today: date,
               subject_id: int | None = None) -> tuple[int, int]:
    """Filled / expected custom days through today; no-lesson days are excluded."""
    expected = expected_days(db, stage, email, stage.start_date, today, subject_id)
    applicable = [e for e in expected if no_lesson_for(db, e) is None]
    return sum(entry_for(db, e) is not None for e in applicable), len(applicable)


def stage_completion(db: Session, stage: Stage, today: date) -> tuple[int, int]:
    done = due = 0
    for email, subject_id in participant_rows(db, stage):
        d, n = completion(db, stage, email, today, subject_id)
        done, due = done + d, due + n
    return done, due
