"""DOGE live-event regression tests for Shadow invariance and idempotency.

Uses the exact DOGEUSDT LONG event payload supplied from the live scan,
a deterministic SHADOW_ONLY LR artifact, and an in-memory DB contract fake.
No exchange calls, paper trades, or orders are performed.
"""
import asyncio
import base64
import copy
import json
from contextlib import contextmanager

from backend import main as main_module
from backend.ml_shadow import FEATURE_NAMES


DOGE_EVENT = {
    "symbol": "DOGEUSDT",
    "side": "LONG",
    "timeframe": "15m",
    "market_scope": "BINANCE_USDM_PERPETUAL",
    "signal_time_ms": 1796543099999,
    "feature_available_time_ms": 1796543099999,
    "htf_1h_close_time_ms": 1796540399999,
    "htf_4h_close_time_ms": 1796529599999,
    "raw_features": {
        "ret_1": 0.004144851657940762,
        "ret_4": 0.008766162612316553,
        "ret_16": 0.009872751206669639,
        "atr_pct": 0.006824711122797606,
        "donchian_width_pct": 0.02433195741907458,
        "channel_position": 1.0178571428571421,
        "volume_ratio": 1.1118751877741264,
        "rsi14": 0.7047258882519774,
        "hour_sin": 0.9659258262890683,
        "hour_cos": -0.25881904510252063,
        "htf_1h_ret_1": 0.005059392872855284,
        "htf_1h_ret_4": 0.01353149955634425,
        "htf_4h_ret_1": 0.0181859003143241,
        "htf_4h_ret_4": 0.015450067174205273,
    },
    "price": 0.04603,
    "atr": 0.0003141414529823738,
    "donchian_upper": 0.04601,
    "donchian_lower": 0.04489,
    "event_source": "DONCHIAN_20_CLOSED_15M",
}


def _artifact_base64():
    artifact = {
        "schema_version": 1,
        "artifact_status": "SHADOW_ONLY",
        "model_type": "logistic_regression",
        "model_version": "doge-idempotency-test",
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
        "logistic_regression": {"coef": [0.05] * 14, "intercept": -0.1},
    }
    raw = json.dumps(artifact, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


class _Cursor:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row


class _IdempotentDB:
    """Small DB fake that enforces the route's event/prediction uniqueness checks."""

    def __init__(self):
        self.predictions = {}
        self.observations = {}
        # Seed pre-existing open paper positions; scan must leave them untouched.
        self.open_trades = [{"id": 101}, {"id": 102}]
        self.trade_insert_count = 0

    def execute(self, sql, params=()):
        normalized = " ".join(sql.lower().split())

        if normalized.startswith("select id from ml_shadow_predictions"):
            key = tuple(params)
            existing = self.predictions.get(key)
            return _Cursor({"id": existing["id"]} if existing else None)

        if normalized.startswith("insert into ml_shadow_predictions"):
            model_version, artifact_sha, symbol, side, timeframe, signal_ms = params[:6]
            key = (symbol, side, timeframe, signal_ms, model_version)
            if key in self.predictions:
                return _Cursor(None)
            self.predictions[key] = {
                "id": len(self.predictions) + 1,
                "artifact_sha256": artifact_sha,
                "probability": params[6],
                "event_key": params[9],
            }
            return _Cursor({"id": self.predictions[key]["id"]})

        if normalized.startswith("insert into vike_shadow_observations"):
            event_key = params[0]
            if event_key in self.observations:
                return _Cursor(None)
            self.observations[event_key] = {
                "id": len(self.observations) + 1,
                "technical_score": params[5],
                "features_sha256": params[6],
            }
            return _Cursor({"id": self.observations[event_key]["id"]})

        if normalized.startswith("insert into trades"):
            self.trade_insert_count += 1
            self.open_trades.append(dict(params))
            return _Cursor({"id": self.trade_insert_count})

        return _Cursor(None)


def _run_scan(monkeypatch, db, enabled):
    @contextmanager
    def fake_connect():
        yield db

    monkeypatch.setattr(main_module, "connect", fake_connect)
    monkeypatch.setattr(main_module.settings, "ml_shadow_mode_enabled", enabled)
    monkeypatch.setattr(main_module.settings, "ml_shadow_model_path", "")
    monkeypatch.setenv("ML_SHADOW_MODEL_JSON_BASE64", _artifact_base64())
    monkeypatch.setattr(
        main_module,
        "scan_vike_candidates",
        lambda requested=None: _async_candidates([copy.deepcopy(DOGE_EVENT)]),
    )
    trade_calls = []
    monkeypatch.setattr(
        main_module, "open_trade",
        lambda *args, **kwargs: trade_calls.append((args, kwargs)),
    )
    result = asyncio.run(main_module.vike_ai_scan())
    return result, trade_calls


async def _async_candidates(value):
    return value


def test_live_doge_technical_score_and_rank_are_identical_shadow_on_off(monkeypatch):
    shadow_off_db = _IdempotentDB()
    shadow_on_db = _IdempotentDB()

    shadow_off, off_trade_calls = _run_scan(monkeypatch, shadow_off_db, False)
    shadow_on, on_trade_calls = _run_scan(monkeypatch, shadow_on_db, True)

    off = shadow_off["results"][0]
    on = shadow_on["results"][0]
    assert off["symbol"] == on["symbol"] == "DOGEUSDT"
    assert off["side"] == on["side"] == "LONG"
    assert off["technical_score"] == on["technical_score"] == 81.48
    assert off["rank"] == on["rank"] == 1
    assert shadow_off["model_predictions_recorded"] == 0
    assert shadow_on["model_predictions_recorded"] == 0
    assert on["shadow_status"] == "MODEL_PREDICTION_AVAILABLE"
    assert on["shadow_persistence"] == "RESEARCH_CYCLE_ONLY"
    assert on["event_key"] == "v2|binance_usdm|BINANCE_USDM_PERPETUAL|DOGEUSDT|LONG|15m|1796543099999"
    assert 0.0 < on["model_probability"] < 1.0
    assert off_trade_calls == on_trade_calls == []
    assert shadow_off_db.trade_insert_count == shadow_on_db.trade_insert_count == 0
    assert len(shadow_off_db.open_trades) == len(shadow_on_db.open_trades) == 2


def test_repeated_scan_does_not_duplicate_doge_prediction_or_observation(monkeypatch):
    db = _IdempotentDB()

    open_count_before = len(db.open_trades)
    first, first_trade_calls = _run_scan(monkeypatch, db, True)
    second, second_trade_calls = _run_scan(monkeypatch, db, True)

    assert first["candidate_count"] == second["candidate_count"] == 1
    assert first["model_predictions_recorded"] == second["model_predictions_recorded"] == 0
    assert first["new_observations"] == second["new_observations"] == 0
    assert db.predictions == {}
    assert db.observations == {}
    expected_event_key = "v2|binance_usdm|BINANCE_USDM_PERPETUAL|DOGEUSDT|LONG|15m|1796543099999"
    assert first["results"][0]["event_key"] == second["results"][0]["event_key"] == expected_event_key
    assert first["results"][0]["shadow_persistence"] == "RESEARCH_CYCLE_ONLY"
    assert first["results"][0]["technical_score"] == second["results"][0]["technical_score"]
    assert first["results"][0]["rank"] == second["results"][0]["rank"] == 1
    assert first_trade_calls == second_trade_calls == []
    assert db.trade_insert_count == 0
    assert len(db.open_trades) == open_count_before == 2
