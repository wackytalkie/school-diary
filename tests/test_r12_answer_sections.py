"""Round 12: a submission's full answer list is grouped by category.

Production 2026-12-07: "Read all 36 answers" opened one flat list of every
answer.  Each category is now a collapsed block with its answer count; the
answers before the first category (date, lesson time, subject) stay on top.
"""
from __future__ import annotations

import re
from datetime import date, datetime

from app.db import Entry
from app.entryviews import answer_sections
from tests.test_fix10_resp import _second_section
from tests.test_round9_respondents import respondent_project  # noqa: F401


def test_answer_sections_split_loose_answers_and_count_each_category():
    items = [
        {"kind": "answer", "label": "Observation date", "value": "Mon 7 Dec"},
        {"kind": "category", "label": "A · Learning", "value": ""},
        {"kind": "group", "label": "A.1 · Attention", "value": ""},
        {"kind": "answer", "label": "A.1.1", "value": "2"},
        {"kind": "answer", "label": "A.1.2", "value": "3"},
        {"kind": "category", "label": "B · Health", "value": ""},
        {"kind": "answer", "label": "B.1", "value": "1"},
    ]
    grouped = answer_sections(items)
    assert [i["label"] for i in grouped["loose"]] == ["Observation date"]
    assert [(s["label"], s["count"]) for s in grouped["sections"]] == [("A · Learning", 2), ("B · Health", 1)]
    assert [i["label"] for i in grouped["sections"][0]["items"]] == ["A.1 · Attention", "A.1.1", "A.1.2"]


def test_my_submissions_show_each_category_as_a_collapsed_block(respondent_project, db):
    client, user, project, stage = respondent_project
    _second_section(db, project, stage, n=2)
    db.add(Entry(user_id=user.id, stage_id=stage.id, period_key="2026-12-03", observed_on=date(2026, 12, 3),
                 author_role="parent",
                 answers={"r9_ready": True, "r9_note": "Fine", "fx_q0": True, "fx_q1": False},
                 created_at=datetime(2026, 12, 3, 8), updated_at=datetime(2026, 12, 3, 8)))
    db.commit()
    client.cookies.set("lang", "en")
    page = client.get("/entries")
    assert page.status_code == 200
    blocks = re.findall(r'<details class="r12-answer-section"><summary><span>([^<]+)</span><small>([^<]+)</small>',
                        page.text)
    assert blocks == [("A · Learning", "2 answers"), ("B · Health", "2 answers")]
    assert '<details class="r12-answer-section" open' not in page.text      # collapsed by default
    assert "Read all 4 answers" in page.text


def _entry(db, user, stage):
    row = Entry(user_id=user.id, stage_id=stage.id, period_key="2026-12-03", observed_on=date(2026, 12, 3),
                author_role="parent",
                answers={"r9_ready": True, "r9_note": "Fine", "fx_q0": True, "fx_q1": False},
                created_at=datetime(2026, 12, 3, 8), updated_at=datetime(2026, 12, 3, 8))
    db.add(row)
    db.commit()
    return row


def _blocks(html):
    return re.findall(r'<details class="r12-answer-section"><summary><span>([^<]+)</span><small>([^<]+)</small>', html)


def test_single_submission_page_groups_answers(respondent_project, db):
    client, user, project, stage = respondent_project
    _second_section(db, project, stage, n=2)
    entry = _entry(db, user, stage)
    client.cookies.set("lang", "en")
    page = client.get(f"/entries/{entry.id}/view")
    assert page.status_code == 200
    assert _blocks(page.text) == [("A · Learning", "2 answers"), ("B · Health", "2 answers")]


def test_admin_submissions_group_answers(respondent_project, db, admin):
    _client, user, project, stage = respondent_project
    _second_section(db, project, stage, n=2)
    _entry(db, user, stage)
    admin.cookies.set("lang", "en")
    page = admin.get(f"/admin?project={project.id}&range=all")
    assert page.status_code == 200
    assert _blocks(page.text) == [("A · Learning", "2 answers"), ("B · Health", "2 answers")]
    assert 'class="a9-answer-list"' not in page.text
