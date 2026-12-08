# Round 11d respondent-draft regression evidence

Observed 2026-12-07 on branch `r11d` before the application changes, using:

`.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_r11_resume_review_today.py -n 0`

The focused run produced ten failures and one local browser skip. The failures
were at the intended old-code boundaries:

- bare questionnaire URLs returned `200` with the first section instead of a
  redirect to the first unanswered required/optional question;
- a partially filled matrix counted as answered;
- the per-lesson URL did not redirect and therefore had no anchored resume
  target to preserve its day/subject context;
- `FillDraft` had no `review_requested_at`, so a review attempt was not shared
  with another client and could not be checked for submission cleanup;
- parent and student Today cards had no in-progress chip or progress bar;
- teacher lesson data had no draft answer count or last-saved metadata;
- the old startup migration did not add `fill_drafts.review_requested_at`.

The responsive Playwright test was retained in the slow/browser lane and
skipped locally because Chromium is not installed. It requires the new review
button on a non-final part, so it cannot pass against the old save bar.

After the source changes, the focused non-browser cases passed. The two
pre-existing `test_fix10_resp.py` assertions which expected a bare saved draft
to keep showing the parent overview were rewritten because r11d deliberately
replaces that behavior; explicit `section` links remain covered unchanged.

Two resume assertions added after the initial run (fully answered → last part,
and explicit section/part preservation paired with the new bare-URL redirect)
were copied into a clean `git archive HEAD` tree and run with Python `-B` and
`PYTHONDONTWRITEBYTECODE=1`. Both failed on the old `200` response because it
had no resume redirect; both pass in the r11d worktree.
