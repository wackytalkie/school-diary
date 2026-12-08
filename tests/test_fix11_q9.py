"""Round 10 fixes (q9): owner's production reports on the questionnaire editor.

1. "Move to…" on a question row opens as a popover over the row: the title never gets squeezed (1280 / 390).
2. Questions are always ordered by their code (natural order: A.1.2 before A.1.10), uncoded ones after them in
   the order they were added — editor, respondent form, preview, Reuse / Link trees, exports. Saving a question
   never moves it; Move up / Move down are gone.
3. "Link similar question": a question that is already linked elsewhere gets a yellow "already linked to …"
   warning with "Unlink and link to this question" — confirming moves only that question into this group (its
   old neighbours stay linked to each other). Incompatible questions stay forbidden (red box, same shape).

Every test here fails on the code before these fixes (/home/claude/fix11/old)."""
from __future__ import annotations

import csv
import io
import mimetypes
import os
import re
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from app import fill as F, hierarchy as H, links, qstore, tree10
from app.db import Question, QuestionCategory, QuestionGroup, Stage, StageRespondent
from tests.conftest import ADMIN, add_entry, csrf
from tests.test_r10_q9 import _get, _q, _qform_base, _stage, world  # noqa: F401 (world is a fixture)
from tests.test_round9_quest import _owner

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"
Q9_CSS = (STATIC / "q9.css").read_text(encoding="utf-8")


# ---------------------------------------------------------------- 2. one question order everywhere

def _coded_stage(db, world):
    """A questionnaire whose question positions disagree with the codes (as after edits / reuse)."""
    from app.db import Campaign
    project = db.get(Campaign, world["autumn"])
    stage = _stage(db, project, "Coded check-in", position=5)
    db.add(StageRespondent(stage_id=stage.id, email="t.r10@school.demo.edu"))
    rows = {}
    for key, label, position in (("free", "Free note", 0), ("ten", "B.1.10 · Tenth item", 1),
                                 ("two", "B.1.2 · Second item", 2), ("one", "B.1.1 · First item", 3),
                                 ("later", "Later note", 4)):
        rows[key] = _q(db, stage, f"cs_{key}", label, position=position)
    db.commit()
    return stage, rows


EXPECTED = ["B.1.1 · First item", "B.1.2 · Second item", "B.1.10 · Tenth item", "Free note", "Later note"]


def _in_text_order(text: str, labels: list[str]) -> list[str]:
    found = [(text.index(label), label) for label in labels if label in text]
    assert len(found) == len(labels), [label for label in labels if label not in text]
    return [label for _pos, label in sorted(found)]


def test_ordered_questions_use_natural_code_order_then_uncoded_by_addition(app, db, world):
    stage, _rows = _coded_stage(db, world)
    assert [q.labels["en"] for q in H.ordered_questions(db, stage.id)] == EXPECTED
    everything = [q.labels["en"] for q in qstore.ordered(db) if q.stage_id == stage.id]
    assert everything == EXPECTED                                   # export / entry views (all questionnaires)
    form = [q["label"]["en"] for q in F.form_questions(db, stage.id) if q.get("type") != "r8_category"]
    assert form == EXPECTED                                         # respondent form


def test_code_order_in_editor_preview_trees_and_export(app, db, new_client, login, world):
    stage, rows = _coded_stage(db, world)
    client = _owner(new_client, login)
    assert _in_text_order(client.get(f"/admin/stages/{stage.id}").text, EXPECTED) == EXPECTED
    assert _in_text_order(client.get(f"/admin/stages/{stage.id}/preview/frame").text, EXPECTED) == EXPECTED
    reuse = tree10.build(db, ADMIN, "en", mode=tree10.REUSE, current_stage=db.get(Stage, world["eot"]))
    in_tree = [node.obj.labels["en"] for node in reuse.walk() if node.is_question and node.obj.stage_id == stage.id]
    assert in_tree == EXPECTED                                      # Reuse questions tree
    plain = [label.split(" · ")[-1] for label in EXPECTED]          # trees and exports show the code apart
    dialog = client.get(f"/admin/questions/{world['focus']}/edit?link=1").text
    dialog = dialog[dialog.index('class="pk-dialog"'):]
    assert _in_text_order(dialog, plain) == plain                   # Link similar question tree
    entry = add_entry(db, "t.r10@school.demo.edu", datetime(2026, 11, 30, 9),
                      {f"cs_{key}": 2 for key in ("later", "free", "ten", "two", "one")})
    entry.stage_id = stage.id
    db.commit()
    table = list(csv.DictReader(io.StringIO(client.get("/admin/export.csv").content.decode("utf-8-sig"))))
    exported = [row["question"] for row in table if row["question"] in EXPECTED]
    assert exported == EXPECTED                                     # CSV export (one row per answer)


def test_saving_an_unchanged_question_keeps_its_place_in_its_group(app, db, new_client, login, world):
    """Reported: after editing, a question jumped to the end of its group (the edit re-filed it)."""
    teacher = db.get(Stage, world["teacher"])
    group = db.get(QuestionGroup, world["lessons"])
    for key, position in (("second", 2), ("third", 3)):
        _q(db, teacher, key, f"Uncoded {key}", category=db.get(QuestionCategory, world["learning_a"]),
           group=group, position=position)
    db.commit()
    client = _owner(new_client, login)
    assert client.post(f"/admin/questions/{world['focus']}", data=_qform_base(client, world)).status_code == 303
    db.expire_all()
    order = [q.key for q in H.ordered_questions(db, world["teacher"])]
    assert order == ["focus", "second", "third"]


def test_question_rows_have_no_move_up_down_and_the_route_is_gone(app, db, new_client, login, world):
    client = _owner(new_client, login)
    page = client.get(f"/admin/stages/{world['teacher']}").text
    assert "Move up" not in page and "Move down" not in page and 'name="direction"' not in page
    response = client.post(f"/admin/questions/{world['focus']}/move",
                           data={"csrf_token": csrf(client), "direction": "up"})
    assert response.status_code in (404, 405)
    assert not hasattr(H, "move_question_order") and not hasattr(qstore, "move")


# ---------------------------------------------------------------- 3. links: move one question into a group

def _eot_question(db, world, key="eot_q", label="Follows the lesson at the end of term"):
    return _q(db, db.get(Stage, world["eot"]), key, label)


def test_move_to_group_moves_only_the_target_and_old_neighbours_stay_linked(db, world):
    focus, follow, homework = (db.get(Question, world[k]) for k in ("focus", "follow", "homework"))
    extra = _eot_question(db, world)
    old = links.link(db, follow, [homework, extra])
    key = links.move_to_group(db, focus, [follow])
    db.commit()
    assert key and focus.link_key == follow.link_key == key and key != old
    assert homework.link_key == extra.link_key == old                 # neighbours stay linked to each other
    # moving out of a group of two dissolves what is left
    links.move_to_group(db, focus, [homework])
    db.commit()
    assert homework.link_key == key and extra.link_key is None
    assert {q.id for q in links.members(db, focus)} == {focus.id, follow.id, homework.id}


@pytest.mark.parametrize("target, code", [("anx", links.OTHER_SCALE), ("daychg", links.OTHER_TYPE),
                                          ("keeps", links.OTHER_PROJECT)])
def test_move_to_group_refuses_incompatible_or_foreign_questions_and_changes_nothing(db, world, target, code):
    focus, homework, other = db.get(Question, world["focus"]), db.get(Question, world["homework"]), \
        db.get(Question, world[target])
    links.link(db, focus, [homework])
    before = (focus.link_key, homework.link_key, other.link_key)
    with pytest.raises(links.LinkError) as exc:
        links.move_to_group(db, focus, [other])
    assert exc.value.code == code
    assert (focus.link_key, homework.link_key, other.link_key) == before


def test_move_to_group_refuses_a_second_question_of_a_questionnaire_in_the_group(db, world):
    focus, follow, helpq = (db.get(Question, world[k]) for k in ("focus", "follow", "helpq"))
    links.move_to_group(db, focus, [follow])
    with pytest.raises(links.LinkError) as exc:
        links.move_to_group(db, focus, [helpq])
    assert exc.value.code == links.SAME_QUESTIONNAIRE and helpq.link_key is None


def _row(page: str, qid: int) -> str:
    start = page.index(f'data-q="{qid}"')
    end = page.find('class="pk-row', start)
    return page[start:end if end > 0 else None]


def test_dialog_warns_in_yellow_for_an_already_linked_question(app, db, new_client, login, world):
    homework, follow = db.get(Question, world["homework"]), db.get(Question, world["follow"])
    extra = _eot_question(db, world)
    links.link(db, follow, [homework, extra])
    db.commit()
    client = _owner(new_client, login)
    page = client.get(f"/admin/questions/{world['focus']}/edit?link=1&link_pick={world['follow']}").text
    row = _row(page, world["follow"])
    head = page.split(f'data-q="{world["follow"]}"')[1][:80]
    assert "data-relink" in head and "data-problem" not in head
    assert 'class="pk-relink"' in row and "Unlink and link to this question" in row
    assert "“I could follow the lesson” is already linked to “Finished homework on time” (Weekly parent " \
           "check-in), “Follows the lesson at the end of term” (End-of-term review)." in row
    assert f'name="link_confirm" value="{world["follow"]}"' in row
    assert f'name="link_relink" value="{world["follow"]}" form="q9-qform" disabled' in row
    assert "which will be linked too" not in page and "linked to 2 other questions" in row
    # not confirmed yet: Link is disabled and the footer says why (warning tone, not the red error)
    assert re.search(r'value="link_apply" formnovalidate data-pk-apply disabled', page)
    assert 'class="pk-footer-error is-warn"' in page and "1 is already linked to other questions" in page


def test_dialog_already_linked_with_a_question_of_a_taken_questionnaire_is_a_warning_now(
        app, db, new_client, login, world):
    """Before: red "… is already linked with a question of <questionnaire>" — the whole group would join."""
    focus, homework, follow = (db.get(Question, world[k]) for k in ("focus", "homework", "follow"))
    homework2 = _q(db, db.get(Stage, world["parent"]), "homework2", "Brought the school bag", roles=("parent",))
    links.link(db, focus, [homework])
    links.link(db, follow, [homework2])                    # homework2 shares the parent questionnaire
    db.commit()
    client = _owner(new_client, login)
    page = client.get(f"/admin/questions/{world['focus']}/edit?link=1&link_pick={world['follow']}").text
    row = _row(page, world["follow"])
    assert "data-problem" not in page.split(f'data-q="{world["follow"]}"')[1][:80]
    assert "is already linked to “Brought the school bag” (Weekly parent check-in)." in row
    assert "two questions of one questionnaire" not in page


def test_dialog_keeps_red_errors_for_incompatible_and_same_questionnaire(app, db, new_client, login, world):
    links.link(db, db.get(Question, world["focus"]), [db.get(Question, world["follow"])])
    db.commit()
    client = _owner(new_client, login)
    page = client.get(f"/admin/questions/{world['focus']}/edit?link=1&link_pick={world['helpq']}"
                      f"&link_pick={world['anx']}").text
    for qid, text in ((world["helpq"], "Can’t link two questions from the same questionnaire"),
                      (world["anx"], "uses scale 0–3")):
        row = _row(page, qid)
        assert "data-problem" in page.split(f'data-q="{qid}"')[1][:40]
        assert text in row and "pk-relink" not in row and "link_confirm" not in row


def test_red_error_box_has_the_warning_shape_and_rows_are_not_painted():
    css = re.sub(r"/\*.*?\*/", "", Q9_CSS, flags=re.S)
    box = re.search(r"\.pk-error,\.pk-relink\{([^}]*)\}", css).group(1)
    for decl in ("padding:9px 12px", "border-radius:10px", "font-size:13px", "border:1px solid var(--rouge-line)",
                 "background:var(--rouge-soft)", "color:var(--rouge-ink)"):
        assert decl in box, decl
    warn = re.search(r"(?m)^\.pk-relink\{([^}]*)\}", css).group(1)
    assert "var(--warn-line)" in warn and "var(--warn-soft)" in warn
    assert ".pk-row[data-problem]:has(input:checked){background" not in css
    assert ".pk-row.has-error{background" not in css


def _base(client, world):
    return {k: v for k, v in _qform_base(client, world).items() if k != "action"}


def test_apply_needs_the_confirmation_and_save_moves_only_that_question(app, db, new_client, login, world):
    homework, follow = db.get(Question, world["homework"]), db.get(Question, world["follow"])
    extra = _eot_question(db, world)
    old = links.link(db, follow, [homework, extra])
    db.commit()
    extra_id = extra.id
    client = _owner(new_client, login)
    refused = client.post(f"/admin/questions/{world['focus']}", data={
        **_base(client, world), "action": "link_apply", "link_pick": [str(world["follow"])]})
    assert refused.status_code == 422 and "Choose “Unlink and link to this question” or untick it." in refused.text
    assert f'name="indicator_id" value="{world["follow"]}"' not in refused.text
    # no JS: the button re-renders the dialog with the question confirmed
    confirmed = client.post(f"/admin/questions/{world['focus']}", data={
        **_base(client, world), "link_pick": [str(world["follow"])], "link_confirm": str(world["follow"])})
    assert confirmed.status_code == 200 and 'class="pk-relink is-confirmed"' in confirmed.text
    assert f'name="link_relink" value="{world["follow"]}" form="q9-qform">' in confirmed.text
    applied = client.post(f"/admin/questions/{world['focus']}", data={
        **_base(client, world), "action": "link_apply", "link_pick": [str(world["follow"])],
        "link_relink": [str(world["follow"])]})
    assert applied.status_code == 200
    assert f'name="indicator_id" value="{world["follow"]}"' in applied.text
    assert f'name="relink" value="{world["follow"]}"' in applied.text
    linked = applied.text[applied.text.index('class="q9-options pk-linked"'):]
    linked = linked[:linked.index("</section>")]
    assert "I could follow the lesson" in linked                     # only the picked question is pending …
    assert "Finished homework on time" not in linked and "end of term" not in linked   # … not its neighbours
    saved = client.post(f"/admin/questions/{world['focus']}", data={
        **_base(client, world), "action": "save", "indicator_id": str(world["follow"]),
        "relink": str(world["follow"])})
    assert saved.status_code == 303
    focus, follow, homework, extra = (_get(db, Question, qid) for qid in (
        world["focus"], world["follow"], world["homework"], extra_id))
    assert focus.link_key and focus.link_key == follow.link_key != old
    assert homework.link_key == extra.link_key == old


def test_forged_save_of_an_unconfirmed_linked_question_is_refused(app, db, new_client, login, world):
    homework, follow = db.get(Question, world["homework"]), db.get(Question, world["follow"])
    old = links.link(db, follow, [homework])
    db.commit()
    client = _owner(new_client, login)
    response = client.post(f"/admin/questions/{world['focus']}", data={
        **_base(client, world), "action": "save", "indicator_id": str(world["follow"])})
    assert response.status_code == 422
    assert _get(db, Question, world["focus"]).link_key is None
    assert db.get(Question, world["follow"]).link_key == db.get(Question, world["homework"]).link_key == old


def test_forged_save_of_incompatible_or_same_questionnaire_targets_is_refused(app, db, new_client, login, world):
    links.link(db, db.get(Question, world["focus"]), [db.get(Question, world["follow"])])
    sibling = _q(db, db.get(Stage, world["teacher"]), "sibling", "Another teacher question")
    db.commit()
    client = _owner(new_client, login)
    for target in (world["anx"], world["helpq"], sibling.id):
        response = client.post(f"/admin/questions/{world['focus']}", data={
            **_base(client, world), "action": "save", "indicator_id": str(target), "relink": str(target)})
        assert response.status_code == 422, target
        assert _get(db, Question, target).link_key is None


# ---------------------------------------------------------------- browser checks (1280 / 390)

def _browser(client, width):
    from tests.conftest import forbid_in_fast_lane
    forbid_in_fast_lane("A browser test")
    sync_api = pytest.importorskip("playwright.sync_api")

    def route(rt, req):
        url = req.url.split("app.local", 1)[1]
        if url.startswith("/static/"):
            path = STATIC / url[8:].split("?")[0]
            if path.is_file():
                rt.fulfill(status=200, body=path.read_bytes(),
                           content_type=mimetypes.guess_type(str(path))[0] or "text/plain")
                return
            rt.fulfill(status=404, body="")
            return
        response = client.get(url, follow_redirects=True)
        rt.fulfill(status=response.status_code, body=response.content,
                   content_type=response.headers.get("content-type", "text/html"))

    pw = sync_api.sync_playwright().start()
    try:
        browser = pw.chromium.launch()
    except Exception as exc:  # pragma: no cover - browser not installed
        pw.stop()
        if os.environ.get("DIARY_REQUIRE_BROWSER") == "1":
            pytest.fail(f"chromium unavailable in the browser CI job: {exc}")
        pytest.skip(f"chromium unavailable: {exc}")
    context = browser.new_context(viewport={"width": width, "height": 900}, device_scale_factor=1)
    context.route("**/*", route)
    return pw, browser, context.new_page()


ROW_GEOMETRY = """(qid) => {
  const row = document.querySelector(`a[href="/admin/questions/${qid}/edit"]`).closest('article');
  const title = row.querySelector('strong').getBoundingClientRect();
  const panel = row.querySelector('.q9-move-panel');
  const p = panel ? panel.getBoundingClientRect() : null;
  return {title: [title.width, title.height], row: row.getBoundingClientRect().height,
          panel: p && p.width ? [p.left, p.right, p.top - row.getBoundingClientRect().bottom] : null,
          vw: document.documentElement.clientWidth};
}"""


@pytest.mark.parametrize("width", [1280, 390])
def test_move_to_popover_never_squeezes_the_question_title(app, db, new_client, login, world, width):
    client = _owner(new_client, login)
    pw, browser, page = _browser(client, width)
    try:
        page.goto(f"http://app.local/admin/stages/{world['teacher']}?tree=expanded")
        page.wait_for_timeout(150)
        before = page.evaluate(ROW_GEOMETRY, world["focus"])
        page.locator(f'article:has(a[href="/admin/questions/{world["focus"]}/edit"]) summary').first.click()
        page.wait_for_timeout(150)
        after = page.evaluate(ROW_GEOMETRY, world["focus"])
        assert after["title"] == before["title"] and after["row"] == before["row"]   # nothing reflows
        left, right, gap = after["panel"]
        assert 0 <= left and right <= after["vw"] and -10 <= gap <= 10                 # under the row, on screen
        assert page.locator(".q9-move-panel select[name=placement]").first.is_visible()
        assert page.get_by_text("Move up").count() == 0
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


@pytest.mark.parametrize("width", [1280, 390])
def test_link_dialog_confirm_button_enables_link_and_red_box_matches(app, db, new_client, login, world, width):
    homework, follow = db.get(Question, world["homework"]), db.get(Question, world["follow"])
    links.link(db, follow, [homework])
    db.commit()
    client = _owner(new_client, login)
    pw, browser, page = _browser(client, width)
    try:
        page.goto(f"http://app.local/admin/questions/{world['focus']}/edit?link=1"
                  f"&link_pick={world['follow']}&link_pick={world['anx']}")
        page.wait_for_timeout(200)
        warn = page.locator(f'.pk-row[data-q="{world["follow"]}"] .pk-relink')
        err = page.locator(f'.pk-row[data-q="{world["anx"]}"] .pk-error[data-err=problem]')
        assert warn.is_visible() and err.is_visible()
        shape = """(el) => { const s = getComputedStyle(el), r = el.getBoundingClientRect();
            return [s.paddingTop, s.paddingLeft, s.borderTopLeftRadius, s.fontSize, Math.round(r.left),
                    Math.round(r.right)]; }"""
        assert warn.evaluate(shape) == err.evaluate(shape)                             # same box, same place
        background = "(el) => getComputedStyle(el).backgroundColor"
        plain_row = page.locator(f'.pk-row[data-q="{world["daychg"]}"]').evaluate(background)
        assert page.locator(f'.pk-row[data-q="{world["anx"]}"]').evaluate(background) == plain_row  # no pink row
        page.locator(f'.pk-row[data-q="{world["anx"]}"] input[name=link_pick]').uncheck()
        apply = page.locator("[data-pk-apply]")
        assert apply.is_disabled()                                                     # needs the confirmation
        page.locator(f'.pk-row[data-q="{world["follow"]}"] [data-relink]').click()
        assert not apply.is_disabled() and "leave its current links" in warn.inner_text()
        assert page.locator(f'input[name=link_relink][value="{world["follow"]}"]').is_enabled()
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


@pytest.mark.parametrize("width", [1280, 390])
def test_clicking_an_already_linked_question_ticks_it_and_shows_the_warning(app, db, new_client, login, world, width):
    """Owner, 2026-12-07: a click on a question that is already linked did nothing — no tick, no feedback
    (the confirm button's click handler was also bound to the whole row)."""
    homework, follow = db.get(Question, world["homework"]), db.get(Question, world["follow"])
    links.link(db, follow, [homework])
    db.commit()
    client = _owner(new_client, login)
    pw, browser, page = _browser(client, width)
    try:
        page.goto(f"http://app.local/admin/questions/{world['focus']}/edit?link=1")
        page.wait_for_timeout(200)
        page.locator("[data-pk-search]").fill(follow.labels["en"].split("·")[-1].strip()[:20])
        page.wait_for_timeout(300)
        row = page.locator(f'.pk-row[data-q="{world["follow"]}"]')
        box = row.locator("input[name=link_pick]")
        assert not box.is_checked()
        box.click()
        assert box.is_checked()
        assert row.locator(".pk-relink").is_visible()                       # yellow warning with its button
        assert page.locator("[data-pk-apply]").is_disabled()               # until "Unlink and link" is pressed
        row.locator("button[data-relink]").click()
        assert not page.locator("[data-pk-apply]").is_disabled()
    finally:
        try:
            browser.close()
        finally:
            pw.stop()
