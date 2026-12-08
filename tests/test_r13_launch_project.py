"""Round 13 project launch confirms and launches only ready questionnaires."""
from datetime import date

from app.db import Campaign, ProjectMember, Question, Stage, StageRespondent
from tests.conftest import ADMIN, csrf


def _project(db, *, ready: bool = True):
    project = Campaign(name={"fr": "Projet cycle de vie", "lt": "", "en": "Lifecycle project"},
                       start_date=date(2026, 12, 7), status="draft",
                       final_thanks={"fr": "Merci", "lt": "Ačiū", "en": "Thanks"})
    db.add(project)
    db.flush()
    db.add(ProjectMember(project_id=project.id, email=ADMIN, role="reader", is_admin=True))

    launchable = Stage(campaign_id=project.id, position=1,
                       name={"fr": "Prêt", "lt": "Paruošta", "en": "Ready"},
                       start_date=date(2026, 12, 7), end_date=date(2026, 12, 11),
                       periodicity="daily", school_days_only=False, reminders_on=True,
                       instruction={}, thanks={}, setup_state="draft")
    blocked = Stage(campaign_id=project.id, position=2,
                    name={"fr": "Sans répondants", "lt": "", "en": "No respondents"},
                    start_date=date(2026, 12, 7), end_date=date(2026, 12, 11),
                    periodicity="daily", school_days_only=False, reminders_on=True,
                    instruction={}, thanks={}, setup_state="draft")
    db.add_all([launchable, blocked])
    db.flush()
    for stage, key in ((launchable, "launch_ready"), (blocked, "launch_blocked")):
        db.add(Question(key=key, type="scale", required=False, position=1, hidden=False,
                        labels={"fr": key, "lt": "", "en": key}, min=1, max=5,
                        roles=["teacher"], stage_id=stage.id))
    if ready:
        db.add(StageRespondent(stage_id=launchable.id, email="alice@school.demo.edu"))
    db.commit()
    return project, launchable, blocked


def test_launch_confirmation_lists_ready_and_draft_reasons(admin, db):
    admin.cookies.set("lang", "en")
    project, launchable, blocked = _project(db)

    hub = admin.get(f"/admin/projects/{project.id}")
    assert f'href="/admin/projects/{project.id}/schedule"' in hub.text
    assert f'action="/admin/projects/{project.id}/schedule"' not in hub.text

    page = admin.get(f"/admin/projects/{project.id}/schedule")
    assert page.status_code == 200
    assert page.context["will_launch"][0]["stage"].id == launchable.id
    assert page.context["stays_draft"][0]["stage"].id == blocked.id
    assert "No respondents yet" in page.text


def test_confirm_launches_ready_questionnaires_and_flashes_saved(admin, db):
    admin.cookies.set("lang", "en")
    project, launchable, blocked = _project(db)
    response = admin.post(f"/admin/projects/{project.id}/schedule",
                          data={"csrf_token": csrf(admin)})
    assert response.status_code == 303
    db.expire_all()
    assert db.get(Campaign, project.id).status == "scheduled"
    assert db.get(Stage, launchable.id).setup_state == "ready"
    assert db.get(Stage, blocked.id).setup_state == "draft"

    destination = admin.get(response.headers["location"])
    assert "Saved at" in destination.text


def test_nothing_ready_changes_nothing_and_explains_why(admin, db):
    admin.cookies.set("lang", "en")
    project, first, second = _project(db, ready=False)
    response = admin.post(f"/admin/projects/{project.id}/schedule",
                          data={"csrf_token": csrf(admin)})
    assert response.status_code == 422
    db.expire_all()
    assert db.get(Campaign, project.id).status == "draft"
    assert [db.get(Stage, sid).setup_state for sid in (first.id, second.id)] == ["draft", "draft"]
    assert "Nothing was launched because no questionnaire is ready" in response.text
    assert response.text.count("No respondents yet") == 2
