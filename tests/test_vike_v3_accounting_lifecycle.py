import json
from contextlib import contextmanager

import pytest

from backend import vike_research as research
from backend import vike_acceptance_readonly as audit
from backend.vike_research import LIVE_RESEARCH_START_MS


@pytest.mark.parametrize(
    ("shadow_payload", "insert_rowcount", "expected_created", "expect_shadow_update"),
    [
        (json.dumps({"outcome_lifecycle_version": 1}), 1, 1, True),
        ({"outcome_lifecycle_version": 1}, 1, 1, True),
        ("{}", 1, 1, False),
        (json.dumps({"outcome_lifecycle_version": 1}), 0, 0, False),
    ],
)
def test_mature_labels_persists_v3_exit_bar_and_only_updates_managed_shadow(
    monkeypatch, shadow_payload, insert_rowcount, expected_created, expect_shadow_update,
):
    event_key = "v3|binance_usdm|BINANCE_USDM_PERPETUAL|BTCUSDT|LONG|15m|1793491200000"
    now = 1_800_000_000_000
    row = {
        "event_key": event_key, "source_exchange": "binance_usdm",
        "market_scope": "BINANCE_USDM_PERPETUAL", "symbol": "BTCUSDT",
        "side": "LONG", "signal_time_ms": LIVE_RESEARCH_START_MS,
        "feature_json": "{}", "gross_r": -1.0, "fees_r": 0.1,
        "funding_r": 0.0, "slippage_r": 0.05, "net_r": -1.15,
        "exit_reason": "STOP", "exit_time_ms": now, "bars_held": 9,
        "exit_bar": 9,
        "assumptions_json": json.dumps({"simulation_contract_version": 3}),
    }
    statements = []

    class Cursor:
        def __init__(self, row=None, rowcount=1):
            self.row = row
            self.rowcount = rowcount
        def fetchall(self):
            return [row]
        def fetchone(self):
            return self.row

    class DB:
        def execute(self, sql, params=()):
            normalized = " ".join(sql.lower().split())
            statements.append((normalized, params))
            if normalized.startswith("select e.*,s.gross_r"):
                return Cursor()
            if normalized.startswith("insert into vike_matured_labels"):
                assert "exit_bar" in normalized
                assert "label_contract_version" in normalized
                assert params[0] == event_key
                assert 9 in params
                assert 1 in params
                return Cursor(rowcount=insert_rowcount)
            if normalized.startswith("select outcome_status,payload from vike_shadow_observations"): 
                return Cursor({"outcome_status": "PENDING", "payload": shadow_payload})
            if normalized.startswith("update vike_shadow_observations"):
                assert "outcome_status='matured'" in normalized
                assert "shadow_status" not in normalized
                assert params == (event_key,)
                return Cursor()
            raise AssertionError(f"Unexpected SQL: {normalized}")

    @contextmanager
    def fake_connect():
        yield DB()

    monkeypatch.setattr(research, "ensure_research_schema", lambda: None)
    monkeypatch.setattr(research, "connect", fake_connect)
    monkeypatch.setattr(research.time, "time", lambda: now / 1000)

    result = research.mature_labels()

    assert result["labels_created"] == expected_created
    insert_index = next(i for i, (sql, _) in enumerate(statements) if sql.startswith("insert into vike_matured_labels"))
    update_indices = [i for i, (sql, _) in enumerate(statements) if sql.startswith("update vike_shadow_observations")]
    shadow_reads = [sql for sql, _ in statements if sql.startswith("select outcome_status,payload")]
    assert bool(update_indices) is expect_shadow_update
    if expect_shadow_update:
        assert insert_index < update_indices[0]
    if insert_rowcount == 0:
        assert not shadow_reads


def _acceptance_fixture():
    event_key = "v3|binance_usdm|BINANCE_USDM_PERPETUAL|BTCUSDT|LONG|15m|1793491200000"
    event = {
        "event_key": event_key, "symbol": "BTCUSDT", "side": "LONG",
        "timeframe": "15m", "signal_time_ms": LIVE_RESEARCH_START_MS,
        "source_exchange": "binance_usdm", "market_scope": "BINANCE_USDM_PERPETUAL",
        "created_at_ms": LIVE_RESEARCH_START_MS,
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
        "status": "CLOSED", "exit_time_ms": LIVE_RESEARCH_START_MS + 9 * 900000,
        "entry_reference_price": 100.0, "exit_reference_price": 98.0,
        "entry_price": 100.1, "exit_price": 98.1, "stop_price": 98.0,
        "gross_r": -1.0, "fees_r": 0.1, "slippage_r": 0.1,
        "funding_r": 0.0, "net_r": -1.2, "exit_bar": 9,
        "bars_held": 9, "exit_reason": "STOP",
        "assumptions_json": json.dumps(assumptions),
    }
    label = {
        "event_key": event_key, "source_exchange": "binance_usdm",
        "market_scope": "BINANCE_USDM_PERPETUAL", "symbol": "BTCUSDT",
        "side": "LONG", "signal_time_ms": LIVE_RESEARCH_START_MS,
        "gross_r": -1.0 + 1e-15, "fees_r": 0.1, "slippage_r": 0.1,
        "funding_r": 0.0, "net_r": -1.2 - 1e-15,
        "exit_reason": "STOP", "exit_bar": 9,
        "label_contract_version": 1, "label": 0, "training_eligible": 0,
    }
    shadow = {
        "event_key": event_key, "symbol": "BTCUSDT", "side": "LONG",
        "timeframe": "15m", "signal_time_ms": LIVE_RESEARCH_START_MS,
        "outcome_status": "MATURED",
        "payload": json.dumps({"outcome_lifecycle_version": 1}),
    }
    return event, simulation, label, shadow


def _run_acceptance(monkeypatch, *, simulation=None, label=None, shadow=None):
    event, base_sim, base_label, base_shadow = _acceptance_fixture()
    simulation = simulation or base_sim
    label = label or base_label
    shadow = shadow or base_shadow

    class DB:
        def execute(self, sql, params=()):
            if "FROM vike_opportunity_events" in sql:
                rows = [event]
            elif "FROM vike_shadow_observations" in sql:
                rows = [shadow]
            elif "FROM vike_paper_simulations" in sql:
                rows = [simulation]
            elif "FROM vike_matured_labels" in sql:
                rows = [label]
            else:
                raise AssertionError(f"Unexpected query: {sql}")
            return type("Cursor", (), {"fetchall": lambda self: rows})()

    @contextmanager
    def fake_connect():
        yield DB()

    monkeypatch.setattr(audit, "connect", fake_connect)
    monkeypatch.setattr(audit, "_is_postgres", lambda: False)
    monkeypatch.setattr(audit, "_columns", lambda db, table: audit.REQUIRED_COLUMNS[table])
    return audit.acceptance_report_read_only()


def test_acceptance_checks_shadow_lifecycle_exit_bar_and_label_sign(monkeypatch):
    result = _run_acceptance(monkeypatch)
    assert result["verdict"] == "ACCEPTED"
    assert result["checks"]["shadow_outcome_lifecycle_consistent"]
    assert result["checks"]["v3_label_exit_bar_consistent"]
    assert result["checks"]["v3_label_result_consistent"]
    assert result["checks"]["v3_labels_linked_to_closed_simulations"]
    assert result["checks"]["paper_label_parity"]


def test_acceptance_rejects_matured_label_when_shadow_stays_pending(monkeypatch):
    _, _, _, shadow = _acceptance_fixture()
    shadow["outcome_status"] = "PENDING"
    result = _run_acceptance(monkeypatch, shadow=shadow)
    assert result["verdict"] == "REJECTED"
    assert not result["checks"]["shadow_outcome_lifecycle_consistent"]


def test_acceptance_rejects_v3_label_exit_bar_mismatch(monkeypatch):
    _, _, label, _ = _acceptance_fixture()
    label["exit_bar"] = 8
    result = _run_acceptance(monkeypatch, label=label)
    assert result["verdict"] == "REJECTED"
    assert not result["checks"]["v3_label_exit_bar_consistent"]


def test_acceptance_rejects_label_classification_inconsistent_with_net_r(monkeypatch):
    _, _, label, _ = _acceptance_fixture()
    label["label"] = 1
    result = _run_acceptance(monkeypatch, label=label)
    assert result["verdict"] == "REJECTED"
    assert not result["checks"]["v3_label_result_consistent"]


def test_acceptance_ignores_legacy_shadow_lifecycle_and_legacy_exit_bar(monkeypatch):
    _, _, _, shadow = _acceptance_fixture()
    shadow["payload"] = "{}"
    shadow["outcome_status"] = "PENDING"
    _, _, label, _ = _acceptance_fixture()
    label["label_contract_version"] = None
    label["exit_bar"] = None
    result = _run_acceptance(monkeypatch, label=label, shadow=shadow)
    assert result["checks"]["shadow_outcome_lifecycle_consistent"]
    assert result["checks"]["v3_label_exit_bar_consistent"]


def test_mature_labels_rolls_back_label_when_shadow_update_races(monkeypatch):
    event_key = "v3|binance_usdm|BINANCE_USDM_PERPETUAL|ETHUSDT|SHORT|15m|1793491200000"
    now = 1_800_000_000_000
    row = {
        "event_key": event_key, "source_exchange": "binance_usdm",
        "market_scope": "BINANCE_USDM_PERPETUAL", "symbol": "ETHUSDT",
        "side": "SHORT", "signal_time_ms": LIVE_RESEARCH_START_MS,
        "feature_json": "{}", "gross_r": -1.0, "fees_r": 0.1,
        "funding_r": 0.0, "slippage_r": 0.05, "net_r": -1.15,
        "exit_reason": "STOP", "exit_time_ms": now, "bars_held": 9,
        "exit_bar": 9,
        "assumptions_json": json.dumps({"simulation_contract_version": 3}),
    }
    statements = []
    rollback_errors = []

    class Cursor:
        def __init__(self, row=None, rowcount=1):
            self.row = row
            self.rowcount = rowcount
        def fetchall(self):
            return [row]
        def fetchone(self):
            return self.row

    class DB:
        def execute(self, sql, params=()):
            normalized = " ".join(sql.lower().split())
            statements.append((normalized, params))
            if normalized.startswith("select e.*,s.gross_r"):
                return Cursor()
            if normalized.startswith("insert into vike_matured_labels"):
                return Cursor(rowcount=1)
            if normalized.startswith("select outcome_status,payload from vike_shadow_observations"):
                return Cursor({"outcome_status": "PENDING", "payload": {"outcome_lifecycle_version": 1}})
            if normalized.startswith("update vike_shadow_observations"):
                return Cursor(rowcount=0)
            raise AssertionError(f"Unexpected SQL: {normalized}")

    @contextmanager
    def fake_connect():
        try:
            yield DB()
        except Exception as exc:
            rollback_errors.append(exc)
            raise

    monkeypatch.setattr(research, "ensure_research_schema", lambda: None)
    monkeypatch.setattr(research, "connect", fake_connect)
    monkeypatch.setattr(research.time, "time", lambda: now / 1000)

    with pytest.raises(RuntimeError, match="versioned Shadow outcome update failed"):
        research.mature_labels()

    assert len(rollback_errors) == 1
    assert any(sql.startswith("insert into vike_matured_labels") for sql, _ in statements)
    assert any(sql.startswith("update vike_shadow_observations") for sql, _ in statements)


def test_acceptance_rejects_unsupported_v3_label_contract_version(monkeypatch):
    _, _, label, _ = _acceptance_fixture()
    label["label_contract_version"] = 2
    result = _run_acceptance(monkeypatch, label=label)
    assert result["verdict"] == "REJECTED"
    assert not result["checks"]["v3_label_contract_version_supported"]
