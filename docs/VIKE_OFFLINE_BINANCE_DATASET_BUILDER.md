# Offline Binance USD-M historical dataset builder

This builder is a separate, read-only historical lane. It does not call the
database, alter the live Paper lane, read the locked May–October 2026 holdout,
or create a model artifact. It uses the current VIKE v3 simulation primitives
for 1.5 ATR stop, 3 ATR target, 48 contiguous closed 15m bars, stop-first
same-bar handling, adverse entry/exit slippage, and gross/fees/slippage/funding
net-R accounting.

## Inputs

All inputs are normalized CSV extracts created from independently audited
Binance USD-M source files:

- Events: `event_key,symbol,side,signal_time_ms,feature_available_time_ms,entry_price,atr,feature_json,funding_coverage_verified`.
  Optional source identity fields must be `binance_usdm` and
  `BINANCE_USDM_PERPETUAL`. `feature_json` must contain every
  `RAW_FEATURE_NAMES` value. Coverage attestation must be the literal
  `true`; otherwise the event is rejected.
- Candles: `symbol,open_time_ms,close_time_ms,open,high,low,close`.
  Each event requires a contiguous closed 15m prefix after its signal. A
  missing bar is not bridged. STOP/TARGET may mature early; TIME requires
  exactly 48 bars.
- Funding: `symbol,funding_time_ms,funding_rate,mark_price`. Every supplied
  observation strictly after the signal and at or before actual exit must have finite rate, timestamp and positive
  finite mark price. Missing mark prices are rejected, never replaced by entry
  price. An empty interval is accepted only when the event-level independent
  coverage attestation is true.

The attestation is a strict input contract, not a claim that this script
independently proves source archive completeness. The upstream evidence process
must establish it before setting the field to true.

## Run

```powershell
python .\\scripts\\vike_offline_historical_dataset.py `
  --events .\\data\\binance_events.csv `
  --candles .\\data\\binance_15m.csv `
  --funding .\\data\\binance_funding.csv `
  --output .\\derived\\binance_historical_labels.csv `
  --report .\\reports\\binance_historical_labels_report.json
```

Default cost assumptions are 5 bps per side for fees and 2 bps per side for
slippage. Override explicitly with `--fee-rate` and `--slippage-rate` only
when the source methodology requires it.

## Output and gates

The output preserves the required source `event_key` for every label, alongside event identity, maturity timestamps, exit reason/bar,
accounting components, binary label and raw features. The report includes the
dataset SHA-256 and rejected-row reasons. `BUILT_NOT_APPROVED` means only that
the builder emitted rows; it is not model approval.

Before Logistic Regression training:
1. Independently verify monthly source completeness and funding coverage.
2. Confirm the builder report has no unresolved evidence blockers.
3. Audit rejection reasons and accepted counts by symbol/month/side.
4. Verify output SHA-256 and preserve source manifests/provenance.
5. Run the existing leakage-guarded three-fold WFO and double-cost stress.
6. Keep May–October 2026 holdout sealed and all forward Paper rows ineligible.

Maintenance brackets are deliberately outside this v1 label contract. The
result is not a liquidation-aware simulation and must not be described as one.
Bybit and KuCoin data are not accepted into this Binance-only artifact.
