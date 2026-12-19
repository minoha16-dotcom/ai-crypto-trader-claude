"""Authenticated durable Vike research-cycle orchestration."""
import asyncio
from contextlib import contextmanager
import json
import logging
import math
import threading
import time
import uuid

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse

from .database import connect, connect_lock, _is_postgres
from .vike_market_monitor import (
    DEFAULT_PROVIDER, SYMBOLS, TIMEFRAMES, TIMEFRAME_MS,
    collect_once, ensure_market_monitor_schema, provider_identity,
)
from .vike_research import (
    ensure_research_schema, list_closed_paper_positions, list_open_paper_positions,
    mature_labels, persist_candidates, research_status, simulate_pending_events,
)
from .vike_acceptance_readonly import acceptance_report_read_only
from .vike_live import scan_vike_candidates

router = APIRouter(prefix="/api/vike/research", tags=["vike-research"])
_VIKE_CYCLE_ADVISORY_LOCK_KEY = 721904222
_SQLITE_CYCLE_LOCK = threading.Lock()
_ACTIVE_CYCLE_TASKS = {}
logger = logging.getLogger("ai_crypto_trader.vike_research")
# Eight symbols x (15m/1h/4h candles + funding) are fetched sequentially.
# Allow a bounded 12-minute window for provider latency and batch persistence.
MARKET_COLLECTION_TIMEOUT_SECONDS = 720
OPPORTUNITY_SCAN_TIMEOUT_SECONDS = 90
PAPER_SIMULATION_LIMIT = 25
MATURED_LABEL_LIMIT = 50
FUNDING_MAX_AGE_MS = 24 * 60 * 60 * 1000
MIN_CLOSED_CANDLES_BY_TIMEFRAME = {"15m": 55, "1h": 5, "4h": 5}
VALIDATION_CANDLE_LIMIT_BY_TIMEFRAME = {"15m": 160, "1h": 80, "4h": 80}
CYCLE_STAGE_ORDER = (
    "market_collection", "market_validation", "opportunity_shadow",
    "simulation", "labels", "acceptance",
)


def _is_clean_no_signal(acceptance, opportunity_result, stages):
    """Recognize a healthy scan with zero fresh events without weakening acceptance."""
    counts = acceptance.get("counts", {})
    blockers = set(acceptance.get("blockers", []))
    expected_empty_scope_blockers = {
        "v3_simulations_present",
        "v3_simulation_accounting_valid",
        "v3_matured_label_accounting_valid",
    }
    return (
        opportunity_result.get("candidate_count") == 0
        and not opportunity_result.get("errors")
        and counts.get("opportunities", 0) == 0
        and counts.get("shadow_observations", 0) == 0
        and counts.get("paper_simulations", 0) == 0
        and counts.get("matured_labels", 0) == 0
        and blockers == expected_empty_scope_blockers
        and all(stages.get(name, {}).get("status") == "COMPLETED" for name in (
            "market_collection", "market_validation", "opportunity_shadow",
            "simulation", "labels",
        ))
    )


MATURITY_ACCEPTANCE_BLOCKERS = frozenset({
    "v3_simulations_present",
    "v3_simulation_accounting_valid",
    "v3_matured_label_accounting_valid",
})


def _is_waiting_for_maturity(cycle):
    """Distinguish expected forward label maturity from an execution failure."""
    if not isinstance(cycle, dict):
        return False
    if cycle.get("status") != "RETRYABLE" or cycle.get("error_type") != "AcceptanceRejected":
        return False
    results = cycle.get("results") or {}
    acceptance = results.get("acceptance") or {}
    simulation = results.get("simulation") or {}
    counts = acceptance.get("counts") or {}
    blockers = set(acceptance.get("blockers") or [])
    try:
        pending_maturity = int(simulation.get("pending_maturity") or 0)
        opportunities = int(counts.get("opportunities") or 0)
        v3_simulations = int(counts.get("v3_simulations") or 0)
        v3_labels = int(counts.get("v3_matured_labels") or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    return (
        pending_maturity > 0
        and opportunities > 0
        and v3_simulations == 0
        and v3_labels == 0
        and blockers == MATURITY_ACCEPTANCE_BLOCKERS
    )


class MarketDataCoverageError(RuntimeError):
    def __init__(self, report):
        self.report = report
        super().__init__("Vike market-data coverage gate rejected the source snapshot")


class OpportunityScanUnavailable(RuntimeError):
    """Safe, structured diagnostic for an incomplete per-symbol opportunity scan."""

    error_code = "OPPORTUNITY_SCAN_DATA_UNAVAILABLE"

    def __init__(self, diagnostics):
        self.diagnostics = diagnostics
        super().__init__(self.error_code)


def _log_cycle_stage(cycle_id, stage, started_at, **safe_fields):
    elapsed_ms = int((time.monotonic() - started_at) * 1000)
    fields = " ".join(
        f"{key}={value}" for key, value in sorted(safe_fields.items())
        if key in {"status", "error_type", "error_code", "timeout_seconds"}
    )
    logger.info(
        "vike_cycle_stage stage=%s cycle_id=%s elapsed_ms=%s%s",
        stage, cycle_id, elapsed_ms, f" {fields}" if fields else "",
    )


def ensure_cycle_schema():
    """Add a durable checkpoint record for each bounded research cycle."""
    with connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS vike_research_cycles (
            cycle_id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL, current_stage TEXT NOT NULL,
            source_exchange TEXT NOT NULL, market_scope TEXT NOT NULL,
            stage_state_json TEXT NOT NULL, result_json TEXT NOT NULL,
            error_type TEXT, created_at_ms BIGINT NOT NULL,
            updated_at_ms BIGINT NOT NULL, started_at_ms BIGINT,
            finished_at_ms BIGINT
        )""")


@contextmanager
def _cycle_guard():
    """Hold a session advisory lock across all async stage work."""
    if _is_postgres():
        with connect_lock() as db:
            row = db.execute(
                "SELECT pg_try_advisory_lock(?) AS acquired",
                (_VIKE_CYCLE_ADVISORY_LOCK_KEY,),
            ).fetchone()
            acquired = bool(row["acquired"])
            try:
                yield acquired
            finally:
                if acquired:
                    released = db.execute(
                        "SELECT pg_advisory_unlock(?) AS released",
                        (_VIKE_CYCLE_ADVISORY_LOCK_KEY,),
                    ).fetchone()
                    if not bool(released["released"]):
                        raise RuntimeError("Vike research advisory lock was not released")
        return
    acquired = _SQLITE_CYCLE_LOCK.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            _SQLITE_CYCLE_LOCK.release()


def _json(value, default):
    try:
        return json.loads(value) if value else default
    except (TypeError, json.JSONDecodeError):
        return default


def _get_cycle(cycle_id):
    with connect() as db:
        row = db.execute(
            "SELECT * FROM vike_research_cycles WHERE cycle_id=? LIMIT 1",
            (cycle_id,),
        ).fetchone()
    if row is None:
        return None
    state = dict(row)
    state["stages"] = _json(state.pop("stage_state_json"), {})
    state["results"] = _json(state.pop("result_json"), {})
    return state


def _create_or_resume_cycle(request_key):
    source, scope = provider_identity(DEFAULT_PROVIDER)
    now = int(time.time() * 1000)
    with connect() as db:
        same_request = db.execute(
            "SELECT cycle_id FROM vike_research_cycles WHERE request_key=? LIMIT 1",
            (request_key,),
        ).fetchone()
        if same_request:
            return str(same_request["cycle_id"])
        active = db.execute(
            """SELECT cycle_id FROM vike_research_cycles
            WHERE status IN ('QUEUED','RUNNING','RETRYABLE')
            ORDER BY created_at_ms DESC LIMIT 1"""
        ).fetchone()
        if active:
            return str(active["cycle_id"])
        cycle_id = uuid.uuid4().hex
        stages = {name: {"status": "PENDING"} for name in CYCLE_STAGE_ORDER}
        db.execute(
            """INSERT INTO vike_research_cycles
            (cycle_id,request_key,status,current_stage,source_exchange,market_scope,
             stage_state_json,result_json,error_type,created_at_ms,updated_at_ms,
             started_at_ms,finished_at_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (cycle_id, request_key, "QUEUED", "market_collection", source, scope,
             json.dumps(stages, sort_keys=True), "{}", None, now, now, None, None),
        )
        return cycle_id


def _record_cycle_failure(results, error_type):
    """Persist consecutive failed execution attempts across durable cycle resumes."""
    monitor = dict(results.get("_monitoring") or {})
    monitor["consecutive_failures"] = int(monitor.get("consecutive_failures", 0)) + 1
    monitor["last_failed_at_ms"] = int(time.time() * 1000)
    monitor["last_error_type"] = str(error_type or "UnknownError")[:96]
    results["_monitoring"] = monitor


def _update_cycle(cycle_id, *, status=None, current_stage=None, stages=None,
                  results=None, error_type=None, started_at_ms=None,
                  finished_at_ms=None):
    assignments = ["updated_at_ms=?"]
    values = [int(time.time() * 1000)]
    for column, value in (
        ("status", status), ("current_stage", current_stage),
        ("stage_state_json", json.dumps(stages, sort_keys=True, separators=(",", ":")) if stages is not None else None),
        ("result_json", json.dumps(results, sort_keys=True, separators=(",", ":"), allow_nan=False) if results is not None else None),
        ("error_type", error_type), ("started_at_ms", started_at_ms),
        ("finished_at_ms", finished_at_ms),
    ):
        if value is not None:
            assignments.append(f"{column}=?")
            values.append(value)
    values.append(cycle_id)
    with connect() as db:
        db.execute(
            "UPDATE vike_research_cycles SET " + ",".join(assignments) + " WHERE cycle_id=?",
            tuple(values),
        )


def _validate_market_data_coverage(source_exchange, symbols, collection_started_ms, now_ms=None):
    """Require 20 fresh, contiguous closed candles per timeframe and fresh funding per symbol."""
    now_ms = int(now_ms or time.time() * 1000)
    blockers, coverage = [], {}
    for symbol in symbols:
        item = {}
        for timeframe in TIMEFRAMES:
            duration = TIMEFRAME_MS[timeframe]
            with connect() as db:
                rows = db.execute(
                    """SELECT open_time_ms,close_time_ms FROM vike_market_candles
                    WHERE exchange=? AND symbol=? AND timeframe=?
                    ORDER BY open_time_ms DESC LIMIT ?""",
                    (source_exchange, symbol, timeframe, VALIDATION_CANDLE_LIMIT_BY_TIMEFRAME[timeframe]),
                ).fetchall()
            rows = [dict(row) for row in rows]
            rows.reverse()
            reason = None
            if len(rows) < MIN_CLOSED_CANDLES_BY_TIMEFRAME[timeframe]:
                reason = "INSUFFICIENT_CLOSED_CANDLES"
            elif any(int(row["close_time_ms"]) > now_ms for row in rows):
                reason = "UNFINISHED_CANDLE_PRESENT"
            elif any(
                int(cur["open_time_ms"]) - int(prev["open_time_ms"]) != duration
                for prev, cur in zip(rows, rows[1:])
            ):
                reason = "CANDLE_INTERVAL_GAP"
            elif now_ms - int(rows[-1]["close_time_ms"]) > max(duration * 2, duration + 300_000):
                reason = "STALE_LATEST_CANDLE"
            item[timeframe] = {
                "status": "OK" if reason is None else "MISSING",
                "rows_checked": len(rows),
                "latest_close_time_ms": int(rows[-1]["close_time_ms"]) if rows else None,
                "reason": reason,
            }
            if reason:
                blockers.append({"symbol": symbol, "timeframe": timeframe, "reason": reason})

        with connect() as db:
            row = db.execute(
                """SELECT funding_time_ms,collected_at_ms,funding_rate FROM vike_funding_observations
                WHERE exchange=? AND symbol=? ORDER BY collected_at_ms DESC, funding_time_ms DESC LIMIT 1""",
                (source_exchange, symbol),
            ).fetchone()
        funding = dict(row) if row else None
        reason = None
        if funding is None:
            reason = "NO_TIMESTAMPED_FUNDING_OBSERVATION"
        elif int(funding["funding_time_ms"]) <= 0 or int(funding["funding_time_ms"]) > now_ms:
            reason = "INVALID_FUNDING_TIMESTAMP"
        elif not math.isfinite(float(funding["funding_rate"])):
            reason = "INVALID_FUNDING_RATE"
        elif now_ms - int(funding["funding_time_ms"]) > FUNDING_MAX_AGE_MS:
            reason = "STALE_FUNDING_OBSERVATION"
        elif int(funding["collected_at_ms"]) < int(collection_started_ms):
            reason = "FUNDING_NOT_REFRESHED_IN_THIS_COLLECTION_ATTEMPT"
        item["funding"] = {
            "status": "OK" if reason is None else "MISSING",
            "funding_time_ms": int(funding["funding_time_ms"]) if funding else None,
            "collected_at_ms": int(funding["collected_at_ms"]) if funding else None,
            "reason": reason,
        }
        if reason:
            blockers.append({"symbol": symbol, "timeframe": "funding", "reason": reason})
        coverage[symbol] = item
    return {
        "passed": not blockers, "source_exchange": source_exchange,
        "market_scope": {"bybit_linear": "BYBIT_LINEAR_PERPETUAL", "kucoin_futures": "KUCOIN_FUTURES_PERPETUAL"}.get(source_exchange, "UNKNOWN"),
        "symbols_required": list(symbols), "timeframes_required": list(TIMEFRAMES),
        "minimum_contiguous_closed_candles": MIN_CLOSED_CANDLES_BY_TIMEFRAME,
        "maximum_contiguous_closed_candles_checked": VALIDATION_CANDLE_LIMIT_BY_TIMEFRAME,
        "coverage": coverage, "blockers": blockers,
    }


def _schedule_cycle_task(cycle_id):
    existing = _ACTIVE_CYCLE_TASKS.get(cycle_id)
    if existing is not None and not existing.done():
        return False
    task = asyncio.create_task(_run_cycle(cycle_id), name=f"vike-cycle-{cycle_id}")
    _ACTIVE_CYCLE_TASKS[cycle_id] = task

    def cleanup(done):
        if _ACTIVE_CYCLE_TASKS.get(cycle_id) is done:
            _ACTIVE_CYCLE_TASKS.pop(cycle_id, None)
        try:
            done.exception()
        except (asyncio.CancelledError, Exception):
            pass

    task.add_done_callback(cleanup)
    return True


async def _run_stage(cycle_id, name, operation, timeout=None):
    cycle = _get_cycle(cycle_id)
    stages, results = cycle["stages"], cycle["results"]
    prior = stages.get(name, {"status": "PENDING"})
    if prior.get("status") == "COMPLETED":
        return results.get(name)
    started_ms = int(time.time() * 1000)
    started = time.monotonic()
    stages[name] = {"status": "RUNNING", "started_at_ms": started_ms}
    _update_cycle(cycle_id, status="RUNNING", current_stage=name,
                  stages=stages, results=results, error_type="")
    _log_cycle_stage(cycle_id, f"{name}_started", started)
    try:
        value = operation()
        if asyncio.iscoroutine(value):
            value = await asyncio.wait_for(value, timeout=timeout) if timeout else await value
        stages[name] = {
            "status": "COMPLETED", "started_at_ms": started_ms,
            "finished_at_ms": int(time.time() * 1000),
        }
        results[name] = value
        _update_cycle(cycle_id, status="RUNNING", current_stage=name,
                      stages=stages, results=results, error_type="")
        _log_cycle_stage(cycle_id, f"{name}_completed", started, status="completed")
        return value
    except asyncio.CancelledError:
        stages[name]["status"] = "RETRYABLE"
        _update_cycle(cycle_id, status="RETRYABLE", current_stage=name,
                      stages=stages, results=results, error_type="CancelledError")
        raise
    except Exception as exc:
        stages[name]["status"] = "RETRYABLE"
        stages[name]["error_type"] = type(exc).__name__
        error_code = getattr(exc, "error_code", None)
        if error_code:
            stages[name]["error_code"] = str(error_code)[:96]
        diagnostics = getattr(exc, "diagnostics", None)
        if isinstance(diagnostics, list):
            # Persist only stable, non-sensitive per-symbol fields.
            stages[name]["diagnostics"] = [
                {
                    "symbol": str(item.get("symbol", ""))[:32],
                    "status": str(item.get("status", ""))[:48],
                    "error_type": str(item.get("error_type", ""))[:96],
                }
                for item in diagnostics if isinstance(item, dict)
            ][:8]
        _update_cycle(cycle_id, status="RETRYABLE", current_stage=name,
                      stages=stages, results=results, error_type=type(exc).__name__)
        _log_cycle_stage(cycle_id, f"{name}_failed", started,
                         status="retryable", error_type=type(exc).__name__,
                         error_code=error_code or "UNCLASSIFIED")
        logger.exception("vike_cycle_stage_exception cycle_id=%s stage=%s error_type=%s",
                         cycle_id, name, type(exc).__name__)
        raise


async def _execute_cycle_stages(cycle_id):
    cycle = _get_cycle(cycle_id)
    source_exchange = cycle["source_exchange"]
    stages = cycle["stages"]
    results = cycle["results"]
    # A timed-out collector may already have persisted a complete fresh snapshot.
    # Reuse it only when the same strict coverage gate proves every required
    # candle and funding observation was collected after that attempt began.
    if stages.get("market_validation", {}).get("status") != "COMPLETED":
        previous_collection = stages.get("market_collection", {})
        recovered = False
        if (
            previous_collection.get("status") == "RETRYABLE"
            and previous_collection.get("error_type") in ("TimeoutError", "CancelledError")
        ):
            collection_started = int(previous_collection.get("started_at_ms") or 0)
            if collection_started > 0:
                snapshot_report = await asyncio.to_thread(
                    _validate_market_data_coverage, source_exchange, SYMBOLS, collection_started,
                )
                if snapshot_report["passed"]:
                    finished_ms = int(time.time() * 1000)
                    stages["market_collection"] = {
                        "status": "COMPLETED",
                        "started_at_ms": collection_started,
                        "finished_at_ms": finished_ms,
                        "recovered_from_persisted_snapshot": True,
                    }
                    results["market_collection"] = {
                        "status": "RECOVERED",
                        "source_exchange": source_exchange,
                        "errors": 0,
                        "recovered_from_persisted_snapshot": True,
                    }
                    _update_cycle(cycle_id, stages=stages, results=results)
                    logger.info(
                        "vike_market_collection_recovered cycle_id=%s source=%s",
                        cycle_id, source_exchange,
                    )
                    recovered = True
        if not recovered:
            stages["market_collection"] = {"status": "PENDING"}
            _update_cycle(cycle_id, stages=stages)

    # A completed validation is a point-in-time snapshot. If a retry resumes
    # after the 15m feed has aged beyond the scanner's freshness contract,
    # recollect and revalidate instead of sending stale candles to the scanner.
    validation = results.get("market_validation", {})
    coverage = validation.get("coverage", {}) if isinstance(validation, dict) else {}
    if stages.get("market_validation", {}).get("status") == "COMPLETED" and coverage:
        now_ms = int(time.time() * 1000)
        stale_symbols = []
        for symbol in SYMBOLS:
            symbol_coverage = coverage.get(symbol, {})
            candle_coverage = symbol_coverage.get("15m", {}) if isinstance(symbol_coverage, dict) else {}
            latest_close_ms = candle_coverage.get("latest_close_time_ms") if isinstance(candle_coverage, dict) else None
            if latest_close_ms is None or now_ms - int(latest_close_ms) > 2 * TIMEFRAME_MS["15m"]:
                stale_symbols.append(symbol)
        if stale_symbols:
            stages["market_collection"] = {"status": "PENDING"}
            stages["market_validation"] = {"status": "PENDING"}
            results.pop("market_collection", None)
            results.pop("market_validation", None)
            _update_cycle(cycle_id, stages=stages, results=results)
            logger.warning(
                "vike_cycle_market_snapshot_stale cycle_id=%s stale_symbol_count=%s max_age_ms=%s",
                cycle_id, len(stale_symbols), 2 * TIMEFRAME_MS["15m"],
            )

    provider = {"bybit_linear": "bybit", "kucoin_futures": "kucoin"}.get(source_exchange)
    if provider is None:
        raise RuntimeError("UNSUPPORTED_OPERATIONAL_SOURCE")
    market = await _run_stage(
        cycle_id, "market_collection", lambda: collect_once(provider=provider),
        MARKET_COLLECTION_TIMEOUT_SECONDS,
    )
    if (
        market.get("source_exchange") != source_exchange
        or market.get("status") not in ("OK", "RECOVERED")
        or int(market.get("errors", 0)) != 0
    ):
        raise RuntimeError("MARKET_COLLECTION_NOT_CLEAN")

    async def validate():
        latest = _get_cycle(cycle_id)
        collection_started = int(latest["stages"]["market_collection"]["started_at_ms"])
        report = await asyncio.to_thread(
            _validate_market_data_coverage, source_exchange, SYMBOLS, collection_started,
        )
        if not report["passed"]:
            raise MarketDataCoverageError(report)
        return report

    await _run_stage(cycle_id, "market_validation", validate)

    async def capture():
        candidates = await asyncio.wait_for(
            scan_vike_candidates(collect=False, provider=provider), timeout=OPPORTUNITY_SCAN_TIMEOUT_SECONDS,
        )
        diagnostics = [
            {
                "symbol": item.get("symbol", ""),
                "status": item.get("status", "UNKNOWN"),
                "error_type": item.get("error_type", ""),
            }
            for item in candidates if isinstance(item, dict)
        ]
        if len(candidates) != len(SYMBOLS) or any(
            item.get("status") == "DATA_UNAVAILABLE" for item in candidates if isinstance(item, dict)
        ):
            raise OpportunityScanUnavailable(diagnostics)
        valid = [x for x in candidates if x.get("event_source") == "DONCHIAN_20_CLOSED_15M"]
        events = await asyncio.to_thread(persist_candidates, valid)
        return {
            "candidate_count": len(valid), **events,
            "symbol_diagnostics": [
                {
                    "symbol": item.get("symbol"),
                    "status": item.get("status", "CANDIDATE"),
                    "diagnostics": item.get("diagnostics", {}),
                }
                for item in candidates
            ],
            "opportunity_rows_inserted": events.get("inserted", 0),
            "shadow_rows_inserted": events.get("shadow_observations_inserted", 0),
        }

    await _run_stage(cycle_id, "opportunity_shadow", capture)
    await _run_stage(
        cycle_id, "simulation",
        lambda: asyncio.to_thread(simulate_pending_events, limit=PAPER_SIMULATION_LIMIT),
    )
    await _run_stage(
        cycle_id, "labels",
        lambda: asyncio.to_thread(mature_labels, limit=MATURED_LABEL_LIMIT),
    )
    cycle_started_ms = int(_get_cycle(cycle_id)["started_at_ms"] or 0)
    await _run_stage(
        cycle_id, "acceptance",
        lambda: asyncio.to_thread(acceptance_report_read_only, since_ms=cycle_started_ms),
    )


async def _run_cycle(cycle_id):
    started = time.monotonic()
    try:
        with _cycle_guard() as acquired:
            if not acquired:
                logger.info("vike_cycle_worker_deferred cycle_id=%s reason=lock_busy", cycle_id)
                return
            cycle = _get_cycle(cycle_id)
            if cycle is None or cycle["status"] == "COMPLETED":
                return
            now = int(time.time() * 1000)
            _update_cycle(cycle_id, status="RUNNING",
                          started_at_ms=int(cycle["started_at_ms"] or now), error_type="")
            _log_cycle_stage(cycle_id, "worker_started", started, status="running")
            try:
                await _execute_cycle_stages(cycle_id)
            except MarketDataCoverageError as exc:
                cycle = _get_cycle(cycle_id)
                stages, results = cycle["stages"], cycle["results"]
                stages["market_validation"] = {
                    "status": "RETRYABLE", "error_type": "MarketDataCoverageError",
                    "blocker_count": len(exc.report["blockers"]),
                }
                stages["market_collection"] = {"status": "PENDING"}
                results["market_validation"] = exc.report
                _record_cycle_failure(results, "MarketDataCoverageError")
                _update_cycle(cycle_id, status="RETRYABLE",
                              current_stage="market_validation", stages=stages,
                              results=results, error_type="MarketDataCoverageError")
                logger.warning("vike_cycle_blocked cycle_id=%s stage=market_validation blocker_count=%s",
                               cycle_id, len(exc.report["blockers"]))
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                cycle = _get_cycle(cycle_id)
                stages = cycle["stages"]
                stage = cycle["current_stage"]
                if stages.get(stage, {}).get("status") == "RUNNING":
                    stages[stage]["status"] = "RETRYABLE"
                    stages[stage]["error_type"] = type(exc).__name__
                results = cycle["results"]
                _record_cycle_failure(results, type(exc).__name__)
                _update_cycle(cycle_id, status="RETRYABLE", current_stage=stage,
                              stages=stages, results=results,
                              error_type=type(exc).__name__)
                logger.error(
                    "vike_cycle_worker_failed cycle_id=%s stage=%s error_type=%s error_code=%s",
                    cycle_id, stage, type(exc).__name__,
                    getattr(exc, "error_code", "UNCLASSIFIED"),
                )
                return
            cycle = _get_cycle(cycle_id)
            acceptance = cycle["results"].get("acceptance", {})
            verdict = acceptance.get("verdict", "UNKNOWN")
            if verdict != "ACCEPTED":
                # Zero fresh events is a terminal NO_SIGNAL outcome, not a retry.
                # Keep the audit verdict REJECTED; NO_SIGNAL is not V3 acceptance.
                if _is_clean_no_signal(
                    acceptance,
                    cycle["results"].get("opportunity_shadow", {}),
                    cycle["stages"],
                ):
                    results = cycle["results"]
                    results["cycle_outcome"] = "NO_SIGNAL"
                    results["no_signal_reason"] = "NO_FRESH_DONCHIAN_20_EVENT"
                    _update_cycle(
                        cycle_id, status="COMPLETED", current_stage="complete",
                        stages=cycle["stages"], results=results, error_type="",
                        finished_at_ms=int(time.time() * 1000),
                    )
                    logger.info(
                        "vike_cycle_worker_completed cycle_id=%s outcome=NO_SIGNAL acceptance_verdict=%s",
                        cycle_id, verdict,
                    )
                    return

                # Acceptance is a hard gate. Re-open the earliest stage that can
                # address the reported blockers and invalidate only its downstream
                # checkpoints so a resume does not falsely skip required work.
                counts = acceptance.get("counts", {})
                blockers = set(acceptance.get("blockers", []))
                if (
                    counts.get("opportunities", 0) == 0
                    or counts.get("opportunities_missing_shadow", 0) > 0
                    or counts.get("source_candle_mismatches", 0) > 0
                    or counts.get("noncanonical_event_keys", 0) > 0
                    or blockers.intersection({
                        "source_candle_lineage", "canonical_event_identity",
                        "every_opportunity_has_shadow", "shadow_identity_matches_opportunity",
                        "forward_research_holdout_guard",
                    })
                ):
                    retry_stage = "opportunity_shadow"
                elif (
                    counts.get("paper_simulations", 0) == 0
                    or counts.get("invalid_simulations", 0) > 0
                    or counts.get("orphan_simulations", 0) > 0
                    or counts.get("invalid_v3_simulations", 0) > 0
                    or "v3_simulation_accounting_valid" in blockers
                    or "v3_simulations_present" in blockers
                    or "simulation_contract_v2_48_bars" in blockers
                    or "simulation_identity_matches_opportunity" in blockers
                ):
                    retry_stage = "simulation"
                elif (
                    counts.get("matured_labels", 0) == 0
                    or counts.get("closed_simulations_missing_label", 0) > 0
                    or counts.get("invalid_or_training_eligible_labels", 0) > 0
                    or counts.get("closed_v3_simulations_missing_v3_label", 0) > 0
                    or counts.get("v3_label_formula_mismatches", 0) > 0
                    or counts.get("v3_label_exit_bar_mismatches", 0) > 0
                    or counts.get("v3_label_contract_version_mismatches", 0) > 0
                    or counts.get("v3_label_result_mismatches", 0) > 0
                    or counts.get("v3_labels_not_linked_to_closed_simulations", 0) > 0
                    or counts.get("shadow_outcome_lifecycle_mismatches", 0) > 0
                    or "v3_matured_label_accounting_valid" in blockers
                    or "shadow_outcome_lifecycle_consistent" in blockers
                    or "v3_label_exit_bar_consistent" in blockers
                    or "v3_label_contract_version_supported" in blockers
                    or "v3_label_result_consistent" in blockers
                    or "v3_labels_linked_to_closed_simulations" in blockers
                    or "matured_labels_consistent_and_ineligible" in blockers
                    or "label_identity_matches_simulation_and_opportunity" in blockers
                ):
                    retry_stage = "labels"
                else:
                    retry_stage = "acceptance"

                retry_index = CYCLE_STAGE_ORDER.index(retry_stage)
                stages = cycle["stages"]
                for downstream in CYCLE_STAGE_ORDER[retry_index:]:
                    stages[downstream] = {"status": "PENDING"}
                stages[retry_stage] = {
                    "status": "RETRYABLE",
                    "error_type": "AcceptanceRejected",
                    "blockers": sorted(blockers),
                }
                _update_cycle(
                    cycle_id, status="RETRYABLE", current_stage=retry_stage,
                    stages=stages, results=cycle["results"],
                    error_type="AcceptanceRejected",
                )
                logger.warning(
                    "vike_cycle_acceptance_blocked cycle_id=%s retry_stage=%s blocker_count=%s",
                    cycle_id, retry_stage, len(blockers),
                )
                return

            results = cycle["results"]
            monitor = dict(results.get("_monitoring") or {})
            monitor["consecutive_failures"] = 0
            monitor["last_recovered_at_ms"] = int(time.time() * 1000)
            results["_monitoring"] = monitor
            _update_cycle(cycle_id, status="COMPLETED", current_stage="complete",
                          stages=cycle["stages"], results=results, error_type="",
                          finished_at_ms=int(time.time() * 1000))
            logger.info("vike_cycle_worker_completed cycle_id=%s acceptance_verdict=%s",
                        cycle_id, verdict)
    except asyncio.CancelledError:
        cycle = _get_cycle(cycle_id)
        if cycle and cycle["status"] != "COMPLETED":
            stages = cycle["stages"]
            stage = cycle["current_stage"]
            if stage in stages and stages[stage].get("status") == "RUNNING":
                stages[stage]["status"] = "RETRYABLE"
            results = cycle["results"]
            _record_cycle_failure(results, "CancelledError")
            _update_cycle(cycle_id, status="RETRYABLE", stages=stages,
                          results=results, error_type="CancelledError")
        raise
    except Exception as exc:
        logger.error("vike_cycle_worker_crashed cycle_id=%s error_type=%s",
                     cycle_id, type(exc).__name__)
        try:
            cycle = _get_cycle(cycle_id)
            if cycle and cycle["status"] != "COMPLETED":
                results = cycle["results"]
                _record_cycle_failure(results, type(exc).__name__)
                _update_cycle(cycle_id, status="RETRYABLE", results=results,
                              error_type=type(exc).__name__)
        except Exception:
            logger.error("vike_cycle_checkpoint_write_failed cycle_id=%s", cycle_id)


def _snapshot(cycle):
    return {
        "cycle_id": cycle["cycle_id"], "status": cycle["status"],
        "current_stage": cycle["current_stage"],
        "source_exchange": cycle["source_exchange"], "market_scope": cycle["market_scope"],
        "stages": cycle["stages"], "results": cycle["results"],
        "error_type": cycle["error_type"], "created_at_ms": cycle["created_at_ms"],
        "updated_at_ms": cycle["updated_at_ms"], "started_at_ms": cycle["started_at_ms"],
        "finished_at_ms": cycle["finished_at_ms"],
        "mode": "READ_ONLY_RESEARCH", "live_orders_enabled": False,
    }


@router.get("/acceptance")
def acceptance():
    try:
        return acceptance_report_read_only()
    except Exception:
        raise HTTPException(503, "Vike acceptance audit is unavailable")


@router.get("/status")
def status():
    try:
        return research_status()
    except Exception:
        raise HTTPException(503, "Vike research store is unavailable")


@router.post("/cycle")
async def cycle(x_vike_request_key: str = Header(default=None, alias="X-Vike-Request-Key")):
    """Queue or resume a durable cycle; return immediately rather than holding HTTP open."""
    ensure_market_monitor_schema()
    ensure_research_schema()
    ensure_cycle_schema()
    request_key = x_vike_request_key.strip() if isinstance(x_vike_request_key, str) else uuid.uuid4().hex
    if not request_key or len(request_key) > 128:
        raise HTTPException(400, "X-Vike-Request-Key must contain 1..128 characters")
    try:
        cycle_id = _create_or_resume_cycle(request_key)
        state = _get_cycle(cycle_id)
        if state["status"] != "COMPLETED":
            _schedule_cycle_task(cycle_id)
        return JSONResponse(
            status_code=202, content=_snapshot(_get_cycle(cycle_id)),
            headers={"Location": f"/api/vike/research/cycle/{cycle_id}"},
        )
    except Exception:
        logger.error("vike_cycle_request_failed error_type=QueueError")
        raise HTTPException(503, "Vike cycle could not be queued")


@router.get("/cycle/{cycle_id}")
async def cycle_status(cycle_id: str):
    """Poll durable progress and recover a worker interrupted by an app restart."""
    ensure_cycle_schema()
    state = _get_cycle(cycle_id)
    if state is None:
        raise HTTPException(404, "Vike cycle not found")
    if state["status"] in {"QUEUED", "RUNNING"}:
        task = _ACTIVE_CYCLE_TASKS.get(cycle_id)
        if task is None or task.done():
            _schedule_cycle_task(cycle_id)
    return _snapshot(_get_cycle(cycle_id))


@router.post("/simulate")
def simulate(limit: int = 100):
    try:
        return simulate_pending_events(limit)
    except Exception:
        raise HTTPException(503, "Vike paper simulation failed")


@router.post("/labels/mature")
def labels_mature(limit: int = 500):
    try:
        return mature_labels(limit)
    except Exception:
        raise HTTPException(503, "Vike matured-label job failed")


@router.get("/positions/open")
def open_paper_positions(limit: int = 50):
    """Return persisted Vike Paper positions still inside their simulation horizon."""
    try:
        return list_open_paper_positions(limit)
    except Exception:
        raise HTTPException(503, "Vike open paper positions are unavailable")


@router.get("/positions/closed")
def closed_paper_positions(limit: int = 50):
    """Return immutable Vike Paper simulation exits and their accounting fields."""
    try:
        return list_closed_paper_positions(limit)
    except Exception:
        raise HTTPException(503, "Vike closed paper positions are unavailable")


@router.get("/alerts")
def alerts():
    snapshot = research_status()
    latest = snapshot.get("latest_market_monitor_run") or {}
    warnings = []
    if not latest:
        warnings.append({"level": "warning", "code": "NO_MONITOR_RUN", "message": "No market-monitor cycle has completed."})
    elif latest.get("status") != "OK":
        warnings.append({"level": "warning", "code": "MARKET_DATA_PARTIAL", "message": "Latest market-data cycle was partial or failed."})
    if snapshot["counts"].get("vike_market_candles", 0) == 0:
        warnings.append({"level": "critical", "code": "NO_CLOSED_CANDLES", "message": "No closed market candles are stored."})
    return {"alerts": warnings, "delivery": "dashboard_polling_only", "live_orders_enabled": False}

MONITOR_STALE_AFTER_MS = 30 * 60 * 1000


@router.get("/monitoring")
def monitoring():
    """Read-only runtime watch for bounded cycles and operational market freshness."""
    ensure_cycle_schema()
    now_ms = int(time.time() * 1000)
    with connect() as db:
        cycle_rows = db.execute(
            """SELECT cycle_id,status,current_stage,source_exchange,market_scope,
                      stage_state_json,result_json,error_type,created_at_ms,
                      updated_at_ms,started_at_ms,finished_at_ms
               FROM vike_research_cycles
               ORDER BY created_at_ms DESC LIMIT 20"""
        ).fetchall()
        candle_rows = db.execute(
            """SELECT symbol,MAX(close_time_ms) AS latest_close_time_ms
               FROM vike_market_candles
               WHERE exchange=? AND timeframe='15m'
               GROUP BY symbol""",
            ("bybit_linear",),
        ).fetchall()

    cycles = []
    for row in cycle_rows:
        item = dict(row)
        item["stages"] = _json(item.pop("stage_state_json"), {})
        item["results"] = _json(item.pop("result_json"), {})
        cycles.append(item)

    terminal_cycles = [
        item for item in cycles
        if item["status"] in ("COMPLETED", "RETRYABLE")
    ]
    failure_streak = 0
    for item in terminal_cycles:
        if _is_waiting_for_maturity(item):
            # A valid forward event is still inside its 48-bar contract.
            # This is a non-failure state and resets the consecutive-failure streak.
            break
        if item["status"] == "RETRYABLE":
            failure_streak += 1
        else:
            break

    latest = cycles[0] if cycles else None
    latest_attempt_failures = 0
    latest_outcome = None
    latest_waiting_for_maturity = _is_waiting_for_maturity(latest)
    pending_maturity = 0
    if latest:
        results = latest["results"]
        if latest_waiting_for_maturity:
            pending_maturity = int(
                (results.get("simulation") or {}).get("pending_maturity") or 0
            )
            latest_outcome = "WAITING_FOR_MATURITY"
        else:
            latest_attempt_failures = int(
                (results.get("_monitoring") or {}).get("consecutive_failures", 0)
            )
            latest_outcome = (
                "FAILED" if latest["status"] == "RETRYABLE"
                else results.get("cycle_outcome")
                or (results.get("acceptance") or {}).get("verdict")
            )
    if latest and latest["status"] != "COMPLETED" and not latest_waiting_for_maturity:
        failure_streak = max(failure_streak, latest_attempt_failures)

    last_collection_ms = None
    for item in cycles:
        collection = item["stages"].get("market_collection", {})
        if collection.get("status") == "COMPLETED":
            last_collection_ms = collection.get("finished_at_ms")
            if last_collection_ms:
                break

    latest_by_symbol = {
        str(row["symbol"]): (
            int(row["latest_close_time_ms"])
            if row["latest_close_time_ms"] is not None else None
        )
        for row in candle_rows
    }
    symbol_freshness = {}
    missing_symbols = []
    stale_symbols = []
    for symbol in SYMBOLS:
        close_ms = latest_by_symbol.get(symbol)
        age_ms = max(0, now_ms - close_ms) if close_ms else None
        if close_ms is None:
            missing_symbols.append(symbol)
        elif age_ms > MONITOR_STALE_AFTER_MS:
            stale_symbols.append(symbol)
        symbol_freshness[symbol] = {
            "latest_close_time_ms": close_ms,
            "age_ms": age_ms,
            "fresh": close_ms is not None and age_ms <= MONITOR_STALE_AFTER_MS,
        }

    ages = [item["age_ms"] for item in symbol_freshness.values() if item["age_ms"] is not None]
    max_age_ms = max(ages) if ages else None
    market_stale = bool(missing_symbols or stale_symbols or len(symbol_freshness) != len(SYMBOLS))
    alerts_out = []
    if failure_streak >= 2:
        alerts_out.append({
            "level": "critical",
            "code": "TWO_CONSECUTIVE_CYCLE_FAILURES",
            "message": "Two or more consecutive Vike research cycles ended in RETRYABLE state.",
        })
    if market_stale:
        affected = sorted(set(missing_symbols + stale_symbols))
        alerts_out.append({
            "level": "critical",
            "code": "MARKET_DATA_STALE",
            "message": "Bybit Linear 15m closed-candle data is missing or older than 30 minutes for: "
                       + ", ".join(affected),
        })

    return {
        "status": "ALERT" if alerts_out else ("HEALTHY" if latest else "NO_CYCLE"),
        "generated_at_ms": now_ms,
        "cycle_monitor": {
            "latest_cycle_id": latest["cycle_id"] if latest else None,
            "latest_status": latest["status"] if latest else "NO_CYCLE",
            "latest_stage": latest["current_stage"] if latest else None,
            "latest_outcome": latest_outcome,
            "latest_error_type": latest["error_type"] if latest else None,
            "maturity_waiting": latest_waiting_for_maturity,
            "pending_maturity": pending_maturity,
            "failure_streak": failure_streak,
            "alert_threshold": 2,
            "last_successful_collection_ms": last_collection_ms,
        },
        "market_data": {
            "source_exchange": "bybit_linear",
            "timeframe": "15m",
            "stale_after_ms": MONITOR_STALE_AFTER_MS,
            "stale": market_stale,
            "symbols_required": list(SYMBOLS),
            "symbols_fresh": sum(1 for item in symbol_freshness.values() if item["fresh"]),
            "symbols_missing": missing_symbols,
            "symbols_stale": stale_symbols,
            "max_age_ms": max_age_ms,
            "symbols": symbol_freshness,
        },
        "alerts": alerts_out,
        "mode": "READ_ONLY_MONITORING",
        "live_orders_enabled": False,
    }
