# Vike Binance USD-M Market Monitor

## Purpose and safety boundary

This is a read-only public market-data collector for the Vike research pipeline.
It does not request API keys and contains no order-placement code. It does not
open paper positions or let ML predictions change technical ranking.

The first implementation collects Binance USD-M perpetual OHLCV for the fixed
eight-symbol universe on 15m, 1h, and 4h, plus public funding-rate observations.
Only candles whose full timeframe has elapsed are persisted. Repeated collection
of the same candle or funding timestamp is idempotent.

## Storage

The collector creates three additive tables:

- `vike_market_candles`: normalized closed OHLCV bars and their close timestamps.
- `vike_funding_observations`: timestamped funding rate and optional mark price.
- `vike_market_monitor_runs`: per-cycle counts, status, and sanitized error types.

It does not backfill the locked research holdout. This collector is intended for
forward live observations; historical research must use the separately governed
development dataset and its manifest.

## Run manually

One bounded collection cycle:

```powershell
python -m backend.vike_market_monitor --once
```

Continuous polling is deliberately opt-in:

```powershell
python -m backend.vike_market_monitor --loop --interval-seconds 60
```

The loop applies bounded exponential backoff after partial/failed cycles. Do not
enable it as a production worker until the hosting plan, resource budget,
database retention, backup/restore, and operational alerting are reviewed.

## Current scope and limitations

- Public REST polling only; no WebSocket stream in this first increment.
- Funding observations use the exchange's current public funding endpoint; they
  are not a historical funding archive or independent funding attestation.
- No liquidation/maintenance-margin model is inferred from this feed.
- This is a market-data foundation, not a strategy approval or a trading signal.
