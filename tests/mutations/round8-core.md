# Round 8 core mutation evidence

Observed 2026-12-03 on branch `r8-core` with Python `-B`; every run removed all `__pycache__` directories before
and after execution.

## Approved-old-code check

The test file was copied into a fresh `git archive r8-mock` tree and run there. Collection failed with exit 2:

```text
ImportError: cannot import name 'analytics8' from 'app'
ERROR tests/test_round8_core.py
OLD_CODE_EXIT=2
```

This establishes that the Round-8 core tests do not pass against the approved mockup branch's old application.

## Behavioral mutations

A fresh copy of the complete working tree under `/tmp` received these six independent regressions together:

1. omit the startup call to `migrate8.migrate`;
2. stop `select_group` from selecting its parent category;
3. reject the allowed `"na"` sentinel;
4. allow change-to-scale indicator linking;
5. use unnormalised question means for normalised rule-7 values;
6. omit heatmap question sub-rows.

The following focused run exited 1 with exactly six failures (`FFFFFF`):

```text
test_round8_startup_marker_and_legacy_defaults
  AttributeError: migration_r8_complete marker was absent
test_library_validation_selection_deletion_and_local_order
  expected StageCategory was absent
test_change_and_cant_assess_storage_required_and_labels
  allowed "na" was rejected as invalid
test_change_question_form_and_linking
  change-to-scale link returned compatible
test_rule7_equal_weight_na_and_same_scale_raw
  normalised value was 2.0 instead of 50.0
test_rule8_event_heatmap_question_subrows_filters_and_missed
  one row was returned instead of three
MUTATION_EXIT=1
```

The clean working tree then ran the same test file with 11 passing tests. The full suite subsequently completed
with exit 0.
