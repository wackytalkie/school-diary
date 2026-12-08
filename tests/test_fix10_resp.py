"""Fix10 respondent/reader layout pass: collapsed submission lists with paging, breadcrumbs,
results cards scoped to the open project, absence notes, student question cards.

Every test here fails on the code before fix10 (int7-base)."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from app import routes_user9 as R
from app.db import Absence, Campaign, Entry, ProjectMember, Question, Stage, StageRespondent
from tests.conftest import csrf
from tests.helpers5 import account
from tests.test_round9_respondents import LABELS, PARENT, respondent_project  # noqa: F401 (fixture)

ROW = re.compile(r'<details class="card r9-entry-row" id="entry-(\d+)"( open)?>')


def _entries(db, user, stage, n, *, day=date(2026, 12, 1), real_key=False, **extra):
    rows = [Entry(user_id=user.id, stage_id=stage.id,
                  period_key=day.isoformat() if real_key else f"fix10-{day.isoformat()}-{i}", observed_on=day,
                  author_role="parent", answers={"r9_ready": True, "r9_note": f"Note {i}"},
                  created_at=datetime(day.year, day.month, day.day, 8, i % 60),
                  updated_at=datetime(day.year, day.month, day.day, 8, i % 60), **extra)
            for i in range(n)]
    db.add_all(rows)
    db.commit()
    return rows


def test_my_submissions_are_collapsed_cards_paged_by_twenty(respondent_project, db):
    """Old page printed every answer of every submission in 21+ open cards (32 screens)."""
    client, user, project, stage = respondent_project
    _entries(db, user, stage, 25)
    page = client.get(f"/entries?project={project.id}")
    assert page.status_code == 200
    rows = ROW.findall(page.text)
    assert len(rows) == 20
    assert rows[0][1] == " open" and all(not opened for _id, opened in rows[1:])
    assert page.text.count("Read all 2 answers") == 20            # full answers stay one click away
    more = re.search(r'href="/entries\?project=(\d+)&amp;page=2#entry-(\d+)">Load 5 more', page.text)
    assert more and int(more.group(1)) == project.id
    second = client.get(f"/entries?project={project.id}&page=2")
    assert len(ROW.findall(second.text)) == 25 and "Load 5 more" not in second.text
    assert f'id="entry-{more.group(2)}"' in second.text                 # the anchor lands on row 21
    # breadcrumb back to the project
    assert re.search(rf'<nav class="crumbs r9-crumbs"[^>]*><a href="/fill\?project={project.id}">', page.text)


def test_my_submissions_offer_no_dead_delete_or_edit(respondent_project, db):
    """Old rows showed Delete to everyone, also for closed entries (the route then answers 403)."""
    client, user, project, stage = respondent_project
    _entries(db, user, stage, 1, day=date(2026, 12, 1), real_key=True)
    page = client.get(f"/entries?project={project.id}")
    assert page.status_code == 200 and len(ROW.findall(page.text)) == 1
    main = page.text.split("<main", 1)[1].split("</main>")[0]
    assert "/delete" not in main and "/edit" not in main
    assert "Editing is closed" in page.text


def test_reader_rows_open_only_the_first_and_use_plain_titles(respondent_project, db):
    """Old reader cards all carried a 3-answer preview; titles were numbered ("1. Daily check-in")."""
    client, user, project, stage = respondent_project
    _entries(db, user, stage, 3, day=date(2026, 12, 4))
    _entries(db, user, stage, 1, day=date(2026, 12, 3))
    page = client.get(f"/reader/entries?project={project.id}&range=all")
    rows = ROW.findall(page.text)
    assert len(rows) == 4 and rows[0][1] == " open" and not any(o for _i, o in rows[1:])
    assert "<h3>Daily check-in</h3>" in page.text and "1. Daily check-in" not in page.text
    assert page.text.count('class="r9-entry-date">Today · ') == 3
    assert page.text.count('class="r9-entry-date">Yesterday · ') == 1
    assert "Demo Parent · Parent · Parent" not in page.text             # role is not repeated
    assert re.search(rf'<nav class="crumbs r9-crumbs"[^>]*><a href="/reader\?project={project.id}">', page.text)


def test_reader_csv_exports_every_filtered_submission_not_one_page(respondent_project, db):
    client, user, project, stage = respondent_project
    _entries(db, user, stage, 25)
    page = client.get(f"/reader/entries?project={project.id}&range=all")
    assert len(ROW.findall(page.text)) == 20
    exported = client.get(f"/reader/entries.csv?project={project.id}&range=all")
    assert exported.status_code == 200
    assert sum(f"Note {i}" in exported.text for i in range(25)) == 25


def test_today_offers_results_only_for_the_open_project(respondent_project, db):
    """Old Today page listed results cards of every other project on a project's page."""
    client, user, project, stage = respondent_project
    other = Campaign(name={"fr": "Autre suivi", "lt": "Kitas", "en": "Other follow-up"},
                     start_date=date(2026, 12, 1), status="running", final_thanks={},
                     public_holidays="lt", student_id=project.student_id)
    db.add(other)
    db.flush()
    db.add(ProjectMember(project_id=other.id, email=PARENT, role="parent", is_admin=False,
                         read_access=True))
    db.commit()
    scoped = client.get(f"/fill?project={project.id}")
    assert scoped.status_code == 200
    assert [pid for pid, _name in scoped.context["results_projects"]] == [project.id]
    assert "Other follow-up" not in scoped.text.split("<main", 1)[1].split("</main>")[0]
    overview = client.get("/parent")
    assert {pid for pid, _name in overview.context["results_projects"]} == {project.id, other.id}


def test_absence_list_states_a_missing_note_and_has_breadcrumbs(respondent_project, db):
    client, user, project, stage = respondent_project
    db.add(Absence(student_id=project.student_id, start=date(2026, 12, 7), end=date(2026, 12, 7),
                   category="autre", note=None, created_by=PARENT, created_by_role="parent",
                   created_at=datetime(2026, 12, 4, 9)))
    db.commit()
    page = client.get(f"/absences?project={project.id}")
    assert page.status_code == 200
    assert "No note · Recorded by" in page.text
    assert re.search(rf'<nav class="crumbs r9-crumbs"[^>]*><a href="/fill\?project={project.id}">', page.text)
    assert '<a class="btn ghost" href="/absences?project=' in page.text       # Close is a button
    assert '<span class="muted">optional</span>' in page.text


def test_fill_page_has_breadcrumbs(respondent_project, db):
    client, user, project, stage = respondent_project
    page = client.get(f"/fill/{stage.id}")
    assert page.status_code == 200
    crumbs = re.search(r'<nav class="crumbs r9-crumbs"[^>]*>(.*?)</nav>', page.text).group(1)
    assert f'href="/fill?project={project.id}"' in crumbs and "Daily check-in" in crumbs
    assert "<span>Today</span>" in crumbs


def test_section_navigation_counts_questions_and_has_arrows(respondent_project, db):
    client, user, project, stage = respondent_project
    page = client.get(f"/fill/{stage.id}?section=1")
    nav = page.text.split('<aside class="card r9-section-nav">', 1)[1].split("</aside>")[0]
    assert "1 sections · 3 questions" in nav
    assert 'class="r9-nav-arrow"' in nav


def test_student_questions_use_the_student_card(respondent_project, db, new_client, login):
    """Old student form reused the parent card (tiny meta line, h3 title, hint above the title)."""
    _client, _user, project, stage = respondent_project
    email = "student.fix10@example.org"
    account(db, email, name="Emile Student", role="student", lang="en")
    db.add_all([ProjectMember(project_id=project.id, email=email, role="student", is_admin=False),
                StageRespondent(stage_id=stage.id, email=email),
                Question(key="fx_focus", type="scale", required=True, position=5, hidden=False,
                         labels={"fr": "Concentré", "lt": "Susikaupęs", "en": "I can focus"},
                         prompt_hint={"fr": "Choisis.", "lt": "Pasirink.", "en": "Choose the answer that fits today."},
                         roles=["student"], stage_id=stage.id, min=0, max=4)])
    db.commit()
    student = new_client()
    assert login(student, email, name="Emile Student").status_code == 303
    student.get("/lang/en")
    page = student.get(f"/fill/{stage.id}")
    assert page.status_code == 200, page.text[:500]
    card = page.text.split('class="card r9-question r9-student-question"', 1)[1].split("</article>")[0]
    assert "Question 1 · Required" in card and "<h2>I can focus</h2>" in card
    assert card.index("<h2>I can focus</h2>") < card.index("Choose the answer that fits today.")
    assert 'class="r9-q-meta"' not in card


def test_edit_page_names_the_respondent_and_links_back(respondent_project, db):
    client, user, project, stage = respondent_project
    (entry,) = _entries(db, user, stage, 1, day=date(2026, 12, 4))
    entry.created_at, entry.updated_at = datetime(2026, 12, 4, 8, 0), datetime(2026, 12, 4, 9, 30)
    db.commit()
    page = client.get(f"/entries/{entry.id}/edit")
    assert page.status_code == 200
    assert "<h2>Demo Parent · Parent</h2>" in page.text and "last edited" in page.text
    assert f'href="/entries?project={project.id}">My submissions</a>' in page.text


def test_list_icon_is_drawn():
    """The shared icon set has no 'list' glyph: "View submission" rendered an empty svg."""
    from jinja2 import Environment, FileSystemLoader
    env = Environment(loader=FileSystemLoader(str(R.__file__).rsplit("/", 1)[0] + "/templates"),
                      autoescape=True)
    html = env.from_string('{% import "user9/_icons9.html" as ic9 %}{{ ic9.icon("list") }}').render()
    assert "<path" in html


def test_entry_moment_is_relative():
    t = {"r9r.today.word": "Today", "r9r.yesterday": "Yesterday", "r9r.when": "{day} · {time}",
         "weekday.1": "Tuesday", "r9a.fmt.weekday": "{wd} {d} {mon}", "r9a.fmt.wd.4": "Fri",
         "r9a.fmt.mon.11": "Nov"}

    def tr(key, **kw):
        return t[key].format(**kw)

    def view(dt):
        return SimpleNamespace(created_local=dt)

    today = date(2026, 12, 4)                     # Friday
    assert R._entry_when(view(datetime(2026, 12, 4, 8, 42)), today, tr) == "Today · 08:42"
    assert R._entry_when(view(datetime(2026, 12, 3, 19, 18)), today, tr) == "Yesterday · 19:18"
    assert R._entry_when(view(datetime(2026, 12, 1, 19, 25)), today, tr) == "Tuesday · 19:25"
    assert R._entry_when(view(datetime(2026, 11, 20, 7, 5)), today, tr) == "Fri 20 Nov · 07:05"


def test_parent_overview_offers_a_working_next_step(respondent_project, db):
    """resp-07: the mobile overview ends with one primary action. The old page had none (and
    showed the first section under the list because the desktop layout was never hidden)."""
    client, user, project, stage = respondent_project
    from app import hierarchy as HH
    cat = HH.create_category(db, project.id, labels={"fr": "Santé", "lt": "Sveikata", "en": "Health"},
                             code="B")
    grp = HH.create_group(db, cat, labels={"fr": "Sommeil", "lt": "Miegas", "en": "Sleep"}, code="B.1")
    HH.select_group(db, stage, grp)
    db.add(Question(key="fx_sleep", type="yesno", required=True, position=6, hidden=False,
                    labels={"fr": "Dormi ?", "lt": "Miegojo?", "en": "Slept?"}, roles=["parent"],
                    stage_id=stage.id, category_id=cat.id, group_id=grp.id))
    db.commit()
    page = client.get(f"/fill/{stage.id}")
    assert page.status_code == 200
    assert 'class="r9-form-layout parent r9-parent-desktop"' in page.text
    bar = page.text.split('<div class="r9-savebar r9-parent-overview-mobile">', 1)[1].split("</div>")[0]
    assert f'href="/fill/{stage.id}?section=1"' in bar and "Continue questionnaire" in bar
    assert "Answer guide" in page.text and "Choose a section to start" in page.text


def test_teacher_form_uses_the_compact_lesson_status(respondent_project, db, new_client, login):
    """resp-03: lesson questionnaires show "N of M required answered" + a compact section list
    and a "Back to today" button; the old page reused the parent progress card."""
    _client, _user, project, stage = respondent_project
    email = "teacher.fix10@example.org"
    account(db, email, name="Tess Teacher", role="teacher", lang="en")
    db.add_all([ProjectMember(project_id=project.id, email=email, role="teacher", is_admin=False),
                StageRespondent(stage_id=stage.id, email=email),
                Question(key="fx_attention", type="yesno", required=True, position=7, hidden=False,
                         labels={"fr": "Attentif ?", "lt": "Dėmesingas?", "en": "Attentive?"},
                         roles=["teacher"], stage_id=stage.id)])
    db.commit()
    teacher = new_client()
    assert login(teacher, email, name="Tess Teacher").status_code == 303
    teacher.get("/lang/en")
    page = teacher.get(f"/fill/{stage.id}")
    assert page.status_code == 200, page.text[:500]
    status = page.text.split('<section class="card r9-form-status">', 1)[1].split("</section>")[0]
    assert "0 of 1 required answered" in status and "Not started" in status
    assert '<aside class="card r9-section-nav compact">' in page.text and "<b>0/1</b>" in page.text
    assert f'<a class="btn secondary" href="/fill?project={project.id}">Back to today</a>' in page.text
    assert "r9-progress-card" not in page.text


def test_confirmation_thanks_by_name_and_announces_the_next_task(respondent_project, db):
    """resp-16: "Thank you, Émile", icon buttons and the "Next" card (old page: none of them)."""
    client, user, project, stage = respondent_project
    (entry,) = _entries(db, user, stage, 1, day=date(2026, 12, 4))
    page = client.get(f"/entries/{entry.id}/saved")
    assert page.status_code == 200
    assert "<h1>Thank you, Demo</h1>" in page.text
    card = page.text.split('<section class="card r9-next">', 1)[1].split("</section>")[0]
    assert "Tomorrow: Daily check-in" in card and "Opens Saturday at " in card
    stage.end_date = date(2026, 12, 4)                 # the questionnaire ends today: no next card
    db.commit()
    assert "r9-next" not in client.get(f"/entries/{entry.id}/saved").text


def test_reader_start_names_the_latest_day_relatively(respondent_project, db):
    client, user, project, stage = respondent_project
    _entries(db, user, stage, 1, day=date(2026, 12, 4))
    page = client.get(f"/reader?project={project.id}")
    metrics = page.text.split('class="r9-reader-metrics"', 1)[1].split("</section>")[0]
    assert "<strong>Today</strong>" in metrics


def test_question_hints_follow_the_title_or_the_number_field(respondent_project, db):
    """Old cards printed every hint above the question title; mockups put question help under
    the title (resp-14) and number format help under the field (resp-09)."""
    client, user, project, stage = respondent_project
    db.add_all([
        Question(key="fx_dose", type="number", required=False, position=8, hidden=False,
                 labels={"fr": "Dose", "lt": "Dozė", "en": "Dose taken"}, roles=["parent"],
                 prompt_hint={"fr": "Une décimale.", "lt": "Vienas skaitmuo.", "en": "One decimal place."},
                 stage_id=stage.id, decimals=1),
        Question(key="fx_mood", type="scale", required=False, position=9, hidden=False,
                 labels={"fr": "Humeur", "lt": "Nuotaika", "en": "Mood today"}, roles=["parent"],
                 prompt_hint={"fr": "Choisissez.", "lt": "Pasirinkite.", "en": "Pick one value."},
                 stage_id=stage.id, min=0, max=4)])
    db.commit()
    text = client.get(f"/fill/{stage.id}").text
    dose = text.split('data-question="fx_dose"', 1)[1].split("</article>")[0]
    assert dose.index('name="fx_dose"') < dose.index("One decimal place.") and "r9-question-hint after" in dose
    mood = text.split('data-question="fx_mood"', 1)[1].split("</article>")[0]
    assert mood.index("<h3>Mood today</h3>") < mood.index("Pick one value.") < mood.index('name="fx_mood"')


# ---------------------------------------------------------------- round 2 (QA10 defects)

def test_number_answer_shows_18_not_18_0_and_hint_sits_above_na(respondent_project, db):
    """D2: the N/A checkbox ran into the format hint, and a stored 18.0 was shown as "18.0"."""
    client, user, project, stage = respondent_project
    db.add(Question(key="fx_dose2", type="number", required=False, position=8, hidden=False,
                    labels={"fr": "Dose", "lt": "Dozė", "en": "Dose taken"}, roles=["parent"],
                    prompt_hint={"fr": "Une décimale.", "lt": "Vienas.", "en": "One decimal place."},
                    stage_id=stage.id, decimals=1, allow_na=True))
    db.commit()
    from app import core9
    core9.save_draft(db, PARENT, stage.id, core9.draft_slot_key(date(2026, 12, 4)), {"fx_dose2": 18.0},
                     datetime(2026, 12, 4, 9))
    db.commit()
    # r11d: a bare URL with a draft resumes at the first unanswered question;
    # this formatting regression explicitly opens the section that contains the number.
    card = client.get(f"/fill/{stage.id}?section=1").text.split(
        'data-question="fx_dose2"', 1)[1].split("</article>")[0]
    assert 'value="18"' in card and 'value="18.0"' not in card
    assert card.index('type="number"') < card.index("One decimal place.") < card.index('class="r9-check"')


def test_text_answers_have_placeholder_and_counter(respondent_project, db):
    """D29: mockup textareas carry a placeholder and a "0/500" counter (updated by fill9.js)."""
    client, user, project, stage = respondent_project
    card = client.get(f"/fill/{stage.id}").text.split('data-question="r9_note"', 1)[1].split("</article>")[0]
    assert 'placeholder="Optional note"' in card
    assert '<span data-count data-max="200">0/200</span>' in card


def test_edit_banner_has_icon_and_warning_title(respondent_project, db):
    """D28: the banner title was a <p> (painted in body colour by `.alert.warn p`) and had no icon."""
    client, user, project, stage = respondent_project
    (entry,) = _entries(db, user, stage, 1, day=date(2026, 12, 4))
    page = client.get(f"/entries/{entry.id}/edit").text
    banner = page.split('<div class="alert warn">', 1)[1].split("</div></div>")[0]
    assert banner.startswith("<svg") and '<div class="alert-title">Editing is open until' in banner


def test_load_more_states_how_many_are_shown(respondent_project, db):
    """D33: same paging line as admin Submissions ("Load 20 more" + "Showing 20 of 25")."""
    client, user, project, stage = respondent_project
    _entries(db, user, stage, 25)
    for path in (f"/entries?project={project.id}", f"/reader/entries?project={project.id}&range=all"):
        more = client.get(path).text.split('<div class="r9-load-more">', 1)[1].split("</div>")[0]
        assert "Load 5 more" in more and "<span>Showing 20 of 25</span>" in more


def test_respondent_css_carries_the_round2_layout_rules():
    """D7 footer column, D26 selected value blue, D34 empty ring for an opened unstarted section,
    D41 status chip on the lesson title line at 390."""
    from pathlib import Path
    css = (Path(R.__file__).parent / "static" / "user9.css").read_text()
    assert ".is-user9 .container{max-width:1168px}" in css           # N1: header, tabs, footer too
    assert ".r9-target:has(input:checked) .r9-target-num" in css
    assert ".r9-section-nav>a.active:not(.done):not(.started) .r9-nav-state{border:1px solid" in css
    assert ".r9-lesson-main .title-row{flex-direction:row;flex-wrap:wrap" in css



def test_dates_follow_the_shared_short_family(respondent_project, db, app):
    """D30: Today eyebrow, absence rows and edit deadlines use app/datefmt.py forms
    ("Thu 3 Dec", "5–6 Oct 2026", "Fri 4 Dec · 23:59") instead of long dates."""
    client, user, project, stage = respondent_project
    db.add(Absence(student_id=project.student_id, start=date(2026, 10, 5), end=date(2026, 10, 6),
                   category="autre", note=None, created_by=PARENT, created_by_role="parent",
                   created_at=datetime(2026, 10, 5, 8, 30)))
    db.commit()
    today = client.get(f"/fill?project={project.id}")
    assert today.context["today_text"] == "Fri 4 Dec"
    absences = client.get(f"/absences?project={project.id}").text
    assert "<h3>5–6 Oct 2026</h3>" in absences and "Mon 5 Oct · 11:30" in absences      # stored UTC, shown in Vilnius time
    assert "<span>Oct</span>" in absences          # G9 tile: month as written
    (entry,) = _entries(db, user, stage, 1, day=date(2026, 12, 4), real_key=True)
    edit = client.get(f"/entries/{entry.id}/edit").text
    assert "Editing is open until Fri 4 Dec · 23:59." in edit


# ---------------------------------------------------------------- round 3 (QA11 defects)

def test_absence_list_uses_one_date_form(respondent_project, db):
    """N10: a one-day absence read "Wed 18 Nov" next to "5–6 Oct 2026" in the same list."""
    client, user, project, stage = respondent_project
    for start, end in ((date(2026, 11, 18), date(2026, 11, 18)), (date(2026, 10, 5), date(2026, 10, 6))):
        db.add(Absence(student_id=project.student_id, start=start, end=end, category="autre", note=None,
                       created_by=PARENT, created_by_role="parent", created_at=datetime(2026, 10, 1, 8)))
    db.commit()
    text = client.get(f"/absences?project={project.id}").text
    assert "<h3>18 Nov 2026</h3>" in text and "<h3>5–6 Oct 2026</h3>" in text


def test_button_names_inside_help_texts_are_quoted():
    """N13: "Use No lesson today only when…" read as a broken sentence without the quotes."""
    import json
    from pathlib import Path
    root = Path(R.__file__).parent / "i18n"
    expected = {"en": ("“No lesson today”", "“Student absent.”"),
                "fr": ("« Pas de cours aujourd’hui »", "« Élève absent »"),
                "lt": ("„Šiandien pamokos nebuvo“", "„Mokinys neatvyko“")}
    for code, (lesson, absent) in expected.items():
        catalog = json.loads((root / f"r9r_{code}.json").read_text())
        assert lesson in catalog["r9r.teacher.no_lesson_help"]
        assert absent in catalog["r9r.abs.note"]


def test_number_fields_have_a_placeholder(respondent_project, db):
    """N14: mockup number inputs say "Enter a number" while empty."""
    client, user, project, stage = respondent_project
    db.add(Question(key="fx_temp", type="number", required=False, position=8, hidden=False,
                    labels={"fr": "Température", "lt": "Temperatūra", "en": "Temperature"}, roles=["parent"],
                    stage_id=stage.id, decimals=1))
    db.commit()
    card = client.get(f"/fill/{stage.id}").text.split('data-question="fx_temp"', 1)[1].split("</article>")[0]
    assert 'placeholder="Enter a number"' in card


def test_round3_css_rules():
    """N3 mobile ring svg sized to its 70px ring; N15 N/A sub-label 12px on 390; C2 kicker:
    `.eyebrow` keeps only its colour (size/weight/spacing come from the global kicker rule)."""
    from pathlib import Path
    css = (Path(R.__file__).parent / "static" / "user9.css").read_text()
    assert ".r9-ring svg{width:70px;height:70px}" in css and ".r9-na span{font-size:12px}" in css
    assert ".eyebrow{color:var(--text-3)}" in css and "letter-spacing:.06em;text-transform:uppercase}" not in css


# ---------------------------------------------------------------- round 4 (decisions 4 and 8)

def _absence(db, project, start, end, by=PARENT, role="parent"):
    row = Absence(student_id=project.student_id, start=start, end=end, category="maladie", note=None,
                  created_by=by, created_by_role=role, created_at=datetime(2026, 12, 1, 8))
    db.add(row)
    db.commit()
    return row


def test_parent_edits_her_own_recent_absence(respondent_project, db):
    """Decision 4 (resp-19/20): "Edit" on a recorded absence. Old code allowed editing only to
    project admins, so a parent had no way to correct her own entry."""
    client, user, project, stage = respondent_project
    own = _absence(db, project, date(2026, 12, 7), date(2026, 12, 7))
    old = _absence(db, project, date(2026, 11, 2), date(2026, 11, 2))           # before the 14-day window
    admins = _absence(db, project, date(2026, 12, 8), date(2026, 12, 8), by="head@example.org", role="admin")
    listing = client.get(f"/absences?project={project.id}").text
    assert f"/absences/{own.id}/edit?project={project.id}" in listing
    assert f"/absences/{old.id}/edit" not in listing and f"/absences/{admins.id}/edit" not in listing
    assert "/delete" not in listing                                    # deleting stays with admins
    page = client.get(f"/absences/{own.id}/edit?project={project.id}")
    assert page.status_code == 200 and "Edit absence" in page.text
    saved = client.post(f"/absences/{own.id}", data={
        "csrf_token": csrf(client), "project": str(project.id), "start": "2026-12-07",
        "end": "2026-12-09", "category": "famille", "note": "Family event"})
    assert saved.status_code == 303
    db.expire_all()
    row = db.get(Absence, own.id)
    assert (row.end, row.category, row.note) == (date(2026, 12, 9), "famille", "Family event")
    too_long = client.post(f"/absences/{own.id}", data={                  # parent rules still apply
        "csrf_token": csrf(client), "project": str(project.id), "start": "2026-12-07",
        "end": "2027-02-20", "category": "famille", "note": ""})
    assert too_long.status_code == 422
    for other in (old, admins):
        assert client.get(f"/absences/{other.id}/edit?project={project.id}").status_code == 403
        assert client.post(f"/absences/{other.id}", data={
            "csrf_token": csrf(client), "project": str(project.id), "start": "2026-12-07",
            "end": "", "category": "famille", "note": ""}).status_code == 403


def _second_section(db, project, stage, n=1, *, start=6):
    from app import hierarchy as HH
    cat = HH.create_category(db, project.id, labels={"fr": "Santé", "lt": "Sveikata", "en": "Health"}, code="B")
    grp = HH.create_group(db, cat, labels={"fr": "Sommeil", "lt": "Miegas", "en": "Sleep"}, code="B.1")
    HH.select_group(db, stage, grp)
    db.add_all([Question(key=f"fx_q{i}", type="yesno", required=i == 0, position=start + i, hidden=False,
                         labels={"fr": f"Q{i}", "lt": f"K{i}", "en": f"Health question {i}"},
                         roles=["parent"], stage_id=stage.id, category_id=cat.id, group_id=grp.id)
                for i in range(n)])
    db.commit()


def test_saving_an_edit_of_a_multi_section_submission_works(respondent_project, db):
    """"Save changes" posted one section without an action and was validated as the whole
    questionnaire → 422 "required" for every other section; nothing could be saved."""
    client, user, project, stage = respondent_project
    _second_section(db, project, stage)
    entry = Entry(user_id=user.id, stage_id=stage.id, period_key="2026-12-04", observed_on=date(2026, 12, 4),
                  author_role="parent", answers={"r9_ready": True, "fx_q0": True},
                  created_at=datetime(2026, 12, 4, 8), updated_at=datetime(2026, 12, 4, 8))
    db.add(entry)
    db.commit()
    page = client.get(f"/entries/{entry.id}/edit?section=1").text
    assert 'name="action" value="save"' in page
    saved = client.post(f"/entries/{entry.id}", data={"csrf_token": csrf(client), "section": "1",
                                                      "r9_ready": "no", "action": "save"})
    assert saved.status_code == 303
    db.expire_all()
    assert db.get(Entry, entry.id).answers == {"r9_ready": False, "fx_q0": True}


def test_edit_shows_changed_status_and_previous_answer(respondent_project, db):
    """Decision 4 (resp-17/18): each edited question can show "Changed" and "Previous answer: …"
    with the real saved value (old page: a generic sentence, no value)."""
    client, user, project, stage = respondent_project
    (entry,) = _entries(db, user, stage, 1, day=date(2026, 12, 4))
    page = client.get(f"/entries/{entry.id}/edit").text
    ready = page.split('data-question="r9_ready"', 1)[1].split("</article>")[0]
    assert 'data-changed-label="Changed"' in ready and 'data-base="Answered"' in ready
    assert '<p class="r9-previous" data-previous hidden>Previous answer: Yes</p>' in ready
    note = page.split('data-question="r9_note"', 1)[1].split("</article>")[0]
    assert "Previous answer: Note 0" in note


def test_long_sections_are_split_into_parts(respondent_project, db):
    """Decision 8: a 10-question section is shown as two parts of 5 with Next/Previous part;
    progress is saved per part, without JavaScript, and review links point to the right part."""
    client, user, project, stage = respondent_project
    _second_section(db, project, stage, n=10)
    first = client.get(f"/fill/{stage.id}?section=2").text
    assert "Section 2 of 2 · Part 1 of 2" in first
    assert first.count('data-question="fx_q') == 5 and "Health question 5" not in first
    assert 'name="part" value="1"' in first and 'value="continue">' in first and "Next part" in first
    assert 'value="back"' not in first
    moved = client.post(f"/fill/{stage.id}", data={"csrf_token": csrf(client), "section": "2", "part": "1",
                                                   "fx_q0": "yes", "action": "continue"})
    assert moved.status_code == 303 and moved.headers["location"].endswith(f"/fill/{stage.id}?section=2&part=2")
    second = client.get(f"/fill/{stage.id}?section=2&part=2").text
    assert "Part 2 of 2" in second and "Health question 5" in second and "Health question 0" not in second
    assert "Previous part" in second and "Review and submit" in second
    back = client.post(f"/fill/{stage.id}", data={"csrf_token": csrf(client), "section": "2", "part": "2",
                                                  "fx_q7": "no", "action": "back"})
    assert back.headers["location"].endswith("section=2&part=1")
    from app import core9
    draft = core9.load_draft(db, PARENT, stage.id, core9.draft_slot_key(date(2026, 12, 4)))
    assert draft.answers == {"fx_q0": True, "fx_q7": False}            # both parts kept
    assert client.get(f"/fill/{stage.id}?section=2&part=3").status_code == 404
    # the review lists the missing required question of section 1, with its section link
    review = client.post(f"/fill/{stage.id}", data={"csrf_token": csrf(client), "action": "review"})
    assert review.status_code == 422 and f"/fill/{stage.id}?section=1#q-r9_ready" in review.text


def test_review_link_opens_the_part_with_the_missing_answer(respondent_project, db):
    client, user, project, stage = respondent_project
    _second_section(db, project, stage, n=10)
    from sqlalchemy import select as sel
    q = db.scalar(sel(Question).where(Question.key == "fx_q8"))
    q.required = True
    db.commit()
    client.post(f"/fill/{stage.id}", data={"csrf_token": csrf(client), "section": "1", "r9_ready": "yes",
                                           "action": "save"})
    client.post(f"/fill/{stage.id}", data={"csrf_token": csrf(client), "section": "2", "part": "1",
                                           "fx_q0": "yes", "action": "save"})
    review = client.post(f"/fill/{stage.id}", data={"csrf_token": csrf(client), "action": "review"})
    assert review.status_code == 422 and f"/fill/{stage.id}?section=2&amp;part=2#q-fx_q8" in review.text


def test_anonymous_teacher_label_does_not_repeat_the_role(respondent_project, db):
    """Demo data showed "Teacher · French · Teacher": the anonymous label already names the role."""
    from app.db import AccountPref
    client, user, project, stage = respondent_project
    email = "anon.teacher.fix10@example.org"
    teacher = account(db, email, name="Hidden Teacher", role="teacher", lang="en")
    db.add(AccountPref(email=email, anonymous_default=True))
    db.add(ProjectMember(project_id=project.id, email=email, role="teacher", is_admin=False))
    db.commit()
    from app.db import User
    from sqlalchemy import select as sel
    uid = db.scalar(sel(User.id).where(User.email == email))
    db.add(Entry(user_id=uid, stage_id=stage.id, period_key="2026-12-04", observed_on=date(2026, 12, 4),
                 author_role="teacher", answers={"r9_ready": True},
                 created_at=datetime(2026, 12, 4, 8), updated_at=datetime(2026, 12, 4, 8)))
    db.commit()
    text = client.get(f"/reader/entries?project={project.id}&range=all").text
    assert "<p>Teacher</p>" in text and "Teacher · Teacher" not in text and "Hidden Teacher" not in text


def test_section_heads_use_the_shared_section_title_token():
    """G8 / decision 10: one section-title size on every page — no hard-coded 17px in user9.css."""
    from pathlib import Path
    css = (Path(R.__file__).parent / "static" / "user9.css").read_text()
    assert ".r9-section-head h2{font-size:var(--fs-section)" in css
    assert ".r9-section-head h2{font-size:17px}" not in css


def test_absence_errors_name_the_limits_and_parent_picker_has_a_minimum(respondent_project, db):
    """Code review: edit errors printed "{date}"/"{days}" literally; the add form printed "{date}"."""
    client, user, project, stage = respondent_project
    own = _absence(db, project, date(2026, 12, 7), date(2026, 12, 7))
    page = client.get(f"/absences/{own.id}/edit?project={project.id}").text
    assert 'name="start" value="2026-12-07" min="2026-11-20"' in page
    data = {"csrf_token": csrf(client), "project": str(project.id), "category": "famille", "note": ""}
    too_old = client.post(f"/absences/{own.id}", data={**data, "start": "2026-11-01", "end": ""})
    assert too_old.status_code == 422 and "20 Nov 2026" in too_old.text and "{date}" not in too_old.text
    too_long = client.post(f"/absences/{own.id}", data={**data, "start": "2026-12-07", "end": "2027-02-20"})
    assert too_long.status_code == 422 and "at most 30 days" in too_long.text and "{days}" not in too_long.text
    added = client.post("/absences", data={**data, "start": "2026-11-01", "end": ""})
    assert added.status_code == 422 and "20 Nov 2026" in added.text and "{date}" not in added.text


def test_enter_in_a_later_part_saves_instead_of_going_back(respondent_project, db):
    """Code review: on part 2+ the first submit button in the DOM was "Previous part", so pressing
    Enter in a field jumped back.  The default (first) submit must stay "Save"."""
    import re as _re
    client, user, project, stage = respondent_project
    _second_section(db, project, stage, n=10)
    page = client.get(f"/fill/{stage.id}?section=2&part=2").text
    buttons = _re.findall(r'<button[^>]*type="submit" form="fill-form"[^>]*value="(\w+)"', page)
    assert buttons[0] == "save" and "back" in buttons
    entry = Entry(user_id=user.id, stage_id=stage.id, period_key="2026-12-04", observed_on=date(2026, 12, 4),
                  author_role="parent", answers={"r9_ready": True, "fx_q0": True},
                  created_at=datetime(2026, 12, 4, 8), updated_at=datetime(2026, 12, 4, 8))
    db.add(entry)
    db.commit()
    edit = client.get(f"/entries/{entry.id}/edit?section=2&part=2").text
    buttons = _re.findall(r'<button[^>]*type="submit" form="edit-form"[^>]*value="(\w+)"', edit)
    assert buttons[0] == "save" and "back" in buttons


# ---------------------------------------------------------------- demo-data QA (DEFECTS3)

def test_today_lists_open_lessons_of_earlier_days_like_the_tab_counter(app, db, new_client, login):
    """R1: the "Today (N)" counter (nav.py → fill.fill_overview) counts earlier lessons that are
    still open; the Today page only listed today's lessons, so it said "Nothing to fill" next to
    "Today (1)".  Both must agree, and an empty day draws no 0/0 ring."""
    from scripts.seed_demo import ANONYMOUS_TEACHER, PEOPLE, TODAY, create_demo
    from app import fill as F, schedules as S
    from zoneinfo import ZoneInfo
    app.state.clock = lambda: datetime.combine(TODAY, datetime.min.time()).replace(hour=10)
    seeded = create_demo(app)
    db.expire_all()
    project = db.get(Campaign, seeded["project_id"])
    stage = next(row for row in project.stages
                 if (row.name or {}).get("en") == "Teacher questionnaire per lesson")
    earlier = [item for email, subject_id in S.participant_rows(db, stage) if email == ANONYMOUS_TEACHER
               for item in S.expected_days(db, stage, email, stage.start_date, TODAY, subject_id)
               if item.day < TODAY <= item.possible_until and S.no_lesson_for(db, item) is None]
    assert earlier
    for item in earlier:                                   # make every earlier lesson still open
        entry = S.entry_for(db, item)
        if entry is not None:
            db.delete(entry)
    db.commit()
    client = new_client()
    names = {email: name for email, name, _role in PEOPLE}
    assert login(client, ANONYMOUS_TEACHER, name=names[ANONYMOUS_TEACHER]).status_code == 303
    client.get("/lang/en")
    page = client.get(f"/fill?project={project.id}")
    late = [lesson for group in page.context["groups"] for lesson in group["late"]]
    assert len(late) == len(earlier) and "Still open from earlier days" in page.text
    for item in earlier:
        assert f"/fill/{stage.id}?day={item.day.isoformat()}&amp;subject_id={item.subject_id}" in page.text
    overview = F.fill_overview(db, ANONYMOUS_TEACHER, "teacher", TODAY, ZoneInfo(app.state.ctx.settings.tz)
                               if isinstance(app.state.ctx.settings.tz, str) else app.state.ctx.settings.tz)
    counted = sum(g["open_count"] for g in overview["groups"] if g["project"].id == project.id)
    open_today = sum(1 for g in page.context["groups"] for lesson in g["lessons"]
                     if lesson["entry"] is None and lesson["no_lesson"] is None)
    open_cards = sum(1 for g in page.context["groups"] for card in g["cards"]
                     if card["state"] == F.DUE and not card["optional"])
    assert counted == open_today + open_cards + len(late)
    if page.context["total"] == 0:
        assert "r9-day-summary" not in page.text


def test_parent_card_counts_the_sections_the_questionnaire_shows(respondent_project, db):
    """R2: "N questions in 4 short sections" while the questionnaire had 5 (ungrouped questions
    form their own "General" section)."""
    client, user, project, stage = respondent_project
    db.add(Question(key="fx_loose", type="yesno", required=False, position=0, hidden=False,
                    labels={"fr": "Libre", "lt": "Laisvas", "en": "Loose question"}, roles=["parent"],
                    stage_id=stage.id))
    db.commit()
    _second_section(db, project, stage)
    sections = len(client.get(f"/fill/{stage.id}?section=1").context["sections"])
    card = client.get(f"/fill?project={project.id}").context["groups"][0]["cards"][0]
    assert card["sections"] == sections


def test_add_button_hidden_while_the_absence_form_is_open(respondent_project, db):
    """R3: "+ Add an absence" stayed in the header while the form it opens was already shown."""
    client, user, project, stage = respondent_project
    open_form = client.get(f"/absences?project={project.id}").text
    assert 'id="new-absence"' in open_form and "&amp;new=1#new-absence" not in open_form
    closed = client.get(f"/absences?project={project.id}&new=0").text
    assert "&amp;new=1#new-absence" in closed and 'id="new-absence"' not in closed


def test_counts_use_singular_and_plural_forms(respondent_project, db):
    """R5: "Read all 1 answers", "Load 20 more" with 3 left, "Added by" vs admin "Recorded by"."""
    client, user, project, stage = respondent_project
    db.add(Entry(user_id=user.id, stage_id=stage.id, period_key="fx-one", observed_on=date(2026, 12, 2),
                 author_role="parent", answers={"r9_ready": True},
                 created_at=datetime(2026, 12, 2, 8), updated_at=datetime(2026, 12, 2, 8)))
    db.commit()
    _entries(db, user, stage, 22)
    page = client.get(f"/reader/entries?project={project.id}&range=all&page=1").text
    assert "Load 3 more" in page and "Load 20 more" not in page
    second = client.get(f"/reader/entries?project={project.id}&range=all&page=2").text
    assert "Read the answer" in second and "Read all 1 answers" not in second
    _absence(db, project, date(2026, 12, 7), date(2026, 12, 7))
    assert "Recorded by Demo Parent" in client.get(f"/absences?project={project.id}").text


def test_missed_weekday_is_marked_on_the_student_home(app, db, new_client, login):
    """R5: a past school day without the student's check-in looked like a future day ("W")."""
    from scripts.seed_demo import PEOPLE, TODAY, create_demo
    app.state.clock = lambda: datetime.combine(TODAY, datetime.min.time()).replace(hour=7)
    create_demo(app)
    student = next(email for email, _name, role in PEOPLE if role == "student")
    # Make the missed day exist: drop the student's check-in of this week's Monday (a past school day).
    monday = TODAY - timedelta(days=TODAY.weekday())
    assert monday < TODAY
    db.expire_all()
    from sqlalchemy import select
    from app.db import User
    removed = db.scalars(select(Entry).join(User).where(User.email == student,
                                                         Entry.observed_on == monday)).all()
    assert removed, "the demo student has no check-in on this week's Monday to remove"
    for row in removed:
        db.delete(row)
    db.commit()
    client = new_client()
    assert login(client, student).status_code == 303
    client.get("/lang/en")
    page = client.get("/fill")
    states = {day["day"]: day["state"] for day in page.context["week"]}
    assert states[monday] == "missed", states
    assert 'class="missed"' in page.text and "not filled in" in page.text
    from pathlib import Path
    css = (Path(R.__file__).parent / "static" / "user9.css").read_text()
    assert ".r9-week span.missed{" in css


def test_late_lessons_offer_no_lesson_and_undo(app, db, new_client, login):
    """N2: "Plans changed? Use No lesson today…" was shown next to late lessons without that action."""
    from scripts.seed_demo import ANONYMOUS_TEACHER, PEOPLE, TODAY, create_demo
    from app import schedules as S
    app.state.clock = lambda: datetime.combine(TODAY, datetime.min.time()).replace(hour=10)
    seeded = create_demo(app)
    db.expire_all()
    project = db.get(Campaign, seeded["project_id"])
    stage = next(row for row in project.stages
                 if (row.name or {}).get("en") == "Teacher questionnaire per lesson")
    item = next(item for email, subject_id in S.participant_rows(db, stage) if email == ANONYMOUS_TEACHER
                for item in S.expected_days(db, stage, email, stage.start_date, TODAY, subject_id)
                if item.day < TODAY <= item.possible_until and S.no_lesson_for(db, item) is None)
    if S.entry_for(db, item) is not None:
        db.delete(S.entry_for(db, item))
        db.commit()
    client = new_client()
    names = {email: name for email, name, _role in PEOPLE}
    assert login(client, ANONYMOUS_TEACHER, name=names[ANONYMOUS_TEACHER]).status_code == 303
    client.get("/lang/en")
    page = client.get(f"/fill?project={project.id}").text
    card = page.split("Still open from earlier days", 1)[1]
    assert f'action="/fill/{stage.id}/no-lesson"' in card and f'value="{item.day.isoformat()}"' in card
    marked = client.post(f"/fill/{stage.id}/no-lesson", data={
        "csrf_token": csrf(client), "day": item.day.isoformat(), "subject_id": str(item.subject_id),
        "confirm": "1"})
    assert marked.status_code == 303
    after = client.get(f"/fill?project={project.id}").text.split("Still open from earlier days", 1)[1]
    assert f'action="/fill/{stage.id}/no-lesson/undo"' in after          # still undoable from Today


def test_overview_chip_reflects_progress(respondent_project, db):
    """r11d replaces the post-save overview with a direct resume at the next required answer."""
    client, user, project, stage = respondent_project
    _second_section(db, project, stage)
    empty = client.get(f"/fill/{stage.id}").text
    assert "Choose a section to start" in empty
    client.post(f"/fill/{stage.id}", data={"csrf_token": csrf(client), "section": "1", "r9_ready": "yes",
                                           "action": "save"})
    started = client.get(f"/fill/{stage.id}")
    assert started.status_code == 303
    assert started.headers["location"] == f"/fill/{stage.id}?section=2&part=1#q-fx_q0"


def test_absence_date_tile_follows_the_shared_tile(respondent_project, db):
    """G9: month line as written ("Nov", year only when not the current year), no uppercase."""
    client, user, project, stage = respondent_project
    _absence(db, project, date(2026, 11, 12), date(2026, 11, 12))
    _absence(db, project, date(2025, 11, 12), date(2025, 11, 13))
    text = client.get(f"/absences?project={project.id}").text
    assert "<strong>12</strong><span>Nov</span>" in text and "<span>Nov 2025</span>" in text
    # Without the random CSRF tokens: one contained "NOV" (CI failure 08.12).
    import re as _re
    assert "NOV" not in _re.sub(r'name="csrf_token" value="[^"]*"', "", text)
