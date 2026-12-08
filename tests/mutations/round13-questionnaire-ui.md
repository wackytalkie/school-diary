# Round 13 questionnaire UI mutation evidence

Observed locally on 2026-12-08 with `python -m pytest -q -p no:cacheprovider tests/test_r13_q9_launch.py
tests/test_r13_q9_list.py` (round C also `tests/test_r13_save_flash.py`). Mutations were applied by hand in three
rounds, then removed. To rerun: apply one line of the table, run the named test, restore.

| Round | Mutation | Red test | Observed |
|---|---|---|---|
| A | `_status_view`: status from `lifecycle10.questionnaire_status` (old rule, answers count) | `test_answers_do_not_change_the_status` | `Active` instead of `Draft` |
| A | `editor_section.html` side box: old Draft / Ready words | `test_side_box_shows_the_launched_status_on_every_tab` (en, fr, lt), `test_review_tab_launches_…` | `Ready` instead of `Active` |
| A | `q9.css`: `white-space:nowrap` back on `.q10-q-title` | `test_name_cell_css_lets_text_wrap` | `nowrap` found |
| B | `_launch`: launches without `lifecycle13.launch` | `test_launch_is_refused_…`, `test_wizard_step_5_uses_the_same_rules` | 303 instead of 422 |
| B | wizard step 5: "Keep as draft" writes `setup_state = "draft"` (old code) | `test_keep_as_draft_is_confirmed_and_never_takes_…` | launched questionnaire became `draft` |
| B | `stage_launch`: no `_ensure_stage_editable` | `test_archived_or_cancelled_has_no_launch_control` | 303 instead of 403 |
| C | `_launch`: no project-dates guard | `test_a_project_without_dates_is_not_launched` | 303 instead of 422 |
| C | `stage_launch`: redirect without `_saved` | `test_review_tab_launches_…`, `test_keep_as_draft_…`, `test_every_save_form_leaves_the_confirmation` | no "Saved at 11:30" |
| C | `_launch.html`: only the first problem listed | `test_review_tab_lists_what_is_missing_…` | `No respondents yet` missing |
| C | `overview.html`: counts always singular | `test_header_count_plurals` (fr, lt), `test_lithuanian_genitive_plural` | `2 actif`, `10 vykdomas` |
| C | `overview.html`: scheduled badge `accent` (old colour) | `test_badges_rows_and_header_counts` | `accent` instead of `neutral` |

## Not observed

- `test_long_name_and_badge_stay_inside_their_column` (browser, 1280 and 390, en and fr) was **skipped** locally:
  Playwright is not installed. It has been seen neither green nor red; the browser CI job runs it.
- `test_launch_needs_the_csrf_token_and_a_project_admin` was not mutated.
