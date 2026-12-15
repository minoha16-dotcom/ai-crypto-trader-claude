-- Durable, provider-scoped Vike market-data rate-limit cooldowns.
-- Additive only: does not modify candle, funding, opportunity, or label history.

CREATE TABLE IF NOT EXISTS public.vike_market_data_cooldowns (
  exchange TEXT PRIMARY KEY,
  retry_after_ms BIGINT NOT NULL,
  reason TEXT NOT NULL,
  status_code INTEGER,
  updated_at_ms BIGINT NOT NULL
);

COMMENT ON TABLE public.vike_market_data_cooldowns IS
  'Durable provider-specific exchange rate-limit deadlines; collectors must not send requests before retry_after_ms.';
COMMENT ON COLUMN public.vike_market_data_cooldowns.retry_after_ms IS
  'UTC Unix epoch milliseconds; survives worker restarts and supersedes process-local monotonic cooldown state.';
