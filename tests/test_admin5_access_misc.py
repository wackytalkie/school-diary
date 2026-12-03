"""Round 5 admin: access control of every admin route, admin Entrées (anonymous badge, stage filter, export),
Enseignants (Rôle column, role on invite, role change), Paramètres lists (Matières, Moments), nav, i18n."""
import csv
import io

import pytest
from sqlalchemy import select

from app import lists
from app.db import CampaignReader, ListItem, Role, StageRespondent
from tests.admin5_fixtures import JAMIE, KID, JORDAN, SAM, MORGAN, post, role_clients, world  # noqa: F401
from tests.conftest import ADMIN, account_by_email

GETS = ["/admin/campaigns", "/admin/campaigns/new", "/admin/campaigns/{c}", "/admin/campaigns/{c}/edit",
        "/admin/campaigns/{c}/fill", "/admin/campaigns/{c}/charts", "/admin/campaigns/{c}/stages/new",
        "/admin/stages/{s}", "/admin/stages/{s}/questions/new", "/admin/stages/{s}/questions/new?type=date",
        "/admin/stages/{s}/preview", "/admin/stages/{s}/preview/frame", "/admin/questions/{q}/edit",
        "/admin/questions", "/admin/questions/new", "/admin/questions/preview",
        "/admin", "/admin/export.csv", "/admin/export.xlsx", "/admin/teachers", "/admin/teachers/{a}/role",
        "/admin/settings"]
POSTS = ["/admin/campaigns", "/admin/campaigns/{c}", "/admin/campaigns/{c}/schedule",
         "/admin/campaigns/{c}/final-thanks",
         "/admin/campaigns/{c}/stages", "/admin/stages/{s}", "/admin/stages/{s}/delete", "/admin/stages/{s}/move",
         "/admin/stages/{s}/copy-questions", "/admin/stages/{s}/questions", "/admin/stages/{s}/preview/frame",
         "/admin/questions/{q}", "/admin/questions/{q}/move", "/admin/questions/{q}/visibility",
         "/admin/teachers/invite", "/admin/teachers/{a}/role",
         "/admin/settings/lists/subject", "/admin/settings/lists/subject/{i}/move",
         "/admin/settings/lists/subject/{i}/visibility", "/admin/settings/label", "/admin/settings/recipients",
         "/admin/settings/test-mail"]


def fmt(path, world, db):
    from app.db import Question
    q = db.scalar(select(Question).where(Question.key == "humeur"))
    return path.format(c=world["c"].id, s=world["s3"].id, q=q.id, a=account_by_email(db, SAM).id,
                       i=lists.items(db, "subject")[0].id)


@pytest.mark.parametrize("role", ["teacher", "reader", "student"])
def test_non_admins_get_403_everywhere(role_clients, world, db, role):
    c = role_clients[role]
    for path in GETS:
        assert c.get(fmt(path, world, db)).status_code == 403, (role, path)
    for path in POSTS:
        assert post(c, fmt(path, world, db), {"direction": "up", "name_fr": "x"}).status_code == 403, (role, path)


def test_anonymous_redirected_to_login(role_clients, world, db):
    c = role_clients["anon"]
    for path in GETS:
        r = c.get(fmt(path, world, db))
        assert r.status_code == 303 and r.headers["location"] == "/", path


def test_admin_posts_need_csrf(admin, world, db):
    snapshot = (len(world["c"].stages), world["c"].final_thanks)
    for path in POSTS:
        p = fmt(path, world, db)
        assert post(admin, p, {"direction": "up", "name_fr": "x"}, token=None).status_code == 403, p
        assert post(admin, p, {"direction": "up", "name_fr": "x"}, token="bad").status_code == 403, p
    db.expire_all()
    assert (len(world["c"].stages), world["c"].final_thanks) == snapshot


def test_admin_tabs(admin, world):
    page = admin.get("/admin/campaigns").text
    nav = page[page.index('class="tabs"'):page.index("</nav>", page.index('class="tabs"'))]
    tabs = ("Projets", "Synthèse", "Utilisateurs", "Absences", "Paramètres")
    assert [t for t in tabs if t in nav] == list(tabs)
    assert [nav.index(t) for t in tabs] == sorted(nav.index(t) for t in tabs)   # round-7 order
    assert "Questionnaire" not in nav and 'href="/admin/questions"' not in nav
    assert 'aria-current="page">Projets' in nav
    stage_nav = admin.get(f"/admin/stages/{world['s2'].id}").text
    assert 'aria-current="page">Projets' in stage_nav


# --------------------------------------------------------------------------- Entrées (63)

def test_admin_entries_anonymous_badge_real_name_and_stage_filter(admin, world):
    r = admin.get("/admin")
    assert r.status_code == 200 and r.context["total"] == 4
    jordan = next(g for g in r.context["groups"] if g["author"].email == JORDAN)
    assert jordan["author"].name == "Jordan Kim"                       # admin sees the real author
    assert "anonyme · affiché « Enseignant(e) »" in r.text
    assert "Les lecteurs, l&#39;élève et les e-mails voient « Enseignant(e) »" in r.text
    assert "Suivi hebdomadaire · S1" in r.text and "saisi le 08.01 à 14:00" in r.text
    assert "Élève" in r.text                                             # student author badge
    assert any("Suivi 2e trimestre · 2. Suivi hebdomadaire" == label for _sid, label in r.context["stages"])
    r = admin.get(f"/admin?stage={world['s2'].id}")
    assert r.context["total"] == 2 and r.context["filters"]["stage"] == str(world["s2"].id)
    assert r.context["export_query"] == f"stage={world['s2'].id}"


def test_admin_entries_teacher_filter_and_observation_meta(admin, world, db):
    from app.db import User
    sam = db.scalar(select(User).where(User.email == SAM))
    r = admin.get(f"/admin?teacher_id={sam.id}")
    assert r.context["total"] == 2 and {g["author"].email for g in r.context["groups"]} == {SAM}
    r = admin.get("/admin?teacher_id=x&stage=y&date_from=bad")
    assert r.context["total"] == 4
    assert r.context["filters"] == {"teacher_id": "", "stage": "", "date_from": "", "date_to": "", "anonymous": ""}


def test_admin_summary_teacher_groups_default_closed_and_expand_all_preserves_filters(admin, world):
    closed = admin.get(f"/admin?stage={world['s2'].id}")
    assert closed.status_code == 200
    assert closed.text.count('<details class="teacher-group">') == len(closed.context["groups"])
    assert '<section class="card teacher-groups">' in closed.text
    assert closed.text.count('class="btn secondary sm"') >= 4  # expand/collapse and both exports
    assert 'class="btn ghost sm"' not in closed.text
    assert '<details class="teacher-group" open>' not in closed.text
    assert f"stage={world['s2'].id}" in closed.text
    assert "open=all" in closed.text
    assert "/admin/export.csv?stage=" in closed.text

    opened = admin.get(f"/admin?stage={world['s2'].id}&open=all")
    assert opened.text.count('<details class="teacher-group" open>') == len(opened.context["groups"])
    assert "Tout replier" in opened.text


def test_admin_entries_anonymous_only_filter(admin, world, db):
    """Anonymity = the teacher's profile setting (assumption 41): the badge is on all of Jordan's entries;
    the badge links to the "anonymous only" filter."""
    r = admin.get("/admin")
    assert 'href="/admin?anonymous=1"' in r.text
    r = admin.get("/admin?anonymous=1")
    assert r.context["total"] == 1 and {g["author"].email for g in r.context["groups"]} == {JORDAN}
    assert r.context["export_query"] == "anonymous=1" and "Entrées anonymes seulement" in r.text
    assert 'name="anonymous" value="1"' in r.text and 'href="/admin">Afficher synthèse' in r.text
    r = admin.get(f"/admin?anonymous=1&stage={world['s1'].id}")
    assert r.context["total"] == 0
    assert f'href="/admin?stage={world["s1"].id}">' in r.text
    # profile switched off → no badge anywhere, filter empty
    from app.roles import set_prefs
    set_prefs(db, JORDAN, None, False)
    db.commit()
    assert "anonyme · affiché" not in admin.get("/admin").text
    assert admin.get("/admin?anonymous=1").context["total"] == 0
    # anonymous without a default subject: plain label
    set_prefs(db, JORDAN, None, True)
    db.commit()
    assert "anonyme · affiché « Enseignant(e) »" in admin.get("/admin").text
    rows = list(csv.reader(io.StringIO(admin.get("/admin/export.csv?anonymous=1").content.decode("utf-8-sig"))))
    assert len(rows) == 2 and rows[1][1] == JORDAN


def test_export_stage_filter_and_anonymous_column(admin, world):
    rows = list(csv.reader(io.StringIO(admin.get(f"/admin/export.csv?stage={world['s2'].id}").content
                                       .decode("utf-8-sig"))))
    header, body = rows[0], rows[1:]
    assert len(body) == 2
    by_mail = {r[1]: dict(zip(header, r)) for r in body}
    assert by_mail[JORDAN]["teacher_name"] == "Jordan Kim" and by_mail[JORDAN]["anonymous"] in ("yes", "1", "true")
    assert admin.get(f"/admin/export.xlsx?stage={world['s2'].id}").status_code == 200


# --------------------------------------------------------------------------- Enseignants (30, 71)

def test_teachers_role_column(admin, world):
    r = admin.get("/admin/teachers")
    rows = {t["email"]: t for t in r.context["teachers"]}
    assert rows[MORGAN]["role"] == "reader" and rows[MORGAN]["acc_short"] == "1 projet"
    assert rows[MORGAN]["acc_long"] == "Accès : Suivi 2e trimestre"
    assert rows[JAMIE]["acc_short"] == "0 projet" and rows[JAMIE]["acc_long"] == "Aucun projet"
    assert rows[KID]["role"] == "student" and rows[KID]["acc_short"] == "1 projet"
    assert rows[SAM]["role"] == "teacher" and rows[SAM]["acc_short"] is None
    for text in ("Rôle", "Lecteur", "Élève", "Enseignant", "Personne", "Dernière<br>connexion",
                 "Inviter", "Une ligne par personne", "Lien valable 7 jours", "<summary>?</summary>",
                 "Cliquez sur un rôle pour le changer.", 'name="role"'):
        assert text in r.text, text


def test_invite_with_role(admin, world, db, app):
    # SMTP is not configured in tests: the account is created and reported in "mail_failed"; the role applies
    r = post(admin, "/admin/teachers/invite", {"list": "nouvelle@school.demo.edu; Nouvelle Lectrice", "lang": "fr",
                                               "role": "reader"})
    assert r.status_code == 200
    assert r.context["form"]["role"] == "reader"
    db.expire_all()
    assert db.get(Role, "nouvelle@school.demo.edu").role == "reader"
    r = post(admin, "/admin/teachers/invite", {"list": "eleve@school.demo.edu", "lang": "fr", "role": "student"})
    db.expire_all()
    assert db.get(Role, "eleve@school.demo.edu").role == "student"
    # "admin" is accepted for the owner only (sheet 33, tests/test_admin6_admins.py); a junk role never
    r = post(admin, "/admin/teachers/invite", {"list": "x@school.demo.edu", "lang": "fr", "role": "boss"})
    assert r.status_code == 422 and r.context["errors"] == {"role": "error.invalid"}
    assert db.get(Role, "x@school.demo.edu") is None


def test_change_role_warns_then_applies(admin, world, db):
    sam = account_by_email(db, SAM)
    r = admin.get(f"/admin/teachers/{sam.id}/role")
    assert r.status_code == 200 and r.context["role"] == "teacher" and r.context["impact"] is None
    assert "Changer le rôle" in r.text and 'method="get"' in r.text
    # step 2 (GET ?role=reader): warning with the stages she leaves, entries kept, confirm form
    r = admin.get(f"/admin/teachers/{sam.id}/role?role=reader")
    assert r.context["new_role"] == "reader"
    assert r.context["impact"]["stages"] == ["Suivi 2e trimestre · 1. Observation initiale",
                                             "Suivi 2e trimestre · 2. Suivi hebdomadaire", "Suivi 2e trimestre · 3. Bilan",
                                             "Suivi 3e trimestre · 1. A", "Suivi 3e trimestre · 2. B"]
    for text in ("Passer de « Enseignant » à « Lecteur »", "ne sera plus répondante de ces questionnaires",
                 "Ses entrées déjà enregistrées sont conservées.", "Confirmer le changement", 'name="confirm" value="1"'):
        assert text in r.text, text
    # POST without confirm never changes anything: the warning is shown again
    r = post(admin, f"/admin/teachers/{sam.id}/role", {"role": "reader"})
    assert r.status_code == 422 and r.context["impact"]["stages"]
    db.expire_all()
    assert db.get(Role, SAM) is None
    r = post(admin, f"/admin/teachers/{sam.id}/role", {"role": "boss", "confirm": "1"})
    assert r.status_code == 422 and r.context["error"] == "error.invalid"
    r = post(admin, f"/admin/teachers/{sam.id}/role", {"role": "reader", "confirm": "1"})
    assert r.status_code == 303 and r.headers["location"] == "/admin/teachers"
    db.expire_all()
    assert db.get(Role, SAM).role == "reader"
    assert db.scalar(select(StageRespondent).where(StageRespondent.email == SAM)) is None   # places removed
    from app.db import Entry, User
    uid = db.scalar(select(User).where(User.email == SAM)).id
    assert db.scalar(select(Entry).where(Entry.user_id == uid)) is not None                  # entries kept


def test_change_role_teacher_student_and_reader_grants(admin, world, db):
    jordan, kid, morgan = (account_by_email(db, e) for e in (JORDAN, KID, MORGAN))
    r = admin.get(f"/admin/teachers/{jordan.id}/role?role=student")
    assert r.context["impact"]["stages"][0].startswith("Suivi 2e trimestre")       # teacher ↔ student: places lost
    r = admin.get(f"/admin/teachers/{kid.id}/role?role=teacher")
    assert r.context["impact"]["stages"] == ["Auto-évaluation · Mon auto-évaluation"]
    assert "Passer de « Élève » à « Enseignant »" in r.text
    r = admin.get(f"/admin/teachers/{morgan.id}/role?role=teacher")
    assert r.context["impact"] == {"stages": [], "campaigns": ["Suivi 2e trimestre"]}
    assert "perdra l&#39;accès en lecture à ces projets" in r.text
    jur = account_by_email(db, JAMIE)
    r = admin.get(f"/admin/teachers/{jur.id}/role?role=student")
    assert r.context["impact"] == {"stages": [], "campaigns": []} and "Aucun questionnaire ni aucun accès" in r.text
    assert post(admin, f"/admin/teachers/{morgan.id}/role", {"role": "teacher", "confirm": "1"}).status_code == 303
    db.expire_all()
    assert db.scalar(select(CampaignReader).where(CampaignReader.email == MORGAN)) is None      # grants removed
    # same role / unknown query role: just the first step
    assert post(admin, f"/admin/teachers/{kid.id}/role", {"role": "student"}).status_code == 303
    assert admin.get(f"/admin/teachers/{kid.id}/role?role=boss").context["impact"] is None
    for lang, title in (("lt", "Pakeisti „Mokinys“ į „Mokytojas“"), ("en", "Change from “Student” to “Teacher”")):
        admin.cookies.set("lang", lang)
        assert title in admin.get(f"/admin/teachers/{kid.id}/role?role=teacher").text
    admin.cookies.set("lang", "fr")
    adm = account_by_email(db, ADMIN)
    assert admin.get(f"/admin/teachers/{adm.id}/role").status_code == 403
    assert post(admin, f"/admin/teachers/{adm.id}/role", {"role": "reader", "confirm": "1"}).status_code == 403
    assert admin.get("/admin/teachers/9999/role").status_code == 404
    page = admin.get("/admin/teachers").text
    assert f'href="/admin/teachers/{morgan.id}/role"' in page and f'/admin/teachers/{adm.id}/role' not in page


# --------------------------------------------------------------------------- Paramètres lists (62)

def list_post(db, kind, **over):
    items = lists.items(db, kind)
    data = {"item_id": [str(i.id) for i in items], "fr": [i.labels["fr"] for i in items],
            "lt": [i.labels.get("lt", "") for i in items], "en": [i.labels.get("en", "") for i in items],
            "new_fr": "", "new_lt": "", "new_en": ""}
    data.update(over)
    return data


def test_settings_lists_render(admin, world):
    r = admin.get("/admin/settings")
    assert r.status_code == 200
    for text in ("Matières", "Moments de la journée", "Enregistrer la liste", "Nouvelle matière", "Nouveau moment",
                 "Ajouté à la fin de la liste à l&#39;enregistrement", "Mathématiques", "Récréation",
                 "Connexion", "Libellé de l&#39;en-tête", "Notifications par e-mail"):
        assert text in r.text, text
    subj = r.context["lists"]["subject"]["rows"]
    assert subj[0]["labels"]["fr"] == "Mathématiques" and subj[0]["uses"] == 0
    assert 'formaction="/admin/settings/lists/subject/' in r.text


def test_settings_list_save_rename_and_add(admin, world, db):
    data = list_post(db, "moment", new_fr="Sortie", new_lt="Išvyka")
    data["fr"][0] = "Matinée"
    r = post(admin, "/admin/settings/lists/moment", data)
    assert r.status_code == 303 and r.headers["location"] == "/admin/settings#moment-h"
    items = lists.items(db, "moment")
    db.expire_all()
    items = lists.items(db, "moment")
    assert items[0].labels["fr"] == "Matinée" and items[-1].labels == {"fr": "Sortie", "lt": "Išvyka", "en": ""}
    data = list_post(db, "moment", new_lt="only lt")
    data["fr"][1] = ""
    r = post(admin, "/admin/settings/lists/moment", data)
    assert r.status_code == 422
    errs = r.context["lists"]["moment"]["errors"]
    assert errs[str(items[1].id)] == {"fr": "error.required"} and errs["new"] == {"fr": "error.required"}
    assert r.context["lists"]["moment"]["new"]["lt"] == "only lt"           # typed values kept
    assert 'aria-invalid="true"' in r.text
    assert admin.get("/admin/settings").status_code == 200
    assert post(admin, "/admin/settings/lists/bogus", data).status_code == 404


def test_settings_list_move_and_visibility_keep_typed_renames(admin, world, db):
    items = lists.items(db, "subject")
    first, second = items[0], items[1]
    data = list_post(db, "subject", direction="down")
    data["fr"][0] = "Maths"
    r = post(admin, f"/admin/settings/lists/subject/{first.id}/move", data)
    assert r.status_code == 303
    db.expire_all()
    items = lists.items(db, "subject")
    assert [i.id for i in items[:2]] == [second.id, first.id] and items[1].labels["fr"] == "Maths"
    assert post(admin, f"/admin/settings/lists/subject/{first.id}/visibility").status_code == 303
    db.expire_all()
    assert db.get(ListItem, first.id).hidden is True
    page = admin.get("/admin/settings").text
    assert "Masqué" in page
    assert post(admin, f"/admin/settings/lists/subject/{first.id}/move", {"direction": "x"}).status_code == 400
    moment = lists.items(db, "moment")[0]
    assert post(admin, f"/admin/settings/lists/subject/{moment.id}/move", {"direction": "up"}).status_code == 404


def test_settings_existing_forms_still_work(admin, world, db):
    r = post(admin, "/admin/settings/label", {"student_label": ""})
    assert r.status_code == 422 and "Matières" in r.text
    assert post(admin, "/admin/settings/label", {"student_label": "Alex Martin"}).status_code == 303
    r = post(admin, "/admin/settings/recipients", {"email": "bad", "lang": "fr"})
    assert r.status_code == 422 and r.context["errors"] == {"email": "error.invalid"}
    assert post(admin, "/admin/settings/recipients", {"email": "p@x.lt", "lang": "lt"}).status_code == 303
    r = post(admin, "/admin/settings/test-mail", {"recipient_id": "999"})
    assert r.status_code == 422
    from app.db import NotifyRecipient
    rid = db.scalar(select(NotifyRecipient)).id
    r = post(admin, "/admin/settings/test-mail", {"recipient_id": str(rid)})
    assert r.status_code == 200 and r.context["test_result"]["ok"] is False   # SMTP not configured in tests


# --------------------------------------------------------------------------- languages

@pytest.mark.parametrize("lang", ["lt", "en"])
def test_admin_pages_render_in_lt_en(admin, world, lang):
    admin.cookies.set("lang", lang)
    c, s2 = world["c"], world["s2"]
    for path in ("/admin/campaigns", f"/admin/campaigns/{c.id}", f"/admin/campaigns/{c.id}/fill",
                 f"/admin/campaigns/{c.id}/charts", f"/admin/stages/{s2.id}", f"/admin/stages/{s2.id}/questions/new",
                 "/admin/teachers", "/admin/settings", "/admin", "/admin/campaigns/new"):
        r = admin.get(path)
        assert r.status_code == 200, path
        assert "c5a." not in r.text, path        # no raw key leaks
    assert "Projektai" in admin.get("/admin/campaigns").text if lang == "lt" else True


def test_invite_uses_role_specific_mail(admin, world, app, monkeypatch):
    seen = []
    real = app.state.auth.import_invites

    def spy(db, text, lang, **kw):
        seen.append(kw)
        return real(db, text, lang, **kw)
    monkeypatch.setattr(app.state.auth, "import_invites", spy)
    post(admin, "/admin/teachers/invite", {"list": "r2@school.demo.edu", "lang": "fr", "role": "reader"})
    post(admin, "/admin/teachers/invite", {"list": "s2@school.demo.edu", "lang": "fr", "role": "student"})
    post(admin, "/admin/teachers/invite", {"list": "t2@school.demo.edu", "lang": "fr", "role": "teacher"})
    assert seen[0]["mail_template"] == "auth/mail/invite_reader"
    assert seen[1]["mail_template"] == "auth/mail/invite_student"
    assert seen[2] == {}
