"""Round-7 Dynamics regressions; every test fails on the pre-R7d base."""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import access, charts7 as D
from app.db import (AccountPref, Entry, HolidayPeriod, HolidaySeries, ProjectMember, ProjectTeacherSubject,
                    SavedChartView, Student, User)
from tests.admin5_fixtures import KID, JORDAN, SAM, MORGAN, post, role_clients, world  # noqa: F401
from tests.conftest import ADMIN
from tests.helpers5 import campaign


class Params(dict):
    def getlist(self, key):
        value = self.get(key, [])
        return value if isinstance(value, list) else [value]


def rec(day: date, value=4, *, role="teacher", series="Alice", subject=1,
        question="i:1", kind="scale") -> D.AnswerRecord:
    return D.AnswerRecord(1, day, 1, "Q1", 1, question, "Mood", kind, value, role,
                          series.lower(), f"email:{series.lower()}", series, False,
                          subject, "Maths", False, None, "Morning", day.weekday(), False)


def test_query_validation_aliases_and_caps():
    q = D.parse_query(Params({
        "va": "nonsense", "compare": "bad", "period": "forever", "step": "hour",
        "show": "wrong", "subj": [str(i) for i in range(1, 200)],
        "role": ["teacher", "bad"], "wd": ["0", "9"], "move": "9999",
        "include_optional": ["0"],
    }))
    assert (q.view_as, q.compare, q.period, q.step, q.measure) == (
        "over_time", "role", "all", "auto", "average")
    assert len(q.subjects) == D.MAX_FILTER_VALUES
    assert q.roles == ("teacher",) and q.weekdays == (0,)
    assert q.move == 120 and q.include_optional is False
    custom = D.parse_query(Params({"current_period": "4_weeks", "from": "2027-01-03", "to": "2027-01-09"}))
    assert custom.period == "custom"
    clicked = D.parse_query(Params({"period": "this_week", "current_period": "all"}))
    assert clicked.period == "this_week"


def test_line_rules_solid_dotted_bridge_optional_break_and_grey_parent_bridge():
    slots = [D.Slot(str(i), date(2027, 1, i + 1), date(2027, 1, i + 1), str(i)) for i in range(5)]
    points = [{"slot": 0}, {"slot": 1}, {"slot": 3}, {"slot": 4}]
    segments = D._segments(points, slots)
    assert [x["style"] for x in segments] == ["solid", "dotted", "solid"]
    parent = D._segments(points, slots, dotted_series=True)
    assert parent[1]["style"] == "dotted" and parent[1]["grey"] is True
    slots[2].optional = "vac"
    assert [(x["from"]["slot"], x["to"]["slot"]) for x in D._segments(points, slots)] == [(0, 1), (3, 4)]
    slots[2].optional = "weekend"
    assert len(D._segments(points, slots)) == 2


def test_small_multiples_spread_and_trend_per_series():
    slots = [D.Slot(str(i), date(2027, 1, i + 2), date(2027, 1, i + 2), str(i), expected=True)
             for i in range(3)]
    rows = [rec(slot.start, 2 + i % 3, series=f"T{n}")
            for n in range(6) for i, slot in enumerate(slots)]
    chart = D._time_chart(rows, slots, D.DynamicsQuery(compare="teacher", trend=True), "Mood", "scale", "en")
    assert chart["auto_small"] and chart["small"] and len(chart["series"]) == 6
    assert all(len(series["trend"]) == 3 for series in chart["series"])
    spread = D._time_chart(rows, slots, D.DynamicsQuery(compare="teacher", measure="spread"),
                           "Mood", "scale", "en")
    assert spread["kind"] == "spread" and spread["small"]
    assert all(series["distribution"] for series in spread["series"])


def test_all_analysis_planes_use_real_records_and_fixed_thresholds():
    rows = [rec(date(2027, 1, 4), 3, series="A"), rec(date(2027, 1, 5), 4, series="A"),
            rec(date(2027, 1, 4), 5, series="B"),
            rec(date(2027, 1, 5), 2, role="student", series="Kid")]
    slots = [D.Slot("a", date(2027, 1, 4), date(2027, 1, 4), "04.01", expected=True),
             D.Slot("b", date(2027, 1, 5), date(2027, 1, 5), "05.01", expected=True)]
    heat = D._heatmap_chart(rows, slots, D.DynamicsQuery(compare="teacher"), "Mood", "en")
    assert heat["blue_scale"] and any(c["state"] == "value" for c in heat["cells"])
    weekday = D._weekday_chart(rows, D.DynamicsQuery(compare="teacher"), "Mood", "en")
    assert weekday["bars"]
    rank = D._ranking_chart(rows, [rec(date(2026, 12, 20), 2, series="A")],
                            D.DynamicsQuery(compare="teacher"), "Mood", "en")
    assert rank["rows"][0]["value"] >= rank["rows"][-1]["value"]
    gap = D._gap_chart(rows, "Mood")
    assert gap["threshold"] == .6 and gap["rows"][0]["highlight"]


def test_before_after_uses_selected_questionnaires_and_half_point_threshold(db):
    project, (first, second) = campaign(db, "A B", date(2027, 1, 1), [
        {"name": "First", "start": date(2027, 1, 1), "end": date(2027, 1, 7),
         "per": "weekly", "resp": [], "questions": []},
        {"name": "Second", "start": date(2027, 1, 8), "end": date(2027, 1, 14),
         "per": "weekly", "resp": [], "questions": []},
    ])
    rows = [rec(date(2027, 1, 3), 3, series="A"), rec(date(2027, 1, 10), 4, series="A")]
    query = D.DynamicsQuery(compare="teacher", a=f"q:{first.id}", b=f"q:{second.id}")
    chart = D._before_after_chart(project, rows, "i:1", query, "Mood", "en")
    assert chart["threshold"] == .5
    assert chart["rows"][0]["difference"] == 1 and chart["rows"][0]["highlight"]


def test_ranking_previous_window_counts_school_weeks_not_holiday_weeks(db):
    project, _ = campaign(db, "School weeks", date(2027, 1, 1), [])
    holidays = HolidaySeries(name="Winter")
    holidays.periods.append(HolidayPeriod(
        name={"fr": "Vacances", "lt": "", "en": "Holidays"},
        start=date(2027, 1, 25), end=date(2027, 1, 31)))
    db.add(holidays); db.flush()
    project.holiday_series_id = holidays.id
    db.flush()
    window = D.Window(date(2027, 2, 8), date(2027, 2, 21),
                      date(2027, 1, 25), date(2027, 2, 7), "week", "two weeks")
    assert D.previous_school_week_starts(db, project, window) == {
        date(2027, 1, 18), date(2027, 2, 1)}


def test_subject_attribution_order_and_parent_has_no_assigned_subject_fallback(db):
    """Live chart records (charts7.answer_records): a custom lesson's subject first, then the teacher's single
    assigned subject; a parent's answer never falls back to an assigned subject (decision 11.5)."""
    from zoneinfo import ZoneInfo
    teacher = User(email="subject.teacher@example.test", name="Subject Teacher")
    parent = User(email="subject.parent@example.test", name="Subject Parent")
    db.add_all([teacher, parent]); db.flush()
    project, (ordinary, custom) = campaign(db, "Subjects", date(2027, 1, 1), [
        {"name": "Ordinary", "end": date(2027, 1, 7), "per": "weekly", "resp": [], "questions": [{"key": "s_ord"}]},
        {"name": "Custom", "end": date(2027, 1, 7), "per": "custom", "resp": [], "questions": [{"key": "s_cus"}]},
    ])
    subject = db.scalar(select(__import__("app.db", fromlist=["ListItem"]).ListItem)
                        .where(__import__("app.db", fromlist=["ListItem"]).ListItem.kind == "subject"))
    db.add_all([ProjectMember(project_id=project.id, email=teacher.email, role="teacher"),
                ProjectMember(project_id=project.id, email=parent.email, role="parent")])
    db.add(ProjectTeacherSubject(project_id=project.id, email=teacher.email,
                                 subject_id=subject.id, position=1))
    db.add(ProjectTeacherSubject(project_id=project.id, email=parent.email,
                                 subject_id=subject.id, position=1))
    db.flush()
    created = datetime(2027, 1, 4, 10)
    entries = {
        "ordinary": Entry(user_id=teacher.id, stage_id=ordinary.id, period_key="2027-W01", created_at=created,
                          observed_on=date(2027, 1, 4), answers={"s_ord": 3}, author_role="teacher"),
        "custom": Entry(user_id=teacher.id, stage_id=custom.id, period_key=f"2027-01-04#{subject.id}",
                        created_at=created, observed_on=date(2027, 1, 4), subject_id=subject.id,
                        answers={"s_cus": 4}, author_role="teacher"),
        "parent": Entry(user_id=parent.id, stage_id=ordinary.id, period_key="2027-W01", created_at=created,
                        observed_on=date(2027, 1, 4), answers={"s_ord": 2}, author_role="parent"),
    }
    db.add_all(entries.values()); db.flush()
    records = D.answer_records(db, project, D.DynamicsQuery(period="all"), ZoneInfo("Europe/Vilnius"), "en",
                               lambda key, **kw: key, viewer_email=ADMIN, viewer_role="admin",
                               viewer_is_admin=True)
    by_entry = {r.entry_id: r for r in records}
    assert (by_entry[entries["custom"].id].subject_id, by_entry[entries["custom"].id].subject_explicit) == \
        (subject.id, True)
    assert (by_entry[entries["ordinary"].id].subject_id, by_entry[entries["ordinary"].id].subject_explicit) == \
        (subject.id, False)
    assert by_entry[entries["parent"].id].subject_id is None


def test_saved_views_permissions_defaults_and_cleanup_on_access_loss(db):
    project, _ = campaign(db, "Views", date(2027, 1, 1), [])
    reader = "reader.views@example.test"
    db.add(ProjectMember(project_id=project.id, email=reader, role="reader", read_access=True))
    db.flush()
    assert D.has_chart_access(db, project.id, reader)
    personal = D.save_view(db, project.id, reader, "Mine", {"compare": "subject"})
    with pytest.raises(PermissionError):
        D.save_view(db, project.id, reader, "Shared", {}, shared=True)
    shared = D.save_view(db, project.id, ADMIN, "Default", {}, shared=True, is_default=True, admin=True)
    assert D.default_view(db, project.id) is shared
    D.set_chart_policy(db, project.id, readers=False, teachers=False, parents=False, student=False)
    db.flush()
    assert db.get(SavedChartView, personal.id) is None
    assert db.get(SavedChartView, shared.id) is not None


def test_membership_delete_trigger_removes_only_personal_views(db):
    project, _ = campaign(db, "Leave", date(2027, 1, 1), [])
    email = "leave@example.test"
    member = ProjectMember(project_id=project.id, email=email, role="reader")
    db.add(member); db.flush()
    mine = D.save_view(db, project.id, email, "Mine", {})
    shared = D.save_view(db, project.id, ADMIN, "Shared", {}, shared=True, admin=True)
    mine_id, shared_id = mine.id, shared.id
    db.commit()
    db.delete(member); db.commit()
    db.expire_all()
    assert db.get(SavedChartView, mine_id) is None and db.get(SavedChartView, shared_id) is not None


def test_csv_is_flattened_from_the_same_view_numbers():
    slots = [D.Slot("a", date(2027, 1, 2), date(2027, 1, 2), "02.01")]
    chart = D._time_chart([rec(date(2027, 1, 2), 4)], slots, D.DynamicsQuery(), "Mood", "scale", "en")
    rows = D.csv_rows({"charts": [chart]})
    assert rows[0][:7] == ["chart", "view", "series", "period", "weekday", "value", "answers"]
    assert rows[1][0] == "Mood" and rows[1][5] == chart["series"][0]["points"][0]["label"]


def test_kpi_values_and_anonymous_teacher_labels(db):
    t = lambda key, **values: key + (":" + values.get("name", values.get("subject", ""))
                                      if values else "")
    kpis = D._kpi(
        [rec(date(2027, 1, 2), 3), rec(date(2027, 1, 3), 5)],
        [rec(date(2026, 12, 20), 2)], (3, 4), "en", False, t)
    assert [item["value"] for item in kpis] == ["4", "↑ +2", "2", "75 %"]

    from app import anonymity

    def author(entry, *, viewer_is_admin):
        """The canonical chart author identity (charts7.answer_records → anonymity.author_display)."""
        display = anonymity.author_display(
            db, entry.user, anonymity.ADMIN_VIEW if viewer_is_admin else anonymity.READER_VIEW,
            role="teacher", subject_id=7, subject_label="Maths", t=t, lang="fr")
        return display.key, display.label

    entry = SimpleNamespace(
        anonymous=True,  # ignored: anonymity is the profile setting
        user=SimpleNamespace(email="private.teacher@example.test", name="Private Teacher"))
    reader_key, reader_label = author(entry, viewer_is_admin=False)
    assert reader_key == "email:private.teacher@example.test" and reader_label == "Private Teacher"
    db.add(AccountPref(email=entry.user.email, anonymous_default=True)); db.flush()
    entry.anonymous = False
    reader_key, reader_label = author(entry, viewer_is_admin=False)
    admin_key, admin_label = author(entry, viewer_is_admin=True)
    assert reader_key.startswith("anonymous:7:") and "Private Teacher" not in reader_label
    assert reader_label.endswith("Maths")
    assert admin_key == "email:private.teacher@example.test" and "Private Teacher" in admin_label


def test_answer_record_authors_use_the_canonical_display_service():
    source = __import__("inspect").getsource(D.answer_records)
    assert "anonymity.author_display(" in source
    assert ".is_anonymous(" not in source
    assert "entry.anonymous" not in source


@pytest.fixture
def modern_dynamics(db, world):
    student = Student(name="Example Student", class_label="4e")
    db.add(student); db.flush()
    world["c"].student_id = student.id
    db.add_all([
        ProjectMember(project_id=world["c"].id, email=SAM, role="teacher"),
        ProjectMember(project_id=world["c"].id, email=JORDAN, role="teacher"),
        ProjectMember(project_id=world["c"].id, email=MORGAN, role="reader", read_access=True),
        ProjectMember(project_id=world["c"].id, email=KID, role="student"),
        ProjectTeacherSubject(project_id=world["c"].id, email=SAM,
                              subject_id=world["maths"].id, position=1),
        ProjectTeacherSubject(project_id=world["c"].id, email=JORDAN,
                              subject_id=world["maths"].id, position=1),
    ])
    entries = list(db.scalars(select(Entry).where(Entry.stage_id.in_([s.id for s in world["c"].stages]))))
    for entry in entries:
        entry.subject_id = world["maths"].id
    db.commit()
    return world


def test_access_403_tab_visibility_settings_and_every_view_as(
        admin, role_clients, db, modern_dynamics):
    cid = modern_dynamics["c"].id
    settings = admin.get(f"/admin/projects/{cid}/settings")
    assert settings.status_code == 200 and "Accès aux graphiques" in settings.text
    assert all(f'name="charts_{role}"' in settings.text
               for role in ("reader", "teacher", "parent", "student"))
    members = admin.get(f"/admin/projects/{cid}/members")
    assert members.status_code == 200
    # Fix10: the list shows Trends access only when it overrides the role default;
    # the per-member setting with its role-default option lives on the access page.
    assert "Accès aux Tendances" not in members.text
    access_page = admin.get(f"/admin/projects/{cid}/members/{MORGAN}/access")
    assert access_page.status_code == 200
    assert "Accès aux Tendances" in access_page.text and "Selon le rôle" in access_page.text
    assert role_clients["reader"].get(f"/reader/charts?project={cid}").status_code == 200
    assert role_clients["teacher"].get(f"/reader/charts?project={cid}").status_code == 403
    enabled = post(admin, f"/admin/projects/{cid}/settings", {
        "section": "charts", "charts_reader": "1", "charts_teacher": "1"})
    assert enabled.status_code == 303
    teacher = role_clients["teacher"].get(f"/reader/charts?project={cid}")
    assert teacher.status_code == 200 and "Tendances" in teacher.text
    assert "Différences entre les rôles" not in teacher.text          # teachers never get the role-gap view
    assert "Mes réponses" in teacher.text
    assert "Enseignant(e) · Mathématiques" in teacher.text
    assert "Jordan Kim" not in teacher.text
    assert 'class="nav7-divider"' not in teacher.text and "Gestion :" not in teacher.text
    role_clients["teacher"].cookies.set("lang", "en")
    teacher_en = role_clients["teacher"].get(f"/reader/charts?project={cid}")
    assert "My submissions" in teacher_en.text and "Trends" in teacher_en.text
    assert "Dynamics" not in teacher_en.text and "Management:" not in teacher_en.text
    for view in D.VIEW_AS:
        if view == "gap":
            continue
        page = role_clients["reader"].get(f"/reader/charts?project={cid}&view_as={view}")
        assert page.status_code == 200, view
    csv = role_clients["reader"].get(
        f"/projects/{cid}/dynamics.csv?compare=subject&subjects={modern_dynamics['maths'].id}")
    assert csv.status_code == 200 and "Mood" not in csv.text  # localized real fixture labels, not mock data
    assert "humeur" in csv.text and "Mathématiques" in csv.text

