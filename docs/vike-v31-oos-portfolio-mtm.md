# Vike V3.1 OOS Portfolio Mark-to-Market Audit

This runner extends the existing OOS prediction file into a restartable, portfolio-level research replay. It does not train a model, re-tune the selected probability threshold, access the locked May–October 2026 holdout, or place orders.

## Required inputs

1. oos_predictions.csv from scripts/vike_direction_aligned_research.py.
2. The matching funding-aware labels.csv from scripts/vike_v31_price_only_labels.py.
3. A mark-price manifest with a symbols array. Each item has symbol and mark_csv (path to a normalized CSV).
4. A funding settlement CSV with symbol,funding_time_ms,funding_rate,mark_price. mark_price must be the settlement mark price from the archived funding record.
5. A point-in-time maintenance bracket manifest with a symbols array. Each symbol has brackets containing notional_floor,notional_cap,maint_margin_ratio,cum,effective_start_ms,effective_end_ms.

Prediction rows are joined to labels by (symbol, side, signal_time_ms). Entry/exit timestamps and net R must match within tolerance. The runner fails closed on missing labels, duplicate keys, malformed timestamps, absent mark candles, or missing dated tiers.

### Normalized mark CSV schema

Each mark_csv must contain:

open_time_ms,close_time_ms,mark_open,mark_high,mark_low,mark_close

All timestamps are UTC milliseconds; candles must be complete 15-minute UTC bars (close_time_ms = open_time_ms + 899999). No forward fill is performed.

### Point-in-time maintenance tiers

Each bracket must have exact historical effective bounds:
- effective_start_ms: inclusive UTC milliseconds
- effective_end_ms: exclusive UTC milliseconds

At every mark bar, exactly one tier must match both the current notional and effective time. Missing or overlapping tiers are an error. Do not substitute current exchange tiers for historical tiers.

## Replay assumptions

- Quantity is risk cash divided by the frozen label R distance (1.5 * ATR).
- Risk cash is a fixed fraction of current portfolio equity at entry.
- Entry fee is deducted at entry; mark-price UPNL is calculated on every available 15-minute candle.
- Funding settlements are applied at their timestamp using the archived settlement mark_price (not a later candle close). The model reconciles applied funding cashflow and event count against each label. Funding on the exit candle is excluded for stop/target exits, consistent with the label policy; time exits include it through the close.
- At label exit, realized PnL is reconciled to net_r * risk_cash so fees, slippage, and label funding are not double-counted.
- Cross-account maintenance is approximated as the sum of max(notional * MMR - cum, 0) across open positions. If the adverse candle extreme breaches maintenance, all open positions are stress-closed at their adverse extremes plus the configured liquidation fee.
- Position constraints include max open positions, max positions per symbol, aggregate open R risk, gross leverage, and initial-margin utilization.
- Bootstrap samples contiguous 15-minute return blocks (default 28 days) to retain time dependence.

This is a bar-level stress model, not Binance's matching/risk engine. It does not reproduce tick order, mark-price path within a candle, exact liquidation execution, insurance/ADL, collateral haircuts, dynamic account changes, or cross-asset offsets. Maintenance tiers must be independently sourced and historically effective. Funding remains hash-attested / not independently settlement-reconciled.

## Run

$venvPython = "C:\Vike_Data\venvs\vike-v31-funding-aware\Scripts\python.exe"
$env:PYTHONPATH = (Get-Location).Path

& $venvPython .\scripts\vike_v31_oos_portfolio_mtm.py --predictions "PATH\oos_predictions.csv" --labels "PATH\labels.csv" --mark-manifest ".\research-inputs\mark-manifest.json" --funding-csv ".\research-inputs\funding-settlements.csv" --brackets-manifest ".\research-inputs\maintenance-brackets-dated.json" --output-dir ".\derived\oos-portfolio-mtm\run-01" --leverage 3

Set paths to the user's actual audited development inputs. Do not point at the locked holdout. Leverage is required and has no implicit default.

Outputs:
- portfolio_mtm_report.json
- selected_equity_curve.csv, selected_trades.csv
- all_oos_equity_curve.csv, all_oos_trades.csv

The report contains selected and all-signal replay, each fold independently, liquidation/constraint counts, observed gross leverage, maximum mark-to-market drawdown, maintenance/equity ratio, and block-bootstrap return interval.

## Acceptance

This report is a portfolio risk diagnostic only. It does not approve Logistic Regression, LightGBM, shadow-to-live transition, or trading. The locked holdout remains untouched.
