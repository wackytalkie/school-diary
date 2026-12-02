"""R5.1 / R5.7 roles, access matrix and anonymity rules (lists, timeline/fill rows, notification mails)."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app import campaigns as C
from app import entryviews as EV
from app import lists, mailer, qstore
from app.anonymity import ADMIN_VIEW, MAIL_VIEW, OWNER_VIEW, READER_VIEW, author_view, respondent_label
from app.auth import CurrentUser
from app.db import NotifyRecipient, User
from app.roles import (can_read_campaign, can_view_entry, get_role, set_prefs, set_role, visible_campaign_ids)
from tests.conftest import ADMIN
from tests.helpers5 import account, campaign, entry

TZ = ZoneInfo("Europe/Vilnius")


def tr(key, **kw):
    return {"anon.label": "Enseignant(e) · {subject}", "anon.label_plain": "Enseignant(e)",
            "anon.student": "Auto-évaluation (élève)", "viz.week_short": "S{n}"}.get(key, key).format(**kw)


@pytest.fixture
def world(db, settings):
    account(db, "sam@school.example", "Sam Lee")
    account(db, "jordan@school.example", "Jordan Kim")
    account(db, "kid@school.example", "Alex Martin", role="student")
    account(db, "morgan@school.example", "Morgan V.", role="reader")
    account(db, "other@school.example", "Other Reader", role="reader")
    maths = lists.items(db, "subject")[0]
    a, (sa,) = campaign(db, "Suivi", date(2026, 12, 14), [
        {"name": "Suivi hebdomadaire", "end": date(2027, 1, 31), "per": "weekly",
         "resp": ["sam@school.example", "jordan@school.example"], "questions": [{"key": "hum"}]}])
    k, (sk,) = campaign(db, "Auto", date(2026, 12, 14), [
        {"name": "Mon auto-évaluation", "end": date(2027, 1, 31), "per": "daily", "resp": ["kid@school.example"],
         "questions": [{"key": "feel"}]}])
    d, (sd,) = campaign(db, "Brouillon", date(2027, 3, 1), [
        {"end": date(2027, 3, 31), "per": "weekly", "resp": ["sam@school.example"], "questions": [{"key": "x"}]}],
        status="draft")
    C.grant_reader(db, a, "morgan@school.example", settings)
    C.grant_reader(db, k, "morgan@school.example", settings)
    C.grant_reader(db, d, "morgan@school.example", settings)          # draft: granted but not visible yet
    db.commit()
    e_sam = entry(db, "sam@school.example", sa, "2027-W02", {"hum": 4}, created=datetime(2027, 1, 12, 15))
    e_jordan = entry(db, "jordan@school.example", sa, "2027-W01", {"hum": 2}, created=datetime(2027, 1, 8, 12))
    set_prefs(db, "jordan@school.example", maths.id, True)      # anonymity = profile setting (owner decision)
    db.commit()
    e_kid = entry(db, "kid@school.example", sk, "2027-01-13", {"feel": 5}, created=datetime(2027, 1, 13, 17))
    return {"a": a, "k": k, "d": d, "sa": sa, "sk": sk, "sam": e_sam, "jordan": e_jordan, "kid": e_kid,
            "maths": maths}


def viewer(db, email, role):
    u = db.scalar(select(User).where(User.email == email))
    return CurrentUser(id=u.id if u else 0, account_id=0, email=email, name="", is_admin=role == "admin", role=role)


def test_roles(db, settings):
    account(db, "t@school.example")
    account(db, "r@school.example", role="reader")
    assert get_role(db, "T@school.example", settings) == "teacher"
    assert get_role(db, "r@school.example", settings) == "reader"
    assert get_role(db, ADMIN, settings) == "admin"
    assert get_role(db, "unknown@school.example", settings) == "teacher"
    with pytest.raises(ValueError):
        set_role(db, ADMIN, "reader", settings)
    with pytest.raises(ValueError):
        set_role(db, "t@school.example", "admin", settings)
    set_role(db, "t@school.example", "student", settings)
    assert get_role(db, "t@school.example", settings) == "student"


def test_visible_campaigns_matrix(db, world):
    a, k, d = world["a"].id, world["k"].id, world["d"].id
    assert visible_campaign_ids(db, ADMIN, "admin") >= {a, k, d}
    assert visible_campaign_ids(db, "morgan@school.example", "reader") == {a, k}
    assert visible_campaign_ids(db, "other@school.example", "reader") == set()
    assert visible_campaign_ids(db, "sam@school.example", "teacher") == {a}          # draft not visible
    assert visible_campaign_ids(db, "kid@school.example", "student") == {k}
    assert can_read_campaign(db, a, "morgan@school.example", "reader") is True
    assert can_read_campaign(db, d, "morgan@school.example", "reader") is False
    assert can_read_campaign(db, a, "other@school.example", "reader") is False
    assert can_read_campaign(db, a, "sam@school.example", "teacher") is False       # teachers: no campaign pages
    assert can_read_campaign(db, a, "kid@school.example", "student") is False
    assert can_read_campaign(db, d, ADMIN, "admin") is True


def test_can_view_entry_matrix(db, world):
    sam_u = db.scalar(select(User).where(User.email == "sam@school.example"))
    kid_u = db.scalar(select(User).where(User.email == "kid@school.example"))
    m, kid = world["sam"], world["kid"]
    assert can_view_entry(db, m, ADMIN, "admin", None)
    assert can_view_entry(db, m, "sam@school.example", "teacher", sam_u.id)
    assert not can_view_entry(db, kid, "sam@school.example", "teacher", sam_u.id)    # teachers never see students
    assert can_view_entry(db, kid, "kid@school.example", "student", kid_u.id)
    assert not can_view_entry(db, m, "kid@school.example", "student", kid_u.id)
    assert can_view_entry(db, kid, "morgan@school.example", "reader", None)
    assert not can_view_entry(db, kid, "other@school.example", "reader", None)


def test_author_views(db, world, settings):
    jordan = world["jordan"]
    assert author_view(db, jordan, "teacher", ADMIN_VIEW, tr, "fr").name == "Jordan Kim"
    av = author_view(db, jordan, "teacher", ADMIN_VIEW, tr, "fr")
    assert av.anonymous and av.shown_as == "Enseignant(e)" and av.email == "jordan@school.example"
    rv = author_view(db, jordan, "teacher", READER_VIEW, tr, "fr")
    assert (rv.name, rv.email, rv.kind) == ("Enseignant(e)", None, "anon")
    assert author_view(db, jordan, "teacher", MAIL_VIEW, tr, "fr").name == "Enseignant(e)"
    assert author_view(db, jordan, "teacher", OWNER_VIEW, tr, "fr").name == "Jordan Kim"
    kv = author_view(db, world["kid"], "student", READER_VIEW, tr, "fr")
    assert (kv.name, kv.kind) == ("Auto-évaluation (élève)", "student")
    mv = author_view(db, world["sam"], "teacher", READER_VIEW, tr, "fr")
    assert (mv.name, mv.kind, mv.email) == ("Sam Lee", "person", None)
    # no default subject: plain label; profile change applies to past entries at render time
    set_prefs(db, "jordan@school.example", None, True)
    assert author_view(db, jordan, "teacher", READER_VIEW, tr, "fr").name == "Enseignant(e)"
    set_prefs(db, "jordan@school.example", None, False)
    rv = author_view(db, jordan, "teacher", READER_VIEW, tr, "fr")
    assert (rv.name, rv.kind) == ("Jordan Kim", "person")
    # the legacy per-entry column is ignored
    world["sam"].anonymous = True
    assert author_view(db, world["sam"], "teacher", READER_VIEW, tr, "fr").name == "Sam Lee"


def test_entry_lists_per_role(db, world, settings):
    admin_rows = EV.list_entries(db, viewer(db, ADMIN, "admin"), EV.EntryFilters(), "fr", tr, TZ, settings)
    assert [v.author.name for v in admin_rows] == ["Alex Martin", "Sam Lee", "Jordan Kim"]
    assert [v.author.anonymous for v in admin_rows] == [False, False, True]
    assert admin_rows[1].badge == "Suivi hebdomadaire · S2"
    reader_rows = EV.list_entries(db, viewer(db, "morgan@school.example", "reader"), EV.EntryFilters(), "fr", tr, TZ,
                                  settings)
    assert [v.author.name for v in reader_rows] == ["Auto-évaluation (élève)", "Sam Lee",
                                                    "Enseignant(e)"]
    assert all(v.author.email is None for v in reader_rows)
    assert EV.list_entries(db, viewer(db, "other@school.example", "reader"), EV.EntryFilters(), "fr", tr, TZ,
                           settings) == []
    sam_rows = EV.list_entries(db, viewer(db, "sam@school.example", "teacher"), EV.EntryFilters(), "fr", tr, TZ,
                                 settings, today=date(2027, 1, 14))
    assert [v.id for v in sam_rows] == [world["sam"].id] and sam_rows[0].editable is True
    kid_rows = EV.list_entries(db, viewer(db, "kid@school.example", "student"), EV.EntryFilters(), "fr", tr, TZ,
                               settings, today=date(2027, 1, 14))
    assert [v.id for v in kid_rows] == [world["kid"].id] and kid_rows[0].editable is False    # day closed
    # filters
    f = EV.EntryFilters(campaign_id=world["a"].id, date_from=date(2027, 1, 10))
    assert [v.id for v in EV.list_entries(db, viewer(db, ADMIN, "admin"), f, "fr", tr, TZ, settings)] == [
        world["sam"].id]
    f = EV.EntryFilters(author="anon:Enseignant(e)")
    assert [v.id for v in EV.list_entries(db, viewer(db, "morgan@school.example", "reader"), f, "fr", tr, TZ, settings)] == [
        world["jordan"].id]
    f = EV.EntryFilters(anonymous_only=True)
    assert [v.id for v in EV.list_entries(db, viewer(db, ADMIN, "admin"), f, "fr", tr, TZ, settings)] == [
        world["jordan"].id]
    groups = EV.group_by_author(reader_rows)
    assert [g["author"].kind for g in groups] == ["person", "anon", "student"]
    assert [k for k, _ in EV.author_options(reader_rows)][0] == "student"


def test_reader_rows_ignore_legacy_default_subject(db, world):
    set_prefs(db, "jordan@school.example", world["maths"].id, True)
    db.commit()
    assert respondent_label(db, "Jordan Kim", "jordan@school.example", "teacher", "reader", tr, "fr") == (
        "Enseignant(e)", "anon")
    assert respondent_label(db, "Jordan Kim", "jordan@school.example", "teacher", "admin", tr, "fr") == (
        "Jordan Kim", "person")
    assert respondent_label(db, "Alex Martin", "kid@school.example", "student", "reader", tr, "fr") == (
        "Auto-évaluation (élève)", "student")
    assert respondent_label(db, "Sam Lee", "sam@school.example", "teacher", "reader", tr, "fr") == (
        "Sam Lee", "person")


def test_notification_mail_hides_anonymous_author(app, db, world):
    db.add(NotifyRecipient(email=ADMIN, lang="fr"))   # round-6 review: student entries only to admins / granted
    db.commit()
    sent = []
    s = app.state.settings.with_(smtp_user="u", smtp_password="p", mail_from="diary@example.org")
    mailer.notify_new_entry(app.state.sessionmaker, s, app.state.translations, lambda _s, m: sent.append(m),
                            qstore.load_all, world["jordan"].id)
    mailer.notify_new_entry(app.state.sessionmaker, s, app.state.translations, lambda _s, m: sent.append(m),
                            qstore.load_all, world["kid"].id)
    mailer.notify_new_entry(app.state.sessionmaker, s, app.state.translations, lambda _s, m: sent.append(m),
                            qstore.load_all, world["sam"].id)
    anon, kid, sam = sent
    for msg in (anon, kid):
        body = msg.get_body(("plain",)).get_content() + msg.get_body(("html",)).get_content()
        assert "Jordan" not in body and "jordan@school.example" not in body and "Alex" not in msg["Subject"]
    assert "Enseignant(e)" in anon["Subject"] and "Mathématiques" not in anon["Subject"]
    assert "Auto-évaluation (élève)" in kid["Subject"]
    assert "Sam Lee" in sam["Subject"] and "sam@school.example" in sam.get_body(("plain",)).get_content()


def test_role_homes_and_forbidden_pages(app, db, new_client, login):
    account(db, "morgan@school.example", "Morgan", role="reader")
    account(db, "kid@school.example", "Alex", role="student")
    r, s = new_client(), new_client()
    login(r, "morgan@school.example")
    login(s, "kid@school.example")
    assert r.get("/").headers["location"] == "/reader"
    assert s.get("/").headers["location"] == "/student"
    for c in (r, s):
        for path in ("/admin", "/admin/teachers", "/admin/settings", "/admin/questions", "/entries", "/entries/new",
                     "/admin/export.csv"):
            assert c.get(path).status_code == 403, path
    # a reader / student signing in for the first time does not join the legacy journal
    db.expire_all()
    assert {"morgan@school.example", "kid@school.example"}.isdisjoint({x.email for x in C.legacy_stage(db).respondents})
