-- Vike simulation accounting contract v3 (PR #112)
-- Additive-only schema migration. Existing Paper rows are preserved verbatim.
-- Legacy simulation rows intentionally retain NULL V3 reference/slippage fields.
-- Legacy matured labels receive the compatibility default slippage_r=0; their
-- stored R values are NOT recomputed and must not be treated as measured V3 data.

ALTER TABLE public.vike_paper_simulations
  ADD COLUMN IF NOT EXISTS exit_bar INTEGER,
  ADD COLUMN IF NOT EXISTS slippage_r DOUBLE PRECISION,
  ADD COLUMN IF NOT EXISTS entry_reference_price DOUBLE PRECISION,
  ADD COLUMN IF NOT EXISTS exit_reference_price DOUBLE PRECISION;

ALTER TABLE public.vike_matured_labels
  ADD COLUMN IF NOT EXISTS slippage_r DOUBLE PRECISION NOT NULL DEFAULT 0;

COMMENT ON COLUMN public.vike_paper_simulations.exit_bar IS
  'V3 one-based exit bar index; NULL on legacy rows.';
COMMENT ON COLUMN public.vike_paper_simulations.slippage_r IS
  'V3 slippage cost in R; NULL on legacy rows, not retroactively inferred.';
COMMENT ON COLUMN public.vike_paper_simulations.entry_reference_price IS
  'V3 unslipped entry reference price; NULL on legacy rows.';
COMMENT ON COLUMN public.vike_paper_simulations.exit_reference_price IS
  'V3 unslipped exit reference price; NULL on legacy rows.';
COMMENT ON COLUMN public.vike_matured_labels.slippage_r IS
  'V3 slippage cost in R; legacy compatibility default is zero and stored net_r is not recomputed.';
