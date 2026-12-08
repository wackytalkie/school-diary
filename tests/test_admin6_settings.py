"""Round 6 admin pages: Paramètres → Vacances scolaires (series + periods CRUD) and Jours fériés (read-only), the
admin tab Absences, Enseignants (parent role, password-only badge, campaign counts, any-domain rules)."""
from datetime import date

from sqlalchemy import select

from app import holidays as H
from app.db import Absence, Campaign, HolidayPeriod, HolidaySeries
from app.roles import get_role
from tests.admin6_fixtures import KID, SAM, PAR, PAR2, MORGAN, clients6, post, w6, world  # noqa: F401
from tests.conftest import account_by_email
from tests.reader_grants import grant_reader


def reload(db, obj):
    db.expire_all()
    return db.get(type(obj), obj.id)


# --------------------------------------------------------------------------- Vacances scolaires (114–116, 147–148)

def test_settings_holiday_series_and_public_lists(admin, w6):
    r = admin.get("/admin/settings")
    assert r.status_code == 200
    hol = r.context["hol"]
    assert {s["name"] for s in hol["series"]} == {"Vacances France 2026–2027", "Vacances Lituanie 2026–2027"}
    used = {s["name"]: s["used"] for s in hol["series"]}
    assert used["Vacances Lituanie 2026–2027"] == 1 and used["Vacances France 2026–2027"] == 0
    assert "Vacances scolaires" in r.text and "Nouvelle série" in r.text and "Créer la série" in r.text
    assert "aucun projet" in r.text
    # Jours fériés: both read-only lists for the school year
    assert "Jours fériés" in r.text and "2026–2027 · Lituanie" in r.text
    assert "Lituanie — jours fériés officiels" in r.text and "France — jours fériés nationaux" in r.text
    assert "Rétablissement de l&#39;État lituanien" in r.text and "Armistice 1918" in r.text
    assert 'style="' not in r.text.split("<main")[1]


def test_settings_open_series_rename_and_edit_rows(admin, w6):
    ser, ser2 = w6["ser"], w6["ser2"]
    r = admin.get(f"/admin/settings?serie={ser.id}")
    assert r.context["hol"]["cur"].id == ser.id
    assert "Vacances de Noël" in r.text and "Kalėdų atostogos" in r.text
    assert f'action="/admin/settings/holidays/{ser.id}/periods"' in r.text
    r = admin.get(f"/admin/settings?serie={ser2.id}")
    assert r.context["hol"]["cur"].id == ser2.id and "Aucune période : ajoutez la première ci-dessous." in r.text
    r = admin.get(f"/admin/settings?rename={ser2.id}")
    assert f'action="/admin/settings/holidays/{ser2.id}/rename"' in r.text
    p = ser.periods[0]
    r = admin.get(f"/admin/settings?serie={ser.id}&edit={p.id}")
    assert f'action="/admin/settings/holidays/{ser.id}/periods/{p.id}"' in r.text and 'value="2026-12-21"' in r.text
    # junk query params never 500
    for qs in ("serie=abc", "serie=999999", "rename=-1", "edit=x", "serie=" + "9" * 40):
        assert admin.get(f"/admin/settings?{qs}").status_code == 200, qs


def test_series_create_rename_delete(admin, w6, db):
    r = post(admin, "/admin/settings/holidays", {"name": ""})
    assert r.status_code == 422 and r.context["hol"]["errors"] == {"name": "error.required"}
    r = post(admin, "/admin/settings/holidays", {"name": "x" * 500})
    assert r.status_code == 422 and r.context["hol"]["errors"]["name"] == "error.too_long"
    r = post(admin, "/admin/settings/holidays", {"name": "Vacances 2027–2028"})
    assert r.status_code == 303
    x = db.scalar(select(HolidaySeries).where(HolidaySeries.name == "Vacances 2027–2028"))
    assert x is not None and r.headers["location"].startswith(f"/admin/settings?serie={x.id}")
    # rename
    r = post(admin, f"/admin/settings/holidays/{x.id}/rename", {"name": ""})
    assert r.status_code == 422 and r.context["hol"]["rename"] == x.id
    assert post(admin, f"/admin/settings/holidays/{x.id}/rename", {"name": "Vacances 27–28"}).status_code == 303
    assert reload(db, x).name == "Vacances 27–28"
    # delete: unused → ok; used by a campaign → error.series_used
    xid = x.id
    assert post(admin, f"/admin/settings/holidays/{xid}/delete").status_code == 303
    db.expire_all()
    assert db.get(HolidaySeries, xid) is None
    ser = w6["ser"]
    r = post(admin, f"/admin/settings/holidays/{ser.id}/delete")
    assert r.status_code == 422 and r.context["hol"]["errors"] == {"series": "error.series_used"}
    assert "Cette série est utilisée par un projet." in r.text
    assert db.get(HolidaySeries, ser.id) is not None
    # unknown
    for p in ("/admin/settings/holidays/9999/rename", "/admin/settings/holidays/9999/delete",
              "/admin/settings/holidays/9999/periods"):
        assert post(admin, p, {"name": "x"}).status_code == 404, p


def test_series_used_only_by_cancelled_campaign_can_be_deleted(admin, w6, db):
    ser, c = w6["ser"], w6["c"]
    sid = ser.id
    assert post(admin, f"/admin/projects/{c.id}/cancel", {"ack": "1"}).status_code == 303
    assert post(admin, f"/admin/settings/holidays/{sid}/delete").status_code == 303
    db.expire_all()
    assert db.get(HolidaySeries, sid) is None and reload(db, c).holiday_series_id is None


def test_period_add_edit_delete(admin, w6, db):
    ser2 = w6["ser2"]
    base = f"/admin/settings/holidays/{ser2.id}/periods"
    r = post(admin, base, {"name_fr": "", "start": "2027-02-13", "end": "2027-02-01"})
    assert r.status_code == 422
    errs = r.context["hol"]["errors"]
    assert errs["name_fr"] == "error.required" and errs["end"] == "error.end_before_start"
    assert "La fin doit être le même jour que le début ou après." in r.text
    assert r.context["hol"]["values"]["start"] == "2027-02-13"
    r = post(admin, base, {"name_fr": "Hiver", "start": "zz", "end": ""})
    assert r.status_code == 422 and {"start", "end"} <= set(r.context["hol"]["errors"])
    r = post(admin, base, {"name_fr": "Vacances d'hiver", "name_lt": "Žiemos atostogos", "name_en": "Winter",
                           "start": "2027-02-13", "end": "2027-02-28"})
    assert r.status_code == 303 and r.headers["location"].startswith(f"/admin/settings?serie={ser2.id}")
    p = db.scalar(select(HolidayPeriod).where(HolidayPeriod.series_id == ser2.id))
    assert p.name == {"fr": "Vacances d'hiver", "lt": "Žiemos atostogos", "en": "Winter"}
    assert (p.start, p.end) == (date(2027, 2, 13), date(2027, 2, 28))
    # edit (inline row)
    r = post(admin, f"{base}/{p.id}", {"name_fr": "Hiver", "start": "2027-02-20", "end": "2027-02-10"})
    assert r.status_code == 422 and r.context["hol"]["edit"] == p.id
    assert post(admin, f"{base}/{p.id}", {"name_fr": "Hiver", "start": "2027-02-15",
                                          "end": "2027-02-19"}).status_code == 303
    p = reload(db, p)
    assert p.name["fr"] == "Hiver" and p.start == date(2027, 2, 15)
    # a period of another series is not reachable through this one
    other = w6["ser"].periods[0]
    assert post(admin, f"{base}/{other.id}", {"name_fr": "x", "start": "2027-02-15",
                                              "end": "2027-02-19"}).status_code == 404
    assert post(admin, f"{base}/{other.id}/delete").status_code == 404
    # delete
    pid = p.id
    assert post(admin, f"{base}/{pid}/delete").status_code == 303
    db.expire_all()
    assert db.get(HolidayPeriod, pid) is None


def test_holidays_admin_only_and_csrf(clients6, admin, w6, db):
    ser = w6["ser"]
    p = ser.periods[0]
    paths = ["/admin/settings/holidays", f"/admin/settings/holidays/{ser.id}/rename",
             f"/admin/settings/holidays/{ser.id}/delete", f"/admin/settings/holidays/{ser.id}/periods",
             f"/admin/settings/holidays/{ser.id}/periods/{p.id}",
             f"/admin/settings/holidays/{ser.id}/periods/{p.id}/delete"]
    data = {"name": "X", "name_fr": "X", "start": "2027-02-01", "end": "2027-02-02"}
    for name, cl in clients6.items():
        for path in paths:
            r = post(cl, path, data, token="auto" if name != "anon" else "x")
            assert r.status_code in ((302, 303, 403) if name == "anon" else (403,)), (name, path)
    for path in paths:
        assert post(admin, path, data, token=None).status_code == 403, path
    assert reload(db, ser).name == "Vacances Lituanie 2026–2027" and len(reload(db, ser).periods) == 1


# --------------------------------------------------------------------------- Absences tab (155–157)

def test_absences_page(admin, w6):
    r = admin.get("/admin/absences")
    assert r.status_code == 200
    assert "Absences de l&#39;élève" in r.text and "Absences notées" in r.text
    row = r.context["rows"][0]
    assert row["cat"] == "maladie" and row["n"] == 5 and row["by_role"] == "parent" and row["can_delete"]
    assert "Maladie" in r.text and "Taylor Morgan" in r.text and "lundi 11.01.2027" in r.text
    assert 'name="category"' in r.text and 'type="date"' in r.text
    assert f'action="/admin/absences/{w6["abs"].id}/delete"' in r.text
    assert 'style="' not in r.text.split("<main")[1]


def test_absences_add_any_dates_and_validation(admin, w6, db):
    # admin: any dates, also long past
    r = post(admin, "/admin/absences", {"start": "2026-09-07", "end": "2026-09-08", "category": "famille"})
    assert r.status_code == 303 and r.headers["location"] == "/admin/absences"
    a = db.scalar(select(Absence).where(Absence.start == date(2026, 9, 7)))
    assert a.created_by_role == "admin" and a.category == "famille" and a.end == date(2026, 9, 8)
    r = post(admin, "/admin/absences", {"start": "2027-03-10", "end": "2027-03-01", "category": "autre"})
    assert r.status_code == 422 and r.context["errors"]["end"] == "error.end_before_start"
    assert "La fin doit être le même jour que le début ou après." in r.text
    assert r.context["values"]["start"] == "2027-03-10"
    r = post(admin, "/admin/absences", {"start": "", "end": "x", "category": "vacances"})
    assert r.status_code == 422
    assert set(r.context["errors"]) == {"start", "end", "category"}
    assert db.scalar(select(Absence).where(Absence.start == date(2027, 3, 10))) is None


def test_absences_delete(admin, w6, db):
    a = w6["abs"]
    aid = a.id
    assert post(admin, f"/admin/absences/{aid}/delete").status_code == 303
    db.expire_all()
    assert db.get(Absence, aid) is None
    assert post(admin, f"/admin/absences/{aid}/delete").status_code == 404
    assert post(admin, "/admin/absences/abc/delete").status_code in (404, 422)


def test_absences_admin_only_and_csrf(clients6, admin, w6, db):
    a = w6["abs"]
    for name, cl in clients6.items():
        r = cl.get("/admin/absences")
        if name == "anon":
            assert r.status_code in (302, 303) and "/admin" not in r.headers["location"]
        else:
            assert r.status_code == 403, name
        tok = "auto" if name != "anon" else "x"
        assert post(cl, "/admin/absences", {"start": "2027-02-01", "end": "2027-02-02",
                                            "category": "autre"}, token=tok).status_code in (302, 303, 403), name
        assert post(cl, f"/admin/absences/{a.id}/delete", token=tok).status_code in (302, 303, 403), name
    assert post(admin, "/admin/absences", {"start": "2027-02-01", "end": "2027-02-02", "category": "autre"},
                token=None).status_code == 403
    assert post(admin, f"/admin/absences/{a.id}/delete", token=None).status_code == 403
    assert db.get(Absence, a.id) is not None and len(db.scalars(select(Absence)).all()) == 1


def test_admin_nav_has_absences_tab(admin, w6):
    r = admin.get("/admin/projects")
    nav = r.text.split("<main")[0]
    assert 'href="/admin/absences"' in nav
    assert nav.index('href="/admin/teachers"') < nav.index('href="/admin/absences"') < nav.index('href="/admin/settings"')


# --------------------------------------------------------------------------- Enseignants (86)

def test_teachers_parent_row(admin, w6, db):
    c = w6["c"]
    grant_reader(db, c, PAR, admin.app.state.settings)
    db.commit()
    r = admin.get("/admin/teachers")
    assert r.status_code == 200
    assert "Inviter" in r.text and "Une ligne par personne" in r.text
    assert 'value="parent"' in r.text
    assert "Un lecteur ne remplit rien. Un parent remplit ses questionnaires." in r.text
    rows = {x["email"]: x for x in r.context["teachers"]}
    par = rows[PAR]
    assert par["role"] == "parent" and par["password_only"] and par["acc_short"] == "1 projet"
    assert rows[MORGAN]["acc_short"] == "1 projet" and not rows[SAM]["password_only"]
    assert '<span class="method" title="Adresse hors de l&#39;école : connexion par mot de passe, Google refusé">' in r.text and "1 projet" in r.text


def test_invite_parent_any_domain(admin, w6, db, monkeypatch):
    calls = {}
    from app import invites5
    real = invites5.import_kwargs

    def spy(role):
        calls["role"] = role
        return real(role)
    monkeypatch.setattr(invites5, "import_kwargs", spy)
    r = post(admin, "/admin/teachers/invite", {"list": "mama@gmail.com; Mama", "lang": "lt", "role": "parent"})
    assert r.status_code == 200 and calls["role"] == "parent"
    res = r.context["result"]
    assert res["sent"] + res["mail_failed"] == ["mama@gmail.com"] and not res["rejected"]
    assert get_role(db, "mama@gmail.com", admin.app.state.settings) == "parent"
    # Global auth domains are disabled in R7b; project rules validate membership invites.
    r = post(admin, "/admin/teachers/invite", {"list": "prof@gmail.com", "lang": "fr", "role": "teacher"})
    assert r.status_code == 200 and r.context["result"]["mail_failed"] == ["prof@gmail.com"]
    assert not r.context["result"]["rejected"]
    assert post(admin, "/admin/teachers/invite", {"list": "x@school.demo.edu", "lang": "fr",
                                                   "role": "boss"}).status_code == 422


def test_role_change_domain_rule(admin, w6, db):
    acc = account_by_email(db, PAR)
    r = admin.get(f"/admin/teachers/{acc.id}/role?role=teacher")
    assert r.status_code == 422 and r.context["error"] == "error.domain_role" and r.context["impact"] is None
    r = post(admin, f"/admin/teachers/{acc.id}/role", {"role": "teacher", "confirm": "1"})
    assert r.status_code == 422 and r.context["error"] == "error.domain_role"
    assert get_role(db, PAR, admin.app.state.settings) == "parent"
    # parent → reader is fine (any domain), with the warning step first
    r = post(admin, f"/admin/teachers/{acc.id}/role", {"role": "reader"})
    assert r.status_code == 422 and r.context["new_role"] == "reader" and r.context["impact"] is not None
    assert post(admin, f"/admin/teachers/{acc.id}/role", {"role": "reader", "confirm": "1"}).status_code == 303
    assert get_role(db, PAR, admin.app.state.settings) == "reader"
    # a school address may become a parent
    acc2 = account_by_email(db, SAM)
    r = admin.get(f"/admin/teachers/{acc2.id}/role?role=parent")
    assert r.status_code == 200 and r.context["impact"] is not None
    assert r.context["new_role"] == "parent"


def test_teachers_pages_admin_only(clients6, w6):
    for name, cl in clients6.items():
        r = cl.get("/admin/teachers")
        assert r.status_code in ((302, 303) if name == "anon" else (403,)), name
