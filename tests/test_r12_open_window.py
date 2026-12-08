"""Speed fix (prod 2026-12-07: a lesson page took 2.6 s).

The respondent nav ("Today (N)") and the Today page scanned every scheduled day
since the project start, with several queries per day, and the nav was built
twice per page.  They now look only at days whose catch-up window is still open
and build the nav once.  The window must select exactly the days the full scan
would keep.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from app import schedules as S
from app.db import NoLesson
from tests.helpers_user5 import client_for
from tests.test_round7_user import TEACHER, custom_world  # noqa: F401


def _full_scan(db, stage, email, today, subject_id):
    return [e.day for e in S.expected_days(db, stage, email, stage.start_date, today, subject_id)
            if today <= e.possible_until]


@pytest.mark.parametrize("late_days", [0, 1, 3, 7])
def test_open_window_matches_full_scan_for_every_day_and_catch_up_length(custom_world, db, late_days):
    stage, subject = custom_world["stage"], custom_world["subject"]
    stage.start_date, stage.end_date, stage.late_days = date(2027, 2, 1), date(2027, 3, 31), late_days
    # a no-lesson day stretches the window of the days before it
    db.add(NoLesson(stage_id=stage.id, email=TEACHER, day=date(2027, 2, 23), subject_id=subject.id,
                    created_at=datetime(2027, 2, 23)))
    db.flush()
    day = date(2027, 2, 1)
    while day <= date(2027, 3, 12):
        window = [e.day for e in S.open_window_days(db, stage, TEACHER, day, subject.id)]
        assert window == _full_scan(db, stage, TEACHER, day, subject.id), (late_days, day)
        assert S.earliest_open_day(db, stage, TEACHER, day, subject.id) >= day - timedelta(days=late_days * 3 + 6)
        day += timedelta(days=1)


def test_today_page_builds_the_nav_once_and_does_not_scan_the_whole_project(
        custom_world, db, new_client, login, app, monkeypatch):
    stage = custom_world["stage"]
    stage.start_date = date(2026, 9, 1)            # long-running project, like production
    db.commit()
    teacher = client_for(new_client, login, TEACHER)
    from app import nav
    calls, scanned = [], []
    original_nav, original_expected = nav.nav_context, S.expected_days

    def counting_nav(*args, **kwargs):
        calls.append(1)
        return original_nav(*args, **kwargs)

    def recording_expected(db_, stage_, email, start, end, *args, **kwargs):
        scanned.append((end - start).days)
        return original_expected(db_, stage_, email, start, end, *args, **kwargs)

    monkeypatch.setattr(nav, "nav_context", counting_nav)
    monkeypatch.setattr(S, "expected_days", recording_expected)
    page = teacher.get(f"/fill?project={stage.campaign_id}")
    assert page.status_code == 200
    assert len(calls) == 1
    assert scanned and max(scanned) <= 14
