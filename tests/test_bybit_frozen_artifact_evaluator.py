import pytest

from backend.bybit_frozen_artifact_evaluator import (
    BybitEvaluationError, evaluate_bybit_rows, validate_bybit_row,
    validate_frozen_binance_artifact,
)
from backend.ml_shadow import FEATURE_NAMES, RAW_FEATURE_NAMES


def artifact(scope="BINANCE_USDM_PERPETUAL"):
    digest = "a" * 64
    return {
        "schema_version": 1, "market_scope": scope, "timeframe": "15m",
        "model_type": "logistic_regression", "model_version": "test-lr-v1",
        "training_cutoff_utc": "2026-05-01T00:00:00Z", "dataset_sha256": digest,
        "research_report_sha256": "b" * 64, "independent_evidence_sha256": "c" * 64,
        "artifact_status": "SHADOW_ONLY",
        "approval": "NOT_APPROVED_RESEARCH_SHADOW_ONLY",
        "quality_gate_summary": {
            "status": "PASSED", "walk_forward_folds": 3, "minimum_group_examples": 200,
            "top_tercile_vs_all_oos_uplift_r": 0.1, "selected_net_expectancy_r": 0.1,
            "uplift_ci_95_lower_r": 0.01, "double_costs_pass": True,
            "funding_provenance_verified": True, "holdout_excluded": True,
            "dataset_integrity": {"dataset_sha256": digest},
            "double_cost_source_report_sha256": "d" * 64,
            "funding_source_report_sha256": "e" * 64,
        },
        "feature_names": list(FEATURE_NAMES),
        "standard_scaler": {"mean": [0.0] * len(FEATURE_NAMES), "scale": [1.0] * len(FEATURE_NAMES)},
        "logistic_regression": {"coef": [0.0] * len(FEATURE_NAMES), "intercept": 0.0},
    }


def row(**overrides):
    signal = 1793492099999  # closed 15m boundary after 2026-11-01
    result = {
        "event_key": "bybit|BTCUSDT|LONG|1",
        "source_exchange": "bybit_linear",
        "market_scope": "BYBIT_LINEAR_PERPETUAL",
        "timeframe": "15m", "symbol": "BTCUSDT", "side": "LONG",
        "signal_time_ms": str(signal), "feature_available_time_ms": str(signal),
        "htf_1h_close_time_ms": "1793491199999",
        "htf_4h_close_time_ms": "1793491199999",
        "matured_at_ms": str(signal + 900000),
        "training_eligible": "0", "label": "1",
        "gross_r": "0.5", "fees_r": "0.05", "slippage_r": "0.02",
        "funding_r": "0.01", "net_r": "0.42",
        "cost_provenance_verified": "true",
        "funding_provenance_verified": "true",
        "cost_provenance_sha256": "b" * 64,
        "funding_provenance_sha256": "c" * 64,
    }
    result.update({name: "0.1" for name in RAW_FEATURE_NAMES})
    result.update({"atr_pct": "0.01", "donchian_width_pct": "0.02",
                   "volume_ratio": "1.0", "rsi14": "0.5"})
    result.update(overrides)
    return result


def test_only_binance_artifact_can_be_used_for_bybit_evaluation():
    assert validate_frozen_binance_artifact(artifact())
    with pytest.raises(BybitEvaluationError, match="ARTIFACT_MUST_REMAIN_BINANCE_SCOPED"):
        validate_frozen_binance_artifact(artifact("BYBIT_LINEAR_PERPETUAL"))


@pytest.mark.parametrize("overrides,reason", [
    ({"source_exchange": "binance_usdm"}, "SOURCE_IDENTITY"),
    ({"market_scope": "BINANCE_USDM_PERPETUAL"}, "MARKET_SCOPE"),
    ({"training_eligible": "1"}, "TRAINING_ELIGIBLE"),
    ({"timeframe": "1h"}, "TIMEFRAME"),
    ({"matured_at_ms": "1793492099998"}, "MATURITY"),
    ({"feature_available_time_ms": "1793493000000"}, "CAUSAL"),
    ({"cost_provenance_verified": "false"}, "cost_provenance"),
    ({"funding_provenance_verified": "false"}, "funding_provenance"),
    ({"net_r": "0.1"}, "ACCOUNTING"),
])
def test_invalid_bybit_rows_fail_closed(overrides, reason):
    with pytest.raises(BybitEvaluationError, match=reason):
        validate_bybit_row(row(**overrides))


def test_duplicate_event_keys_rejected():
    with pytest.raises(BybitEvaluationError, match="DUPLICATE"):
        evaluate_bybit_rows([row(), row()], artifact(), "a" * 64)


def test_small_bybit_sample_is_diagnostic_not_accepted():
    report = evaluate_bybit_rows([row()], artifact(), "a" * 64)
    assert report["verdict"] == "BYBIT_EVIDENCE_INSUFFICIENT"
    assert report["model_training_performed"] is False
    assert report["bybit_training_performed"] is False
    assert report["database_writes"] is False
    assert report["acceptance_authority"] is False

def test_status_only_artifact_quality_gate_is_rejected():
    candidate = artifact()
    candidate["quality_gate_summary"] = {"status": "PASSED"}
    with pytest.raises(BybitEvaluationError, match="ARTIFACT_CONTRACT_INVALID"):
        validate_frozen_binance_artifact(candidate)
