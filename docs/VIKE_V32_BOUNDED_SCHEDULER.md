# Vike bounded cycle scheduler

This workflow runs exactly one authenticated `POST /api/vike/research/cycle`
per scheduled invocation. It does not start a worker, daemon, or in-process
polling loop.

## Required GitHub Actions secrets

Configure these repository or environment secrets before enabling scheduled
collection:

- `VIKE_BASE_URL`: production API origin, e.g.
  `https://ai-crypto-trader-claude.onrender.com` (HTTPS required).
- `VIKE_DASHBOARD_USERNAME`: the existing dashboard Basic Auth username.
- `VIKE_DASHBOARD_PASSWORD`: the existing dashboard Basic Auth password.

Never place credentials in workflow YAML, repository variables, or committed
files. The API currently applies the same Basic Auth middleware to Vike
research routes as to the dashboard.

## Runtime bounds

- Schedule: every 15 minutes; GitHub-hosted schedule delivery is best-effort.
- Concurrency group prevents overlapping scheduled/manual runs.
- Job timeout: 8 minutes; HTTP request timeout: 7 minutes.
- Exactly one collection-cycle request per job; no automatic HTTP retries.
- Response JSON is retained as a 14-day workflow artifact.
- The endpoint itself performs one bounded collector pass and does not start
  the optional CLI polling loop.

A failed HTTP request fails the job. Review the sanitized server logs and
workflow artifact before manually re-running. Do not add automatic retries
until the API accepts and enforces an idempotency key for collection runs.

## Safety

The cycle uses the existing Binance USD-M Vike collector. It does not migrate
or rewrite historical Binance rows, and it does not enable KuCoin collection.
KuCoin must receive its own exchange namespace and source-aware event lineage
in a separate migration. No exchange orders are submitted; Shadow remains
diagnostic-only and Paper remains isolated from the production trades ledger.
