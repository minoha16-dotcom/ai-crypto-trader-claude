"""End-to-end contract tests for the Vike diagnostic-only Shadow runtime.

These tests exercise the live scan route with deterministic closed-candle
candidates and a real Logistic Regression artifact loader/predictor. Database
writes are isolated in a fake connection; no exchange, paper-trade, or order
operation is allowed.
"""
import asyncio
import base64
import json
from contextlib import contextmanager

import pytest

from backend import main as main_module
from backend.ml_shadow import FEATURE_NAMES
from backend.vike_live import _closed, _context_returns


def _closed_signal_time():
    value = 1_800_000_000_000
    return value - (value % 900_000) + 899_999


def _candidate(symbol, side, *, momentum, htf, volume, channel_position):
    signal = _closed_signal_time()
    h1_close = signal - (signal % 3_600_000) + 3_599_999
    if h1_close > signal:
        h1_close -= 3_600_000
    h4_close = signal - (signal % 14_400_000) + 14_399_999
    if h4_close > signal:
        h4_close -= 14_400_000
    raw = {
        "ret_1": momentum,
        "ret_4": momentum * 2,
        "ret_16": momentum * 3,
        "atr_pct": 0.01,
        "donchian_width_pct": 0.02,
        "channel_position": channel_position,
        "volume_ratio": volume,
        "rsi14": 0.62,
        "hour_sin": 0.5,
        "hour_cos": 0.8660254,
        "htf_1h_ret_1": htf,
        "htf_1h_ret_4": htf * 2,
        "htf_4h_ret_1": htf * 3,
        "htf_4h_ret_4": htf * 4,
    }
    return {
        "symbol": symbol,
        "side": side,
        "timeframe": "15m",
        "market_scope": "BINANCE_USDM_PERPETUAL",
        "signal_time_ms": signal,
        "feature_available_time_ms": signal,
        "htf_1h_close_time_ms": h1_close,
        "htf_4h_close_time_ms": h4_close,
        "raw_features": raw,
        "price": 100.0,
        "event_source": "DONCHIAN_20_CLOSED_15M",
    }


def _artifact_base64():
    artifact = {
        "schema_version": 1,
        "artifact_status": "SHADOW_ONLY",
        "model_type": "logistic_regression",
        "model_version": "e2e-test-shadow",
        "feature_names": list(FEATURE_NAMES),
        "market_scope": "BINANCE_USDM_PERPETUAL",
        "timeframe": "15m",
        "training_cutoff_utc": "2026-05-01T00:00:00Z",
        "dataset_sha256": "a" * 64,
        "research_report_sha256": "b" * 64,
        "independent_evidence_sha256": "c" * 64,
        "approval": "NOT_APPROVED_RESEARCH_SHADOW_ONLY",
        "quality_gate_summary": {"status": "PASSED", "dataset_integrity": {"dataset_sha256": "a" * 64}, "double_cost_source_report_sha256": "d" * 64, "funding_source_report_sha256": "e" * 64, "walk_forward_folds": 3, "minimum_group_examples": 200, "top_tercile_vs_all_oos_uplift_r": 0.01, "selected_net_expectancy_r": 0.02, "uplift_ci_95_lower_r": 0.001, "double_costs_pass": True, "funding_provenance_verified": True, "holdout_excluded": True},
        "standard_scaler": {"mean": [0.0] * 14, "scale": [1.0] * 14},
        "logistic_regression": {
            "coef": [0.05] * 14,
            "intercept": -0.1,
        },
    }
    raw = json.dumps(artifact, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


class _Cursor:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeDB:
    def __init__(self):
        self.statements = []

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        normalized = " ".join(sql.lower().split())
        if normalized.startswith("insert into ml_shadow_predictions"):
            return _Cursor({"id": len(self.statements)})
        if "insert into vike_shadow_observations" in normalized:
            return _Cursor({"id": len(self.statements)})
        return _Cursor(None)


@pytest.fixture
def isolated_runtime(monkeypatch):
    db = _FakeDB()

    @contextmanager
    def fake_connect():
        yield db

    monkeypatch.setattr(main_module, "connect", fake_connect)
    monkeypatch.setattr(main_module.settings, "ml_shadow_mode_enabled", True)
    monkeypatch.setattr(main_module.settings, "ml_shadow_model_path", "")
    monkeypatch.setenv("ML_SHADOW_MODEL_JSON_BASE64", _artifact_base64())
    return db


def test_vike_scan_runs_real_shadow_prediction_without_persisting_telemetry(
    monkeypatch, isolated_runtime
):
    candidates = [
        _candidate("BTCUSDT", "LONG", momentum=0.004, htf=0.003,
                   volume=2.5, channel_position=1.2),
        _candidate("ETHUSDT", "SHORT", momentum=-0.002, htf=-0.001,
                   volume=1.4, channel_position=-0.2),
    ]
    monkeypatch.setattr(
        main_module, "scan_vike_candidates",
        lambda requested=None: _async_result(candidates),
    )
    trade_calls = []
    monkeypatch.setattr(
        main_module, "open_trade",
        lambda *args, **kwargs: trade_calls.append((args, kwargs)),
    )

    result = asyncio.run(main_module.vike_ai_scan())

    assert result["candidate_count"] == 2
    assert result["model_shadow_status"] == "READY"
    assert result["model_predictions_recorded"] == 0
    assert result["new_observations"] == 0
    assert result["diagnostic_only"] is True
    assert result["trade_decision_changed"] is False
    assert result["trading_enabled"] is False
    assert all(row["shadow_status"] == "MODEL_PREDICTION_AVAILABLE"
               for row in result["results"][:2])
    assert all(0.0 < row["model_probability"] < 1.0
               for row in result["results"][:2])
    assert [row["rank"] for row in result["results"][:2]] == [1, 2]
    assert not any("insert into ml_shadow_predictions" in sql.lower()
                   for sql, _ in isolated_runtime.statements)
    assert not any("insert into vike_shadow_observations" in sql.lower()
                   for sql, _ in isolated_runtime.statements)
    assert all(row["shadow_persistence"] == "RESEARCH_CYCLE_ONLY"
               for row in result["results"][:2])
    assert trade_calls == []


async def _async_result(value):
    return value


def test_shadow_probability_never_changes_technical_ranking(monkeypatch):
    candidates = [
        _candidate("BTCUSDT", "LONG", momentum=0.004, htf=0.003,
                   volume=2.5, channel_position=1.2),
        _candidate("ETHUSDT", "SHORT", momentum=-0.002, htf=-0.001,
                   volume=1.4, channel_position=-0.2),
    ]

    def run(enabled):
        db = _FakeDB()

        @contextmanager
        def fake_connect():
            yield db

        monkeypatch.setattr(main_module, "connect", fake_connect)
        monkeypatch.setattr(main_module.settings, "ml_shadow_mode_enabled", enabled)
        monkeypatch.setattr(main_module.settings, "ml_shadow_model_path", "")
        monkeypatch.setenv("ML_SHADOW_MODEL_JSON_BASE64", _artifact_base64())
        monkeypatch.setattr(
            main_module, "scan_vike_candidates",
            lambda requested=None: _async_result(candidates),
        )
        return asyncio.run(main_module.vike_ai_scan())

    disabled = run(False)
    enabled = run(True)

    disabled_order = [(row["symbol"], row["side"], row["technical_score"], row["rank"])
                      for row in disabled["results"][:2]]
    enabled_order = [(row["symbol"], row["side"], row["technical_score"], row["rank"])
                     for row in enabled["results"][:2]]
    assert enabled_order == disabled_order
    assert enabled["model_predictions_recorded"] == 0
    assert disabled["model_predictions_recorded"] == 0


def test_closed_candle_filter_excludes_forming_15m_bar():
    now_ms = 1_800_000_000_000
    closed = [0, 100.0, 101.0, 99.0, 100.5, 10.0, now_ms - 1]
    forming = [900_000, 100.5, 102.0, 100.0, 101.5, 12.0, now_ms + 899_999]
    assert _closed([closed, forming], now_ms) == [closed]


def test_higher_timeframe_context_uses_only_fully_closed_candles():
    signal = _closed_signal_time()
    older_close = signal - 3_600_000
    newest_closed = signal - (signal % 3_600_000) + 3_599_999
    if newest_closed > signal:
        newest_closed -= 3_600_000
    forming_close = newest_closed + 3_600_000
    rows = []
    closes = [96.0, 97.0, 98.0, 99.0, 100.0]
    for index, close in enumerate(closes):
        close_time = newest_closed - (4 - index) * 3_600_000
        rows.append([index * 3_600_000, close - 0.5, close + 1.0,
                     close - 1.0, close, 10.0 + index, close_time])
    rows.append([5 * 3_600_000, 100.0, 103.0, 99.0, 102.0, 20.0, forming_close])
    ret1, ret4, close_time = _context_returns(rows, signal, 3_600_000)
    assert close_time == newest_closed
    assert ret1 == pytest.approx(100.0 / 99.0 - 1.0)
    assert ret4 == pytest.approx(100.0 / 96.0 - 1.0)
