# Vike opportunity and paper research engine

This module is separate from the production paper-trading ledger. It never
creates rows in `trades`, calls `open_trade`, or submits exchange orders.

## Two strictly separate data lanes

### Forward Paper observation lane

- Opportunity events use the existing closed 15m Donchian-20 candidate producer.
- Every event has a deterministic key: venue, symbol, side, timeframe,
  signal close timestamp, and generator identity.
- An event is accepted only if its source 15m candle is already present in
  `vike_market_candles`.
- Forward research ingestion starts at 2026-11-01 UTC. The locked
  2026-05-01 through 2026-10-31 historical holdout is never loaded.
- These observations support operational monitoring, isolated Paper
  simulations, matured outcome labels, and prospective research only.
- Forward labels are `training_eligible=0`; they must not be added to the
  historical development CSV or used to fit, tune, select, or validate the
  current Logistic Regression experiment.

### Historical development / WFO lane

- The development cutoff is 2026-05-01T00:00:00Z (exclusive).
- Only independently sourced, matured historical development labels with
  `training_eligible=1` may enter the evaluator.
- The evaluator rejects the entire input if any signal, feature-availability,
  or label-maturity timestamp is at or after the cutoff.
- Feature availability must be no later than signal time. For each expanding
  WFO fold, every training label must mature strictly before the first OOS
  signal in that fold.
- Reports are grouped independently by `symbol × side`. Each group needs at
  least 200 qualified rows, three valid chronological OOS folds, at least 100
  matured training rows per fold, and at least 30 OOS rows per fold. Groups
  that fail any condition are explicitly rejected, not silently pooled.
- The evaluator reports OOS ROC-AUC and top-tercile net-R uplift. It creates no
  model artifact and grants no production or trading authority.

The two lanes must not be merged by simply changing timestamps or eligibility
flags. Forward Paper observations cannot become historical development data.

## Paper simulation assumptions

- Simulation contract v2: 1.5 ATR stop, 3 ATR target, 48 closed 15m bars
  (12-hour maximum horizon). STOP/TARGET may close earlier; TIME exits occur
  at the close of bar 48.
- **Compatibility note:** PR #76 originally specified a 16-bar (4-hour)
  maximum horizon. New simulations use 48 bars. Existing simulation rows are
  immutable historical records; their `assumptions_json` retains the original
  horizon and must not be silently reinterpreted or pooled with v2 results.
  Every new row records `simulation_contract_version=2`,
  `horizon_bars=48`, `horizon_minutes=720`, and
  `legacy_pr76_horizon_bars=16`.
- Taker fee and adverse slippage applied on entry and exit.
- Conservative stop-first handling when stop and target are both touched in
  one OHLC candle.
- Funding is charged/credited only from stored public funding observations.
  Missing historical interval rates are not fabricated.
- Simulation output is written only to `vike_paper_simulations`, not to the
  production paper-position journal.
- Simulation maturity is incremental: inspect each next contiguous, fully
  closed 15m candle in order. STOP/TARGET closes on the first qualifying bar
  without waiting for the remaining horizon; if neither barrier is hit, the
  event remains pending until all 48 bars are closed, then exits at bar 48.
  Missing/gapped candles are never bridged. Acceptance reports immature pending
  opportunities separately and blocks only when an opportunity is mature but
  still lacks its simulation. Existing pre-v2 rows remain immutable and are
  not reinterpreted under the v2 horizon.

## Running the research evaluator

Install optional research packages with
`pip install -r requirements-research.txt`.

The input CSV must contain `signal_time_ms`,
`feature_available_time_ms`, `matured_at_ms`, `training_eligible`,
`symbol`, `side`, `label`, `net_r`, and all raw feature columns.

```powershell
python .\scripts\vike_lr_walk_forward.py --input .\data\historical_development_labels.csv --output .\reports\vike_lr_wfo.json
```

The report is diagnostic only. Existing runtime remains Shadow-only;
predictions cannot change technical ranking. Do not deploy or promote a model
based solely on this report.
