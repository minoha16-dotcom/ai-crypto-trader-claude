# Vike V3.1 Automated Strategy Research Engine — V1, Phase 0

## Purpose

This independent research component starts with a read-only diagnosis of the existing
funding-aware label outcomes. Phase 0 does **not** generate hypotheses, backtest new
strategies, optimize parameters, train models, or approve a strategy. The experiment
engine is deliberately deferred until the Phase-0 findings have been reviewed.

## Frozen scope

- Venue: Binance USD-M USDT perpetual futures.
- Symbols: the frozen eight-symbol Vike V3.1 universe (the script reports the symbols
  present in the source bundle).
- Signal timeframe: closed 15m bars; context: closed 1h and 4h bars.
- Development interval: 2023-11-01 00:00:00 UTC inclusive to 2026-05-01 00:00:00 UTC exclusive.
- Only LABELED_FUNDING_AWARE rows are analyzed.
- Source sidecars research_report.json and dataset_manifest.json are mandatory.
- Required sidecar scope: FUNDING_AWARE_PRICE_ONLY_NO_MARGIN_OR_LIQUIDATION.

## Phase-0 diagnostics

The runner validates source hashes and sidecar attestations, run ID, label scope,
timeframe, row counts, unique event keys, timestamp causality, closed-bar timing,
the development/holdout boundary, and reconstruction of stored Net R:

Net R = Gross R - Fee R + Funding R

The R denominator is 1.5 * ATR, consistent with the current label construction.
It then emits descriptive summaries by:

- symbol, direction, and symbol × direction;
- UTC month and exit reason;
- holding duration;
- ATR%, Donchian width%, volume ratio, and channel-position bands.

Metrics include trade count, win rate, mean/median/std Net R, Net R quantiles,
mean Gross/Fees/Funding R, total Net R, and mean holding bars.

The outlier file exports the top 1% of rows by absolute Net R (minimum one row)
and flags extreme feature values. It is a review queue only: no row is clipped,
deleted, or automatically excluded. The script does not claim raw OHLC evidence
has been re-reviewed; manual review against the existing extreme-event evidence
is still required.

## Outputs

Each run creates a unique UTC run directory containing:

- phase0_report.json — provenance, overall metrics, scope, limitations and gate status;
- phase0_diagnostics.csv — grouped descriptive diagnostics;
- phase0_outliers.csv — review-only outlier rows and flags;
- run_manifest.json — output inventory and source immutability flags.

The source labels.csv and its sidecars are read-only. No network calls, exchange
calls, MLflow logging, model training, model registration, or trading integration
are included.

## Windows PowerShell

Use the existing funding-aware label bundle; do not regenerate it:

~~~powershell
$venvPython = "C:\Vike_Data\venvs\vike-v31-funding-aware\Scripts\python.exe"
$labels = "G:\Mon Drive\ai trade\Vike V3.1\derived\funding-aware-labels\20261125T085718Z\labels.csv"
$output = "G:\Mon Drive\ai trade\Vike V3.1\derived\automated-strategy-research\phase0"

& $venvPython -m py_compile .\scripts\vike_v31_automated_strategy_research_phase0.py
& $venvPython -m pytest .\tests\test_vike_v31_automated_strategy_research_phase0.py -q
& $venvPython .\scripts\vike_v31_automated_strategy_research_phase0.py --labels-csv $labels --output-root $output
~~~

Inspect the generated report and grouped diagnostics before authorizing any Phase-1
hypothesis generation. A completed run is a descriptive diagnosis, not strategy
acceptance.

## Fail-closed boundaries and known limitations

- Any signal, entry, exit, feature-availability, or HTF timestamp outside the frozen
  causal/development rules is rejected.
- Any signal/entry/exit at or after 2026-05-01 UTC is rejected.
- Funding provenance is hash-attested only; independent retrieval completeness and
  settlement provenance are not verified by this diagnostic.
- Maintenance margin, leverage, isolated-wallet evolution, and liquidation are not
  modeled by the source labels and are not inferred here.
- No claim of strategy profitability or statistical significance is made.
- Phase-1 search remains unauthorized until the Phase-0 report and outlier review
  have been examined and a separate search protocol/experiment budget is preregistered.
