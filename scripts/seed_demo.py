#!/usr/bin/env python3
"""Create or delete one realistic, entirely fictional demonstration project.

Run inside the application container::

    python scripts/seed_demo.py create
    python scripts/seed_demo.py delete

The creator is the configured database owner.  Existing projects are never
modified, and creation refuses when the demo project already exists.
"""
from __future__ import annotations

import random
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from baltcore_auth import Account  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import access, campaigns as C, charts7 as D, fill as F, holidays as H, lists as L  # noqa: E402
from app import offdays, periods as P, projects, roles, schedules as S  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import (Absence, AccountPref, AccountSubject, Administrator, Campaign, CampaignReader, Entry,
                    HolidayPeriod, HolidaySeries, NoLesson, NotifyLog, ProjectChartAccess, ProjectDomainRule,
                    ProjectMember, ProjectNotifyRecipient, ProjectTeacherSubject, Question, Role, SavedChartView,
                    ScheduleVersion, SentMail, Stage, StageRespondent, Student, User)  # noqa: E402
from app.main import create_app  # noqa: E402
from app.migrate7b import owner_email  # noqa: E402


TODAY = date(2026, 12, 2)
PROJECT_START = date(2026, 9, 14)
PROJECT_FR = "Démo — 1er trimestre"
PROJECT_NAMES = {"fr": PROJECT_FR, "lt": "Demonstracija — I trimestras", "en": "Demo — first term"}
STUDENT_NAME = "Démo"
STUDENT_CLASS = "Élève (5e)"
SERIES_NAME = "Démo · Vacances scolaires 2026"

PEOPLE = (
    ("alice.maths@example.org", "Alice Mercier", "teacher"),
    ("benoit.francais@example.org", "Benoît Laurent", "teacher"),
    ("clara.histoire@example.org", "Clara Dubois", "teacher"),
    ("david.anglais@example.org", "David Morel", "teacher"),
    ("elise.physique@example.org", "Élise Bernard", "teacher"),
    ("parent.un@example.org", "Camille Martin", "parent"),
    ("parent.deux@example.org", "Morgan Martin", "parent"),
    ("eleve.demo@example.org", "Élève Démo", "student"),
    ("lecteur.demo@example.org", "Lecteur Démo", "reader"),
)
EMAILS = {email for email, _name, _role in PEOPLE}
TEACHERS = [email for email, _name, role in PEOPLE if role == "teacher"]
PARENTS = [email for email, _name, role in PEOPLE if role == "parent"]
STUDENT = "eleve.demo@example.org"
READER = "lecteur.demo@example.org"
PROJECT_ADMIN = TEACHERS[-1]
ANONYMOUS_TEACHER = TEACHERS[1]

SUBJECTS_BY_TEACHER = {
    TEACHERS[0]: ("Mathématiques",),
    TEACHERS[1]: ("Français",),
    TEACHERS[2]: ("Histoire-géographie",),
    TEACHERS[3]: ("Anglais", "Français"),
    TEACHERS[4]: ("Physique-chimie",),
}


class DemoError(RuntimeError):
    pass


def _labels(fr: str, lt: str = "", en: str = "") -> dict[str, str]:
    return {"fr": fr, "lt": lt, "en": en}


def _project_rows(db) -> list[Campaign]:
    return [row for row in db.scalars(select(Campaign).order_by(Campaign.id)).all()
            if (row.name or {}).get("fr") == PROJECT_FR]


def _provision_account(db, email: str, name: str) -> User:
    """Create the active, passwordless account shape used after a successful login."""
    account = Account(email=email, name=name, lang="fr", status="active", blocked=False,
                      password_hash=None, created_at=datetime(2026, 9, 1))
    user = User(email=email, name=name, first_seen=datetime(2026, 9, 1), last_seen=datetime(2026, 9, 1))
    db.add_all([account, user])
    db.flush()
    return user


def _stage(db, project: Campaign, name: str, start: date, end: date, periodicity: str,
           respondents: list[str], *, late_days: int = 3) -> Stage:
    return C.create_stage(db, project, {
        "name": _labels(name),
        "instruction": _labels("Répondez à partir de ce que vous avez observé."),
        "thanks": _labels("Merci pour votre réponse."),
        "start_date": start,
        "end_date": end,
        "periodicity": periodicity,
        "school_days_only": True,
        "reminders_on": True,
        "late_days": late_days,
        "max_reminders": 2,
        "respondents": respondents,
    })


def _question(db, stage: Stage, key: str, qtype: str, label: str, roles_: list[str], *,
              required: bool = True, options: list[tuple[str, str]] | None = None) -> Question:
    data = {"key": key, "required": required, "labels": _labels(label), "roles": roles_}
    if qtype == "scale":
        data.update(min=1, max=5, min_label=_labels("Faible"), max_label=_labels("Élevé"))
    elif qtype == "choice":
        data["options"] = [{"id": oid, "label": _labels(text), "hidden": False}
                           for oid, text in (options or [])]
    return C.create_question(db, stage, qtype, data)


def _autumn_dates_from_app(db) -> tuple[date, date, bool]:
    """Reuse a 2026 autumn-school-break range already entered in the app."""
    lo, hi = date(2026, 9, 15), date(2026, 11, 30)
    for period in db.scalars(select(HolidayPeriod).where(
            HolidayPeriod.start >= lo, HolidayPeriod.start <= hi).order_by(HolidayPeriod.start)).all():
        text = " ".join(str(v) for v in (period.name or {}).values()).lower()
        if any(word in text for word in ("automne", "autumn", "rudens")):
            return period.start, period.end, True
    return date(2026, 10, 26), date(2026, 10, 30), False


def _score(day: date, *, subject: str = "", rng: random.Random, home: bool = False) -> int:
    progress = (day - PROJECT_START).days / max(1, (TODAY - PROJECT_START).days)
    value = 2.45 + 1.45 * progress + rng.uniform(-0.45, 0.45)
    if day.weekday() == 1:
        value -= 0.45
    if subject == "Mathématiques":
        value -= 0.45
    elif subject == "Anglais":
        value += 0.4
    if date(2026, 10, 8) <= day <= date(2026, 10, 13):
        value -= 0.55
    if date(2026, 11, 2) <= day <= date(2026, 11, 6):
        value -= 0.7
    if date(2026, 11, 13) <= day <= date(2026, 11, 17):
        value -= 0.45
    if home:
        value += 0.15
    return max(1, min(5, int(round(value))))


def _at(day: date, hour: int, tz) -> datetime:
    return P.at_local(day, time(hour, 20), tz)


def _entry_counts(db, project: Campaign) -> tuple[dict[str, Counter], date | None, date | None]:
    stage_ids = [s.id for s in project.stages]
    titles = {s.id: (s.name or {}).get("fr", str(s.id)) for s in project.stages}
    grouped: dict[str, Counter] = defaultdict(Counter)
    rows = list(db.scalars(select(Entry).where(Entry.stage_id.in_(stage_ids))).all())
    for row in rows:
        grouped[titles[row.stage_id]][row.author_role or "teacher"] += 1
    days = [row.observed_on for row in rows if row.observed_on]
    return grouped, min(days) if days else None, max(days) if days else None


def create_demo(app) -> dict:
    settings = app.state.settings
    rng = random.Random(20261202)
    with app.state.sessionmaker() as db:
        if _project_rows(db):
            raise DemoError(f"Le projet « {PROJECT_FR} » existe déjà; création refusée.")
        owner = owner_email(db)
        if not owner:
            raise DemoError("Aucun propriétaire n'est configuré dans la base.")

        collisions = [email for email in EMAILS if db.scalar(select(Account).where(Account.email == email))
                      or db.scalar(select(User).where(User.email == email))]
        if collisions:
            raise DemoError("Comptes de démonstration déjà présents: " + ", ".join(sorted(collisions)))
        if any(x.name == SERIES_NAME for x in db.scalars(select(HolidaySeries)).all()):
            raise DemoError(f"La série « {SERIES_NAME} » existe déjà; lancez delete avant create.")
        if db.scalar(select(Student).where(Student.name == STUDENT_NAME,
                                           Student.class_label == STUDENT_CLASS)):
            raise DemoError("La fiche élève de démonstration existe déjà; lancez delete avant create.")

        student = access.create_student(db, STUDENT_NAME, STUDENT_CLASS, owner)
        project = projects.create_project(db, names=PROJECT_NAMES, student_id=student.id,
                                          by_email=owner, start_date=PROJECT_START,
                                          public_holidays="lt")
        db.commit()

        try:
            autumn_start, autumn_end, reused_dates = _autumn_dates_from_app(db)
            series, errors = H.create_series(db, SERIES_NAME)
            if errors or series is None:
                raise DemoError(f"Impossible de créer la série de vacances: {errors}")
            H.add_period(db, series, {"name": _labels("Vacances d’automne (démo)", "Rudens atostogos",
                                                       "Autumn break"),
                                      "start": autumn_start, "end": autumn_end})
            C.update_campaign(db, project, {"name": PROJECT_NAMES, "start_date": PROJECT_START,
                                            "public_holidays": "lt", "holiday_series_id": series.id})

            users = {email: _provision_account(db, email, name) for email, name, _role in PEOPLE}
            for email, _name, role_ in PEOPLE:
                access.add_member(db, project.id, email, role_, owner,
                                  is_admin=email == PROJECT_ADMIN,
                                  read_access=email in (PARENTS[0], READER),
                                  allow_reserved_demo=True)

            subject_items = {L.label(item, "fr"): item for item in L.items(db, L.SUBJECT)}
            missing = sorted({name for names in SUBJECTS_BY_TEACHER.values() for name in names} - set(subject_items))
            if missing:
                raise DemoError("Matières absentes des listes: " + ", ".join(missing))
            for email, names in SUBJECTS_BY_TEACHER.items():
                access.set_teacher_subjects(db, project.id, email,
                                            [subject_items[name].id for name in names], owner)
            roles.set_prefs(db, ANONYMOUS_TEACHER, None, True)

            all_respondents = TEACHERS + PARENTS + [STUDENT]
            initial = _stage(db, project, "Observation initiale", PROJECT_START, date(2026, 9, 18),
                             P.ONCE, all_respondents)
            course = _stage(db, project, "Suivi par cours", PROJECT_START, TODAY,
                            P.CUSTOM, TEACHERS, late_days=5)
            weekly = _stage(db, project, "Suivi hebdomadaire des parents", PROJECT_START, TODAY,
                            P.WEEKLY, PARENTS)
            self_eval = _stage(db, project, "Auto-évaluation", PROJECT_START, TODAY,
                               P.DAILY, [STUDENT])

            _question(db, initial, "demo_initial_bien_etre", "scale", "Bien-être général",
                      ["teacher", "parent", "student"])
            _question(db, initial, "demo_initial_situation", "choice", "Situation observée",
                      ["teacher", "parent", "student"],
                      options=[("calme", "Calme"), ("variable", "Variable"), ("difficile", "Difficile")])

            concentration = _question(db, course, "demo_cours_concentration", "scale", "Concentration",
                                      ["teacher"])
            _question(db, course, "demo_cours_participation", "scale", "Participation", ["teacher"])
            _question(db, course, "demo_cours_devoirs", "yesno", "Devoirs faits", ["teacher"])
            _question(db, course, "demo_cours_comportement", "choice", "Comportement", ["teacher"],
                      options=[("positif", "Positif"), ("variable", "Variable"), ("difficile", "Difficile")])
            _question(db, course, "demo_cours_moment", "moment", "Moment de la journée", ["teacher"])

            home_mood = _question(db, weekly, "demo_parent_humeur", "scale", "Humeur à la maison", ["parent"])
            _question(db, weekly, "demo_parent_sommeil", "scale", "Sommeil", ["parent"])
            _question(db, weekly, "demo_parent_devoirs", "yesno", "Devoirs à la maison", ["parent"])
            _question(db, weekly, "demo_parent_ambiance", "choice", "Ambiance de la semaine", ["parent"],
                      options=[("sereine", "Sereine"), ("variable", "Variable"), ("tendue", "Tendue")])

            student_mood = _question(db, self_eval, "demo_eleve_humeur", "scale", "Mon humeur", ["student"])
            student_concentration = _question(db, self_eval, "demo_eleve_concentration", "scale",
                                              "Ma concentration", ["student"])
            _question(db, self_eval, "demo_eleve_devoirs", "yesno", "J’ai fait mes devoirs", ["student"])
            if C.link_indicator(db, student_concentration, concentration):
                raise DemoError("Impossible de lier l'indicateur Concentration.")
            if C.link_indicator(db, student_mood, home_mood):
                raise DemoError("Impossible de lier l'indicateur Humeur.")

            schedule_specs = [
                (TEACHERS[0], "Mathématiques", [0, 1, 3], "exact", "10:15", 1),
                (TEACHERS[1], "Français", [1, 4], "morning", None, 1),
                (TEACHERS[2], "Histoire-géographie", [2], "afternoon", None, 2),
                (TEACHERS[3], "Anglais", [0, 3], "exact", "14:10", 1),
                (TEACHERS[3], "Français", [2], "morning", None, 2),
                (TEACHERS[4], "Physique-chimie", [1, 4], "evening", None, 1),
            ]
            for email, subject, weekdays, mode, exact, delay in schedule_specs:
                _version, schedule_errors = S.save_schedule(
                    db, course, email, subject_items[subject].id,
                    {"weekdays": weekdays, "time_mode": mode, "exact_time": exact,
                     "reminder_delay": delay}, PROJECT_START, role="teacher")
                if schedule_errors:
                    raise DemoError(f"Horaire invalide pour {email}/{subject}: {schedule_errors}")
            _version, schedule_errors = S.save_schedule(
                db, course, TEACHERS[0], subject_items["Mathématiques"].id,
                {"weekdays": [0, 2, 3], "time_mode": "exact", "exact_time": "11:10",
                 "reminder_delay": 1, "effective_from": "2026-11-02"},
                date(2026, 11, 2), role="teacher")
            if schedule_errors:
                raise DemoError(f"Changement d'horaire invalide: {schedule_errors}")

            H.add_absence(db, {"start": date(2026, 10, 6), "end": date(2026, 10, 7),
                               "category": "maladie"}, owner, "admin",
                          now=datetime(2026, 10, 6, 7, 30), student_id=student.id)
            H.add_absence(db, {"start": date(2026, 11, 12), "end": date(2026, 11, 12),
                               "category": "famille"}, owner, "admin",
                          now=datetime(2026, 11, 10, 16, 0), student_id=student.id)

            errors = C.set_final_thanks(db, project, {
                "final_fr": ["Merci d’avoir participé à cette démonstration."],
                "final_lt": ["Ačiū, kad dalyvavote demonstracijoje."],
                "final_en": ["Thank you for taking part in this demo."],
            })
            if errors:
                raise DemoError(f"Remerciements invalides: {errors}")
            problems = C.schedule_campaign(db, project, PROJECT_START)
            if problems:
                raise DemoError(f"Le projet de démonstration ne peut pas être planifié: {problems}")
            db.commit()

            initial_qs = F.form_questions(db, initial.id)
            initial_roles = {email: role_ for email, _name, role_ in PEOPLE}
            for index, email in enumerate(all_respondents):
                role_ = initial_roles[email]
                day = PROJECT_START + timedelta(days=index % 5)
                F.create_entry(db, C.stage_dates(initial), users[email].id, email, role_, {
                    "demo_initial_bien_etre": 2 + (index % 3),
                    "demo_initial_situation": ("variable", "calme", "difficile")[index % 3],
                }, _at(day, 18, settings.tz), settings.tz, initial_qs)

            moment_items = L.items(db, L.MOMENT, include_hidden=False)
            if not moment_items:
                raise DemoError("Aucun moment de la journée n'est configuré.")
            marked = 0
            course_qs = F.form_questions(db, course.id, role="teacher")
            for row_index, (email, subject, _weekdays, _mode, _exact, _delay) in enumerate(schedule_specs):
                sid = subject_items[subject].id
                expected = S.expected_days(db, course, email, PROJECT_START, TODAY, sid)
                if row_index < 4 and len(expected) > 5:
                    picked = expected[3 + row_index]
                    _mark, error = S.mark_no_lesson(db, course, email, picked.day, sid, picked.day,
                                                    role="teacher")
                    if error:
                        raise DemoError(f"Pas de cours impossible: {error}")
                    marked += 1
                for expected_day in expected:
                    if S.no_lesson_for(db, expected_day) is not None or rng.random() < 0.10:
                        continue
                    value = _score(expected_day.day, subject=subject, rng=rng)
                    participation = max(1, min(5, value + rng.choice([-1, 0, 0, 1])))
                    behaviour = "positif" if value >= 4 else "variable" if value >= 2 else "difficile"
                    F.create_custom_entry(
                        db, C.stage_dates(course), users[email].id, email, "teacher",
                        {"demo_cours_concentration": value,
                         "demo_cours_participation": participation,
                         "demo_cours_devoirs": rng.random() < (0.62 + 0.07 * value),
                         "demo_cours_comportement": behaviour,
                         "demo_cours_moment": moment_items[row_index % len(moment_items)].id},
                        expected_day.day, sid, _at(expected_day.day, 17, settings.tz), settings.tz, course_qs)

            weekly_qs = F.form_questions(db, weekly.id, role="parent")
            for period in C.stage_periods(C.stage_dates(weekly)):
                if period.start == date(2026, 10, 12):
                    continue  # deliberately one fully unanswered parent week
                answer_day = min(period.end, period.start + timedelta(days=4))
                for parent_index, email in enumerate(PARENTS):
                    mood = _score(answer_day, rng=rng, home=True)
                    sleep = max(1, min(5, mood + rng.choice([-1, 0, 0, 1])))
                    F.create_entry(db, C.stage_dates(weekly), users[email].id, email, "parent", {
                        "demo_parent_humeur": mood,
                        "demo_parent_sommeil": sleep,
                        "demo_parent_devoirs": rng.random() < 0.78,
                        "demo_parent_ambiance": "sereine" if mood >= 4 else "variable" if mood >= 2 else "tendue",
                    }, _at(answer_day, 20 + parent_index, settings.tz), settings.tz, weekly_qs)

            self_qs = F.form_questions(db, self_eval.id, role="student")
            calendar = offdays.calendar_for(db, project)
            for period in C.stage_periods(C.stage_dates(self_eval)):
                day = period.start
                if not S.is_school_day(calendar, day) or rng.random() < 0.10:
                    continue
                mood = _score(day, rng=rng)
                focus = _score(day, subject="Mathématiques" if day.weekday() == 1 else "", rng=rng)
                F.create_entry(db, C.stage_dates(self_eval), users[STUDENT].id, STUDENT, "student", {
                    "demo_eleve_humeur": mood,
                    "demo_eleve_concentration": focus,
                    "demo_eleve_devoirs": rng.random() < (0.58 + 0.08 * focus),
                }, _at(day, 18, settings.tz), settings.tz, self_qs)

            D.set_chart_policy(db, project.id, readers=True, teachers=True, parents=False, student=False)
            view = D.save_view(db, project.id, PROJECT_ADMIN, "Concentration par matière",
                               {"view_as": "over_time", "compare": "subject", "period": "all",
                                "step": "week", "measure": "average", "include_optional": "1"},
                               shared=True, is_default=True, admin=True)
            db.commit()

            grouped, first_day, last_day = _entry_counts(db, project)
            entry_total = sum(sum(counter.values()) for counter in grouped.values())
            result = {
                "project_id": project.id, "student_id": student.id, "series_id": series.id,
                "entries": entry_total, "accounts": len(PEOPLE), "members": len(PEOPLE),
                "no_lessons": marked, "first_day": first_day, "last_day": last_day,
                "view_id": view.id, "holiday_dates_reused": reused_dates, "counts": grouped,
                "url": settings.base_url.rstrip("/") + f"/admin/campaigns/{project.id}",
            }
        except Exception:
            db.rollback()
            _delete_demo_data(db)
            db.commit()
            raise

    _print_create_summary(result)
    return result


def _delete_demo_data(db) -> dict:
    projects_ = _project_rows(db)
    project_ids = [row.id for row in projects_]
    student_ids = {row.student_id for row in projects_ if row.student_id is not None}
    stage_ids = list(db.scalars(select(Stage.id).where(Stage.campaign_id.in_(project_ids))).all()) if project_ids else []
    entry_ids = list(db.scalars(select(Entry.id).where(Entry.stage_id.in_(stage_ids))).all()) if stage_ids else []

    if entry_ids:
        db.execute(delete(NotifyLog).where(NotifyLog.entry_id.in_(entry_ids)))
    if project_ids:
        db.execute(delete(NotifyLog).where(NotifyLog.project_id.in_(project_ids)))
        db.execute(delete(SentMail).where(SentMail.campaign_id.in_(project_ids)))
        db.execute(delete(SavedChartView).where(SavedChartView.project_id.in_(project_ids)))
        db.execute(delete(ProjectChartAccess).where(ProjectChartAccess.project_id.in_(project_ids)))
        db.execute(delete(ProjectNotifyRecipient).where(ProjectNotifyRecipient.project_id.in_(project_ids)))
        db.execute(delete(ProjectDomainRule).where(ProjectDomainRule.project_id.in_(project_ids)))
        db.execute(delete(ProjectTeacherSubject).where(ProjectTeacherSubject.project_id.in_(project_ids)))
        db.execute(delete(CampaignReader).where(CampaignReader.campaign_id.in_(project_ids)))
    if stage_ids:
        db.execute(delete(NoLesson).where(NoLesson.stage_id.in_(stage_ids)))
        db.execute(delete(ScheduleVersion).where(ScheduleVersion.stage_id.in_(stage_ids)))
        db.execute(delete(Entry).where(Entry.stage_id.in_(stage_ids)))
        db.execute(delete(Question).where(Question.stage_id.in_(stage_ids)))
        db.execute(delete(StageRespondent).where(StageRespondent.stage_id.in_(stage_ids)))
        db.execute(delete(Stage).where(Stage.id.in_(stage_ids)))
    if project_ids:
        db.execute(delete(ProjectMember).where(ProjectMember.project_id.in_(project_ids)))
        db.execute(delete(Campaign).where(Campaign.id.in_(project_ids)))

    demo_students = list(db.scalars(select(Student).where(
        Student.name == STUDENT_NAME, Student.class_label == STUDENT_CLASS)).all())
    student_ids.update(x.id for x in demo_students)
    absence_specs = ((date(2026, 10, 6), date(2026, 10, 7), "maladie"),
                     (date(2026, 11, 12), date(2026, 11, 12), "famille"))
    for sid in student_ids:
        for start, end, category in absence_specs:
            db.execute(delete(Absence).where(Absence.student_id == sid, Absence.start == start,
                                             Absence.end == end, Absence.category == category))
    db.flush()
    for student in demo_students:
        if not db.scalar(select(Campaign.id).where(Campaign.student_id == student.id).limit(1)):
            db.delete(student)

    for series in db.scalars(select(HolidaySeries).where(HolidaySeries.name == SERIES_NAME)).all():
        if not db.scalar(select(Campaign.id).where(Campaign.holiday_series_id == series.id).limit(1)):
            db.execute(delete(HolidayPeriod).where(HolidayPeriod.series_id == series.id))
            db.delete(series)

    removed_accounts = 0
    for email in sorted(EMAILS):
        if db.scalar(select(ProjectMember.email).where(ProjectMember.email == email).limit(1)):
            continue
        user = db.scalar(select(User).where(User.email == email))
        if user is not None and db.scalar(select(Entry.id).where(Entry.user_id == user.id).limit(1)):
            continue
        db.execute(delete(AccountPref).where(AccountPref.email == email))
        db.execute(delete(AccountSubject).where(AccountSubject.email == email))
        db.execute(delete(Role).where(Role.email == email))
        db.execute(delete(Administrator).where(Administrator.email == email))
        db.execute(delete(CampaignReader).where(CampaignReader.email == email))
        if user is not None:
            db.delete(user)
        account = db.scalar(select(Account).where(Account.email == email))
        if account is not None:
            db.delete(account)
            removed_accounts += 1
    db.flush()
    return {"projects": len(projects_), "accounts": removed_accounts,
            "entries": len(entry_ids), "students": len(demo_students)}


def delete_demo(app) -> dict:
    with app.state.sessionmaker() as db:
        result = _delete_demo_data(db)
        db.commit()
    print("Deleted demo: " + " · ".join(f"{key}={value}" for key, value in result.items()))
    print(f"SUMMARY deleted_projects={result['projects']} deleted_entries={result['entries']} "
          f"deleted_accounts={result['accounts']}")
    return result


def _print_create_summary(result: dict) -> None:
    print(f"Created « {PROJECT_FR} » (project #{result['project_id']})")
    for questionnaire, counts in result["counts"].items():
        details = ", ".join(f"{role}={count}" for role, count in sorted(counts.items()))
        print(f"- {questionnaire}: {details} (total={sum(counts.values())})")
    source = "existing app dates" if result["holiday_dates_reused"] else "fictional fallback dates"
    print(f"Date range: {result['first_day']} → {result['last_day']} · autumn break: {source}")
    print(f"URL: {result['url']}")
    print(f"SUMMARY project_id={result['project_id']} members={result['members']} "
          f"entries={result['entries']} no_lessons={result['no_lessons']} "
          f"range={result['first_day']}..{result['last_day']}")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1 or argv[0] not in ("create", "delete"):
        print("Usage: python scripts/seed_demo.py create|delete", file=sys.stderr)
        return 2
    settings = Settings.from_env().with_(scheduler_enabled=False)
    app = create_app(settings)
    try:
        create_demo(app) if argv[0] == "create" else delete_demo(app)
    except DemoError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        app.state.sessionmaker.kw["bind"].dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
