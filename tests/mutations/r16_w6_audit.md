# Round 16 w6 (activity-log review fixes) mutation evidence

Observed locally on 2026-12-09 with
`python -m pytest -p no:cacheprovider -q -n 4 tests/test_r16_w6_audit.py tests/test_r16_audit_archive.py
tests/test_round7c_core_isolation.py tests/test_r16_audit_core.py tests/test_r16_audit_http.py
tests/test_r16_frequency_change.py tests/test_fix12_periodicity.py tests/test_r16_journal_screen.py`.
Mutations were applied by hand in four rounds (several independent ones per round, never two that hit the same
test), then removed. To rerun: apply one line, run the named test, restore. `__pycache__` was not deleted
between runs (deleting it needed an approval that was not available); every mutation changed the source's
size and mtime, so the interpreter recompiled it.

| Round | Finding | Mutation | Red test | Observed |
|---|---|---|---|---|
| A | 3 | `_record`: refused branch without `actor and` (anonymous refusals recorded) | `test_anonymous_post_with_project_query_records_nothing`, `test_anonymous_posts_never_write_the_activity_log` | one row written for `POST /join/no-such-token` (404) |
| A | 4 | `_only_last_seen` returns False (the last_seen touch counts as a change) | `test_stale_last_seen_on_a_refused_request_writes_one_denied_row` | a 403 recorded `ok` instead of `denied` |
| A | 19 | `_file_sha256`: cache never read | `test_archive_hash_is_cached_by_mtime_and_size` | archive opened again |
| A | 1 | `marker_digest`: `except FileExistsError` instead of `OSError` | `test_unreadable_marker_is_not_sent_on_the_screen_and_in_the_prune` | PermissionError raised |
| B | 5 | `run_due`: record even when nothing was attempted | `test_idle_scheduler_tick_writes_nothing` | `system.mail_run` row on an idle tick |
| B | 9 | `_frequency_choices`: all frequencies after the first answer | `test_editor_offers_the_frequency_after_answers`, `test_editor_refuses_other_changes_after_the_first_answer[weekly,custom]`, `test_wizard_step_one_follows_the_same_rule`, `test_editor_weekly_with_answers_offers_no_frequency`, `test_first_answer_locks_frequency_and_start_and_forged_posts_are_ignored` | 303 instead of 422, radios enabled |
| B | 1 | `offsite.sh`: new marker `chmod 600` | `test_offsite_verifies_audit_upload_before_marker_and_retries_bad_marker` | mode 384 (0600) instead of 420 (0644) |
| B | 17 | `migrate16`: `occurred_at` ALTER without DEFAULT | `test_migration_repairs_a_partly_built_table` | SQLite refuses NOT NULL column |
| B | 2 | Dockerfile: `audit_archive.py` not copied to `./scripts/` | `test_monthly_cron_line_uses_only_shipped_paths_and_its_archive_command_runs` | `/app/scripts/audit_archive.py is not in the image` |
| B | 11 | replay: after the body returns an empty body again instead of the server's receive | `test_unmapped_request_gets_the_original_receive_and_mapped_body_hands_back` | disconnect not passed on |
| B | 12 | middleware: `except ZeroDivisionError` around `_record` | `test_audit_failure_never_breaks_the_save` | RuntimeError reaches the user (500) |
| C | 6 | `_record`: `committed or status < 400` | `test_preview_and_editor_buttons_that_save_nothing_record_nothing`, `test_anonymous_post_with_project_query_records_nothing` | `ok` rows for non-saving POSTs |
| C | 7 | questionnaire snapshot without `questions` | `test_questionnaire_change_lists_schedule_respondents_and_question_labels` | no question labels in the diff |
| C | 8 | reader `entries.csv` does not call `record_export` | `test_reader_csv_and_admin_exports_record_rows_and_filter` | no `data.export_csv` row |
| C | 18 | `/admin/settings/test-mail` mapped to `settings.global_changed` | `test_test_mail_and_backup_password_and_member_invite_are_labelled_once_and_right` | wrong action |
| C | 1 | `offsite.sh` skip path: no `chmod 644` of an older marker | `test_offsite_verifies_audit_upload_before_marker_and_retries_bad_marker` | old 0600 marker kept |
| C | 12 | `_bounded`: `except ZeroDivisionError` instead of `AuditTooLarge` | `test_oversized_diff_is_shortened_not_raised`, `test_app_starts_with_an_oversized_migration_report` | AuditTooLarge raised / no `_shortened` startup row |
| C | Reference line | Reference span without `r16-mono` | `test_reference_fact_is_small_muted_monospace_as_in_the_mockup` | `{'r16-ref'}` |
| D | 13 | refused result `ok` instead of `denied` | `test_every_b_scoped_identifier_route_rejects_all_nonowners` (result column), `test_parent_post_to_admin_url_is_denied_never_ok`, `test_refused_post_on_a_project_the_person_is_not_in_stays_owner_only`, `test_stale_last_seen_on_a_refused_request_writes_one_denied_row` | `ok` rows |
| D | 8 | `/auth/account` saved branch never taken | `test_password_change_on_account_page_records_change_and_ended_sessions` | no `auth.password_changed` |
| D | 17 | `migrate16`: missing table not created | `test_migration_creates_the_orm_table_when_missing`, `test_migration_is_idempotent_and_builds_filter_indexes` | no table |
| D | 8 | admin `export.csv` does not call `record_export` | `test_reader_csv_and_admin_exports_record_rows_and_filter` | no row |
| D | 1 | `scripts/audit_archive.py marker_matches`: `except FileExistsError` | `test_unreadable_marker_never_stops_the_prune_step` | PermissionError |

## Found during the red runs (test defects, fixed before recording)

- The anonymous w6 test sent only POSTs that redirect to sign-in, so the refusal branch never ran; `/join/<token>`
  (404) was added and the test now requires a 404 among the statuses.
- Both stale-`last_seen` tests set the stale value before `csrf()`, whose `GET /privacy` performed the touch
  outside any audited request; the token is now fetched first.
- `test_stale_last_seen_does_not_swallow_the_frequency_change` stays green under the A2 mutation: the new
  commit-based design takes the diff from before/after snapshots, so a last_seen commit can no longer swallow it.
  It guards the old before_commit failure only and was **not** seen red against the old code.

## Not observed red

- `main.py` startup `try/except` alone (only together with the `_bounded` mutation, where the minimal retry
  made the startup row lose `_shortened`).
- Wizard / editor templates' disabled radios and hints were seen red only through the B row above, not each
  hint text separately.
- The new tests were not run as a whole against the HEAD code (swapping the files needed approvals that were
  not available); the evidence is the mutations above.
