"""Round 6 additional administrators — admin side (sheet 33, mockups 162–168, 173; CORE_API §11):
Enseignants owner vs added-admin view, owner-only "Administrateur" invite and promotion (Changer le rôle),
admin page ("Aussi parent"), removal confirmation, stage editor badge, "Mes questionnaires" tab, access + CSRF."""
from datetime import datetime

import pytest
from sqlalchemy import select

from app import admins as A
from app.db import CampaignReader, StageRespondent
from app.roles import get_role
from tests.admin6_fixtures import KID, SAM, PAR, PAR2, MORGAN, post, w6, world  # noqa: F401
from tests.conftest import ADMIN, account_by_email
from tests.helpers5 import account

ADD = "laura@school.demo.edu"          # added administrator, "Aussi parent"
ADD2 = "viktor@school.demo.edu"        # added administrator, not parent


@pytest.fixture
def adm(app, db, w6):
    s = app.state.settings
    account(db, ADMIN, "Alex Morgan")
    account(db, ADD, "Laura Petrauskienė", role="parent")
    account(db, ADD2, "Viktor K.")
    w6["s2"].respondents.append(StageRespondent(stage_id=w6["s2"].id, email=ADD, added_at=datetime(2026, 12, 1)))
    db.commit()
    A.add_admin(db, ADD, ADMIN, s, also_parent_flag=True)
    A.add_admin(db, ADD2, ADMIN, s, also_parent_flag=False)
    db.commit()
    return {**w6, "settings": s}


@pytest.fixture
def added(new_client, login, adm):
    """Logged-in added administrator (not the owner)."""
    c = new_client()
    assert login(c, ADD2).status_code == 303
    return c


@pytest.fixture
def others(new_client, login, adm):
    out = {}
    for name, email in (("teacher", SAM), ("reader", MORGAN), ("student", KID), ("parent", PAR2)):
        c = new_client()
        assert login(c, email).status_code == 303, name
        out[name] = c
    out["anon"] = new_client()
    return out


def acc_id(db, email):
    return account_by_email(db, email).id


def row_html(text, email):
    """The <tr> of the Enseignants table containing ``email``."""
    i = text.index(email, text.index("<tbody>"))
    return text[text.rindex("<tr", 0, i):text.index("</tr>", i)]


# --------------------------------------------------------------------------- Enseignants (162–165)

def test_teachers_owner_view(admin, adm, db):
    r = admin.get("/admin/teachers")
    assert r.status_code == 200 and r.context["owner_view"] is True
    t = r.text
    assert "Inviter" in t and "Une ligne par personne" in t and "<summary>?</summary>" in t
    assert '<option value="admin"' in t
    rows = {x["email"]: x for x in r.context["teachers"]}
    assert rows[ADMIN]["owner"] and rows[ADD]["added_admin"] and rows[ADD]["also_parent"]
    assert rows[ADD]["role"] == "admin" and rows[ADD2]["role"] == "admin"
    owner_row, add_row = row_html(t, ADMIN), row_html(t, ADD)
    assert "Propriétaire" in owner_row and "Retirer l&#39;administration" not in owner_row
    assert f'href="/admin/teachers/{acc_id(db, ADMIN)}/admin"' in owner_row
    assert "Aussi parent" in add_row and f'href="/admin/teachers/{acc_id(db, ADD)}/admin"' in add_row
    assert f'href="/admin/teachers/{acc_id(db, ADD)}/admin/remove"' in add_row
    assert "Mot de passe" in add_row and "Google" in add_row
    for action in ("/link", "/block", "/resend", "/role"):
        assert f'/admin/teachers/{acc_id(db, ADD)}{action}"' not in add_row, action
    # the parent row: plain "Mot de passe" (mockup 86)
    par_row = row_html(t, PAR)
    assert "Mot de passe" in par_row and "uniquement" not in par_row


def test_teachers_added_admin_view(added, adm, db):
    r = added.get("/admin/teachers")
    assert r.status_code == 200 and r.context["owner_view"] is False
    t = r.text
    assert "Inviter" in t and "Une ligne par personne" in t
    assert '<option value="admin"' not in t
    for email in (ADMIN, ADD):
        row = row_html(t, email)
        assert "/admin\"" not in row and "/admin/remove" not in row and "<form" not in row, email
    # an added admin manages every other row like the owner
    assert f'/admin/teachers/{acc_id(db, SAM)}/role"' in t


def test_invite_admin_owner_only(admin, added, adm, db, monkeypatch):
    s = adm["settings"]
    r = post(added, "/admin/teachers/invite", {"list": "x.admin@gmail.com", "lang": "fr", "role": "admin"})
    assert r.status_code == 422 and r.context["errors"]["role"] == "error.invalid"
    assert account_by_email(db, "x.admin@gmail.com") is None
    r = post(admin, "/admin/teachers/invite", {"list": "new.admin@gmail.com; Nouvelle", "lang": "lt",
                                               "role": "admin"})
    assert r.status_code == 200
    res = r.context["result"]
    assert res["sent"] + res["mail_failed"] == ["new.admin@gmail.com"] and not res["rejected"]
    db.expire_all()
    assert A.is_added_admin(db, "new.admin@gmail.com", s) and not A.also_parent(db, "new.admin@gmail.com", s)
    assert not account_by_email(db, "new.admin@gmail.com").domain_exempt
    assert r.context["form"]["role"] == "admin" and '<option value="admin" selected>' in r.text
    # existing accounts are reported, not promoted
    r = post(admin, "/admin/teachers/invite", {"list": SAM, "lang": "fr", "role": "admin"})
    assert r.context["result"]["existing"] and not A.is_admin(db, SAM, s)


def test_admin_rows_refuse_row_actions(admin, added, adm, db):
    for email in (ADMIN, ADD):
        aid = acc_id(db, email)
        for cl in (admin, added):
            assert cl.get(f"/admin/teachers/{aid}/role").status_code == 403
            for action in ("role", "block", "link", "resend", "unblock"):
                assert post(cl, f"/admin/teachers/{aid}/{action}", {"role": "teacher"}).status_code == 403, action
    assert A.is_admin(db, ADD, adm["settings"])


# --------------------------------------------------------------------------- promotion (Changer le rôle)

def test_promote_parent_owner(admin, adm, db):
    s = adm["settings"]
    aid = acc_id(db, PAR)
    r = admin.get(f"/admin/teachers/{aid}/role")
    assert '<option value="admin"' in r.text
    r = admin.get(f"/admin/teachers/{aid}/role?role=admin")
    assert r.status_code == 200 and r.context["new_role"] == "admin"
    assert 'name="also_parent" value="1" checked' in r.text            # pre-ticked: the account is a parent
    assert "Suivi 2e trimestre · 2. Suivi hebdomadaire" in r.text          # its stage places
    # without confirm: step 1 again
    r = post(admin, f"/admin/teachers/{aid}/role", {"role": "admin", "also_parent": "1"})
    assert r.status_code == 422 and not A.is_admin(db, PAR, s)
    r = post(admin, f"/admin/teachers/{aid}/role", {"role": "admin", "also_parent": "1", "confirm": "1"})
    assert r.status_code == 303 and r.headers["location"] == "/admin/teachers"
    db.expire_all()
    assert A.is_added_admin(db, PAR, s) and A.also_parent(db, PAR, s)
    assert db.scalar(select(StageRespondent).where(StageRespondent.email == PAR)) is not None   # places kept


def test_promote_reader_drops_grants(admin, adm, db):
    s = adm["settings"]
    aid = acc_id(db, MORGAN)
    r = admin.get(f"/admin/teachers/{aid}/role?role=admin")
    assert 'name="also_parent" value="1">' in r.text                   # not pre-ticked
    assert "Accès en lecture retirés" in r.text and "Suivi 2e trimestre" in r.text
    assert post(admin, f"/admin/teachers/{aid}/role", {"role": "admin", "confirm": "1"}).status_code == 303
    db.expire_all()
    assert A.is_added_admin(db, MORGAN, s) and not A.also_parent(db, MORGAN, s)
    assert db.scalar(select(CampaignReader).where(CampaignReader.email == MORGAN)) is None


def test_promote_outside_domain_becomes_exempt(admin, adm, db):
    account(db, "someone@yahoo.com", "Someone", role="reader")
    aid = acc_id(db, "someone@yahoo.com")
    assert not account_by_email(db, "someone@yahoo.com").domain_exempt
    assert post(admin, f"/admin/teachers/{aid}/role", {"role": "admin", "confirm": "1"}).status_code == 303
    assert account_by_email(db, "someone@yahoo.com").domain_exempt


def test_promote_not_for_added_admins(added, adm, db):
    aid = acc_id(db, SAM)
    r = added.get(f"/admin/teachers/{aid}/role?role=admin")
    assert r.status_code == 200 and r.context["new_role"] is None and '<option value="admin"' not in r.text
    assert post(added, f"/admin/teachers/{aid}/role", {"role": "admin", "confirm": "1"}).status_code == 403
    assert not A.is_admin(db, SAM, adm["settings"])


# --------------------------------------------------------------------------- admin page (167–168)

def test_admin_page_owner_own_and_added(admin, adm, db):
    s = adm["settings"]
    r = admin.get(f"/admin/teachers/{acc_id(db, ADMIN)}/admin")
    assert r.status_code == 200
    assert "Votre compte administrateur" in r.text and "ne peut pas être retiré" in r.text
    assert "Retirer l&#39;administration…" not in r.text and 'name="also_parent" value="1">' in r.text
    # the owner may be "Aussi parent" too
    assert post(admin, f"/admin/teachers/{acc_id(db, ADMIN)}/admin", {"also_parent": "1"}).status_code == 303
    db.expire_all()
    assert A.also_parent(db, ADMIN, s)
    r = admin.get(f"/admin/teachers/{acc_id(db, ADD)}/admin")
    assert "Ajouté par le propriétaire" in r.text and 'name="also_parent" value="1" checked' in r.text
    assert "« Laura Petrauskienė · Parent »" in r.text
    assert f'href="/admin/teachers/{acc_id(db, ADD)}/admin/remove"' in r.text
    # unticking removes the stage places, answers kept
    assert post(admin, f"/admin/teachers/{acc_id(db, ADD)}/admin", {}).status_code == 303
    db.expire_all()
    assert not A.also_parent(db, ADD, s)
    assert db.scalar(select(StageRespondent).where(StageRespondent.email == ADD)) is None
    # not an administrator → 404
    assert admin.get(f"/admin/teachers/{acc_id(db, SAM)}/admin").status_code == 404
    assert admin.get("/admin/teachers/99999/admin").status_code == 404


def test_admin_page_owner_only_and_csrf(admin, added, others, adm, db):
    aid = acc_id(db, ADD)
    for cl in [added] + list(others.values()):
        r = cl.get(f"/admin/teachers/{aid}/admin")
        assert r.status_code in (302, 303, 403)
        r = post(cl, f"/admin/teachers/{aid}/admin", {"also_parent": "1"}, token="x" if cl is others["anon"]
                 else "auto")
        assert r.status_code in (302, 303, 403)
    assert post(admin, f"/admin/teachers/{aid}/admin", {}, token=None).status_code == 403
    assert A.also_parent(db, ADD, adm["settings"])


# --------------------------------------------------------------------------- removal (166)

def test_remove_admin_parent_and_reader(admin, adm, db):
    s = adm["settings"]
    aid = acc_id(db, ADD)
    r = admin.get(f"/admin/teachers/{aid}/admin/remove")
    assert r.status_code == 200
    assert "Retirer l&#39;administration à Laura Petrauskienė ?" in r.text
    assert "<strong>Parent</strong>" in r.text and "car « Aussi parent » est coché" in r.text
    assert post(admin, f"/admin/teachers/{aid}/admin/remove").status_code == 303
    db.expire_all()
    assert not A.is_admin(db, ADD, s) and get_role(db, ADD, s) == "parent"
    assert db.scalar(select(StageRespondent).where(StageRespondent.email == ADD)) is not None
    # now an ordinary row again: role page reachable
    assert admin.get(f"/admin/teachers/{aid}/role").status_code == 200
    aid2 = acc_id(db, ADD2)
    r = admin.get(f"/admin/teachers/{aid2}/admin/remove")
    assert "Lecteur (aucun projet)" in r.text
    assert post(admin, f"/admin/teachers/{aid2}/admin/remove").status_code == 303
    db.expire_all()
    assert get_role(db, ADD2, s) == "reader"


def test_remove_owner_refused_and_access(admin, added, others, adm, db):
    s = adm["settings"]
    oid = acc_id(db, ADMIN)
    assert admin.get(f"/admin/teachers/{oid}/admin/remove").status_code == 403
    assert post(admin, f"/admin/teachers/{oid}/admin/remove").status_code == 403
    aid = acc_id(db, ADD)
    assert post(admin, f"/admin/teachers/{aid}/admin/remove", token=None).status_code == 403
    assert added.get(f"/admin/teachers/{aid}/admin/remove").status_code == 403
    assert post(added, f"/admin/teachers/{aid}/admin/remove").status_code == 403
    for name, cl in others.items():
        assert cl.get(f"/admin/teachers/{aid}/admin/remove").status_code in ((302, 303) if name == "anon"
                                                                             else (403,)), name
    db.expire_all()
    assert A.is_added_admin(db, ADD, s)
    assert admin.get(f"/admin/teachers/{acc_id(db, SAM)}/admin/remove").status_code == 404


# --------------------------------------------------------------------------- stage editor (173) and tabs (169)

def test_stage_editor_parent_admin_badge(admin, adm):
    r = admin.get(f"/admin/stages/{adm['s2'].id}?section=respondents")
    t = r.text
    i = t.index(ADD)
    item = t[t.rindex("<label", 0, i):t.index("</label>", i)]
    assert 'class="badge accent outline">Admin du projet<' in item
    assert ADD2 not in t                                        # admins without "Aussi parent" are never listed
    assert "Les administrateurs « Aussi parent » figurent dans le groupe Parents." not in t


def test_mes_questionnaires_tab(new_client, login, added, admin, adm, db):
    nav = lambda r: r.text.split("<main")[0]
    assert 'href="/fill"' not in nav(added.get("/admin/projects"))         # not "Aussi parent"
    assert 'href="/fill"' not in nav(admin.get("/admin/projects"))
    c = new_client()
    assert login(c, ADD).status_code == 303
    r = c.get("/admin/projects")
    n = nav(r)
    assert 'href="/fill"' in n and "Aujourd’hui" in n and "Gestion :" not in n
    # Today comes first; global settings (/admin/settings) are owner-only and not offered to an added admin.
    assert n.index('href="/fill"') < n.index('href="/admin/teachers"') and 'href="/admin/settings"' not in n
