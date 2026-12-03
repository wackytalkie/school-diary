"""Popup menus (<details>) close on an outside click and only one is open at a time (CSS only)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "app"
POPUPS = ("project-switcher", "dyn-dd", "dyn-view-menu", "dyn-save", "hint-details", "r7-hint")


def test_every_popup_details_is_in_the_exclusive_group():
    found = set()
    for path in (ROOT / "templates").rglob("*.html"):
        for cls, attrs in re.findall(r'<details class="([\w-]+)"([^>]*)>', path.read_text()):
            if cls in POPUPS:
                found.add(cls)
                assert 'name="popup"' in attrs, f"{path.name}: {cls} must have name=popup"
    assert found == set(POPUPS)


def test_outside_click_layer_rule_exists():
    css = (ROOT / "static" / "style.css").read_text()
    assert re.search(r'details\[name="popup"\]\[open\] > summary::before \{[^}]*position: fixed; inset: 0;', css)
    assert 'details[name="popup"][open] > :not(summary)' in css
