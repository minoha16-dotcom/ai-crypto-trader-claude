# Vike V3.1 — Execution Cost Sensitivity

## Experiment identity

MLflow experiment name: \`Vike-V3.1-Execution-Cost-Sensitivity\`

This is a standalone descriptive research experiment. It is separate from the
Direction-Aligned Logistic Regression baseline and does not approve a generator,
strategy, or model.

## Scope and input

The script consumes an existing \`labels.csv\` from the derived
funding-aware-labels output. It does not regenerate labels, read
\`raw-staging\`, call an exchange API, or modify source files.

Required columns:
- Event identity and timing: \`symbol\`, \`side\`, \`signal_time_ms\`,
  \`entry_time_ms\`, \`exit_time_ms\`, \`label_status\`, \`exit_reason\`
- Accounting: \`gross_pnl_per_unit\`, \`entry_fee_per_unit\`,
  \`exit_fee_per_unit\`, \`funding_cashflow_per_unit\`, \`atr\`, \`net_r\`

Only \`LABELED_FUNDING_AWARE\` rows are included. Every signal and exit must be
strictly before 2026-05-01 00:00:00 UTC. Duplicate event keys and any mismatch
between stored Net R and the reconstructed accounting identity are rejected.

## Accounting and scenarios

Risk denominator: \`1.5 * ATR\`.

\`\`\`
Gross R   = gross_pnl_per_unit / (1.5 * ATR)
Fee R     = (entry_fee_per_unit + exit_fee_per_unit) / (1.5 * ATR)
Funding R = funding_cashflow_per_unit / (1.5 * ATR)
Net R     = Gross R - Fee R + Funding R
\`\`\`

The fee stress scenarios multiply explicit entry + exit fees by 1.0x, 1.5x,
2.0x and 3.0x. Observed funding cashflow is held fixed.

**Slippage is not independently stressed in this first version.** The source
label's entry and exit fills already include adverse slippage, and
\`gross_pnl_per_unit\` is calculated from those fills. A separate slippage
multiplier would require reference prices before slippage or a raw mark/trade
OHLC replay. The report records this limitation explicitly.

Funding provenance remains hash-attested only, not independently verified.
Maintenance margin, leverage, isolated-wallet evolution and liquidation are
not modeled.

## Outputs

Each run creates a unique output directory containing:
- \`execution_cost_sensitivity.csv\`: aggregate summaries for overall,
  symbol, symbol × direction, month, symbol × direction × month, and exit
  reason, under each fee multiplier.
- \`execution_cost_sensitivity_report.json\`: experiment scope, accounting,
  aggregate results, source hash, and safety flags.
- \`run_manifest.json\`: reproducibility hashes and explicit safety flags.

The source labels CSV and event-level rows are not uploaded to MLflow.
When \`--log-mlflow\` is supplied, only the aggregate CSV, JSON report, and
sanitized run manifest are logged as artifacts.

## Run on Windows PowerShell

\`\`\`powershell
$venvPython = "C:\\Vike_Data\\venvs\\vike-v31-funding-aware\\Scripts\\python.exe"
$labels = "G:\\Mon Drive\\ai trade\\Vike V3.1\\derived\\funding-aware-labels\\<RUN_ID>\\labels.csv"
$output = "G:\\Mon Drive\\ai trade\\Vike V3.1\\derived\\execution-cost-sensitivity"

& $venvPython .\\scripts\\vike_v31_execution_cost_sensitivity.py \`
  --labels-csv $labels \`
  --output-root $output
\`\`\`

To also log the completed aggregate report to the local MLflow server:

\`\`\`powershell
& $venvPython .\\scripts\\vike_v31_execution_cost_sensitivity.py \`
  --labels-csv $labels \`
  --output-root $output \`
  --log-mlflow \`
  --tracking-uri "http://127.0.0.1:5000"
\`\`\`

MLflow is optional and is imported only when \`--log-mlflow\` is used. The
script rejects non-loopback HTTP tracking URIs.

## Safety

- Development window: 2023-11-01 through 2026-04-30 UTC.
- Locked holdout: 2026-05-01 UTC onward; any source event reaching it is rejected.
- \`locked_holdout_accessed=false\`, \`raw_data_mutated=false\`,
  \`model_registered=false\`, and \`trading_enabled=false\`.
- No training, tuning, inference, model registration, or trading.
