# Vike opportunity and paper research engine

This module is separate from the production paper-trading ledger. It never
creates rows in `trades`, calls `open_trade`, or submits exchange orders.

## Event capture and lineage

- Opportunity events use the existing closed 15m Donchian-20 candidate producer.
- Every event has a deterministic key: venue, symbol, side, timeframe,
  signal close timestamp, and generator identity.
- An event is accepted only if its source 15m candle is already present in
  `vike_market_candles`.
- Forward research ingestion starts at 2026-11-01 UTC. The locked
  2026-05-01 through 2026-10-31 historical holdout is never loaded.

## Paper simulation assumptions

- 1.5 ATR stop, 3 ATR target, 16-bar maximum horizon.
- Taker fee and adverse slippage applied on entry and exit.
- Conservative stop-first handling when stop and target are both touched in
  one OHLC candle.
- Funding is charged/credited only from stored public funding observations.
  Missing historical interval rates are not fabricated.
- Simulation output is written only to `vike_paper_simulations`, not to the
  production paper-position journal.

## Labels and model evaluation

- A label is emitted only after the full fixed horizon has elapsed and the
  simulation is closed.
- Forward online labels are explicitly marked training-ineligible.
- Offline Logistic Regression evaluation is provided by
  `scripts/vike_lr_walk_forward.py`. Install optional research packages with
  `pip install -r requirements-research.txt`.
- The evaluator rejects the entire input if any signal or label maturity time
  reaches 2026-05-01 UTC. It uses expanding chronological folds, evaluates
  OOS ROC-AUC and top-tercile net-R uplift, and writes a report only.
- It does not create or deploy a model artifact. Existing runtime remains
  diagnostic-only Shadow; predictions cannot change technical ranking.
