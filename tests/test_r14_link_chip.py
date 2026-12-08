"""Round 14 (item 7): the status chip of an invitation link is as wide as its label, not as its grid column."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.db import InvitationLink, utcnow
from tests.conftest import ADMIN
from tests.helpers5 import campaign
from tests.test_fix10_trends import _browser

# Chip box, its label's text box and the chip's own padding + border, for every link row.
CHIPS_JS = """() => [...document.querySelectorAll('.a9-link-row')].map(row => {
  const chip = row.querySelector(':scope > .badge'), style = getComputedStyle(chip), range = document.createRange();
  range.selectNodeContents(chip);
  const box = chip.getBoundingClientRect(), text = range.getBoundingClientRect(), px = key => parseFloat(style[key]);
  const cells = [...row.children].map(el => el.getBoundingClientRect());
  return {label: chip.textContent, left: box.left, width: box.width, text: text.width,
    frame: px('paddingLeft') + px('paddingRight') + px('borderLeftWidth') + px('borderRightWidth'),
    before: text.left - box.left, after: box.right - text.right,
    overlaps: cells.filter((a, i) => cells.some((b, j) => i < j && a.left < b.right - .5 && b.left < a.right - .5 &&
                                                          a.top < b.bottom - .5 && b.top < a.bottom - .5)).length,
    outside: cells.filter(c => c.width < 1 || c.right > row.getBoundingClientRect().right + .5).length}; })"""


@pytest.fixture
def links(db):
    project, _stages = campaign(db, "Projet liens", date(2026, 12, 1), [{"questions": [{"key": "r14c"}]}])
    now = utcnow()
    for index, (days, revoked) in enumerate(((12, False), (-1, False), (7, True))):
        db.add(InvitationLink(project_id=project.id, role="teacher", token=f"r14-chip-{index}", created_by=ADMIN,
                              created_at=now - timedelta(days=3, minutes=index), valid_until=now + timedelta(days=days),
                              revoked_at=now if revoked else None, revoked_by=ADMIN if revoked else None))
    db.commit()
    return project


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.parametrize("lang, labels", [("en", ["Active", "Expired", "Revoked"]),
                                          ("fr", ["Actif", "Expiré", "Révoqué"]),
                                          ("lt", ["Aktyvi", "Nebegalioja", "Atšaukta"])])
def test_chip_is_as_wide_as_its_label(admin, links, width, lang, labels):
    admin.cookies.set("lang", lang)
    pw, browser, page = _browser(admin, width)
    try:
        page.goto(f"http://app.local/admin/projects/{links.id}/members")
        chips = page.evaluate(CHIPS_JS)
    finally:
        try:
            browser.close()
        finally:
            pw.stop()
    assert [chip["label"] for chip in chips] == labels
    assert len({round(chip["left"]) for chip in chips}) == 1                      # one line down the column
    for chip in chips:
        assert chip["text"] > 10 and abs(chip["width"] - chip["text"] - chip["frame"]) <= 1, chip
        assert abs(chip["before"] - chip["after"]) <= 1, chip                     # the label is centred
        assert (chip["overlaps"], chip["outside"]) == (0, 0), chip
