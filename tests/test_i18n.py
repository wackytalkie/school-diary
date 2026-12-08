"""i18n completeness, language switch, public privacy page."""
import json
import re

import pytest

from app.config import APP_DIR
from app.i18n import LANG_CODES, Translations

I18N = APP_DIR / "i18n"
TEMPLATES = APP_DIR / "templates"

# Dynamic keys built in templates as t('prefix.' ~ x): every value the backend can produce.
DYNAMIC = {
    "denied.": ["forbidden"],
    "teachers.result_": ["domain", "invalid_email", "privileged"],
    "error.": ["required", "invalid", "too_long", "out_of_range"],
    "weekday.": [str(i) for i in range(7)],
    # round 5, admin pages (agent B)
    "c5a.lang_": ["fr", "lt", "en"],
    "c5a.role_": ["teacher", "reader", "student", "parent"],
    # round 6, admin pages (agent B)
    "c6a.fc_": ["vac", "ferie", "absent"],
    "c6a.tag_": ["vac"],
    "c6a.ph_": ["lt", "fr"],
    "c6a.ph_title_": ["lt", "fr"],
    "c6a.ph_rule_": ["lt", "fr"],
    "c6a.role_pl_": ["teacher", "parent", "student"],
    "abs.cat.": ["maladie", "famille", "autre"],
    "c5a.rem_": ["once", "daily", "weekly"],
    "per.": ["once", "daily", "weekly", "free", "custom"],
    "qtype.": ["scale", "yesno", "choice", "checks", "text", "date", "time", "moment", "subject"],
    "c5a.problem_": ["not_draft", "no_stages", "past_start", "no_end", "end_before_start", "no_respondents",
                     "no_questions", "no_final_thanks"],
    "r7b.projects.action_": ["manage", "read", "open"],
    "r9t.lens.": [item + suffix for item in ("overview", "roles", "time", "heatmap", "dose")
                   for suffix in ("", ".hint")],
    "r9t.card.": [item + suffix for item in ("overview", "roles", "time", "heatmap", "dose")
                   for suffix in ("", ".body")],
    "r9t.reason.": ["overview", "roles", "time", "heatmap", "dose"],
    "r8d.role.": ["teacher", "parent", "student"],
    "r9t.signal.": ["improving", "steady", "watch"],
    "r9s.launch.problem.": ["no_questions", "no_respondents", "no_expected", "project_ended", "silent_places"],
    "r16.no_questions.": ["teacher", "parent", "student"],
    "r9t.signal.body.": ["improving", "steady", "watch"],
    "r9t.field.": ["questionnaires", "categories", "groups", "questions", "subjects",
                    "roles", "authors", "moments", "weekdays", "schedule_times",
                    "time_of_day"],
    "r11.links.": ["active", "expired", "revoked"],
    "r11.join.": ["expired_title", "revoked_title", "expired_body", "revoked_body"],
}
BACKEND_KEYS = ["answer.yes", "answer.no", "teachers.result_none", "teachers.result_one", "teachers.result_few",
                "teachers.result_many"] + [p + s for p, ss in DYNAMIC.items() if p != "weekday." for s in ss]


def catalog(code):
    with open(I18N / f"{code}.json", encoding="utf-8") as fh:
        out = json.load(fh)
    overlay = {}
    for path in sorted(I18N.glob(f"r7*_{code}.json")):
        values = json.loads(path.read_text(encoding="utf-8"))
        assert not (set(overlay) & set(values)), path.name
        overlay.update(values)
    for path in sorted(I18N.glob(f"r9*_{code}.json")):
        values = json.loads(path.read_text(encoding="utf-8"))
        assert not (set(overlay) & set(values)), path.name
        overlay.update(values)
    return {**out, **overlay}


def test_all_languages_have_identical_keys():
    keys = {code: set(catalog(code)) for code in LANG_CODES}
    assert keys["fr"], "fr.json is empty"
    for code in ("lt", "en"):
        assert keys[code] == keys["fr"], (code, keys[code] ^ keys["fr"])


def test_round7_overlays_are_merged_into_base_catalogs(app):
    assert not list(I18N.glob("r7*_[a-z][a-z].json"))
    keys = {code: set(catalog(code)) for code in LANG_CODES}
    assert keys["fr"] == keys["lt"] == keys["en"]
    assert keys["fr"] <= set(app.state.translations.catalogs["fr"])


def test_duplicate_round7_overlay_key_is_startup_error(tmp_path):
    for code in LANG_CODES:
        (tmp_path / f"{code}.json").write_text("{}", encoding="utf-8")
        (tmp_path / f"r7_a_{code}.json").write_text('{"same": "a"}', encoding="utf-8")
        (tmp_path / f"r7_b_{code}.json").write_text('{"same": "b"}', encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate i18n overlay key"):
        Translations(tmp_path)


def test_no_empty_translations():
    for code in LANG_CODES:
        empty = [k for k, v in catalog(code).items() if not isinstance(v, str) or not v.strip()]
        assert not empty, (code, empty)


def test_non_dynamics_catalogs_do_not_reuse_foreign_prose():
    """Catch copied locale blocks while allowing format-only strings whose words come entirely from data."""
    catalogs = {code: catalog(code) for code in LANG_CODES}
    format_only = {"m5.abs_dates", "m5.kicker", "mail.subject", "tl.cell", "tl.stage",
                   "r9r.date.full", "r9r.date.short"}
    leaks = []
    for key, fr_value in catalogs["fr"].items():
        if key.startswith(("r7d.", "dyn.")) or key in format_only or len(fr_value) <= 20:
            continue
        for code in ("en", "lt"):
            if catalogs[code][key] == fr_value:
                leaks.append((code, key, fr_value))
    assert not leaks, leaks

    # Short screenshot-visible leaks need an explicit guard because their values are below the prose threshold.
    known_french = {
        "Liste", "Langue de l'e-mail", "Actif", "Mot de passe", "Personne", "Retour",
        "Enregistrer les accès", "hors domaines autorisés", "Destinataires des notifications",
    }
    for code in ("en", "lt"):
        values = {value for key, value in catalogs[code].items() if not key.startswith(("r7d.", "dyn."))}
        assert not known_french & values, (code, known_french & values)


def test_help_popovers_and_checkbox_spacing_are_global_css_rules():
    admin_css = (APP_DIR / "static" / "r5-admin.css").read_text(encoding="utf-8")
    base_css = (APP_DIR / "static" / "style.css").read_text(encoding="utf-8")
    assert ".hint-details > p { position: absolute" in admin_css
    assert "font-size: .875rem" in admin_css      # the r7-hint popover went with the old charts panel
    assert ".hint-line { display: flex; align-items: center" in admin_css
    assert 'label:has(> input[type="checkbox"]:not(.switch)) { column-gap: 8px; }' in base_css
    assert ".members-access { display: block; margin-bottom: 24px; }" in admin_css
    assert ".rights-options { min-height: 40px; display: flex; flex-direction: column" in admin_css
    for template in ("admin_teachers.html",):          # the only live page using the hint-line header
        markup = (APP_DIR / "templates" / template).read_text(encoding="utf-8")
        assert '<div class="section-sub hint-line">' in markup or '<div class="page-sub hint-line">' in markup
        assert '<p class="section-sub">' not in markup and '<p class="page-sub">' not in markup


def test_backend_keys_exist():
    fr = catalog("fr")
    missing = [k for k in BACKEND_KEYS if k not in fr]
    assert not missing, missing


def test_template_keys_exist_in_fr():
    """Every literal t('...') key in the diary templates (incl. the auth/ overrides and mail templates) exists in
    the merged FR catalog: diary keys, or package keys for the package's own "auth." texts."""
    from baltcore_auth import Auth
    files = sorted(p for p in TEMPLATES.rglob("*") if p.suffix in (".html", ".txt"))
    if not files:
        pytest.skip("app/templates is empty")
    fr = catalog("fr")
    merged = {**Auth.i18n_catalogs()["fr"], **fr}
    pattern = re.compile(r"""\bt\(\s*(['"])([^'"]+)\1""")
    missing = []
    for f in files:
        name = str(f.relative_to(TEMPLATES))
        for _, key in pattern.findall(f.read_text(encoding="utf-8")):
            if key.endswith(".") or key in DYNAMIC:
                expansions = DYNAMIC.get(key)
                if expansions is None:
                    missing.append(f"{name}: unknown dynamic prefix {key}")
                    continue
                missing += [f"{name}: {key}{s}" for s in expansions if f"{key}{s}" not in fr]
            elif key not in (merged if key.startswith("auth.") else fr):
                missing.append(f"{name}: {key}")
    assert not missing, missing


def test_package_catalogs_merged_site_keys_win(app):
    tr = app.state.translations
    from baltcore_auth import Auth
    pkg = Auth.i18n_catalogs()
    for code in LANG_CODES:
        own = catalog(code)
        # package-only key falls back to the package text
        assert tr.translate(code, "auth.login.submit") == pkg[code]["auth.login.submit"]
        # diary override wins
        assert tr.translate(code, "auth.login.intro") == own["auth.login.intro"] != pkg[code]["auth.login.intro"]
        assert set(pkg[code]) <= set(tr.catalogs[code])


def test_translate_fallbacks(tmp_path):
    (tmp_path / "fr.json").write_text('{"a": "A-fr", "b": "Bonjour {name}"}', encoding="utf-8")
    (tmp_path / "lt.json").write_text('{"a": "A-lt"}', encoding="utf-8")
    tr = Translations(tmp_path)
    assert tr.translate("lt", "a") == "A-lt"
    assert tr.translate("en", "a") == "A-fr"          # missing file -> fr
    assert tr.translate("lt", "b", name="X") == "Bonjour X"
    assert tr.translate("en", "zzz") == "zzz"          # missing key -> key
    assert tr.translate("fr", "b", wrong=1) == "Bonjour {name}"


def test_configured_default_language_and_overrides(tmp_path):
    (tmp_path / "fr.json").write_text('{"a": "A-fr"}', encoding="utf-8")
    (tmp_path / "en.json").write_text('{"a": "A-en"}', encoding="utf-8")
    tr = Translations(tmp_path, default_lang="en", overrides={"en": {"brand": "Example Diary"}})
    assert tr.translate("unknown", "a") == "A-en"
    assert tr.translate("en", "brand") == "Example Diary"


@pytest.mark.parametrize("code", ["fr", "lt", "en"])
def test_privacy_renders_without_login_in_all_languages(client, code, templates_dir):
    client.cookies.set("lang", code)
    r = client.get("/privacy")
    assert r.status_code == 200
    assert r.context["lang"] == code and r.context["user"] is None
    assert f'lang="{code}"' in r.text
    if templates_dir == str(TEMPLATES):
        cat = catalog(code)
        assert cat["privacy.title"] in r.text or cat["privacy.title"].replace("'", "&#39;") in r.text
    assert "contact@example.org" in r.text
    assert "owner@example.org" not in r.text
    assert "owner@example.org" not in json.dumps(catalog(code), ensure_ascii=False)


def test_privacy_available_to_blocked_session(teacher, admin, db):
    from tests.conftest import TEACHER_A, account_by_email, csrf
    uid = account_by_email(db, TEACHER_A).id
    admin.post(f"/admin/teachers/{uid}/block", data={"csrf_token": csrf(admin)})
    assert teacher.get("/privacy").status_code == 200


def test_lang_switch_sets_cookie_and_redirects_back(client):
    r = client.get("/lang/lt", headers={"referer": "http://testserver/privacy?x=1"})
    assert r.status_code == 303 and r.headers["location"] == "/privacy?x=1"
    assert client.cookies.get("lang") == "lt"
    assert "samesite=lax" in r.headers["set-cookie"].lower()
    assert client.get("/").context["lang"] == "lt"


def test_lang_switch_foreign_referer_goes_home(client):
    r = client.get("/lang/en", headers={"referer": "https://evil.example/phish"})
    assert r.status_code == 303 and r.headers["location"] == "/"
    r = client.get("/lang/en")
    assert r.headers["location"] == "/"


def test_lang_switch_unknown_code_ignored(client):
    r = client.get("/lang/de")
    assert r.status_code == 303 and "set-cookie" not in r.headers
    client.cookies.set("lang", "xx")
    assert client.get("/").context["lang"] == "fr"


def test_default_language_is_fr(client):
    r = client.get("/")
    assert r.context["lang"] == "fr"
    assert r.context["languages"] == [("fr", "Français"), ("lt", "Lietuvių"), ("en", "English")]
