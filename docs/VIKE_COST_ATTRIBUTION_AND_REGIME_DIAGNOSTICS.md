# VIKE cost attribution and regime diagnostics

## Runtime accounting repair

Simulation V3 continues to use the existing accounting identity:

`net_r = gross_r - fees_r - slippage_r - funding_r`

New V3 simulations now retain a per-side cost attribution in the existing
`assumptions_json`: entry/exit fee R, entry/exit slippage R, reference and
fill prices, and an attribution version. No database migration is required.
Existing simulation rows are not rewritten.

Funding observations with a missing, non-finite, or non-positive mark price
are no longer silently priced at the entry fill. The event remains
unsimulated and the cycle reports `funding_data_blocked`; this is a fail-closed
data-quality outcome, not a zero-cost assumption. Empty intervals remain zero
only when there are genuinely no stored observations in that interval.

## Offline group audit

Run:

```powershell
python .\scripts\vike_cost_regime_audit.py --input .\derived\binance_historical_labels.csv --output-dir .\derived\cost-regime-audit
```

The read-only report emits overall, per-symbol, per-month, per-side,
symbol-side and month-side groups with mean gross/fees/slippage/funding/net R,
cost burden, positive-net rate, and 2x execution-cost stress.

The audit validates unique event keys and the V3 net-R identity before
summarizing. It does not train Logistic Regression, change Donchian-20,
change stop/target/horizon, read May–October 2026 holdout, mix exchanges,
or mutate source data.

## Interpretation and limits

The historical Builder's 5 bps fee and 2 bps slippage are assumptions, not
observed personal account fills. Do not reduce them to improve results.
Calibrate them only from verified account fee tier / maker-taker status and
time-aligned execution or order-book evidence. Without that evidence, retain
the conservative assumption and label it as modeled.

Differences in cost R across symbols can arise from the same notional fee and
slippage assumptions divided by different stop distances (ATR). Differences
in gross R are strategy/market outcome differences and must be analyzed
separately from execution cost. Group reports are descriptive; no symbol or
month should be removed based on in-sample results. Any future regime
hypothesis must be preregistered and evaluated chronologically with purging
inside the existing three-fold WFO. Holdout stays sealed.
