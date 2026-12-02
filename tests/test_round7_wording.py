"""Round-7 terminology is a visible-wording contract, not an identifier rename."""
from __future__ import annotations

import html
import json
import re
from pathlib import Path


ROOT = Path(__file__).parents[1]
I18N = ROOT / "app" / "i18n"
TEMPLATES = ROOT / "app" / "templates"
OLD_VISIBLE = {
    "fr": re.compile(r"\b(?:campagnes?|étapes?)\b|toutes les entrées", re.I),
    "lt": re.compile(r"\bkampanij\w*|\betap\w*|visi įrašai", re.I),
    "en": re.compile(r"\b(?:campaigns?|stages?)\b|all entries", re.I),
}


def _catalog(lang: str) -> dict[str, str]:
    return json.loads((I18N / f"{lang}.json").read_text(encoding="utf-8"))


def _literal_text(source: str) -> str:
    source = re.sub(r"\{#.*?#\}", " ", source, flags=re.S)
    source = re.sub(r"\{[{%].*?[}%]\}", " ", source, flags=re.S)
    source = re.sub(r"<[^>]+>", " ", source, flags=re.S)
    return html.unescape(source)


def test_round7_catalogs_have_key_parity_and_no_term_overlays():
    catalogs = {lang: _catalog(lang) for lang in OLD_VISIBLE}
    assert set(catalogs["fr"]) == set(catalogs["lt"]) == set(catalogs["en"])
    assert not list(I18N.glob("r7*_[a-z][a-z].json"))


def test_round7_i18n_values_contain_no_old_visible_terms():
    failures = []
    for lang, pattern in OLD_VISIBLE.items():
        for key, value in _catalog(lang).items():
            visible = re.sub(r"\{[^}]+\}", " ", value)
            if pattern.search(visible):
                failures.append(f"{lang}:{key}={value!r}")
    assert not failures, "\n".join(failures)


def test_round7_template_literal_text_contains_no_old_visible_terms():
    # Templates legitimately keep route names, CSS classes and i18n keys such
    # as campaign/stage.  Only text nodes are part of the wording contract.
    pattern = re.compile("|".join(f"(?:{item.pattern})" for item in OLD_VISIBLE.values()), re.I)
    failures = []
    for path in TEMPLATES.rglob("*.html"):
        match = pattern.search(_literal_text(path.read_text(encoding="utf-8")))
        if match:
            failures.append(f"{path.relative_to(ROOT)}: {match.group(0)!r}")
    assert not failures, "\n".join(failures)
