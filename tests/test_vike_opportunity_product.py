import base64
import sqlite3

from fastapi.testclient import TestClient

from backend.config import settings
from backend.main import app
from backend.vike_live import technical_rank_score


def auth_headers():
    token = base64.b64encode(b"test-trader:test-only-password").decode()
    return {"Authorization": f"Basic {token}"}


def candidate(side="LONG"):
    raw = {
        "ret_1": 0.01, "ret_4": 0.02, "ret_16": 0.03,
        "atr_pct": 0.01, "donchian_width_pct": 0.02,
        "channel_position": 1.5 if side == "LONG" else -0.5,
        "volume_ratio": 2.5, "rsi14": 0.65,
        "hour_sin": 0.0, "hour_cos": 1.0,
        "htf_1h_ret_1": 0.01, "htf_1h_ret_4": 0.02,
        "htf_4h_ret_1": 0.03, "htf_4h_ret_4": 0.04,
    }
    if side == "SHORT":
        for name in ("ret_1", "ret_4", "ret_16", "htf_1h_ret_1",
                     "htf_1h_ret_4", "htf_4h_ret_1", "htf_4h_ret_4"):
            raw[name] = -raw[name]
    return {
        "symbol": "BTCUSDT", "side": side, "timeframe": "15m",
        "market_scope": "BINANCE_USDM_PERPETUAL",
        "signal_time_ms": 1_800_000_899_999,
        "feature_available_time_ms": 1_800_000_899_999,
        "htf_1h_close_time_ms": 1_800_000_599_999,
        "htf_4h_close_time_ms": 1_800_000_599_999,
        "raw_features": raw, "price": 100.0, "atr": 1.0,
        "donchian_upper": 99.0, "donchian_lower": 97.0,
        "event_source": "DONCHIAN_20_CLOSED_15M",
    }


def test_technical_rank_score_is_bounded_and_not_a_probability():
    long_score = technical_rank_score(candidate("LONG"))
    short_score = technical_rank_score(candidate("SHORT"))
    assert long_score["score"] == 100.0
    assert short_score["score"] == 100.0
    assert long_score["policy"] == "TECHNICAL_HEURISTIC_V1_NOT_A_PROBABILITY"
    assert set(long_score["components"]) == {
        "directional_momentum", "higher_timeframe_alignment",
        "relative_volume", "breakout_extension",
    }


def test_vike_scan_works_without_model_and_deduplicates_shadow_observations(monkeypatch, tmp_path):
    db_path = tmp_path / "vike-observations.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{db_path}")
    monkeypatch.setattr(settings, "ml_shadow_mode_enabled", False)
    monkeypatch.setattr(settings, "ml_shadow_model_path", "")
    monkeypatch.setattr("backend.main.scan_vike_candidates", lambda symbols: _candidates())
    monkeypatch.setattr(
        "backend.main.open_trade",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("paper trade path called")),
    )

    with TestClient(app) as client:
        first = client.post("/api/vike/scan?symbols=BTCUSDT", headers=auth_headers())
        second = client.post("/api/vike/scan?symbols=BTCUSDT", headers=auth_headers())
        journal = client.get("/api/vike/observations?limit=20", headers=auth_headers())
        ready = client.get("/api/ready")

    assert first.status_code == 200
    assert first.json()["ranked_count"] == 1
    assert first.json()["new_observations"] == 1
    assert first.json()["model_shadow_status"] == "DISABLED"
    assert first.json()["trading_enabled"] is False
    assert first.json()["results"][0]["technical_score"] == 100.0
    assert first.json()["results"][0]["model_probability"] is None
    assert second.status_code == 200
    assert second.json()["new_observations"] == 0
    assert journal.status_code == 200
    assert journal.json()["total"] == 1
    assert journal.json()["items"][0]["outcome_status"] == "PENDING"
    assert ready.status_code == 200

    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM vike_shadow_observations").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0


async def _candidates():
    return [candidate("LONG")]


def test_vike_scan_distinguishes_no_fresh_event_from_data_failure(monkeypatch, tmp_path):
    db_path = tmp_path / "vike-scan-status.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{db_path}")
    monkeypatch.setattr(settings, "ml_shadow_mode_enabled", False)
    monkeypatch.setattr(settings, "ml_shadow_model_path", "")

    async def no_fresh(symbols):
        return [{"symbol": "BTCUSDT", "status": "NO_FRESH_DONCHIAN_EVENT"}]

    async def unavailable(symbols):
        return [{"symbol": "BTCUSDT", "status": "DATA_UNAVAILABLE",
                 "error": "public Binance data unavailable"}]

    with TestClient(app) as client:
        monkeypatch.setattr("backend.main.scan_vike_candidates", no_fresh)
        no_event = client.post("/api/vike/scan?symbols=BTCUSDT", headers=auth_headers())
        no_event_journal = client.get("/api/vike/observations", headers=auth_headers())

        monkeypatch.setattr("backend.main.scan_vike_candidates", unavailable)
        failed = client.post("/api/vike/scan?symbols=BTCUSDT", headers=auth_headers())
        failed_journal = client.get("/api/vike/observations", headers=auth_headers())

    assert no_event.status_code == 200
    assert no_event.json()["scan_status"] == "NO_FRESH_EVENTS"
    assert no_event.json()["status_counts"] == {
        "opportunities_found": 0, "no_fresh_event": 1, "data_unavailable": 0,
    }
    assert failed.status_code == 200
    assert failed.json()["scan_status"] == "DATA_UNAVAILABLE"
    assert failed.json()["status_counts"] == {
        "opportunities_found": 0, "no_fresh_event": 0, "data_unavailable": 1,
    }
    assert "public Binance data unavailable" in failed.json()["results"][0]["error"]
    assert no_event_journal.json()["total"] == 0
    assert failed_journal.json()["total"] == 0

    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM vike_shadow_observations").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0


def test_vike_scan_reports_partial_data_failure_without_hiding_valid_candidate(monkeypatch, tmp_path):
    db_path = tmp_path / "vike-partial-status.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{db_path}")
    monkeypatch.setattr(settings, "ml_shadow_mode_enabled", False)
    monkeypatch.setattr(settings, "ml_shadow_model_path", "")

    async def mixed(symbols):
        return [candidate("LONG"),
                {"symbol": "ETHUSDT", "status": "DATA_UNAVAILABLE",
                 "error": "temporary upstream timeout"}]

    with TestClient(app) as client:
        monkeypatch.setattr("backend.main.scan_vike_candidates", mixed)
        response = client.post("/api/vike/scan?symbols=BTCUSDT,ETHUSDT", headers=auth_headers())
        journal = client.get("/api/vike/observations", headers=auth_headers())

    assert response.status_code == 200
    assert response.json()["scan_status"] == "PARTIAL_DATA_UNAVAILABLE"
    assert response.json()["status_counts"] == {
        "opportunities_found": 1, "no_fresh_event": 0, "data_unavailable": 1,
    }
    assert response.json()["new_observations"] == 1
    assert journal.json()["total"] == 1
