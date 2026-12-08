"""Round 10 Trends (sheets 20–29): one card per selected question (its linked set), answer-type chips,
diverging Change bars, spread, readable numbers tables, "On one chart", empty states with a fix,
Differences between roles and Compare two periods.  Behaviour tests fail on the Round-9 code."""
from __future__ import annotations

import html as _html
import re
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from app import charts7 as D
from app.db import Campaign, Question, QuestionGroup, Stage
from scripts import seed_demo
from tests.conftest import ADMIN

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "static"
ROLES = [("role", "teacher"), ("role", "parent"), ("role", "student")]
LAST4 = [("period", "4_weeks")]


def _setup(app, db, new_client, login):
    """The demo project at the mockups' clock (Thursday 3 Dec 2026, 17:30 Vilnius)."""
    app.state.clock = lambda: datetime(2026, 12, 3, 15, 30)
    result = seed_demo.create_demo(app)
    client = new_client()
    assert login(client, ADMIN, name="Owner").status_code == 303
    client.cookies.set("lang", "en")
    project = db.get(Campaign, result["project_id"])
    keys = {q.key: q.id for q in db.scalars(select(Question).join(Stage).where(
        Stage.campaign_id == project.id)).all()}
    return client, project, keys


def _get(client, project, params):
    response = client.get(f"/admin/projects/{project.id}/charts", params=[("lens", "time")] + params)
    assert response.status_code == 200
    return response.text


def _text(page: str) -> str:
    return _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page)))


def _status(page: str) -> int:
    return int(re.search(r'class="trends9-status-line"><strong>Showing (\d+) chart', page).group(1))


def _cards(page: str) -> int:
    return page.count('class="card dyn-chart-card')


# ---------------------------------------------------------------- linked sets (F.1 bug)

def test_teacher_wording_with_role_student_shows_the_student_answers(app, db, new_client, login):
    """requests-core: F.1 picked in the Teacher wording + role Student gave "Showing 0 charts"."""
    client, project, keys = _setup(app, db, new_client, login)
    page = _get(client, project, [("question", keys["demo_teacher_change_treatment"]), ("role", "student"),
                                  ("period", "all")])
    assert _status(page) == 1 and _cards(page) == 1
    text = _text(page)
    assert "F.1 · How has school functioning changed since treatment began?" in text
    assert "Student" in text and "No chart for this selection" not in text
    # The linked set comes from the selected Question rows, never from the role-filtered records.
    query = D.parse_query({"questions": [str(keys["demo_teacher_change_treatment"])], "roles": ["student"]},
                          project)
    assert query.question_keys
    records = D.answer_records(db, project, query, app.state.settings.tz, "en", lambda k, **kw: k,
                               viewer_email=ADMIN, viewer_role="admin", viewer_is_admin=True)
    assert records and {r.role for r in records} == {"student"}


def test_a_question_card_is_its_linked_set_never_the_group(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    page = _get(client, project, [("question", keys["demo_teacher_a_1_3"])] + ROLES + LAST4)
    text = _text(page)
    assert _status(page) == 1
    assert "A.1.3 · Returns to the task independently after a distraction" in text
    assert "Attention and concentration by role" not in text            # not folded into its group
    assert "Same question in 3 questionnaires · Teacher, Parent, Student · 9 Nov – today" in text
    assert "Scale 0–4 · higher is better" in text
    assert "Selected: 1 question, asked to Teacher, Parent and Student." in text


def test_numbers_table_rows_are_series_with_answers_and_range(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    page = _get(client, project, [("question", keys["demo_teacher_a_1_3"])] + ROLES + LAST4)
    desktop = page.split('class="table-wrap chart-data-desktop"', 1)[1].split("</table>", 1)[0]
    head = re.findall(r'<th scope="col">([^<]*)', desktop)
    assert head == ["Role", "9–15 Nov", "16–22 Nov", "23–29 Nov", "30 Nov–6 Dec"]
    assert "this week" in desktop
    teacher = re.search(r"Teacher</span></th>(.*?)</tr>", desktop).group(1)
    assert re.findall(r"<strong>([^<]*)</strong>", teacher) == ["2.5", "3", "3.8", "3.3"]
    assert "<small>4 answers</small><small>range 2–3</small>" in teacher
    student = re.search(r"Student</span></th>(.*?)</tr>", desktop).group(1)
    assert "<small>2 answers</small><small>all 3</small>" in student
    text = _text(page)
    # "Answers not in the average": Week | Can't assess | Missing answers (the open day is not due yet).
    assert "Answers not in the average" in text
    na = page.split("r10-na-table", 1)[1].split("</table>", 1)[0]
    assert re.findall(r'<th scope="col">([^<]*)', na) == ["Week", "Can’t assess", "Missing answers"]
    assert "Parent · 1" in na and "Teacher · 2" in na
    # The linked questions say exactly which wording of which questionnaire is combined.
    assert "Linked questions in this chart" in text
    assert "After a distraction, I return to the task on my own" in text
    assert "Complete linked questions" not in text and "3/3" not in text


def test_kpis_weight_roles_equally_and_latest_values_follow_the_direction(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    page = _get(client, project, [("question", keys["demo_teacher_a_1_3"])] + ROLES + LAST4)
    kpis = re.findall(r"<li class=\"[^\"]*\"><span>([^<]*)</span><strong>([^<]*)</strong>", page)
    assert ("Average · now", "3.2") in kpis and ("Change vs previous week", "→ 0") in kpis
    assert ("Answers", "55") in kpis
    strip = page.split('class="dyn-r8-trends"', 1)[1].split("</ul>", 1)[0]
    assert 'r10-delta worse' in strip and 'r10-delta better' in strip      # ↓ 0.5 teacher, ↑ 0.5 parent


# ---------------------------------------------------------------- answer types

def test_answer_type_chips_count_the_selection_and_apply_as_links(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    page = _get(client, project, [("question", keys["demo_teacher_a_1_3"]),
                                  ("question", keys["demo_parent_actual_dose"])] + ROLES + LAST4)
    bar = page.split('class="r10-types"', 1)[1].split("</div>", 1)[0]
    chips = [_text(x).strip() for x in re.findall(r"<a class=\"btn sm [^\"]+\"[^>]*>(.*?)</a>", bar)]
    assert chips == ["All", "Scale 0–4 (1)", "Number (1)"]
    assert "type=number" in bar and "type=scale_0_4" in bar
    narrowed = _get(client, project, [("question", keys["demo_teacher_a_1_3"]),
                                      ("question", keys["demo_parent_actual_dose"]),
                                      ("type", "number")] + ROLES + LAST4)
    assert _status(narrowed) == 1 and "Dose actually taken" in _text(narrowed)


def test_type_filter_without_selection_gives_one_card_per_change_question(app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    page = _get(client, project, ROLES + [("period", "all"), ("type", "change")])
    titles = re.findall(r'<h2>([^<]*)</h2>', page.split("data-chart-results", 1)[1])
    assert [t.split(" · ")[0] for t in titles] == ["E.2.1", "F.1"]
    assert "How has school functioning changed since treatment began?" in _text(page)   # Teacher wording


def test_empty_type_names_the_reason_and_offers_the_fix(app, db, new_client, login):
    client, project, _keys = _setup(app, db, new_client, login)
    group = next(g for g in db.scalars(select(QuestionGroup)).all() if g.code == "A.1")
    page = _get(client, project, [("grp", group.id), ("type", "change")] + ROLES + LAST4)
    text = _text(page)
    assert _status(page) == 0
    assert "No chart for this selection" in text
    assert "A.1 · Attention and concentration has no Change −2 to +2 questions." in text
    assert "All 5 of its questions use Scale 0–4." in text
    fix = re.search(r'href="([^"]*)"[^>]*>Show Scale 0–4<', page).group(1)
    assert "type=scale_0_4" in _html.unescape(fix)
    assert "Show all answer types" in text
    assert "Change −2 to +2 <small>(0)</small>" in page


def test_empty_role_says_who_answers_and_includes_that_role(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    page = _get(client, project, [("question", keys["demo_parent_actual_dose"]), ("role", "student")] + LAST4)
    text = _text(page)
    assert "Dose actually taken is answered only by Parent (Daily parent questionnaire)." in text
    assert "Your selection shows only Student." in text
    assert re.search(r"Parent answered it \d+ times in the last 4 weeks\.", text)
    fix = _html.unescape(re.search(r'href="([^"]*)"[^>]*>Include Parent<', page).group(1))
    assert "roles=student" in fix and "roles=parent" in fix
    assert ">Choose other questions<" in page


# ---------------------------------------------------------------- Change −2 to +2

def test_change_card_is_diverging_bars_around_an_emphasised_zero(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    page = _get(client, project, [("question", keys["demo_teacher_change_treatment"])] + ROLES
                + [("period", "all")])
    wide = page.split('class="dyn-plot-wide"', 1)[1].split("</svg>", 1)[0]
    assert "r10-change" in wide and 'class="dyn-zero r10-zero"' in wide
    assert "r10-better-zone" in wide and "r10-worse-zone" in wide
    assert ">0 No change<" in wide and "r10-zero-tick" in wide and "+2 Much better" in wide
    zero = float(re.search(r'class="dyn-zero r10-zero" x1="[^"]+" y1="([^"]+)"', wide).group(1))
    downs = re.findall(r'class="dyn-bar r10-bar r10-down c\d+[^"]*" x="[^"]+" y="([^"]+)"', wide)
    assert downs and all(abs(float(y) - zero) < 0.01 for y in downs)  # negative bars hang from 0
    assert "Change −2 to +2 · above 0 = better" in _text(page)
    assert 'value="bars" selected' in page                              # Change defaults to bars
    # Small screens: more than 8 weeks are drawn by month, the table keeps every week.
    narrow = page.split('class="dyn-plot-narrow"', 1)[1].split("</svg>", 1)[0]
    assert ">Sep<" in narrow and ">14–20 Sep<" not in narrow
    assert "On a small screen the bars are grouped by month" in page


# ---------------------------------------------------------------- spread

def test_spread_whiskers_band_and_hide_remembered_for_the_session(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    base = [("question", keys["demo_teacher_a_1_3"])] + LAST4
    several = _get(client, project, base + ROLES)
    wide = several.split('class="dyn-plot-wide"', 1)[1].split("</svg>", 1)[0]
    assert wide.count('class="r10-whisker') >= 9 and "r10-band" not in wide
    single = _get(client, project, base + [("role", "parent")])
    assert "r10-band" in single.split('class="dyn-plot-wide"', 1)[1].split("</svg>", 1)[0]
    hidden = _get(client, project, base + ROLES + [("spread", "0")])
    assert "r10-whisker" not in hidden and "r10-band" not in hidden
    again = _get(client, project, base + ROLES)                         # remembered for the session
    assert "r10-whisker" not in again
    assert 'name="spread" value="1" aria-pressed="false"' in again


# ---------------------------------------------------------------- several items

def test_several_questions_are_separate_cards_with_a_show_as_switch(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    page = _get(client, project, [("question", keys["demo_teacher_a_1_3"]), ("question", keys["demo_teacher_b_2_1"]),
                                  ("question", keys["demo_teacher_b_2_2"])] + ROLES + LAST4)
    assert _status(page) == 3 and page.count("dyn-chart-compact") == 3
    assert "Selected: 3 questions · Scale 0–4 · Teacher, Parent, Student." in _text(page)
    seg = page.split('class="r10-seg"', 1)[1].split("</div>", 1)[0]
    assert "Separate cards" in seg and "On one chart" in seg and "show_as=one" in seg


def test_on_one_chart_draws_one_line_per_question_averaging_roles_equally(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    page = _get(client, project, [("question", keys["demo_teacher_a_1_3"]), ("question", keys["demo_teacher_b_2_1"]),
                                  ("question", keys["demo_teacher_b_2_2"])] + ROLES + LAST4 + [("show_as", "one")])
    text = _text(page)
    assert _status(page) == 1 and "the selected questions share one chart." in text
    assert "3 questions on one chart · average of Teacher, Parent, Student" in text
    table = page.split('class="table-wrap chart-data-desktop"', 1)[1].split("</table>", 1)[0]
    a13 = re.search(r"A\.1\.3</span></th>(.*?)</tr>", table).group(1)
    # Week 9–15 Nov: (2.5 + 2.5 + 2.33) / 3 = 2.4 (each role counts equally; pooled answers would be 2.46).
    assert re.findall(r"<strong>([^<]*)</strong>", a13)[0] == "2.4"
    assert "Questions on this chart" in text
    linked = page.split("Questions on this chart", 1)[1].split("</table>", 1)[0]
    assert linked.count("<tr>") == 10                                    # header + 9 role questions
    # Question lines never reuse a role colour.
    wide = page.split('class="dyn-plot-wide"', 1)[1].split("</svg>", 1)[0]
    colours = set(re.findall(r'class="dyn-line c(\d+)', wide))
    assert colours and not colours & {"1", "2", "3"}


def test_incompatible_on_one_chart_explains_and_offers_the_largest_subset(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    base = [("question", keys["demo_teacher_a_1_3"]), ("question", keys["demo_teacher_b_2_1"]),
            ("question", keys["demo_teacher_change_treatment"]), ("question", keys["demo_parent_actual_dose"]),
            ("role", "parent")] + LAST4
    page = _get(client, project, base + [("show_as", "one")])
    text = _text(page)
    assert "“On one chart” isn’t possible for these 4 questions" in text
    assert "Your selection has three kinds:" in text
    explain = page.split('class="r10-explain"', 1)[1].split("</section>", 1)[0]
    kinds = [_text(x).strip() for x in re.findall(r"<li><strong>(.*?)</strong>", explain)]
    assert kinds == ["Scale 0–4", "Change −2 to +2", "Number (mg)"]
    assert _status(page) == 4 and 'aria-pressed="true">Separate cards' in page
    subset = _html.unescape(re.search(r'href="([^"]*)"[^>]*>Put the 2 scale questions on one chart<',
                                      page).group(1))
    assert "show_as=one" in subset and "one=scale" in subset
    combined = client.get(subset.split("#")[0])
    assert combined.status_code == 200
    assert "2 questions on one chart · Parent" in _text(combined.text) and _status(combined.text) == 3


def test_items_without_a_chart_are_listed_with_reason_beside_the_cards(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    page = _get(client, project, [("question", keys["demo_teacher_a_1_3"]), ("question", keys["demo_parent_actual_dose"]),
                                  ("role", "student")] + LAST4)
    text = _text(page)
    assert _status(page) == 1 and _cards(page) == 1
    # Owner, 2026-12-07: items without a chart are one compact notice per reason (count, the fix once,
    # the items in a collapsed list with what each of them is).
    assert "1 of 2 selected questions is not asked to Student" in text
    assert ">Include Parent<" in page and "Dose actually taken" in text and "Asked to Parent" in text


def test_open_chart_shows_the_full_card_with_kpis_and_numbers(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    params = [("question", keys["demo_teacher_a_1_3"]), ("question", keys["demo_teacher_b_2_1"])] + ROLES + LAST4
    grid = _get(client, project, params)
    assert grid.count("dyn-chart-compact") == 2 and 'class="dyn-kpis"' not in grid
    opened = _html.unescape(re.search(r'href="([^"]*open=dyn-q[^"]*)"', grid).group(1))
    full = client.get(opened).text
    assert "dyn-chart-compact" not in full and 'class="dyn-kpis"' in full
    assert "<details class=\"dyn-data r10-numbers\" open" in full


# ---------------------------------------------------------------- card controls

def test_card_view_and_chart_selects_apply_immediately_with_a_noscript_fallback(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    page = _get(client, project, [("question", keys["demo_teacher_a_1_3"])] + ROLES + LAST4)
    form = page.split('class="r10-selects"', 1)[1].split("</form>", 1)[0]
    assert re.search(r'<select name="type\[\d+\]" data-autosubmit>', form)
    assert re.search(r'<select name="atype\[q:\d+\]" data-autosubmit>', form)
    views = re.findall(r'<option value="([^"]+)"', form)
    assert views[:3] == ["over_time", "gap", "before_after"] and "Differences between roles" in form
    assert "Perception gap" not in page and "Before/after" not in page
    card = page.split('id="chart-q', 1)[1].split("</figure>", 1)[0]
    visible = re.sub(r"<noscript>.*?</noscript>", "", card, flags=re.S)
    assert ">Apply<" not in visible and "<noscript><button" in card
    js = (STATIC / "js" / "trends9.js").read_text()
    assert "data-autosubmit" in js and "requestSubmit" in js


def test_compare_roles_lens_gap_view_is_the_redesigned_card(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    base = f"/admin/projects/{project.id}/charts"
    params = [("lens", "roles"), ("question", keys["demo_teacher_change_treatment"])] + LAST4
    first = client.get(base, params=params)
    assert first.status_code == 200
    name = re.search(r'<select name="(type\[\d+\])"[^>]*data-autosubmit>', first.text).group(1)
    options = re.search(rf'<select name="{re.escape(name)}".*?</select>', first.text, re.S).group(0)
    assert "Differences between roles" in options and "Perception gap" not in options
    response = client.get(base, params=params + [(name, "gap")])
    assert response.status_code == 200
    assert 'data-card-type="gap"' in response.text
    assert "How differently do Teacher, Parent and Student see this?" in _text(response.text)


# ---------------------------------------------------------------- Differences between roles

def test_differences_between_roles_per_week_with_a_plain_summary(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    qid = keys["demo_teacher_a_1_3"]
    page = _get(client, project, [("question", qid), (f"type[{qid}]", "gap")] + ROLES + LAST4)
    text = _text(page)
    assert "How differently do Teacher, Parent and Student see this?" in text
    assert ("Biggest difference: 23–29 Nov — Teacher 3.8, Parent 2.8: 1 point apart. "
            "In the other weeks the roles are within 0.3 of each other.") in text
    wide = page.split('class="dyn-plot-wide"', 1)[1].split("</svg>", 1)[0]
    assert wide.count('class="r10-gapbar big"') == 1 and wide.count('class="r10-gapbar"') == 3
    assert "r10-few" in wide                                             # Student: 2 answers this week
    assert "Teacher highest" in text and "Parent lowest" in text and "2 answers · few" in text


def test_differences_with_one_role_say_there_is_nothing_to_compare(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    qid = keys["demo_parent_actual_dose"]
    page = _get(client, project, [("question", qid), (f"type[{qid}]", "gap")] + ROLES + LAST4)
    text = _text(page)
    assert "Nothing to compare" in text and "Dose actually taken is asked only to Parent" in text
    assert re.search(rf'href="[^"]*type%5B{qid}%5D=over_time[^"]*"[^>]*>Show over time<', page)


# ---------------------------------------------------------------- Compare two periods

def test_compare_two_periods_defaults_to_before_and_after_the_last_holiday(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    qid = keys["demo_teacher_a_1_3"]
    page = _get(client, project, [("question", qid), (f"type[{qid}]", "before_after")] + ROLES + LAST4)
    text = _text(page)
    assert "Did it change between two periods?" in text
    assert "28 Sep–25 Oct 2026" in text and "2–29 Nov 2026" in text
    assert re.search(r'<option value="before:\d+" selected>Before ', page)
    assert re.search(r'<option value="after:\d+" selected>After ', page)
    assert "+0.6 · better" in text and "+0.5 · better" in text and "each role counts equally" in text
    assert "Showing 1 chart · Teacher, Parent, Student · 28 Sep–29 Nov" in text
    # Questionnaires run in parallel (one per role): they are never offered as periods.
    assert 'value="q:' not in page


def test_compare_two_periods_flags_too_few_answers_and_a_short_period(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    qid = keys["demo_teacher_a_1_3"]
    page = _get(client, project, [("question", qid), (f"type[{qid}]", "before_after"), ("a_from", "2026-11-02"),
                                  ("a_to", "2026-11-29"), ("b", "custom"), ("b_from", "2026-11-30"),
                                  ("b_to", "2026-12-03")] + ROLES + LAST4)
    text = _text(page)
    assert "Period B is short (4 days) and has few answers." in text
    assert "Student answered only 2 times; at least 3 answers per period are needed to compare." in text
    assert "Too few answers" in text and "only Teacher and Parent" in text
    assert re.search(r'<option value="after:\d+" selected>After ', page)        # the dates name the preset
    assert 'type="date" name="b_from" value="2026-11-30"' in page
    assert ">Use the last 4 weeks as period B<" in page


# ---------------------------------------------------------------- picker, lens, archived

def test_picker_merges_linked_rows_without_category_node_and_lens_hint(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    page = _get(client, project, [("question", keys["demo_teacher_change_treatment"]), ("type", "change"),
                                  ("picker", "1"), ("period", "all")] + ROLES)
    text = _text(page)
    assert "Questions or groups" in text
    tree = page.split("data-tree-list", 1)[1].split("trends9-tree-respondents", 1)[0]
    assert "Without category" in tree
    assert tree.count("F.1 · ") == 1                                     # one row for the linked set
    assert "Asked to Teacher, Parent, Student · 3 questionnaires, each in its own wording" in _text(tree)
    assert "Showing only Change −2 to +2 questions" in text
    assert re.search(r'data-atype="scale_0_4" hidden', tree)            # other types filtered out


def test_save_analysis_is_hidden_on_an_archived_project(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    params = [("question", keys["demo_teacher_a_1_3"])] + LAST4
    assert 'class="trends9-save"' in _get(client, project, params)
    project.archived_at = datetime(2026, 12, 1, 9, 0)
    db.commit()
    page = _get(client, project, params)
    assert 'class="trends9-save"' not in page and "trends9-new-save" not in page


def test_chart_modules_never_read_indicator_id():
    for name in ("charts.py", "charts7.py", "trends10.py"):
        source = (ROOT / "app" / name).read_text()
        assert not re.search(r"\.indicator_id\b|Question\.indicator_id", source), name


def test_csv_exports_the_new_cards(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    qid = keys["demo_teacher_a_1_3"]
    response = client.get(f"/projects/{project.id}/dynamics.csv", params=[
        ("lens", "time"), ("question", qid), (f"type[{qid}]", "before_after")] + ROLES + LAST4)
    assert response.status_code == 200
    assert "Teacher" in response.text and "+0.6" in response.text


# ---------------------------------------------------------------- browser layout

def _browser(client, width):
    from tests.test_fix10_trends import _browser as shared
    return shared(client, width)


def test_explorer_selection_row_layout_desktop_and_phone(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    query = "&".join(f"question={keys[k]}" for k in ("demo_teacher_a_1_3", "demo_teacher_b_2_1",
                                                      "demo_teacher_b_2_2"))
    url = f"http://app.local/admin/projects/{project.id}/charts?lens=time&{query}&period=4_weeks"
    for width in (1280, 390):
        pw, browser, page = _browser(client, width)
        try:
            page.goto(url)
            page.wait_for_timeout(150)
            box = page.evaluate("""() => { const r = s => document.querySelector(s).getBoundingClientRect();
                const sec = r('.r10-sel-row'), title = r('.r10-sel-text'), seg = r('.r10-seg'), ref = r('.r10-refine');
                return {sec: [sec.left, sec.right, sec.top, sec.bottom], title: [title.left, title.right, title.top, title.bottom],
                        seg: [seg.left, seg.right, seg.top, seg.bottom, seg.height], ref: [ref.left, ref.right, ref.top, ref.bottom, ref.height]}; }""")
            if width == 1280:
                # One row: text on the left; the switch and Refine side by side on the right, 32px, centred.
                assert box["seg"][4] == pytest.approx(32, abs=1) and box["ref"][4] == pytest.approx(32, abs=1)
                assert box["seg"][0] > box["title"][1] and box["ref"][0] > box["seg"][1]
                assert abs((box["seg"][2] + box["seg"][3]) / 2 - (box["ref"][2] + box["ref"][3]) / 2) < 1.5
                assert abs((box["seg"][2] + box["seg"][3]) / 2 - (box["sec"][2] + box["sec"][3]) / 2) < 2
            else:
                # Phone: text, then the full-width 40px switch, then full-width 40px Refine.
                assert box["seg"][4] == pytest.approx(40, abs=1) and box["ref"][4] == pytest.approx(40, abs=1)
                assert box["title"][3] <= box["seg"][2] <= box["ref"][2]
                assert box["seg"][1] - box["seg"][0] == pytest.approx(box["ref"][1] - box["ref"][0], abs=1)
                assert page.evaluate("document.documentElement.scrollWidth") <= 390
        finally:
            try:
                browser.close()
            finally:
                pw.stop()


def test_numbers_tables_are_readable_and_nothing_overflows_on_phones(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    qid = keys["demo_teacher_a_1_3"]
    base = f"http://app.local/admin/projects/{project.id}/charts?lens=time&question={qid}&period=4_weeks"
    pw, browser, page = _browser(client, 1280)
    try:
        page.goto(base)
        page.wait_for_timeout(150)
        na = page.evaluate("""() => { const t = document.querySelector('.r10-na-table');
            const cols = [...t.querySelectorAll('thead th')].map(th => th.getBoundingClientRect().width);
            const nowrap = [...t.querySelectorAll('tbody th')].every(th => getComputedStyle(th).whiteSpace === 'nowrap');
            return [t.getBoundingClientRect().width, cols, nowrap]; }""")
        # 720px table; the week column (≥150px, never wraps) is the narrow one (sheet 20: 174 / 273 / 273).
        assert na[0] == pytest.approx(720, abs=1) and na[2]
        assert 150 <= na[1][0] < na[1][1] and na[1][1] == pytest.approx(na[1][2], abs=1)
    finally:
        try:
            browser.close()
        finally:
            pw.stop()
    for url in (base, base + f"&type%5B{qid}%5D=gap", base + f"&type%5B{qid}%5D=before_after",
                f"http://app.local/admin/projects/{project.id}/charts?lens=time&question="
                f"{keys['demo_teacher_change_treatment']}&period=all"):
        pw, browser, page = _browser(client, 390)
        try:
            page.goto(url)
            page.wait_for_timeout(200)
            assert page.evaluate("document.documentElement.scrollWidth") <= 390, url
            # Mobile numbers are blocks, not the desktop grid; the two card selects sit side by side.
            assert page.evaluate("getComputedStyle(document.querySelector('.r10-numbers .chart-data-desktop')).display") == "none"
            tops = page.evaluate("[...document.querySelectorAll('.r10-selects select')].map(s => Math.round(s.getBoundingClientRect().top))")
            assert len(set(tops)) == 1
        finally:
            try:
                browser.close()
            finally:
                pw.stop()


def test_view_select_and_picker_type_chips_work_in_place_with_javascript(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    qid = keys["demo_teacher_a_1_3"]
    pw, browser, page = _browser(client, 1280)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=time&question={qid}&period=4_weeks")
        page.wait_for_load_state("networkidle")                           # page scripts (incl. lazy ones) ready
        page.evaluate("window.__marker = 1")                              # survives only without a reload
        page.select_option(f"select[name='type[{qid}]']", "gap")
        page.wait_for_selector("figure[data-card-type='gap']", timeout=10_000)
        page.wait_for_function("() => /type(%5B|\\[)\\d+(%5D|\\])=gap/.test(location.href)", timeout=10_000)
        assert page.evaluate("window.__marker") == 1
        assert page.locator("figure[data-card-type='gap']").count() == 1
        assert f"type%5B{qid}%5D=gap" in page.url or f"type[{qid}]=gap" in page.url
        # The answer-type chips inside the question tree filter it at once (no reload) and carry the type
        # to "Use selection".
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=time&question={qid}&period=4_weeks&picker=1")
        page.wait_for_load_state("networkidle")
        page.evaluate("window.__marker = 2")
        page.click("[data-picker-type='change']")
        page.wait_for_function("() => document.querySelector('[data-picker-type-input]').value === 'change'",
                               timeout=10_000)
        assert page.evaluate("window.__marker") == 2
        shown = page.evaluate("""() => [...document.querySelectorAll('[data-tree-list] [data-atype]')]
            .filter(r => getComputedStyle(r).display !== 'none').map(r => r.getAttribute('data-atype'))""")
        assert shown and set(shown) == {"change"}
        assert page.evaluate("document.querySelector('[data-picker-type-input]').value") == "change"
        assert "Showing only Change −2 to +2 questions" in page.inner_text("[data-picker-type-note]")
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


def test_spread_is_on_every_card_including_compare_roles(app, db, new_client, login):
    """DECISIONS: spread on all cards — the Compare-roles group cards get thin whiskers and a Spread switch."""
    client, project, keys = _setup(app, db, new_client, login)
    base = f"/admin/projects/{project.id}/charts"
    group = next(g for g in db.scalars(select(QuestionGroup)).all() if g.code == "A.1")
    page = client.get(base, params=[("lens", "roles"), ("grp", group.id)] + LAST4).text
    assert 'class="r10-whisker' in page
    assert re.search(r'name="spread" value="0"', page)
    hidden = client.get(base, params=[("lens", "roles"), ("grp", group.id), ("spread", "0")] + LAST4).text
    assert 'class="r10-whisker' not in hidden


def test_trends_pages_have_no_inline_style_and_long_tables_scroll(app, db, new_client, login):
    """CSP style-src 'self': no style= attribute on rendered Trends pages; the 12-week table still scrolls."""
    client, project, keys = _setup(app, db, new_client, login)
    qid, f1 = keys["demo_teacher_a_1_3"], keys["demo_teacher_change_treatment"]
    pages = [[("question", qid)] + ROLES + LAST4, [("question", f1)] + ROLES + [("period", "all")],
             [("question", qid), (f"type[{qid}]", "gap")] + ROLES + LAST4,
             [("question", qid), (f"type[{qid}]", "before_after")] + ROLES + LAST4,
             [("question", qid), ("question", keys["demo_teacher_b_2_1"]), ("show_as", "one")] + ROLES + LAST4,
             [("question", keys["demo_parent_actual_dose"]), ("role", "student")] + LAST4]
    for params in pages:
        page = _get(client, project, params)
        assert not re.search(r"\sstyle=", page), params
    pw, browser, page = _browser(client, 1280)
    try:
        page.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=time&question={f1}&period=all")
        page.wait_for_timeout(200)
        box = page.evaluate("""() => { const w = document.querySelector('.r10-numbers .table-wrap.chart-data-desktop');
            return [w.scrollWidth, w.clientWidth, getComputedStyle(w).overflowX]; }""")
        assert box[2] == "auto" and box[0] > box[1] + 100
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


def test_qa_details_refine_size_number_unit_roles_tag_and_pager_count(app, db, new_client, login):
    client, project, keys = _setup(app, db, new_client, login)
    q = [("question", keys[k]) for k in ("demo_teacher_a_1_3", "demo_teacher_b_2_1", "demo_teacher_change_treatment",
                                          "demo_parent_actual_dose")]
    page = _get(client, project, q + [("role", "parent")] + LAST4)
    assert 'class="btn sm trends9-soft-btn r10-refine"' in page
    assert "Parent · Number · mg" in _text(page)
    assert 'data-next-template="Show the next %1"' in page
    css = (STATIC / "dyn.css").read_text()
    assert ".r10-roles-tag{white-space:normal;font-weight:500}" in css.replace(".r10-abtable .r10-roles-tag,", "")
    # Phones: 4 cards → page 1 offers "Show the next 1", not 3.
    pw, browser, bpage = _browser(client, 390)
    try:
        url = "&".join(f"{k}={v}" for k, v in q)
        bpage.goto(f"http://app.local/admin/projects/{project.id}/charts?lens=time&{url}&role=parent&period=4_weeks")
        bpage.wait_for_timeout(200)
        assert "Show the next 1" in bpage.inner_text(".trends9-mobile-pager .trends9-next")
    finally:
        try:
            browser.close()
        finally:
            pw.stop()


# ---------------------------------------------------------------- app clock, never the real date

def test_chart_helpers_follow_the_app_clock_not_the_real_date(app, db, new_client, login, monkeypatch):
    """Slots, completion and the event heatmap use the request's today (the app clock) even when the
    caller passes only the window; the real date (faked far away here) must not leak in."""
    from dataclasses import replace
    from datetime import date as real_date

    client, project, keys = _setup(app, db, new_client, login)
    today = app.state.ctx.today()
    assert today == real_date(2026, 12, 3)
    tz, t = app.state.settings.tz, (lambda key, **kw: key)
    query = D.parse_query({"period": ["this_week"]}, project)
    window = D.resolve_window(project, query, today)
    assert window.today == today
    heat_query = replace(query, view_as="heatmap")
    records = D.answer_records(db, project, heat_query, tz, "en", t,
                               viewer_email=ADMIN, viewer_role="admin", viewer_is_admin=True)

    def snapshot():
        slots = D.slots_for(db, project, window, "en", t)
        return (slots, D.completion_units(db, project, window, tz),
                D._r8_event_heatmap(db, project, heat_query, records, slots, window, "en", t,
                                    viewer_email=ADMIN, viewer_role="admin", viewer_is_admin=True))

    expected = (D.slots_for(db, project, window, "en", t, today),
                D.completion_units(db, project, window, tz, today))
    slots, units, heatmap = snapshot()
    assert (slots, units) == expected
    assert [(slot.start <= today <= slot.end) for slot in slots if slot.today] == [True]
    assert units and heatmap and heatmap.get("rows")

    for fake_today in (real_date(2026, 11, 1), real_date(2031, 5, 5)):
        class FakeDate(real_date):
            @classmethod
            def today(cls, _value=fake_today):
                return _value
        monkeypatch.setattr(D, "date", FakeDate)
        assert snapshot() == (slots, units, heatmap), fake_today
