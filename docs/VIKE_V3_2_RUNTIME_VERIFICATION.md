# Vike V3.2 — End-to-End Integration & Runtime Verification

Status: initial runtime audit; no production behavior changed by this document.

## Guardrails
- Research and Paper mode only. No exchange order placement.
- Shadow predictions remain diagnostic only and must not alter generator or execution decisions.
- Preserve Binance USD-M historical rows; never silently mix another venue into the Binance source namespace.
- Keep the May–October 2026 locked holdout unavailable to training, tuning, feature selection, and acceptance calculations.
- Preserve the 48 closed 15m-bar / 12-hour simulation contract (version 2); PR #76 used 16 bars.

## Runtime snapshot (2026-12-07)
| Area | Evidence | Status |
|---|---|---|
| Render deploy | PR #83 merge c4bfb3e4f4354111d4112ca3cbf73f47ef4685e2; deploy dep-dcbap20u01pc73fpi190 is live | Build/deploy passed |
| Render health | server_failed events report HTTP health check timed out after 5 seconds, followed by server_available | Runtime stability issue |
| Resources | Recent memory samples approximately 145 MB; CPU samples low; no evidence proving OOM | Root cause not proven |
| Market collector | backend/vike_market_monitor.py uses ccxt.binanceusdm and writes exchange=binance_usdm for 15m/1h/4h and funding | Binance-only |
| Collection cadence | Web lifespan starts paper-position monitor only; Vike collector loop is opt-in and is not started by web startup | No continuous Vike collection proven |
| Opportunity capture | POST /api/vike/research/cycle collects, scans closed candles, and persists Donchian-20 events | On-demand path exists |
| Shadow | Diagnostic LR prediction can be attached during opportunity persistence; it does not authorize trades | Shadow only |
| Paper simulation | POST /api/vike/research/simulate runs pending-event simulation | Manual job |
| Labels | POST /api/vike/research/labels/mature matures labels | Manual job |
| Technical ranking | technical_rank_score is used in Vike flow and dashboard | Logic exists; standalone contract needs audit |
| Source split | General exchange default is KuCoin; Vike collector and SQL readers remain Binance USD-M-specific | KuCoin not yet Vike source |

## Runtime failure investigation
Render events on 2026-12-07 at 12:57:25Z and 12:59:19Z report health-check timeouts after five seconds, not OOM kills. Subsequent /api/ready requests returned HTTP 200. Recent app error/warning query returned no matching entries. Evidence suggests intermittent health-probe latency but does not isolate PostgreSQL connection acquisition, threadpool saturation, or platform/network latency.

The application exposes GET /api/health (process liveness) and GET /api/ready (database/schema readiness). Render currently uses /api/ready as its health-check path. Proposed operational change: use /api/health for Render restart/liveness checks while retaining /api/ready as a separately monitored dependency-readiness check. This document does not change Render configuration.

## Required work packages

### V32-01 — Runtime health and observability
- Separate process liveness from dependency readiness in Render configuration.
- Add bounded DB connection/query timeouts and readiness latency visibility.
- Record safe request correlation IDs and timings for health, Vike cycle, simulation, and label jobs.
- Verify transient DB stalls do not create unnecessary service restarts.
- Never log credentials, secrets, or connection strings.
Acceptance: liveness responds within platform timeout; readiness accurately reports DB failure; controlled DB delay/failure is tested; no repeated health-timeout restart during observation.

### V32-02 — Market data runtime
- Keep Binance USD-M separately identified as historical source.
- Implement bounded serialized rate-limit-aware collection scheduling suitable for current Render plan.
- Do not start an unbounded polling loop in every web process.
- Verify eight symbols × 15m/1h/4h, Mark Price and funding coverage independently.
- Report last successful collection, age, gaps, missing symbols/timeframes, and source identity.
- Fail closed on partial collection; never scan stale candles as fresh.
Acceptance: two consecutive complete cycles with coverage reports; no duplicate/conflicting candle identities or incomplete bars; 418/429 cooldown prevents further upstream requests.

### V32-03 — Opportunity and Technical Analyzer contract
- Freeze accepted generator for each evaluation; keep Donchian-20 baseline and OG-02 comparison separate.
- Emit versioned source-linked opportunity records.
- Expose versioned technical payload with features, component scores, rank, and missing-data reasons.
- Preserve causal closed 15m/1h/4h timestamps.
- Never change generator decisions based on Shadow probabilities.
Acceptance: every opportunity references exact 15m candle and closed HTF context; technical output is deterministic and validated; outputs reproducible from stored inputs.

### V32-04 — Shadow, Paper Simulation, and Outcome pipeline
- Preserve Shadow as telemetry only.
- Link Opportunity, prediction, simulation, and matured label with one event identity.
- Keep the 48-bar/12-hour simulation contract and version assumptions.
- Make simulation and label jobs restartable and idempotent.
- Persist run metadata, errors, skipped reasons, and counts.
Acceptance: reruns create no duplicates; no orphan prediction/simulation/label without Opportunity parent; funding/fees/slippage/exit logic auditable; only matured forward-window observations enter live research labels.

### V32-05 — Model Acceptance Gate
- Continue Logistic Regression Shadow only; do not introduce LightGBM.
- Enforce sample-size, walk-forward, OOS support, uplift, uncertainty, and cost-stress criteria.
- Record acceptance/rejection reason and immutable experiment metadata.
- READY must never be interpreted as predictive acceptance.
Acceptance: machine-readable ACCEPT / REJECT / INSUFFICIENT_EVIDENCE; no approval without positive stable cost-aware OOS improvement.

## Execution order
1. V32-01 runtime health and diagnostics.
2. V32-02 market-data cadence and coverage.
3. V32-03 unified opportunity and Technical Analyzer contract.
4. V32-04 restartable Paper/Outcome pipeline.
5. V32-05 acceptance gate and final end-to-end verification.

Each work package requires focused tests and a separate reviewable PR. Production deployment remains manual because Render Auto Deploy is disabled. Do not merge or deploy a package with failing checks.
