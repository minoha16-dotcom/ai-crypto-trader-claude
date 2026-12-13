import asyncio
import json
import threading
import time

import pytest

from backend import database, vike_api, vike_market_monitor
from backend.ml_shadow import SYMBOLS as LIVE_SYMBOLS


def _use_sqlite_db(monkeypatch, tmp_path):
    monkeypatch.setattr(database.settings, "database_url", f"sqlite:///{tmp_path / 'vike-cycle.sqlite'}")
    monkeypatch.setattr(vike_api, "connect", database.connect)
    monkeypatch.setattr(vike_api, "_is_postgres", lambda: False)
    monkeypatch.setattr(vike_api, "_SQLITE_CYCLE_LOCK", threading.Lock())
    monkeypatch.setattr(vike_api, "_ACTIVE_CYCLE_TASKS", {})


def _create_cycle():
    vike_api.ensure_cycle_schema()
    return vike_api._create_or_resume_cycle("test-request-key")


def _patch_fast_stages(monkeypatch):
    monkeypatch.setattr(vike_api, "ensure_market_monitor_schema", lambda: None)
    monkeypatch.setattr(vike_api, "ensure_research_schema", lambda: None)

    async def collect(provider=None):
        assert provider == "bybit"
        return {"status": "OK", "source_exchange": "bybit_linear", "errors": 0,
                "candles_inserted": 0, "funding_inserted": 8}

    async def scan(collect=False, provider=None):
        assert collect is False
        assert provider == "bybit"
        return [{"symbol": symbol, "status": "NO_FRESH_DONCHIAN_EVENT"} for symbol in LIVE_SYMBOLS]

    monkeypatch.setattr(vike_api, "collect_once", collect)
    monkeypatch.setattr(vike_api, "scan_vike_candidates", scan)
    monkeypatch.setattr(vike_api, "persist_candidates", lambda rows: {
        "inserted": 0, "shadow_observations_inserted": 0, "errors": [],
    })
    monkeypatch.setattr(vike_api, "simulate_pending_events", lambda limit: {
        "completed": 0, "pending_maturity": 0, "horizon_bars": 48,
    })
    monkeypatch.setattr(vike_api, "mature_labels", lambda limit: {
        "labels_created": 0, "training_eligible": 0,
    })
    monkeypatch.setattr(vike_api, "acceptance_report_read_only", lambda since_ms=None: {
        "verdict": "ACCEPTED", "blockers": [],
        "counts": {"opportunities": 1, "paper_simulations": 1, "matured_labels": 1},
        "horizon_bars": 48, "live_orders_enabled": False,
    })
    monkeypatch.setattr(vike_api, "_validate_market_data_coverage", lambda *args: {
        "passed": True, "blockers": [], "source_exchange": "bybit_linear",
    })


def test_cycle_post_returns_202_immediately_and_is_idempotent(monkeypatch, tmp_path):
    _use_sqlite_db(monkeypatch, tmp_path)
    monkeypatch.setattr(vike_api, "ensure_market_monitor_schema", lambda: None)
    monkeypatch.setattr(vike_api, "ensure_research_schema", lambda: None)
    scheduled = []
    monkeypatch.setattr(vike_api, "_schedule_cycle_task", lambda cycle_id: scheduled.append(cycle_id))

    first = asyncio.run(vike_api.cycle("gh-run-1"))
    first_body = json.loads(first.body)
    second = asyncio.run(vike_api.cycle("gh-run-1"))
    second_body = json.loads(second.body)

    assert first.status_code == 202
    assert first_body["cycle_id"] == second_body["cycle_id"]
    assert first_body["status"] == "QUEUED"
    assert first_body["live_orders_enabled"] is False
    assert scheduled == [first_body["cycle_id"], first_body["cycle_id"]]


def test_rejected_acceptance_blocks_completion_and_reopens_blocked_stage(monkeypatch, tmp_path, caplog):
    caplog.set_level("INFO")
    _use_sqlite_db(monkeypatch, tmp_path)
    _patch_fast_stages(monkeypatch)
    verdicts = iter(["REJECTED", "ACCEPTED"])
    def acceptance():
        verdict = next(verdicts)
        return {
            "verdict": verdict,
            "blockers": ["pipeline_has_matured_chain"] if verdict == "REJECTED" else [],
            "counts": {"opportunities": 0, "opportunities_missing_shadow": 0},
            "horizon_bars": 48, "live_orders_enabled": False,
        }
    monkeypatch.setattr(vike_api, "acceptance_report_read_only", lambda since_ms=None: acceptance())
    cycle_id = _create_cycle()

    asyncio.run(vike_api._run_cycle(cycle_id))
    blocked = vike_api._get_cycle(cycle_id)
    assert blocked["status"] == "RETRYABLE"
    assert blocked["current_stage"] == "opportunity_shadow"
    assert blocked["stages"]["opportunity_shadow"]["status"] == "RETRYABLE"
    assert blocked["stages"]["simulation"]["status"] == "PENDING"
    assert blocked["stages"]["labels"]["status"] == "PENDING"
    assert blocked["stages"]["acceptance"]["status"] == "PENDING"
    assert blocked["results"]["acceptance"]["verdict"] == "REJECTED"
    assert "vike_cycle_acceptance_blocked" in caplog.text

    asyncio.run(vike_api._run_cycle(cycle_id))
    accepted = vike_api._get_cycle(cycle_id)
    assert accepted["status"] == "COMPLETED"
    assert accepted["current_stage"] == "complete"
    assert accepted["results"]["acceptance"]["verdict"] == "ACCEPTED"
    with vike_api._cycle_guard() as acquired:
        assert acquired is True


def test_retry_resumes_first_incomplete_stage_without_recollecting(monkeypatch, tmp_path):
    _use_sqlite_db(monkeypatch, tmp_path)
    _patch_fast_stages(monkeypatch)
    cycle_id = _create_cycle()
    collection_calls = {"count": 0}
    scan_calls = {"count": 0}

    async def collect(provider=None):
        assert provider == "bybit"
        collection_calls["count"] += 1
        return {"status": "OK", "source_exchange": "bybit_linear", "errors": 0}

    async def scan(collect=False, provider=None):
        assert collect is False
        assert provider == "bybit"
        scan_calls["count"] += 1
        if scan_calls["count"] == 1:
            raise RuntimeError("transient opportunity scan failure")
        return [{"symbol": symbol, "status": "NO_FRESH_DONCHIAN_EVENT"} for symbol in LIVE_SYMBOLS]

    monkeypatch.setattr(vike_api, "collect_once", collect)
    monkeypatch.setattr(vike_api, "scan_vike_candidates", scan)

    asyncio.run(vike_api._run_cycle(cycle_id))
    failed = vike_api._get_cycle(cycle_id)
    assert failed["status"] == "RETRYABLE"
    assert failed["stages"]["market_collection"]["status"] == "COMPLETED"
    assert failed["stages"]["market_validation"]["status"] == "COMPLETED"
    assert failed["stages"]["opportunity_shadow"]["status"] == "RETRYABLE"

    asyncio.run(vike_api._run_cycle(cycle_id))
    resumed = vike_api._get_cycle(cycle_id)
    assert resumed["status"] == "COMPLETED"
    assert collection_calls["count"] == 1
    assert scan_calls["count"] == 2


def test_failed_market_gate_forces_fresh_collection_on_resume(monkeypatch, tmp_path):
    _use_sqlite_db(monkeypatch, tmp_path)
    _patch_fast_stages(monkeypatch)
    cycle_id = _create_cycle()
    calls = {"collection": 0, "validation": 0}

    async def collect(provider=None):
        assert provider == "bybit"
        calls["collection"] += 1
        return {"status": "OK", "source_exchange": "bybit_linear", "errors": 0}

    def validate(*args):
        calls["validation"] += 1
        return {"passed": calls["validation"] > 1,
                "blockers": [] if calls["validation"] > 1 else [{"symbol": "BTC", "timeframe": "4h"}],
                "source_exchange": "bybit_linear"}

    monkeypatch.setattr(vike_api, "collect_once", collect)
    monkeypatch.setattr(vike_api, "_validate_market_data_coverage", validate)

    asyncio.run(vike_api._run_cycle(cycle_id))
    first = vike_api._get_cycle(cycle_id)
    assert first["status"] == "RETRYABLE"
    assert first["stages"]["market_validation"]["status"] == "RETRYABLE"
    assert first["stages"]["opportunity_shadow"]["status"] == "PENDING"
    assert first["stages"]["simulation"]["status"] == "PENDING"
    assert first["stages"]["labels"]["status"] == "PENDING"

    asyncio.run(vike_api._run_cycle(cycle_id))
    second = vike_api._get_cycle(cycle_id)
    assert second["status"] == "COMPLETED"
    assert calls == {"collection": 2, "validation": 2}


def test_market_coverage_requires_all_symbols_timeframes_and_current_funding(monkeypatch, tmp_path):
    _use_sqlite_db(monkeypatch, tmp_path)
    now = 1_800_000_000_000
    collection_started = now - 10_000
    with database.connect() as db:
        db.execute("""CREATE TABLE vike_market_candles (
            exchange TEXT, symbol TEXT, timeframe TEXT, open_time_ms BIGINT,
            close_time_ms BIGINT, UNIQUE(exchange,symbol,timeframe,open_time_ms))""")
        db.execute("""CREATE TABLE vike_funding_observations (
            exchange TEXT, symbol TEXT, funding_time_ms BIGINT,
            collected_at_ms BIGINT, funding_rate DOUBLE PRECISION, UNIQUE(exchange,symbol,funding_time_ms))""")
        for symbol in vike_market_monitor.SYMBOLS:
            for timeframe in vike_market_monitor.TIMEFRAMES:
                duration = vike_market_monitor.TIMEFRAME_MS[timeframe]
                latest_open = (now // duration - 1) * duration
                candle_count = vike_api.VALIDATION_CANDLE_LIMIT_BY_TIMEFRAME[timeframe]
                for offset in range(candle_count):
                    opened = latest_open - (candle_count - 1 - offset) * duration
                    db.execute(
                        "INSERT INTO vike_market_candles VALUES(?,?,?,?,?)",
                        ("bybit_linear", symbol, timeframe, opened, opened + duration - 1),
                    )
            # Two funding rows can share collected_at_ms because a collector batch
            # persists them with one timestamp. The coverage query must choose the
            # newest funding event, not an older row tied on collection time.
            db.execute(
                "INSERT INTO vike_funding_observations VALUES(?,?,?,?,?)",
                ("bybit_linear", symbol, now - 30 * 3_600_000, collection_started + 1, 0.0002),
            )
            db.execute(
                "INSERT INTO vike_funding_observations VALUES(?,?,?,?,?)",
                ("bybit_linear", symbol, now - 8 * 3_600_000, collection_started + 1, 0.0001),
            )

    passed = vike_api._validate_market_data_coverage(
        "bybit_linear", vike_market_monitor.SYMBOLS, collection_started, now,
    )
    assert passed["passed"] is True
    assert len(passed["coverage"]) == 8
    assert all(
        passed["coverage"][symbol]["funding"]["funding_time_ms"] == now - 8 * 3_600_000
        for symbol in vike_market_monitor.SYMBOLS
    )

    with database.connect() as db:
        db.execute(
            "DELETE FROM vike_funding_observations WHERE exchange=? AND symbol=?",
            ("bybit_linear", vike_market_monitor.SYMBOLS[-1]),
        )
        db.execute(
            "DELETE FROM vike_market_candles WHERE exchange=? AND symbol=? AND timeframe='4h'",
            ("bybit_linear", vike_market_monitor.SYMBOLS[0]),
        )
    failed = vike_api._validate_market_data_coverage(
        "bybit_linear", vike_market_monitor.SYMBOLS, collection_started, now,
    )
    assert failed["passed"] is False
    assert any(x["symbol"] == vike_market_monitor.SYMBOLS[0] and x["timeframe"] == "4h"
               for x in failed["blockers"])
    assert any(x["symbol"] == vike_market_monitor.SYMBOLS[-1] and x["timeframe"] == "funding"
               for x in failed["blockers"])


def test_status_poll_recovers_interrupted_running_cycle(monkeypatch, tmp_path):
    _use_sqlite_db(monkeypatch, tmp_path)
    cycle_id = _create_cycle()
    vike_api._update_cycle(cycle_id, status="RUNNING")
    scheduled = []
    monkeypatch.setattr(vike_api, "_schedule_cycle_task", lambda key: scheduled.append(key))

    state = asyncio.run(vike_api.cycle_status(cycle_id))
    assert state["cycle_id"] == cycle_id
    assert scheduled == [cycle_id]


def test_postgres_session_lock_is_released_after_worker_failure(monkeypatch):
    calls = []

    class FakeDB:
        def execute(self, sql, params=()):
            calls.append(sql)
            value = {"acquired": True} if "pg_try_advisory_lock" in sql else {"released": True}
            class Result:
                def fetchone(self):
                    return value
            return Result()

    from contextlib import contextmanager

    @contextmanager
    def fake_connect_lock():
        yield FakeDB()

    monkeypatch.setattr(vike_api, "_is_postgres", lambda: True)
    monkeypatch.setattr(vike_api, "connect_lock", fake_connect_lock)
    with pytest.raises(RuntimeError):
        with vike_api._cycle_guard() as acquired:
            assert acquired is True
            raise RuntimeError("synthetic stage failure")
    assert any("pg_try_advisory_lock" in sql for sql in calls)
    assert any("pg_advisory_unlock" in sql for sql in calls)


def test_market_collection_timeout_covers_sequential_eight_symbol_pass():
    # 32 provider requests can each use the CCXT 20-second request timeout.
    assert vike_api.MARKET_COLLECTION_TIMEOUT_SECONDS >= 32 * 20


def test_timed_out_collection_reuses_only_a_fully_validated_persisted_snapshot(monkeypatch, tmp_path):
    _use_sqlite_db(monkeypatch, tmp_path)
    _patch_fast_stages(monkeypatch)
    cycle_id = _create_cycle()
    cycle = vike_api._get_cycle(cycle_id)
    cycle["stages"]["market_collection"] = {
        "status": "RETRYABLE", "error_type": "TimeoutError", "started_at_ms": 123456,
    }
    vike_api._update_cycle(
        cycle_id, status="RETRYABLE", current_stage="market_collection",
        stages=cycle["stages"], results=cycle["results"], error_type="TimeoutError",
    )

    async def unexpected_collection(provider=None):
        raise AssertionError("complete persisted snapshot must be reused")

    def validate(source, symbols, collection_started):
        assert source == "bybit_linear"
        assert symbols == vike_market_monitor.SYMBOLS
        assert collection_started == 123456
        return {"passed": True, "blockers": [], "source_exchange": source}

    monkeypatch.setattr(vike_api, "collect_once", unexpected_collection)
    monkeypatch.setattr(vike_api, "_validate_market_data_coverage", validate)

    asyncio.run(vike_api._run_cycle(cycle_id))
    state = vike_api._get_cycle(cycle_id)

    assert state["status"] == "COMPLETED"
    assert state["stages"]["market_collection"]["recovered_from_persisted_snapshot"] is True
    assert state["results"]["market_collection"]["status"] == "RECOVERED"
    assert state["stages"]["market_validation"]["status"] == "COMPLETED"
    assert state["results"]["simulation"]["horizon_bars"] == 48



def test_data_unavailable_scan_persists_safe_symbol_diagnostics(monkeypatch, tmp_path):
    _use_sqlite_db(monkeypatch, tmp_path)
    _patch_fast_stages(monkeypatch)

    async def scan(collect=False, provider=None):
        return [
            {"symbol": symbol, "status": "DATA_UNAVAILABLE", "error_type": "VikeMarketDataError"}
            if symbol == LIVE_SYMBOLS[0]
            else {"symbol": symbol, "status": "NO_FRESH_DONCHIAN_EVENT"}
            for symbol in LIVE_SYMBOLS
        ]

    monkeypatch.setattr(vike_api, "scan_vike_candidates", scan)
    cycle_id = _create_cycle()

    asyncio.run(vike_api._run_cycle(cycle_id))
    failed = vike_api._get_cycle(cycle_id)
    stage = failed["stages"]["opportunity_shadow"]
    assert failed["status"] == "RETRYABLE"
    assert failed["current_stage"] == "opportunity_shadow"
    assert stage["error_code"] == "OPPORTUNITY_SCAN_DATA_UNAVAILABLE"
    assert len(stage["diagnostics"]) == len(LIVE_SYMBOLS)
    assert stage["diagnostics"][0]["status"] == "DATA_UNAVAILABLE"
    assert stage["diagnostics"][0]["error_type"] == "VikeMarketDataError"
    assert "error" not in stage["diagnostics"][0]



def test_retry_recollects_when_completed_market_snapshot_is_stale(monkeypatch, tmp_path):
    _use_sqlite_db(monkeypatch, tmp_path)
    _patch_fast_stages(monkeypatch)
    cycle_id = _create_cycle()
    base_ms = int(time.time() * 1000)
    collection_calls = {"count": 0}
    scan_calls = {"count": 0}

    async def collect(provider=None):
        collection_calls["count"] += 1
        return {
            "status": "OK", "source_exchange": "bybit_linear", "errors": 0,
            "candles_inserted": 8, "funding_inserted": 8,
        }

    def validate(*args):
        latest_close = int(vike_api.time.time() * 1000) - 60_000
        return {
            "passed": True, "blockers": [], "source_exchange": "bybit_linear",
            "coverage": {
                symbol: {"15m": {"latest_close_time_ms": latest_close}}
                for symbol in LIVE_SYMBOLS
            },
        }

    async def scan(collect=False, provider=None):
        scan_calls["count"] += 1
        if scan_calls["count"] == 1:
            raise RuntimeError("transient scan failure")
        return [
            {"symbol": symbol, "status": "NO_FRESH_DONCHIAN_EVENT"}
            for symbol in LIVE_SYMBOLS
        ]

    monkeypatch.setattr(vike_api, "collect_once", collect)
    monkeypatch.setattr(vike_api, "_validate_market_data_coverage", validate)
    monkeypatch.setattr(vike_api, "scan_vike_candidates", scan)

    asyncio.run(vike_api._run_cycle(cycle_id))
    first = vike_api._get_cycle(cycle_id)
    assert first["status"] == "RETRYABLE"
    assert collection_calls["count"] == 1

    monkeypatch.setattr(vike_api.time, "time", lambda: (base_ms + 31 * 60_000) / 1000)
    asyncio.run(vike_api._run_cycle(cycle_id))
    resumed = vike_api._get_cycle(cycle_id)
    assert resumed["status"] == "COMPLETED"
    assert collection_calls["count"] == 2
    assert scan_calls["count"] == 2
    assert resumed["stages"]["market_collection"]["status"] == "COMPLETED"
    assert resumed["stages"]["market_validation"]["status"] == "COMPLETED"
