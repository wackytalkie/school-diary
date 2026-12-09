"""v9.16.1 (r16 w8): scheduler mail runs in the Activity log.

Prod 09.12: a reminder refused on purpose because of a reserved test domain (mailer.RESERVED_DOMAIN) was shown as
"0 sent, 1 failed" with result OK. Now such a mail is "skipped", a run with a real failure is "Error", the summary
shows only the non-zero parts (the sent count always), and "Failures only" lists only runs with real failures.

Every case goes through a real ``scheduler.run_due`` (fake SMTP sender) and the rendered /admin/activity page.
Fictional people only: Dana Parent (@example.org: a reserved domain, so always skipped), Lee Parent (delivered),
Kim Parent (the fake SMTP server refuses her mailbox). In this world every respondent gets 3 mails per run at
16:00 Vilnius on 9 Dec 2026 (1 reminder + 2 invitations).

Mutation evidence (old code and two single mutations, all red): tests/mutations/r16_w8_mail_run.md.
"""
from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import select

from app import audit
from app import scheduler as scheduler_service
from app.db import AuditEvent, ProjectMember, StageRespondent
from tests.helpers5 import account
from tests.test_r16_journal_screen import page_model
from tests.test_r16_today_once import PARENT, _build

LEE = "lee.parent@school.demo.edu"
KIM = "kim.parent@school.demo.edu"
RUN_AT = datetime(2026, 12, 9, 14, 0)          # 16:00 Vilnius: the stages' reminder time
NEXT_DAY = datetime(2026, 12, 10, 14, 0)
PAGE = {"range": "custom", "date_from": "2026-12-01", "date_to": "2026-12-31"}


def _add_respondent(db, world, email, name):
    account(db, email, name=name, role="parent", lang="en")
    db.add(ProjectMember(project_id=world["project"].id, email=email, role="parent", is_admin=False,
                         read_access=True))
    for stage in (world["daily"], world["once"]):
        db.add(StageRespondent(stage_id=stage.id, email=email))
    db.commit()


def _run(app, db, at=RUN_AT):
    """One real scheduler pass with SMTP configured; Kim's mailbox is refused by the fake server."""
    delivered = []

    def sender(_settings, message):
        if KIM in str(message["To"]):
            raise OSError("550 5.1.1 mailbox unavailable")
        delivered.append(str(message["To"]))
    settings = app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="diary@school.demo.edu")
    env = scheduler_service.SchedEnv(settings, app.state.translations, sender, lambda: "Sam Student")
    before = db.scalar(select(AuditEvent.id).order_by(AuditEvent.id.desc()).limit(1)) or 0
    results = scheduler_service.run_due(db, at, env)
    assert results, "the run attempted nothing: the test world is wrong"
    events = list(db.scalars(select(AuditEvent).where(AuditEvent.id > before,
                                                      AuditEvent.action == "system.mail_run")).all())
    assert len(events) == 1
    return results, delivered, events[0]


def _event(admin, event_id, lang="en", **params):
    admin.cookies.set("lang", lang)
    response = admin.get("/admin/activity", params={**PAGE, "open": str(event_id), **params})
    assert response.status_code == 200, response.text[:400]
    model = page_model(response.text)
    assert event_id in model["events"], list(model["events"])
    return model["events"][event_id], model


def _result_fact(ev):
    facts = dict(ev["facts"])
    return facts.get("Result") or facts.get("Résultat") or facts.get("Rezultatas")


# --------------------------------------------------------------------------- 1. reserved domain = skipped, OK

def test_reserved_domain_mails_are_skipped_and_the_run_stays_ok(app, db, new_client, login, admin):
    _build(app, db, new_client, login, PARENT, "Dana Parent", "parent")
    results, delivered, event = _run(app, db)
    assert delivered == []
    assert [r["email"] for r in results] == [PARENT] * 3
    assert event.result == "ok"
    assert (event.meta["sent"], event.meta["skipped"], event.meta["failed"]) == (0, 3, 0)

    ev, _ = _event(admin, event.id)
    assert ev["title"] == "Sent scheduled mails"
    assert ev["sub"] == "0 sent, 3 skipped (test addresses)"
    assert _result_fact(ev) == "0 sent, 3 skipped (test addresses)"
    assert ev["badge"] == ("ok", "OK")


# --------------------------------------------------------------------------- 2. a real failure = Error

def test_a_real_failure_makes_the_run_an_error(app, db, new_client, login, admin):
    world = _build(app, db, new_client, login, PARENT, "Dana Parent", "parent")
    _add_respondent(db, world, LEE, "Lee Parent")
    _add_respondent(db, world, KIM, "Kim Parent")
    results, delivered, event = _run(app, db)
    assert delivered == [LEE] * 3
    assert sorted({r["email"] for r in results if not r["ok"]}) == [PARENT, KIM]
    assert event.result == "error"
    assert (event.meta["sent"], event.meta["skipped"], event.meta["failed"]) == (3, 3, 3)

    ev, _ = _event(admin, event.id)
    assert ev["sub"] == "3 sent, 3 failed, 3 skipped (test addresses)"
    assert _result_fact(ev) == "3 sent, 3 failed, 3 skipped (test addresses)"
    assert ev["badge"] == ("warn", "Error")


def test_failures_without_skipped_mails(app, db, new_client, login, admin):
    _build(app, db, new_client, login, KIM, "Kim Parent", "parent")
    _results, delivered, event = _run(app, db)
    assert delivered == [] and event.result == "error"
    ev, _ = _event(admin, event.id)
    assert ev["sub"] == "0 sent, 3 failed"
    assert ev["badge"] == ("warn", "Error")


# --------------------------------------------------------------------------- 3. only the non-zero parts

def test_a_clean_run_reads_only_the_sent_count(app, db, new_client, login, admin):
    _build(app, db, new_client, login, LEE, "Lee Parent", "parent")
    _results, delivered, event = _run(app, db)
    assert delivered == [LEE] * 3
    assert event.result == "ok"
    assert (event.meta["sent"], event.meta["skipped"], event.meta["failed"]) == (3, 0, 0)
    ev, _ = _event(admin, event.id)
    assert ev["sub"] == "3 sent"
    assert _result_fact(ev) == "3 sent"
    assert ev["badge"] == ("ok", "OK")


def test_sent_and_skipped_without_failures(app, db, new_client, login, admin):
    world = _build(app, db, new_client, login, PARENT, "Dana Parent", "parent")
    _add_respondent(db, world, LEE, "Lee Parent")
    _results, _delivered, event = _run(app, db)
    assert event.result == "ok"
    ev, _ = _event(admin, event.id)
    assert ev["sub"] == "3 sent, 3 skipped (test addresses)"
    assert ev["badge"] == ("ok", "OK")


@pytest.mark.parametrize("lang, mixed, single", [
    ("fr", "3 envoyés, 3 en échec, 3 ignorés (adresses de test)", "0 envoyé, 1 ignoré (adresse de test)"),
    ("lt", "Išsiųsta: 3, nepavyko: 3, praleista: 3 (bandomieji adresai)",
     "Išsiųsta: 0, praleista: 1 (bandomasis adresas)"),
    ("en", "3 sent, 3 failed, 3 skipped (test addresses)", "0 sent, 1 skipped (test address)"),
])
def test_summary_in_french_and_lithuanian(app, db, new_client, login, admin, lang, mixed, single):
    world = _build(app, db, new_client, login, PARENT, "Dana Parent", "parent")
    _add_respondent(db, world, LEE, "Lee Parent")
    _add_respondent(db, world, KIM, "Kim Parent")
    _results, _delivered, event = _run(app, db)
    ev, _ = _event(admin, event.id, lang=lang)
    assert ev["sub"] == mixed
    assert _result_fact(ev) == mixed
    # The prod case: one reminder to a test address. One result through the scheduler's own recorder.
    scheduler_service._record_mail_run(db, NEXT_DAY, planned=1, results=[
        {"kind": "reminder", "email": PARENT, "ok": False,
         "error": "reserved non-deliverable recipient domain: example.org", "markers": [], "subject": ""}])
    single_event = db.scalar(select(AuditEvent).where(AuditEvent.action == "system.mail_run")
                             .order_by(AuditEvent.id.desc()).limit(1))
    assert single_event.result == "ok"
    ev, _ = _event(admin, single_event.id, lang=lang)
    assert ev["sub"] == single


# --------------------------------------------------------------------------- 4. Failures only

def test_failures_only_lists_real_failures_not_skipped_only_runs(app, db, new_client, login, admin):
    world = _build(app, db, new_client, login, PARENT, "Dana Parent", "parent")
    _r, _d, skipped_run = _run(app, db, RUN_AT)                   # Dana only: 3 skipped
    _add_respondent(db, world, KIM, "Kim Parent")
    _r, _d, failed_run = _run(app, db, NEXT_DAY)                  # Kim's mails really fail
    assert failed_run.meta["failed"] > 0 and skipped_run.meta["failed"] == 0

    admin.cookies.set("lang", "en")
    response = admin.get("/admin/activity", params={**PAGE, "person": "system"})
    everything = list(page_model(response.text)["events"])
    response = admin.get("/admin/activity", params={**PAGE, "person": "system", "failures": "1"})
    failures = list(page_model(response.text)["events"])
    assert skipped_run.id in everything and failed_run.id in everything
    assert failed_run.id in failures
    assert skipped_run.id not in failures
    assert failures, "empty failures list"


# --------------------------------------------------------------------------- old events keep rendering

def test_events_recorded_before_skipped_existed_keep_rendering(app, db, admin):
    old_fail = audit.record(db, "system.mail_run", actor_kind="system", object_type="scheduler", result="ok",
                            meta={"planned": 1, "attempted": 1, "sent": 0, "failed": 1, "by_kind": {"reminder": 1}},
                            occurred_at=datetime(2026, 12, 9, 15, 32))
    old_clean = audit.record(db, "system.mail_run", actor_kind="system", object_type="scheduler", result="ok",
                             meta={"planned": 17, "attempted": 17, "sent": 17, "failed": 0,
                                   "by_kind": {"reminder": 14, "missed_period": 3}},
                             occurred_at=datetime(2026, 12, 9, 5, 0, 3))
    db.commit()
    ev, _ = _event(admin, old_fail.id)
    assert (ev["sub"], _result_fact(ev), ev["badge"]) == ("0 sent, 1 failed", "0 sent, 1 failed", ("ok", "OK"))
    ev, _ = _event(admin, old_clean.id)
    assert (ev["sub"], _result_fact(ev)) == ("17 sent", "17 sent")
