"""Fail-closed diagnostics for Vike Logistic Regression shadow readiness.

The reviewed artifact currently belongs only to Binance USD-M perpetual 15m.
A Bybit observation must never be scored by that artifact.
"""
from __future__ import annotations

SUPPORTED_ARTIFACT_SCOPE = "BINANCE_USDM_PERPETUAL"
SUPPORTED_TIMEFRAME = "15m"


def diagnose_shadow_readiness(
    *,
    enabled: bool,
    artifact_configured: bool,
    artifact: dict | None,
    artifact_error: str | None,
    requested_market_scope: str,
) -> dict:
    requested_scope = str(requested_market_scope or "").strip().upper()
    artifact_scope = str((artifact or {}).get("market_scope") or "").strip().upper() or None
    timeframe = str((artifact or {}).get("timeframe") or "").strip() or None

    if not artifact_configured:
        artifact_state = "ARTIFACT_NOT_CONFIGURED"
    elif artifact is None:
        artifact_state = "ARTIFACT_INVALID"
    else:
        artifact_state = "ARTIFACT_VALID"

    if not enabled:
        inference_state = "DISABLED"
        reason_code = "INFERENCE_DISABLED"
        reason = "ML_SHADOW_MODE_ENABLED is false; diagnostic inference is intentionally off."
    elif not artifact_configured:
        inference_state = "ARTIFACT_NOT_CONFIGURED"
        reason_code = "ARTIFACT_NOT_CONFIGURED"
        reason = "Configure a reviewed SHADOW_ONLY model artifact before enabling inference."
    elif artifact is None:
        inference_state = "ARTIFACT_INVALID"
        reason_code = "ARTIFACT_INVALID"
        reason = artifact_error or "The configured model artifact failed validation."
    elif artifact_scope != requested_scope:
        inference_state = "SCOPE_MISMATCH"
        reason_code = "SCOPE_MISMATCH"
        reason = (
            f"Artifact scope {artifact_scope} cannot score requested scope {requested_scope}; "
            "train and validate a separate artifact for that market scope."
        )
    elif timeframe != SUPPORTED_TIMEFRAME:
        inference_state = "SCOPE_MISMATCH"
        reason_code = "TIMEFRAME_MISMATCH"
        reason = f"Artifact timeframe {timeframe} does not match {SUPPORTED_TIMEFRAME}."
    else:
        inference_state = "READY"
        reason_code = "READY"
        reason = "Artifact is valid and matches the requested market scope and timeframe."

    if artifact is None:
        scope_compatibility = "UNKNOWN"
    elif artifact_scope == requested_scope and timeframe == SUPPORTED_TIMEFRAME:
        scope_compatibility = "MATCH"
    else:
        scope_compatibility = "SCOPE_MISMATCH"

    return {
        "inference_state": inference_state,
        "reason_code": reason_code,
        "reason": reason,
        "artifact_state": artifact_state,
        "artifact_error": artifact_error,
        "artifact_market_scope": artifact_scope,
        "artifact_timeframe": timeframe,
        "requested_market_scope": requested_scope,
        "scope_compatibility": scope_compatibility,
        "supported_artifact_scope": SUPPORTED_ARTIFACT_SCOPE,
        "supported_timeframe": SUPPORTED_TIMEFRAME,
        "inference_enabled": bool(enabled and inference_state == "READY"),
    }
