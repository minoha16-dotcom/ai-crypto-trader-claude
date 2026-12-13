"""Tests for terminal NO_SIGNAL handling in Vike research cycles."""
from backend.vike_api import _is_clean_no_signal


def _base():
    return (
        {
            "verdict": "REJECTED",
            "blockers": [
                "v3_simulations_present",
                "v3_simulation_accounting_valid",
                "v3_matured_label_accounting_valid",
            ],
            "counts": {
                "opportunities": 0,
                "shadow_observations": 0,
                "paper_simulations": 0,
                "matured_labels": 0,
            },
        },
        {"candidate_count": 0, "errors": []},
        {
            "market_collection": {"status": "COMPLETED"},
            "market_validation": {"status": "COMPLETED"},
            "opportunity_shadow": {"status": "COMPLETED"},
            "simulation": {"status": "COMPLETED"},
            "labels": {"status": "COMPLETED"},
        },
    )


def test_clean_zero_candidate_cycle_is_no_signal():
    assert _is_clean_no_signal(*_base())


def test_no_signal_does_not_hide_scan_errors():
    acceptance, opportunity, stages = _base()
    opportunity["errors"] = [{"reason": "scan failed"}]
    assert not _is_clean_no_signal(acceptance, opportunity, stages)


def test_no_signal_requires_exact_empty_scope_blockers():
    acceptance, opportunity, stages = _base()
    acceptance["blockers"].append("source_candle_lineage")
    assert not _is_clean_no_signal(acceptance, opportunity, stages)


def test_no_signal_requires_zero_opportunities_and_completed_stages():
    acceptance, opportunity, stages = _base()
    acceptance["counts"]["opportunities"] = 1
    assert not _is_clean_no_signal(acceptance, opportunity, stages)
    acceptance, opportunity, stages = _base()
    stages["market_validation"]["status"] = "RETRYABLE"
    assert not _is_clean_no_signal(acceptance, opportunity, stages)
