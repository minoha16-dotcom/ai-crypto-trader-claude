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


def _run_fake_cycle(tmp_path, monkeypatch, *, candidate_count):
    import asyncio

    from backend import database, vike_api
    from backend.config import settings

    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'vike-cycle.sqlite3'}")
    monkeypatch.setattr(
        vike_api,
        "provider_identity",
        lambda _provider: ("bybit_linear", "BYBIT_LINEAR_PERPETUAL"),
    )
    database.init_db()
    vike_api.ensure_cycle_schema()
    cycle_id = vike_api._create_or_resume_cycle(f"runtime-acceptance-{candidate_count}")

    async def fake_execute_cycle_stages(current_cycle_id):
        stages = {
            name: {"status": "COMPLETED"}
            for name in vike_api.CYCLE_STAGE_ORDER
        }
        counts = {
            "opportunities": candidate_count,
            "shadow_observations": candidate_count,
            "paper_simulations": 0,
            "matured_labels": 0,
        }
        acceptance = {
            "verdict": "REJECTED",
            "blockers": [
                "v3_simulations_present",
                "v3_simulation_accounting_valid",
                "v3_matured_label_accounting_valid",
            ],
            "counts": counts,
        }
        results = {
            "acceptance": acceptance,
            "opportunity_shadow": {
                "candidate_count": candidate_count,
                "errors": [],
            },
        }
        vike_api._update_cycle(
            current_cycle_id,
            status="RUNNING",
            current_stage="acceptance",
            stages=stages,
            results=results,
        )

    monkeypatch.setattr(vike_api, "_execute_cycle_stages", fake_execute_cycle_stages)
    asyncio.run(vike_api._run_cycle(cycle_id))
    return vike_api._get_cycle(cycle_id)


def test_full_cycle_records_clean_no_signal_as_completed_not_v3_accepted(
    tmp_path, monkeypatch
):
    """The orchestration layer completes a clean empty scan without changing audit verdict."""
    cycle = _run_fake_cycle(tmp_path, monkeypatch, candidate_count=0)

    assert cycle["status"] == "COMPLETED"
    assert cycle["current_stage"] == "complete"
    assert cycle["results"]["cycle_outcome"] == "NO_SIGNAL"
    assert cycle["results"]["acceptance"]["verdict"] == "REJECTED"
    assert cycle["results"]["no_signal_reason"] == "NO_FRESH_DONCHIAN_20_EVENT"


def test_full_cycle_keeps_v3_gate_hard_when_opportunities_exist(tmp_path, monkeypatch):
    """A non-empty opportunity scope cannot be downgraded to a successful NO_SIGNAL cycle."""
    cycle = _run_fake_cycle(tmp_path, monkeypatch, candidate_count=1)

    assert cycle["status"] == "RETRYABLE"
    assert cycle["current_stage"] == "simulation"
    assert "cycle_outcome" not in cycle["results"]
    assert cycle["results"]["acceptance"]["verdict"] == "REJECTED"
