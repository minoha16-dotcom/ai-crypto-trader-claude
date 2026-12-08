"""Authenticated Vike research API: monitor, event capture, paper sim, labels."""
from contextlib import contextmanager
import threading

from fastapi import APIRouter, HTTPException

from .database import connect_lock, _is_postgres
from .vike_market_monitor import collect_once, ensure_market_monitor_schema
from .vike_research import (
    acceptance_report, ensure_research_schema, mature_labels, persist_candidates,
    research_status, simulate_pending_events,
)
from .vike_live import scan_vike_candidates

router = APIRouter(prefix="/api/vike/research", tags=["vike-research"])

# Dedicated namespace: never reuse the paper-trading transaction lock.
_VIKE_CYCLE_ADVISORY_LOCK_KEY = 721904222
_SQLITE_CYCLE_LOCK = threading.Lock()


@contextmanager
def _cycle_guard():
    """Hold a PostgreSQL session advisory lock for the complete research cycle.

    The lock uses a dedicated direct/session-pooled connection. Transaction
    poolers (Supavisor port 6543) are rejected by connect_lock because they can
    return a backend with a session lock to the pool after the client closes.
    """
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


@router.get("/acceptance")
def acceptance():
    """Return a fail-closed audit of Opportunity -> Shadow -> Simulation -> Label."""
    try:
        return acceptance_report()
    except Exception:
        raise HTTPException(503, "Vike acceptance audit is unavailable")


@router.get("/status")
def status():
    try:
        return research_status()
    except Exception:
        raise HTTPException(503, "Vike research store is unavailable")


@router.post("/cycle")
async def cycle():
    """Run one bounded public-data cycle and capture fresh Donchian events."""
    try:
        with _cycle_guard() as acquired:
            if not acquired:
                raise HTTPException(
                    409, "A Vike research cycle is already in progress; retry on the next scheduled interval."
                )
            ensure_market_monitor_schema()
            ensure_research_schema()
            market = await collect_once()
            candidates = await scan_vike_candidates(collect=False)
            events = persist_candidates([
                item for item in candidates
                if item.get("event_source") == "DONCHIAN_20_CLOSED_15M"
            ])
            return {
                "market_monitor": market,
                "opportunity_capture": {
                    "candidate_count": sum(1 for x in candidates if x.get("event_source")),
                    **events,
                },
                "mode": "READ_ONLY_RESEARCH",
                "live_orders_enabled": False,
            }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Vike research cycle failed; inspect sanitized server logs")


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


@router.get("/alerts")
def alerts():
    """Expose operational warnings for dashboard polling; no external delivery."""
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
