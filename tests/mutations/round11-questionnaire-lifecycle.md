# Round 11c questionnaire lifecycle mutation evidence

Observed locally on 2026-12-07 with `.venv/bin/python -m pytest -q -p no:cacheprovider`.

## Delete must not depend on dates

Mutation: restored the former `campaigns.delete_stage` guard which returned
`error.stage_started` when a non-draft project's questionnaire was current or finished.

Red test:

`tests/test_r11_questionnaire_archive.py::test_delete_started_draft_requires_confirmation_and_unlinks_questions`

Observed failure: the confirmed POST returned 403 instead of 303. The mutation was removed and the test passed.

## Archive must remove expected/completion work

Mutation: allowed archived stages back into `campaigns.live_stage_ids` and removed the archived-stage zero result
from `fill.respondent_totals` / `fill.stage_fill_totals`.

Red test:

`tests/test_r11_questionnaire_archive.py::test_archive_stops_collection_reminders_and_completion_but_keeps_history`

Observed failure: completion was `(0, 4)` instead of `(0, 0)`. The mutation was removed and the test passed.

## Old-code failure boundaries

The remaining Round-11 tests exercise routes, columns, archive metadata, tabs, restore, read-only state, localized
summary text, and responsive menu/card geometry that do not exist on the pre-Round-11 code. The browser geometry
tests are retained in the browser lane and skip locally when Chromium is unavailable.
