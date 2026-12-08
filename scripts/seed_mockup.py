#!/usr/bin/env python3
"""Create the fictional, reserved-domain Round-9 *mockup parity* data set (dev/demo only).

Every approved Round-9 mockup sheet shows the same small fictional cast (Alice Mercier,
Camille Martin, Émile D., …).  This seeder recreates that cast and its projects through the
app's real models and services so the app can be screenshotted next to each mockup with the
SAME content.  The mockups use three project names, so three projects are created (plus the
"New support plan" draft from the admin sheets):

* ``Autumn term support``         — admin sheets 01–31 (owner view)
* ``New support plan``            — admin sheets 01, 03, 05 (draft project)
* ``Demo well-being follow-up``   — Trends sheets 13–21 (Alice Mercier is project admin)
* ``Émile’s school-day follow-up`` — respondent / reader sheets 01–26

All names, e-mail addresses (``@example.org``) and answers are fictional and taken from the
mockups.  The mockups' "today" is Thursday 3 December 2026.

Usage: ``python scripts/seed_mockup.py create|delete`` (uses the normal app settings / DB).
"""
from __future__ import annotations

import random
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from baltcore_auth import Account  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402
from sqlalchemy.orm import object_session  # noqa: E402

from app import campaigns as C, charts7 as D, fill as F, hierarchy as H, offdays  # noqa: E402
from app import periods as P, projects, schedules as S  # noqa: E402
from app import access, links  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import (Absence, AccountPref, AccountSubject, Administrator, Campaign, CampaignReader, Entry,  # noqa: E402
                    FillDraft, HolidayPeriod, HolidaySeries, NoLesson, NotifyLog, ProjectChartAccess,
                    ProjectDomainRule, ProjectMember, ProjectNotifyRecipient, ProjectTeacherSubject,
                    Question, QuestionCategory, QuestionGroup, Role, SavedChartView, ScheduleVersion,
                    SentMail, Stage, StageCategory, StageGroup, StageRespondent, Student, User)
from app.main import create_app  # noqa: E402
from app.migrate7b import owner_email  # noqa: E402
from app.questions import NA_SENTINEL  # noqa: E402
from scripts.seed_demo import _at, _provision_account, _subject  # noqa: E402

TODAY = date(2026, 12, 3)            # Thursday 3 December 2026 — the mockups' "today"
TERM_START, TERM_END = date(2026, 9, 14), date(2026, 12, 18)
WINDOW_START = date(2026, 11, 9)     # "last 4 weeks" in the Trends sheets: 9 Nov – 6 Dec


def L(text: str) -> dict[str, str]:
    """The mockups are English; the same text is stored for every UI language."""
    return {"fr": text, "lt": text, "en": text}


ALICE, CAMILLE, EMILE, READER = ("alice.mercier@example.org", "camille.martin@example.org",
                                 "emile.d@example.org", "results.reader@example.org")
PEOPLE = ((ALICE, "Alice Mercier"), (CAMILLE, "Camille Martin"), (EMILE, "Émile D."),
          (READER, "Results Reader"))
EMAILS = {email for email, _name in PEOPLE}
STUDENT_NAME, STUDENT_CLASS = "Émile D.", "5e"
SERIES_NAME = "Demo School calendar"

ADMIN_PROJECT = "Autumn term support"
DRAFT_PROJECT = "New support plan"
TRENDS_PROJECT = "Demo well-being follow-up"
RESP_PROJECT = "Émile’s school-day follow-up"
SPRING_PROJECT = "Spring term support"           # archived, finished (Round-10 sheets 06b, 07, 07b, 09)
PILOT_PROJECT = "Reading support pilot"          # archived, cancelled on 14 Mar 2026 (sheet 07)
PROJECT_NAMES = (ADMIN_PROJECT, DRAFT_PROJECT, TRENDS_PROJECT, RESP_PROJECT, SPRING_PROJECT, PILOT_PROJECT)
EOT_STAGE = "End-of-term review"                 # Round-10 draft target of the Reuse / Link sheets
DRAFT_STAGE_NAMES = {"fr": "Questionnaire sans titre", "lt": "Klausimynas be pavadinimo",
                     "en": "Untitled questionnaire"}   # = routes_q9.DEFAULT_STAGE_NAMES
STAGE_MODE_PREFIX = "r9q.stage."                 # = routes_q9.MARKER_PREFIX (guided / manual editor)

SUBJECTS = {"maths": "Mathematics", "french": "French", "science": "Science"}
PILOT_SUBJECT = "History"                        # 4th lesson of the cancelled pilot (sheet 07: 37 submissions)

STUDENT_SCALE = ("Not yet", "Yes")
FREQ_SCALE = ("Never", "Almost always")


class MockupError(RuntimeError):
    pass


# --------------------------------------------------------------------------- small helpers

def _project_rows(db):
    return [row for row in db.scalars(select(Campaign).order_by(Campaign.id)).all()
            if (row.name or {}).get("en") in PROJECT_NAMES]


def _stage(db, project, name, periodicity, respondents, start, *, school_days_only=True,
           reminder_time=None, end=TERM_END):
    stage = C.create_stage(db, project, {
        "name": L(name), "instruction": L("Answer from what you observed."),
        "thanks": L("Thank you for your response."), "start_date": start, "end_date": end,
        "periodicity": periodicity, "school_days_only": school_days_only, "reminders_on": True,
        "late_days": 3, "max_reminders": 2, "respondents": respondents})
    stage.show_categories = stage.show_groups = True
    stage.setup_state, stage.wizard_step = "ready", 5
    stage.reminder_time = reminder_time
    return stage


class Q:
    """Question factory for one stage (keys are unique per project prefix)."""

    def __init__(self, db, prefix):
        self.db, self.prefix, self.n = db, prefix, 0

    def __call__(self, stage, role, qtype, text, *, required=True, group=None, category=None,
                 lo=None, hi=None, labels=None, allow_na=False, options=None, unit=None,
                 decimals=None, hint=None, max_length=None, change_labels=None, direction=None,
                 link=None):
        self.n += 1
        data = {"key": f"{self.prefix}_{role}_{self.n}", "required": required, "labels": L(text),
                "roles": [role], "min": lo, "max": hi,
                "min_label": L(labels[0]) if labels else None,
                "max_label": L(labels[1]) if labels else None,
                "options": options, "allow_na": allow_na,
                "prompt_hint": L(hint) if hint else None}
        if qtype == "number":
            data.update(unit_key={"°C": "celsius"}.get(unit, unit), unit_labels=L(unit), decimals=decimals or 0)
        if qtype == "text":
            data["max_length"] = max_length or 500
        if qtype == "date":
            data["max_days_back"] = 366
        if qtype == "change":
            data["change_labels"] = ({str(k): L(v) for k, v in change_labels.items()}
                                     if change_labels else None)
        if direction:
            data["chart_direction"] = direction
        if link:
            data["link_key"] = link
        row = C.create_question(self.db, stage, qtype, data)
        if group is not None:
            H.move_question(self.db, row, group_id=group.id)
        elif category is not None:
            H.move_question(self.db, row, category_id=category.id)
        return row


def _options(*labels):
    return [{"id": f"o{i}", "label": L(text), "hidden": False} for i, text in enumerate(labels, 1)]


def _link(rows):
    """Put ``rows`` (one per questionnaire) into one link group — the app's only link model."""
    rows = [r for r in rows if r is not None]
    if len(rows) > 1:
        links.link(object_session(rows[0]), rows[0], rows[1:])


def _member(db, project, email, role, owner, *, admin=False, read=False, trends=None):
    db.add(ProjectMember(project_id=project.id, email=email, role=role, is_admin=admin,
                         read_access=read, trends_access=trends, added_by=owner,
                         added_at=datetime(2026, 9, 1)))


def _teacher_subjects(db, project, email, items):
    for position, item in enumerate(items, 1):
        db.add(ProjectTeacherSubject(project_id=project.id, email=email, subject_id=item.id,
                                     position=position))
    db.flush()


def _schedule(db, stage, email, item, weekdays, mode, exact=None):
    row, errors = S.save_schedule(db, stage, email, item.id, {
        "weekdays": weekdays, "time_mode": mode, "exact_time": exact, "reminder_delay": 1,
        "effective_from": stage.start_date.isoformat()}, stage.start_date, existing_stage=False,
        role="teacher")
    if errors or row is None:
        raise MockupError(f"invalid schedule: {errors}")


def _level(day: date, start_pct: float, end_pct: float) -> float:
    """Linear trend in percent: ``start_pct`` on 9 Nov, ``end_pct`` on 3 Dec (extrapolated before)."""
    span = (TODAY - WINDOW_START).days
    pct = start_pct + (end_pct - start_pct) * (day - WINDOW_START).days / span
    return max(5.0, min(97.0, pct))


_CARRY: dict[str, float] = {}


def _scale_value(q, pct, rng, noise=0.45):
    """Scale answer whose running average follows ``pct`` closely (error diffusion per question),
    so weekly chart averages show the mockups' smooth trend instead of sampling noise."""
    lo, hi = q.min, q.max
    target = lo + (hi - lo) * pct / 100.0
    raw = target + _CARRY.get(q.key, 0.0) + rng.uniform(-noise, noise) * 0.3
    value = max(lo, min(hi, int(round(raw))))
    _CARRY[q.key] = max(-1.0, min(1.0, target + _CARRY.get(q.key, 0.0) - value))
    return value


def _change_value(pct, rng):
    return max(-2, min(2, round((pct - 55) / 18 + rng.uniform(-0.7, 0.7))))


# --------------------------------------------------------------------------- shared calendar

def _calendar(db):
    series = HolidaySeries(name=SERIES_NAME, created_at=datetime(2026, 9, 1))
    db.add(series)
    db.flush()
    db.add(HolidayPeriod(series_id=series.id, name=L("Autumn break"),
                         start=date(2026, 10, 19), end=date(2026, 10, 23)))
    db.flush()
    return series


def _people(db):
    users = {}
    for email, name in PEOPLE:
        users[email] = _provision_account(db, email, name)
        account = db.scalar(select(Account).where(Account.email == email))
        account.lang = "en"
    return users


def _student(db):
    row = Student(name=STUDENT_NAME, class_label=STUDENT_CLASS, created_at=datetime(2026, 9, 1))
    db.add(row)
    db.flush()
    return row


# --------------------------------------------------------------------------- 1. Autumn term support

def _admin_project(db, settings, owner, users, subjects, series, rng):
    student = _student(db)
    project = projects.create_project(db, names=L(ADMIN_PROJECT), student_id=student.id, by_email=owner,
                                      start_date=date(2026, 9, 12), end_date=TERM_END,
                                      public_holidays="lt", holiday_series_id=series.id)
    project.status = "running"
    project.final_thanks = L("Thank you for this term.")
    _member(db, project, ALICE, "teacher", owner)
    _member(db, project, CAMILLE, "parent", owner, read=True, trends=True)
    _member(db, project, EMILE, "student", owner)
    _teacher_subjects(db, project, ALICE, [subjects["maths"]])
    for role in ("teacher", "parent", "student", "reader"):
        db.add(ProjectDomainRule(project_id=project.id, role=role, domains=["example.org"]))
    D.set_chart_policy(db, project.id, readers=True, teachers=False, parents=True, student=False)
    # Shared project library (sheet 23): A / A.1 / A.2 and B / B.1, plus the "Notes" group (sheet 14).
    cat_a = H.create_category(db, project.id, labels=L("Learning and participation"), code="A",
                              direction="better", position=0)
    cat_b = H.create_category(db, project.id, labels=L("Well-being"), code="B", direction="better",
                              position=1)
    g_lessons = H.create_group(db, cat_a, labels=L("During lessons"), code="A.1", position=0)
    g_work = H.create_group(db, cat_a, labels=L("Independent work"), code="A.2", position=1)
    g_notes = H.create_group(db, cat_a, labels=L("Notes"), position=2)
    g_energy = H.create_group(db, cat_b, labels=L("Energy and mood"), code="B.1", position=0)

    teacher = _stage(db, project, "Weekly teacher check-in", P.WEEKLY, [ALICE], date(2026, 9, 18),
                     reminder_time="16:00")
    student_st = _stage(db, project, "Daily student reflection", P.DAILY, [EMILE], TERM_START)
    parent = _stage(db, project, "Weekly parent check-in", P.WEEKLY, [CAMILLE], TERM_START,
                    school_days_only=False)
    q = Q(db, "mk_admin")
    for stage, groups in ((teacher, (g_lessons, g_notes, g_energy)),
                          (student_st, (g_lessons, g_work, g_energy)),
                          (parent, (g_work, g_energy))):
        for group in groups:
            H.select_group(db, stage, group)
    tq = [
        q(teacher, "teacher", "scale", "How focused was Émile during the lesson?", group=g_lessons,
          lo=0, hi=4, labels=("Not at all", "Consistently"), allow_na=True),
        q(teacher, "teacher", "change", "How has Émile’s participation changed since last week?",
          group=g_lessons, allow_na=True,
          change_labels={-2: "Much worse", -1: "A little worse", 0: "No change", 1: "A little better",
                         2: "Much better"}),
        q(teacher, "teacher", "number", "How many prompts were needed?", group=g_lessons, lo=0, hi=20,
          unit="prompts", decimals=1, direction="lower"),
        q(teacher, "teacher", "yesno", "Did Émile complete the planned activity?", group=g_lessons),
        q(teacher, "teacher", "choice", "What was the main learning setting?", group=g_lessons,
          options=_options("Whole class", "Small group", "One-to-one")),
        q(teacher, "teacher", "text", "Anything else to note?", group=g_notes, required=False,
          hint="Add only information that helps the team understand this week."),
    ]
    sq = [q(student_st, "student", "scale", text, group=group, lo=0, hi=4, labels=STUDENT_SCALE,
            allow_na=True) for text, group in (
        ("I could follow the lesson", g_lessons), ("I asked for help when I needed it", g_lessons),
        ("I started my homework on my own", g_work), ("I finished what I planned", g_work),
        ("I kept my materials organised", g_work), ("I remembered what to bring", g_work),
        ("I checked my work before handing it in", g_work),
        ("I had enough energy today", g_energy), ("I felt calm today", g_energy),
        ("I enjoyed something at school", g_energy), ("I got along with classmates", g_energy))]
    sq.append(q(student_st, "student", "text", "Anything you want adults to know?", group=g_energy,
                required=False, max_length=300))
    pq = [q(parent, "parent", "scale", text, group=group, lo=0, hi=4, labels=FREQ_SCALE, allow_na=True)
          for text, group in (
        ("Started homework without reminders", g_work), ("Finished homework on time", g_work),
        ("Organised school things for the next day", g_work), ("Worked independently", g_work),
        ("Seemed rested this week", g_energy), ("Seemed in a good mood", g_energy),
        ("Talked about school positively", g_energy))]
    pq.append(q(parent, "parent", "text", "Anything else this week?", group=g_energy, required=False))
    _link([tq[0], sq[0]])
    # Round 10 (DATA.md): the fourth questionnaire, a Manual-editor draft with no questions and nobody
    # answering yet — the target of the Reuse / Link sheets 10–19.
    _draft_stage(db, project, L(EOT_STAGE), "manual")
    db.add(Absence(start=date(2026, 11, 23), end=date(2026, 11, 24), category="autre",
                   note="Medical appointment", created_by=owner, created_by_role="admin",
                   created_at=datetime(2026, 11, 20, 9, 0), student_id=student.id))
    db.flush()

    tz = settings.tz
    cal = offdays.calendar_for(db, project)
    absent = {date(2026, 11, 23), date(2026, 11, 24)}

    def scale_answers(rows, day, lo_pct, hi_pct):
        out = {}
        for row in rows:
            if row.type == "scale":
                out[row.key] = _scale_value(row, _level(day, lo_pct, hi_pct), rng)
        return out

    # Daily student reflection: every school day until yesterday, submitted at 18:06.
    form = F.form_questions(db, student_st.id, role="student")
    for period in C.stage_periods(C.stage_dates(student_st)):
        day = period.start
        if day >= TODAY or cal.day_off(day, school_days_only=True) or day in absent:
            continue
        if day != TODAY - timedelta(days=1) and rng.random() < .06:
            continue
        answers = scale_answers(sq, day, 55, 74)
        if rng.random() < .25:
            answers[sq[-1].key] = "Felt ready for the first lesson."
        F.create_entry(db, C.stage_dates(student_st), users[EMILE].id, EMILE, "student", answers,
                       _at(day, 18, 6, tz), tz, form)
    # Weekly teacher check-in: Fridays at 16:30; the current week was submitted on 3 Dec at 16:42.
    form = F.form_questions(db, teacher.id, role="teacher")
    for period in C.stage_periods(C.stage_dates(teacher)):
        if period.start > TODAY:
            continue
        day = TODAY if period.start <= TODAY <= period.end else period.start
        if cal.day_off(day, school_days_only=True):
            continue
        when = _at(day, 16, 42, tz) if day == TODAY else _at(day, 16, 30, tz)
        pct = _level(day, 62, 82)
        answers = scale_answers(tq, day, 62, 82)
        answers.update({tq[1].key: _change_value(pct, rng), tq[2].key: round(max(0, 9 - pct / 12), 1),
                        tq[3].key: rng.random() < pct / 100, tq[4].key: rng.choice(("o1", "o1", "o2", "o3"))})
        F.create_entry(db, C.stage_dates(teacher), users[ALICE].id, ALICE, "teacher", answers, when, tz, form)
    # Weekly parent check-in: Sundays at 20:18.
    form = F.form_questions(db, parent.id, role="parent")
    for period in C.stage_periods(C.stage_dates(parent)):
        day = period.start + timedelta(days=6)
        if day >= TODAY:
            continue
        F.create_entry(db, C.stage_dates(parent), users[CAMILLE].id, CAMILLE, "parent",
                       scale_answers(pq, day, 58, 76), _at(day, 20, 18, tz), tz, form)
    # Round 10 sheets 15/16: links stay within one project, so the "Link similar question" dialog of
    # "How focused…" needs incompatible questions inside Autumn term support — a Change question and a
    # Scale 0–3 question in the parent questionnaire (added after the answers: no change to the random
    # answer stream of the other projects).
    q(parent, "parent", "change", "How has homework changed since last week?", group=g_work,
      required=False, allow_na=True)
    q(parent, "parent", "scale", "Seemed worried or tense this week", group=g_energy, lo=0, hi=3,
      labels=("Not at all", "Strongly"), required=False, allow_na=True)
    return project


def _draft_stage(db, project, names, mode, *, start=None, end=None):
    """A questionnaire draft exactly as the app's "Create questionnaire" makes it (routes_q9._new_stage)."""
    from app.db import Setting
    from sqlalchemy import func
    start = start or project.start_date or TODAY
    stage = Stage(campaign_id=project.id,
                  position=(db.scalar(select(func.max(Stage.position)).where(
                      Stage.campaign_id == project.id)) or 0) + 1,
                  name=dict(names), start_date=start, end_date=end or project.end_date or start + timedelta(days=6),
                  periodicity="weekly", school_days_only=True, reminders_on=True, instruction={}, thanks={},
                  late_days=0, max_reminders=2, setup_state="draft", wizard_step=1 if mode == "guided" else 0)
    db.add(stage)
    db.flush()
    db.add(Setting(key=f"{STAGE_MODE_PREFIX}{stage.id}", value=mode))
    return stage


def _draft_project(db, owner, series, student_id):
    """DATA.md: draft, 1 of 4 setup steps, one untitled questionnaire draft with 0 questions, 0 members and
    one pending invitation (Camille Martin — see :func:`set_pending_invitation`)."""
    project = projects.create_project(db, names=L(DRAFT_PROJECT), student_id=student_id, by_email=owner,
                                      start_date=date(2027, 1, 11), end_date=date(2027, 3, 26),
                                      public_holidays="lt", holiday_series_id=series.id)
    project.created_at = datetime(2026, 12, 1, 9, 0)
    _draft_stage(db, project, DRAFT_STAGE_NAMES, "guided")
    _member(db, project, CAMILLE, "parent", owner)
    return project


def set_pending_invitation(app, email=CAMILLE, pending=True):
    """Put ``email``'s account in the "invited" state with a valid invite link (or back to active).

    Invitations are per account in baltcore-auth: Camille is an active parent in the other mockup
    projects, so the parity plan switches her to "invited" only around the New support plan delete sheets
    (Round-10 04/05/05b: "1 pending invitation · Camille Martin")."""
    import hashlib
    from baltcore_auth.models import Token
    with app.state.sessionmaker() as db:
        account = db.scalar(select(Account).where(Account.email == email))
        if account is None:
            raise MockupError(f"no account {email}")
        if pending:
            account.status = "invited"
            account.password_hash = None
            db.add(Token(account_id=account.id, purpose="invite",
                         token_hash=hashlib.sha256(f"mockup-invite-{email}".encode()).hexdigest(),
                         created_at=datetime(2026, 12, 1, 9, 5), expires_at=datetime(2027, 6, 30)))
        else:
            account.status = "active"
            for token in db.scalars(select(Token).where(Token.account_id == account.id,
                                                        Token.purpose == "invite")).all():
                db.delete(token)
        db.commit()


# --------------------------------------------------------------------------- archived projects (Round 10)

SPRING_START, SPRING_END = date(2026, 1, 5), date(2026, 6, 12)
PILOT_START, PILOT_END = date(2026, 3, 2), date(2026, 5, 15)
SPRING_REVIEW_START = date(2026, 1, 5)
SPRING_LESSONS_START = date(2026, 1, 16)   # Alice joined on 16 Jan: 438 expected submissions in all
SPRING_SUBMITTED = 412          # sheet 07b: 412 of 438 expected (94%)
PILOT_SUBMITTED = 37            # sheet 07: 37 submissions before the cancellation


def _sixth_grade_student(db):
    row = Student(name=STUDENT_NAME, class_label="6e", created_at=datetime(2025, 12, 15))
    db.add(row)
    db.flush()
    return row


def _drop_to(entries_by_slot, keep, rng):
    """Choose which expected slots stay unanswered so exactly ``keep`` are submitted."""
    slots = list(entries_by_slot)
    missed = set(rng.sample(range(len(slots)), max(0, len(slots) - keep)))
    return [slot for index, slot in enumerate(slots) if index not in missed]


def _spring_project(db, settings, owner, users, rng):
    """Finished 12 Jun 2026, archived 3 Dec 2026: 3 questionnaires (daily and weekly), 3 members,
    412 of 438 expected submissions, winter break excluded."""
    student = _sixth_grade_student(db)
    series = HolidaySeries(name="Demo School calendar · 2025–26", created_at=datetime(2025, 12, 15))
    db.add(series)
    db.flush()
    db.add(HolidayPeriod(series_id=series.id, name=L("Winter break"),
                         start=date(2026, 2, 16), end=date(2026, 2, 20)))
    project = projects.create_project(db, names=L(SPRING_PROJECT), student_id=student.id, by_email=owner,
                                      start_date=SPRING_START, end_date=SPRING_END, public_holidays="lt",
                                      holiday_series_id=series.id)
    project.final_thanks = L("Thank you for this term.")
    project.created_at = datetime(2025, 12, 15, 9, 0)
    project.status = C.RUNNING            # finished below, once its submissions are in
    _member(db, project, ALICE, "teacher", owner)
    _member(db, project, CAMILLE, "parent", owner, read=True, trends=True)
    _member(db, project, EMILE, "student", owner)
    q = Q(db, "mk_spring")
    lessons = _stage(db, project, "Daily lesson check-in", P.DAILY, [ALICE], SPRING_LESSONS_START,
                     end=SPRING_END)
    home = _stage(db, project, "Daily home check-in", P.DAILY, [CAMILLE, EMILE], SPRING_START,
                  end=SPRING_END, school_days_only=False)
    review = _stage(db, project, "Weekly review", P.WEEKLY, [ALICE, CAMILLE], SPRING_REVIEW_START,
                    end=SPRING_END, reminder_time="16:00")
    rows = {
        lessons.id: [q(lessons, "teacher", "scale", "How focused was Émile during the lesson?", lo=0, hi=4,
                       labels=("Not at all", "Consistently"), allow_na=True)],
        home.id: [q(home, "parent", "scale", "Seemed rested today", lo=0, hi=4, labels=FREQ_SCALE,
                    allow_na=True),
                  q(home, "student", "scale", "I felt calm today", lo=0, hi=4, labels=STUDENT_SCALE,
                    allow_na=True)],
        review.id: [q(review, "teacher", "scale", "Worked independently this week", lo=0, hi=4,
                      labels=FREQ_SCALE, allow_na=True),
                    q(review, "parent", "scale", "Talked about school positively", lo=0, hi=4,
                      labels=FREQ_SCALE, allow_na=True)],
    }
    db.flush()
    tz = settings.tz
    cal = offdays.calendar_for(db, project)
    roles = {ALICE: "teacher", CAMILLE: "parent", EMILE: "student"}
    slots = []
    for stage in (lessons, home, review):
        for period in C.stage_periods(C.stage_dates(stage)):
            if stage.periodicity == P.DAILY:
                day = period.start
                if cal.day_off(day, school_days_only=stage.school_days_only):
                    continue
            else:
                day = next((d for d in (period.start + timedelta(days=n) for n in range(4, -1, -1))
                            if not cal.day_off(d, school_days_only=True)), None)
                if day is None:
                    continue
            for respondent in stage.respondents:
                slots.append((stage, respondent.email, day))
    for stage, email, day in _drop_to(slots, SPRING_SUBMITTED, rng):
        role = roles[email]
        answers = {row.key: _scale_value(row, 55 + 25 * (day - SPRING_START).days / 158, rng)
                   for row in rows[stage.id] if role in (row.roles or [])}
        F.create_entry(db, C.stage_dates(stage), users[email].id, email, role, answers,
                       _at(day, {"teacher": 16, "parent": 20, "student": 18}[role], 10, tz), tz,
                       F.form_questions(db, stage.id, role=role))
    project = db.get(Campaign, project.id)
    project.status = C.FINISHED
    project.archived_at, project.archived_by = datetime(2026, 12, 3, 9, 0), owner
    db.flush()
    return project


def _pilot_project(db, settings, owner, users, subjects, rng):
    """Cancelled on 14 Mar 2026, archived 20 Mar 2026: one per-lesson questionnaire (4 lessons a day),
    2 members, 37 submissions."""
    student = db.scalar(select(Student).where(Student.name == STUDENT_NAME, Student.class_label == "6e"))
    project = projects.create_project(db, names=L(PILOT_PROJECT), student_id=student.id, by_email=owner,
                                      start_date=PILOT_START, end_date=PILOT_END, public_holidays="fr")
    project.created_at = datetime(2026, 2, 20, 9, 0)
    project.status = C.RUNNING            # cancelled below, once its submissions are in
    _member(db, project, ALICE, "teacher", owner)
    _member(db, project, CAMILLE, "parent", owner, read=True)
    lessons = [subjects["maths"], subjects["french"], subjects["science"], subjects["history"]]
    _teacher_subjects(db, project, ALICE, lessons)
    stage = _stage(db, project, "Reading check-in", P.CUSTOM, [ALICE], PILOT_START, end=PILOT_END)
    q = Q(db, "mk_pilot")
    rows = [q(stage, "teacher", "date", "Lesson date"), q(stage, "teacher", "subject", "Subject"),
            q(stage, "teacher", "scale", "Read the passage aloud without help", lo=0, hi=4, labels=FREQ_SCALE,
              allow_na=True)]
    for item, at in zip(lessons, ("08:30", "10:15", "12:40", "14:20")):
        _schedule(db, stage, ALICE, item, [0, 1, 2, 3, 4], "exact", at)
    db.flush()
    tz = settings.tz
    events = [(item, event.day) for item in lessons
              for event in S.expected_days(db, stage, ALICE, PILOT_START, date(2026, 3, 13), item.id)]
    form = F.form_questions(db, stage.id, role="teacher")
    for item, day in _drop_to(events, PILOT_SUBMITTED, rng):
        data = {rows[0].key: day.isoformat(), rows[1].key: item.id,
                rows[2].key: _scale_value(rows[2], 60, rng)}
        F.create_custom_entry(db, C.stage_dates(stage), users[ALICE].id, ALICE, "teacher", data, day,
                              item.id, _at(day, 15, 30, tz), tz, form)
    project = db.get(Campaign, project.id)
    project.status = C.CANCELLED
    project.cancelled_at = datetime(2026, 3, 14, 10, 0)
    project.archived_at, project.archived_by = datetime(2026, 3, 20, 9, 0), owner
    db.flush()
    return project


# --------------------------------------------------------------------------- 2. Demo well-being follow-up

TREND_CATEGORIES = (
    ("A", "Learning and daily functioning", (
        ("A.1", "Attention and concentration", (("A.1.1", "Maintains attention", "TPS"),
                                                ("A.1.2", "Maintains concentration", "TPS"))),
        ("A.2", "Independence", (("A.2.1", "Starts tasks independently", "TP"),
                                 ("A.2.2", "Finishes tasks without reminders", "TP"))),
        ("A.3", "Participation", (("A.3.1", "Takes part in activities", "TPS"),
                                  ("A.3.2", "Joins group work", "TPS"))),
    )),
    ("B", "Mood and engagement", (
        ("B.1", "Mood", (("B.1.1", "Appears calm", "TPS"), ("B.1.2", "Shows a positive mood", "TPS"))),
        ("B.2", "Engagement", (("B.2.1", "Shows interest", "TP"), ("B.2.2", "Stays engaged", "TP"))),
    )),
    ("C", "Physical well-being", (
        ("C.1", "Energy", (("C.1.1", "Has enough energy", "TPS"),)),
        ("C.2", "Comfort", (("C.2.1", "Feels physically comfortable", "TPS"),)),
        ("C.3", "Sleep", (("C.3.1", "Seems rested", "TPS"),)),
    )),
)
# Normalised trend (start % on 9 Nov -> end % on 3 Dec) per role, shaped like sheets 14/16/19.
TREND_LEVELS = {"teacher": (60, 86), "parent": (66, 80), "student": (56, 72)}
TREND_OFFSETS = {"A": (0, 0), "B": (-6, -2), "C": (-20, -10)}   # (start, end) shift per category


def _trends_project(db, settings, owner, users, subjects, rng):
    student = _student(db)
    series = HolidaySeries(name="Demo School calendar · mid-term", created_at=datetime(2026, 9, 1))
    db.add(series)
    db.flush()
    db.add(HolidayPeriod(series_id=series.id, name=L("Autumn break"),
                         start=date(2026, 10, 19), end=date(2026, 10, 23)))
    db.add(HolidayPeriod(series_id=series.id, name=L("Mid-term break"),
                         start=date(2026, 11, 16), end=date(2026, 11, 20)))
    project = projects.create_project(db, names=L(TRENDS_PROJECT), student_id=student.id, by_email=owner,
                                      start_date=TERM_START, end_date=TERM_END, public_holidays="lt",
                                      holiday_series_id=series.id)
    project.status = "running"
    _member(db, project, ALICE, "teacher", owner, admin=True, read=True)
    _member(db, project, CAMILLE, "parent", owner)
    _member(db, project, EMILE, "student", owner)
    _teacher_subjects(db, project, ALICE, [subjects["maths"], subjects["french"]])
    D.set_chart_policy(db, project.id, readers=True, teachers=True, parents=True, student=True)
    stages = {
        "teacher": _stage(db, project, "Lesson check-in", P.CUSTOM, [ALICE], TERM_START),
        "parent": _stage(db, project, "Daily parent questionnaire", P.DAILY, [CAMILLE], TERM_START,
                         school_days_only=False),
        "student": _stage(db, project, "Daily student check-in", P.DAILY, [EMILE], TERM_START),
    }
    q = Q(db, "mk_trends")
    rows = {role: [] for role in stages}
    rows["teacher"].append(q(stages["teacher"], "teacher", "date", "Lesson date"))
    rows["teacher"].append(q(stages["teacher"], "teacher", "subject", "Subject"))
    for role in ("parent", "student"):
        rows[role].append(q(stages[role], role, "date", "Observation date"))
    for position, (code, name, groups) in enumerate(TREND_CATEGORIES):
        category = H.create_category(db, project.id, labels=L(name), code=code, direction="better",
                                     position=position)
        for gpos, (gcode, gname, questions) in enumerate(groups):
            group = H.create_group(db, category, labels=L(gname), code=gcode, position=gpos)
            for qcode, text, who in questions:
                linked = []
                for letter, role in (("T", "teacher"), ("P", "parent"), ("S", "student")):
                    if letter not in who:
                        continue
                    H.select_group(db, stages[role], group)
                    row = q(stages[role], role, "scale", f"{qcode} · {text}", group=group, lo=0, hi=4,
                            labels=FREQ_SCALE if role != "student" else STUDENT_SCALE, allow_na=True,
                            link=qcode.replace(".", "_").lower())
                    row.mk_code = qcode
                    rows[role].append(row)
                    linked.append(row)
                _link(linked)
    dose = [q(stages["parent"], "parent", "number", text, required=False, lo=0, hi=60, unit="mg",
              decimals=1, direction="higher", allow_na=True)
            for text in ("Dose prescribed", "Dose actually taken")]
    rows["parent"] += dose   # not linked: two questions of one questionnaire can't share a link group
    change = [
        q(stages["teacher"], "teacher", "change", "How has participation changed?", allow_na=True),
        q(stages["parent"], "parent", "change", "How has everyday functioning changed?", allow_na=True),
        q(stages["parent"], "parent", "change", "How has energy changed?", allow_na=True),
        q(stages["student"], "student", "change", "How has my day changed?", allow_na=True),
        q(stages["student"], "student", "change", "How has my energy changed?", allow_na=True),
    ]
    for row in change:
        rows[row.roles[0]].append(row)
    db.flush()
    # Alice's lessons: Mathematics Mon + Thu, French Wed (sheet 15 heatmap).
    _schedule(db, stages["teacher"], ALICE, subjects["maths"], [0, 3], "morning")
    _schedule(db, stages["teacher"], ALICE, subjects["french"], [2], "afternoon")

    tz = settings.tz
    cal = offdays.calendar_for(db, project)

    def answers(role, day):
        lo, hi = TREND_LEVELS[role]
        out = {}
        for row in rows[role]:
            if row.type == "scale":
                shift = TREND_OFFSETS[getattr(row, "mk_code", "A")[0]]
                pct = _level(day, lo + shift[0], hi + shift[1])
                out[row.key] = NA_SENTINEL if rng.random() < .03 else _scale_value(row, pct, rng)
            elif row.type == "change":
                out[row.key] = _change_value(_level(day, lo, hi), rng)
            elif row.type == "date":
                out[row.key] = day.isoformat()
        if role == "parent":
            prescribed = 15.0 + 0.5 * ((day - TERM_START).days // 7)     # slow weekly titration
            taken = prescribed - (0.5 if rng.random() < .1 else 0.0)
            out[dose[0].key], out[dose[1].key] = prescribed, taken
        return out

    for role in ("student", "parent"):
        stage = stages[role]
        form = F.form_questions(db, stage.id, role=role)
        email = EMILE if role == "student" else CAMILLE
        hour, minute = (18, 5) if role == "student" else (20, 15)
        for period in C.stage_periods(C.stage_dates(stage)):
            day = period.start
            if day >= TODAY or cal.day_off(day, school_days_only=role == "student") or rng.random() < .07:
                continue
            F.create_entry(db, C.stage_dates(stage), users[email].id, email, role, answers(role, day),
                           _at(day, hour, minute, tz), tz, form)
    stage = stages["teacher"]
    form = F.form_questions(db, stage.id, role="teacher")
    for key in ("maths", "french"):
        sid = subjects[key].id
        for event in S.expected_days(db, stage, ALICE, TERM_START, TODAY, sid):
            if event.day == date(2026, 11, 25) and key == "french":
                S.mark_no_lesson(db, stage, ALICE, event.day, sid, event.day, role="teacher")
                continue
            if event.day == date(2026, 12, 2) or (event.day < WINDOW_START and rng.random() < .08):
                continue   # Wednesday's lesson of the current week was missed (sheet 15)
            data = answers("teacher", event.day)
            data[rows["teacher"][1].key] = sid
            F.create_custom_entry(db, C.stage_dates(stage), users[ALICE].id, ALICE, "teacher", data,
                                  event.day, sid, _at(event.day, 15, 30, tz), tz, form)

    # Saved analyses of sheet 18.
    a1 = db.scalar(select(QuestionGroup).join(QuestionCategory).where(
        QuestionCategory.project_id == project.id, QuestionGroup.code == "A.1"))
    cat_c = db.scalar(select(QuestionCategory).where(QuestionCategory.project_id == project.id,
                                                     QuestionCategory.code == "C"))
    from starlette.datastructures import QueryParams

    def params(lens, query, pinned=False):
        out = D.parse_query(QueryParams(query), project).params()
        out["lens"] = lens
        if pinned:
            out["_pinned"] = True
        return out

    views = [
        D.save_view(db, project.id, ALICE, "Attention · role comparison",
                    params("roles", f"compare=role&grp={a1.id}&period=4_weeks", True),
                    shared=True, is_default=True, admin=True),
        D.save_view(db, project.id, ALICE, "Alice · filling heatmap",
                    params("heatmap", f"view_as=heatmap&compare=role&au=email:{ALICE}&period=4_weeks&step=week", True),
                    shared=False, admin=True),
        D.save_view(db, project.id, ALICE, "Dose and well-being",
                    params("dose", f"compare=role&cat={cat_c.id}&period=4_weeks"), shared=True, admin=True),
    ]
    return project, views


# --------------------------------------------------------------------------- 3. Émile’s school-day follow-up

PARENT_SECTIONS = (   # (category, description, questions) — 45 questions in 7 sections (sheet 07)
    ("Day details", "", (
        ("choice", "What kind of day was it?", {"options": ("School day", "Day off")}),
        ("time", "When did Émile get home?", {}),
        ("yesno", "Did Émile go to an after-school activity?", {}),
        ("choice", "How was the journey home?", {"options": ("Calm", "Busy", "Difficult")}),
    )),
    ("Learning and independence", "Think about homework and everyday tasks today.", (
        ("scale", "Listens attentively when something is explained", {}),
        ("scale", "Returns to the task after a distraction", {}),
        ("scale", "Starts tasks and daily activities independently", {}),
        ("text", "What helped Émile get started today?", {"required": False}),
        ("scale", "Finishes homework without extra reminders", {}),
        ("scale", "Keeps school things organised", {}),
        ("scale", "Remembers instructions", {}),
        ("scale", "Plans the next step without help", {}),
        ("scale", "Checks work before saying it is done", {}),
        ("scale", "Asks for help when stuck", {}),
    )),
    ("Mood and engagement", "", tuple(("scale", text, {}) for text in (
        "Seems calm", "Shows a positive mood", "Talks about school", "Shows interest in activities",
        "Recovers after frustration", "Plays or talks with others", "Seems confident",
        "Enjoys free time"))),
    ("Physical well-being", "Medication details are shown only when relevant.", (
        ("number", "Dose prescribed for today", {"unit": "mg", "decimals": 1, "allow_na": True,
                                                  "hint": "Numbers may include one decimal place."}),
        ("number", "Dose actually taken", {"unit": "mg", "decimals": 1, "allow_na": True,
                                           "hint": "Choose N/A if you do not know."}),
        ("time", "Time taken", {"required": False,
                                "hint": "Optional · use the local time shown on the package or note."}),
        ("number", "Temperature", {"unit": "°C", "decimals": 1, "allow_na": True, "required": False,
                                   "hint": "Optional · only if measured."}),
        ("text", "Other medication or context", {"required": False,
                                                 "hint": "Do not include contact details."}),
        ("scale", "Seems physically comfortable", {}),
        ("scale", "Has enough energy in the evening", {}),
    )),
    ("Sleep and appetite", "", tuple(("scale", text, {}) for text in (
        "Slept well last night", "Fell asleep easily", "Woke up rested", "Ate breakfast",
        "Ate lunch", "Ate dinner"))),
    ("Changes today", "Compare this evening with this morning.", (
        ("change", "How has Émile’s ability to do everyday tasks changed?", {}),
        ("change", "How has Émile’s energy changed?", {}),
        ("change", "How has Émile’s mood changed?", {}),
        ("change", "How has Émile’s appetite changed?", {}),
        ("change", "How has Émile’s focus changed?", {}),
        ("text", "What may have influenced these changes?", {"required": False}),
    )),
    ("Anything else", "", (
        ("text", "Anything else the team should know?", {"required": False}),
        ("yesno", "Was there a special event today?", {"required": False}),
        ("text", "What went well today?", {"required": False}),
        ("text", "What was difficult today?", {"required": False}),
    )),
)
STUDENT_PARTS = (
    ("Focus and energy", (("scale", "I can focus on what I am doing"), ("scale", "I have enough energy"),
                          ("text", "Anything you want adults to know?"))),
    ("Feelings", (("scale", "I feel calm"), ("scale", "I feel happy at school"),
                  ("scale", "I get along with others"))),
    ("My day", (("scale", "I understood my lessons"), ("scale", "I finished my work"),
                ("scale", "I slept well"), ("scale", "I ate well today"))),
)
TEACHER_SECTIONS = (
    ("Learning", "What you observed during this lesson.", (
        ("Attention", ("Keeps attention while instructions are explained",
                       "Returns to the task after a distraction")),
        ("Independence", ("Starts the task without an extra reminder",
                          "Finishes the expected amount of work")))),
    ("Well-being", "", (
        (None, ("Seems calm during the lesson", "Seems physically comfortable")),)),
)


def _resp_project(db, settings, owner, users, subjects, series, rng):
    student = _student(db)
    project = projects.create_project(db, names=L(RESP_PROJECT), student_id=student.id, by_email=owner,
                                      start_date=TERM_START, end_date=TERM_END, public_holidays="lt",
                                      holiday_series_id=series.id)
    project.status = "running"
    _member(db, project, ALICE, "teacher", owner)
    _member(db, project, CAMILLE, "parent", owner)
    _member(db, project, EMILE, "student", owner)
    _member(db, project, READER, "reader", owner, read=True, trends=True)
    _teacher_subjects(db, project, ALICE, [subjects["french"], subjects["maths"], subjects["science"]])
    D.set_chart_policy(db, project.id, readers=True, teachers=True, parents=True, student=True)
    teacher = _stage(db, project, "Lesson check-in", P.CUSTOM, [ALICE], TERM_START)
    parent = _stage(db, project, "Daily parent questionnaire", P.DAILY, [CAMILLE], TERM_START,
                    school_days_only=False)
    student_st = _stage(db, project, "How are you today?", P.DAILY, [EMILE], TERM_START)
    q = Q(db, "mk_resp")
    position = 0

    def category(name, description=""):
        nonlocal position
        row = H.create_category(db, project.id, labels=L(name), direction="better", position=position,
                                description=L(description) if description else None)
        position += 1
        return row

    # Teacher lesson check-in: 8 questions in 3 sections (sheet 03).
    details = category("Lesson details")
    H.select_category(db, teacher, details)
    t_rows = [q(teacher, "teacher", "date", "Lesson date", category=details),
              q(teacher, "teacher", "subject", "Subject", category=details)]
    for name, description, groups in TEACHER_SECTIONS:
        cat = category(name, description)
        H.select_category(db, teacher, cat)
        for gname, texts in groups:
            group = H.create_group(db, cat, labels=L(gname)) if gname else None
            if group is not None:
                H.select_group(db, teacher, group)
            for text in texts:
                t_rows.append(q(teacher, "teacher", "scale", text, group=group,
                                category=None if group else cat, lo=0, hi=4, labels=FREQ_SCALE,
                                allow_na=True, link=None))
    # Parent daily questionnaire: 45 questions in 7 sections.
    p_rows, p_sections = [], []
    for name, description, items in PARENT_SECTIONS:
        cat = category(name, description)
        H.select_category(db, parent, cat)
        section = []
        for qtype, text, extra in items:
            kwargs = {"required": extra.get("required", True), "category": cat,
                      "hint": extra.get("hint")}
            if qtype == "scale":
                kwargs.update(lo=0, hi=4, labels=FREQ_SCALE, allow_na=True, link=extra.get("link"))
            elif qtype == "change":
                kwargs.update(allow_na=True)
            elif qtype == "number":
                kwargs.update(unit=extra["unit"], decimals=extra["decimals"],
                              allow_na=extra.get("allow_na", False), lo=0,
                              direction="higher" if extra["unit"] == "mg" else None)
            elif qtype == "choice":
                kwargs.update(options=_options(*extra["options"]))
            row = q(parent, "parent", qtype, text, **kwargs)
            section.append(row)
            p_rows.append(row)
        p_sections.append(section)
    # Student check-in: 10 questions in 3 parts (sheets 12–15).
    s_rows = []
    for name, items in STUDENT_PARTS:
        cat = category(name)
        H.select_category(db, student_st, cat)
        for qtype, text in items:
            if qtype == "scale":
                s_rows.append(q(student_st, "student", "scale", text, category=cat, lo=0, hi=4,
                                labels=STUDENT_SCALE, allow_na=True,
                                hint="Choose the answer that fits today."))
            else:
                s_rows.append(q(student_st, "student", "text", text, category=cat, required=False,
                                max_length=300))
    _link([t_rows[3], p_rows[5]])          # "Returns to the task after a distraction"
    db.flush()
    # Alice's lessons (sheet 01): French 09:00, Mathematics 11:10, Science 14:00 on school days.
    _schedule(db, teacher, ALICE, subjects["french"], [0, 1, 2, 3, 4], "exact", "09:00")
    _schedule(db, teacher, ALICE, subjects["maths"], [0, 1, 2, 3, 4], "exact", "11:10")
    _schedule(db, teacher, ALICE, subjects["science"], [0, 1, 2, 3, 4], "exact", "14:00")
    # Absences recorded by the parent (sheet 19).
    db.add(Absence(start=date(2026, 11, 18), end=date(2026, 11, 18), category="maladie",
                   note="Medical appointment", created_by=CAMILLE, created_by_role="parent",
                   created_at=datetime(2026, 11, 17, 18, 0), student_id=student.id))
    db.add(Absence(start=date(2026, 10, 5), end=date(2026, 10, 6), category="autre", note=None,
                   created_by=CAMILLE, created_by_role="parent", created_at=datetime(2026, 10, 5, 7, 30),
                   student_id=student.id))
    db.flush()

    tz = settings.tz
    cal = offdays.calendar_for(db, project)
    absent = {date(2026, 11, 18), date(2026, 10, 5), date(2026, 10, 6)}

    # Reader signals (sheet 25): learning improves, mood stays steady, physical comfort dips.
    trend_by_category = {cat.id: {"Mood and engagement": (74, 74), "Feelings": (74, 74),
                                  "Physical well-being": (73, 64), "Sleep and appetite": (72, 65),
                                  "Well-being": (73, 65)}.get(cat.labels["en"])
                         for cat in db.scalars(select(QuestionCategory).where(
                             QuestionCategory.project_id == project.id)).all()}

    def fill(rows, day, lo, hi):
        out = {}
        for row in rows:
            if row.type == "scale":
                level = trend_by_category.get(row.category_id) or (lo, hi)
                out[row.key] = _scale_value(row, _level(day, *level), rng)
            elif row.type == "change":
                out[row.key] = _change_value(_level(day, lo, hi), rng)
            elif row.type == "date":
                out[row.key] = day.isoformat()
            elif row.type == "number" and row.unit_key == "mg":
                out[row.key] = 18.0 if "prescribed" in row.labels["en"] else 17.5
            elif row.type == "choice":
                out[row.key] = "o1"
            elif row.type == "yesno" and row.required:
                out[row.key] = False
            elif row.type == "time" and row.required:
                out[row.key] = "16:40"
        return out

    # Student: every school day before today at 08:42 (today's check-in is still open).
    form = F.form_questions(db, student_st.id, role="student")
    for period in C.stage_periods(C.stage_dates(student_st)):
        day = period.start
        if day >= TODAY or cal.day_off(day, school_days_only=True) or day in absent:
            continue
        if day < date(2026, 11, 23) and rng.random() < .08:
            continue
        answers = fill(s_rows, day, 58, 76)
        F.create_entry(db, C.stage_dates(student_st), users[EMILE].id, EMILE, "student", answers,
                       _at(day, 8, 42, tz), tz, form)
    # Parent: every day before today at 19:18; 1 Dec submitted 19:25 and edited the same evening
    # (a daily submission is editable only on its own day — the mockup's "edited Wednesday" is not possible).
    form = F.form_questions(db, parent.id, role="parent")
    parent_entries = {}
    for period in C.stage_periods(C.stage_dates(parent)):
        day = period.start
        if day >= TODAY or day in absent:
            continue
        if day < date(2026, 11, 23) and rng.random() < .06:
            continue
        answers = fill(p_rows, day, 60, 78)
        when = _at(day, 19, 25, tz) if day == date(2026, 12, 1) else _at(day, 19, 18, tz)
        entry = F.create_entry(db, C.stage_dates(parent), users[CAMILLE].id, CAMILLE, "parent", answers,
                               when, tz, form)
        parent_entries[day] = entry
    edited = parent_entries[date(2026, 12, 1)]
    edited.answers = {**edited.answers, p_sections[5][-1].key: "Had a calm afternoon and rested after school."}
    edited.updated_at = _at(date(2026, 12, 1), 20, 40, tz)
    # Parent draft for today: 26 of 45 answered, last saved at 19:12 (sheets 05, 07, 11).
    draft = {}
    for index in (0, 2, 4):
        draft.update(fill(p_sections[index], TODAY, 60, 78))
        for row in p_sections[index]:
            if row.type == "time":
                draft[row.key] = "16:40"
            elif row.type == "yesno":
                draft[row.key] = False
            elif row.type == "choice":
                draft[row.key] = "o1"
    learning = p_sections[1]
    for row in (learning[0], learning[1], learning[4], learning[5], learning[6], learning[7]):
        draft[row.key] = _scale_value(row, 72, rng)
    draft[p_sections[3][0].key], draft[p_sections[3][1].key] = 18.0, 17.5
    from app import core9
    core9.save_draft(db, CAMILLE, parent.id, core9.draft_slot_key(TODAY), draft, _at(TODAY, 19, 12, tz))
    db.commit()
    # Teacher: lessons up to yesterday (Thu 26 Nov Mathematics missed — sheet 25 heatmap) and,
    # today, French at 09:52 and Science at 14:47; Mathematics 11:10 is still to fill (sheet 01).
    form = F.form_questions(db, teacher.id, role="teacher")
    for key in ("french", "maths", "science"):
        sid = subjects[key].id
        for event in S.expected_days(db, teacher, ALICE, TERM_START, TODAY, sid):
            day = event.day
            if day in absent or (day == TODAY and key == "maths"):
                continue
            if day == date(2026, 11, 26) and key == "maths":
                continue
            if day < date(2026, 11, 23) and rng.random() < .07:
                continue
            data = fill(t_rows, day, 62, 82)
            data[t_rows[1].key] = sid
            when = {("french", TODAY): _at(TODAY, 9, 52, tz), ("science", TODAY): _at(TODAY, 14, 47, tz),
                    ("maths", date(2026, 12, 2)): _at(date(2026, 12, 2), 14, 36, tz)}.get(
                (key, day), _at(day, 15, 30, tz))
            F.create_custom_entry(db, C.stage_dates(teacher), users[ALICE].id, ALICE, "teacher", data,
                                  day, sid, when, tz, form)
    db.flush()
    # Reader landing (sheets 25–26): the project default analysis curates three signals.
    from starlette.datastructures import QueryParams
    signal_ids = [cat.id for cat in db.scalars(select(QuestionCategory).where(
        QuestionCategory.project_id == project.id)).all()
        if cat.labels["en"] in ("Learning and independence", "Mood and engagement", "Physical well-being")]
    params = D.parse_query(QueryParams("compare=role&period=4_weeks&" + "&".join(
        f"cat={cid}" for cid in signal_ids)), project).params()
    params["lens"] = "roles"
    D.save_view(db, project.id, owner, "Reader overview", params, shared=True, is_default=True, admin=True)
    return project, {"teacher": teacher, "parent": parent, "student": student_st}


# --------------------------------------------------------------------------- entry points

def create_mockup(app):
    """Create the mockup parity data set; returns ids used by the parity screenshot plan."""
    settings, rng = app.state.settings, random.Random(20261203)
    _CARRY.clear()
    with app.state.sessionmaker() as db:
        if _project_rows(db):
            raise MockupError("The mockup parity projects already exist; creation refused.")
        owner = owner_email(db)
        if not owner:
            raise MockupError("No owner is configured.")
        try:
            users = _people(db)
            subjects = {key: _subject(db, L(label), 200 + index)
                        for index, (key, label) in enumerate(SUBJECTS.items())}
            subjects["history"] = _subject(db, L(PILOT_SUBJECT), 200 + len(SUBJECTS))
            series = _calendar(db)
            admin = _admin_project(db, settings, owner, users, subjects, series, rng)
            draft = _draft_project(db, owner, series, admin.student_id)
            trends, views = _trends_project(db, settings, owner, users, subjects, rng)
            resp, resp_stages = _resp_project(db, settings, owner, users, subjects, series, rng)
            spring = _spring_project(db, settings, owner, users, rng)
            pilot = _pilot_project(db, settings, owner, users, subjects, rng)
            db.commit()
            result = {
                "admin_project": admin.id, "draft_project": draft.id, "trends_project": trends.id,
                "resp_project": resp.id, "spring_project": spring.id, "pilot_project": pilot.id,
                "view_ids": [view.id for view in views],
                "subjects": {key: item.id for key, item in subjects.items()},
                "stages": {
                    "admin": {C.tr(st.name, "en"): st.id for st in db.scalars(select(Stage).where(
                        Stage.campaign_id == admin.id).order_by(Stage.position)).all()},
                    "trends": {C.tr(st.name, "en"): st.id for st in trends.stages},
                    "resp": {role: st.id for role, st in resp_stages.items()},
                    "draft": {C.tr(st.name, "en"): st.id for st in db.scalars(select(Stage).where(
                        Stage.campaign_id == draft.id)).all()},
                    "spring": {C.tr(st.name, "en"): st.id for st in spring.stages},
                },
                "entries": db.query(Entry).count(),
            }
        except Exception:
            db.rollback()
            _delete_mockup_data(db)
            db.commit()
            raise
    # "Demo — term monitoring" (the Round-10 Trends sheets): the real demo seed, visible to the owner.
    import scripts.seed_demo as demo
    with app.state.sessionmaker() as db:
        existing = demo._project_rows(db)
        result["demo_project"] = existing[0].id if existing else None
    if result["demo_project"] is None:
        result["demo_project"] = demo.create_demo(app)["project_id"]
        result["demo_created"] = True
    print(f"SUMMARY mockup projects={len(PROJECT_NAMES)} entries={result['entries']} "
          f"admin={result['admin_project']} trends={result['trends_project']} resp={result['resp_project']}")
    return result


def _delete_mockup_data(db):
    rows = _project_rows(db)
    ids = [row.id for row in rows]
    student_ids = {row.student_id for row in rows if row.student_id}
    stage_ids = list(db.scalars(select(Stage.id).where(Stage.campaign_id.in_(ids))).all()) if ids else []
    entry_ids = list(db.scalars(select(Entry.id).where(Entry.stage_id.in_(stage_ids))).all()) if stage_ids else []
    cat_ids = list(db.scalars(select(QuestionCategory.id).where(
        QuestionCategory.project_id.in_(ids))).all()) if ids else []
    group_ids = list(db.scalars(select(QuestionGroup.id).where(
        QuestionGroup.category_id.in_(cat_ids))).all()) if cat_ids else []
    if entry_ids:
        db.execute(delete(NotifyLog).where(NotifyLog.entry_id.in_(entry_ids)))
    if ids:
        for model, column in ((NotifyLog, NotifyLog.project_id), (SentMail, SentMail.campaign_id),
                              (SavedChartView, SavedChartView.project_id),
                              (ProjectChartAccess, ProjectChartAccess.project_id),
                              (ProjectNotifyRecipient, ProjectNotifyRecipient.project_id),
                              (ProjectDomainRule, ProjectDomainRule.project_id),
                              (ProjectTeacherSubject, ProjectTeacherSubject.project_id),
                              (CampaignReader, CampaignReader.campaign_id)):
            db.execute(delete(model).where(column.in_(ids)))
    if stage_ids:
        for model, column in ((FillDraft, FillDraft.stage_id), (NoLesson, NoLesson.stage_id),
                              (ScheduleVersion, ScheduleVersion.stage_id), (Entry, Entry.stage_id),
                              (Question, Question.stage_id), (StageGroup, StageGroup.stage_id),
                              (StageCategory, StageCategory.stage_id),
                              (StageRespondent, StageRespondent.stage_id)):
            db.execute(delete(model).where(column.in_(stage_ids)))
        from app.db import Setting
        db.execute(delete(Setting).where(Setting.key.in_([f"{STAGE_MODE_PREFIX}{sid}" for sid in stage_ids])))
        db.execute(delete(Stage).where(Stage.id.in_(stage_ids)))
    if group_ids:
        db.execute(delete(QuestionGroup).where(QuestionGroup.id.in_(group_ids)))
    if cat_ids:
        db.execute(delete(QuestionCategory).where(QuestionCategory.id.in_(cat_ids)))
    series_ids = {row.holiday_series_id for row in rows if row.holiday_series_id}
    if ids:
        db.execute(delete(ProjectMember).where(ProjectMember.project_id.in_(ids)))
        db.execute(delete(Campaign).where(Campaign.id.in_(ids)))
    for student_id in student_ids:
        db.execute(delete(Absence).where(Absence.student_id == student_id))
        if not db.scalar(select(Campaign.id).where(Campaign.student_id == student_id).limit(1)):
            db.execute(delete(Student).where(Student.id == student_id))
    for series_id in series_ids:
        if not db.scalar(select(Campaign.id).where(Campaign.holiday_series_id == series_id).limit(1)):
            db.execute(delete(HolidayPeriod).where(HolidayPeriod.series_id == series_id))
            db.execute(delete(HolidaySeries).where(HolidaySeries.id == series_id))
    removed = 0
    for email in sorted(EMAILS):
        if db.scalar(select(ProjectMember.email).where(ProjectMember.email == email).limit(1)):
            continue
        user = db.scalar(select(User).where(User.email == email))
        if user is not None and db.scalar(select(Entry.id).where(Entry.user_id == user.id).limit(1)):
            continue
        for model in (AccountPref, AccountSubject, Role, Administrator, CampaignReader):
            db.execute(delete(model).where(model.email == email))
        db.execute(delete(FillDraft).where(FillDraft.account_email == email))
        if user is not None:
            db.delete(user)
        account = db.scalar(select(Account).where(Account.email == email))
        if account is not None:
            db.delete(account)
            removed += 1
    db.flush()
    return {"projects": len(rows), "entries": len(entry_ids), "accounts": removed}


def delete_mockup(app, *, with_demo=True):
    """Remove the mockup projects (and, by default, the "Demo — term monitoring" demo project)."""
    with app.state.sessionmaker() as db:
        result = _delete_mockup_data(db)
        db.commit()
    if with_demo:
        import scripts.seed_demo as demo
        result["demo_projects"] = demo.delete_demo(app)["projects"]
    print("Deleted mockup data: " + " · ".join(f"{k}={v}" for k, v in result.items()))
    return result


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1 or argv[0] not in ("create", "delete"):
        print("Usage: python scripts/seed_mockup.py create|delete", file=sys.stderr)
        return 2
    app = create_app(Settings.from_env().with_(scheduler_enabled=False))
    try:
        create_mockup(app) if argv[0] == "create" else delete_mockup(app)
    except MockupError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        app.state.sessionmaker.kw["bind"].dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
