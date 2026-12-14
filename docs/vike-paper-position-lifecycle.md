# Vike Paper position lifecycle and dashboard

## Data contract

The Vike Research panel reads only persisted PostgreSQL records:

- Open positions: `vike_paper_positions`, keyed by the canonical `event_key`.
- Closed positions: `vike_paper_simulations` with `status='CLOSED'`, joined to the existing opportunity and matured-label rows.
- Open-position marks: the latest fully closed stored 15-minute candle close for the same source exchange and symbol. This is a research mark, not a live executable quote.
- Closed accounting: display the stored `gross_r`, `fees_r`, `slippage_r`, `funding_r`, and `net_r` without recomputing or rewriting historical rows.

API routes (dashboard Basic Auth applies):

- `GET /api/vike/research/positions/open?limit=50`
- `GET /api/vike/research/positions/closed?limit=50`

Both responses declare `mode=PAPER_ONLY` and `live_orders_enabled=false`.

## No-backfill protection

The additive migration creates `vike_paper_position_config.lifecycle_enabled_from_ms` once.
Only opportunity events whose `created_at_ms` is at or after this activation timestamp
receive a new lifecycle row. Older pending events are not reconstructed as open positions.
Existing closed simulation rows remain visible as stored history; their accounting values
and labels are not modified.

The lifecycle table is separate from `vike_paper_simulations` because the existing
simulation processor treats any simulation row as a completed event. Open lifecycle
rows therefore cannot block the existing 48-closed-bar evaluator from progressing.

## Lifecycle

1. A new post-activation opportunity remains linked to its canonical event key.
2. While fewer than 48 contiguous closed 15-minute bars are available and no barrier is
   reached, the processor upserts its OPEN lifecycle row and last closed-candle mark.
3. When STOP, TARGET, or the 48th-bar TIME exit is reached, the existing simulation
   accounting is persisted once in `vike_paper_simulations`; the lifecycle row changes
   to CLOSED and links by `event_key`.
4. Matured labels continue through the existing label pipeline. This UI does not change
   model eligibility or acceptance criteria.

The evaluator's current STOP-first same-bar rule, 48-bar/12-hour horizon, funding,
fees, slippage, and `net_r = gross_r - fees_r - slippage_r - funding_r` accounting
remain unchanged.

## Deployment sequence

1. Review and pass GitHub Actions (`pytest` and `postgres-integration`).
2. Apply `supabase/migrations/20261214090000_vike_paper_position_lifecycle.sql`
   to Supabase PostgreSQL after explicit approval.
3. Deploy the application code to Render manually (Auto Deploy remains disabled).
4. Verify `/api/health`, `/api/ready`, both authenticated position endpoints, and
   the dashboard tables.
5. Keep the system Paper/Research only. No historical backfill, live orders, or risk
   parameter changes are part of this feature.
