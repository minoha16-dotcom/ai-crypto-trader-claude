# Vike Opportunity Scanner and ML Shadow Integration

## Product behavior

The Vike opportunity scanner is available independently of Logistic Regression.
A missing, disabled, or invalid model artifact must not block public-market
opportunity discovery.

The scanner is fixed to:

- Binance USD-M perpetual public market data.
- Eight symbols: BTCUSDT, ETHUSDT, BNBUSDT, SOLUSDT, XRPUSDT,
  DOGEUSDT, ADAUSDT, and LINKUSDT.
- Donchian-20 events on fully closed 15m candles.
- Fully closed 1h and 4h context, with causal timestamp checks.

The scanner returns current candidates and ranks them using a deterministic
technical heuristic. It is an ordering aid only, not a calibrated probability,
expected return, profitability claim, model acceptance result, or trade signal.

## Technical ranking policy

The score is bounded from 0 to 100 and is composed of:

| Component | Weight | Rule |
|---|---:|---|
| Directional momentum | 30 | Agreement of direction-adjusted 15m returns over 1, 4, and 16 bars |
| Higher-timeframe alignment | 40 | Agreement of direction-adjusted 1h/4h returns over 1 and 4 bars |
| Relative volume | 20 | Volume ratio, capped at 2.0 |
| Breakout extension | 10 | Close extension beyond the relevant Donchian-20 boundary, capped at 0.5 channel units |

The policy identifier is `TECHNICAL_HEURISTIC_V1_NOT_A_PROBABILITY`.
The score is intentionally transparent and does not depend on training labels
or a model probability. It must not be optimized against the locked holdout.

## Shadow observation journal

Every fresh candidate is recorded in `vike_shadow_observations` using a
unique event key composed of symbol, side, timeframe, and signal candle close.
Repeated scans of the same event do not create duplicate observations.

The journal stores the technical score, feature hash, candidate payload, and
optional model metadata. `outcome_status=PENDING` means no forward outcome has
been independently measured. The scanner does not invent wins, losses, PnL,
or R-multiples and does not automatically convert observations into paper trades.

Authenticated read endpoint:

- `GET /api/vike/observations?limit=50&offset=0`

## Optional Logistic Regression Shadow telemetry

When both `ML_SHADOW_MODE_ENABLED=true` and a valid
`ML_SHADOW_MODEL_PATH` are configured, the scanner additionally runs the
existing exact-schema Direction-Aligned Logistic Regression inference and
records each unique prediction in `ml_shadow_predictions`.

This is permitted for diagnostic observation before profitability is proven.
The probability is displayed and stored separately, but it never affects the
technical ranking, scanner filters, paper-trade decisions, risk sizing, or
exchange actions. A missing or invalid artifact simply leaves model telemetry
unavailable; the opportunity scanner continues.

The model scope remains Binance USD-M perpetual 15m with closed 1h/4h context.
Its exact 14 raw feature inputs are:

- `ret_1`, `ret_4`, `ret_16`
- `atr_pct`, `donchian_width_pct`, `channel_position`
- `volume_ratio`, `rsi14` (normalized to [0, 1])
- `hour_sin`, `hour_cos` (UTC)
- `htf_1h_ret_1`, `htf_1h_ret_4`
- `htf_4h_ret_1`, `htf_4h_ret_4`

The model probability is not a calibrated profit probability and must not be
presented as one. The previous Direction-Aligned OOS experiment did not meet
model acceptance criteria; this integration does not change that verdict.

## API

- `POST /api/vike/scan?symbols=BTCUSDT,ETHUSDT` scans and ranks candidates.
- `GET /api/vike/observations` reads the deduplicated observation journal.
- `GET /api/ml-shadow/status` reports optional model configuration.
- `GET /api/ml-shadow/predictions` reads model-only prediction records.

All routes require dashboard authentication except health/readiness routes.

## Safety and data limitations

- Research and monitoring only. No exchange private endpoints or orders.
- The Vike scanner does not call `open_trade`, `close_trade`, position sizing,
  or paper-trade APIs.
- `trading_enabled=false` and `trade_decision_changed=false` are explicit
  response fields.
- Model inference is optional and never controls the technical rank.
- The scanner uses public Binance Futures klines; candle provenance is not an
  independently audited historical dataset attestation.
- The event journal records observations, not realized outcomes. Outcome
  measurement requires a separately reviewed, causal forward-evaluation
  process before any performance claims.
- No access to the locked research holdout is required or permitted for this
  runtime scanner.
- Funding, fees, slippage, maintenance margin, leverage, isolated-wallet
  evolution, and liquidation are not simulated by this opportunity scanner.
- Keep live order execution disabled. Do not connect the Shadow output to
  paper or live entry decisions.
