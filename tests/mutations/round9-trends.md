# Round 9 Trends mutation evidence

Observed 2026-12-04 on branch `r9-trends`. Each mutation was applied independently,
all `app/**/__pycache__` and `tests/**/__pycache__` directories were removed, and the
focused test was run with `PYTHONDONTWRITEBYTECODE=1` and Python `-B`. The source was
restored after every red run.

| Deliberate regression | Focused test and observed red |
|---|---|
| Force the admin guided-entry predicate to `False` | `test_default_trends_is_guided_and_within_the_declared_page_budget`: expected five view cards, got zero |
| Render the questionnaire picker with `open` after a request | `test_server_round_trip_closes_picker_and_preserves_multi_chart_layout`: closed picker markup absent |
| Restore the unsafe dateless `_project_end` behaviour and remove stage dates | `test_dateless_draft_project_opens_every_trends_lens_without_crashing`: `TypeError` while deriving the campaign schedule from `None` dates |
| Suppress reader-mode metadata rendering | `test_reader_charts_explain_sources_roles_answers_and_direction`: expected metadata for 12 cards, got zero |
| Suppress the next-page model | `test_explorer_has_a_lazy_script_and_a_working_no_js_next_page_link`: no `chart_page=2` no-JS link |
| Return no unrestorable saved items | `test_saved_analysis_lists_every_unrestorable_item_on_load`: explicit warning absent |
| Remove the dose direction rule | `test_dose_view_and_csv_keep_separate_units_and_direction_rule`: matched-role/period rule absent from the numbers detail |
| Add a mobile `position:absolute!important` override for the question tree | `test_mobile_question_picker_is_full_screen_and_has_apply_and_reset`: the full-screen fixed-position contract was no longer unique/effective |
| Disable full-selection normalisation | `test_selecting_every_option_equals_the_default_page`: at least one all-selected filter remained active |
| Restore cumulative page-two slicing (`charts[:limit]`) | `test_dynamics_renders_charts_in_pages_of_twelve`: page two rendered 24 cards instead of 12 |
| Reapply the overview lens preset on every filter-bar submission | `test_unchecking_no_subject_keeps_all_real_subjects`: the submitted result lost all three subject series |

Every command exited 1 with the named assertion or exception. A clean focused run and
the full-suite result are reported in the worker answer.
