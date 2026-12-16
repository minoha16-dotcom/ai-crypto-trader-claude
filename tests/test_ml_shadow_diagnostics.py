import pytest

from backend.ml_shadow_diagnostics import diagnose_shadow_readiness


def artifact(scope="BINANCE_USDM_PERPETUAL", timeframe="15m"):
    return {"model_version": "test", "market_scope": scope, "timeframe": timeframe}


def test_disabled_status_explains_configuration_without_enabling_inference():
    result = diagnose_shadow_readiness(
        enabled=False, artifact_configured=False, artifact=None,
        artifact_error=None, requested_market_scope="BYBIT_LINEAR_PERPETUAL",
    )
    assert result["inference_state"] == "DISABLED"
    assert result["reason_code"] == "INFERENCE_DISABLED"
    assert result["artifact_state"] == "ARTIFACT_NOT_CONFIGURED"
    assert result["inference_enabled"] is False


def test_binance_artifact_is_never_compatible_with_bybit():
    result = diagnose_shadow_readiness(
        enabled=True, artifact_configured=True, artifact=artifact(),
        artifact_error=None, requested_market_scope="BYBIT_LINEAR_PERPETUAL",
    )
    assert result["inference_state"] == "SCOPE_MISMATCH"
    assert result["scope_compatibility"] == "SCOPE_MISMATCH"
    assert result["inference_enabled"] is False


def test_binance_artifact_is_ready_only_for_matching_scope_and_timeframe():
    result = diagnose_shadow_readiness(
        enabled=True, artifact_configured=True, artifact=artifact(),
        artifact_error=None, requested_market_scope="BINANCE_USDM_PERPETUAL",
    )
    assert result["inference_state"] == "READY"
    assert result["inference_enabled"] is True


def test_invalid_artifact_reason_is_visible():
    result = diagnose_shadow_readiness(
        enabled=True, artifact_configured=True, artifact=None,
        artifact_error="artifact checksum mismatch",
        requested_market_scope="BINANCE_USDM_PERPETUAL",
    )
    assert result["inference_state"] == "ARTIFACT_INVALID"
    assert result["reason"] == "artifact checksum mismatch"


def test_timeframe_mismatch_fails_closed():
    result = diagnose_shadow_readiness(
        enabled=True, artifact_configured=True, artifact=artifact(timeframe="1h"),
        artifact_error=None, requested_market_scope="BINANCE_USDM_PERPETUAL",
    )
    assert result["inference_state"] == "SCOPE_MISMATCH"
    assert result["reason_code"] == "TIMEFRAME_MISMATCH"
    assert result["inference_enabled"] is False
