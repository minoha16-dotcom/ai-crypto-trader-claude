import json
from contextlib import contextmanager

from backend import vike_acceptance_readonly as audit
from backend.vike_research import LIVE_RESEARCH_START_MS


def test_read_only_v3_gate_accepts_complete_chain_without_schema_writes(monkeypatch):
    event_key = "v2|binance_usdm|BINANCE_USDM_PERPETUAL|BTCUSDT|LONG|15m|1793491200000"
    event = {
        "event_key": event_key, "symbol": "BTCUSDT", "side": "LONG",
        "timeframe": "15m", "signal_time_ms": LIVE_RESEARCH_START_MS,
        "source_exchange": "binance_usdm", "market_scope": "BINANCE_USDM_PERPETUAL", "created_at_ms": LIVE_RESEARCH_START_MS,
    }
    assumptions = {
        "simulation_contract_version": 3, "horizon_bars": 48,
        "horizon_minutes": 720,
        "accounting_contract": "GROSS_MINUS_FEES_MINUS_SLIPPAGE_MINUS_SIGNED_FUNDING_COST",
    }
    simulation = {
        "event_key": event_key, "symbol": "BTCUSDT", "side": "LONG",
        "signal_time_ms": LIVE_RESEARCH_START_MS, "entry_time_ms": LIVE_RESEARCH_START_MS,
        "source_exchange": "binance_usdm", "market_scope": "BINANCE_USDM_PERPETUAL",
        "status": "CLOSED",
        "exit_time_ms": LIVE_RESEARCH_START_MS + 48 * 900000,
        "entry_reference_price": 100.0, "exit_reference_price": 100.0,
        "entry_price": 100.1, "exit_price": 99.9, "stop_price": 98.0,
        "gross_r": 0.0, "fees_r": 0.1, "slippage_r": 0.1,
        "funding_r": 0.0, "net_r": -0.2, "exit_bar": 48,
        "bars_held": 48, "exit_reason": "TIME",
        "assumptions_json": json.dumps(assumptions),
    }
    label = {
        "event_key": event_key, "source_exchange": "binance_usdm",
        "market_scope": "BINANCE_USDM_PERPETUAL", "symbol": "BTCUSDT",
        "side": "LONG", "signal_time_ms": LIVE_RESEARCH_START_MS,
        "gross_r": 0.0, "fees_r": 0.1,
        "slippage_r": 0.1, "funding_r": 0.0, "net_r": -0.2,
        "exit_reason": "TIME", "exit_bar": 48,
        "label_contract_version": 1, "label": 0, "training_eligible": 0,
    }

    label_rows = [label]

    class DB:
        def execute(self, sql, params=()):
            if "FROM vike_opportunity_events" in sql:
                rows = [event]
            elif "FROM vike_shadow_observations" in sql:
                rows = [{k: event[k] for k in ("event_key", "symbol", "side", "timeframe", "signal_time_ms")}]
            elif "FROM vike_paper_simulations" in sql:
                rows = [simulation]
            elif "FROM vike_matured_labels" in sql:
                rows = label_rows
            else:
                raise AssertionError(f"Unexpected query: {sql}")
            return type("Cursor", (), {"fetchall": lambda self: rows})()

    @contextmanager
    def fake_connect():
        yield DB()

    monkeypatch.setattr(audit, "connect", fake_connect)
    monkeypatch.setattr(audit, "_is_postgres", lambda: False)
    monkeypatch.setattr(audit, "_columns", lambda db, table: audit.REQUIRED_COLUMNS[table])
    result = audit.acceptance_report_read_only()

    assert result["verdict"] == "ACCEPTED"
    assert result["checks"]["v3_simulation_accounting_valid"]
    assert result["checks"]["v3_matured_label_accounting_valid"]
    assert result["counts"]["v3_matured_labels"] == 1
    assert result["mode"] == "READ_ONLY_AUDIT"

    # A closed V3 simulation without a matured V3 label must fail closed.
    label_rows.clear()
    rejected = audit.acceptance_report_read_only()
    assert rejected["verdict"] == "REJECTED"
    assert not rejected["checks"]["v3_matured_label_accounting_valid"]
    assert rejected["counts"]["closed_v3_simulations_missing_v3_label"] == 1
