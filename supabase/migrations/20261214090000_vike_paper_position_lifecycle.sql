-- Vike Paper position lifecycle (additive-only).
-- Existing opportunity, simulation, and matured-label rows are never rewritten.
-- The activation timestamp prevents historical pending events from being
-- reconstructed as open positions when this feature is first installed.

CREATE TABLE IF NOT EXISTS public.vike_paper_position_config (
  config_key TEXT PRIMARY KEY,
  config_value BIGINT NOT NULL
);

INSERT INTO public.vike_paper_position_config(config_key, config_value)
VALUES (
  'lifecycle_enabled_from_ms',
  FLOOR(EXTRACT(EPOCH FROM clock_timestamp()) * 1000)::BIGINT
)
ON CONFLICT (config_key) DO NOTHING;

CREATE TABLE IF NOT EXISTS public.vike_paper_positions (
  event_key TEXT PRIMARY KEY
    REFERENCES public.vike_opportunity_events(event_key),
  source_exchange TEXT NOT NULL,
  market_scope TEXT NOT NULL,
  symbol TEXT NOT NULL,
  side TEXT NOT NULL CHECK (side IN ('LONG', 'SHORT')),
  timeframe TEXT NOT NULL,
  signal_time_ms BIGINT NOT NULL,
  opened_at_ms BIGINT NOT NULL,
  entry_price DOUBLE PRECISION NOT NULL,
  stop_price DOUBLE PRECISION NOT NULL,
  target_price DOUBLE PRECISION NOT NULL,
  mark_price DOUBLE PRECISION,
  mark_time_ms BIGINT,
  bars_observed INTEGER NOT NULL DEFAULT 0,
  data_status TEXT NOT NULL DEFAULT 'WAITING_FOR_CLOSED_BAR',
  status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'CLOSED')),
  exit_reason TEXT,
  exit_price DOUBLE PRECISION,
  exit_time_ms BIGINT,
  created_at_ms BIGINT NOT NULL,
  updated_at_ms BIGINT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_vike_paper_positions_status_time
  ON public.vike_paper_positions(status, signal_time_ms DESC);

COMMENT ON TABLE public.vike_paper_positions IS
  'Additive Vike Paper lifecycle state for events created after lifecycle_enabled_from_ms; not a live exchange position ledger.';
COMMENT ON COLUMN public.vike_paper_positions.mark_price IS
  'Latest stored fully closed 15m candle close, not a live ticker or executable price.';
COMMENT ON COLUMN public.vike_paper_positions.data_status IS
  'OK, DATA_GAP, or WAITING_FOR_CLOSED_BAR; UI must disclose stale or incomplete marks.';
