# E07 — Entry Failure Regime (Preregistration)

**Status:** PREREGISTERED / NOT EXECUTED  
**Classification:** EXPLORATORY (prior E03/E04/E08 results have already been inspected)  
**Repository base:** `ae404c84fa756acf737c3c25349274398b0f0c83`  
**Branch:** `research/e07-entry-failure-regime-prereg`  
**Scope:** Binance USD-M perpetual only; eight-symbol research universe; 15m Donchian-20 events.

## 1. Immutable constraints

- Preserve the existing Donchian-20 event producer and its arm/reset semantics.
- Preserve the 48-closed-15m-bar maximum simulation horizon (12 hours), stop-first same-bar handling, and the existing simulation/accounting contract. Do not reinterpret historical rows.
- Binance historical data remains independent. Do not mix Bybit or KuCoin rows or use them to fill missing Binance data.
- Development signal, feature-availability and maturity timestamps must be strictly before 2026-05-01T00:00:00Z. May–October 2026 holdout is sealed and must not be read.
- No live trading, production changes, Render deployment, Artifact creation, or ML Shadow enablement.
- No LightGBM. E07 is descriptive/inferential feature analysis; Logistic Regression selection belongs to a later separately preregistered E09.
- No backfill, no historical record mutation, no post-hoc fold-boundary changes.

## 2. Research question and estimands

Determine whether pre-entry market conditions are associated with (a) STOP exit probability and (b) realized net R, and whether any preregistered regime has positive OOS net expectancy robust to doubled costs.

Primary outcome: event-level `net_r` using the exact audited VIKE v3 accounting implementation and its existing signed funding convention. Do not substitute a new funding sign convention. Secondary outcomes: `exit_reason`, `stop_failure` (STOP=1), `net_r_positive`.

A diagnostic association or lower STOP rate is not evidence of profitability. A regime is not eligible for later selection unless net-R and uncertainty gates pass.

## 3. Frozen event and feature contract

The event universe is the existing canonical Binance `DONCHIAN_20_CLOSED_15M` event set, keyed by `event_key`. No event regeneration or threshold change is permitted.

Feature timestamp is the event's closed 15m signal timestamp. Use only data available at or before that timestamp. Use the existing `backend/vike_live.py::_latest_breakout` feature definitions as the source of truth for existing raw features:
- `atr_pct = WilderATR14 / signal_close` (the runtime stores the ratio, not percent multiplied by 100).
- `donchian_width_pct = (prior-20-bar upper - prior-20-bar lower) / signal_close`; the current signal candle is excluded from the prior-20 channel.
- `volume_ratio = signal-candle volume / mean volume of the prior 20 candles`.
- HTF returns are the existing `_context_returns` outputs from the latest fully closed 1h/4h candles: 1-bar and 4-bar returns. Preserve its close-time and staleness checks.
- ATR is the runtime `_wilder_atr` implementation. Do not replace it with a library implementation without a parity test.

ADX14 is not part of `RAW_FEATURE_NAMES` or the current candidate raw-feature payload. E07 may derive ADX14 from the Binance 15m OHLCV history using the current `backend/indicators.py::adx` implementation only after parity and causality tests. ADX is an E07 diagnostic column; do not add it to the model/runtime feature schema or change artifact schema.

Do not change existing runtime feature calculations to fit this experiment. Any discrepancy between the earlier narrative feature definitions and the code is resolved in favor of this frozen code contract and must be recorded in the audit.

## 4. Preregistered hypotheses

All hypotheses are directional research hypotheses, not assumptions of truth. Evaluate the stated direction and also report raw estimates; do not reverse the hypothesis after observing results.

| ID | Predictor / regime | Preregistered expectation |
|---|---|---|
| H01 | ATR% (runtime ratio) | Higher ATR% is associated with higher STOP probability and lower mean net R. |
| H02 | Donchian width ratio | Narrower prior-20 width is associated with higher STOP probability and lower mean net R. |
| H03 | Volume ratio | Lower volume ratio is associated with higher STOP probability and lower mean net R. |
| H04 | ADX14 | Lower ADX14 is associated with higher STOP probability and lower mean net R. |
| H05 | Direction-aligned 1h return | Opposing 1h context is associated with higher STOP probability and lower mean net R. |
| H06 | Direction-aligned 4h return | Opposing 4h context is associated with higher STOP probability and lower mean net R. |
| H07 | Dual HTF alignment | Both 1h and 4h aligned is associated with higher mean net R than either/both opposing. |
| H08 | ATR × volume interaction | High ATR combined with low volume is associated with lower mean net R. |

For H05/H06, direction-aligned return is (d \times R_h), where (d=+1) for LONG and (-1) for SHORT. Alignment categories are positive (>0), neutral (=0), and opposing (<0). H07 uses the 1h and 4h category pair; do not collapse neutral into aligned.

H08 is the sole preregistered interaction: (Z(ATR\%) \times Z(\log(1+VolumeRatio))). Estimate means and scales on each training fold only and apply unchanged to its OOS fold. No other interactions or feature thresholds may be added after inspection.

## 5. Temporal folds and maturity controls

Use these fixed expanding chronological folds over the eligible development interval. All symbols share the same calendar boundaries; do not split symbols independently.

| Fold | Training signal window | OOS signal window |
|---|---|---|
| F1 | 2023-11-01 through 2024-06-30 | 2024-07-01 through 2024-09-30 |
| F2 | 2023-11-01 through 2024-09-30 | 2024-10-01 through 2024-12-31 |
| F3 | 2023-11-01 through 2024-12-31 | 2025-01-01 through 2025-04-30 |
| F4 | 2023-11-01 through 2025-04-30 | 2025-05-01 through 2025-10-31 |
| F5 | 2023-11-01 through 2025-10-31 | 2025-11-01 through 2026-04-30 |

For every fold, a training label is eligible only if its actual `matured_at_ms` is strictly earlier than the OOS start minus a 12-hour (48-bar) embargo. Enforce no overlap of event outcome intervals with OOS. Drop immature events rather than inferring outcomes. The final development cutoff is exclusive: 2026-05-01T00:00:00Z.

These folds are exploratory because prior E04/E08 analyses have already exposed portions of the same historical period. They must not be described as a fresh independent confirmation or used to reopen the locked holdout.

## 6. Statistical analysis plan

1. Validate event identity, timestamps, source scope, feature availability, outcome maturity, accounting components and data hashes before computing results.
2. For each feature, calculate OOS distributions and outcome summaries by fold, symbol, side and preregistered regime. Use training-fold quartile cut points only for continuous-feature descriptive bins; apply those fixed cut points to OOS.
3. Report sample count, number of UTC days, mean/median/std net R, positive-net-R fraction, STOP/TARGET/TIME rates, and STOP conditional mean net R.
4. Primary comparisons are paired on the same OOS UTC days and the same eligible event universe. Keep all symbol events from a UTC day together during resampling.
5. Use at least 5,000 UTC-day block-bootstrap replicates with a fixed recorded seed. Report 95% intervals for regime mean net R and paired difference versus the fold's unconditional OOS mean.
6. Apply Benjamini–Hochberg correction across the eight preregistered hypotheses for the primary directional comparisons. Report raw and adjusted p-values; do not use uncorrected significance to select a regime.
7. Report all folds, including failed/undersized folds. No silent pooling and no dropping unfavorable folds.

## 7. Acceptance gates

### G0 — Data integrity (all mandatory)
- Input SHA-256 and byte size recorded; source manifests linked.
- Unique `event_key`; no unexplained duplicate, missing, or mismatched event.
- Binance USD-M source and market scope only.
- Feature timestamps are causal; HTF candles are closed and fresh.
- No signal, feature-availability, or maturity timestamp at/after the locked cutoff.
- Label maturity and 48-bar/early-exit handling match the audited simulation contract.
- Net-R components reconcile exactly within documented floating-point tolerance using the existing accounting function.
- No unresolved funding coverage or sign-convention blocker.

Any G0 failure means `BLOCKED_DATA_INTEGRITY`; no statistical interpretation.

### G1 — Diagnostic hypothesis support (not strategy approval)
- At least 200 eligible events in each compared regime.
- At least three evaluable chronological OOS folds.
- Direction of paired net-R difference is consistent in at least three folds.
- 95% block-bootstrap interval for the paired difference excludes zero after the preregistered multiple-testing correction.
- No single symbol accounts for the entire observed difference; provide leave-one-symbol-out sensitivity.
- All counts and missingness are reported.

Passing G1 means only `DIAGNOSTIC_CANDIDATE`.

### G2 — Profitability evidence (required before E09 can nominate a regime)
- Pooled OOS mean net R > 0 and lower bound of its 95% UTC-day block-bootstrap interval > 0.
- At least three OOS folds have positive mean net R; all five fold results are disclosed.
- Doubled-cost mean net R > 0 and lower 95% interval > 0, using the same events and exact cost stress implementation.
- At least 200 events per compared regime and adequate representation across symbols/directions.
- Leave-one-symbol-out and leave-one-month-out sensitivity do not erase the positive conclusion.
- No unregistered threshold search or post-hoc regime definition.

If G1 passes but G2 fails, the result remains diagnostic only and must not be described as a profitable edge. Even G2 is not independent confirmation because historical OOS was previously inspected; a future untouched confirmation period is still required before model Artifact or Shadow use.

## 8. Required outputs

- `preregistration.json` (this document's machine-readable companion)
- `dataset_manifest.json` and SHA-256 inventory
- `feature_contract_audit.json`
- `leakage_audit.json`
- `event_feature_matrix.csv`
- `event_outcomes.csv`
- `regime_metrics_by_fold.csv`
- `paired_day_bootstrap.json`
- `multiple_testing.json`
- `experiment_report.json`
- `E07_REJECTION.md` when any gate fails

Every report must state `artifact_created=false`, `holdout_accessed=false`, `live_orders_enabled=false`, and the exploratory classification.

## 9. Execution stop conditions

Stop without producing performance claims if raw Binance 15m/1h/4h OHLCV, canonical event records, matured outcome labels, funding evidence and their manifests are not all available and hash-verifiable. The E03 summary CSVs and E08 exit-replay CSVs are not substitutes for the underlying feature and event-source data. Do not reconstruct missing source files from aggregate tables or infer missing features from outcomes.

**Preregistration freeze:** this file is the frozen plan. Any amendment must be a separately versioned, timestamped amendment made before the affected analysis; never overwrite this preregistration after viewing E07 results.
