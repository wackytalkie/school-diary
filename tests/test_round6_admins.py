"""Round 6 "Additional administrators" (PLAN, sheet 33, assumptions 86–94): owner-only management, admin invite to
any address, Google always allowed for added admins (package google_always), "Aussi parent", removal → role."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from baltcore_auth import Account

from app import admins as AD
from app import auth as diary_auth
from app import campaigns as C
from app import fill as F
from app import invites5
from app import scheduler as S
from app.db import Administrator, Question, CampaignReader, Entry, Role, StageRespondent, User
from app.roles import (ADMIN, PARENT, READER, can_view_entry, eligible_respondents, get_role, respondent_role,
                       set_role, visible_campaign_ids)
from tests.conftest import ADMIN as OWNER, csrf
from tests.helpers5 import account, campaign, entry
from tests.test_scheduler5 import env, world  # noqa: F401  (fixtures)

TZ = ZoneInfo("Europe/Vilnius")
TAYLOR = "taylor.l@gmail.com"
LAURA = "laura.p@gmail.com"


def uid(db, email):
    return db.scalar(select(User.id).where(User.email == email))


@pytest.fixture
def w(db, settings):
    account(db, OWNER, "Alex Morgan")
    account(db, "sam@school.demo.edu", "Sam Lee")
    account(db, TAYLOR, "Taylor Morgan", role="parent")
    account(db, "morgan@school.demo.edu", "Morgan", role="reader")
    c, (s1,) = campaign(db, "Suivi", date(2026, 12, 7), [
        {"name": "Hebdo", "end": date(2027, 1, 31), "per": "weekly", "resp": ["sam@school.demo.edu", TAYLOR],
         "questions": [{"key": "hum"}, {"key": "som", "type": "yesno"}]}])
    for q in db.scalars(select(Question).where(Question.stage_id == s1.id)).all():
        q.roles = ["teacher", "parent"] if q.key == "hum" else ["parent"]
    C.grant_reader(db, c, TAYLOR, settings)
    db.commit()
    return {"c": c, "s1": s1}


# ---- management is owner-only --------------------------------------------------------------------------------

def test_add_admin_owner_only_and_queries(db, w, settings):
    with pytest.raises(AD.AdminError) as e:
        AD.add_admin(db, TAYLOR, "sam@school.demo.edu", settings)
    assert e.value.code == "error.owner_only"
    assert AD.is_owner(OWNER, settings) and not AD.is_admin(db, TAYLOR, settings)
    AD.add_admin(db, TAYLOR, OWNER, settings)          # parent → also_parent kept by default
    db.commit()
    assert AD.is_added_admin(db, TAYLOR, settings) and AD.is_admin(db, TAYLOR, settings)
    assert AD.also_parent(db, TAYLOR, settings) and get_role(db, TAYLOR, settings) == PARENT
    assert respondent_role(db, TAYLOR, settings) == PARENT
    assert db.get(StageRespondent, (w["s1"].id, TAYLOR)) is not None       # parent places kept
    assert db.scalars(select(CampaignReader).where(CampaignReader.email == TAYLOR)).all() == []   # grants dropped
    assert w["c"].id in visible_campaign_ids(db, TAYLOR, ADMIN)
    # an added admin can't manage administrators; nobody can add the owner or twice the same
    for who, target, code in ((TAYLOR, "sam@school.demo.edu", "error.owner_only"), (OWNER, OWNER, "error.is_owner"),
                              (OWNER, TAYLOR, "error.already_admin"), (OWNER, "nobody@x.lt", "error.no_account")):
        with pytest.raises(AD.AdminError) as e:
            AD.add_admin(db, target, who, settings)
        assert e.value.code == code
    with pytest.raises(AD.AdminError):
        AD.set_also_parent(db, TAYLOR, False, TAYLOR, settings)
    with pytest.raises(AD.AdminError):
        AD.remove_admin(db, TAYLOR, TAYLOR, settings)
    with pytest.raises(ValueError):
        set_role(db, TAYLOR, "teacher", settings)      # first remove the administration
    lst = AD.list_admins(db, settings)
    assert [(a.email, a.owner, a.also_parent) for a in lst] == [(OWNER, True, False), (TAYLOR, False, True)]
    assert AD.admin_emails(db, settings) == {OWNER, TAYLOR}


def test_teacher_made_admin_loses_places_and_is_not_respondent(db, w, settings):
    AD.add_admin(db, "sam@school.demo.edu", OWNER, settings)
    db.commit()
    assert db.get(StageRespondent, (w["s1"].id, "sam@school.demo.edu")) is None
    assert not AD.also_parent(db, "sam@school.demo.edu", settings)
    assert respondent_role(db, "sam@school.demo.edu", settings) == READER
    assert "sam@school.demo.edu" not in {a.email for a, _r in eligible_respondents(db, settings)}


# ---- "Aussi parent" -----------------------------------------------------------------------------------------

def test_also_parent_owner_and_added(db, w, settings):
    AD.set_also_parent(db, OWNER, True, OWNER, settings)       # the owner stores the flag too
    db.commit()
    row = db.get(Administrator, OWNER)
    assert row.added_by is None and row.also_parent and AD.also_parent(db, OWNER, settings)
    assert not AD.is_added_admin(db, OWNER, settings)
    elig = {a.email: r for a, r in eligible_respondents(db, settings)}
    assert elig[OWNER] == PARENT and elig[TAYLOR] == PARENT
    # stage editor: the owner can be added to the Parents group, his questions are the parent ones
    db.add(StageRespondent(stage_id=w["s1"].id, email=OWNER, added_at=datetime(2026, 12, 1)))
    db.commit()
    assert C.stage_respondent_roles(db, w["s1"]) == ["teacher", "parent"]
    assert AD.set_also_parent(db, OWNER, False, OWNER, settings) == 1   # unticked: removed from his stages
    db.commit()
    assert db.get(StageRespondent, (w["s1"].id, OWNER)) is None and not AD.also_parent(db, OWNER, settings)
    assert OWNER not in {a.email for a, _r in eligible_respondents(db, settings)}
    with pytest.raises(AD.AdminError) as e:
        AD.set_also_parent(db, "sam@school.demo.edu", True, OWNER, settings)
    assert e.value.code == "error.not_admin"


def test_admin_parent_fills_parent_questions(app, db, w, settings):
    AD.add_admin(db, TAYLOR, OWNER, settings)
    db.commit()
    cu = diary_auth.CurrentUser(id=uid(db, TAYLOR), account_id=1, email=TAYLOR, name="Taylor", is_admin=True,
                                role=ADMIN, also_parent=True)
    pu = cu.as_respondent()
    assert (pu.role, pu.is_admin, pu.answer_role) == (PARENT, True, PARENT)
    plain = diary_auth.CurrentUser(id=1, account_id=1, email=OWNER, name="A", is_admin=True, role=ADMIN)
    assert plain.as_respondent() is plain
    sd = C.stage_dates(w["s1"])
    qs = F.form_questions(db, w["s1"].id, role=pu.role)
    assert [q["id"] for q in qs] == ["hum", "som"]
    e = F.create_entry(db, sd, pu.id, TAYLOR, pu.role, {"hum": 4, "som": True}, datetime(2027, 1, 13, 19), TZ, qs)
    db.commit()
    assert e.author_role == PARENT
    h = F.home(db, TAYLOR, pu.id, PARENT, date(2027, 1, 14), TZ)
    assert [ps.stage.id for ps in h["active"]] == [w["s1"].id]
    # visibility (assumption 92 + mockup 169 text): admins see it, teachers never; the parent author sees it
    assert can_view_entry(db, e, OWNER, ADMIN, uid(db, OWNER))
    assert not can_view_entry(db, e, "sam@school.demo.edu", "teacher", uid(db, "sam@school.demo.edu"))
    assert can_view_entry(db, e, TAYLOR, PARENT, pu.id)
    # scheduler addresses her as a parent respondent
    r = S._recipient(db, TAYLOR, S.SchedEnv(settings, app.state.translations, lambda *_: None, lambda: "A"))
    assert r is not None and r.parent


# ---- removal ----------------------------------------------------------------------------------------------

def test_remove_admin_parent_and_reader(db, w, settings):
    AD.add_admin(db, TAYLOR, OWNER, settings)
    AD.add_admin(db, "sam@school.demo.edu", OWNER, settings)
    db.commit()
    entry(db, TAYLOR, w["s1"], "2027-W01", {"hum": 3}, created=datetime(2027, 1, 6, 19))
    with pytest.raises(AD.AdminError) as e:
        AD.removal_preview(db, OWNER, settings)
    assert e.value.code == "error.is_owner"
    with pytest.raises(AD.AdminError):
        AD.remove_admin(db, OWNER, OWNER, settings)
    assert AD.removal_preview(db, TAYLOR, settings) == {"email": TAYLOR, "new_role": PARENT, "also_parent": True,
                                                          "places": 1}
    assert AD.remove_admin(db, TAYLOR, OWNER, settings) == PARENT
    assert AD.remove_admin(db, "sam@school.demo.edu", OWNER, settings) == READER
    db.commit()
    assert get_role(db, TAYLOR, settings) == PARENT and get_role(db, "sam@school.demo.edu", settings) == READER
    assert db.get(StageRespondent, (w["s1"].id, TAYLOR)) is not None
    assert db.scalars(select(CampaignReader).where(CampaignReader.email == "sam@school.demo.edu")).all() == []
    assert db.scalar(select(Entry).where(Entry.user_id == uid(db, TAYLOR))) is not None     # data kept
    assert db.get(Administrator, TAYLOR) is None and not AD.is_admin(db, TAYLOR, settings)


# ---- admin invite + package wiring -----------------------------------------------------------------------------

def test_admin_invite_owner_only_any_domain_mail(app, db, w, settings):
    auth = app.state.auth
    with pytest.raises(AD.AdminError):
        invites5.import_invites(auth, db, f"{LAURA}; Laura", "fr", ADMIN, by_email=TAYLOR, settings=settings)
    assert db.scalar(select(Account).where(Account.email == LAURA)) is None   # nothing created
    from baltcore_auth import mail as pmail
    kw = invites5.invite_mail_kwargs(ADMIN)
    assert invites5.import_kwargs(ADMIN)["allow_any_domain"] is True
    subjects = {}
    for lang in ("fr", "lt", "en"):
        m = pmail.build(auth.config, "invite", LAURA, "Laura", lang, link="https://x/l", ttl=None,
                        template=kw["mail_template"], subject_key=kw["mail_subject_key"])
        subjects[lang] = (m["Subject"], m.get_body(("plain",)).get_content())
    assert subjects["fr"][0] == "Invitation comme administrateur — Journal de suivi"
    assert "vous invite comme administrateur" in subjects["fr"][1] and "compte Google" in subjects["fr"][1]
    assert subjects["lt"][0].startswith("Kvietimas tapti administratoriumi")
    assert subjects["en"][0].startswith("Invitation as administrator")
    res = invites5.import_invites(auth, db, f"{LAURA}; Laura\n{TAYLOR}; Taylor", "lt", ADMIN, by_email=OWNER,
                                  settings=settings)
    assert [a.email for a in list(res.sent) + list(res.mail_failed)] == [LAURA]
    assert res.existing == [TAYLOR]                                 # existing accounts are not promoted
    db.expire_all()
    acc = db.scalar(select(Account).where(Account.email == LAURA))
    assert not acc.domain_exempt and acc.lang == "lt"
    assert AD.is_added_admin(db, LAURA, settings) and not AD.also_parent(db, LAURA, settings)
    assert not AD.is_admin(db, TAYLOR, settings)
    assert db.get(Role, LAURA).role == READER
    # resend / forgot of the invited admin keep the admin wording (mail_override hook by role)
    hook = invites5.mail_override_hook(app.state.sessionmaker, settings)
    assert hook("invite", acc)["template"] == "auth/mail/invite_reader"
    # R7b: only the DB owner bypasses the Google toggle; there are no global privileged accounts.
    cfg = auth.config
    assert not cfg.google_always_allowed(LAURA) and not cfg.is_privileged(LAURA)
    assert cfg.google_always_allowed(OWNER) and not cfg.is_privileged(OWNER)
    assert not cfg.google_always_allowed("sam@school.demo.edu")


def test_added_admin_google_with_toggle_off_and_removal_next_request(app, db, w, settings, new_client, login):
    AD.add_admin(db, TAYLOR, OWNER, settings)
    acc = db.scalar(select(Account).where(Account.email == TAYLOR))
    acc.domain_exempt = True
    diary_auth.set_google_login_enabled(db, False)
    db.commit()
    c = new_client()
    assert login(c, TAYLOR, name="Taylor").status_code == 403     # only the owner bypasses the toggle
    # an added admin can't be blocked from the row (first remove the administration)
    owner = new_client()
    assert login(owner, OWNER, name="Alex Morgan").status_code == 303
    r = owner.post(f"/admin/teachers/{acc.id}/block", data={"csrf_token": csrf(owner)}, follow_redirects=False)
    assert r.status_code == 403
    # removal: same session, admin tabs gone on the next request; Google no longer guaranteed
    AD.remove_admin(db, TAYLOR, OWNER, settings)
    db.commit()
    assert login(new_client(), TAYLOR, name="Taylor").status_code == 403


def test_require_owner_and_parent_dependencies(app, db, w, settings):
    from app.main import require_owner, require_parent, require_respondent
    from app.main import Denied
    owner = diary_auth.CurrentUser(id=1, account_id=1, email=OWNER, name="A", is_admin=True, role=ADMIN,
                                   is_owner=True)
    added = diary_auth.CurrentUser(id=2, account_id=2, email=TAYLOR, name="I", is_admin=True, role=ADMIN,
                                   also_parent=True)
    assert require_owner(owner) is owner
    with pytest.raises(Denied):
        require_owner(added)
    assert require_parent(added).role == PARENT and require_respondent(added).is_admin
    with pytest.raises(Denied):
        require_parent(owner)


def test_migration_creates_administrators_table(tmp_path, settings):
    import sqlite3
    from pathlib import Path
    from app.main import create_app
    path = tmp_path / "r5.db"
    con = sqlite3.connect(path)
    con.executescript((Path(__file__).parent / "fixtures" / "round5_schema.sql").read_text())
    con.close()
    for _ in range(2):
        a = create_app(settings.with_(database_path=str(path)))
        db = a.state.sessionmaker()
        try:
            assert db.scalars(select(Administrator)).all() == []
            assert AD.admin_emails(db, settings) == {OWNER}
        finally:
            db.close()
            a.state.sessionmaker.kw["bind"].dispose()


# ---- Monday digest to every administrator (owner decision) ------------------------------------------------------

def test_digest_to_all_admins_in_their_language(db, env, world, settings):
    from app.db import Absence  # noqa: F401  (models loaded)
    from tests.test_scheduler5 import run
    c, s1, s2, k, sk = world
    account(db, TAYLOR, "Taylor Morgan", role="parent", lang="lt")
    account(db, LAURA, "Laura", lang="en")
    AD.add_admin(db, TAYLOR, OWNER, settings)
    AD.add_admin(db, LAURA, OWNER, settings)
    db.scalar(select(Account).where(Account.email == LAURA)).status = "invited"   # not accepted yet: no digest
    db.commit()
    assert S.digest_recipients(db, settings) == [OWNER, TAYLOR]
    run(db, env, 2026, 12, 13, 22, 0)
    entry(db, "sam@school.demo.edu", s2, "2026-W51", {"w1": 3}, created=datetime(2026, 12, 18, 13))
    res, msgs = run(db, env, 2026, 12, 21, 6, 0)
    assert sorted(r["email"] for r in res if r["kind"] == "digest") == sorted([OWNER, TAYLOR])
    subj = {m["To"]: m["Subject"] for m in msgs}
    assert subj[OWNER].startswith("Journal de suivi — résumé")
    assert "savaitės nuo 14.12 iki 18.12 suvestinė" in subj[TAYLOR]          # school days only
    assert [r for r in run(db, env, 2026, 12, 22, 9, 0)[0] if r["kind"] == "digest"] == []   # once per week
    # a removed administrator no longer gets it
    AD.remove_admin(db, TAYLOR, OWNER, settings)
    db.commit()
    assert S.digest_recipients(db, settings) == [OWNER]
