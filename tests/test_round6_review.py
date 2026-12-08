"""Round 6 independent-review decisions (owner 2026-11-30): parent absence ≤ 30 days + notice to every admin,
cancellation mail only to invited people, new-entry notifications of parent / student entries only to admins and
granted readers / parents, /reader of a parent without grant, public holidays computed for any year."""
from datetime import date, datetime

import pytest
from sqlalchemy import select

from baltcore_auth import Account

from app import admins as AD
from app import campaigns as C
from app import holidays as H
from app import mailer, qstore
from app import scheduler as S
from app.db import Absence, NotifyLog, NotifyRecipient, ProjectMember, SentMail, Student
from app.offdays import calendar_for
from tests.conftest import ADMIN, csrf
from tests.helpers5 import account, campaign, entry
from tests.test_scheduler5 import env, run, world  # noqa: F401  (fixtures)
from tests.reader_grants import grant_reader

MAMA = "mama@school.demo.edu"


def parent_project(db):
    student = Student(name="Alex Martin", class_label="4e")
    db.add(student); db.flush()
    project, (_stage,) = campaign(db, "Parent project", date(2026, 1, 1), [{
        "name": "Parent form", "end": date(2030, 12, 31), "per": "weekly",
        "resp": [MAMA], "questions": [{"key": "parent_note"}],
    }])
    project.student_id = student.id
    db.add(ProjectMember(project_id=project.id, email=MAMA, role="parent"))
    db.commit()
    return project


def smtp(app):
    return app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="diary@example.org",
                                    base_url="https://diary.example.org")


# ---- 2. parent absence: 30 days max, admins unlimited -------------------------------------------------------

def test_parent_absence_max_30_days():
    today = date(2027, 1, 14)
    f = lambda a, b: {"start": [a], "end": [b], "category": ["maladie"]}  # noqa: E731
    assert H.validate_absence_form(f("2027-01-14", "2027-02-12"), "parent", today)[1] == {}          # 30 days
    assert H.validate_absence_form(f("2027-01-14", "2027-02-13"), "parent", today)[1] == {
        "end": "error.absence_too_long"}                                                                # 31 days
    assert H.validate_absence_form(f("2027-01-14", "2027-06-30"), "admin", today)[1] == {}


def test_absence_page_hint_and_error(app, db, new_client, login):
    account(db, MAMA, "Maman", role="parent")
    parent_project(db)
    c = new_client()
    assert login(c, MAMA, name="Maman").status_code == 303
    page = c.get("/absences")
    assert page.status_code == 200
    assert 'min="' in page.text and "Quel jour ou quelle période ?" in page.text
    today = app.state.ctx.today()
    r = c.post("/absences", data={"csrf_token": csrf(c), "start": today.isoformat(),
                                  "end": date.fromordinal(today.toordinal() + 30).isoformat(),
                                  "category": "autre"})
    assert r.status_code == 422 and r.context["errors"]["end"]
    assert db.scalars(select(Absence)).all() == []


# ---- 2. notice to every admin ------------------------------------------------------------------------------

def test_parent_absence_notice_to_all_admins(app, db, settings):
    account(db, ADMIN, "Alex Morgan", lang="fr")
    account(db, "taylor.l@gmail.com", "Taylor", lang="lt")
    account(db, "laura.p@gmail.com", "Laura", lang="en")
    account(db, MAMA, "Maman Alex", role="parent")
    AD.add_admin(db, "taylor.l@gmail.com", ADMIN, settings)
    AD.add_admin(db, "laura.p@gmail.com", ADMIN, settings)
    db.scalar(select(Account).where(Account.email == "laura.p@gmail.com")).status = "invited"
    db.commit()
    a = H.add_absence(db, {"start": date(2027, 1, 18), "end": date(2027, 1, 22), "category": "maladie"}, MAMA,
                      "parent")
    b = H.add_absence(db, {"start": date(2027, 2, 1), "end": date(2027, 2, 1), "category": "autre"}, ADMIN, "admin")
    db.commit()
    sent = []
    s = smtp(app)
    S.notify_parent_absence(app.state.sessionmaker, s, app.state.translations, lambda _s, m: sent.append(m),
                            lambda: "Alex Martin · 4ème", a.id)
    by = {m["To"]: m for m in sent}
    assert set(by) == {ADMIN, "taylor.l@gmail.com"}                     # active admins only
    fr = by[ADMIN]
    assert fr["Subject"] == "Absence de l'élève notée par Maman Alex — du 18.01.2027 au 22.01.2027"
    text = fr.get_body(("plain",)).get_content()
    assert "Maladie" in text and "(5 j.)" in text and MAMA in text and "/admin/absences" in text
    assert by["taylor.l@gmail.com"]["Subject"].startswith("Maman Alex pažymėjo mokinio nebuvimą")
    logs = db.scalars(select(NotifyLog).where(NotifyLog.kind == "absence")).all()
    assert len(logs) == 2 and all(x.ok for x in logs)
    sent.clear()
    S.notify_parent_absence(app.state.sessionmaker, s, app.state.translations, lambda _s, m: sent.append(m),
                            lambda: "x", b.id)
    assert sent == []                                                  # absences recorded by an admin: no notice
    # a failing sender never raises and is logged
    def boom(_s, _m):
        raise OSError("smtp down")
    S.notify_parent_absence(app.state.sessionmaker, s, app.state.translations, boom, lambda: "x", a.id)
    db.expire_all()
    assert len([x for x in db.scalars(select(NotifyLog).where(NotifyLog.kind == "absence")) if not x.ok]) == 2


def test_parent_absence_post_schedules_notice(app, db, new_client, login):
    account(db, ADMIN, "Alex Morgan")
    account(db, MAMA, "Maman", role="parent")
    parent_project(db)
    sent = []
    app.state.mail_sender = lambda _s, m: sent.append(m)
    c = new_client()
    assert login(c, MAMA, name="Maman").status_code == 303
    today = app.state.ctx.today()
    r = c.post("/absences", data={"csrf_token": csrf(c), "start": today.isoformat(), "end": today.isoformat(),
                                  "category": "famille"}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    logs = db.scalars(select(NotifyLog).where(NotifyLog.kind == "absence")).all()
    assert [x.recipient for x in logs] == [ADMIN]          # attempted (SMTP not configured in tests → logged)


# ---- 3. cancellation mail only to invited people -----------------------------------------------------------

def test_cancel_mail_only_to_invited(db, env, world):
    c, s1, s2, k, sk = world
    # never started: cancelling sends nothing
    assert C.cancel_campaign(db, k, {}, True, datetime(2026, 12, 10, 9)) == {}
    db.commit()
    res, _ = run(db, env, 2026, 12, 10, 9, 5)
    assert not [r for r in res if r["kind"] == "cancel" and r["markers"][0][1] == k.id]
    # started: stage 1 invited (sam, robin); stage 2 not yet (jordan) → jordan gets no cancellation mail
    run(db, env, 2026, 12, 7, 8, 0)
    assert {m.email for m in db.scalars(select(SentMail).where(SentMail.kind == S.INVITE,
                                                                 SentMail.campaign_id == c.id))} == {
        "sam@school.demo.edu", "robin@school.demo.edu"}
    assert C.cancel_campaign(db, c, {}, True, datetime(2026, 12, 9, 9)) == {}
    db.commit()
    res, msgs = run(db, env, 2026, 12, 9, 9, 5)
    assert sorted(r["email"] for r in res if r["kind"] == "cancel") == ["robin@school.demo.edu", "sam@school.demo.edu"]


# ---- 4. new-entry notifications ------------------------------------------------------------------------------

def test_entry_notifications_parent_student_only_admins_and_granted(app, db, settings):
    account(db, "sam@school.demo.edu", "Sam")
    account(db, MAMA, "Maman", role="parent")
    account(db, "kid@school.demo.edu", "Alex", role="student")
    account(db, "morgan@school.demo.edu", "Morgan", role="reader")
    account(db, "other@school.demo.edu", "Other", role="reader")
    account(db, "taylor.l@gmail.com", "Taylor")
    AD.add_admin(db, "taylor.l@gmail.com", ADMIN, settings)
    c, (st,) = campaign(db, "Suivi", date(2026, 12, 7), [
        {"name": "H", "end": date(2027, 1, 31), "per": "weekly", "resp": ["sam@school.demo.edu", MAMA, "kid@school.demo.edu"],
         "questions": [{"key": "hum"}]}])
    grant_reader(db, c, "morgan@school.demo.edu", settings)
    for e, lang in ((ADMIN, "fr"), ("TAYLOR.L@gmail.com", "lt"), ("Morgan@school.demo.edu", "fr"), ("other@school.demo.edu", "fr"),
                    ("outside@x.eu", "en")):
        db.add(NotifyRecipient(email=e, lang=lang))
    db.commit()
    ep = entry(db, MAMA, st, "2027-W01", {"hum": 3}, created=datetime(2027, 1, 6, 19))
    ep.author_role = "parent"
    ek = entry(db, "kid@school.demo.edu", st, "2027-W02", {"hum": 4}, created=datetime(2027, 1, 13, 17))
    ek.author_role = "student"
    et = entry(db, "sam@school.demo.edu", st, "2027-W01", {"hum": 2}, created=datetime(2027, 1, 6, 9))
    et.author_role = "teacher"
    db.commit()
    s = smtp(app)
    for e_ in (ep, ek, et):
        sent = []
        mailer.notify_new_entry(app.state.sessionmaker, s, app.state.translations, lambda _s, m: sent.append(m),
                                qstore.load_all, e_.id)
        got = sorted(m["To"].lower() for m in sent)
        if e_ is et:
            assert got == sorted([ADMIN, "taylor.l@gmail.com", "morgan@school.demo.edu", "other@school.demo.edu", "outside@x.eu"])
        else:
            assert got == sorted([ADMIN, "taylor.l@gmail.com", "morgan@school.demo.edu"])


# ---- 5. /reader of a parent without grant ------------------------------------------------------------------

def test_reader_of_parent_without_grant_goes_home(db, new_client, login, settings):
    account(db, MAMA, "Maman", role="parent")
    c = new_client()
    assert login(c, MAMA, name="Maman").status_code == 303
    r = c.get("/reader", follow_redirects=False)
    assert r.status_code == 403
    k, _ = campaign(db, "Suivi", date(2026, 12, 7), [{"end": date(2027, 1, 31), "per": "weekly", "resp": []}])
    grant_reader(db, k, MAMA, settings)
    db.commit()
    r = c.get("/reader", follow_redirects=False)
    assert r.status_code == 200 and r.context["project"].id == k.id


# ---- 6. public holidays for any year -------------------------------------------------------------------------

def test_public_holidays_computed_for_any_year(db):
    c, _ = campaign(db, "Suivi", date(2026, 12, 7), [{"end": date(2027, 1, 31), "per": "weekly", "resp": []}])
    cal = calendar_for(db, c)
    assert cal.day_kind(date(2035, 12, 25)) == "ferie" and cal.day_kind(date(2019, 2, 16)) == "ferie"
    assert cal.period_kind(date(2040, 3, 11), date(2040, 3, 11)) == "ferie"       # Restoration of Independence
    tr = lambda k, **kw: k  # noqa: E731
    assert [b["start"] for b in cal.bands(date(2045, 12, 20), date(2045, 12, 31), tr, "fr", False)] == [
        date(2045, 12, 25), date(2045, 12, 26)]
    c.public_holidays = "fr"
    assert calendar_for(db, c).day_kind(date(2050, 7, 14)) == "ferie"
