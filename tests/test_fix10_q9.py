"""fix10 (q9 scope): wizard / manual editor / question forms / structure library layout fixes.

Every test here fails on the round-9 int7 baseline (/home/claude/int7-base)."""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from sqlalchemy import select

from app import hierarchy as H
from app.db import (ProjectMember, Question, QuestionCategory, QuestionGroup, Stage,
                    StageRespondent)
from tests.conftest import ADMIN, csrf
from tests.test_round9_quest import _labels, _owner, add_stage, new_project

ROOT = Path(__file__).resolve().parents[1]

CSS = (Path(__file__).resolve().parents[1] / "app" / "static" / "q9.css").read_text()
# Desktop rules only: drop comments and @media blocks.
DESKTOP = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "",
                 re.sub(r"/\*.*?\*/", "", CSS, flags=re.S))


def _rule(selector: str) -> str:
    """Declarations of the last rule whose selector list contains `selector` exactly."""
    found = ""
    for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", DESKTOP):
        selectors = [part.strip() for part in match.group(1).split(",")]
        if selector in selectors:
            found = match.group(2)
    return found


def _questions(db, stage, count, **extra):
    db.add_all([Question(key=f"fx_{stage.id}_{index}", type="text", required=False,
                         position=index, hidden=False, labels=_labels(f"Question {index}"),
                         roles=["teacher"], max_length=500, stage_id=stage.id, **extra)
                for index in range(1, count + 1)])


def test_stepper_marks_done_steps_green_and_current_blue():
    assert "var(--ok)" in _rule(".q9-stepper li.done>span")
    # green line after every done step (fix10 Q1: up to the current step when all are done)
    assert "var(--ok)" in _rule(".q9-stepper li.done+li::before")
    assert "var(--accent)" in _rule(".q9-stepper li.current>span")
    assert "justify-items:center" in _rule(".q9-stepper li")  # label under the circle


def test_form_spacing_inputs_and_neutral_summary_follow_the_mockup():
    assert "gap:22px" in _rule(".q9-form-card")
    assert "gap:22px" in _rule(".q9-wizard-card")
    assert "gap:14px" in _rule(".q9-options")
    control = _rule(".q9-main input:not([type=checkbox]):not([type=radio]):not([type=hidden])")
    assert "height:40px" in control and "var(--border-strong)" in control
    assert "var(--surface-2)" in _rule(".q9-inline-summary")  # "Keep a plain list" grey
    assert "var(--surface-2)" in _rule(".q9-preview-scale .na")  # N/A grey
    assert "width:120px" in _rule(".q9-main .q9-decimals select")
    assert "width:100%" in _rule(".q9-structure-preview aside .btn")
    actions = _rule(".q9-form-actions")
    assert "justify-content:flex-end" in actions
    assert "margin-right:auto" not in CSS.split(".q9-form-actions .btn")[1].split("}")[0]
    assert "display:block" in _rule(".q9-editor-head>div:first-child")


def test_structure_step_has_divider_panel_and_skip_does_not_create_structure(
        app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    _questions(db, stage, 3)
    db.commit()
    page = client.get(f"/admin/stages/{stage.id}/setup/3").text
    assert 'class="q9-divider"' in page and "or organise now" in page
    assert 'class="q9-structure-head"><strong>Questions</strong>' in page   # Round 10 sheet 08 wording
    assert ">Category name<" in page
    assert 'value="skip"' in page
    response = client.post(f"/admin/stages/{stage.id}/setup/3", data={
        "csrf_token": csrf(client), "action": "skip", "category_name": "Typed by mistake",
        "question_ids": [str(q.id) for q in db.scalars(select(Question).where(
            Question.stage_id == stage.id))]})
    assert response.status_code == 303 and response.headers["location"].endswith("/setup/4")
    db.expire_all()
    assert db.scalar(select(QuestionCategory).where(
        QuestionCategory.project_id == project.id)) is None


def test_review_blockers_are_plain_lines_not_a_bulleted_list(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=None)
    stage = add_stage(db, project)
    stage.setup_state = "draft"                  # Round 13: a launched questionnaire shows its status instead
    db.commit()
    page = client.get(f"/admin/stages/{stage.id}/setup/5").text
    block = page[page.index('class="q9-readiness warn"'):]
    block = block[:block.index('class="q9-launch-choice"')]
    assert "Not ready to launch" in block
    assert "<ul" not in block and "<li" not in block
    assert block.count("<p>") >= 1


def test_wizard_question_list_is_shortened_for_long_plain_lists(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    _questions(db, stage, 40)
    db.commit()
    page = client.get(f"/admin/stages/{stage.id}/setup/2").text
    assert page.count("/edit\">Edit</a>") == 15
    assert "Show all 40 questions" in page and 'href="?all=1#questions"' in page
    full = client.get(f"/admin/stages/{stage.id}/setup/2?all=1").text
    assert full.count("/edit\">Edit</a>") == 40
    assert "Show all 40 questions" not in full
    # mockup admin-09 toolbar: grey band with Add question + Create category
    assert f'href="/admin/stages/{stage.id}/setup/3">Create category<' in page


def test_wizard_question_list_groups_long_structured_lists(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    category = QuestionCategory(project_id=project.id, position=1,
                                labels=_labels("Learning"), direction="better")
    db.add(category)
    db.flush()
    _questions(db, stage, 30, category_id=category.id)
    db.commit()
    page = client.get(f"/admin/stages/{stage.id}/setup/2").text
    assert 'class="q9-tree-section"' in page and 'class="q9-tree-section" open' not in page
    assert "Category · 30 questions" in page


def test_editor_category_and_group_rows_offer_add_group_and_add_question(
        app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    category = QuestionCategory(project_id=project.id, position=1,
                                labels=_labels("Learning"), direction="better")
    db.add(category)
    db.flush()
    group = QuestionGroup(category_id=category.id, position=1,
                          labels=_labels("Lessons"), direction="better")
    db.add(group)
    db.flush()
    _questions(db, stage, 2, category_id=category.id, group_id=group.id)
    H.select_category(db, stage, category)
    H.select_group(db, stage, group)
    db.commit()
    page = client.get(f"/admin/stages/{stage.id}").text
    assert f'questions/new?placement=category:{category.id}"' in page
    assert f'questions/new?placement=group:{group.id}"' in page
    assert f'href="?add_group={category.id}#add-group"' in page
    # The headings setting moved into the grey toolbar band (no separate box above the list).
    toolbar = page[page.index('class="q9-list-toolbar"'):page.index('class="q9-question-list structured"')]
    assert "How headings appear" in toolbar
    # Type picker keeps the placement.
    picker = client.get(f"/admin/stages/{stage.id}/questions/new?placement=group:{group.id}").text
    assert f"type=scale&amp;placement=group%3A{group.id}" in picker
    form = client.get(f"/admin/stages/{stage.id}/questions/new?type=scale&placement=group:{group.id}").text
    assert f'<option value="group:{group.id}" selected' in form
    # Add group: inline form, then a new group inside the existing category, no question moves.
    opened = client.get(f"/admin/stages/{stage.id}?add_group={category.id}").text
    assert 'id="add-group"' in opened and f'name="category_id" value="{category.id}"' in opened
    response = client.post(f"/admin/stages/{stage.id}/structure", data={
        "csrf_token": csrf(client), "category_id": str(category.id), "group_name": "Homework"})
    assert response.status_code == 303
    db.expire_all()
    groups = db.scalars(select(QuestionGroup).where(QuestionGroup.category_id == category.id)).all()
    assert sorted(g.labels["en"] for g in groups) == ["Homework", "Lessons"]
    assert db.scalar(select(QuestionCategory).where(
        QuestionCategory.project_id == project.id, QuestionCategory.id != category.id)) is None
    assert all(q.group_id == group.id for q in db.scalars(
        select(Question).where(Question.stage_id == stage.id)))


def test_add_group_rejects_a_foreign_category(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    other = new_project(db, start=date(2027, 1, 1))
    foreign = QuestionCategory(project_id=other.id, position=1,
                               labels=_labels("Foreign"), direction="better")
    db.add(foreign)
    db.commit()
    response = client.post(f"/admin/stages/{stage.id}/structure", data={
        "csrf_token": csrf(client), "category_id": str(foreign.id), "group_name": "X"})
    assert response.status_code == 303 and "structure_error=1" in response.headers["location"]
    db.expire_all()
    assert db.scalar(select(QuestionGroup).where(QuestionGroup.category_id == foreign.id)) is None


def test_structure_library_short_list_opens_as_a_table_with_column_heads(
        app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    category = QuestionCategory(project_id=project.id, position=1, code="A",
                                labels=_labels("Learning"), direction="better")
    db.add(category)
    db.flush()
    db.add(QuestionGroup(category_id=category.id, position=1, labels=_labels("Lessons"),
                         direction="better"))
    db.commit()
    page = client.get(f"/admin/projects/{project.id}/questionnaire-structure").text
    assert 'class="q9-library-section" open' in page
    head = page[page.index('class="q9-library-head"'):]
    head = head[:head.index("</div>")]
    for label in ("Name", "Used in", "Chart direction", "Questions", "Actions"):
        assert f"<span>{label}</span>" in head
    # mockup admin-23 breadcrumb: Project › project › Categories and groups
    crumbs = page[page.index('class="q9-crumbs"'):page.index("</nav>", page.index('class="q9-crumbs"'))]
    assert "/questionnaires\"" not in crumbs and 'aria-current="page">Categories and groups</strong>' in crumbs
    assert 'data-enhance="q9-autosubmit"' in page


def test_number_form_marks_range_optional_and_states_default(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    db.commit()
    page = client.get(f"/admin/stages/{stage.id}/questions/new?type=number").text
    assert 'Minimum <span class="muted">optional</span>' in page
    assert "Default: no unit, no range, whole numbers only." in page


# --------------------------------------------------------------------------- round 2 (QA10 defects)

def _weekly_stage(db, project, *, start=date(2027, 1, 8)):
    stage = add_stage(db, project)
    stage.periodicity = "weekly"
    stage.start_date = start  # a Friday
    stage.reminder_time = "16:00"
    db.add(ProjectMember(project_id=project.id, email="alice.q9@example.org", role="teacher",
                         is_admin=False, read_access=False, added_by=ADMIN))
    db.add(StageRespondent(stage_id=stage.id, email="alice.q9@example.org"))
    return stage


def test_cr2_enter_in_category_name_continues_and_keeps_the_category(app, db, new_client, login):
    """Implicit submission uses the first submit button of the form: it must be "continue"."""
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    _questions(db, stage, 2)
    db.commit()
    page = client.get(f"/admin/stages/{stage.id}/setup/3").text
    form = page[page.index('<form class="card q9-wizard-card"'):]
    form = form[:form.index("</form>")]
    own_buttons = [b for b in re.findall(r"<button[^>]*>", form) if " form=" not in b]
    # Round 10 (sheet 08): the panel's own button "Move ticked questions" comes first, so Enter in the
    # category name creates the category (and stays on step 3) instead of losing what was typed.
    assert 'value="structure"' in own_buttons[0]
    assert 'value="skip" form="q9-skip-structure"' in form
    assert '<form id="q9-skip-structure" method="post"' in page
    # What the browser sends on Enter: the default button's name/value with the typed fields.
    response = client.post(f"/admin/stages/{stage.id}/setup/3", data={
        "csrf_token": csrf(client), "action": "structure", "category_name": "Typed then Enter",
        "group_name": ""})
    assert response.status_code == 303 and "/setup/3?" in response.headers["location"]
    db.expire_all()
    assert db.scalar(select(QuestionCategory).where(
        QuestionCategory.project_id == project.id)).labels["en"] == "Typed then Enter"
    # Continue with a typed name still keeps it too.
    response = client.post(f"/admin/stages/{stage.id}/setup/3", data={
        "csrf_token": csrf(client), "action": "continue", "category_name": "Typed then Continue",
        "group_name": ""})
    assert response.status_code == 303 and response.headers["location"].endswith("/setup/4")
    db.expire_all()
    assert {c.labels["en"] for c in db.scalars(select(QuestionCategory).where(
        QuestionCategory.project_id == project.id))} == {"Typed then Enter", "Typed then Continue"}


def test_d6_counts_use_singular_forms(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    category = QuestionCategory(project_id=project.id, position=1, labels=_labels("Learning"),
                                direction="better")
    db.add(category)
    db.flush()
    group = QuestionGroup(category_id=category.id, position=1, labels=_labels("Notes"),
                          direction="better")
    db.add(group)
    db.flush()
    _questions(db, stage, 1, category_id=category.id, group_id=group.id)
    H.select_category(db, stage, category)
    H.select_group(db, stage, group)
    db.commit()
    editor = client.get(f"/admin/stages/{stage.id}").text
    assert "Group · 1 question<" in editor and "1 questions" not in editor
    library = client.get(f"/admin/projects/{project.id}/questionnaire-structure").text
    assert ">1 questionnaire<" in library and "1 questionnaires" not in library
    assert "1 group<" in library and "1 groups" not in library
    assert "1 category<" in library and "1 categories" not in library


def test_d15_d40_d38_rows_have_no_fake_drag_handle_show_ranges_and_names(
        app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    category = QuestionCategory(project_id=project.id, position=1, code="A",
                                labels=_labels("Learning"), direction="better")
    db.add(category)
    db.flush()
    group = QuestionGroup(category_id=category.id, position=1, code="A.1",
                          labels=_labels("During lessons"), direction="better")
    db.add(group)
    db.flush()
    H.select_category(db, stage, category)
    H.select_group(db, stage, group)
    db.add_all([
        Question(key="d40_scale", type="scale", required=True, position=1, hidden=False,
                 labels=_labels("Focus"), roles=["teacher"], min=0, max=4, stage_id=stage.id),
        Question(key="d40_change", type="change", required=True, position=2, hidden=False,
                 labels=_labels("Change"), roles=["teacher"], stage_id=stage.id)])
    db.commit()
    for url in (f"/admin/stages/{stage.id}", f"/admin/stages/{stage.id}/setup/2"):
        page = client.get(url).text
        assert "⠿" not in page and "q9-drag" not in page
        assert "Scale 0–4 ·" in page and "Change −2 to +2 ·" in page
    focus = db.scalar(select(Question).where(Question.key == "d40_scale"))
    form = client.get(f"/admin/questions/{focus.id}/edit").text
    assert f'<option value="group:{group.id}">During lessons · Learning</option>' in form
    assert "A.1 ·" not in form and f'<option value="category:{category.id}">Learning</option>' in form


def test_d5_d12_d43_d31_path_schedule_and_review_texts(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = _weekly_stage(db, project)
    _questions(db, stage, 3)
    db.commit()
    path = client.get(f"/admin/projects/{project.id}/questionnaires/new").text
    assert "<strong>You can switch later.</strong> Both paths" in path
    who = client.get(f"/admin/stages/{stage.id}/setup/1").text
    summary = who[who.index('class="q9-inline-summary"'):]
    assert "once a week" in summary[:summary.index("</div>")]
    schedule = client.get(f"/admin/stages/{stage.id}/setup/4").text
    assert '<details class="q9-details"><summary>Advanced scheduling</summary>' in schedule
    assert "The frequency is weekly." in schedule
    review = client.get(f"/admin/stages/{stage.id}/setup/5").text
    assert "<dd>3 · plain list</dd>" in review
    assert "<dd>Every Friday</dd>" in review and "<dd>Friday at 16:00</dd>" in review
    assert ">Frequency<" in review and ">Reminder<" in review


def test_d31_ready_hint_is_lowercase_and_singular_aware(app):
    t = app.state.translations.translator("en")
    assert t("r9q.review.ready_hint_one", n=1) == "The project covers 1 expected submission."
    assert t("r9q.review.ready_hint_many", n=13) == "The project covers 13 expected submissions."
    block = (Path(__file__).resolve().parents[1] / "app" / "templates" / "q9" /
             "_launch.html").read_text()          # Round 13: shared by wizard step 5 and the Review tab
    assert "pl(rq ~ 'review.ready_hint', expected_count)" in block


def test_d10_d20_d21_editor_toolbar_add_option_and_option_rows(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    other = add_stage(db, project)
    other.position = 2
    db.commit()
    created = client.post(f"/admin/stages/{stage.id}/questions", data={
        "csrf_token": csrf(client), "type": "choice", "key": "d21_choice",
        "label_en": "Setting", "roles_shown": "1", "roles": "teacher",
        "placement": "questionnaire", "multiple_shown": "1",
        "opt_pos": ["1", "2", "3"], "opt_id": ["", "", ""],
        "opt_label_en": ["Whole class", "Small group", "One-to-one"]})
    assert created.status_code == 303
    question = db.scalar(select(Question).where(Question.key == "d21_choice"))
    edit = client.get(f"/admin/questions/{question.id}/edit").text
    assert edit.count('name="opt_pos"') == 3
    assert 'class="btn secondary" type="submit" name="action" value="add_option"' in edit
    editor = client.get(f"/admin/stages/{stage.id}").text
    head = editor[editor.index('class="q9-editor-head"'):editor.index('class="q9-list-toolbar"')
                  if 'class="q9-list-toolbar"' in editor else editor.index("</section>")]
    # Round 10 (sheet 13): "Reuse questions" is its own page; "Add from library" is gone.
    assert f'href="/admin/stages/{stage.id}/reuse">Reuse questions<' in head and "?library=1" not in head
    top_buttons = re.findall(r'<(?:a|summary) class="btn (?:primary|secondary)"', head)
    assert len(top_buttons) == 3  # Add question + Create category + Reuse questions


def test_d18_d19_type_cards_and_side_nav_sizes():
    assert "font-size:15px" in _rule(".q9-editor-side>a")
    assert "font-size:13px" in _rule(".q9-type-card")
    assert "font-size:13px" in _rule(".q9-type-card strong")


def test_d30_short_date_family_on_review_editor_and_overview(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = _weekly_stage(db, project)
    stage.end_date = date(2027, 3, 26)
    stage.setup_state = "draft"                  # Round 13: only a draft offers "Launch on …"
    _questions(db, stage, 1)
    db.commit()
    review = client.get(f"/admin/stages/{stage.id}/setup/5").text
    assert "<dd>8 Jan–26 Mar 2027</dd>" in review
    assert "Launch on 8 Jan" in review and "January" not in review
    section = client.get(f"/admin/stages/{stage.id}?section=review").text
    assert "8 Jan–26 Mar 2027" in section and "2027-01-08" not in section.split("<main", 1)[1].replace('value="2027-01-08"', "")
    overview = client.get(f"/admin/projects/{project.id}/questionnaires").text
    assert "8 Jan–26 Mar 2027" in overview


# --------------------------------------------------------------------------- round 3 (QA11)

def test_n11_c1_editor_breadcrumb_ends_with_current_item(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    db.commit()
    page = client.get(f"/admin/stages/{stage.id}").text
    crumbs = page[page.index('class="q9-crumbs"'):]
    crumbs = crumbs[:crumbs.index("</nav>")]
    assert crumbs.rstrip().endswith('<strong aria-current="page">Check-in</strong>')
    assert f'href="/admin/stages/{stage.id}"' not in crumbs
    rule = _rule(".q9-crumbs strong")
    assert "color:var(--text-2)" in rule and "font-weight:600" in rule


def test_n12_single_respondent_label_is_singular(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = _weekly_stage(db, project)
    db.commit()
    review = client.get(f"/admin/stages/{stage.id}/setup/5").text
    assert "<dt>Respondent</dt>" in review and "<dt>Respondents</dt>" not in review


def test_n17_c2_callout_gap_and_shared_kicker(app, db, new_client, login):
    assert "margin-top:16px" in _rule(".q9-wizard-card>.q9-callout")
    kicker = _rule(".q9-kicker")
    assert "font-size" not in kicker and "letter-spacing" not in kicker
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    db.commit()
    assert 'class="kicker q9-kicker"' in client.get(f"/admin/stages/{stage.id}/setup/1").text


def test_change_type_icon_fits_its_tile():
    """Owner: the "−2…+2" glyph wrapped inside the 38px type tile; use a short glyph that fits."""
    import json, pathlib
    for lang in ("en", "fr", "lt"):
        data = json.loads((ROOT / "app" / "i18n" / f"r9q_{lang}.json").read_text())
        assert data["r9q.type_icon.change"] == "±2"
    assert "white-space:nowrap" in _rule(".q9-type-icon")


def test_g8_q9_section_heads_use_the_shared_token():
    for selector in (".q9-options h2", ".q9-advanced-grid h3", ".q9-respondent-group h3",
                     ".q9-custom-schedules h3"):
        assert "font-size:var(--fs-section)" in _rule(selector), selector
    assert "font-size:20px" in _rule(".q9-editor-head h2")  # card title stays 20px
    assert "font-size:23px" in _rule(".q9-wizard-title h2")  # wizard step title stays 23px


# --------------------------------------------------------------------------- demo-data QA (DEFECTS3)

def _stepper(page):
    block = page[page.index('<ol class="q9-stepper">'):]
    return re.findall(r'<li class="([^"]*)">', block[:block.index("</ol>")])


def test_q1_stepper_marks_only_completed_steps_done(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)  # no respondents, no questions
    db.commit()
    assert _stepper(client.get(f"/admin/stages/{stage.id}/setup/4").text) == ["", "", "", "current", ""]
    step3 = client.get(f"/admin/stages/{stage.id}/setup/3").text
    assert "Recommended for 0 questions" not in step3
    # once filled, the earlier steps turn done
    db.add(ProjectMember(project_id=project.id, email="t.q1@example.org", role="teacher",
                         is_admin=False, read_access=False, added_by=ADMIN))
    db.add(StageRespondent(stage_id=stage.id, email="t.q1@example.org"))
    _questions(db, stage, 2)
    db.commit()
    assert _stepper(client.get(f"/admin/stages/{stage.id}/setup/4").text) == [
        "done", "done", "done", "current", ""]
    assert _stepper(client.get(f"/admin/stages/{stage.id}/setup/2").text) == [
        "done", "current", "", "", ""]


def test_q1_reminder_time_is_a_24h_field_and_bad_time_is_rejected(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    db.commit()
    page = client.get(f"/admin/stages/{stage.id}/setup/4").text
    assert 'id="reminder-time" type="text"' in page and 'value="16:00"' in page
    assert 'type="time"' not in page
    bad = client.post(f"/admin/stages/{stage.id}/setup/4", data={
        "csrf_token": csrf(client), "action": "continue", "start_date": "2027-01-04",
        "end_date": "2027-01-29", "reminders_on": "1", "reminder_time": "4 pm",
        "school_breaks": "exclude"})
    assert bad.status_code == 422
    good = client.post(f"/admin/stages/{stage.id}/setup/4", data={
        "csrf_token": csrf(client), "action": "continue", "start_date": "2027-01-04",
        "end_date": "2027-01-29", "reminders_on": "1", "reminder_time": "17:30",
        "school_breaks": "exclude"})
    assert good.status_code == 303
    db.expire_all()
    assert db.get(Stage, stage.id).reminder_time == "17:30"


def test_q2_number_default_hint_only_when_no_range(app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    db.add(Question(key="q2_num", type="number", required=True, position=1, hidden=False,
                    labels=_labels("Prompts"), roles=["teacher"], min=1, max=5, stage_id=stage.id))
    db.commit()
    question = db.scalar(select(Question).where(Question.key == "q2_num"))
    page = client.get(f"/admin/questions/{question.id}/edit").text
    assert "no range" not in page
    blank = client.get(f"/admin/stages/{stage.id}/questions/new?type=number").text
    assert "Default: no unit, no range, whole numbers only." in blank


def test_q3_q5_library_gap_codes_and_review_actions(app, db, new_client, login):
    assert "margin-top:16px" in _rule(".q9-callout+.q9-table-card")
    assert "color:var(--accent)" in _rule(".q9-review-grid section>.btn.ghost")
    assert "font-size:12px" in _rule(".q9-preview-scale small")
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    category = QuestionCategory(project_id=project.id, position=1, code="A",
                                labels=_labels("Learning"), direction="better")
    db.add(category)
    db.commit()
    page = client.get(f"/admin/projects/{project.id}/questionnaire-structure").text
    assert '<span class="q9-code">A</span>Learning' in page and "A · Learning" not in page


def test_q2_new_number_question_starts_without_range_and_saves_without_one(
        app, db, new_client, login):
    client = _owner(new_client, login)
    project = new_project(db, start=date(2027, 1, 1))
    stage = add_stage(db, project)
    db.commit()
    page = client.get(f"/admin/stages/{stage.id}/questions/new?type=number").text
    assert 'id="number-min" type="number" inputmode="decimal" step="any" name="min" value=""' in page
    saved = client.post(f"/admin/stages/{stage.id}/questions", data={
        "csrf_token": csrf(client), "type": "number", "key": "q2_open", "label_en": "Prompts",
        "roles_shown": "1", "roles": "teacher", "placement": "questionnaire",
        "min": "", "max": "", "decimals": "0", "allow_na_shown": "1", "unit_key": "prompts",
        "unit_label_en": "prompts", "unit_label_fr": "relances", "unit_label_lt": "raginimai"})
    assert saved.status_code == 303
    db.expire_all()
    question = db.scalar(select(Question).where(Question.key == "q2_open"))
    assert question.min is None and question.max is None
