"""Round 10: link groups are the single link model (app/links.py + migrate10)."""
from __future__ import annotations

import sqlite3
from datetime import date

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app import charts7 as D, core9, links, migrate10, qstore
from app.db import Campaign, Question, Setting, Stage, Student
from scripts import seed_demo

from tests.conftest import ADMIN
from tests.helpers5 import copy_all_questions


def labels(value: str) -> dict[str, str]:
    return {"fr": value, "lt": value, "en": value}


def _project(db, name="Links"):
    student = Student(name="Demo Student", class_label="5e")
    db.add(student)
    db.flush()
    project = Campaign(name=labels(name), start_date=date(2027, 1, 1), status="draft", final_thanks={},
                       public_holidays="lt", student_id=student.id)
    db.add(project)
    db.flush()
    return project


def _stage(db, project, position=1):
    stage = Stage(campaign_id=project.id, position=position, name=labels(f"Stage {position}"),
                  start_date=date(2027, 1, 1), end_date=date(2027, 1, 31), periodicity="daily",
                  school_days_only=True, reminders_on=True, instruction={}, thanks={})
    db.add(stage)
    db.flush()
    return stage


_N = [0]


def _q(db, stage, qtype="scale", *, lo=0, hi=4, unit=None, options=None, link_key=None, indicator=None):
    _N[0] += 1
    row = Question(key=f"lq_{_N[0]}", type=qtype, required=False, position=_N[0], hidden=False,
                   labels=labels(f"Q{_N[0]}"), stage_id=stage.id,
                   min=lo if qtype == "scale" else None, max=hi if qtype == "scale" else None,
                   unit_key=unit, options=options, link_key=link_key, indicator_id=indicator)
    db.add(row)
    db.flush()
    return row


@pytest.fixture
def world(db):
    project = _project(db)
    return project, [_stage(db, project, n) for n in (1, 2, 3, 4)]


# --------------------------------------------------------------------------- API

def test_link_merges_groups_and_members_and_identity_follow(db, world):
    _project_row, (s1, s2, s3, s4) = world
    a, b, c, d = _q(db, s1), _q(db, s2), _q(db, s3), _q(db, s4)
    assert links.group_key(a) is None and links.members(db, a) == [a]
    key = links.link(db, a, [b])
    assert key.startswith("lg_") and a.link_key == b.link_key == key
    links.link(db, c, [d])
    merged = links.link(db, a, [c])        # c's whole group joins
    assert {q.id for q in links.members(db, a)} == {a.id, b.id, c.id, d.id}
    assert merged == key and d.link_key == key
    assert len({core9.linked_identity(q) for q in (a, b, c, d)}) == 1
    assert all(q.indicator_id is None for q in (a, b, c, d))   # legacy column never written


def test_link_keeps_existing_key_and_new_keys_never_clash_with_question_keys(db, world):
    _project_row, (s1, s2, s3, _s4) = world
    a, b = _q(db, s1), _q(db, s2)
    clash = Question(key=f"lg_{a.id}", type="text", required=False, position=99, hidden=False,
                     labels=labels("x"), stage_id=s3.id)
    db.add(clash)
    db.flush()
    key = links.link(db, a, [b])
    assert key != clash.key and key.startswith(f"lg_{a.id}")
    c = _q(db, s3, link_key="named_group")
    assert links.link(db, a, [c]) == key and c.link_key == key


@pytest.mark.parametrize(("kwargs", "code"), [
    ({"qtype": "change"}, links.OTHER_TYPE),
    ({"lo": 0, "hi": 3}, links.OTHER_SCALE),
])
def test_incompatible_link_raises_and_changes_nothing(db, world, kwargs, code):
    _project_row, (s1, s2, s3, _s4) = world
    a, b = _q(db, s1), _q(db, s2)
    links.link(db, a, [b])
    before = a.link_key
    other = _q(db, s3, **kwargs)
    with pytest.raises(links.LinkError) as err:
        links.link(db, other, [a])
    assert err.value.code == code and err.value.params["other_id"] in (a.id, b.id)
    if code == links.OTHER_SCALE:
        assert (err.value.params["min"], err.value.params["max"]) == (0, 3)
    assert other.link_key is None and a.link_key == b.link_key == before


def test_number_unit_and_option_compatibility(db, world):
    _project_row, (s1, s2, _s3, _s4) = world
    mg, celsius = _q(db, s1, "number", unit="mg"), _q(db, s2, "number", unit="celsius")
    assert links.compatibility(mg, celsius)[0] == links.OTHER_UNIT
    assert links.compatibility(mg, celsius)[1]["other_unit"] == "celsius"
    opts = [{"id": "o1", "label": labels("A"), "hidden": False}]
    other = [{"id": "o1", "label": labels("B"), "hidden": False}]
    for qtype in ("choice", "checks"):
        x, y = _q(db, s1, qtype, options=opts), _q(db, s2, qtype, options=other)
        assert links.compatibility(x, y)[0] == links.OTHER_OPTIONS
        assert links.compatibility(x, _q(db, s2, qtype, options=opts)) is None
    assert links.compatibility(_q(db, s1, "change"), _q(db, s2, "change")) is None
    assert links.compatibility(_q(db, s1, "text"), _q(db, s2, "text"))[0] == links.NOT_CHARTABLE


def test_two_questions_of_one_questionnaire_never_share_a_group(db, world):
    _project_row, (s1, s2, _s3, _s4) = world
    a, a2, b = _q(db, s1), _q(db, s1), _q(db, s2)
    links.link(db, a, [b])
    with pytest.raises(links.LinkError) as err:
        links.link(db, a2, [b])           # b's group already holds a (same questionnaire as a2)
    assert err.value.code == links.SAME_QUESTIONNAIRE and err.value.params["stage_id"] == s1.id
    assert a2.link_key is None


def test_unlink_dissolves_a_group_of_one(db, world):
    _project_row, (s1, s2, s3, _s4) = world
    a, b, c = _q(db, s1), _q(db, s2), _q(db, s3)
    links.link(db, a, [b, c])
    links.unlink(db, a)
    assert a.link_key is None and b.link_key == c.link_key is not None
    links.unlink(db, b)
    assert b.link_key is None and c.link_key is None      # lone question is no longer "linked"


def test_copy_questions_links_only_when_asked(db, world):
    _project_row, (s1, s2, s3, _s4) = world
    source = _q(db, s1, link_key="shared")
    partner = _q(db, s3, link_key="shared")
    text_q = _q(db, s1, "text")
    assert copy_all_questions(db, s1, s2) == 2
    copies = list(db.scalars(select(Question).where(Question.stage_id == s2.id)).all())
    assert all(q.link_key is None for q in copies)          # the old key is no longer carried over
    target = _stage(db, _project_row, 5)
    assert copy_all_questions(db, s1, target, link_to_originals=True) == 2
    by_type = {q.type: q for q in db.scalars(select(Question).where(Question.stage_id == target.id))}
    assert by_type["scale"].link_key == "shared" == partner.link_key == source.link_key
    assert by_type["text"].link_key is None and text_q.link_key is None
    # A copy into a questionnaire that already holds a member of the group stays unlinked.
    assert copy_all_questions(db, s1, s3, link_to_originals=True) == 2
    in_s3 = [q for q in db.scalars(select(Question).where(Question.stage_id == s3.id, Question.type == "scale"))]
    assert sorted(q.link_key or "" for q in in_s3) == ["", "shared"]


def test_question_form_ignores_posted_link_key_and_keeps_the_group(db, world):
    _project_row, (s1, s2, _s3, _s4) = world
    a, b = _q(db, s1), _q(db, s2)
    key = links.link(db, a, [b])
    form = {"label_fr": "Renamed", "label_en": "Renamed", "label_lt": "Renamed", "min": "0", "max": "4",
            "link_key": "attacker_key"}
    _values, _rows, errors, data = qstore.parse_question_form(form, "scale", a, set())
    assert "link_key" not in errors and "link_key" not in data
    qstore.apply(a, data)
    assert a.link_key == key
    _values, _rows, errors, data = qstore.parse_question_form(
        {"label_fr": "x", "label_en": "x", "label_lt": "x", "min": "0", "max": "4"}, "scale", a, set())
    qstore.apply(a, data)
    assert a.link_key == key                                  # a form without the field never unlinks


# --------------------------------------------------------------------------- migration

def test_migration_converts_indicator_groups_merges_intersections_and_is_idempotent(db, world):
    _project_row, (s1, s2, s3, s4) = world
    # indicator series {a, b} intersects link-key group {b, c}; d has a partnerless key.
    a, b = _q(db, s1, indicator=900), _q(db, s2, indicator=900, link_key="mood")
    c = _q(db, s3, link_key="mood")
    d = _q(db, s4, link_key="orphan")
    # same-questionnaire indicator pair (seed dose case) and an incompatible member
    p1, p2 = _q(db, s4, "number", unit="mg", indicator=901), _q(db, s4, "number", unit="mg", indicator=901)
    e1, e2, e3 = _q(db, s1, indicator=902), _q(db, s2, indicator=902), _q(db, s3, indicator=902, lo=0, hi=3)
    db.execute(text("DELETE FROM settings WHERE key = :k"), {"k": migrate10.MIGRATION_KEY})
    stats = migrate10.migrate(db)
    assert a.link_key == b.link_key == c.link_key == "mood"
    assert d.link_key is None and p1.link_key is None and p2.link_key is None
    assert e1.link_key == e2.link_key == "lg_902" and e3.link_key is None
    assert set(stats["dropped"]) == {p1.id, p2.id, e3.id}
    assert db.scalar(select(Question.id).where(Question.indicator_id.is_not(None))) is None
    assert db.get(Setting, migrate10.MIGRATION_KEY).value == "1"
    snapshot = {q.id: q.link_key for q in db.scalars(select(Question))}
    # Second run: marker present, nothing changes even if someone writes legacy data again.
    a.indicator_id = 77
    assert migrate10.migrate(db)["marker"] == 0
    assert {q.id: q.link_key for q in db.scalars(select(Question))} == snapshot


def test_migration_keeps_round9_link_key_to_storage_key_identity(db, world):
    """Round 9: linked_identity = link_key or key, so link_key "x" joined the question whose key is "x"."""
    _project_row, (s1, s2, _s3, _s4) = world
    target = _q(db, s1)                               # no link_key: its Round-9 identity is its key
    pointing = _q(db, s2, link_key=target.key)
    assert core9.linked_identity(pointing) == core9.linked_identity(target)   # Round-9 Trends grouping
    db.execute(text("DELETE FROM settings WHERE key = :k"), {"k": migrate10.MIGRATION_KEY})
    stats = migrate10.migrate(db)
    assert target.link_key and target.link_key == pointing.link_key
    assert len({core9.linked_identity(q) for q in (target, pointing)}) == 1
    assert stats["dropped"] == []


def test_migration_groups_free_text_keys_per_project(db, world):
    """Trends reads one project: the same free-text key in two projects were two different questions."""
    _project_row, (s1, s2, _s3, _s4) = world
    other = _project(db, "Other project")
    o1, o2 = _stage(db, other, 1), _stage(db, other, 2)
    a1, a2 = _q(db, s1, link_key="mood"), _q(db, s2, link_key="mood")
    b1, b2 = _q(db, o1, link_key="mood", lo=1, hi=5), _q(db, o2, link_key="mood", lo=1, hi=5)
    lone = _q(db, o1, link_key="focus")               # partner only in the first project's key space
    _q(db, s1, link_key="focus")
    db.execute(text("DELETE FROM settings WHERE key = :k"), {"k": migrate10.MIGRATION_KEY})
    stats = migrate10.migrate(db)
    assert a1.link_key == a2.link_key and b1.link_key == b2.link_key
    assert a1.link_key != b1.link_key and None not in (a1.link_key, b1.link_key)
    assert {q.id for q in links.members(db, a1)} == {a1.id, a2.id}
    assert lone.link_key is None
    assert not {a1.id, a2.id, b1.id, b2.id} & set(stats["dropped"])   # nothing lost to a wrong merge


def test_migration_splits_indicator_series_per_project(db, world):
    """Links exist only within one project: a legacy series over two projects becomes two groups."""
    _project_row, (s1, s2, _s3, _s4) = world
    other = _project(db, "Student project")
    o1, o2 = _stage(db, other, 1), _stage(db, other, 2)
    a, b = _q(db, s1, indicator=950), _q(db, s2, indicator=950)
    c, d = _q(db, o1, indicator=950), _q(db, o2, indicator=950)
    lone = _q(db, _stage(db, _project(db, "Third"), 1), indicator=950)    # alone in its project
    db.execute(text("DELETE FROM settings WHERE key = :k"), {"k": migrate10.MIGRATION_KEY})
    stats = migrate10.migrate(db)
    assert a.link_key == b.link_key and c.link_key == d.link_key
    assert None not in (a.link_key, c.link_key) and a.link_key != c.link_key
    assert {q.id for q in links.members(db, a)} == {a.id, b.id}
    assert lone.link_key is None and not {a.id, b.id, c.id, d.id} & set(stats["dropped"])


def test_link_rejects_questions_of_another_project(db, world):
    _project_row, (s1, _s2, _s3, _s4) = world
    other = _project(db, "Other project")
    a, b = _q(db, s1), _q(db, _stage(db, other, 1))
    problem = links.compatibility(a, b)
    assert problem[0] == links.OTHER_PROJECT and problem[1]["other_project_id"] == other.id
    with pytest.raises(links.LinkError) as err:
        links.link(db, a, [b])
    assert err.value.code == links.OTHER_PROJECT and a.link_key is None and b.link_key is None


def test_copy_project_keeps_links_among_copies_with_fresh_keys(db, world):
    from app import projects
    project, (s1, s2, s3, _s4) = world
    a, b = _q(db, s1), _q(db, s2)
    key = links.link(db, a, [b])
    single = _q(db, s3, link_key="orphan_key")
    owner = db.get(Setting, "owner_email").value
    copy = projects.copy_project(db, project, names=labels("Copy"), student_id=project.student_id,
                                 by_email=owner, start_date=date(2027, 2, 1))
    copies = {q.labels["en"]: q for q in db.scalars(select(Question).join(Stage).where(
        Stage.campaign_id == copy.id))}
    ca, cb, cs = copies[a.labels["en"]], copies[b.labels["en"]], copies[single.labels["en"]]
    assert ca.link_key and ca.link_key == cb.link_key and ca.link_key != key
    assert {q.id for q in links.members(db, ca)} == {ca.id, cb.id}          # nothing links back
    assert {q.id for q in links.members(db, a)} == {a.id, b.id} and a.link_key == key
    assert cs.link_key is None and single.link_key == "orphan_key"


def _legacy_shape(db, project_id):
    """Rewrite the demo project the way the Round-9 seed stored it: indicator_id per code, no link keys."""
    rows = list(db.scalars(select(Question).join(Stage).where(Stage.campaign_id == project_id)).all())
    by_code: dict[str, list[Question]] = {}
    for q in rows:
        q.link_key = None
        label = q.labels["en"]
        code = label.split(" · ", 1)[0] if " · " in label else None
        if code:
            by_code.setdefault(code, []).append(q)
    dose = [q for q in rows if q.key.endswith(("prescribed_dose", "actual_dose"))]
    by_code["dose"] = dose
    for members in by_code.values():
        if len(members) > 1:
            for q in members:
                q.indicator_id = min(m.id for m in members)
    db.execute(text("DELETE FROM settings WHERE key = :k"), {"k": migrate10.MIGRATION_KEY})
    db.commit()
    return rows


def _f1(rows):
    return {q.key.split("_")[1]: q for q in rows if q.key.endswith("change_treatment")}


def _records_for(app, db, project, question):
    """Trends records kept for a question selection (all roles), via the real chart code path."""
    query = D.parse_query({"questions": str(question.id)}, project)
    translator = app.state.translations.translator("en")
    records = D.answer_records(db, project, query, app.state.settings.tz, "en", translator,
                               viewer_email=ADMIN, viewer_role="admin", viewer_is_admin=True)
    return D._filter_records(records, query)


def test_realistic_demo_db_copy_migrates_and_trends_groups_f1_across_roles(app, db, tmp_path):
    """F.1 root cause (charts-notes §1): Teacher wording + role Student gave 0 charts."""
    result = seed_demo.create_demo(app)
    project_id = result["project_id"]
    _legacy_shape(db, project_id)
    db.close()
    source = app.state.settings.database_path
    copy = tmp_path / "copy.db"
    with sqlite3.connect(source) as src, sqlite3.connect(copy) as dst:
        src.backup(dst)   # a consistent copy, WAL included
    engine = create_engine(f"sqlite:///{copy}")
    other = sessionmaker(bind=engine)()
    try:
        project = other.get(Campaign, project_id)
        rows = list(other.scalars(select(Question).join(Stage).where(Stage.campaign_id == project_id)).all())
        f1 = _f1(rows)
        assert set(f1) == {"teacher", "parent", "student"}
        assert len({f1[r].indicator_id for r in f1}) == 1 and f1["teacher"].indicator_id is not None
        # Before: three unrelated identities, so the Teacher wording has no Student answers.
        assert len({core9.linked_identity(q) for q in f1.values()}) == 3
        assert {r.role for r in _records_for(app, other, project, f1["teacher"])} == {"teacher"}

        stats = migrate10.migrate(other)
        other.commit()
        assert stats["marker"] == 1 and stats["groups"] > 0
        assert len({core9.linked_identity(q) for q in f1.values()}) == 1
        assert {q.id for q in links.members(other, f1["teacher"])} == {q.id for q in f1.values()}
        kept = _records_for(app, other, project, f1["teacher"])
        assert {r.role for r in kept} == {"teacher", "parent", "student"}
        assert {r.question_id for r in kept} == {q.id for q in f1.values()}
        assert len({r.indicator_key for r in kept}) == 1
        dose = [q for q in rows if q.key.endswith(("prescribed_dose", "actual_dose"))]
        assert all(q.link_key is None for q in dose) and set(stats["dropped"]) >= {q.id for q in dose}
        assert other.scalar(select(Question.id).where(Question.indicator_id.is_not(None))) is None
        assert migrate10.migrate(other)["marker"] == 0          # idempotent
    finally:
        other.close()
        engine.dispose()


def test_seeded_demo_links_are_real_equivalents(app, db):
    result = seed_demo.create_demo(app)
    rows = list(db.scalars(select(Question).join(Stage).where(Stage.campaign_id == result["project_id"])).all())
    by_key = {q.key: q for q in rows}
    f1 = _f1(rows)
    assert len({links.group_key(q) for q in f1.values()}) == 1 and links.group_key(f1["teacher"])
    # charts-notes: student A.2.2 "remember instructions" is not teacher A.2.2 "starts tasks".
    assert by_key["demo_student_a_2_2"].link_key is None
    assert by_key["demo_student_a_2_1"].link_key == by_key["demo_teacher_a_2_2"].link_key is not None
    for code in ("a_1_3", "b_2_1", "b_2_2"):            # used by the approved Trends sheets
        group = {by_key[f"demo_{role}_{code}"].link_key for role in ("teacher", "parent", "student")}
        assert len(group) == 1 and None not in group
    for key in {q.link_key for q in rows if q.link_key}:
        members = [q for q in rows if q.link_key == key]
        assert len(members) >= 2 and len({q.stage_id for q in members}) == len(members)
        assert all(links.compatibility(members[0], q) is None for q in members[1:])
    assert all(q.indicator_id is None for q in rows)
    dose = [q for q in rows if q.key.endswith(("prescribed_dose", "actual_dose"))]
    assert all(q.link_key is None for q in dose)
