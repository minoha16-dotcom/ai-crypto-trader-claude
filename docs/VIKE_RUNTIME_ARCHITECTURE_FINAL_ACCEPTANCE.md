# Vike Runtime Architecture Final Acceptance

## Purpose

This acceptance suite verifies the persisted Paper runtime lifecycle and the V3 accounting contract across the opportunity, Shadow, Paper position, simulation, and matured-label records. It is test and audit coverage only; it does not change signal generation, trade decisions, risk limits, or exchange execution.

## Required invariants

1. A Paper lifecycle row is created only for an opportunity whose `created_at_ms` is at or after `lifecycle_enabled_from_ms`.
2. An immature opportunity remains `OPEN`; each later invocation may advance `mark_price`, `mark_time_ms`, and `bars_observed` from fully closed 15m candles only.
3. A completed simulation closes the same lifecycle row and retains the same `event_key` across opportunity, simulation, and matured label.
4. V3 rows require reference prices, non-null fee/slippage/funding components, a one-based `exit_bar`, and the 48-bar / 720-minute horizon contract.
5. V3 net accounting is `gross_r - fees_r - slippage_r - funding_r`. Funding is a signed cost: positive is a debit and negative is a credit.
6. V2 records remain immutable historical evidence. Their NULL reference/slippage/exit-bar fields are not backfilled or reinterpreted as V3.
7. A clean zero-event scan may complete operationally as `NO_SIGNAL`, but its audit verdict remains `REJECTED`; the exception applies only to an empty, error-free scan with all upstream stages completed and exactly the expected empty-scope V3 blockers. It must never waive V3 acceptance when an opportunity exists.

## Test coverage

- `tests/test_vike_runtime_architecture_acceptance.py`
  - clean `NO_SIGNAL` classification
  - rejects real opportunities, additional blockers, or incomplete upstream stages
- `tests/test_postgres_integration.py::test_postgres_vike_runtime_lifecycle_v3_acceptance_and_legacy_isolation`
  - PostgreSQL lifecycle creation after activation
  - OPEN mark and bar-count progression
  - CLOSED transition and event-key linkage
  - V3 fees, slippage, funding, reference-price, exit-bar, and net-R verification
  - Full-row V2 simulation and matured-label snapshots compared before/after V3 processing (all persisted columns), plus exclusion from the V3-scoped acceptance report

## Execution

Run the pure acceptance tests:

```powershell
pytest -q tests/test_vike_runtime_architecture_acceptance.py
```

Run the focused PostgreSQL runtime integration test against a disposable CI database:

```powershell
pytest -q tests/test_postgres_integration.py -k vike_runtime_lifecycle_v3_acceptance
```

Then run the full required gates:

```powershell
pytest -q
pytest -q tests/test_postgres_integration.py
```

The repository's existing `strategy-validation` workflow remains a required independent gate. Do not point destructive PostgreSQL integration fixtures at the production Supabase database.

## Explicit non-goals

- No production data writes, migration, backfill, or historical record repair.
- No Render deployment.
- No live orders or exchange execution.
- No change to Donchian-20, indicators, entry/exit rules, risk controls, model behavior, or the locked May–October 2026 holdout.
- The simulation horizon remains 48 closed 15m bars (12 hours).
