"""Round 16 (w4): Activity log behaviour - access, scope, filters, paging, CSV export, Archive, nav, languages.

Uses the seeded mockup data set of test_r16_journal_screen (26 events, 9 Nov - 9 Dec 2026, today = 9 Dec).

Mutation evidence (observed 2026-12-09, each mutation alone, __pycache__ removed and ``python -B`` on every run;
baseline 19 passed before and after). To rerun: apply one line, run the named test(s), restore.

| Mutation (file: change) | Red test(s) | Observed |
|---|---|---|
| M1 routes_audit16 `_filters`: `project == "none"` allowed for a project admin | project_admin_never_sees... | `[] == [1026, ...]` |
| M2 routes_audit16 `_filters`: `person == "system"` allowed for a project admin | project_admin_never_sees... | `[] == [1026, ...]` |
| M3 routes_audit16: `OWNER_ONLY_GROUPS = ()` | screen admin page; project_admin_never_sees... | select options differ |
| M4 routes_audit16: `"projects": ("projects",)` | test_filters | `[1009, 1006] == [1013, 1009, 1006]` |
| M5 audit.query: `result == str(filters["result"])` | test_filters; csv_export_is_the_whole... | `[] == [1023, 1007, 1006]` |
| M6 audit.query: person = actor only | test_filters | `[] == [1003]` |
| M7 audit.query: `without_project` ignored | test_filters | all events instead of project-less |
| M8 routes_audit16 archive: no owner check | only_owner_and_project_admins... | `200 == 403` |
| M9 routes_audit16 archive: serves a path not in the listing | archive_download_serves_only_listed... | FileNotFoundError (served) |
| M10 routes_audit16 CSV: export not recorded | csv_export_is_the_whole... | `0 == 1` |
| M11 routes_audit16 CSV: first batch only | csv_export_reads_every_batch | 7 rows instead of 26 |
| M12 routes_audit16: e-mail not wrapped | email_addresses_never_break_inside | `assert None` |
| M13 nav.py: no owner Activity log tab | screen owner page | tabs end at Global settings |
| M14 _nav7.html: no tab when the row has no Projects item | screen admin page | `[] == ['Activity log']` |
| M15 routes_audit16: `?open=` ignored | screen owner page; screen 390 page | row 1026 not open |
| M16 routes_audit16: no Today/Yesterday headings | screen owner page | `Wednesday 9 December` |
| M17 routes_audit16: page past the end not clamped | paging_by_20_newest_first | `[] == [1006, ...]` |
| M18 routes_audit16: denied events use the done phrase | page_2_detail_texts; french_and_lithuanian... | `Changed project settings` |
| M19 r9r17j_fr.json: one key removed | french_and_lithuanian... | `r9r17j.d.reference` on the page |
| M20 routes_audit16: "What changed" lines unsorted | screen owner page | event 1026 facts differ |
| M21 routes_audit16: UTC day bounds instead of Vilnius | periods_are_vilnius_days | `1022 == 1027` |
| M22 routes_audit16: export stamped with the wall clock | csv_export_is_the_whole... | export not in "Today" |
| OLD CODE: app/main.py, nav.py, _nav7.html, audit.py at w1's commit | all 19 tests of both files | 19 failed |

M11 and M21 first survived (27 rows fit one 200-row batch; no seeded event between 22:00 and 24:00 UTC);
test_csv_export_reads_every_batch and test_periods_are_vilnius_days were added for them and then went red.
"""
from __future__ import annotations

import csv
import io
import re

from sqlalchemy import select

from app import audit
from app.db import AuditEvent
from tests.test_r16_journal_screen import (ARCHIVES, CAMILLE, OWNER, ROBIN, _model, _seed_archives, journal,  # noqa: F401
                                           page_model, settings)

ALL_IDS = [1026, 1025, 1024, 1023, 1022, 1021, 1020, 1019, 1018, 1017, 1016, 1015, 1014, 1013, 1012, 1011, 1010,
           1009, 1008, 1007, 1006, 1005, 1004, 1003, 1002, 1001]
PROJECTLESS = [1024, 1023, 1022, 1016, 1013, 1007, 1005, 1002, 1001]
PROJECT_2 = [1009, 1006, 1003]


def _ids(client, **params):
    model, _ = _model(client, **params)
    return list(model["events"])


# --------------------------------------------------------------------------- access

def test_only_owner_and_project_admins_get_the_screen(journal, new_client):
    for url in ("/admin/activity", "/admin/activity.csv", "/admin/activity/archive?month=2025-11"):
        assert journal["alice"].get(url).status_code == 403, url          # teacher, not an admin
        assert new_client().get(url).status_code == 303, url              # anonymous -> sign-in
    assert journal["camille"].get("/admin/activity/archive?month=2025-11").status_code == 403


def test_project_admin_never_sees_other_projects_or_projectless_events_even_by_url(journal):
    mine = [1026, 1025, 1021, 1020, 1019, 1018, 1017, 1015, 1014, 1012, 1011, 1010, 1008, 1004]
    camille = journal["camille"]
    assert _ids(camille) == mine
    # Values that would widen the scope are ignored (back to "All my projects" / everyone / all groups).
    assert _ids(camille, project="2") == mine
    assert _ids(camille, project="none") == mine
    assert _ids(camille, person="system") == mine
    assert _ids(camille, group="authentication") == mine
    assert _ids(camille, group="system") == mine
    model, html = _model(camille, range="last365")
    for ev_id in PROJECTLESS + PROJECT_2:
        assert f'id="event-{ev_id}"' not in html
    assert "203.0.113.24" not in html and "Kim Teacher" not in html
    # Her CSV holds the same 14 events, nothing else.
    rows = list(csv.reader(io.StringIO(camille.get("/admin/activity.csv").content.decode("utf-8-sig"))))
    assert [int(r[0]) for r in rows[1:]] == mine


# --------------------------------------------------------------------------- filters and paging

def test_filters(journal):
    owner = journal["owner"]
    assert _ids(owner, range="last365", project="none") == PROJECTLESS
    assert _ids(owner, range="last365", project="2") == PROJECT_2
    assert _ids(owner, range="last365", failures="1") == [1023, 1007, 1006]
    # "Projects and settings" covers both w1 groups (projects + settings).
    assert _ids(owner, range="last365", group="projects") == [1013, 1009, 1006]
    assert _ids(owner, range="last365", group="authentication") == [1024, 1023, 1016, 1005, 1002]
    assert _ids(owner, range="last365", person="system") == [1022, 1007, 1001]
    # A person is who acted or who the event is about: Kim never acted, she was removed (1003).
    assert _ids(owner, range="last365", person="kim.teacher@example.org") == [1003]
    assert _ids(owner, range="last365", person=CAMILLE) == [1026, 1020, 1017, 1016, 1011, 1010, 1006, 1004]
    assert _ids(owner, range="today") == [1026, 1025, 1024, 1023, 1022]
    model, _ = _model(owner, range="last7")                      # 3-9 Dec local: 22 events, 20 on page 1
    assert model["count"] == "22 events"
    assert list(model["events"]) == ALL_IDS[:20]
    assert _ids(owner, range="last7", page="2") == [1006, 1005]  # 1005 = 3 Dec 08:30 Vilnius
    # Custom dates are local Vilnius days: 1002 (30 Nov 20:15 local) is in, 1001 (29 Nov) is out.
    assert _ids(owner, range="custom", date_from="2026-11-30", date_to="2026-12-01") == [1003, 1002]
    model, _ = _model(owner, range="custom", date_from="2026-11-30", date_to="2026-12-01")
    assert model["summary"].startswith("Custom dates (30 Nov–1 Dec 2026)")
    # Last 30 days starts on 10 Nov: everything seeded (29 Nov onwards) is inside.
    assert _ids(owner, page="2") == ALL_IDS[20:]


def test_paging_by_20_newest_first(journal):
    model, _ = _model(journal["owner"], page="2")
    assert list(model["events"]) == [1006, 1005, 1004, 1003, 1002, 1001]
    assert model["pager"] == ["‹ Newer", "Page 2 of 2 · events 21–26 of 26", "Older ›"]
    assert model["pager_links"] == [True, False, False]
    assert model["days"][-1] == ["Sunday 29 November", [1001]]
    assert model["count"] == "26 events"
    # A page past the end shows the last page instead of an empty list.
    model, _ = _model(journal["owner"], page="9")
    assert list(model["events"]) == [1006, 1005, 1004, 1003, 1002, 1001]


def test_page_2_detail_texts(journal):
    model, _ = _model(journal["owner"], page="2")
    ev = model["events"]
    assert (ev[1006]["title"], ev[1006]["sub"], ev[1006]["badge"]) == (
        "Tried to change project settings", "No admin rights here", ("rouge", "Refused"))
    assert ("Reason", "No admin rights here") in ev[1006]["facts"]
    assert (ev[1003]["title"], ev[1003]["sub"], ev[1003]["object_link"]) == ("Removed a member", "Teacher", False)
    assert (ev[1002]["title"], ev[1002]["sub"]) == ("Signed in", "Invitation link")
    assert (ev[1001]["who"], ev[1001]["who_sub"], ev[1001]["title"], ev[1001]["sub"]) == (
        "System", "App", "App started", "v9.16.0, 1 migration applied")
    assert (ev[1005]["title"], ev[1005]["sub"]) == ("Asked for a password reset", "")


# --------------------------------------------------------------------------- export

def test_csv_export_is_the_whole_filter_and_is_itself_audited(journal, db):
    response = journal["owner"].get("/admin/activity.csv", params={"range": "last365", "failures": "1"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.content.startswith("﻿".encode("utf-8"))
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert rows[0][:8] == ["id", "occurred_at_utc", "local_time", "actor_email", "actor_kind", "action", "group",
                           "event"]
    assert [r[0] for r in rows[1:]] == ["1023", "1007", "1006"]
    assert rows[1][1:3] == ["2026-12-09 06:55:48", "2026-12-09 08:55:48"]
    assert rows[1][7] == "Sign-in failed" and rows[1][15] == "203.0.113.24"
    db.expire_all()
    exported = db.scalars(select(AuditEvent).where(AuditEvent.action == "data.export_csv",
                                                   AuditEvent.actor_email == OWNER,
                                                   AuditEvent.id > 1026)).all()
    assert len(exported) == 1
    assert exported[0].meta["what"] == "activity_log" and exported[0].meta["rows"] == 3
    assert "Failures only" in exported[0].meta["filter"]
    # All pages, not the visible 20: the default filter exports every one of the 26 seeded events (+ the export).
    rows = list(csv.reader(io.StringIO(journal["owner"].get("/admin/activity.csv").content.decode("utf-8-sig"))))
    assert len(rows) - 1 == 27
    # The export now shows on the screen, as an export of the activity log.
    model, _ = _model(journal["owner"], range="today")
    newest = model["events"][max(model["events"])]
    assert (newest["title"], newest["sub"]) == ("Exported the activity log", "CSV, 27 rows")


def test_csv_export_reads_every_batch(journal, monkeypatch):
    """audit.query pages at most 200 rows; the export must keep asking until it has the whole filter."""
    from app import routes_audit16
    monkeypatch.setattr(routes_audit16, "EXPORT_BATCH", 7)
    rows = list(csv.reader(io.StringIO(journal["owner"].get("/admin/activity.csv").content.decode("utf-8-sig"))))
    assert [int(r[0]) for r in rows[1:]] == ALL_IDS


def test_periods_are_vilnius_days(journal, db):
    # 8 Dec 22:30 UTC is 9 Dec 00:30 in Vilnius: it belongs to "Today", not to 8 December.
    from datetime import datetime
    late = audit.record(db, "project.changed", actor_email=OWNER, object_type="project", object_id=1,
                        object_label="Follow-up diary", project_id=1, occurred_at=datetime(2026, 12, 8, 22, 30))
    db.commit()
    model, _ = _model(journal["owner"], range="today")
    assert list(model["events"])[-1] == late.id
    assert model["days"][0][0] == "Today · Wednesday 9 December"
    assert model["events"][late.id]["time"] == "00:30"
    assert late.id not in _ids(journal["owner"], range="custom", date_from="2026-12-08", date_to="2026-12-08")


def test_csv_neutralises_formula_cells(journal, db):
    audit.record(db, "project.changed", actor_email=OWNER, object_type="project", object_id=1,
                 object_label="=HYPERLINK(\"x\")", project_id=1, occurred_at=journal_now())
    db.commit()
    rows = list(csv.reader(io.StringIO(journal["owner"].get("/admin/activity.csv",
                                                             params={"range": "today"}).content.decode("utf-8-sig"))))
    label = next(r[11] for r in rows[1:] if r[11].endswith('HYPERLINK("x")'))
    assert not label.startswith("=")


def journal_now():
    from tests.test_r16_journal_screen import TODAY_UTC
    return TODAY_UTC


# --------------------------------------------------------------------------- archive

def test_archive_download_serves_only_listed_files_and_is_audited(journal, db, settings):
    owner = journal["owner"]
    _, html = _model(owner)
    assert 'href="/admin/activity/archive?month=2025-11"' in html
    response = owner.get("/admin/activity/archive", params={"month": "2025-11"})
    assert response.status_code == 200
    assert response.content == bytes(ARCHIVES[0][1])
    assert 'filename="audit-2025-11.jsonl.gz"' in response.headers["content-disposition"]
    db.expire_all()
    row = db.scalar(select(AuditEvent).where(AuditEvent.action == "data.export_archive"))
    assert row is not None and row.actor_email == OWNER and row.meta["month"] == "2025-11"
    assert audit.ACTION_GROUPS["data.export_archive"] == "exports"
    for bad in ("2025-12", "2025-13", "2025-1", "../../diary.db", "2025-11.jsonl.gz", ""):
        assert owner.get("/admin/activity/archive", params={"month": bad}).status_code == 404, bad
    assert owner.get("/admin/activity/archive").status_code == 404
    # A file in the folder that the listing does not return is never served.
    (audit.archive_dir(settings) / "audit-2024-01.json").write_bytes(b"x")
    assert owner.get("/admin/activity/archive", params={"month": "2024-01"}).status_code == 404


def test_archive_states_waiting_and_none(journal, settings):
    _seed_archives(settings, months=(("2025-12", 2048),), sent=False)
    model, _ = _model(journal["owner"])
    assert model["archive"]["rows"][0] == ["December 2025", "audit-2025-12.jsonl.gz · 2 KB",
                                           "Waiting for the off-site copy", "Download"]
    for path in audit.archive_dir(settings).iterdir():
        path.unlink()
    model, html = _model(journal["owner"])
    assert model["archive"]["rows"] == []
    assert "No archived months yet." in html


# --------------------------------------------------------------------------- nav and languages

def test_tab_is_global_only(journal):
    html = journal["owner"].get("/admin/projects").text
    assert re.search(r'<a href="/admin/activity" class="tab">Activity log</a>\s*</div>', html)
    # Inside a project the row holds the project's tabs, not the global Activity log tab.
    assert 'href="/admin/activity"' not in journal["camille"].get("/admin/projects/1").text
    assert 'href="/admin/activity"' not in journal["alice"].get("/fill").text


def test_french_and_lithuanian_pages_have_every_string(journal):
    owner = journal["owner"]
    expected = {"fr": ("Journal d’activité", "Questionnaire modifié", "Tentative de modification des paramètres",
                       "mercredi 9 décembre", "Heures de Vilnius"),
                "lt": ("Veiklos žurnalas", "Pakeistas klausimynas", "Bandyta pakeisti projekto nustatymus",
                       "gruodžio 9 d., trečiadienis", "Laikas – Vilniaus")}
    for lang, needles in expected.items():
        owner.cookies.set("lang", lang)
        for params in ({"open": "1026"}, {"page": "2"}, {"range": "last7", "person": ROBIN, "failures": "1"}):
            html = owner.get("/admin/activity", params=params).text
            assert "r9r17j." not in html, (lang, re.findall(r"r9r17j\.[\w.]+", html)[:5])
            page_model(html)
        html = owner.get("/admin/activity", params={"range": "last365"}).text + \
            owner.get("/admin/activity", params={"range": "last365", "page": "2"}).text
        for needle in needles:
            assert needle in html, (lang, needle)
    owner.cookies.set("lang", "en")


def test_email_addresses_never_break_inside(journal):
    _, html = _model(journal["owner"], open="1023")
    assert re.search(r'<dt>Account</dt><dd><span class="r16-email" title="dana.parent@example.org">'
                     r'dana.parent@example.org</span></dd>', html)
    assert '<span class="r16-email" title="robin.reader@example.org">' in html       # Member line of 1020
    css = (__import__("app.config", fromlist=["APP_DIR"]).APP_DIR / "static" / "r16-journal.css").read_text()
    rule = re.search(r"\.r16-email\{([^}]*)\}", css).group(1)
    assert "white-space:nowrap" in rule and "text-overflow:ellipsis" in rule
    assert '/static/r16-journal.css' in html


def test_each_view_logs_its_scope_and_counts(journal, caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="app.routes_audit16"):
        journal["camille"].get("/admin/activity")
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("activity log:"))
    assert f"viewer={CAMILLE}" in line and "scope=[1, 3]" in line and "shown=14 total=14" in line

