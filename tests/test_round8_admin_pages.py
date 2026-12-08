"""Round-8 admin routes: library, hierarchy editor, change and N/A forms."""
from __future__ import annotations

import re

import pytest
from sqlalchemy import func, select

from app import hierarchy as H
from app.db import (Campaign, Question, QuestionCategory, QuestionGroup, Stage,
                    StageCategory, StageGroup)
from scripts.seed_demo import PROJECT_FR, create_demo
from tests.conftest import ADMIN, csrf
from tests.test_language_purity_all_pages import (_PageText, _authored_values,
                                                   _catalog_phrases, _foreign_hits,
                                                   _literal_i18n_keys)


@pytest.fixture
def r8_admin(app, new_client, login):
    client = new_client()
    assert login(client, ADMIN, name="Owner").status_code == 303
    result = create_demo(app)
    return client, result


def post(client, path, data=None):
    return client.post(path, data={"csrf_token": csrf(client), **(data or {})})


def project_stage(db, project_id):
    project = db.get(Campaign, project_id)
    stage = next(row for row in project.stages if (row.name or {}).get("en") == "Teacher questionnaire per lesson")
    return project, stage


def test_library_crud_order_blocked_delete_and_confirmation(r8_admin, app):
    client, seeded = r8_admin
    pid = seeded["project_id"]
    page = client.get(f"/admin/projects/{pid}?view=library")
    assert page.status_code == 200
    assert "Catégories et groupes" in page.text and "A.1" in page.text
    assert f"/admin/projects/{pid}/edit?library=new-category" in page.text
    hub = client.get(f"/admin/projects/{pid}")
    assert "Catégories et groupes" not in hub.text
    assert 'id="questionnaires"' in hub.text

    created = post(client, f"/admin/projects/{pid}", {
        "r8_action": "library_create", "kind": "category", "label": "Autonomie",
        "code": "Z", "direction": "better"})
    assert created.status_code == 303
    with app.state.sessionmaker() as db:
        category = db.scalar(select(QuestionCategory).where(
            QuestionCategory.project_id == pid, QuestionCategory.code == "Z"))
        assert category.labels == {"fr": "Autonomie", "lt": "Autonomie", "en": "Autonomie"}
        category_id, old_position = category.id, category.position

    assert post(client, f"/admin/projects/{pid}", {
        "r8_action": "library_move", "kind": "category", "item_id": str(category_id),
        "direction": "up"}).status_code == 303
    with app.state.sessionmaker() as db:
        assert db.get(QuestionCategory, category_id).position < old_position

    duplicate = post(client, f"/admin/projects/{pid}", {
        "r8_action": "library_create", "kind": "category", "label": "Deuxième",
        "code": "Z", "direction": "better"})
    assert duplicate.status_code == 422 and "déjà utilisé" in duplicate.text

    assert post(client, f"/admin/projects/{pid}", {
        "r8_action": "library_create", "kind": "group", "label": "Planification",
        "code": "Z.1", "direction": "better",
        "category_id": str(category_id)}).status_code == 303
    with app.state.sessionmaker() as db:
        group = db.scalar(select(QuestionGroup).where(
            QuestionGroup.category_id == category_id, QuestionGroup.code == "Z.1"))
        group_id = group.id

    client.cookies.set("lang", "lt")
    edited = post(client, f"/admin/projects/{pid}", {
        "r8_action": "library_update", "kind": "group", "item_id": str(group_id),
        "label": "Planavimas", "code": "Z.1", "direction": "worse",
        "category_id": str(category_id)})
    assert edited.status_code == 303
    with app.state.sessionmaker() as db:
        group = db.get(QuestionGroup, group_id)
        assert group.labels["lt"] == "Planavimas" and group.labels["fr"] == "Planification"
        assert group.direction == "worse"

    confirm = client.get(f"/admin/projects/{pid}/edit?library=group:{group_id}&delete=1")
    assert confirm.status_code == 200 and "Patvirtinti ištrynimą" in confirm.text
    assert post(client, f"/admin/projects/{pid}", {
        "r8_action": "library_delete", "kind": "group", "item_id": str(group_id)}).status_code == 303
    assert post(client, f"/admin/projects/{pid}", {
        "r8_action": "library_delete", "kind": "category", "item_id": str(category_id)}).status_code == 303

    with app.state.sessionmaker() as db:
        blocked = db.scalar(select(QuestionGroup).join(Question, Question.group_id == QuestionGroup.id)
                            .group_by(QuestionGroup.id).order_by(func.count(Question.id).desc()))
        blocked_id = blocked.id
    blocked_page = client.get(f"/admin/projects/{pid}/edit?library=group:{blocked_id}")
    assert blocked_page.status_code == 200 and "Ištrinti negalima" in blocked_page.text
    assert post(client, f"/admin/projects/{pid}", {
        "r8_action": "library_delete", "kind": "group", "item_id": str(blocked_id)}).status_code == 422


def test_library_show_get_filter_all_categories_and_groups(r8_admin):
    client, seeded = r8_admin
    pid = seeded["project_id"]
    client.cookies.set("lang", "en")
    all_page = client.get(f"/admin/projects/{pid}?view=library")
    assert '<form method="get"' in all_page.text
    assert 'name="show"' in all_page.text
    assert 'class="kind-category"' in all_page.text and 'class="kind-group"' in all_page.text

    categories = client.get(f"/admin/projects/{pid}?view=library&show=categories")
    assert categories.status_code == 200
    assert 'class="kind-category"' in categories.text
    assert 'class="kind-group"' not in categories.text
    assert '<option value="categories" selected>' in categories.text

    groups = client.get(f"/admin/projects/{pid}?view=library&show=groups")
    assert groups.status_code == 200
    assert 'class="kind-group"' in groups.text
    assert 'class="kind-category"' not in groups.text
    assert '<option value="groups" selected>' in groups.text


def test_new_group_inherits_category_direction_unless_overridden(r8_admin, app):
    client, seeded = r8_admin
    pid = seeded["project_id"]
    created = post(client, f"/admin/projects/{pid}", {
        "r8_action": "library_create", "kind": "category", "label": "Risk",
        "code": "DIR", "direction": "worse"})
    assert created.status_code == 303
    with app.state.sessionmaker() as db:
        category = db.scalar(select(QuestionCategory).where(
            QuestionCategory.project_id == pid, QuestionCategory.code == "DIR"))
        category_id = category.id

    inherited = post(client, f"/admin/projects/{pid}", {
        "r8_action": "library_create", "kind": "group", "label": "Inherited",
        "code": "DIR.1", "category_id": str(category_id),
        "inherit_direction": "1", "direction": "better"})
    assert inherited.status_code == 303
    overridden = post(client, f"/admin/projects/{pid}", {
        "r8_action": "library_create", "kind": "group", "label": "Override",
        "code": "DIR.2", "category_id": str(category_id), "direction": "better"})
    assert overridden.status_code == 303
    with app.state.sessionmaker() as db:
        directions = dict(db.execute(select(QuestionGroup.code, QuestionGroup.direction).where(
            QuestionGroup.category_id == category_id)).all())
    assert directions == {"DIR.1": "worse", "DIR.2": "better"}


def test_questionnaire_tree_selection_display_placement_and_change_linking(r8_admin, app):
    client, seeded = r8_admin
    pid = seeded["project_id"]
    with app.state.sessionmaker() as db:
        project, stage = project_stage(db, pid)
        category = H.create_category(db, pid, labels={"fr": "Essai", "lt": "Bandymas", "en": "Trial"},
                                     code="Z", direction="better")
        group = H.create_group(db, category, labels={"fr": "Groupe essai", "lt": "Bandomoji grupė",
                                                     "en": "Trial group"}, code="Z.1")
        db.commit()
        sid, category_id, group_id = stage.id, category.id, group.id

    picker = client.get(f"/admin/stages/{sid}?library=1")
    assert picker.status_code == 200 and "Groupe essai" in picker.text
    added = post(client, f"/admin/stages/{sid}", {
        "r8_action": "library_add", "group_id": str(group_id)})
    assert added.status_code == 303
    with app.state.sessionmaker() as db:
        assert db.get(StageCategory, (sid, category_id)) is not None
        assert db.get(StageGroup, (sid, group_id)) is not None

    assert post(client, f"/admin/stages/{sid}", {
        "r8_action": "display", "show_categories": "1", "show_groups": "1"}).status_code == 303
    with app.state.sessionmaker() as db:
        stage = db.get(Stage, sid)
        assert stage.show_categories is True and stage.show_groups is True

    created = post(client, f"/admin/stages/{sid}/questions", {
        "type": "change", "key": "trial_change", "label_fr": "Évolution depuis le début",
        "roles_shown": "1", "roles": "teacher", "required": "1",
        "allow_na_shown": "1", "allow_na": "1", "placement": f"group:{group_id}"})
    assert created.status_code == 303
    with app.state.sessionmaker() as db:
        question = db.scalar(select(Question).where(Question.key == "trial_change"))
        assert question.type == "change" and question.allow_na is True
        assert (question.category_id, question.group_id) == (category_id, group_id)
        qid = question.id

    tree = client.get(f"/admin/stages/{sid}")
    assert tree.status_code == 200
    # Round 10: "Ajouter depuis la bibliothèque" removed — "Créer une catégorie" offers existing categories/groups.
    for text in ("Essai", "Groupe essai", "Évolution depuis le début", "Utiliser une catégorie existante",
                 "Afficher les catégories", "Affichage des titres", "Déplacer"):
        assert text in tree.text

    change_form = client.get(f"/admin/questions/{qid}/edit")
    assert change_form.status_code == 200
    assert 'name="allow_na"' in change_form.text and 'name="change_labels_shown"' in change_form.text
    # Round 10: linking lives in the "Questions liées" section (dialog "Lier une question similaire").
    assert "Questions liées" in change_form.text and 'value="link_open"' in change_form.text

    custom_labels = {
        "change_labels_shown": "1", "change_label_m2_fr": "Fort recul",
        "change_label_m1_fr": "Recul", "change_label_z0_fr": "Stable",
        "change_label_p1_fr": "Progrès", "change_label_p2_fr": "Fort progrès",
    }

    moved = post(client, f"/admin/questions/{qid}", {
        "label_fr": "Évolution depuis le début", "roles_shown": "1", "roles": "teacher",
        "allow_na_shown": "1", "allow_na": "1", "placement": f"category:{category_id}",
        **custom_labels})
    assert moved.status_code == 303
    with app.state.sessionmaker() as db:
        question = db.get(Question, qid)
        assert (question.category_id, question.group_id) == (category_id, None)
        assert question.change_labels["-2"]["fr"] == "Fort recul"

        other_sid = db.scalar(select(Stage.id).where(
            Stage.campaign_id == pid, Stage.id != sid).order_by(Stage.id))

    linked = post(client, f"/admin/stages/{other_sid}/questions", {
        "type": "change", "key": "linked_trial_change", "label_fr": "Évolution liée",
        "roles_shown": "1", "roles": "student", "placement": "questionnaire",
        "indicator_id": str(qid)})
    assert linked.status_code == 303
    with app.state.sessionmaker() as db:
        linked_q = db.scalar(select(Question).where(Question.key == "linked_trial_change"))
        # Round 10: the link is a link group (link_key); indicator_id is legacy and never written.
        assert linked_q.link_key and linked_q.link_key == db.get(Question, qid).link_key

    blocked = post(client, f"/admin/stages/{sid}", {
        "r8_action": "library_remove", "kind": "category", "item_id": str(category_id)})
    assert blocked.status_code == 422 and "Déplacez les questions" in blocked.text
    assert post(client, f"/admin/questions/{qid}", {
        "label_fr": "Évolution depuis le début", "roles_shown": "1", "roles": "teacher",
        "allow_na_shown": "1", "allow_na": "1", "placement": "questionnaire"}).status_code == 303
    assert post(client, f"/admin/stages/{sid}", {
        "r8_action": "library_remove", "kind": "category", "item_id": str(category_id)}).status_code == 303
    with app.state.sessionmaker() as db:
        assert db.get(StageCategory, (sid, category_id)) is None
        assert db.get(StageGroup, (sid, group_id)) is None


def test_round8_admin_page_states_are_language_pure(r8_admin, app):
    client, seeded = r8_admin
    pid = seeded["project_id"]
    with app.state.sessionmaker() as db:
        _project, stage = project_stage(db, pid)
        group = db.scalar(select(QuestionGroup).join(Question, Question.group_id == QuestionGroup.id)
                          .group_by(QuestionGroup.id).order_by(QuestionGroup.id))
        change = db.scalar(select(Question).where(
            Question.stage_id == stage.id, Question.type == "change"))
        scale = db.scalar(select(Question).where(
            Question.stage_id == stage.id, Question.type == "scale"))
        authored = _authored_values(db)
        paths = (
            f"/admin/projects/{pid}?view=library",
            f"/admin/projects/{pid}/edit?library=group:{group.id}",
            f"/admin/stages/{stage.id}", f"/admin/stages/{stage.id}?library=1",
            f"/admin/stages/{stage.id}/questions/new?type=change",
            f"/admin/questions/{change.id}/edit", f"/admin/questions/{scale.id}/edit",
        )

    for lang in ("en", "fr", "lt"):
        client.cookies.set("lang", lang)
        phrases = _catalog_phrases(app.state.translations, lang)
        for path in paths:
            response = client.get(path)
            assert response.status_code == 200, (lang, path, response.status_code)
            parser = _PageText()
            parser.feed(response.text)
            text = " ".join(parser.parts)
            assert not _foreign_hits(text, phrases, authored), (lang, path)
            assert not _literal_i18n_keys(text, app.state.translations, authored), (lang, path)

    client.cookies.set("lang", "en")
    html = client.get(f"/admin/questions/{change.id}/edit").text
    assert re.search(r'name="label_en"', html)
    assert re.search(r'type="hidden" name="label_fr"', html)
    assert re.search(r'type="hidden" name="label_lt"', html)
