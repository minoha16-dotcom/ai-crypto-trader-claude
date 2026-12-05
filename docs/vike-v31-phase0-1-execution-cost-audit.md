# Vike V3.1 — Phase 0.1 Execution Cost and Risk-Normalization Audit

## Purpose
A read-only audit of the complete funding-aware labeled sample. It quantifies the distribution of round-trip Fee R and compares it with absolute Gross R. It is a diagnostic prerequisite to trusting any future backtest cost model; it does not search for or approve strategies.

## Inputs and safety
- Reuses the existing `labels.csv`, `research_report.json`, and `dataset_manifest.json` bundle.
- Calls the Phase-0 validation path, including source hashes, run ID, scope, row counts, causal timestamps, holdout boundary, and Net R reconstruction.
- Does not regenerate labels, modify source files, access raw staging, or access the locked holdout.
- Funding provenance remains hash-attested only. Margin, leverage, wallet evolution, and liquidation remain outside the source label model.

## Outputs
- `fee_cost_audit_report.json`: source provenance, overall fee distribution, safety flags, limitations.
- `fee_cost_diagnostics.csv`: overall, symbol, direction, and symbol × direction distributions.
- `fee_cost_tail.csv`: highest 1% Fee R rows, review-only.

Metrics include mean, median, P90/P95/P99/max Fee R, mean absolute Gross R, mean Fee R / absolute Gross R ratio, count where Fee R exceeds absolute Gross R, and mean Net R.

## PowerShell
```powershell
$venvPython = "C:\Vike_Data\venvs\vike-v31-funding-aware\Scripts\python.exe"
$labels = "G:\Mon Drive\ai trade\Vike V3.1\derived\funding-aware-labels\20261125T085718Z\labels.csv"
$output = "G:\Mon Drive\ai trade\Vike V3.1\derived\automated-strategy-research\phase0-1-cost-audit"

& $venvPython -m py_compile .\scripts\vike_v31_execution_cost_audit.py
& $venvPython -m pytest .\tests\test_vike_v31_execution_cost_audit.py -q
& $venvPython .\scripts\vike_v31_execution_cost_audit.py --labels-csv $labels --output-root $output
```

## Interpretation boundary
Fee R greater than absolute Gross R is a review flag, not proof of incorrect arithmetic. It may arise from position sizing relative to the 1.5 ATR risk denominator. No row is clipped or excluded. Do not infer actual exchange fills or fee schedules from these labels alone.
