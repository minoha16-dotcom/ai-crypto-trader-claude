# Vike opportunity and paper research engine

This module is separate from the production paper-trading ledger. It never
creates rows in `trades`, calls `open_trade`, or submits exchange orders.

- Opportunity events use the existing closed 15m Donchian-20 candidate producer.
- Every event has a deterministic key: venue, symbol, side, timeframe,
  signal close timestamp, and generator identity.
- An event is accepted only if its source 15m candle is already present in
  `vike_market_candles`.
- Forward research ingestion starts at 2026-11-01 UTC. The locked
  2026-05-01 through 2026-10-31 historical holdout is never loaded.
- Paper simulation uses 1.5 ATR stop, 3 ATR target, 16-bar maximum horizon,
  taker fee and slippage assumptions, and conservative stop-first handling
  when stop and target are both touched in one OHLC candle.
- Funding is charged/credited only from stored public funding observations.
  Missing historical interval rates are not fabricated; this remains a
  known simulation limitation.
- Labels are emitted only after the simulated exit has matured. Training
  eligibility remains disabled for forward observations; do not train from
  this online store.
