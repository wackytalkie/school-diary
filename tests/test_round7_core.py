"""Round-7 backend contracts: dates, personal schedules, reminders, links, nav and migration."""
from datetime import date, datetime

import pytest
from sqlalchemy import select

from app import campaigns as C
from app import charts
from app import fill
from app import lists
from app import migrate7
from app import nav
from app import qstore
from app import schedules as S
from app import scheduler
from app.db import (AccountPref, AccountSubject, HolidayPeriod, HolidaySeries, NoLesson,
                    ProjectMember, ProjectTeacherSubject, Question, ScheduleVersion, SentMail)
from tests.helpers5 import account, campaign, entry, opts


def _schedule(db, stage, email, subject_id, weekdays, today, **extra):
    values = {"weekdays": weekdays, "time_mode": "morning", "exact_time": "",
              "reminder_delay": 1, **extra}
    row, errors = S.save_schedule(db, stage, email, subject_id, values, today,
                                  existing_stage=False, role="teacher")
    assert errors == {}
    db.commit()
    return row


def _project_teacher(db, stage, email, subject_id):
    db.add(ProjectMember(project_id=stage.campaign_id, email=email, role="teacher",
                         added_by="test-fixture"))
    db.add(ProjectTeacherSubject(project_id=stage.campaign_id, email=email,
                                 subject_id=subject_id, position=1))
    db.flush()


def test_overlapping_stages_are_all_current_and_sorted_by_start(db):
    c, (later, earlier) = campaign(db, "Chevauchement", date(2026, 12, 1), [
        {"start": date(2026, 12, 10), "end": date(2026, 12, 20), "questions": [{"key": "later"}]},
        {"start": date(2026, 12, 5), "end": date(2026, 12, 15), "questions": [{"key": "earlier"}]},
    ])
    assert [x.stage.id for x in C.schedule(c)] == [earlier.id, later.id]
    assert [x.stage.id for x in C.current_stages(c, date(2026, 12, 12))] == [earlier.id, later.id]
    assert C.current_stage(c, date(2026, 12, 12)).stage.id == earlier.id


def test_teacher_subjects_are_admin_managed_and_ordered(db):
    email = "teacher@school.demo.edu"
    first, second = lists.items(db, lists.SUBJECT)[:2]
    with pytest.raises(PermissionError, match="admin_required"):
        S.set_teacher_subjects(db, email, [first.id], admin=False)
    rows = S.set_teacher_subjects(db, email, [second.id, first.id, second.id], admin=True)
    db.commit()
    assert [x.id for x in rows] == [second.id, first.id]
    assert S.teacher_subject_ids(db, email) == [second.id, first.id]


def test_custom_expected_days_skip_lt_holiday_and_project_holiday_series(db):
    account(db, "teacher@school.demo.edu", "Teacher")
    subject = lists.items(db, lists.SUBJECT)[0]
    S.set_teacher_subjects(db, "teacher@school.demo.edu", [subject.id], admin=True)
    series = HolidaySeries(name="Vacances")
    db.add(series)
    db.flush()
    series.periods.append(HolidayPeriod(name={"fr": "Vacances"}, start=date(2026, 2, 19),
                                        end=date(2026, 2, 19)))
    c, (stage,) = campaign(db, "Planning", date(2026, 2, 16), [{
        "start": date(2026, 2, 16), "end": date(2026, 3, 2), "per": "custom",
        "resp": ["teacher@school.demo.edu"], "questions": [{"key": "custom_holiday_mood"}],
    }])
    c.public_holidays = "lt"
    c.holiday_series_id = series.id
    stage.late_days = 3
    _project_teacher(db, stage, "teacher@school.demo.edu", subject.id)
    db.commit()
    _schedule(db, stage, "teacher@school.demo.edu", subject.id, [0, 3], date(2026, 2, 1))

    got = S.expected_days(db, stage, "teacher@school.demo.edu", date(2026, 2, 16), date(2026, 2, 26), subject.id)
    assert [x.day for x in got] == [date(2026, 2, 23), date(2026, 2, 26)]
    assert got[0].possible_until == date(2026, 2, 26)


def test_schedule_version_effective_today_keeps_past_expected_days(db):
    account(db, "teacher@school.demo.edu")
    subject = lists.items(db, lists.SUBJECT)[0]
    S.set_teacher_subjects(db, "teacher@school.demo.edu", [subject.id], admin=True)
    _c, (stage,) = campaign(db, "Versions", date(2026, 11, 30), [{
        "start": date(2026, 11, 30), "end": date(2026, 12, 20), "per": "custom",
        "resp": ["teacher@school.demo.edu"], "questions": [{"key": "v"}],
    }])
    _project_teacher(db, stage, "teacher@school.demo.edu", subject.id)
    _schedule(db, stage, "teacher@school.demo.edu", subject.id, [0], date(2026, 11, 1))
    before = [x.day for x in S.expected_days(db, stage, "teacher@school.demo.edu",
                                              date(2026, 11, 30), date(2026, 12, 6), subject.id)]
    row, errors = S.save_schedule(db, stage, "teacher@school.demo.edu", subject.id,
                                  {"weekdays": [1], "time_mode": "afternoon", "reminder_delay": 2,
                                   "effective_from": "2026-12-07"}, date(2026, 12, 7), role="teacher")
    assert errors == {} and row.effective_from == date(2026, 12, 7)
    db.commit()
    after = [x.day for x in S.expected_days(db, stage, "teacher@school.demo.edu",
                                             date(2026, 11, 30), date(2026, 12, 13), subject.id)]
    assert before == [date(2026, 11, 30)]
    assert after == [date(2026, 11, 30), date(2026, 12, 8)]
    assert len(db.scalars(select(ScheduleVersion).where(ScheduleVersion.stage_id == stage.id)).all()) == 2


def test_no_lesson_and_fill_overview_contract(db, settings):
    user = account(db, "teacher@school.demo.edu")
    subject = lists.items(db, lists.SUBJECT)[0]
    S.set_teacher_subjects(db, "teacher@school.demo.edu", [subject.id], admin=True)
    _c, (stage,) = campaign(db, "Cours", date(2026, 12, 7), [{
        "start": date(2026, 12, 7), "end": date(2026, 12, 11), "per": "custom", "late_days": 3,
        "resp": ["teacher@school.demo.edu"], "questions": [{"key": "x"}],
    }])
    _project_teacher(db, stage, "teacher@school.demo.edu", subject.id)
    _schedule(db, stage, "teacher@school.demo.edu", subject.id, [0], date(2026, 12, 1))
    vm = fill.fill_overview(db, "teacher@school.demo.edu", "teacher", date(2026, 12, 8), settings.tz)
    assert vm["open_count"] == 1
    row = vm["cards"][0]["rows"][0]
    assert row["date"] == date(2026, 12, 7) and row["state"] == "late" and row["mark_no_lesson"]
    marked, error = S.mark_no_lesson(db, stage, "teacher@school.demo.edu", row["date"], subject.id,
                                     date(2026, 12, 8), role="teacher")
    assert error is None and marked is not None
    db.commit()
    vm = fill.fill_overview(db, "teacher@school.demo.edu", "teacher", date(2026, 12, 8), settings.tz)
    assert vm["open_count"] == 0 and vm["cards"][0]["rows"][0]["undo_no_lesson"]
    assert S.completion(db, stage, "teacher@school.demo.edu", date(2026, 12, 8), subject.id) == (0, 0)
    assert S.unmark_no_lesson(db, stage, "teacher@school.demo.edu", date(2026, 12, 7), subject.id,
                              date(2026, 12, 8), role="teacher") is None
    db.commit()
    assert db.scalar(select(NoLesson)) is None
    nc = nav.nav_context(db, email="teacher@school.demo.edu", role="teacher", today=date(2026, 12, 8), tz=settings.tz)
    assert nc["show_fill"] and nc["fill_count"] == 1 and not nc["zone_split"]


def test_custom_reminders_aggregate_and_stop_at_max(db, app):
    account(db, "teacher@school.demo.edu", "Sam", lang="fr")
    subject = lists.items(db, lists.SUBJECT)[0]
    S.set_teacher_subjects(db, "teacher@school.demo.edu", [subject.id], admin=True)
    c, (stage,) = campaign(db, "Planning", date(2026, 12, 7), [{
        "start": date(2026, 12, 7), "end": date(2026, 12, 18), "per": "custom",
        "late_days": 5, "max_reminders": 2, "resp": ["teacher@school.demo.edu"],
        "questions": [{"key": "r"}],
    }])
    c.status = "running"
    _project_teacher(db, stage, "teacher@school.demo.edu", subject.id)
    _schedule(db, stage, "teacher@school.demo.edu", subject.id, [0, 1], date(2026, 12, 1))
    sent = []
    settings = app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="d@example.org")
    env = scheduler.SchedEnv(settings, app.state.translations, lambda _s, m: sent.append(m), lambda: "Élève")

    first = scheduler.run_due(db, datetime(2026, 12, 9, 10, 0), env)  # Wed 12:00 Vilnius
    reminders = [x for x in first if x["kind"] == scheduler.REMINDER]
    assert len(reminders) == 1
    message = next(m for m in sent if "jour" in m["Subject"].lower())
    text = message.get_body(("plain",)).get_content()
    assert "07.12" in text and "08.12" in text and lists.label(subject, "fr") in text
    second = scheduler.run_due(db, datetime(2026, 12, 10, 10, 0), env)
    assert len([x for x in second if x["kind"] == scheduler.REMINDER]) == 1
    third = scheduler.run_due(db, datetime(2026, 12, 11, 10, 0), env)
    assert [x for x in third if x["kind"] == scheduler.REMINDER] == []
    assert db.scalar(select(SentMail).where(SentMail.email == "teacher@school.demo.edu", SentMail.kind == "reminder"))


def test_indicator_candidates_include_incompatible_reasons_and_save_validation(db):
    c, (a, b) = campaign(db, "Indicateurs", date(2026, 12, 1), [
        {"start": date(2026, 12, 1), "end": date(2026, 12, 7), "questions": [
            {"key": "scale5", "min": 1, "max": 5},
            {"key": "choice_ab", "type": "choice", "options": opts("a", "b")}]},
        {"start": date(2026, 12, 8), "end": date(2026, 12, 14), "questions": [
            {"key": "scale10", "min": 1, "max": 10},
            {"key": "choice_ac", "type": "choice", "options": opts("a", "c")}]},
    ])
    qs = {q.key: q for q in db.scalars(select(Question)).all()}
    groups = C.indicator_candidates(db, qs["scale5"], "fr")
    item = next(i for g in groups for i in g["items"] if i["question"].key == "scale10")
    assert not item["compatible"] and item["reason_code"] == "other_scale"
    groups = C.indicator_candidates(db, qs["choice_ab"], "fr")
    item = next(i for g in groups for i in g["items"] if i["question"].key == "choice_ac")
    assert item["reason_code"] == "other_options"
    assert C.validate_indicator_save(db, qs["scale5"], {"min": 1, "max": 5}, qs["scale10"].id) == {
        "max": "other_scale", "indicator_id": "other_scale"}


def test_question_scale_changes_only_before_it_has_answers(db):
    account(db, "teacher@school.demo.edu")
    _c, (stage,) = campaign(db, "Questions", date(2026, 12, 1), [{
        "start": date(2026, 12, 1), "end": date(2026, 12, 14), "resp": ["teacher@school.demo.edu"],
        "questions": [{"key": "editable_scale", "min": 1, "max": 5}],
    }])
    question = db.scalar(select(Question).where(Question.key == "editable_scale"))
    form = {"label_fr": ["Échelle"], "min": ["0"], "max": ["6"]}
    _values, _options, errors, data = qstore.parse_question_form(form, "scale", question, set())
    assert errors == {} and (data["min"], data["max"]) == (0, 6)
    qstore.apply(question, data)
    db.commit()
    entry(db, "teacher@school.demo.edu", stage, "2026-W49", {"editable_scale": 3})
    _values, _options, errors, data = qstore.parse_question_form(
        {"label_fr": ["Échelle"], "min": ["1"], "max": ["5"]}, "scale", question, set())
    assert errors == {} and "min" not in data and (question.min, question.max) == (0, 6)


def test_mobile_period_rows_are_template_ready():
    chart = {"kind": "line", "thead": ["Période", "Moyenne", "Min", "Max", "Réponses"],
             "rows": [["S49", "3,5", 2, 5, 12]], "roles": ["teacher"],
             "legend": [{"label": "Enseignants"}]}
    assert charts.mobile_period_rows(chart) == [{"period": "S49", "series": [
        {"label": "Enseignants", "value": "3,5", "n": 12}]}]


def test_round7_migration_materialises_old_starts_and_default_subject_once(db):
    subject = lists.items(db, lists.SUBJECT)[1]
    c, (s1, s2) = campaign(db, "Ancienne", date(2026, 12, 1), [
        {"end": date(2026, 12, 7), "questions": [{"key": "old1"}]},
        {"end": date(2026, 12, 14), "questions": [{"key": "old2"}]},
    ])
    s1.start_date = s2.start_date = None
    db.add(AccountPref(email="teacher@school.demo.edu", default_subject_id=subject.id, anonymous_default=False))
    db.commit()
    first = migrate7.migrate(db)
    db.commit()
    assert first == {"starts_materialised": 2, "subjects_migrated": 1}
    assert (s1.start_date, s2.start_date) == (date(2026, 12, 1), date(2026, 12, 8))
    assert [(x.subject_id, x.position) for x in db.scalars(select(AccountSubject)).all()] == [(subject.id, 1)]
    second = migrate7.migrate(db)
    db.commit()
    assert second == {"starts_materialised": 0, "subjects_migrated": 0}
