"""Focused acceptance tests for Vike runtime orchestration invariants."""

from backend.vike_api import _is_clean_no_signal


def _stages():
    return {
        name: {"status": "COMPLETED"}
        for name in (
            "market_collection",
            "market_validation",
            "opportunity_shadow",
            "simulation",
            "labels",
        )
    }


def _empty_acceptance():
    return {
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
    }


def test_clean_no_signal_is_terminal_without_weakening_v3_acceptance():
    """A complete, error-free empty scan is healthy, but it is not V3 acceptance."""
    acceptance = _empty_acceptance()
    opportunity_result = {"candidate_count": 0, "errors": []}

    assert _is_clean_no_signal(acceptance, opportunity_result, _stages()) is True
    assert acceptance["verdict"] == "REJECTED"


def test_no_signal_classifier_rejects_real_opportunities_or_extra_blockers():
    """A real event or any non-empty-scope blocker must remain a hard acceptance failure."""
    acceptance = _empty_acceptance()
    nonempty_scan = {"candidate_count": 1, "errors": []}
    assert _is_clean_no_signal(acceptance, nonempty_scan, _stages()) is False

    empty_scan_with_market_error = {"candidate_count": 0, "errors": []}
    acceptance_with_extra_blocker = {
        **acceptance,
        "blockers": [*acceptance["blockers"], "market_validation_failed"],
    }
    assert _is_clean_no_signal(
        acceptance_with_extra_blocker,
        empty_scan_with_market_error,
        _stages(),
    ) is False


def test_no_signal_requires_every_upstream_stage_to_complete():
    """A zero-event result cannot hide a failed or retryable upstream stage."""
    stages = _stages()
    stages["market_validation"] = {"status": "RETRYABLE"}
    assert _is_clean_no_signal(
        _empty_acceptance(),
        {"candidate_count": 0, "errors": []},
        stages,
    ) is False
