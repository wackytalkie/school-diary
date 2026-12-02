"""R5.5 scheduler: status transitions, every mail kind (FR/LT/EN, tu for students), idempotency, catch-up after
downtime, retries, SMTP not configured, digest."""
import asyncio
import re
from datetime import date, datetime

import pytest
from sqlalchemy import select

from app import scheduler as S
from app.db import NotifyLog, SentMail
from tests.conftest import ADMIN
from tests.helpers5 import account, campaign, entry


@pytest.fixture
def env(app):
    sent = []
    settings = app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="diary@example.org",
                                        base_url="https://diary.example.org")
    e = S.SchedEnv(settings, app.state.translations, lambda _s, m: sent.append(m), lambda: "Alex Martin · 4ème")
    e.sent = sent
    return e


@pytest.fixture
def world(db):
    account(db, "sam@school.demo.edu", "Sam Lee", lang="fr")
    account(db, "jordan@school.demo.edu", "Jordan Kim", lang="lt")
    account(db, "robin@school.demo.edu", "Robin Taylor", lang="en")
    account(db, "kid@school.demo.edu", "Alex", role="student", lang="fr")
    account(db, "blocked@school.demo.edu", "Blocked", blocked=True)
    account(db, ADMIN, "Alex Morgan", lang="fr")
    c, (s1, s2) = campaign(db, "Suivi", date(2026, 12, 7), [
        {"name": "Observation", "end": date(2026, 12, 13), "per": "once",
         "resp": ["sam@school.demo.edu", "robin@school.demo.edu", "blocked@school.demo.edu"], "thanks": "Merci pour l'observation !",
         "questions": [{"key": "o1"}]},
        {"name": "Suivi hebdomadaire", "end": date(2027, 1, 3), "per": "weekly",
         "resp": ["sam@school.demo.edu", "jordan@school.demo.edu"], "instruction": "Chaque semaine.\nMerci <b>!</b>",
         "questions": [{"key": "w1"}]},
    ], status="scheduled")
    k, (sk,) = campaign(db, "Auto-évaluation", date(2026, 12, 14), [
        {"name": "Mon auto-évaluation", "end": date(2026, 12, 25), "per": "daily", "resp": ["kid@school.demo.edu"],
         "questions": [{"key": "feel"}]}], status="scheduled")
    return c, s1, s2, k, sk


def run(db, env, *args):
    before = len(env.sent)
    res = S.run_due(db, datetime(*args), env)
    return res, env.sent[before:]


def kinds(res):
    return sorted((r["kind"], r["email"]) for r in res)


def body(msg):
    return msg.get_body(("plain",)).get_content(), msg.get_body(("html",)).get_content()


def test_invitations_at_start_and_idempotent(db, env, world):
    c, s1, s2, k, sk = world
    res, _ = run(db, env, 2026, 12, 6, 21, 59)                       # 23:59 Vilnius, the day before
    assert [r for r in res if r["kind"] == "invite"] == [] and c.status == "scheduled"
    res, msgs = run(db, env, 2026, 12, 6, 22, 0)                    # 00:00 Vilnius
    assert c.status == "running"
    assert kinds(res) == [("invite", "robin@school.demo.edu"), ("invite", "sam@school.demo.edu")]   # blocked: none
    by_to = {m["To"]: m for m in msgs}
    assert by_to["sam@school.demo.edu"]["Subject"] == "Suivi — nouveau questionnaire : Observation"
    assert by_to["robin@school.demo.edu"]["Subject"] == "Suivi — new questionnaire: Observation"
    text, html = body(by_to["sam@school.demo.edu"])
    assert "Bonjour Sam," in text and "Le questionnaire 1 sur 2 du suivi commence aujourd'hui." in text
    assert "https://diary.example.org/fill/%d" % s1.id in text and "une seule réponse" in text
    assert "le 11.12.2026 à 16:00 si le questionnaire n'est pas rempli" in text
    assert "Suivi · Alex Martin · 4ème" in html
    # idempotent: same instant and later minutes send nothing more
    assert run(db, env, 2026, 12, 6, 22, 0)[0] == []
    assert [r for r in run(db, env, 2026, 12, 7, 9, 0)[0] if r["kind"] == "invite"] == []
    assert db.scalar(select(SentMail).where(SentMail.kind == "invite", SentMail.email == "sam@school.demo.edu")).ok


def test_once_reminder_missed_thanks_next_and_final(db, env, world):
    c, s1, s2, k, sk = world
    run(db, env, 2026, 12, 6, 22, 0)
    entry(db, "sam@school.demo.edu", s1, "once", {"o1": 4}, created=datetime(2026, 12, 8, 9))
    # once: reminder 2 days before the end (11.12) at 16:00, only to who has not answered
    assert run(db, env, 2026, 12, 11, 13, 59)[0] == []
    res, msgs = run(db, env, 2026, 12, 11, 14, 0)
    assert kinds(res) == [("reminder", "robin@school.demo.edu")]
    assert msgs[0]["Subject"] == "Reminder — 1 day to complete"
    assert "Observation" in body(msgs[0])[0] and "13.12" in body(msgs[0])[0]
    # stage boundary (00:00 Monday 14.12): thanks + next-stage invite combined for Sam; Robin thanks only;
    # Jordan invite only; the student campaign starts too (tu wording)
    res, msgs = run(db, env, 2026, 12, 13, 22, 0)
    assert kinds(res) == [("invite", "jordan@school.demo.edu"), ("invite", "kid@school.demo.edu"), ("next", "sam@school.demo.edu"),
                          ("thanks", "robin@school.demo.edu")]
    nxt = next(r for r in res if r["kind"] == "next")
    assert sorted(m[0] for m in nxt["markers"]) == ["invite", "thanks"]
    by_to = {m["To"]: m for m in msgs}
    assert by_to["sam@school.demo.edu"]["Subject"] == "Merci ! Questionnaire suivant : Suivi hebdomadaire"
    text, html = body(by_to["sam@school.demo.edu"])
    assert "Questionnaire 1 terminé · Observation" in text and "Merci pour l'observation !" in text
    assert "Questionnaire suivant · 2 sur 2" in text and "Remplir cette semaine" in text
    assert "Merci &lt;b&gt;!&lt;/b&gt;" in html and "Chaque semaine.<br>Merci" in html   # escaped, newlines kept
    assert by_to["jordan@school.demo.edu"]["Subject"] == "Suivi LT — nauja anketa: Suivi hebdomadaire"
    assert "Ton questionnaire « Mon auto-évaluation » commence aujourd'hui." in body(by_to["kid@school.demo.edu"])[0]
    assert "Tu reçois cet e-mail" in body(by_to["kid@school.demo.edu"])[0]
    # There is no separate missed-period mail.
    res, msgs = run(db, env, 2026, 12, 14, 6, 0)
    assert not [row for row in res if row["kind"] == "missed"]
    # campaign end (03.01) → finished, final thanks to every respondent, once
    res, msgs = run(db, env, 2027, 1, 3, 22, 0)
    assert c.status == "finished"
    finals = sorted(r["email"] for r in res if r["kind"] == "final" and r["markers"][0][1] == c.id)
    assert finals == ["jordan@school.demo.edu", "robin@school.demo.edu", "sam@school.demo.edu"]
    assert k.status == "finished" and ("final", "kid@school.demo.edu") in kinds(res)   # student campaign ended 25.12
    fin = next(m for m in msgs if m["To"] == "sam@school.demo.edu" and "participation" in m["Subject"])
    assert fin["Subject"] == "Suivi — merci pour votre participation"
    text, _ = body(fin)
    assert "Merci à tous." in text and "Dernier questionnaire: 2. Suivi hebdomadaire, terminé le 03.01.2027" in text
    assert "2 questionnaires · 1 réponse sur 4 attendues" in text              # once 1/1 + weekly 0/3
    assert [r for r in run(db, env, 2027, 1, 4, 9, 0)[0] if r["kind"] == "final"] == []


def test_weekly_reminder_friday_16_and_missed_monday(db, env, world):
    c, s1, s2, k, sk = world
    run(db, env, 2026, 12, 6, 22, 0)
    run(db, env, 2026, 12, 13, 22, 0)
    entry(db, "sam@school.demo.edu", s2, "2026-W51", {"w1": 3}, created=datetime(2026, 12, 16, 9))
    assert [r for r in run(db, env, 2026, 12, 18, 13, 59)[0] if r["kind"] == "reminder"] == []
    res, msgs = run(db, env, 2026, 12, 18, 14, 0)                   # Friday 16:00 Vilnius
    rem = [r for r in res if r["kind"] == "reminder" and r["markers"][0][2] == s2.id]
    assert [r["email"] for r in rem] == ["jordan@school.demo.edu"]
    lt = next(m for m in msgs if m["To"] == "jordan@school.demo.edu")
    assert lt["Subject"] == "Priminimas — neužpildyta 1 diena"
    assert "Suivi hebdomadaire" in body(lt)[0] and "20.12" in body(lt)[0]
    assert [r for r in run(db, env, 2026, 12, 18, 22, 1)[0] if r["kind"] == "reminder"] == []   # once only
    # Closed periods never create a separate missed mail.
    assert [r for r in run(db, env, 2026, 12, 21, 5, 59)[0] if r["kind"] == "missed" and "W51" in str(r)] == []
    res, msgs = run(db, env, 2026, 12, 21, 6, 0)
    missed = [r for r in res if r["kind"] == "missed"]
    assert missed == []
    assert [r for r in run(db, env, 2026, 12, 21, 7, 0)[0] if r["kind"] == "missed"] == []


def test_daily_reminders_and_missed(db, env, world):
    c, s1, s2, k, sk = world
    run(db, env, 2026, 12, 13, 22, 0)
    res, msgs = run(db, env, 2026, 12, 14, 14, 0)                    # Monday 16:00
    assert ("reminder", "kid@school.demo.edu") in kinds(res)
    kid = next(m for m in msgs if m["To"] == "kid@school.demo.edu" and "Rappel" in m["Subject"])
    assert kid["Subject"] == "Rappel — 1 jour à remplir"
    assert "Mon auto-évaluation" in body(kid)[0] and "lundi 14.12" in body(kid)[0]
    res, msgs = run(db, env, 2026, 12, 15, 6, 0)                      # Tuesday 08:00: Monday missed
    assert not [r for r in res if r["kind"] == "missed"]
    # weekend: no reminder Saturday; Friday's missed mail on Saturday 08:00
    run(db, env, 2026, 12, 18, 14, 0)
    res, _ = run(db, env, 2026, 12, 19, 14, 0)
    assert [r for r in res if r["email"] == "kid@school.demo.edu" and r["kind"] == "reminder"] == []


def test_catch_up_after_downtime(db, env, world):
    c, s1, s2, k, sk = world
    # server down from before the start until Wednesday 16.12: status jumps, stage 1 is over
    res, msgs = run(db, env, 2026, 12, 16, 10, 0)
    assert c.status == "running"
    got = kinds(res)
    # stage 1 already ended: no invitation to it; thanks (within 7 days) combined with the stage-2 invitation
    assert ("next", "sam@school.demo.edu") in got and ("thanks", "robin@school.demo.edu") in got
    assert ("invite", "jordan@school.demo.edu") in got and ("invite", "robin@school.demo.edu") not in got
    assert not [r for r in res if r["kind"] == "missed"]
    late = [r for r in res if r["kind"] == "invite" and r["email"] == "jordan@school.demo.edu"]
    assert late
    jordan_msg = next(m for m in msgs if m["To"] == "jordan@school.demo.edu")
    assert "prasidėjo 14.12.2026" in body(jordan_msg)[0]               # "started on", not "starts today"
    # nothing twice
    assert run(db, env, 2026, 12, 16, 10, 0)[0] == []
    # a very long downtime: thanks/missed older than 7 days are dropped
    db.query(SentMail).delete()
    db.commit()
    res, _ = run(db, env, 2026, 12, 30, 10, 0)
    assert [r for r in res if r["kind"] in ("thanks", "next")] == []
    assert [r for r in res if r["kind"] == "missed" and r["markers"][0][2] == s1.id] == []


def test_smtp_not_configured_and_retries(db, env, world, app):
    c, s1, s2, k, sk = world
    env.settings = app.state.settings                                 # no SMTP
    res, msgs = run(db, env, 2026, 12, 6, 22, 0)
    assert msgs == [] and all(r["ok"] is False and r["error"] == "smtp not configured" for r in res)
    logs = db.scalars(select(NotifyLog).where(NotifyLog.kind == "invite")).all()
    assert {l.recipient for l in logs} == {"sam@school.demo.edu", "robin@school.demo.edu"} and not any(l.ok for l in logs)
    assert run(db, env, 2026, 12, 6, 23, 0)[0] == []                  # not retried
    # transient failure: retried after 15 minutes, at most 3 attempts
    db.query(SentMail).delete()
    db.commit()
    env.settings = env.settings.with_(smtp_user="u", smtp_password="p", mail_from="diary@example.org")

    def boom(_s, _m):
        raise OSError("relay down")
    env.sender = boom
    res, _ = run(db, env, 2026, 12, 6, 22, 0)
    assert all(not r["ok"] and "relay down" in r["error"] for r in res) and len(res) == 2
    assert run(db, env, 2026, 12, 6, 22, 14)[0] == []
    assert len(run(db, env, 2026, 12, 6, 22, 15)[0]) == 2
    assert len(run(db, env, 2026, 12, 6, 22, 30)[0]) == 2
    assert run(db, env, 2026, 12, 6, 23, 30)[0] == []                 # 3 attempts done
    row = db.scalar(select(SentMail).where(SentMail.email == "sam@school.demo.edu"))
    assert row.attempts == 3 and row.ok is False


def test_admin_digest_monday_8(db, env, world):
    c, s1, s2, k, sk = world
    from app import campaigns as C
    legacy = C.legacy_stage(db)
    C.set_respondents(db, legacy, ["sam@school.demo.edu", "robin@school.demo.edu"])
    db.commit()
    run(db, env, 2026, 12, 13, 22, 0)
    entry(db, "sam@school.demo.edu", s2, "2026-W51", {"w1": 3}, created=datetime(2026, 12, 18, 13))
    for d in (14, 15, 17):
        entry(db, "kid@school.demo.edu", sk, f"2026-12-{d}", {"feel": 4}, created=datetime(2026, 12, d, 17))
    entry(db, "sam@school.demo.edu", legacy, "free", {"mood": 3}, created=datetime(2026, 12, 15, 9))
    entry(db, "sam@school.demo.edu", legacy, "free", {"mood": 4}, created=datetime(2026, 12, 16, 9))
    assert [r for r in run(db, env, 2026, 12, 21, 5, 59)[0] if r["kind"] == "digest"] == []
    res, msgs = run(db, env, 2026, 12, 21, 6, 0)
    dig = [r for r in res if r["kind"] == "digest"]
    assert [r["email"] for r in dig] == [ADMIN]
    m = next(x for x in msgs if x["To"] == ADMIN)
    assert m["Subject"] == "Journal de suivi — résumé de la semaine du 14.12 au 18.12"
    text, html = body(m)
    assert text.index("Suivi") < text.index("Auto-évaluation")
    assert "2. Suivi hebdomadaire" in text and "Semaine du 14.12 au 18.12 · 1 sur 2 remplis" in text
    assert "Sam Lee: Rempli · 18.12" in text and "Jordan Kim: Manqué" in text
    assert "Alex (élève): Jours remplis : 3 / 5 · manqué : 16.12, 18.12" in text
    assert "Journal de suivi · libre" not in text
    assert "https://diary.example.org/admin/campaigns/%d/fill?stage=%d" % (c.id, s2.id) in html
    assert [r for r in run(db, env, 2026, 12, 23, 9, 0)[0] if r["kind"] == "digest"] == []   # once per week


@pytest.mark.parametrize("lang", ["fr", "lt", "en"])
def test_every_kind_translated(db, env, world, lang):
    c, s1, s2, k, sk = world
    for e in ("sam@school.demo.edu", "jordan@school.demo.edu", "robin@school.demo.edu", ADMIN):
        account(db, e, lang=lang)
    seen = {}
    for args in [(2026, 12, 6, 22, 0), (2026, 12, 11, 14, 0), (2026, 12, 13, 22, 0), (2026, 12, 14, 6, 0),
                 (2026, 12, 18, 14, 0), (2026, 12, 21, 6, 0), (2027, 1, 3, 22, 0)]:
        res, msgs = run(db, env, *args)
        for r, m in zip(res, msgs):
            seen.setdefault(r["kind"], m)
    assert set(seen) == set(S.KINDS) - {S.CANCEL}          # cancellation mail: tests/test_round6_core.py
    for kind, m in seen.items():
        text, html = body(m)
        for part in (m["Subject"], text, html):
            assert not re.search(r"\bm5\.|\bunit\.|\bper\.|\bweekday\.", part), (kind, part)
            assert " du du " not in part and "{" not in part, (kind, part)
        assert m["From"].endswith("<diary@example.org>")
        assert html.lstrip().startswith("<!DOCTYPE html>") and f'<html lang="{lang}">' in html


def test_scheduler_loop_runs_and_stops(app, env, world):
    calls = []

    class Probe(S.Scheduler):
        def run_once(self, now=None):
            calls.append(now)
            return []

    sch = Probe(app.state.sessionmaker, env.settings, env.translations, env.sender)

    async def go():
        sch.start()
        await asyncio.sleep(0.05)
        await sch.stop()
    asyncio.run(go())
    assert calls == [None]
    real = S.Scheduler(app.state.sessionmaker, env.settings, env.translations, env.sender,
                       clock=lambda: datetime(2026, 12, 6, 22, 0), student_label=lambda: "A")
    res = real.run_once()
    assert kinds(res) == [("invite", "robin@school.demo.edu"), ("invite", "sam@school.demo.edu")]
    assert real.run_once() == []


def test_dst_reminder_time_and_reminders_off(db, env):
    account(db, "sam@school.demo.edu", "Sam Lee")
    account(db, "late@school.demo.edu", "Late Joiner")
    account(db, "rd@school.demo.edu", "Reader", role="reader")
    c, (st, quiet) = campaign(db, "Printemps", date(2027, 3, 22), [
        {"name": "Hebdo", "end": date(2027, 4, 4), "per": "weekly", "resp": ["sam@school.demo.edu", "rd@school.demo.edu"],
         "questions": [{"key": "p1"}]},
        {"name": "Sans rappel", "end": date(2027, 4, 18), "per": "weekly", "reminders": False,
         "resp": ["sam@school.demo.edu"], "questions": [{"key": "p2"}]}], status="running")
    # week 13 (29.03–04.04) is after the DST switch (28.03): Friday 16:00 Vilnius = 13:00 UTC
    assert [r for r in run(db, env, 2027, 4, 2, 12, 59)[0] if r["kind"] == "reminder"] == []
    res, _ = run(db, env, 2027, 4, 2, 13, 0)
    assert [(r["kind"], r["email"]) for r in res if r["kind"] == "reminder"] == [("reminder", "sam@school.demo.edu")]
    # reminders off: nothing on the next Friday; the reader is never mailed as a respondent
    res, _ = run(db, env, 2027, 4, 9, 13, 0)
    assert [r for r in res if r["kind"] == "reminder"] == []
    assert all(r["email"] != "rd@school.demo.edu" for r in res)
    # No respondent gets a separate missed-period mail.
    from app.db import StageRespondent
    quiet.respondents.append(StageRespondent(stage_id=quiet.id, email="late@school.demo.edu",
                                             added_at=datetime(2027, 4, 12, 9)))
    db.commit()
    res, _ = run(db, env, 2027, 4, 12, 5, 0)                           # Monday 08:00 (UTC+3)
    missed = [(r["email"], r["markers"][0][4]) for r in res if r["kind"] == "missed"]
    assert missed == []


def test_scheduler_starts_with_the_app_and_can_be_disabled(settings):
    from fastapi.testclient import TestClient
    from app.main import create_app
    on = create_app(settings.with_(scheduler_enabled=True))
    with TestClient(on) as c:
        assert c.get("/healthz").text == "ok"
        assert on.state.scheduler._task is not None
    assert on.state.scheduler._task is None
    off = create_app(settings.with_(database_path=settings.database_path + "2"))
    with TestClient(off) as c:
        c.get("/healthz")
        assert off.state.scheduler._task is None


def test_settings_from_env_scheduler_flag():
    from app.config import Settings
    base = {"SECRET_KEY": "x", "COOKIE_SECURE": "false"}
    assert Settings.from_env(base).scheduler_enabled is True
    assert Settings.from_env({**base, "SCHEDULER_ENABLED": "false"}).scheduler_enabled is False
