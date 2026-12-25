# Vike Binance USD-M Market Monitor

## Purpose and safety boundary

This is a read-only public market-data collector for the Vike research pipeline.
It does not request API keys and contains no order-placement code. It does not
open paper positions or let ML predictions change technical ranking.

The collector supports three explicitly isolated public perpetual-data sources:
Bybit Linear, KuCoin Futures, and Binance USD-M. The application default remains
Bybit Linear; selecting Binance for this collector requires the explicit
--provider binance argument and does not change the application exchange
default or the global supported-exchange list.

For Binance USD-M, the fixed eight-symbol universe is collected on 15m, 1h, and
4h, plus public funding-rate observations. Only candles whose full timeframe
has elapsed are persisted. Repeated collection of the same candle or funding
timestamp is idempotent. Every stored row and run is namespaced by its source
exchange, so Binance data cannot be read as Bybit or KuCoin data.

## Storage

The collector creates three additive tables:

- `vike_market_candles`: normalized closed OHLCV bars and their close timestamps.
- `vike_funding_observations`: timestamped funding rate and optional mark price.
- `vike_market_monitor_runs`: per-cycle counts, status, and sanitized error types.

It does not backfill the locked research holdout. This collector is intended for
forward live observations; historical research must use the separately governed
development dataset and its manifest.

## Run manually

One bounded Binance USD-M collection cycle (explicit source selection):

```powershell
python -m backend.vike_market_monitor --once --provider binance
```

Continuous polling is deliberately opt-in and must also name the source:

```powershell
python -m backend.vike_market_monitor --loop --provider binance --interval-seconds 60
```

Omitting --provider preserves the configured default (Bybit Linear). The
Binance option is a separate public-data collection lane; it does not enable
Binance for application trading, change SUPPORTED_EXCHANGES, or place orders.

The loop applies bounded exponential backoff after partial/failed cycles. Do not
enable it as a production worker until the hosting plan, resource budget,
database retention, backup/restore, and operational alerting are reviewed.

## Current scope and limitations

- Public REST polling only; no WebSocket stream in this first increment.
- Funding observations use the exchange's current public funding endpoint; they
  are not a historical funding archive or independent funding attestation.
- No liquidation/maintenance-margin model is inferred from this feed.
- This is a market-data foundation, not a strategy approval or a trading signal.
