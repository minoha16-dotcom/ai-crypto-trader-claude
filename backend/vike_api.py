"""Authenticated Vike research API: monitor, event capture, paper sim, labels."""
from fastapi import APIRouter, HTTPException

from .vike_market_monitor import collect_once, ensure_market_monitor_schema
from .vike_research import (
    acceptance_report, ensure_research_schema, mature_labels, persist_candidates,
    research_status, simulate_pending_events,
)
from .vike_live import scan_vike_candidates

router = APIRouter(prefix="/api/vike/research", tags=["vike-research"])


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
