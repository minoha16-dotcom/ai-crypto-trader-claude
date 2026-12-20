# VIKE Logistic Regression WFO & Maturity Contract v1

Status: `SHARED_BOUNDARY_HELPER_ADOPTED_BY_GROUPED_LR; NESTED_COMPATIBILITY_PENDING`
Purpose: standardize temporal eligibility and maturity semantics across Logistic Regression research runs without falsely equating historical split geometries or rewriting historical results.

## 1. Non-negotiable temporal invariants

All timestamps are UTC Unix epoch milliseconds.

1. Each observation must have a stable event identity. Prefer the existing canonical `event_key`; where a historical export lacks it, the reference identity is `symbol + side + signal_time_ms` and must be collision-checked.
2. Features must be available no later than the signal: `feature_available_time_ms <= signal_time_ms`.
3. Test windows are half-open: `test_start_ms <= signal_time_ms < test_end_exclusive_ms`.
4. Training membership is strictly pre-test in both signal and maturity time:
   `signal_time_ms < test_start_ms AND maturity_time_ms < test_start_ms`.
5. Equality at the test boundary is excluded from training. A label maturing exactly at test start is not mature for that fold.
6. Rows with missing, invalid, non-finite, or unverified maturity timestamps fail closed and are excluded from training; counts and event keys must be reported.
7. The purge set is explicitly counted: rows with `signal_time_ms < test_start_ms AND maturity_time_ms >= test_start_ms`.
8. Training data must be development-only. Forward Paper observations are not training data.
9. The locked May–October 2026 holdout is not read, queried, sampled, or used to choose features, thresholds, hyperparameters, or folds.
10. Every run records dataset SHA-256, source manifest SHA-256, script SHA-256, feature-transform SHA-256, runtime versions, fold boundaries, train/test/purged event-key manifests, and output SHA-256.

## 2. Maturity timestamp is source-versioned

The contract's abstract term is `maturity_time_ms`. A run must declare the exact source field and source version used to populate it. No implicit fallback, coalesce, or silent rename is allowed.

| Dataset / run family | Source maturity field | Rule |
|---|---|---|
| 2026-11-25 Nested Logistic reference | `exit_time_ms` | Preserve the original field and strict `< outer_start` / `< inner_start` rules. |
| 2026-12-19 offline Builder dataset | `matured_at_ms` | Use the builder's recorded outcome-finalization timestamp for that exact generated label. |
| Earlier pooled WFO saved artifacts | `matured_at_ms` as described by the audit | Historical membership is not accepted as reproduced until the two-row WF1 discrepancy is resolved. |

The 2026-11-25 Labels export and the 2026-12-19 Builder output share 11,622 event identities in the audited comparison, but their timestamps are not interchangeable row by row: 9,868 matched timestamps were equal, 1,348 differed, and 406 historical `exit_time_ms` values were missing. These are different label-generation versions. This comparison is a prohibition against silently aliasing the fields, not proof that either version is wrong.

A future adapter may map a source field to abstract `maturity_time_ms` only after a versioned evidence check proves the field represents finalization of that exact label version. Preserve the original source field and mapping declaration in every run manifest.

## 3. WFO geometry profiles remain explicit

The temporal invariants above are shared. Fold geometry is a separately named profile; fold counts and grouping units are not silently forced to match.

### Profile NESTED_GLOBAL_5FOLD_V20261125

- Global unique-signal-time timeline.
- Initial train fraction 0.50; outer test window fraction 0.10; five expanding folds.
- Outer train: signal and `exit_time_ms` strictly before outer test start.
- Inner validation: final 20% of outer-training unique signal timestamps.
- Inner train: signal and `exit_time_ms` strictly before inner validation start.
- Historical C/retention selection remains as recorded in the immutable reference report.

### Profile GROUPED_SYMBOL_SIDE_3FOLD_V1

- Split independently within each `symbol × side` group.
- Requires at least 200 qualified group examples.
- First OOS index is `n // 2`; the remaining timeline is divided into three chronological chunks.
- Per-fold training uses earlier signal rows whose `matured_at_ms` is strictly before the fold's first OOS signal.
- Minimum matured training rows: 100; minimum OOS rows: 30.
- This profile is not the same experiment as the global five-fold nested run.

### Profile POOLED_DEVELOPMENT_3FOLD_LEGACY

- Historical 11,622-row pooled LR diagnostic profile.
- Saved fold training counts: 4,239 / 6,974 / 9,346.
- Reconstructed counts under the documented signal-before-test and `matured_at_ms < test_start` rule: 4,241 / 6,974 / 9,346.
- WF1 remains unresolved by two rows. Do not relabel this profile reproducible or silently adjust its membership until the original membership manifest or exact split rule is recovered.

## 4. Required per-fold audit fields

Every WFO output must include:
- profile ID and contract version;
- train/test start and exclusive end timestamps;
- train, test, purged, missing-maturity, and rejected counts;
- train/test/purged event-key manifest hashes (and recoverable manifests);
- maximum training signal timestamp and maximum training maturity timestamp;
- minimum test signal timestamp;
- strict-boundary assertion result;
- group key, if grouped;
- all model and selection settings;
- no-holdout and no-forward-Paper assertions.

## 5. Conformance tests required before code migration

1. Maturity strictly before test start is eligible.
2. Maturity equal to test start is purged.
3. Maturity after test start is purged.
4. Signal equal to test start belongs to test, not train.
5. Signal after test start cannot enter train.
6. Missing or malformed maturity fails closed and is counted.
7. Feature availability after signal fails closed.
8. Test end is exclusive.
9. Duplicate event identities fail or are explicitly resolved by a versioned rule.
10. The locked cutoff rejects any development row whose signal, feature availability, or maturity reaches the holdout.
11. Paper-forward rows are never training eligible.
12. A replay of each named WFO profile reproduces its declared event-key manifests.

## 6. Migration policy

- Keep the 2026-11-25 reference script and outputs immutable.
- Do not alter Donchian-20, event generation, labels, the 48-bar simulation contract, fees, slippage, or funding accounting as part of WFO standardization.
- Do not use the locked holdout.
- Added `scripts/vike_wfo_contract.py` with strict training, purge, test-window, and explicit-source-field predicates.
- Migrated the grouped evaluator to call the shared predicate while retaining its existing per-group fold geometry, thresholds, model parameters, and `matured_at_ms` source field.
- Added unit tests for strict boundaries, half-open test windows, invalid/missing maturity, and no implicit alias fallback.
- The historical nested reference script remains immutable; its compatibility adapter and replay conformance remain a separate pending task.
- Validate the nested reference through a compatibility adapter in a separate reproduction harness; do not rewrite the historical script.
- Keep the pooled legacy WFO blocked until the WF1 two-row discrepancy is explained.
- No tuning, calibration, model artifact, MLflow registration, Shadow activation, Paper behavior change, database write, or Render deployment is authorized by this contract.
