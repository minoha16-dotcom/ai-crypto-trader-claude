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
            elif "FROM vike_paper_positions" in sql:
                rows = []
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


def test_read_only_v3_gate_accepts_only_valid_pending_positions(monkeypatch):
    event_key = "v2|bybit_linear|BYBIT_LINEAR_PERPETUAL|ETHUSDT|LONG|15m|1797499799999"
    event = {
        "event_key": event_key, "symbol": "ETHUSDT", "side": "LONG",
        "timeframe": "15m", "signal_time_ms": LIVE_RESEARCH_START_MS,
        "source_exchange": "bybit_linear", "market_scope": "BYBIT_LINEAR_PERPETUAL",
        "created_at_ms": LIVE_RESEARCH_START_MS,
    }
    shadow = {k: event[k] for k in ("event_key", "symbol", "side", "timeframe", "signal_time_ms")}
    position = {
        "event_key": event_key, "status": "OPEN", "bars_observed": 0,
        "data_status": "WAITING_FOR_CLOSED_BAR",
    }

    class DB:
        def execute(self, sql, params=()):
            if "information_schema.columns" in sql:
                raise AssertionError("SQLite column path expected")
            if "FROM vike_opportunity_events" in sql:
                rows = [event]
            elif "FROM vike_shadow_observations" in sql:
                rows = [shadow]
            elif "FROM vike_paper_simulations" in sql:
                rows = []
            elif "FROM vike_matured_labels" in sql:
                rows = []
            elif "FROM vike_paper_positions" in sql:
                rows = [position]
            else:
                raise AssertionError(f"Unexpected query: {sql}")
            return type("Cursor", (), {"fetchall": lambda self: rows})()

    @contextmanager
    def fake_connect():
        yield DB()

    monkeypatch.setattr(audit, "connect", fake_connect)
    monkeypatch.setattr(audit, "_is_postgres", lambda: False)
    monkeypatch.setattr(audit, "_columns", lambda db, table: audit.REQUIRED_COLUMNS[table])

    accepted = audit.acceptance_report_read_only()
    assert accepted["verdict"] == "ACCEPTED"
    assert accepted["checks"]["v3_simulations_present"]
    assert accepted["checks"]["v3_pending_positions_valid"]
    assert accepted["checks"]["v3_matured_label_accounting_valid"]
    assert accepted["counts"]["opportunities_pending_maturity"] == 1
    assert accepted["counts"]["unaccounted_pending_opportunities"] == 0

    # A DATA_GAP position is not a healthy pending lifecycle and must fail closed.
    position["data_status"] = "DATA_GAP"
    rejected = audit.acceptance_report_read_only()
    assert rejected["verdict"] == "REJECTED"
    assert not rejected["checks"]["v3_pending_positions_valid"]
    assert rejected["counts"]["unaccounted_pending_opportunities"] == 1

    # A position at the 48-bar boundary must already have a closed simulation.
    position["data_status"] = "OK"
    position["bars_observed"] = 48
    rejected_at_horizon = audit.acceptance_report_read_only()
    assert rejected_at_horizon["verdict"] == "REJECTED"
    assert rejected_at_horizon["counts"]["unaccounted_pending_opportunities"] == 1

    # Malformed lifecycle counters fail closed instead of crashing the audit.
    position["bars_observed"] = "not-an-integer"
    rejected_malformed = audit.acceptance_report_read_only()
    assert rejected_malformed["verdict"] == "REJECTED"
    assert rejected_malformed["counts"]["unaccounted_pending_opportunities"] == 1

    # An OPEN position must remain below the horizon to qualify as pending.
    position["bars_observed"] = 47
    accepted_near_horizon = audit.acceptance_report_read_only()
    assert accepted_near_horizon["verdict"] == "ACCEPTED"
