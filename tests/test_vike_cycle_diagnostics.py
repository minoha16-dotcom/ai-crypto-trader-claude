import asyncio
import threading

import pytest
from fastapi import HTTPException

from backend import vike_api, vike_market_monitor


def _use_sqlite_cycle_lock(monkeypatch):
    monkeypatch.setattr(vike_api, "_is_postgres", lambda: False)
    monkeypatch.setattr(vike_api, "_SQLITE_CYCLE_LOCK", threading.Lock())


def _assert_cycle_lock_is_released():
    with vike_api._cycle_guard() as acquired:
        assert acquired is True


def test_cycle_guard_releases_sqlite_lock_after_success_and_failure(monkeypatch):
    _use_sqlite_cycle_lock(monkeypatch)

    with vike_api._cycle_guard() as acquired:
        assert acquired is True

    with pytest.raises(RuntimeError):
        with vike_api._cycle_guard() as acquired:
            assert acquired is True
            raise RuntimeError("synthetic failure")

    _assert_cycle_lock_is_released()


def test_cycle_success_emits_ordered_stages_and_releases_lock(monkeypatch, caplog):
    caplog.set_level("INFO")
    _use_sqlite_cycle_lock(monkeypatch)
    monkeypatch.setattr(vike_api, "ensure_market_monitor_schema", lambda: None)
    monkeypatch.setattr(vike_api, "ensure_research_schema", lambda: None)

    async def collect():
        return {"status": "OK", "candles_inserted": 0}

    async def scan(collect=False):
        return [{"event_source": "DONCHIAN_20_CLOSED_15M"}]

    monkeypatch.setattr(vike_api, "collect_once", collect)
    monkeypatch.setattr(vike_api, "scan_vike_candidates", scan)
    monkeypatch.setattr(vike_api, "persist_candidates", lambda rows: {"inserted": 1})

    result = asyncio.run(vike_api.cycle())

    assert result["mode"] == "READ_ONLY_RESEARCH"
    assert result["live_orders_enabled"] is False
    assert result["opportunity_capture"]["inserted"] == 1
    messages = caplog.text
    stages = [
        "lock_acquired",
        "schema_ready",
        "market_collection_started",
        "market_collection_finished",
        "scan_finished",
        "cycle_finished",
    ]
    positions = [messages.index(f"stage={stage}") for stage in stages]
    assert positions == sorted(positions)
    assert "status=ok" in messages
    _assert_cycle_lock_is_released()


def test_market_collection_timeout_cancels_and_closes_binance_client(monkeypatch):
    class HangingClient:
        markets = {}

        def __init__(self):
            self.closed = False

        async def load_markets(self):
            await asyncio.Event().wait()

        async def close(self):
            self.closed = True

    client = HangingClient()
    monkeypatch.setattr(vike_market_monitor.ccxt, "binanceusdm", lambda config: client)

    async def run():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(
                vike_market_monitor.collect_once(symbols=(), timeframes=()),
                timeout=0.02,
            )

    asyncio.run(run())
    assert client.closed is True
    assert not vike_market_monitor._COLLECTION_LOCK.locked()


def test_binance_close_timeout_does_not_leak_collector_lock(monkeypatch, caplog):
    class BrokenClient:
        markets = {}

        async def load_markets(self):
            raise RuntimeError("private request URL must not be logged")

        async def close(self):
            await asyncio.Event().wait()

    client = BrokenClient()
    monkeypatch.setattr(vike_market_monitor.ccxt, "binanceusdm", lambda config: client)
    monkeypatch.setattr(vike_market_monitor, "CLIENT_CLOSE_TIMEOUT_SECONDS", 0.01)

    with pytest.raises(RuntimeError):
        asyncio.run(
            vike_market_monitor.collect_once(symbols=(), timeframes=())
        )

    assert "vike_market_client_close_timeout" in caplog.text
    assert "private request URL" not in caplog.text
    assert not vike_market_monitor._COLLECTION_LOCK.locked()


def test_cycle_collection_deadline_returns_504_and_releases_lock(monkeypatch, caplog):
    caplog.set_level("INFO")
    _use_sqlite_cycle_lock(monkeypatch)
    monkeypatch.setattr(vike_api, "ensure_market_monitor_schema", lambda: None)
    monkeypatch.setattr(vike_api, "ensure_research_schema", lambda: None)
    monkeypatch.setattr(vike_api, "MARKET_COLLECTION_TIMEOUT_SECONDS", 0.01)

    async def hanging_collect():
        await asyncio.Event().wait()

    monkeypatch.setattr(vike_api, "collect_once", hanging_collect)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(vike_api.cycle())

    assert exc.value.status_code == 504
    assert "stage=market_collection_started" in caplog.text
    assert "stage=cycle_finished" in caplog.text
    assert "status=timeout" in caplog.text
    _assert_cycle_lock_is_released()


def test_cycle_scan_deadline_returns_504_and_releases_lock(monkeypatch, caplog):
    caplog.set_level("INFO")
    _use_sqlite_cycle_lock(monkeypatch)
    monkeypatch.setattr(vike_api, "ensure_market_monitor_schema", lambda: None)
    monkeypatch.setattr(vike_api, "ensure_research_schema", lambda: None)
    monkeypatch.setattr(vike_api, "OPPORTUNITY_SCAN_TIMEOUT_SECONDS", 0.01)

    async def collect():
        return {"status": "OK"}

    async def hanging_scan(collect=False):
        await asyncio.Event().wait()

    monkeypatch.setattr(vike_api, "collect_once", collect)
    monkeypatch.setattr(vike_api, "scan_vike_candidates", hanging_scan)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(vike_api.cycle())

    assert exc.value.status_code == 504
    assert "stage=cycle_finished" in caplog.text
    assert "status=timeout" in caplog.text
    _assert_cycle_lock_is_released()


def test_cycle_error_log_excludes_raw_exception_text(monkeypatch, caplog):
    _use_sqlite_cycle_lock(monkeypatch)
    monkeypatch.setattr(vike_api, "ensure_market_monitor_schema", lambda: None)
    monkeypatch.setattr(vike_api, "ensure_research_schema", lambda: None)

    async def broken_collect():
        raise RuntimeError("postgresql://user:secret@example.invalid/db")

    monkeypatch.setattr(vike_api, "collect_once", broken_collect)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(vike_api.cycle())

    assert exc.value.status_code == 503
    assert "error_type=RuntimeError" in caplog.text
    assert "secret" not in caplog.text
    _assert_cycle_lock_is_released()


def test_cycle_guard_releases_postgres_session_lock_on_failure(monkeypatch):
    calls = []

    class FakeDB:
        def execute(self, sql, params=()):
            calls.append(sql)
            if "pg_try_advisory_lock" in sql:
                return self._row({"acquired": True})
            if "pg_advisory_unlock" in sql:
                return self._row({"released": True})
            raise AssertionError("unexpected SQL")

        @staticmethod
        def _row(value):
            class Row:
                def fetchone(self):
                    return value
            return Row()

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


def test_cycle_task_cancellation_releases_postgres_session_lock(monkeypatch, caplog):
    calls = []
    started = asyncio.Event()

    class FakeDB:
        def execute(self, sql, params=()):
            calls.append(sql)
            if "pg_try_advisory_lock" in sql:
                return self._row({"acquired": True})
            if "pg_advisory_unlock" in sql:
                return self._row({"released": True})
            raise AssertionError("unexpected SQL")

        @staticmethod
        def _row(value):
            class Row:
                def fetchone(self):
                    return value
            return Row()

    from contextlib import contextmanager

    @contextmanager
    def fake_connect_lock():
        yield FakeDB()

    async def hanging_collect():
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(vike_api, "_is_postgres", lambda: True)
    monkeypatch.setattr(vike_api, "connect_lock", fake_connect_lock)
    monkeypatch.setattr(vike_api, "ensure_market_monitor_schema", lambda: None)
    monkeypatch.setattr(vike_api, "ensure_research_schema", lambda: None)
    monkeypatch.setattr(vike_api, "collect_once", hanging_collect)

    async def run():
        task = asyncio.create_task(vike_api.cycle())
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    caplog.set_level("INFO")
    asyncio.run(run())
    assert any("pg_try_advisory_lock" in sql for sql in calls)
    assert any("pg_advisory_unlock" in sql for sql in calls)
    assert "vike_cycle_cancelled" in caplog.text
    assert "status=cancelled" in caplog.text
