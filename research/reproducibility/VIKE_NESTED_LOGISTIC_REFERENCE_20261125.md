# VIKE Nested Logistic Reference Run — 2026-11-25

Status: `REPRODUCIBLE_INPUT_AND_OOS_VERIFIED`
Research disposition: `REJECT_FOR_DEPLOYMENT`
Reference scope: historical Binance label file and the original nested purged expanding-window Logistic Regression run.
This is an evidence record, not model approval, a production artifact, or permission to change strategy behavior.

## Identity and provenance

| Artifact | Bytes | SHA-256 |
|---|---:|---|
| Input `labels.csv` (reported historically as `labels(5).csv`) | 25,357,156 | `34332d75c896c9f94fdddf459987473765e1bdf8305c2cb2d999386f3c2a9f02` |
| Original script `vike_nested_logistic_walkforward.py` | 8,092 | `d50a3cf32f04e2c30207c25465f4574d06eda829bf5275e84cfc424db3d2c717` |
| Original folds CSV | 3,324 | `b7b9090515e0e86edd7a2e24decfb6b0aed32d6b694c2c10371a4a273498ef52` |
| Original OOS predictions CSV | 571,536 | `5386eb806c509cc2aee72f181158a092b079caca59735007f1284454288068e3` |
| Original report | 3,946 | `26b3c1f5944bca74c95354c9109766edb6e5ee0b1dec23fe1687d57793c98554` |

The input bytes match the inventoried 2026-11-25 funding-aware label export. The historical report names the upload `labels(5).csv`; the exact original local filename at upload time is not independently proven. This reference therefore identifies the input by SHA-256, not by its historical display name.

## Original WFO profile

- Five global chronological expanding folds.
- Initial training fraction: 50% of unique signal timestamps.
- Outer test window: 10% of the unique signal-time timeline per fold.
- Outer training membership: `signal_time_ms < outer_test_start AND exit_time_ms < outer_test_start`.
- Outer test membership: `outer_test_start <= signal_time_ms < outer_test_end_exclusive`.
- Inner validation: final 20% of the outer-training unique signal-time timeline.
- Inner training membership: `signal_time_ms < inner_validation_start AND exit_time_ms < inner_validation_start`.
- Candidate C: 0.01, 0.1, 1.0, 10.0.
- Candidate retention: 10%, 20%, 30%.
- Inner objective: maximum validation mean net R; win rate tie-break; minimum 50 selected inner-validation rows.
- Median imputation and StandardScaler are fit from the training subset only.
- LogisticRegression: solver `lbfgs`, max_iter 3000, random_state 42.
- Outer test is scored after choosing C and retention using inner data only.

## Reproduction comparison

The original script was run against the SHA-256-identified input in an isolated workspace. The regenerated folds and OOS predictions were compared to the original artifacts by fold and by the composite event identity `symbol + side + signal_time_ms`.

- Fold rows: 5 original / 5 regenerated; all fold membership counts and selected settings match.
- OOS rows: 5,839 original / 5,839 regenerated.
- Composite OOS keys: 5,839 matched; no missing or extra keys.
- `label`, `exit_reason`, `fold`, selected C, selected retention, and selection flag: exact match.
- OOS scores: maximum absolute difference (5.63e-13), consistent with floating-point/runtime representation.
- `net_r`: maximum absolute difference (4.45e-16), consistent with CSV floating-point serialization.
- Fold metrics and aggregate metrics match to floating-point tolerance (1e-12).

Reproduction outputs are preserved in the conversation evidence package; the repository does not duplicate the 25 MB input or the full OOS CSV.

## Historical results

| Metric | Original result |
|---|---:|
| Outer OOS rows | 5,839 |
| Baseline win rate | 33.24199% |
| Baseline mean net R | -0.228423 |
| Baseline sum net R | -1,333.760R |
| Inner-selected rows | 819 |
| Selected win rate | 33.94383% |
| Selected mean net R | -0.175502 |
| Selected sum net R | -143.736R |
| Mean net-R uplift | +0.05292R/trade |

All selected-sample net expectancy remains negative. The historical report's monthly block-bootstrap confidence intervals include zero. The original decision remains reject for deployment / do not adopt as a fixed filter.

## Runtime caveat

The exact historical Python and package versions from 2026-11-25 were not recovered. The reproduction confirms the input/script/output relationship and numerical outputs within the stated tolerance, not bit-for-bit equality of regenerated CSV bytes or historical runtime identity.

## Safety boundary

- The historical report records that the locked holdout was not accessed.
- This reference does not read or authorize use of the May–October 2026 holdout.
- No strategy, Donchian-20, label-generation, live/Paper behavior, database, Render service, or model artifact is changed by this record.
- No model is approved, trained for deployment, registered in MLflow, or enabled for inference by this record.
