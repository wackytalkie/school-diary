"""Round 10 (q9 scope): questionnaire list + Duplicate, visibility tree, Reuse questions (copy / placement /
link copies / Undo), Create category with existing categories, empty categories/groups, "Linked questions" +
"Link similar question", archived projects read-only.

Every behaviour test here fails on the pre-round-10 baseline (/home/claude/int8-base)."""
from __future__ import annotations

import re
from datetime import date, datetime

import pytest
from sqlalchemy import select

from app import hierarchy as H
from app.db import (Campaign, Entry, ProjectMember, Question, QuestionCategory, QuestionGroup, Setting, Stage,
                    StageCategory, StageGroup, StageRespondent, Student, User)
from tests.conftest import ADMIN, csrf
from tests.test_round9_quest import _labels, _owner

TEACHER, PARENT, KID = "t.r10@school.demo.edu", "p.r10@school.demo.edu", "k.r10@school.demo.edu"
MANAGER = "m.r10@school.demo.edu"
# A fixed app clock inside the fixture projects' period (Thursday 3 Dec 2026, 17:30 Vilnius): list statuses
# ("In progress") and same-year short dates ("29 Nov, 21:18") depend on it.
CLOCK = datetime(2026, 12, 3, 15, 30)


def _project(db, name, *, status="running", archived=False):
    student = Student(name="Demo Learner", class_label="5e")
    db.add(student)
    db.flush()
    project = Campaign(name=_labels(name), start_date=date(2026, 9, 1), status=status, final_thanks={},
                       public_holidays="lt", student_id=student.id)
    if archived:
        project.archived_at = datetime(2026, 12, 1)
    db.add(project)
    db.flush()
    return project


def _stage(db, project, name, *, position=1, setup="ready", periodicity="weekly", start=date(2026, 9, 18)):
    stage = Stage(campaign_id=project.id, position=position, name=_labels(name), start_date=start,
                  end_date=date(2026, 12, 18), periodicity=periodicity, school_days_only=True,
                  reminders_on=True, instruction={}, thanks={}, setup_state=setup, wizard_step=0)
    db.add(stage)
    db.flush()
    return stage


def _q(db, stage, key, label, *, qtype="scale", lo=0, hi=4, roles=("teacher",), category=None, group=None,
       position=1, link_key=None):
    q = Question(key=key, type=qtype, required=True, position=position, hidden=False, labels=_labels(label),
                 min=lo if qtype == "scale" else None, max=hi if qtype == "scale" else None,
                 roles=list(roles), stage_id=stage.id, category_id=category.id if category else None,
                 group_id=group.id if group else None, link_key=link_key, allow_na=True)
    db.add(q)
    db.flush()
    return q


def _member(db, project, email, role, *, admin=False, read=False):
    db.add(ProjectMember(project_id=project.id, email=email, role=role, is_admin=admin, read_access=read,
                         added_by=ADMIN))


@pytest.fixture
def world(app, db):
    """Autumn (this project): Weekly teacher (ready, structured), Weekly parent (ready) and the draft
    End-of-term (empty, Alice/teacher answers). Other: categories Learning (Attention) and Well-being.
    Archived: a finished archived project with questions. Hidden: a project the manager can't see."""
    app.state.clock = lambda: CLOCK
    autumn = _project(db, "Autumn term support")
    _member(db, autumn, TEACHER, "teacher")
    _member(db, autumn, PARENT, "parent")
    _member(db, autumn, MANAGER, "teacher", admin=True)
    learning_a = H.create_category(db, autumn.id, labels=_labels("Learning and participation"), code="A")
    lessons = H.create_group(db, learning_a, labels=_labels("During lessons"), code="A.1")
    wellbeing_a = H.create_category(db, autumn.id, labels=_labels("Well-being"), code="B")
    teacher = _stage(db, autumn, "Weekly teacher check-in", position=1)
    H.select_group(db, teacher, lessons)
    teacher.show_categories = teacher.show_groups = True
    focus = _q(db, teacher, "focus", "How focused was Emile during the lesson?", category=learning_a, group=lessons)
    db.add(StageRespondent(stage_id=teacher.id, email=TEACHER))
    parent = _stage(db, autumn, "Weekly parent check-in", position=2)
    homework = _q(db, parent, "homework", "Finished homework on time", roles=("parent",))
    db.add(StageRespondent(stage_id=parent.id, email=PARENT))
    eot = _stage(db, autumn, "End-of-term review", position=3, setup="draft")
    db.add(Setting(key=f"r9q.stage.{eot.id}", value="manual"))
    db.add(StageRespondent(stage_id=eot.id, email=TEACHER))
    reflection = _stage(db, autumn, "Daily student reflection", position=4)
    follow = _q(db, reflection, "follow", "I could follow the lesson", roles=("student",), position=1)
    helpq = _q(db, reflection, "helpq", "I asked for help when I needed it", roles=("student",), position=2)
    anx = _q(db, reflection, "anx", "I felt anxious", lo=0, hi=3, roles=("student",), position=3)
    daychg = _q(db, reflection, "daychg", "How has my day changed", qtype="change", roles=("student",), position=4)

    other = _project(db, "Émile's school-day follow-up")
    _member(db, other, MANAGER, "reader", read=True)
    _member(db, other, KID, "student")
    learning = H.create_category(db, other.id, labels=_labels("Learning"))
    attention = H.create_group(db, learning, labels=_labels("Attention"))
    wellbeing = H.create_category(db, other.id, labels=_labels("Well-being"))
    lesson = _stage(db, other, "Lesson check-in")
    H.select_group(db, lesson, attention)
    H.select_category(db, lesson, wellbeing)
    lesson.show_categories = lesson.show_groups = True
    keeps = _q(db, lesson, "keeps", "Keeps attention while instructions are explained", category=learning,
               group=attention, position=1)
    calm = _q(db, lesson, "calm", "Seems calm during the lesson", category=wellbeing, position=2)
    anxiety = _q(db, lesson, "anxiety", "Signs of anxiety", lo=0, hi=3, position=3)
    change = _q(db, lesson, "chg", "How has functioning changed", qtype="change", position=4)
    kid_stage = _stage(db, other, "How are you today?", position=2)
    db.add(StageRespondent(stage_id=kid_stage.id, email=KID))
    feel = _q(db, kid_stage, "feel", "I feel calm", roles=("student",))

    archived = _project(db, "Spring term support", status="finished", archived=True)
    spring = _stage(db, archived, "Spring check-in")
    _q(db, spring, "spring_q", "Archived question")

    hidden = _project(db, "Hidden project")
    _member(db, hidden, MANAGER, "teacher")          # respondent-only membership: not listed
    hidden_stage = _stage(db, hidden, "Hidden check-in")
    secret = _q(db, hidden_stage, "secret", "Secret question")
    empty_project = _project(db, "New support plan", status="draft")
    _stage(db, empty_project, "Untitled questionnaire", setup="draft")
    db.commit()
    return {k: v.id for k, v in locals().items() if hasattr(v, "id") and not isinstance(v, type)}


def _get(db, model, ident):
    db.expire_all()
    return db.get(model, ident)


# --------------------------------------------------------------------------- questionnaire list + Duplicate

def test_questionnaire_list_uses_lifecycle_statuses_drafts_first_and_status_counts(app, db, new_client, login,
                                                                                   world):
    client = _owner(new_client, login)
    page = client.get(f"/admin/projects/{world['autumn']}/questionnaires").text
    assert "Autumn term support · 3 active · 1 draft" in page               # Round 13 status words
    rows = re.findall(r'<article id="dup-(\d+)"', page)
    assert rows[0] == str(world["eot"])                                    # drafts first
    eot_row = page[page.index(f'id="dup-{world["eot"]}"'):page.index(f'id="dup-{world["teacher"]}"')]
    assert 'class="badge warn">Draft<' in eot_row and "Continue setup" in eot_row
    assert f'href="/admin/stages/{world["eot"]}"' in eot_row                # manual draft → editor
    teacher_row = page[page.index(f'id="dup-{world["teacher"]}"'):]
    assert 'class="badge ok">Active<' in teacher_row and ">Open<" in teacher_row
    assert "Weekly · Fridays" in teacher_row and "18 Sep–18 Dec 2026" in teacher_row
    assert "No submissions yet" in teacher_row and "Duplicate…" in teacher_row


def test_questionnaire_list_shows_last_submission_and_who_answers(app, db, new_client, login, world):
    user = db.scalar(select(User).where(User.email == TEACHER))
    if user is None:
        user = User(email=TEACHER, name="Alice Mercier")
        db.add(user)
        db.flush()
    db.add(Entry(user_id=user.id, stage_id=world["teacher"], answers={"focus": 3},
                 created_at=datetime(2026, 11, 29, 19, 18)))
    db.commit()
    client = _owner(new_client, login)
    page = client.get(f"/admin/projects/{world['autumn']}/questionnaires").text
    row = page[page.index(f'id="dup-{world["teacher"]}"'):]
    assert re.search(r"29 Nov, 21:18", row)                                 # Vilnius local time
    assert ">Teacher<" in row


def test_archived_project_list_is_read_only(app, db, new_client, login, world):
    client = _owner(new_client, login)
    page = client.get(f"/admin/projects/{world['archived']}/questionnaires").text
    assert "Create questionnaire" not in page and "Duplicate…" not in page and "Continue setup" not in page
    assert ">Open<" in page


def test_duplicate_within_project_copies_questions_structure_respondents_and_opens_editor(
        app, db, new_client, login, world):
    client = _owner(new_client, login)
    response = client.post(f"/admin/stages/{world['teacher']}/duplicate", data={
        "csrf_token": csrf(client), "name": "Weekly teacher check-in (copy)", "project_id": "this"})
    assert response.status_code == 303
    copy = db.scalar(select(Stage).where(Stage.campaign_id == world["autumn"]).order_by(Stage.id.desc()))
    assert response.headers["location"] == f"/admin/stages/{copy.id}"
    assert copy.name["en"] == "Weekly teacher check-in (copy)" and copy.setup_state == "draft"
    assert copy.start_date is None and copy.end_date is None and copy.periodicity == "weekly"
    assert [r.email for r in copy.respondents] == [TEACHER]
    question = db.scalar(select(Question).where(Question.stage_id == copy.id))
    assert question.category_id == world["learning_a"] and question.group_id == world["lessons"]
    assert question.link_key is None
    editor = client.get(response.headers["location"]).text
    assert "Questionnaire duplicated" in editor


def test_duplicate_to_another_project_drops_non_members_with_notice(app, db, new_client, login, world):
    client = _owner(new_client, login)
    listing = client.get(f"/admin/projects/{world['autumn']}/questionnaires").text
    targets = re.findall(r'<option value="(\d+)"', listing)
    assert str(world["other"]) in targets and str(world["archived"]) not in targets    # archived not offered
    warned = client.get(f"/admin/projects/{world['autumn']}/questionnaires"
                        f"?duplicate={world['teacher']}&to={world['other']}").text
    assert "will be left out." in warned and "Not a member of Émile&#39;s school-day follow-up" in warned
    response = client.post(f"/admin/stages/{world['teacher']}/duplicate", data={
        "csrf_token": csrf(client), "name": "Teacher copy", "project_id": str(world["other"])})
    assert response.status_code == 303
    assert response.headers["location"] == f"/admin/projects/{world['autumn']}/questionnaires"
    copy = db.scalar(select(Stage).where(Stage.campaign_id == world["other"]).order_by(Stage.id.desc()))
    assert copy.respondents == []                                             # the teacher isn't a member there
    question = db.scalar(select(Question).where(Question.stage_id == copy.id))
    category = db.get(QuestionCategory, question.category_id)
    assert category.project_id == world["other"] and category.labels["en"] == "Learning and participation"
    notice = client.get(response.headers["location"]).text
    assert "Copied to Émile&#39;s school-day follow-up" in notice and "was left out" in notice
    assert f'href="/admin/stages/{copy.id}">Open the copy<' in notice


def test_duplicate_into_archived_project_is_refused(app, db, new_client, login, world):
    client = _owner(new_client, login)
    response = client.post(f"/admin/stages/{world['teacher']}/duplicate", data={
        "csrf_token": csrf(client), "name": "X", "project_id": str(world["archived"])})
    assert response.status_code == 403


# --------------------------------------------------------------------------- visibility tree

def test_tree_lists_managed_and_reader_projects_only(app, db, world):
    from app import tree10
    eot = db.get(Stage, world["eot"])
    tree = tree10.build(db, MANAGER, "en", mode=tree10.REUSE, current_stage=eot)
    names = [root.label for root in tree.roots]
    assert names == ["Autumn term support", "Émile's school-day follow-up"]       # this project first
    assert tree.roots[0].tag == "this_project"
    stages = [child for child in tree.roots[0].children]
    eot_node = next(s for s in stages if s.label == "End-of-term review")
    assert eot_node.tag == "this_questionnaire"
    assert world["secret"] not in tree.questions                                    # respondent-only project
    owner_tree = tree10.build(db, ADMIN, "en", mode=tree10.REUSE, current_stage=eot)
    owner_names = [root.label for root in owner_tree.roots]
    assert "Spring term support" not in owner_names and "New support plan" not in owner_names
    assert "Hidden project" in owner_names


def test_tree_search_is_accent_insensitive_hides_non_matches_and_counts_matches(app, db, world):
    from app import tree10
    eot = db.get(Stage, world["eot"])
    tree = tree10.build(db, ADMIN, "en", mode=tree10.REUSE, current_stage=eot, search="CALME")
    assert tree.matches == 0
    tree = tree10.build(db, ADMIN, "en", mode=tree10.REUSE, current_stage=eot, search="calm")
    assert tree.matches == 2                                                        # Seems calm / I feel calm
    assert not tree.questions[world["calm"]].hidden and tree.questions[world["keeps"]].hidden
    assert ("calm", True) in tree.questions[world["calm"]].parts
    tree = tree10.build(db, ADMIN, "en", mode=tree10.REUSE, current_stage=eot, search="émile's")
    # a project name match keeps the whole branch
    assert not tree.questions[world["keeps"]].hidden and tree.questions[world["focus"]].hidden


def test_no_js_selection_parent_ticks_follow_tristate_and_search_rules(app, db, world):
    from app import tree10
    eot = db.get(Stage, world["eot"])
    tree = tree10.build(db, ADMIN, "en", mode=tree10.REUSE, current_stage=eot)
    lesson_key = f"s{world['lesson']}"
    selected = tree10.apply_selection(tree, picked=[], picked_before=[], nodes=[lesson_key], nodes_before=[])
    assert selected == {world["keeps"], world["calm"], world["anxiety"], world["change"]}
    tree10.reselect(tree, selected)
    node = next(n for n in tree.walk() if n.key == lesson_key)
    assert node.state == "all" and node.open
    # unticking one question under a ticked parent → parent partial
    picked = selected - {world["calm"]}
    selected = tree10.apply_selection(tree, picked=picked, picked_before=selected, nodes=[lesson_key],
                                      nodes_before=[lesson_key])
    tree10.reselect(tree, selected)
    assert node.state == "partial" and world["calm"] not in selected
    # during a search, ticking a parent selects only its matching questions
    tree = tree10.build(db, ADMIN, "en", mode=tree10.REUSE, current_stage=eot, search="calm")
    selected = tree10.apply_selection(tree, picked=[], picked_before=[], nodes=[f"p{world['other']}"],
                                      nodes_before=[])
    assert selected == {world["calm"], world["feel"]}


# --------------------------------------------------------------------------- Reuse questions page

def test_reuse_page_tree_collapsed_footer_empty_and_editor_has_no_library(app, db, new_client, login, world):
    client = _owner(new_client, login)
    editor = client.get(f"/admin/stages/{world['eot']}").text
    assert f'href="/admin/stages/{world["eot"]}/reuse">Reuse questions<' in editor
    assert "?library=1" not in editor and "copy-questions" not in editor
    page = client.get(f"/admin/stages/{world['eot']}/reuse").text
    assert "Projects you manage or can read" in page
    assert '<details class="pk-node"' in page and '<details class="pk-node" data-key="p' in page
    assert " open>" not in page.split('class="pk-tree"')[1].split('class="pk-footer2"')[0]
    assert "No questions selected" in page and "Copies go to the category and group with the same name" in page
    assert re.search(r'value="copy" data-pk-copy disabled>Copy questions<', page)
    assert not re.search(r"<script(?![^>]*\bsrc=)", page.split("<body", 1)[1])    # CSP: no inline scripts


def test_reuse_preview_shows_destinations_near_match_link_default_and_role_warning(
        app, db, new_client, login, world):
    client = _owner(new_client, login)
    query = "&".join(f"pick={world[k]}" for k in ("keeps", "calm", "feel"))
    page = client.get(f"/admin/stages/{world['eot']}/reuse?{query}").text
    footer = page[page.index('class="pk-footer2"'):]
    assert "3 questions selected" in footer and "Copy 3 questions" in footer
    assert "No category “Learning” here. Similar:" in footer
    assert f'name="near_{world["learning"]}" value="create" checked' in footer
    assert f'value="use:{world["learning_a"]}"' in footer
    # existing destinations first: Well-being exists in the project (not yet in this questionnaire) → added
    assert footer.index('B ·</span> Well-being</span>') < footer.index('role="cell">Learning</span>')
    assert "Added to this questionnaire" in footer and ">New<" in footer
    # a source in another project → no link option at all (links stay inside one project)
    assert 'name="link_copies"' not in footer
    assert "1 question is answered by Student, but nobody answers End-of-term review as Student" in footer
    # branches holding selected questions are open, parents partial
    assert f'data-key="p{world["other"]}" open' in page
    assert 'data-mixed aria-checked="mixed"' in page


def test_reuse_copy_places_by_name_creates_missing_and_undo_removes_everything(
        app, db, new_client, login, world):
    client = _owner(new_client, login)
    response = client.post(f"/admin/stages/{world['eot']}/reuse", data={
        "csrf_token": csrf(client), "js": "1", "action": "copy",
        "pick": [str(world["keeps"]), str(world["calm"])]})
    assert response.status_code == 303
    location = response.headers["location"]
    batch = re.search(r"copied=(\d+)", location).group(1)
    copies = list(db.scalars(select(Question).where(Question.stage_id == world["eot"]).order_by(Question.id)))
    assert [q.labels["en"] for q in copies] == ["Keeps attention while instructions are explained",
                                               "Seems calm during the lesson"]
    calm = copies[1]
    assert calm.category_id == world["wellbeing_a"]                         # same name → existing category
    assert db.get(StageCategory, (world["eot"], world["wellbeing_a"])) is not None
    learning_new = db.get(QuestionCategory, copies[0].category_id)
    learning_id = learning_new.id
    assert learning_new.project_id == world["autumn"] and learning_new.labels["en"] == "Learning"
    attention_new = db.get(QuestionGroup, copies[0].group_id)
    attention_id = attention_new.id
    assert attention_new.labels["en"] == "Attention" and attention_new.category_id == learning_new.id
    assert all(q.link_key is None for q in copies)                          # default OFF from another project
    editor = client.get(location.split("#")[0]).text
    assert "2 questions copied" in editor
    assert "New category: Learning, with the group Attention." in editor
    assert f'action="/admin/stages/{world["eot"]}/reuse/{batch}/undo"' in editor
    assert editor.count('class="moved"') == 2 and '<span class="badge ok">New</span>' in editor

    undone = client.post(f"/admin/stages/{world['eot']}/reuse/{batch}/undo", data={"csrf_token": csrf(client)})
    assert undone.status_code == 303 and f"undone={batch}" in undone.headers["location"]
    db.expire_all()
    assert db.scalar(select(Question).where(Question.stage_id == world["eot"])) is None
    assert db.get(QuestionCategory, learning_id) is None and db.get(QuestionGroup, attention_id) is None
    assert db.get(QuestionCategory, world["wellbeing_a"]) is not None     # existing category stays
    assert db.get(StageCategory, (world["eot"], world["wellbeing_a"])) is None   # but leaves this questionnaire
    page = client.get(undone.headers["location"].split("#")[0]).text
    assert "Copy undone" in page and "The 2 copied questions and the new category Learning were removed." in page
    assert client.post(f"/admin/stages/{world['eot']}/reuse/{batch}/undo",
                       data={"csrf_token": csrf(client)}).status_code == 404   # Undo only once


def test_reuse_near_match_choice_uses_existing_category(app, db, new_client, login, world):
    client = _owner(new_client, login)
    response = client.post(f"/admin/stages/{world['eot']}/reuse", data={
        "csrf_token": csrf(client), "js": "1", "action": "copy", "pick": [str(world["keeps"])],
        f"near_{world['learning']}": f"use:{world['learning_a']}"})
    assert response.status_code == 303
    copy = db.scalar(select(Question).where(Question.stage_id == world["eot"]))
    assert copy.category_id == world["learning_a"]
    group = db.get(QuestionGroup, copy.group_id)
    assert group.category_id == world["learning_a"] and group.labels["en"] == "Attention"


def test_reuse_same_project_links_copies_by_default_and_undo_unlinks(app, db, new_client, login, world):
    client = _owner(new_client, login)
    page = client.get(f"/admin/stages/{world['eot']}/reuse?pick={world['focus']}").text
    assert 'name="link_copies" value="1" checked' in page                  # same project → ON
    footer = page.split('class="pk-footer2"')[1]
    assert '<span class="pk-code">A ·</span> Learning and participation' in footer
    assert '<span class="pk-code">A.1 ·</span> During lessons' in footer and "Added to this questionnaire" in footer
    response = client.post(f"/admin/stages/{world['eot']}/reuse", data={
        "csrf_token": csrf(client), "action": "copy", "js": "1", "pick": [str(world["focus"])],
        "link_shown": "1", "link_default": "1", "link_copies": "1"})
    batch = re.search(r"copied=(\d+)", response.headers["location"]).group(1)
    copy = db.scalar(select(Question).where(Question.stage_id == world["eot"]))
    original = db.get(Question, world["focus"])
    assert copy.link_key and copy.link_key == original.link_key
    assert (copy.category_id, copy.group_id) == (world["learning_a"], world["lessons"])   # shared structure
    assert db.get(StageGroup, (world["eot"], world["lessons"])) is not None
    client.post(f"/admin/stages/{world['eot']}/reuse/{batch}/undo", data={"csrf_token": csrf(client)})
    assert _get(db, Question, world["focus"]).link_key is None              # group of one dissolved


def test_reuse_link_checkbox_can_be_switched_off_for_same_project(app, db, new_client, login, world):
    client = _owner(new_client, login)
    client.post(f"/admin/stages/{world['eot']}/reuse", data={
        "csrf_token": csrf(client), "action": "copy", "js": "1", "pick": [str(world["focus"])],
        "link_shown": "1", "link_default": "1"})
    copy = db.scalar(select(Question).where(Question.stage_id == world["eot"]))
    assert copy.link_key is None and _get(db, Question, world["focus"]).link_key is None


# --------------------------------------------------------------------------- structure

def test_create_category_offers_existing_and_adds_existing_group_without_new_category(
        app, db, new_client, login, world):
    client = _owner(new_client, login)
    editor = client.get(f"/admin/stages/{world['eot']}").text
    popover = editor[editor.index('data-create-category'):editor.index("Reuse questions<")]
    assert "Use an existing category" in popover and "Create a new category" in popover
    assert "A · Learning and participation" in popover and "A.1 · During lessons" in popover
    assert "New group…" in popover and "Add to questionnaire" in popover
    before = db.scalar(select(QuestionCategory.id).order_by(QuestionCategory.id.desc()))
    response = client.post(f"/admin/stages/{world['eot']}/structure", data={
        "csrf_token": csrf(client), "category_choice": "existing", "category_id": str(world["learning_a"]),
        "group_id": str(world["lessons"])})
    assert response.status_code == 303
    assert db.scalar(select(QuestionCategory.id).order_by(QuestionCategory.id.desc())) == before
    assert db.get(StageGroup, (world["eot"], world["lessons"])) is not None
    page = client.get(response.headers["location"].split("#")[0]).text
    assert "Added to this questionnaire" in page
    # empty category/group visible immediately, with their empty rows
    assert "No questions in this group yet." in page and "Group · No questions yet" in page
    assert "Delete group" in page


def test_new_category_and_group_are_visible_and_deletable_when_empty(app, db, new_client, login, world):
    client = _owner(new_client, login)
    response = client.post(f"/admin/stages/{world['eot']}/structure", data={
        "csrf_token": csrf(client), "category_name": "Homework and organisation", "group_name": "Planning"})
    page = client.get(response.headers["location"].split("#")[0]).text
    assert "Category and group created" in page
    assert "“Homework and organisation” and its group “Planning” were added to this questionnaire." in page
    assert "Category · No questions yet" in page and "Delete category" in page
    assert page.count("q10-new") == 2
    category = db.scalar(select(QuestionCategory).where(QuestionCategory.project_id == world["autumn"],
                                                        QuestionCategory.code.is_(None)))
    group = db.scalar(select(QuestionGroup).where(QuestionGroup.category_id == category.id))
    category_id, group_id = category.id, group.id
    deleted = client.post(f"/admin/stages/{world['eot']}/structure/delete", data={
        "csrf_token": csrf(client), "node": f"category:{category_id}"})
    assert deleted.status_code == 303 and "removed=category" in deleted.headers["location"]
    db.expire_all()
    assert db.get(QuestionCategory, category_id) is None and db.get(QuestionGroup, group_id) is None


def test_delete_empty_group_used_by_another_questionnaire_only_removes_it_here(
        app, db, new_client, login, world):
    client = _owner(new_client, login)
    H.select_group(db, db.get(Stage, world["eot"]), db.get(QuestionGroup, world["lessons"]))
    db.commit()
    response = client.post(f"/admin/stages/{world['eot']}/structure/delete", data={
        "csrf_token": csrf(client), "node": f"group:{world['lessons']}"})
    assert response.status_code == 303 and "removed_scope=here" in response.headers["location"]
    db.expire_all()
    assert db.get(StageGroup, (world["eot"], world["lessons"])) is None
    assert db.get(QuestionGroup, world["lessons"]) is not None
    page = client.get(response.headers["location"]).text
    assert "was removed from this questionnaire. Other questionnaires of the project still use it." in page
    # a group with questions in this questionnaire is never deleted
    refused = client.post(f"/admin/stages/{world['teacher']}/structure/delete", data={
        "csrf_token": csrf(client), "node": f"group:{world['lessons']}"})
    assert "structure_error=not_empty" in refused.headers["location"]
    assert _get(db, StageGroup, (world["teacher"], world["lessons"])) is not None


def test_wizard_structure_step_moves_ticked_questions_into_existing_category_and_stays(
        app, db, new_client, login, world):
    client = _owner(new_client, login)
    stage = db.get(Stage, world["eot"])
    stage.wizard_step = 3
    q = _q(db, stage, "eot_note", "Anything else to note?", qtype="text")
    db.commit()
    page = client.get(f"/admin/stages/{world['eot']}/setup/3").text
    assert "Put ticked questions in a category" in page and "Use an existing category" in page
    assert f'name="question_ids" value="{q.id}" checked' in page and "Not in a category" in page
    response = client.post(f"/admin/stages/{world['eot']}/setup/3", data={
        "csrf_token": csrf(client), "action": "structure", "category_choice": "existing",
        "category_id": str(world["wellbeing_a"]), "question_ids": str(q.id)})
    assert response.status_code == 303 and "/setup/3?" in response.headers["location"]
    assert _get(db, Question, q.id).category_id == world["wellbeing_a"]
    after = client.get(response.headers["location"]).text
    assert "Categories in this questionnaire" in after and "Added to this questionnaire" in after


# --------------------------------------------------------------------------- linked questions

def _link(db, *ids):
    """One link group (``Question.link_key`` is the link identity)."""
    for qid in ids:
        db.get(Question, qid).link_key = f"lg_test_{ids[0]}"
    db.commit()


def test_question_form_has_linked_section_and_no_link_key_or_same_indicator(app, db, new_client, login, world):
    _link(db, world["focus"], world["keeps"])
    client = _owner(new_client, login)
    page = client.get(f"/admin/questions/{world['focus']}/edit").text
    section = page[page.index('class="q9-options pk-linked"'):]
    section = section[:section.index("</section>")]
    assert "Linked questions" in section and "with a line for each role" in section
    assert "Keeps attention while instructions are explained" in section
    assert "Émile&#39;s school-day follow-up · Lesson check-in · Teacher · Scale 0–4" in section
    assert f'name="unlink" value="{world["keeps"]}"' in section and "Link similar question" in section
    assert 'name="link_key"' not in page and "Same indicator" not in page


def test_linked_section_hides_questions_of_projects_the_user_cannot_open(app, db, new_client, login, world):
    _link(db, world["focus"], world["secret"])
    client = new_client()
    assert login(client, MANAGER, name="Manager").status_code == 303
    client.cookies.set("lang", "en")
    page = client.get(f"/admin/questions/{world['focus']}/edit").text
    assert "Secret question" not in page
    assert "1 more linked question in a project you can’t open." in page


def test_link_dialog_lists_only_this_projects_chartable_questions_flags_incompatible_and_linked(
        app, db, new_client, login, world):
    _link(db, world["focus"], world["homework"])
    client = new_client()
    assert login(client, MANAGER, name="Manager").status_code == 303
    client.cookies.set("lang", "en")
    picks = "&".join(f"link_pick={world[k]}" for k in ("follow", "anx", "daychg"))
    page = client.get(f"/admin/questions/{world['focus']}/edit?link=1&{picks}").text
    dialog = page[page.index('class="pk-dialog"'):]
    assert "Link similar question" in dialog and "Scale 0–4" in dialog
    # Owner: links only inside the current project — other projects are not shown at all
    for absent in ("Émile&#39;s school-day follow-up", "Keeps attention", "Signs of anxiety", "Secret question",
                   "Archived question", "Weekly teacher check-in"):
        assert absent not in dialog, absent
    home_row = dialog[dialog.index(f'data-q="{world["homework"]}"'):][:900]
    assert "is-linked" in dialog.split(f'data-q="{world["homework"]}"')[0][-200:]
    assert "checked disabled" in home_row and "Already linked" in home_row
    anx_row = dialog[dialog.index(f'data-q="{world["anx"]}"'):][:1500]
    assert "Different scale (0–3)" in anx_row
    assert "“I felt anxious” uses scale 0–3, “How focused was Emile during the lesson?” uses 0–4" in anx_row
    chg_row = dialog[dialog.index(f'data-q="{world["daychg"]}"'):][:1500]
    assert "is a Change question" in chg_row and "Pick a Scale question." in chg_row
    assert "3 questions selected" in dialog and "2 can’t be linked." in dialog
    assert re.search(r'value="link_apply" formnovalidate data-pk-apply disabled', dialog)
    # every control of the dialog belongs to the question form (works without JS)
    assert 'name="link_pick" value="%d" form="q9-qform"' % world["follow"] in dialog


def test_link_dialog_flags_a_second_question_of_an_already_linked_questionnaire(app, db, new_client, login, world):
    _link(db, world["focus"], world["follow"])
    client = _owner(new_client, login)
    page = client.get(f"/admin/questions/{world['focus']}/edit?link=1&link_pick={world['helpq']}").text
    row = page[page.index(f'data-q="{world["helpq"]}"'):][:1500]
    assert "data-problem" in page.split(f'data-q="{world["helpq"]}"')[1][:40]
    assert "Same questionnaire as a linked question" in row
    assert "Can’t link two questions from the same questionnaire (Daily student reflection)." in row


def test_link_targets_in_another_project_are_refused_even_when_visible(app, db, new_client, login, world):
    client = _owner(new_client, login)
    base = {"csrf_token": csrf(client), "label_en": "How focused was Emile during the lesson?", "roles_shown": "1",
            "roles": "teacher", "min": "0", "max": "4", "allow_na_shown": "1", "allow_na": "1",
            "placement": f"group:{world['lessons']}"}
    saved = client.post(f"/admin/questions/{world['focus']}", data={**base, "indicator_id": str(world["keeps"]),
                                                                    "action": "save"})
    assert saved.status_code == 422
    applied = client.post(f"/admin/questions/{world['focus']}", data={**base, "action": "link_apply",
                                                                      "link_pick": [str(world["keeps"])]})
    assert applied.status_code == 422 and f'name="indicator_id" value="{world["keeps"]}"' not in applied.text
    assert _get(db, Question, world["focus"]).link_key is None and db.get(Question, world["keeps"]).link_key is None


def test_reuse_from_another_project_never_links_even_if_forced(app, db, new_client, login, world):
    client = _owner(new_client, login)
    page = client.get(f"/admin/stages/{world['eot']}/reuse?pick={world['focus']}&pick={world['calm']}").text
    assert 'name="link_copies"' not in page                     # mixed selection: option hidden
    client.post(f"/admin/stages/{world['eot']}/reuse", data={
        "csrf_token": csrf(client), "action": "copy", "js": "1", "pick": [str(world["focus"]), str(world["calm"])],
        "link_shown": "1", "link_default": "0", "link_copies": "1"})
    copies = list(db.scalars(select(Question).where(Question.stage_id == world["eot"])))
    assert len(copies) == 2 and all(q.link_key is None for q in copies)
    assert _get(db, Question, world["focus"]).link_key is None and db.get(Question, world["calm"]).link_key is None


def test_link_apply_then_save_merges_link_groups(app, db, new_client, login, world):
    client = _owner(new_client, login)
    base = {"csrf_token": csrf(client), "label_en": "How focused was Emile during the lesson?",
            "roles_shown": "1", "roles": "teacher", "min": "0", "max": "4", "allow_na_shown": "1",
            "allow_na": "1", "placement": f"group:{world['lessons']}"}
    rejected = client.post(f"/admin/questions/{world['focus']}", data={
        **base, "action": "link_apply", "link_pick": [str(world["anx"])]})
    assert rejected.status_code == 422 and "Some ticked questions can’t be linked" in rejected.text
    applied = client.post(f"/admin/questions/{world['focus']}", data={
        **base, "action": "link_apply", "link_pick": [str(world["follow"])]})
    assert applied.status_code == 200
    assert f'name="indicator_id" value="{world["follow"]}"' in applied.text
    assert "Link changes are saved with Save question." in applied.text
    assert _get(db, Question, world["focus"]).link_key is None               # nothing saved yet
    saved = client.post(f"/admin/questions/{world['focus']}", data={
        **base, "indicator_id": str(world["follow"]), "action": "save"})
    assert saved.status_code == 303
    focus, keeps = _get(db, Question, world["focus"]), db.get(Question, world["follow"])
    assert focus.link_key and focus.link_key == keeps.link_key


def test_unlink_is_pending_until_save(app, db, new_client, login, world):
    _link(db, world["focus"], world["keeps"])
    client = _owner(new_client, login)
    base = {"csrf_token": csrf(client), "label_en": "How focused was Emile during the lesson?",
            "roles_shown": "1", "roles": "teacher", "min": "0", "max": "4", "allow_na_shown": "1",
            "allow_na": "1", "placement": f"group:{world['lessons']}"}
    pending = client.post(f"/admin/questions/{world['focus']}", data={**base, "unlink": str(world["keeps"])})
    assert pending.status_code == 200 and f'name="unlinked" value="{world["keeps"]}"' in pending.text
    assert "Not linked to other questions." in pending.text
    assert _get(db, Question, world["focus"]).link_key is not None
    saved = client.post(f"/admin/questions/{world['focus']}", data={
        **base, "unlinked": str(world["keeps"]), "action": "save"})
    assert saved.status_code == 303
    assert _get(db, Question, world["focus"]).link_key is None and db.get(Question, world["keeps"]).link_key is None


def test_shape_change_incompatible_with_linked_question_is_refused(app, db, new_client, login, world):
    _link(db, world["focus"], world["keeps"])
    client = _owner(new_client, login)
    response = client.post(f"/admin/questions/{world['focus']}", data={
        "csrf_token": csrf(client), "label_en": "How focused was Emile during the lesson?",
        "roles_shown": "1", "roles": "teacher", "min": "0", "max": "6", "allow_na_shown": "1",
        "placement": f"group:{world['lessons']}", "action": "save"})
    assert response.status_code == 422 and _get(db, Question, world["focus"]).max == 4


# --------------------------------------------------------------------------- archived = read-only

def test_archived_project_editor_hides_edit_controls_and_forms_are_forbidden(app, db, new_client, login, world):
    client = _owner(new_client, login)
    spring = db.scalar(select(Stage).where(Stage.campaign_id == world["archived"]))
    question = db.scalar(select(Question).where(Question.stage_id == spring.id))
    editor = client.get(f"/admin/stages/{spring.id}").text
    assert "Add question" not in editor and "Reuse questions" not in editor and "Create category" not in editor
    assert "Move to…" not in editor and "/edit\">Edit<" not in editor
    assert client.get(f"/admin/questions/{question.id}/edit").status_code == 403
    assert client.get(f"/admin/stages/{spring.id}/reuse").status_code == 403


# --------------------------------------------------------------------------- review fixes

def _qform_base(client, world):
    return {"csrf_token": csrf(client), "label_en": "How focused was Emile during the lesson?", "roles_shown": "1",
            "roles": "teacher", "min": "0", "max": "4", "allow_na_shown": "1", "allow_na": "1",
            "placement": f"group:{world['lessons']}", "action": "save"}


def test_forged_link_targets_outside_the_users_tree_are_refused(app, db, new_client, login, world):
    client = new_client()
    assert login(client, MANAGER, name="Manager").status_code == 303
    client.cookies.set("lang", "en")
    spring_q = db.scalar(select(Question).where(Question.key == "spring_q")).id
    for forged in (world["secret"], spring_q, world["keeps"], world["homework"]):  # invisible / archived /
        response = client.post(f"/admin/questions/{world['focus']}", data={   # other project; homework: allowed
            **_qform_base(client, world), "indicator_id": str(forged)})
        if forged == world["homework"]:
            assert response.status_code == 303
        else:
            assert response.status_code == 422, forged
    assert _get(db, Question, world["secret"]).link_key is None and db.get(Question, spring_q).link_key is None


def test_forged_unlink_of_a_question_outside_the_group_is_refused(app, db, new_client, login, world):
    _link(db, world["keeps"], world["calm"])          # a group the edited question is not part of
    client = _owner(new_client, login)
    response = client.post(f"/admin/questions/{world['focus']}", data={
        **_qform_base(client, world), "unlinked": str(world["keeps"])})
    assert response.status_code == 422
    assert _get(db, Question, world["keeps"]).link_key == db.get(Question, world["calm"]).link_key


def test_undo_requires_csrf(app, db, new_client, login, world):
    client = _owner(new_client, login)
    response = client.post(f"/admin/stages/{world['eot']}/reuse", data={
        "csrf_token": csrf(client), "js": "1", "action": "copy", "pick": [str(world["calm"])]})
    batch = re.search(r"copied=(\d+)", response.headers["location"]).group(1)
    refused = client.post(f"/admin/stages/{world['eot']}/reuse/{batch}/undo", data={})
    assert refused.status_code == 403
    assert db.scalar(select(Question).where(Question.stage_id == world["eot"])) is not None


def test_undo_never_deletes_a_later_question_that_reuses_a_copy_id(app, db, new_client, login, world):
    client = _owner(new_client, login)
    response = client.post(f"/admin/stages/{world['eot']}/reuse", data={
        "csrf_token": csrf(client), "js": "1", "action": "copy", "pick": [str(world["calm"])]})
    batch = re.search(r"copied=(\d+)", response.headers["location"]).group(1)
    copy = db.scalar(select(Question).where(Question.stage_id == world["eot"]))
    copy_id = copy.id
    db.delete(copy)                                   # the copy is deleted by hand …
    db.commit()
    later = Question(id=copy_id, key="later_q", type="text", required=False, position=9, hidden=False,
                     labels=_labels("Written later"), roles=["teacher"], stage_id=world["eot"])
    db.add(later)                                     # … and its id is reused by a new question
    db.commit()
    client.post(f"/admin/stages/{world['eot']}/reuse/{batch}/undo", data={"csrf_token": csrf(client)})
    assert _get(db, Question, copy_id) is not None and db.get(Question, copy_id).key == "later_q"


def test_new_questionnaire_and_duplicate_survive_a_stale_mode_marker(app, db, new_client, login, world):
    from sqlalchemy import func
    next_id = (db.scalar(select(func.max(Stage.id))) or 0) + 1
    db.add(Setting(key=f"r9q.stage.{next_id}", value="guided"))      # left over by a deleted questionnaire
    db.add(Setting(key=f"r9q.stage.{next_id + 1}", value="guided"))
    db.commit()
    client = _owner(new_client, login)
    created = client.post(f"/admin/projects/{world['autumn']}/questionnaires/new",
                          data={"csrf_token": csrf(client), "mode": "manual"})
    assert created.status_code == 303 and created.headers["location"] == f"/admin/stages/{next_id}"
    assert _get(db, Setting, f"r9q.stage.{next_id}").value == "manual"
    duplicated = client.post(f"/admin/stages/{world['teacher']}/duplicate", data={
        "csrf_token": csrf(client), "name": "Copy", "project_id": "this"})
    assert duplicated.status_code == 303 and _get(db, Setting, f"r9q.stage.{next_id + 1}").value == "manual"


def test_duplicate_never_creates_questionnaires_in_finished_projects(app, db, new_client, login, world):
    finished = _project(db, "Finished project", status="finished")
    finished_stage = _stage(db, finished, "Old check-in")
    db.commit()
    client = _owner(new_client, login)
    listing = client.get(f"/admin/projects/{world['autumn']}/questionnaires").text
    assert f'<option value="{finished.id}"' not in listing
    into = client.post(f"/admin/stages/{world['teacher']}/duplicate", data={
        "csrf_token": csrf(client), "name": "X", "project_id": str(finished.id)})
    assert into.status_code == 403
    here = client.post(f"/admin/stages/{finished_stage.id}/duplicate", data={
        "csrf_token": csrf(client), "name": "X", "project_id": "this"})
    assert here.status_code == 403
    assert db.scalar(select(func_count()).select_from(Stage).where(Stage.campaign_id == finished.id)) == 1


def func_count():
    from sqlalchemy import func
    return func.count()


# --------------------------------------------------------------------------- visual QA (D1, D2, D4, D5)

def test_visual_qa_title_popover_tree_indent_and_search_lines(app, db, new_client, login, world):
    from pathlib import Path
    css = (Path(__file__).resolve().parents[1] / "app" / "static" / "q9.css").read_text()
    assert ".q10-page-head h1{margin:0;font-size:30px;letter-spacing:-.025em}" in css          # D1 = admin title
    assert "@media(max-width:760px){.q10-page-head h1{font-size:25px}}" in css
    assert "[data-dup-warning]:empty{display:none}" in css                                    # D2
    assert ".pk-row>.pk-chev-space+.pk-hit.no-check{padding-left:28px}" in css               # D4
    client = _owner(new_client, login)
    listing = client.get(f"/admin/projects/{world['autumn']}/questionnaires").text
    assert '<header class="page-head9 q10-page-head"><div><h1>Questionnaires</h1>' in listing
    page = client.get(f"/admin/stages/{world['eot']}/reuse?search=calm").text
    search = page[page.index('class="pk-search"'):page.index('class="pk-scope"')]
    assert search.count('class="pk-result"') == 1                                             # D5: one paragraph
    assert '<span class="pk-rule" data-pk-rule>Ticking a project' in search
    tree = page[page.index('class="pk-tree"'):]
    assert '<span class="pk-chev-space"></span><span class="pk-hit no-check">' in tree       # "This questionnaire"
