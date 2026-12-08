"""Rendered language-purity coverage for every round-7 HTML page.

The demo intentionally contains French names and authored content.  Those
values are removed before the assertion so a French project/question title is
not mistaken for interface chrome on the English or Lithuanian render.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
import re
import pytest
from sqlalchemy import select

from app.db import (AccountSubject, Campaign, Entry, HolidayPeriod, HolidaySeries,
                    ListItem, ProjectTeacherSubject, Question, SavedChartView,
                    Stage, Student, User)
from app.scheduler import MailModel, render_mail
from scripts.seed_demo import (ANONYMOUS_TEACHER, PARENTS, PEOPLE, PROJECT_ADMIN,
                               PROJECT_FR, READER, STUDENT, TODAY, create_demo)
from tests.conftest import ADMIN


LANGS = ("en", "fr", "lt")


@dataclass(frozen=True)
class Page:
    persona: str
    name: str
    path: str
    status: int = 200


# These are page states, not merely template names.  A route used by two roles
# is listed twice when permissions/navigation/content differ materially.
PAGES = (
    Page("owner", "account", "/auth/account"),
    Page("owner", "forgot-password", "/auth/forgot"),
    Page("owner", "privacy", "/privacy"),
    Page("owner", "not-found", "/admin/projects/999999", 404),
    Page("owner", "projects", "/admin/projects"),
    Page("owner", "new-project", "/admin/projects/new"),
    Page("owner", "students", "/admin/students"),
    Page("owner", "new-student", "/admin/students/new"),
    Page("owner", "edit-student", "/admin/students/{student}"),
    Page("owner", "users", "/admin/users"),
    Page("owner", "global-settings", "/admin/settings"),
    Page("owner", "holiday-series", "/admin/settings?series={series}"),
    Page("owner", "owner-transfer", "/admin/owner/transfer"),
    Page("owner", "summary", "/admin?project={project}"),
    Page("owner", "project", "/admin/projects/{project}"),
    Page("owner", "edit-project", "/admin/projects/{project}/edit"),
    Page("owner", "cancel-project", "/admin/projects/{project}/cancel"),
    Page("owner", "completion", "/admin/projects/{project}/fill"),
    Page("owner", "dynamics", "/admin/projects/{project}/charts"),
    Page("owner", "new-questionnaire", "/admin/projects/{project}/stages/new"),
    Page("owner", "members", "/admin/projects/{project}/members"),
    Page("owner", "member-role", "/admin/projects/{project}/members/{teacher}/role"),
    Page("owner", "project-absences", "/admin/projects/{project}/absences"),
    Page("owner", "project-settings", "/admin/projects/{project}/settings"),
    Page("owner", "copy-project", "/admin/projects/{project}/copy"),
    Page("owner", "launch-project", "/admin/projects/{draft_project}/schedule"),
    Page("owner", "questionnaire", "/admin/stages/{course}"),
    Page("owner", "question-type", "/admin/stages/{course}/questions/new"),
    Page("owner", "new-question", "/admin/stages/{course}/questions/new?type=scale"),
    Page("owner", "questionnaire-preview", "/admin/stages/{course}/preview"),
    Page("owner", "questionnaire-preview-frame", "/admin/stages/{course}/preview/frame"),
    Page("owner", "edit-question", "/admin/questions/{question}/edit"),
    Page("owner", "legacy-preview-frame", "/admin/questions/preview/frame", 303),
    Page("owner", "legacy-role", "/admin/teachers/{teacher_account}/role"),

    Page("project_admin", "account", "/auth/account"),
    Page("project_admin", "forbidden", "/admin/users", 403),
    Page("project_admin", "projects", "/projects"),
    Page("project_admin", "entries", "/entries?project={project}"),
    Page("project_admin", "fill-overview", "/fill?project={project}"),
    Page("project_admin", "fill-questionnaire", "/fill/{course}?day={project_admin_day}&subject_id={project_admin_subject}"),
    Page("project_admin", "edit-entry", "/entries/{project_admin_entry}/edit"),
    Page("project_admin", "delete-entry", "/entries/{project_admin_entry}/delete"),
    Page("project_admin", "summary", "/admin?project={project}"),
    Page("project_admin", "project", "/admin/projects/{project}"),
    Page("project_admin", "edit-project", "/admin/projects/{project}/edit"),
    Page("project_admin", "cancel-project", "/admin/projects/{project}/cancel"),
    Page("project_admin", "completion", "/admin/projects/{project}/fill"),
    Page("project_admin", "dynamics", "/admin/projects/{project}/charts"),
    Page("project_admin", "new-questionnaire", "/admin/projects/{project}/stages/new"),
    Page("project_admin", "members", "/admin/projects/{project}/members"),
    Page("project_admin", "member-role", "/admin/projects/{project}/members/{teacher}/role"),
    Page("project_admin", "project-absences", "/admin/projects/{project}/absences"),
    Page("project_admin", "project-settings", "/admin/projects/{project}/settings"),
    Page("project_admin", "copy-project", "/admin/projects/{project}/copy"),
    Page("project_admin", "questionnaire", "/admin/stages/{course}"),
    Page("project_admin", "question-type", "/admin/stages/{course}/questions/new"),
    Page("project_admin", "new-question", "/admin/stages/{course}/questions/new?type=choice"),
    Page("project_admin", "questionnaire-preview", "/admin/stages/{course}/preview"),
    Page("project_admin", "questionnaire-preview-frame", "/admin/stages/{course}/preview/frame"),
    Page("project_admin", "edit-question", "/admin/questions/{question}/edit"),

    Page("teacher", "account", "/auth/account"),
    Page("teacher", "forbidden", "/admin/users", 403),
    Page("teacher", "projects", "/projects"),
    Page("teacher", "entries", "/entries?project={project}"),
    Page("teacher", "fill-overview", "/fill?project={project}"),
    Page("teacher", "fill-questionnaire", "/fill/{course}?day={teacher_day}&subject_id={teacher_subject}"),
    Page("teacher", "edit-entry", "/entries/{teacher_entry}/edit"),
    Page("teacher", "delete-entry", "/entries/{teacher_entry}/delete"),
    Page("teacher", "dynamics", "/reader/charts?project={project}"),

    Page("parent", "account", "/auth/account"),
    Page("parent", "forbidden", "/admin/users", 403),
    Page("parent", "projects", "/projects"),
    Page("parent", "home", "/parent"),
    Page("parent", "fill-overview", "/fill?project={project}"),
    Page("parent", "fill-questionnaire", "/fill/{weekly}"),
    Page("parent", "edit-entry", "/entries/{parent_entry}/edit"),
    Page("parent", "absences", "/absences?project={project}"),
    Page("parent", "reader-entries", "/reader/entries?project={project}"),
    Page("parent", "reader-calendar", "/reader/calendar?project={project}"),

    Page("student", "account", "/auth/account"),
    Page("student", "forbidden", "/admin/users", 403),
    Page("student", "projects", "/projects"),
    Page("student", "home", "/student"),
    Page("student", "fill-overview", "/fill?project={project}"),
    Page("student", "fill-questionnaire", "/fill/{self_eval}"),
    Page("student", "edit-entry", "/entries/{student_entry}/edit"),

    Page("reader", "account", "/auth/account"),
    Page("reader", "forbidden", "/admin/users", 403),
    Page("reader", "projects", "/reader?project={project}"),
    Page("reader", "entries", "/reader/entries?project={project}"),
    Page("reader", "calendar", "/reader/calendar?project={project}"),
    Page("reader", "dynamics", "/reader/charts?project={project}"),
)


class _PageText(HTMLParser):
    """Visible text plus human-facing attributes; scripts/styles/URLs are ignored."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        if not self.hidden:
            values = dict(attrs)
            for name in ("alt", "aria-label", "placeholder", "title"):
                if values.get(name):
                    self.parts.append(values[name])

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _norm(value: str) -> str:
    return " ".join(unescape(str(value)).split()).casefold()


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _strings(item)


def _authored_values(db) -> set[str]:
    """Names, e-mails and every seed-authored multilingual/free-text value."""
    values = {PROJECT_FR, *(x for row in PEOPLE for x in row[:2])}
    for model, attrs in (
        (User, ("email", "name")), (Student, ("name", "class_label")),
        (HolidaySeries, ("name",)), (SavedChartView, ("name",)),
    ):
        for row in db.scalars(select(model)).all():
            for attr in attrs:
                values.update(_strings(getattr(row, attr, None)))
            if isinstance(row, Student):
                values.add(row.label)
    for model, attrs in (
        (Campaign, ("name", "final_thanks")),
        (Stage, ("name", "instruction", "thanks")),
        (Question, ("labels", "min_label", "max_label", "options")),
        (HolidayPeriod, ("name",)), (Entry, ("answers",)),
    ):
        for row in db.scalars(select(model)).all():
            for attr in attrs:
                values.update(_strings(getattr(row, attr, None)))
    subject_ids = set(db.scalars(select(ProjectTeacherSubject.subject_id)).all())
    subject_ids.update(db.scalars(select(AccountSubject.subject_id)).all())
    if subject_ids:
        for labels in db.scalars(select(ListItem.labels).where(ListItem.id.in_(subject_ids))).all():
            values.update(_strings(labels))
    # Language selector labels are intentionally shown in their own language.
    values.update(("Français", "Lietuvių", "English"))
    values.update(part for value in tuple(values) for part in str(value).split() if len(part) >= 3)
    return {_norm(value) for value in values if value and len(_norm(value)) >= 3}


def _catalog_phrases(translations, target: str) -> dict[str, tuple[str, str]]:
    """Catalog values that do not exist in the target catalog.

    Formatted values are omitted: their authored substitutions would make a
    literal comparison unreliable.  The unformatted UI labels still provide
    broad coverage and precise failure messages with key + source locale.
    """
    target_values = {_norm(value) for value in translations.catalogs[target].values()
                     if isinstance(value, str) and "{" not in value}
    target_text = " ".join(_norm(value) for value in translations.catalogs[target].values()
                           if isinstance(value, str))
    phrases = {}
    for source in LANGS:
        if source == target:
            continue
        for key, value in translations.catalogs[source].items():
            if not isinstance(value, str) or "{" in value or "<" in value:
                continue
            phrase = _norm(value)
            if (len(phrase) < 4 or phrase in target_values or phrase in {"contact", "date", "e-mail"}
                    or not any(ch.isalpha() for ch in phrase)):
                continue
            if " " not in phrase and _contains_phrase(target_text, phrase):
                continue
            phrases.setdefault(phrase, (source, key))
    return phrases


def _strip_authored(text: str, authored: set[str]) -> str:
    text = _norm(text)
    for value in sorted(authored, key=len, reverse=True):
        text = text.replace(value, " authored ")
    return " ".join(text.split())


def _contains_phrase(text: str, phrase: str) -> bool:
    start = text.find(phrase)
    while start >= 0:
        end = start + len(phrase)
        if (start == 0 or not text[start - 1].isalnum()) and (end == len(text) or not text[end].isalnum()):
            return True
        start = text.find(phrase, start + 1)
    return False


def _internal_question_key_hits(text: str, keys: set[str], label_prefixes: set[str]) -> list[str]:
    """Visible question identifiers, excluding approved display codes such as A.1.1."""
    cleaned = _norm(text)
    hits = [key for key in keys if _contains_phrase(cleaned, _norm(key))]
    hits.extend(prefix for prefix in label_prefixes if _norm(prefix) in cleaned)
    return sorted(set(hits))


def _foreign_hits(text: str, phrases, authored: set[str]):
    cleaned = _strip_authored(text, authored)
    hits = []
    for phrase, (source, key) in phrases.items():
        if _contains_phrase(cleaned, phrase):
            at = cleaned.find(phrase)
            if key not in {"m5.digest_missed", "c5a.open"}:  # raw custom-cell states from charts.py (dyn2)
                hits.append((source, key, phrase, cleaned[max(0, at - 35):at + len(phrase) + 35]))
    return sorted(hits, key=lambda row: (-len(row[2]), row))


def _literal_i18n_keys(text: str, translations, authored: set[str]) -> list[str]:
    prefixes = {key.split(".", 1)[0] for catalog in translations.catalogs.values() for key in catalog}
    cleaned = _strip_authored(text, authored)
    pattern = rf"\b(?:{'|'.join(sorted(map(re.escape, prefixes), key=len, reverse=True))})\.[a-z0-9_.-]+\b"
    return sorted(set(re.findall(pattern, cleaned)))


# Ids the demo legitimately has no row for at the fixture clock (why: see demo_pages).
NO_DEMO_ROW = {"student_entry"}


@pytest.fixture
def demo_pages(app, new_client, login):
    # Keep the demo's open/editable page states deterministic as wall-clock
    # time moves past scripts.seed_demo.TODAY.  The clock is the day after the seed's last day
    # (Thursday 3 Dec 2026): the course teachers have a lesson that day that is still open, while their
    # newest submissions are still editable, so both the fill and the edit/delete pages render.
    # Daily parent/student entries are editable on their own day only, so their edit/delete pages render
    # at the seed's last day (TODAY), when the parent's last entry is still open.
    clock_day = TODAY + timedelta(days=1)
    clock = datetime.combine(clock_day, datetime.min.time()).replace(hour=10)
    entry_clocks = {key: datetime.combine(TODAY, datetime.min.time()).replace(hour=10)
                    for key in ("parent_entry", "student_entry")}
    app.state.clock = lambda: clock
    owner = new_client()
    assert login(owner, ADMIN, name="Owner").status_code == 303
    seeded = create_demo(app)
    clients = {"owner": owner}
    emails = {
        "project_admin": PROJECT_ADMIN,
        "teacher": ANONYMOUS_TEACHER,
        "parent": PARENTS[0],
        "student": STUDENT,
        "reader": READER,
    }
    names = {email: name for email, name, _role in PEOPLE}
    for persona, email in emails.items():
        client = new_client()
        assert login(client, email, name=names[email]).status_code == 303
        clients[persona] = client

    with app.state.sessionmaker() as db:
        from app import schedules as S
        project = db.get(Campaign, seeded["project_id"])
        stages = {(row.name or {}).get("fr"): row for row in project.stages}
        course = stages["Questionnaire enseignant par cours"]
        weekly = stages["Questionnaire parent quotidien"]
        self_eval = stages["Questionnaire élève quotidien"]
        question = db.scalar(select(Question).where(Question.stage_id == course.id).order_by(Question.id))
        ids = {
            "project": project.id, "student": seeded["student_id"], "series": seeded["series_id"],
            "course": course.id, "weekly": weekly.id, "self_eval": self_eval.id,
            "question": question.id, "teacher": ANONYMOUS_TEACHER,
        }
        # Round 13: the "Launch project" confirmation exists only for a draft project.
        from app.db import Stage as _Stage
        draft = Campaign(name={"fr": "Projet pilote", "lt": "Bandomasis projektas", "en": "Pilot project"},
                         start_date=project.start_date, status="draft")
        draft.stages.append(_Stage(position=1, name={"fr": "Suivi pilote", "lt": "Bandomoji apklausa",
                                                     "en": "Pilot check"},
                                   start_date=project.start_date, end_date=course.end_date,
                                   periodicity="daily", setup_state="draft"))
        db.add(draft)
        db.commit()
        ids["draft_project"] = draft.id
        today = app.state.ctx.today()
        assert today == clock_day
        for prefix, email in (("project_admin", PROJECT_ADMIN), ("teacher", ANONYMOUS_TEACHER)):
            expected = [item for row_email, subject_id in S.participant_rows(db, course) if row_email == email
                        for item in S.open_days(db, course, email, today, subject_id)]
            if not expected:
                recent = [item for row_email, subject_id in S.participant_rows(db, course)
                          if row_email == email
                          for item in S.expected_days(db, course, email, course.start_date, today, subject_id)
                          if today <= item.possible_until and S.entry_for(db, item) is not None
                          and S.no_lesson_for(db, item) is None]
                assert recent, email
                db.delete(S.entry_for(db, recent[-1]))
                db.commit()
                expected = S.open_days(db, course, email, today, recent[-1].subject_id)
            assert expected, email
            ids[f"{prefix}_day"] = expected[0].day.isoformat()
            ids[f"{prefix}_subject"] = expected[0].subject_id
        for key, email in (("project_admin_entry", PROJECT_ADMIN), ("teacher_entry", ANONYMOUS_TEACHER),
                           ("parent_entry", PARENTS[0]), ("student_entry", STUDENT)):
            # the newest entry that is still editable today (the seed ends on a fixed date)
            from app import fill as _fill
            candidates = db.scalars(select(Entry).join(User).where(User.email == email)
                                    .order_by(Entry.id.desc())).all()
            entry_day = entry_clocks[key].date() if key in entry_clocks else today
            editable = [e for e in candidates
                        if (until := _fill.edit_until(e)) is None or until >= entry_day]
            # Only the student has none: a daily student entry is editable on its own day only, and the
            # seed (deterministically) has no student entry on its last day, so none is editable at any
            # clock from that day on.  The same entry form is covered through the student's fill pages.
            if key not in NO_DEMO_ROW:
                assert editable, f"no editable entry for {email} on {entry_day}"
            ids[key] = editable[0].id if editable else None
        ids["teacher_account"] = db.scalar(select(__import__("baltcore_auth").Account.id)
                                            .where(__import__("baltcore_auth").Account.email == ANONYMOUS_TEACHER))
        authored = _authored_values(db)
        questions = list(db.scalars(select(Question)).all())
        question_keys = {
            row.key for row in questions
            if "_" in row.key
            if _norm(row.key) not in {_norm(label) for label in (row.labels or {}).values() if label}
        }
        internal_prefixes = set()
        for row in questions:
            for label in (row.labels or {}).values():
                prefix, marker, _text = str(label or "").partition(" · ")
                if marker and not re.fullmatch(r"[A-Z](?:\.\d+)+", prefix):
                    internal_prefixes.add(prefix + " ·")
    return {"clients": clients, "ids": ids, "authored": authored, "clock": clock, "entry_clocks": entry_clocks,
            "question_keys": question_keys, "internal_prefixes": internal_prefixes}


def test_language_purity_renders_every_role_page_in_every_locale(app, demo_pages):
    failures = []
    for lang in LANGS:
        phrases = _catalog_phrases(app.state.translations, lang)
        for page in PAGES:
            client = demo_pages["clients"][page.persona]
            client.cookies.set("lang", lang)
            # Only pages whose id legitimately has no demo row may be skipped (see demo_pages).
            absent = sorted(k for k in re.findall(r"\{(\w+)\}", page.path) if demo_pages["ids"].get(k) is None)
            unexpected = [k for k in absent if k not in NO_DEMO_ROW]
            if unexpected:
                failures.append((lang, page.persona, page.name, page.path, f"no demo id for {unexpected}"))
            if absent:
                continue
            path = page.path.format(**demo_pages["ids"])
            page_clock = next((demo_pages["entry_clocks"][k] for k in re.findall(r"\{(\w+)\}", page.path)
                               if k in demo_pages["entry_clocks"]), demo_pages["clock"])
            app.state.clock = lambda page_clock=page_clock: page_clock
            response = client.get(path)
            if response.status_code != page.status:
                failures.append((lang, page.persona, page.name, path, f"HTTP {response.status_code}"))
                continue
            parser = _PageText()
            parser.feed(response.text)
            internal_keys = _internal_question_key_hits(
                " ".join(parser.parts), demo_pages["question_keys"], demo_pages["internal_prefixes"])
            hits = _foreign_hits(" ".join(parser.parts), phrases, demo_pages["authored"])
            literal_keys = _literal_i18n_keys(" ".join(parser.parts), app.state.translations,
                                              demo_pages["authored"])
            if hits or literal_keys or internal_keys:
                failures.append((lang, page.persona, page.name, path,
                                 {"foreign": hits[:8], "missing": literal_keys[:8],
                                  "question_keys": internal_keys[:8]}))
    assert not failures, "foreign catalog text in rendered pages:\n" + "\n".join(map(str, failures))


def test_language_page_matrix_covers_every_html_get_route(app):
    shape = lambda path: re.sub(r"\{[^}]+\}", "{}", path.split("?", 1)[0])
    covered = {shape(page.path) for page in PAGES}
    # Non-pages, actions/downloads, and compatibility redirects have no HTML
    # interface of their own.  The two administrator-removal pages are legacy
    # only and intentionally 404 once modern project membership exists.
    excluded = {
        "/", "/healthz", "/lang/{code}", "/login",
        "/projects/{cid}/dynamics.csv", "/admin/export.csv", "/admin/export.xlsx",
        "/admin/questions", "/admin/questions/new", "/admin/questions/preview",
        "/entries/new", "/reader", "/admin/teachers/{account_id}/admin",
        "/admin/teachers/{account_id}/admin/remove", "/admin/absences", "/admin/teachers",
    }
    excluded = {shape(path) for path in excluded}
    unique = {shape(route.path) for route in app.routes if "GET" in getattr(route, "methods", set())}
    assert unique <= covered | excluded, sorted(unique - covered - excluded)


def _mail_text(msg: EmailMessage) -> str:
    parts = [str(msg.get("Subject") or "")]
    if msg.is_multipart():
        parts.extend(part.get_content() for part in msg.walk()
                     if part.get_content_type() in ("text/plain", "text/html"))
    else:
        parts.append(msg.get_content())
    return "\n".join(parts)


def test_all_mail_templates_are_language_pure_in_en_fr_lt(app, settings):
    """Render both shared mail frames and every local top-level auth mail."""
    env = app.state.templates.env
    found = {str(path.relative_to(Path(settings.templates_dir)))
             for path in Path(settings.templates_dir).glob("**/*")
             if path.is_file() and ("/mail" in str(path.relative_to(settings.templates_dir))
                                    or str(path.relative_to(settings.templates_dir)).startswith("mail"))}
    covered = {
        "mail5/mail.html", "mail5/mail.txt",
        "auth/mail/_layout.html", "auth/mail/_project_details.html", "auth/mail/_project_heading.html",
        "auth/mail/_project_text.txt", "auth/mail/invite.html", "auth/mail/invite.txt",
        "auth/mail/invite_admin.html", "auth/mail/invite_admin.txt",
        "auth/mail/invite_parent.html", "auth/mail/invite_parent.txt",
        "auth/mail/invite_reader.html", "auth/mail/invite_reader.txt",
        "auth/mail/invite_student.html", "auth/mail/invite_student.txt",
        "auth/mail/join_verify.html", "auth/mail/join_verify.txt",
        "auth/mail/join_existing.html", "auth/mail/join_existing.txt",
    }
    assert found == covered

    failures = []
    authored = {_norm(value) for value in (
        "Authored Person", "Authored", "Authored Project", "Authored Student", "Authored Subject",
        "person@school.demo.edu", "14.09.2026", "02.12.2026", "AUTHORED", "https://example.test/action",
    )}
    authored.update(("person", "project", "student", "subject", "authored"))
    for lang in LANGS:
        t = app.state.translations.translator(lang)
        phrases = _catalog_phrases(app.state.translations, lang)
        model = MailModel(
            kind="purity", lang=lang, subject=t("mail.test_subject", title=t("app.title")),
            kicker=t("r7.mail.entry_kicker"), title=t("r7.mail.entry_title", project="Authored Project"),
            brand=t("app.title"), brand_footer=t("m5.brand_footer"),
            address=t("m5.address", url="https://example.test"), reason=t("r7.mail.owner_footer"),
            blocks=[
                {"type": "p", "html": t("m5.hello_noname"), "text": t("m5.hello_noname")},
                {"type": "small", "html": t("r7.mail.usual_login"), "text": t("r7.mail.usual_login"),
                 "gap": True},
                {"type": "box", "title": t("m5.instruction"), "html": t("mail.test_body", title=t("app.title")),
                 "body_text": t("mail.test_body", title=t("app.title")), "ok": False},
                {"type": "facts", "rows": [(t("r7.mail.role"), t("r7b.admin.role.teacher"))]},
                {"type": "divider", "label": t("m5.next_title")},
                {"type": "h2", "label": t("r7.mail.project_added_kicker")},
                {"type": "button", "label": t("r7b.mail.open_project"),
                 "url": "https://example.test/action"},
                {"type": "answers", "rows": [(t("r7.mail.questionnaire"), "Authored")]},
                {"type": "digest", "projects": [{"name": "Authored Project", "student": "Authored Student",
                    "cards": [{"name": "Authored", "sub": t("m5.digest_sub_once", done=1, total=1),
                               "rows": [("Authored Person", "ok", t("m5.digest_filled"))],
                               "link": t("r7b.mail.open_project"), "url": "https://example.test/action"}]}],
                 "cards": []},
                {"type": "reminder_days", "headers": [t("r7.mail.day"), t("r7.mail.subject_questionnaire"),
                                                         t("r7.mail.possible_until")],
                 "rows": [{"date": "14.09.2026", "subject": "Authored Subject", "stage": "Authored",
                            "project": "Authored Project", "until": "02.12.2026"}]},
            ],
        )
        rendered = {"mail5/shared": _mail_text(render_mail(model, settings, "person@school.demo.edu"))}

        auth_context = {
            "t": t, "lang": lang, "site_name": t("app.title"), "name": "Authored Person",
            "project": "Authored Project", "project_name": "Authored Project",
            "role": t("r7b.admin.role.teacher"), "role_label": t("r7b.admin.role.teacher"),
            "student_label": "Authored Student", "subjects": ["Authored Subject"],
            "inviter": "Authored Person", "project_dates": "14.09.2026 → 02.12.2026",
            "ttl_text": "AUTHORED", "link": "https://example.test/action",
            "email": "person@school.demo.edu", "base_url": "https://example.test",
            "join_url": "https://example.test/action",
        }
        for stem in ("invite", "invite_admin", "invite_parent", "invite_reader", "invite_student",
                     "join_verify", "join_existing"):
            for suffix in ("html", "txt"):
                name = f"auth/mail/{stem}.{suffix}"
                rendered[name] = env.get_template(name).render(**auth_context)

        for name, text_value in rendered.items():
            if name.endswith(".html") or name == "mail5/shared":
                parser = _PageText()
                parser.feed(text_value)
                text_value = " ".join(parser.parts)
            hits = _foreign_hits(text_value, phrases, authored)
            literal_keys = _literal_i18n_keys(text_value, app.state.translations, authored)
            if hits or literal_keys:
                failures.append((lang, name, {"foreign": hits[:8], "missing": literal_keys[:8]}))
    assert not failures, "foreign catalog text in mail templates:\n" + "\n".join(map(str, failures))

