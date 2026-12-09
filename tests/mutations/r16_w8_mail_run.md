# v9.16.1 (r16 w8: scheduler mail runs in the Activity log) mutation evidence

Observed locally on 2026-12-09 with
`python -m pytest -p no:cacheprovider -q -n 4 -rA tests/test_r16_mail_run.py`.
Each mutation was applied by hand, alone, with `app/__pycache__` and `tests/__pycache__` deleted before every run
(baseline included); then restored, caches deleted again, and the baseline rerun green (10 passed).
To rerun: apply one mutation, delete the caches, run the command above, restore.

| Mutation | Red tests | Observed |
|---|---|---|
| OLD CODE: `scheduler._record_mail_run` meta without `skipped`, every not-ok mail counted as failed, result always as passed in; `routes_audit16` subtitle `"{sent} sent, {failed} failed"` | all 10 | `KeyError: 'skipped'`; `'ok' == 'error'`; `'3 sent, 6 failed' == '3 sent, 3 failed, 3 skipped (test addresses)'`; Failures only: `assert (6 > 0 and 3 == 0)`; old event `'17 sent, 0 failed' == '17 sent'` |
| M1 `scheduler._record_mail_run`: `if failed or skipped: result = "error"` (a skipped-only run becomes Error) | reserved_domain…stays_ok; sent_and_skipped_without_failures; summary_in_french_and_lithuanian ×3; failures_only_lists_real_failures… | `'error' == 'ok'`; `assert 4 not in [5, 4]` (the skipped-only run listed under Failures only) |
| M2 `routes_audit16.Present.mail_result`: `if True:` instead of `if count(key):` (zero parts shown) | 8 of 10 (all but a_real_failure… and failures_only…, whose runs have no zero part) | `'0 sent, 0 failed, 3 skipped (test addresses)' == '0 sent, 3 skipped (test addresses)'`; `'3 sent, 0 failed, 0 skipped (test addresses)' == '3 sent'` |
