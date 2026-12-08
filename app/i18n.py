"""UI translations: app/i18n/{fr,lt,en}.json, cookie-selected language."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

LANGUAGES: list[tuple[str, str]] = [("fr", "Français"), ("lt", "Lietuvių"), ("en", "English")]
LANG_CODES = tuple(code for code, _ in LANGUAGES)
DEFAULT_LANG = "fr"
COOKIE_NAME = "lang"


class Translations:
    """Site catalogs from ``directory``; optional ``fallback`` catalogs (e.g. the baltcore-auth package's)
    are merged underneath: site keys win, package keys fill the gaps."""

    def __init__(self, directory: str | Path, fallback: dict[str, dict[str, str]] | None = None,
                 *, default_lang: str = DEFAULT_LANG,
                 overrides: dict[str, dict[str, str]] | None = None):
        self.directory = Path(directory)
        self.fallback = fallback or {}
        self.default_lang = default_lang if default_lang in LANG_CODES else DEFAULT_LANG
        self.overrides = overrides or {}
        self.catalogs: dict[str, dict[str, str]] = {}
        self.reload()

    def reload(self) -> None:
        self.catalogs = {}
        for code in LANG_CODES:
            path = self.directory / f"{code}.json"
            own: dict[str, str] = {}
            if path.is_file():
                with open(path, encoding="utf-8") as fh:
                    own = json.load(fh)
            overlay: dict[str, str] = {}
            sources: dict[str, str] = {}
            # Parallel round catalogs stay as overlays until their merge. A
            # key may override the base catalog, but two overlay files may not
            # define the same key: ownership prefixes keep workers disjoint.
            extras = sorted(self.directory.glob(f"r7*_{code}.json"))
            extras += sorted(self.directory.glob(f"r9*_{code}.json"))
            for extra in extras:
                with open(extra, encoding="utf-8") as fh:
                    values = json.load(fh)
                duplicate = set(overlay) & set(values)
                if duplicate:
                    key = sorted(duplicate)[0]
                    raise ValueError(f"duplicate i18n overlay key {key!r}: {sources[key]} and {extra.name}")
                overlay.update(values)
                sources.update({key: extra.name for key in values})
            self.catalogs[code] = {**self.fallback.get(code, {}), **own, **overlay,
                                   **self.overrides.get(code, {})}

    def translate(self, lang: str, key: str, **fmt) -> str:
        text = self.catalogs.get(lang, {}).get(key)
        if text is None:
            text = self.catalogs.get(self.default_lang, {}).get(key)
        if text is None:
            text = key
        if fmt:
            try:
                return text.format(**fmt)
            except (KeyError, IndexError, ValueError):
                return text
        return text

    def translator(self, lang: str) -> Callable[..., str]:
        def t(key: str, **fmt) -> str:
            return self.translate(lang, key, **fmt)
        return t


def normalize_lang(code: str | None, default: str = DEFAULT_LANG) -> str:
    code = (code or "").strip().lower()
    fallback = default if default in LANG_CODES else DEFAULT_LANG
    return code if code in LANG_CODES else fallback


def request_lang(request) -> str:
    settings = getattr(getattr(request, "app", None), "state", None)
    settings = getattr(settings, "settings", None)
    return normalize_lang(request.cookies.get(COOKIE_NAME),
                          getattr(settings, "default_language", DEFAULT_LANG))
