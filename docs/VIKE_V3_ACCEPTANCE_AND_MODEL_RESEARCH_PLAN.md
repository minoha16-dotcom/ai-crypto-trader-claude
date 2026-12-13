# Vike V3 Acceptance and Model Research Plan

## Guardrails

- Research, Shadow, and Paper only. No live exchange orders.
- The May–October 2026 holdout remains locked: no training, feature selection, threshold selection, calibration fitting, or model selection on that interval.
- Simulation horizon remains 48 closed 15m bars (12 hours); STOP/TARGET may close earlier and TIME closes at bar 48.
- Historical Paper simulations and labels are immutable. V3 columns on legacy simulations remain NULL; the label compatibility default of zero is not historical slippage evidence.
- Logistic Regression remains the only model family under evaluation. No LightGBM promotion.

## V3 accounting contract

For new V3 Paper rows:
`net_r = gross_r - fees_r - slippage_r - funding_r`

Funding is a signed cost: positive values are debits; negative values are credits.
`exit_bar` is one-based from the first fully closed 15m candle after the signal.
`entry_reference_price` and `exit_reference_price` are unslipped references.
`exit_reason` is STOP, TARGET, TIME, or OTHER. The current simulator must emit STOP/TARGET/TIME; OTHER is reserved for explicit future exits and must not silently replace an unknown reason.

## Phase 0 — V3 runtime and pipeline acceptance

1. Apply the additive PostgreSQL migration.
2. Deploy the code containing the V3 simulator and the read-only acceptance audit.
3. Allow only the normal Paper research pipeline to create forward opportunities, simulations, and matured labels. Do not backfill legacy rows.
4. Run `acceptance_report_read_only()`; it must report at least one V3 simulation and label, complete reference/slippage fields, formula parity, identity parity, no orphan/duplicate chains, and no holdout leakage.
5. Investigate blockers; never force an ACCEPTED verdict.

The read-only audit in `backend/vike_acceptance_readonly.py` intentionally does not call schema initialization or perform writes. It verifies the V3 accounting contract and the opportunity→shadow→simulation→label chain. It is a pipeline-integrity gate, not a profitability gate.

## Phase 1 — Exit attribution and market-regime diagnosis

Persist and report `event_key`, `exit_reason`, `exit_bar`, `gross_r`, `fees_r`, `slippage_r`, `funding_r`, and `net_r` for future observations only.

Pre-register regime variables and definitions before reading evaluation results:
- ATR volatility: rolling ATR as a fraction of close; bins derived from development data only.
- Donchian width: channel width divided by close; bins derived from development data only.
- 1h/4h alignment: aligned, mixed, or opposing relative to event direction.
- Breakout strength: close displacement beyond the prior Donchian boundary normalized by ATR.
- Direction: report LONG and SHORT separately.

Report per symbol × direction × regime, sample size, expectancy in net R, exit-reason mix, holding bars, and uncertainty. Do not delete symbols because they lost in a retrospective slice.

## Phase 2 — Logistic Regression experiments

Keep the current LR as the frozen baseline. Compare separately:
1. Baseline LR.
2. Regularization sweep on development folds only.
3. Probability calibration fitted only inside each training fold.
4. A small pre-registered market-regime feature set.

Use identical event keys, chronological splits, cost assumptions, and label maturity rules for paired comparisons. Keep a run manifest with data hashes, code SHA, feature schema hash, parameters, fold boundaries, and seeds.

## Phase 3 — No-trade filter

Define candidate filters from development-only data and freeze thresholds before each OOS fold. Compare filtered and unfiltered opportunities on the same event universe. Report trade coverage, net R, expectancy, drawdown, and confidence intervals; do not tune a threshold on the OOS results.

## Phase 4 — Walk-Forward acceptance

Minimum criteria:
- At least 3 chronological OOS folds.
- At least 200 matured examples in every evaluated symbol × direction group (otherwise mark that group insufficient; do not silently pool it).
- Positive paired improvement in every fold.
- Positive net-R expectancy after fees, slippage, and signed funding in every fold.
- Lower bound of the 95% confidence interval for paired improvement above zero.
- Pass a 2× execution-cost stress test.
- No leakage, duplicate event chains, or holdout access.
- All manifests and source hashes verified.

Use paired block bootstrap over chronological event blocks. Report fold-level and pooled results; pooled success cannot hide a failed fold.

## Phase 5 — Shadow then Paper

Only after all research gates pass:
1. Register the LR artifact and exact feature schema/hash in MLflow.
2. Verify model version, artifact SHA256, training cutoff, dataset manifest, and fold report.
3. Run Shadow-only predictions and verify complete event-key lineage and causal timestamps.
4. Run Paper-only verification and compare predicted cohorts with matured outcomes.
5. Require a separate explicit operational review before any broader deployment decision.

No artifact is promoted merely because a pipeline-integrity gate passes. Strategy profitability and model acceptance are separate decisions.
