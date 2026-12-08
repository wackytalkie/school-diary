#!/usr/bin/env python3
"""Create/delete the fictional, reserved-domain Round-8 demo project."""
from __future__ import annotations

import random
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from baltcore_auth import Account  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import campaigns as C, charts7 as D, fill as F, hierarchy as H, lists as L  # noqa: E402
from app import links, offdays, periods as P, projects, schedules as S  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import (Absence, AccountPref, AccountSubject, Administrator, Campaign, CampaignReader, Entry,
                    HolidayPeriod, HolidaySeries, ListItem, NoLesson, NotifyLog, ProjectChartAccess,
                    ProjectDomainRule, ProjectMember, ProjectNotifyRecipient, ProjectTeacherSubject,
                    Question, QuestionCategory, QuestionGroup, Role, SavedChartView, ScheduleVersion,
                    SentMail, Stage, StageCategory, StageGroup, StageRespondent, Student, User)  # noqa: E402
from app.main import create_app  # noqa: E402
from app.migrate7b import owner_email  # noqa: E402
from app.questions import NA_SENTINEL  # noqa: E402
from scripts.demo_r8_catalog import (CATEGORIES, CHANGE_QUESTIONS, GROUPS, QUESTIONS, SCALE_LABELS,
                                     SLEEP_DETAIL_QUESTIONS, L as labels)  # noqa: E402

TODAY = date(2026, 12, 2)
PROJECT_START = date(2026, 9, 14)
PROJECT_END = date(2026, 12, 18)
PARENT_MISSED_DAYS = frozenset({
    date(2026, 9, 22), date(2026, 10, 4), date(2026, 10, 15),
    date(2026, 11, 8), date(2026, 11, 24),
})
PROJECT_FR = "Démo — suivi trimestriel"
LEGACY_PROJECT_FR = "Démo — 1er trimestre"
PROJECT_NAMES = labels(PROJECT_FR, "Demonstracija — trimestro stebėjimas", "Demo — term monitoring")
STUDENT_NAME, STUDENT_CLASS = "Émile Démo", "5e"
SERIES_NAME = "Démo · vacances d'automne 2026"

PEOPLE = (
    ("alice.maths@example.org", "Alice Mercier", "teacher"),
    ("benoit.francais@example.org", "Benoît Laurent", "teacher"),
    ("clara.histoire@example.org", "Clara Dubois", "teacher"),
    ("parent.demo@example.org", "Camille Martin", "parent"),
    ("student.demo@example.org", "Émile Démo", "student"),
    ("reader.demo@example.org", "Morgan Petit", "reader"),
)
EMAILS = {email for email, _name, _role in PEOPLE}
LEGACY_EMAILS = {
    "alice.maths@example.org", "benoit.francais@example.org", "clara.histoire@example.org",
    "david.anglais@example.org", "elise.physique@example.org", "parent.un@example.org",
    "parent.deux@example.org", "eleve.demo@example.org", "lecteur.demo@example.org",
}
TEACHERS = [email for email, _name, role in PEOPLE if role == "teacher"]
PARENTS = [email for email, _name, role in PEOPLE if role == "parent"]
STUDENT = next(email for email, _name, role in PEOPLE if role == "student")
READER = next(email for email, _name, role in PEOPLE if role == "reader")
PROJECT_ADMIN, ANONYMOUS_TEACHER = TEACHERS[-1], TEACHERS[1]
DEMO_SUBJECTS = {
    TEACHERS[0]: labels("Mathématiques", "Matematika", "Mathematics"),
    TEACHERS[1]: labels("Français", "Prancūzų kalba", "French"),
    TEACHERS[2]: labels("Histoire-géographie", "Istorija ir geografija", "History and geography"),
}


# Link groups ("the same question in another questionnaire", one line per role in Trends).
# Curated by meaning, not by code: the role questionnaires reuse codes for different
# questions (student A.2.2 "remember instructions" is not teacher A.2.2 "starts tasks
# independently"). Each entry is one group of "role:code"; the prescribed/taken dose pair
# is not linked (two questions of one questionnaire can't share a link group).
DEMO_LINKS = (
    ("teacher:A.1.1", "parent:A.1.1", "student:A.1.4"),    # attention to explanations
    ("teacher:A.1.2", "parent:A.1.2", "student:A.1.1"),    # concentration while working
    ("teacher:A.1.3", "parent:A.1.3", "student:A.1.3"),    # returns to the task after a distraction
    ("teacher:A.2.1", "parent:A.2.1"),                     # follows instructions
    ("teacher:A.2.2", "parent:A.2.2", "student:A.2.1"),    # starts tasks independently
    ("teacher:A.2.3", "parent:A.2.3", "student:A.2.3"),    # continues without reminders
    ("parent:A.3.1", "student:A.3.1"),                     # finishes tasks that were started
    ("teacher:A.3.2", "parent:A.3.2", "student:A.3.2"),    # notices and corrects mistakes
    ("teacher:A.4.1", "parent:A.4.1", "student:A.4.1"),    # controls impulsive actions and speech
    ("teacher:A.4.2", "parent:A.4.2", "student:A.4.3"),    # adjusts physical activity
    ("teacher:A.4.3", "parent:A.4.3"),                     # handles difficulties and feedback
    ("teacher:A.5.1", "parent:A.5.1", "student:A.5.1"),    # social interaction
    ("teacher:B.1.1", "parent:B.1.1", "student:B.1.1"),    # energy
    ("teacher:B.2.1", "parent:B.2.1", "student:B.2.1"),    # good mood
    ("teacher:B.2.2", "parent:B.2.2", "student:B.2.2"),    # calm
    ("teacher:B.3.1", "parent:B.3.1"),                     # initiative
    ("parent:B.3.2", "student:B.3.1"),                     # interest in favourite activities
    ("parent:B.3.3", "student:B.3.2"),                     # enjoyment of favourite activities
    ("teacher:B.4.1", "parent:B.4.1", "student:B.4.1"),    # willing to communicate
    ("parent:C.1.1", "student:C.1.1"),                     # headache
    ("parent:C.1.2", "student:C.1.2"),
    ("parent:C.1.3", "student:C.1.3"),
    ("parent:C.1.4", "student:C.1.4"),
    ("parent:C.1.5", "student:C.1.5"),
    ("parent:C.1.6", "student:C.1.6"),
    ("teacher:C.2.1", "parent:C.2.1", "student:C.2.1"),    # fatigability / unusual tiredness
    ("teacher:C.2.2", "parent:C.2.2", "student:C.2.2"),
    ("teacher:C.2.3", "parent:C.2.3", "student:C.2.3"),
    ("teacher:C.2.4", "parent:C.2.4", "student:C.2.4"),
    ("teacher:C.3.1", "parent:C.3.1", "student:C.3.1"),    # apathy / indifference
    ("teacher:C.3.2", "parent:C.3.2"),                     # reduced emotional responsiveness
    ("teacher:C.4.1", "parent:C.4.1", "student:C.4.1"),    # anxiety or worry
    ("parent:C.4.2", "student:C.4.2"),                     # tension
    ("teacher:C.5.1", "parent:C.5.1", "student:C.5.1"),    # irritability
    ("teacher:C.5.2", "parent:C.5.2"),                     # excessive emotional reactions
    ("parent:C.5.3", "student:C.5.2"),                     # low mood
    ("teacher:C.6.1", "parent:C.6.1", "student:C.6.1"),    # withdrawal
    ("teacher:C.7.1", "parent:C.7.1", "student:C.7.1"),    # difficulty switching
    ("teacher:C.8.1", "parent:C.8.1"),                     # involuntary movements or sounds
    ("parent:D.1.1", "student:D.1.1"),
    ("parent:D.1.2", "student:D.1.2"),
    ("parent:D.1.3", "student:D.1.3"),
    ("parent:D.1.4", "student:D.1.4"),
    ("parent:D.2.1", "student:D.2.1"),
    ("parent:D.2.2", "student:D.2.2"),
    ("parent:D.2.3", "student:D.2.3"),
    ("teacher:E.2.1", "parent:E.2.1", "student:E.2.1"),    # change during the day / lesson
    ("teacher:F.1", "parent:F.1", "student:F.1"),          # change since treatment began
)


class DemoError(RuntimeError):
    pass


def _project_rows(db):
    return [row for row in db.scalars(select(Campaign).order_by(Campaign.id)).all()
            if (row.name or {}).get("fr") in (PROJECT_FR, LEGACY_PROJECT_FR)]


def _provision_account(db, email, name):
    if db.scalar(select(Account).where(Account.email == email)) is not None:
        raise DemoError(f"Le compte fictif {email} existe déjà; création refusée.")
    db.add(Account(email=email, name=name, lang="fr", status="active", blocked=False,
                   password_hash=None, created_at=datetime(2026, 9, 1)))
    user = User(email=email, name=name, first_seen=datetime(2026, 9, 1), last_seen=datetime(2026, 9, 1))
    db.add(user)
    db.flush()
    return user


def _subject(db, names, position):
    row = db.scalar(select(ListItem).where(ListItem.kind == L.SUBJECT, ListItem.labels == names))
    if row is None:
        row = ListItem(kind=L.SUBJECT, labels=dict(names), position=position, hidden=False)
        db.add(row)
        db.flush()
    return row


def _stage(db, project, names, periodicity, respondents, school_days_only):
    stage = C.create_stage(db, project, {
        "name": names,
        "instruction": labels("Répondez à partir de vos observations.",
                              "Atsakykite remdamiesi savo stebėjimais.", "Answer from what you observed."),
        "thanks": labels("Merci pour votre réponse.", "Ačiū už atsakymą.", "Thank you for your response."),
        "start_date": PROJECT_START, "end_date": PROJECT_END, "periodicity": periodicity,
        "school_days_only": school_days_only, "reminders_on": True,
        "late_days": 3, "max_reminders": 2, "respondents": respondents,
    })
    stage.show_categories = stage.show_groups = True
    return stage


def _key(role, code):
    return f"demo_{role}_{code.lower().replace('.', '_')}"


def _coded(names, code):
    # Only authored questionnaire codes are presentation. Workbook/header
    # identifiers such as ``actual_dose`` remain machine-only.
    if not re.fullmatch(r"[A-Z](?:\.\d+)+", code):
        return names
    return {lang: f"{code} · {value}" for lang, value in names.items()}


def _question(db, stage, role, code, qtype, names, *, required=True, lo=None, hi=None,
              min_label=None, max_label=None, options=None, allow_na=False, group=None,
              unit_key=None, unit_labels=None, decimals=None):
    data = {"key": _key(role, code), "required": required, "labels": _coded(names, code),
            "roles": [role], "min": lo, "max": hi, "min_label": min_label,
            "max_label": max_label, "options": options, "allow_na": allow_na}
    if qtype == "number":
        data.update(unit_key=unit_key, unit_labels=unit_labels, decimals=decimals)
    if qtype == "text":
        data["max_length"] = 500
    if qtype == "date":
        data["max_days_back"] = 366
    if qtype == "change":
        data["change_labels"] = None
    row = C.create_question(db, stage, qtype, data)
    if group is not None:
        H.move_question(db, row, group_id=group.id)
    return row


def _headers(db, stages):
    out = defaultdict(list)
    for role, stage in stages.items():
        out[role].append(_question(db, stage, role, "date", "date",
                                   labels("Date d'observation", "Stebėjimo data", "Observation date")))
    out["teacher"] += [
        _question(db, stages["teacher"], "teacher", "lesson_time", "time",
                  labels("Heure du cours", "Pamokos laikas", "Lesson time"), required=False),
        _question(db, stages["teacher"], "teacher", "subject", "subject",
                  labels("Matière", "Dalykas", "Subject")),
        _question(db, stages["teacher"], "teacher", "teacher_name", "text",
                  labels("Nom de l'enseignant (facultatif)", "Mokytojo vardas (neprivaloma)",
                         "Teacher name (optional)"), required=False),
    ]
    day_options = [
        {"id": "school", "label": labels("Jour d'école", "Mokymosi diena", "School day"), "hidden": False},
        {"id": "weekend", "label": labels("Jour de repos", "Poilsio diena", "Day off"), "hidden": False},
    ]
    out["parent"] += [
        _question(db, stages["parent"], "parent", "day_type", "choice",
                  labels("Type de journée", "Dienos tipas", "Day type"), options=day_options),
        _question(db, stages["parent"], "parent", "prescribed_dose", "number",
                  labels("Dose prescrite", "Paskirta dozė", "Prescribed dose"), required=False,
                  lo=0, unit_key="mg", unit_labels=labels("mg", "mg", "mg"), decimals=1),
        _question(db, stages["parent"], "parent", "actual_dose", "number",
                  labels("Dose réellement prise", "Faktiškai suvartota dozė", "Dose actually taken"),
                  required=False, lo=0, allow_na=True, unit_key="mg",
                  unit_labels=labels("mg", "mg", "mg"), decimals=1),
        _question(db, stages["parent"], "parent", "dose_time", "time",
                  labels("Heure de prise", "Vaisto vartojimo laikas", "Time taken"), required=False),
        _question(db, stages["parent"], "parent", "other_medication", "text",
                  labels("Autres médicaments pris", "Kiti vartoti vaistai", "Other medication taken"),
                  required=False),
    ]
    return out


def _build_questionnaires(db, project, stages):
    categories, groups = {}, {}
    for position, (code, names, direction) in enumerate(CATEGORIES):
        categories[code] = H.create_category(db, project.id, labels=names, code=code,
                                             direction=direction, position=position)
    for position, (code, parent, names, direction) in enumerate(GROUPS):
        groups[code] = H.create_group(db, categories[parent], labels=names, code=code,
                                     direction=direction, position=position)
    questions, by_code = _headers(db, stages), {}
    for role, records in QUESTIONS.items():
        for group_code in dict.fromkeys(group_code for _code, group_code, _names in records):
            H.select_group(db, stages[role], groups[group_code])
        for code, group_code, names in records:
            if code.startswith(("A.", "B.")):
                lo, hi, kind = 0, 4, "frequency"
            elif code.startswith("C."):
                lo, hi, kind = 0, 3, "severity"
            else:
                lo, hi, kind = 0, 4, "quality"
            row = _question(db, stages[role], role, code, "scale", names, lo=lo, hi=hi,
                            min_label=SCALE_LABELS[kind][0], max_label=SCALE_LABELS[kind][1],
                            allow_na=True, group=groups[group_code])
            questions[role].append(row)
            by_code[f"{role}:{code}"] = row
        for index, names in enumerate(CHANGE_QUESTIONS[role], 1):
            local_code, link_code = (("change_day", "E.2.1") if index == 1 else
                                     ("change_treatment", "F.1"))
            row = _question(db, stages[role], role, local_code, "change", names, allow_na=True)
            questions[role].append(row)
            by_code[f"{role}:{link_code}"] = row
    H.select_group(db, stages["parent"], groups["D.1"])
    for code, qtype, names in SLEEP_DETAIL_QUESTIONS:
        row = _question(db, stages["parent"], "parent", code, qtype, names,
                        required=False, group=groups["D.1"])
        questions["parent"].append(row)
    for group in DEMO_LINKS:
        rows = [by_code[member] for member in group]
        links.link(db, rows[0], rows[1:])
    db.flush()
    return questions


def _at(day, hour, minute, tz):
    return P.at_local(day, time(hour, minute), tz)


def _score(question, day, rng):
    if question.allow_na and rng.random() < 0.045:
        return NA_SENTINEL
    progress = max(0.0, min(1.0, (day - PROJECT_START).days / max(1, (TODAY - PROJECT_START).days)))
    if question.type == "change":
        return max(-2, min(2, round(-0.7 + 2.2 * progress + rng.uniform(-0.8, 0.8))))
    value = ((2.3 - 1.15 * progress) if "_c_" in question.key else
             (1.7 + 1.6 * progress)) + rng.uniform(-0.8, 0.8)
    return max(question.min, min(question.max, int(round(value))))


def _answers(role, questions, day, rng, subject_id=None, teacher_name=""):
    answers = {}
    for question in questions:
        suffix = question.key.removeprefix(f"demo_{role}_")
        if question.type in ("scale", "change"):
            answers[question.key] = _score(question, day, rng)
        elif question.type == "date":
            answers[question.key] = day.isoformat()
        elif suffix == "lesson_time": answers[question.key] = "10:15"
        elif suffix == "subject": answers[question.key] = subject_id
        elif suffix == "teacher_name" and teacher_name: answers[question.key] = teacher_name
        elif suffix == "day_type": answers[question.key] = "weekend" if day.weekday() >= 5 else "school"
        elif suffix == "prescribed_dose": answers[question.key] = 20.0 if day >= date(2026, 11, 16) else 18.0
        elif suffix == "actual_dose":
            draw = rng.random()
            if day == TODAY:
                answers[question.key] = NA_SENTINEL
            elif day == TODAY - timedelta(days=1):
                answers[question.key] = 0.0
            else:
                prescribed = 20.0 if day >= date(2026, 11, 16) else 18.0
                delta = -1.0 if draw < .08 else -0.5 if draw < .25 else 0.5 if draw > .9 else 0.0
                answers[question.key] = max(0.0, prescribed + delta)
        elif suffix == "dose_time": answers[question.key] = "07:35"
        elif suffix == "d_1_5": answers[question.key] = "21:30"
        elif suffix == "d_1_6": answers[question.key] = "21:50"
        elif suffix == "d_1_7": answers[question.key] = "20"
        elif suffix == "d_1_8": answers[question.key] = str(rng.choice((0, 0, 1, 1, 2)))
        elif suffix == "d_1_9": answers[question.key] = "06:45"
        elif suffix == "d_1_10": answers[question.key] = "8 h 55 min"
        elif suffix == "other_medication" and rng.random() < 0.08:
            answers[question.key] = "Paracétamol, dose habituelle"
    return answers


def _entry_counts(db, project):
    stage_ids = [stage.id for stage in project.stages]
    titles = {stage.id: (stage.name or {}).get("en", str(stage.id)) for stage in project.stages}
    grouped = defaultdict(Counter)
    entries = list(db.scalars(select(Entry).where(Entry.stage_id.in_(stage_ids))).all())
    for entry in entries:
        grouped[titles[entry.stage_id]][entry.author_role or "teacher"] += 1
    days = [entry.observed_on for entry in entries if entry.observed_on]
    return grouped, min(days) if days else None, max(days) if days else None


def create_demo(app):
    settings, rng = app.state.settings, random.Random(20261203)
    with app.state.sessionmaker() as db:
        if _project_rows(db):
            raise DemoError(f"Le projet « {PROJECT_FR} » existe déjà; création refusée.")
        owner = owner_email(db)
        if not owner:
            raise DemoError("Aucun propriétaire n'est configuré.")
        try:
            users = {email: _provision_account(db, email, name) for email, name, _role in PEOPLE}
            student = Student(name=STUDENT_NAME, class_label=STUDENT_CLASS, created_at=datetime(2026, 9, 1))
            db.add(student); db.flush()
            project = projects.create_project(db, names=PROJECT_NAMES, student_id=student.id,
                                              by_email=owner, start_date=PROJECT_START, end_date=PROJECT_END,
                                              public_holidays="lt")
            project.status = "running"
            project.final_thanks = labels("Merci pour ce trimestre.", "Ačiū už šį trimestrą.",
                                          "Thank you for this term.")
            for email, _name, role in PEOPLE:
                db.add(ProjectMember(project_id=project.id, email=email, role=role,
                                     is_admin=email == PROJECT_ADMIN, read_access=email in (PARENTS[0], READER),
                                     added_by=owner, added_at=datetime(2026, 9, 1)))
            subject_items = {email: _subject(db, names, index + 100)
                             for index, (email, names) in enumerate(DEMO_SUBJECTS.items())}
            for email, item in subject_items.items():
                db.add(ProjectTeacherSubject(project_id=project.id, email=email,
                                             subject_id=item.id, position=1))
            db.add(AccountPref(email=ANONYMOUS_TEACHER, anonymous_default=True))

            series = HolidaySeries(name=SERIES_NAME, created_at=datetime(2026, 9, 1)); db.add(series); db.flush()
            db.add(HolidayPeriod(series_id=series.id,
                                 name=labels("Vacances d'automne", "Rudens atostogos", "Autumn break"),
                                 start=date(2026, 10, 26), end=date(2026, 10, 30)))
            project.holiday_series_id = series.id
            db.add(Absence(start=date(2026, 11, 12), end=date(2026, 11, 12), category="maladie",
                           created_by=PARENTS[0], created_by_role="parent",
                           created_at=datetime(2026, 11, 11), student_id=student.id))

            stages = {
                "student": _stage(db, project, labels("Questionnaire élève quotidien",
                                  "Kasdienis mokinio klausimynas", "Daily student questionnaire"),
                                  P.DAILY, [STUDENT], True),
                "teacher": _stage(db, project, labels("Questionnaire enseignant par cours",
                                  "Mokytojo klausimynas po pamokos", "Teacher questionnaire per lesson"),
                                  P.CUSTOM, TEACHERS, True),
                # Daily: the workbook asks for the day, medication, sleep and appetite.
                "parent": _stage(db, project, labels("Questionnaire parent quotidien",
                                 "Kasdienis tėvų klausimynas", "Daily parent questionnaire"),
                                 P.DAILY, PARENTS, False),
            }
            questions = _build_questionnaires(db, project, stages)
            schedule_specs = ((TEACHERS[0], [0, 2, 4], "morning", None),
                              (TEACHERS[1], [1, 3], "exact", "11:10"),
                              (TEACHERS[2], [0, 3], "afternoon", None))
            for email, weekdays, mode, exact in schedule_specs:
                row, errors = S.save_schedule(db, stages["teacher"], email, subject_items[email].id,
                    {"weekdays": weekdays, "time_mode": mode, "exact_time": exact,
                     "reminder_delay": 1, "effective_from": PROJECT_START.isoformat()},
                    PROJECT_START, existing_stage=False, role="teacher")
                if errors or row is None:
                    raise DemoError(f"Horaire fictif invalide: {errors}")

            calendar = offdays.calendar_for(db, project)
            student_form = F.form_questions(db, stages["student"].id, role="student")
            for period in C.stage_periods(C.stage_dates(stages["student"])):
                day = period.start
                if day > TODAY or calendar.day_off(day, school_days_only=True) or rng.random() < .11: continue
                F.create_entry(db, C.stage_dates(stages["student"]), users[STUDENT].id, STUDENT, "student",
                               _answers("student", questions["student"], day, rng),
                               _at(day, 18, 5, settings.tz), settings.tz, student_form)
            parent_form = F.form_questions(db, stages["parent"].id, role="parent")
            for period in C.stage_periods(C.stage_dates(stages["parent"])):
                day = period.start
                if (day > TODAY or calendar.day_off(day, school_days_only=False)
                        or day in PARENT_MISSED_DAYS):
                    continue
                F.create_entry(db, C.stage_dates(stages["parent"]), users[PARENTS[0]].id, PARENTS[0], "parent",
                               _answers("parent", questions["parent"], day, rng),
                               _at(day, 20, 15, settings.tz), settings.tz, parent_form)
            teacher_form, marked = F.form_questions(db, stages["teacher"].id, role="teacher"), 0
            names = {email: name for email, name, _role in PEOPLE}
            for email, _weekdays, _mode, _exact in schedule_specs:
                sid = subject_items[email].id
                expected = S.expected_days(db, stages["teacher"], email, PROJECT_START, TODAY, sid)
                if expected:
                    event = expected[min(4, len(expected) - 1)]
                    _row, error = S.mark_no_lesson(db, stages["teacher"], email, event.day, sid,
                                                   event.day, role="teacher")
                    marked += error is None
                for event in expected:
                    if S.no_lesson_for(db, event) is not None or rng.random() < .14: continue
                    F.create_custom_entry(db, C.stage_dates(stages["teacher"]), users[email].id, email, "teacher",
                        _answers("teacher", questions["teacher"], event.day, rng,
                                 subject_id=sid, teacher_name=names[email]),
                        event.day, sid, _at(event.day, 15, 30, settings.tz), settings.tz, teacher_form)

            D.set_chart_policy(db, project.id, readers=True, teachers=True, parents=True, student=True)
            view = D.save_view(db, project.id, PROJECT_ADMIN, "Attention — comparaison des rôles",
                               {"view_as": "over_time", "compare": "role", "period": "all",
                                "step": "week", "measure": "average", "include_optional": "1"},
                               shared=True, is_default=True, admin=True)
            db.commit()
            grouped, first_day, last_day = _entry_counts(db, project)
            result = {"project_id": project.id, "student_id": student.id, "series_id": series.id,
                      "entries": sum(sum(c.values()) for c in grouped.values()), "accounts": len(PEOPLE),
                      "members": len(PEOPLE), "questions": sum(map(len, questions.values())),
                      "no_lessons": marked, "first_day": first_day, "last_day": last_day,
                      "view_id": view.id, "counts": grouped,
                      "url": settings.base_url.rstrip("/") + f"/admin/projects/{project.id}"}
        except Exception:
            db.rollback(); _delete_demo_data(db); db.commit(); raise
    _print_create_summary(result)
    return result


def _delete_demo_data(db):
    projects_ = _project_rows(db); project_ids = [row.id for row in projects_]
    student_ids = {row.student_id for row in projects_ if row.student_id is not None}
    stage_ids = list(db.scalars(select(Stage.id).where(Stage.campaign_id.in_(project_ids))).all()) if project_ids else []
    entry_ids = list(db.scalars(select(Entry.id).where(Entry.stage_id.in_(stage_ids))).all()) if stage_ids else []
    category_ids = list(db.scalars(select(QuestionCategory.id).where(
        QuestionCategory.project_id.in_(project_ids))).all()) if project_ids else []
    group_ids = list(db.scalars(select(QuestionGroup.id).where(
        QuestionGroup.category_id.in_(category_ids))).all()) if category_ids else []
    if entry_ids: db.execute(delete(NotifyLog).where(NotifyLog.entry_id.in_(entry_ids)))
    if project_ids:
        for model, column in ((NotifyLog, NotifyLog.project_id), (SentMail, SentMail.campaign_id),
                              (SavedChartView, SavedChartView.project_id), (ProjectChartAccess, ProjectChartAccess.project_id),
                              (ProjectNotifyRecipient, ProjectNotifyRecipient.project_id),
                              (ProjectDomainRule, ProjectDomainRule.project_id),
                              (ProjectTeacherSubject, ProjectTeacherSubject.project_id),
                              (CampaignReader, CampaignReader.campaign_id)):
            db.execute(delete(model).where(column.in_(project_ids)))
    if stage_ids:
        for model, column in ((NoLesson, NoLesson.stage_id), (ScheduleVersion, ScheduleVersion.stage_id),
                              (Entry, Entry.stage_id), (Question, Question.stage_id),
                              (StageGroup, StageGroup.stage_id), (StageCategory, StageCategory.stage_id),
                              (StageRespondent, StageRespondent.stage_id)):
            db.execute(delete(model).where(column.in_(stage_ids)))
        db.execute(delete(Stage).where(Stage.id.in_(stage_ids)))
    if group_ids: db.execute(delete(QuestionGroup).where(QuestionGroup.id.in_(group_ids)))
    if category_ids: db.execute(delete(QuestionCategory).where(QuestionCategory.id.in_(category_ids)))
    if project_ids:
        db.execute(delete(ProjectMember).where(ProjectMember.project_id.in_(project_ids)))
        db.execute(delete(Campaign).where(Campaign.id.in_(project_ids)))
    demo_students = list(db.scalars(select(Student).where(
        ((Student.name == STUDENT_NAME) & (Student.class_label == STUDENT_CLASS)) |
        ((Student.name == "Démo") & (Student.class_label == "Élève (5e)")))).all())
    student_ids.update(student.id for student in demo_students)
    for student_id in student_ids: db.execute(delete(Absence).where(Absence.student_id == student_id))
    db.flush()
    for student in demo_students:
        if not db.scalar(select(Campaign.id).where(Campaign.student_id == student.id).limit(1)): db.delete(student)
    for series in db.scalars(select(HolidaySeries).where(HolidaySeries.name.in_((
            SERIES_NAME, "Démo · Vacances scolaires 2026")))).all():
        if not db.scalar(select(Campaign.id).where(Campaign.holiday_series_id == series.id).limit(1)):
            db.execute(delete(HolidayPeriod).where(HolidayPeriod.series_id == series.id)); db.delete(series)
    removed_accounts = 0
    for email in sorted(EMAILS | LEGACY_EMAILS):
        if db.scalar(select(ProjectMember.email).where(ProjectMember.email == email).limit(1)): continue
        user = db.scalar(select(User).where(User.email == email))
        if user is not None and db.scalar(select(Entry.id).where(Entry.user_id == user.id).limit(1)): continue
        for model in (AccountPref, AccountSubject, Role, Administrator, CampaignReader):
            db.execute(delete(model).where(model.email == email))
        if user is not None: db.delete(user)
        account = db.scalar(select(Account).where(Account.email == email))
        if account is not None: db.delete(account); removed_accounts += 1
    db.flush()
    return {"projects": len(projects_), "accounts": removed_accounts,
            "entries": len(entry_ids), "students": len(demo_students)}


def delete_demo(app):
    with app.state.sessionmaker() as db:
        result = _delete_demo_data(db); db.commit()
    print("Deleted demo: " + " · ".join(f"{key}={value}" for key, value in result.items()))
    print(f"SUMMARY deleted_projects={result['projects']} deleted_entries={result['entries']} "
          f"deleted_accounts={result['accounts']}")
    return result


def _print_create_summary(result):
    print(f"Created « {PROJECT_FR} » (project #{result['project_id']})")
    for questionnaire, counts in result["counts"].items():
        print(f"- {questionnaire}: " + ", ".join(f"{r}={n}" for r, n in sorted(counts.items())))
    print(f"Date range: {result['first_day']} → {result['last_day']} · parent cadence: daily")
    print(f"URL: {result['url']}")
    print(f"SUMMARY project_id={result['project_id']} members={result['members']} "
          f"questions={result['questions']} entries={result['entries']} no_lessons={result['no_lessons']} "
          f"range={result['first_day']}..{result['last_day']}")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1 or argv[0] not in ("create", "delete"):
        print("Usage: python scripts/seed_demo.py create|delete", file=sys.stderr); return 2
    app = create_app(Settings.from_env().with_(scheduler_enabled=False))
    try:
        create_demo(app) if argv[0] == "create" else delete_demo(app)
    except DemoError as exc:
        print(f"ERROR: {exc}", file=sys.stderr); return 1
    finally:
        app.state.sessionmaker.kw["bind"].dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
