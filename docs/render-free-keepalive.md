# Render Free keep-alive (temporary)

## Purpose

The repository remains on Render Free while Vike Paper/Research runtime is validated.
A scheduled GitHub Actions workflow sends a lightweight HTTPS GET to
`/api/health` every 10 minutes using the existing `VIKE_BASE_URL` repository
secret. The endpoint is public and returns liveness metadata only; this request
does not queue a Vike cycle, access trading routes, or submit exchange orders.

## Schedule and resource budget

- Render Free may spin down after 15 consecutive minutes without inbound HTTP
  requests or WebSocket messages.
- The keep-alive cadence is 10 minutes (best effort, not an exact timer).
- Continuous uptime would consume approximately 720 instance-hours in a
  30-day month or 744 in a 31-day month for one continuously awake instance.
- Render's 750-hour allowance is shared at the workspace level. Other services,
  restarts, or schedule delays can affect the remaining margin.

## Important limitations

This is a temporary cost-control measure, not a 24/7 guarantee. GitHub Actions
scheduled workflows may be delayed or skipped, and Render may restart a Free
service at any time. A health ping can reduce idle spin-down but cannot prevent
restarts, guarantee a running Vike task, or provide exchange-grade stop-loss
protection.

The separate `vike-bounded-market-cycle.yml` remains scheduled every 15 minutes.
It submits/resumes the durable Vike cycle through the authenticated API. Its
short runner window only monitors checkpoints; PostgreSQL remains authoritative
and the next scheduled run resumes an unfinished or retryable cycle.

The separate `free-position-monitor.yml` is a legacy paper-position monitor
for the `trades` ledger. Its opt-in safeguards remain unchanged. It is not the
Vike opportunity/simulation lifecycle and is not enabled by this keep-alive.

## Required repository setting

Set the existing Actions secret `VIKE_BASE_URL` to the HTTPS Render service
base URL (no trailing slash required). The keep-alive does not need dashboard
credentials because `/api/health` is intentionally public.

## Exit criteria for the temporary arrangement

Move to a paid Render Background Worker only after the Paper runtime, durable
position lifecycle, dashboard views, restart recovery, and a seven-day
operational acceptance period pass. Until then, keep all execution Paper /
Research only and do not enable live orders.
