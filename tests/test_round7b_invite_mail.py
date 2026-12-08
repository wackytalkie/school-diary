"""Integration of admin2 (invite route) and user2 (auth mail templates): a new account invited into a project gets
the project invitation mail (sheet 40 frame 278): project name + role in subject/body, not the legacy wording."""
from __future__ import annotations

import pytest

from tests.admin5_fixtures import post, world  # noqa: F401
from tests.test_round7b_admin import modern  # noqa: F401


@pytest.fixture
def outbox(app, settings):
    sent = []
    app.state.mail_sender = lambda s, msg: sent.append(msg)
    object.__setattr__(settings, "smtp_user", "u")
    object.__setattr__(settings, "smtp_password", "p")
    object.__setattr__(settings, "mail_from", "diary@example.org")
    return sent


def test_new_account_project_invitation_names_project_and_role(admin, db, modern, outbox):
    c = modern["c"]
    r = post(admin, f"/admin/projects/{c.id}/members/invite",
             {"list": "fresh.teacher@school.demo.edu", "role": "teacher", "lang": "fr"})
    assert r.status_code == 200
    msgs = [m for m in outbox if m["To"] == "fresh.teacher@school.demo.edu"]
    assert len(msgs) == 1
    name = c.name["fr"]
    assert name in msgs[0]["Subject"] and "Invitation au projet" in msgs[0]["Subject"]
    body = msgs[0].get_body(("plain",)).get_content()
    assert name in body
    for text in ("Invitation", "vous invite au projet", "Élève:", "Rôle:", "Dates:"):
        assert text in body
    assert body.count("Élève:") == 1
    assert "Alex Morgan vous invite au projet" in body
    assert f"Élève: {modern['student'].label}" in body
    assert "Rôle: Enseignant(e)" in body
    assert "Dates: du 23 nov. 2026 au 7 févr. 2027" in body   # Fix10 D30 short date family (cross-year: both years)
    html = msgs[0].get_body(("html",)).get_content()
    assert "background-color:#F7F8FA" in html
    assert "border-radius:12px" in html and 'href="' in html
    assert html.index("Rôle") < html.index('href="')
