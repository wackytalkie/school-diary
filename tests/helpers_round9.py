from __future__ import annotations

import re


ALLOWED_SCRIPT_SOURCES = {
    "/static/js/app9.js",
    "/static/js/save13.js",            # Round 13: save toast / scroll keeping
    "/static/js/admin9.js",
    "/static/js/fill9.js",
    "/static/js/q9.js",
    "/static/js/trends9.js",
    "/auth/static/altcha.js",
}


def only_round9_scripts(html: str) -> bool:
    """True when every script is an empty external Round-9/ALTCHA script."""
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script\s*>", html, flags=re.I | re.S)
    if len(scripts) != len(re.findall(r"<script\b", html, flags=re.I)):
        return False
    for attributes, body in scripts:
        source = re.search(r"\bsrc\s*=\s*(['\"])(.*?)\1", attributes, flags=re.I)
        if source is None or source.group(2) not in ALLOWED_SCRIPT_SOURCES or body.strip():
            return False
    return True
