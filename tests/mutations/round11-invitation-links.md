# Round 11 invitation-link mutation evidence

Observed 2026-12-07 on branch `r11b`. Every behavioral mutation was applied
independently. Before the mutated and restored runs, all `app` and `tests`
`__pycache__` directories were removed; runs used Python `-B` with bytecode
writes disabled and the v0.4.0 auth checkout first on `PYTHONPATH`.

## Old-code check

The uncommitted `tests/test_r11_join_links.py` was copied into a fresh
`git archive HEAD` tree. Collection exited 2 because the old application has no
`app.join_links` module. Thus the Round-11 integration/browser test module
cannot pass against the pre-feature application.

The updated route-isolation test was also copied into a separate fresh `HEAD`
archive. It exited 1 because all four new route rules were stale against the
old route inventory (`GET/POST /join/{token}`, Google POST, and link revoke).

## Behavioral mutations

| Deliberate regression | Focused test and observed red |
|---|---|
| Ignore `revoked_at` while applying a proven pending join | `test_revocation_before_confirmation_blocks_pending_but_expiry_does_not`: a revoked link created `revoked@school.demo.edu`'s membership |
| Always insert instead of updating an unapplied pending row | `test_repeated_submission_is_one_pending_join_and_one_admin_notice`: expected one pending row, got two |

Both focused tests passed after their source was restored. Other assertions in
the module have old-code collection evidence but were not each independently
mutation-tested.
