from contextlib import contextmanager
import asyncio

import pytest
from fastapi import HTTPException

from backend import vike_api


class Cursor:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class FakeDB:
    def __init__(self, acquired=True):
        self.acquired = acquired
        self.statements = []

    def execute(self, sql, params=()):
        self.statements.append((" ".join(sql.split()), params))
        if "pg_try_advisory_lock" in sql:
            return Cursor({"acquired": self.acquired})
        if "pg_advisory_unlock" in sql:
            return Cursor({"released": True})
        raise AssertionError(f"unexpected SQL: {sql}")


def _fake_connect(db):
    @contextmanager
    def manager():
        yield db
    return manager


def test_postgres_cycle_lock_uses_dedicated_session_lock_and_releases(monkeypatch):
    db = FakeDB(acquired=True)
    monkeypatch.setattr(vike_api, "_is_postgres", lambda: True)
    monkeypatch.setattr(vike_api, "connect_lock", _fake_connect(db))

    with vike_api._cycle_guard() as acquired:
        assert acquired is True

    assert len(db.statements) == 2
    assert "pg_try_advisory_lock" in db.statements[0][0]
    assert "pg_advisory_unlock" in db.statements[1][0]
    assert db.statements[0][1] == (vike_api._VIKE_CYCLE_ADVISORY_LOCK_KEY,)
    assert db.statements[1][1] == (vike_api._VIKE_CYCLE_ADVISORY_LOCK_KEY,)


def test_postgres_cycle_lock_releases_after_cycle_exception(monkeypatch):
    db = FakeDB(acquired=True)
    monkeypatch.setattr(vike_api, "_is_postgres", lambda: True)
    monkeypatch.setattr(vike_api, "connect_lock", _fake_connect(db))

    with pytest.raises(RuntimeError, match="cycle failed"):
        with vike_api._cycle_guard() as acquired:
            assert acquired is True
            raise RuntimeError("cycle failed")

    assert any("pg_advisory_unlock" in sql for sql, _ in db.statements)


def test_postgres_cycle_lock_fails_closed_when_another_session_holds_it(monkeypatch):
    db = FakeDB(acquired=False)
    monkeypatch.setattr(vike_api, "_is_postgres", lambda: True)
    monkeypatch.setattr(vike_api, "connect_lock", _fake_connect(db))

    with vike_api._cycle_guard() as acquired:
        assert acquired is False

    assert len(db.statements) == 1
    assert "pg_advisory_unlock" not in db.statements[0][0]


def test_sqlite_cycle_guard_rejects_overlap_and_recovers(monkeypatch):
    monkeypatch.setattr(vike_api, "_is_postgres", lambda: False)

    with vike_api._cycle_guard() as first:
        assert first is True
        with vike_api._cycle_guard() as second:
            assert second is False

    with vike_api._cycle_guard() as recovered:
        assert recovered is True


def test_cycle_endpoint_returns_202_without_waiting_for_busy_worker_lock(monkeypatch):
    monkeypatch.setattr(vike_api, "_is_postgres", lambda: False)
    monkeypatch.setattr(vike_api, "ensure_market_monitor_schema", lambda: None)
    monkeypatch.setattr(vike_api, "ensure_research_schema", lambda: None)
    monkeypatch.setattr(vike_api, "ensure_cycle_schema", lambda: None)
    state = {
        "cycle_id": "durable-cycle", "status": "QUEUED",
        "current_stage": "market_collection", "source_exchange": "bybit_linear",
        "market_scope": "BYBIT_LINEAR_PERPETUAL", "stages": {}, "results": {},
        "error_type": None, "created_at_ms": 1, "updated_at_ms": 1,
        "started_at_ms": None, "finished_at_ms": None,
    }
    monkeypatch.setattr(vike_api, "_create_or_resume_cycle", lambda key: "durable-cycle")
    monkeypatch.setattr(vike_api, "_get_cycle", lambda key: state)
    monkeypatch.setattr(vike_api, "_schedule_cycle_task", lambda key: None)

    with vike_api._cycle_guard() as held:
        assert held is True
        response = asyncio.run(vike_api.cycle("request-key"))

    assert response.status_code == 202


class RawPostgresConnection:
    def __init__(self):
        self.closed = False
        self.committed = False
        self.rolled_back = False
        self.autocommit = None

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def _install_fake_psycopg(monkeypatch, raw_connection):
    import sys
    from types import ModuleType

    psycopg_module = ModuleType("psycopg")
    psycopg_module.__path__ = []
    psycopg_module.connect = lambda *args, **kwargs: raw_connection

    rows_module = ModuleType("psycopg.rows")
    rows_module.dict_row = object()
    monkeypatch.setitem(sys.modules, "psycopg", psycopg_module)
    monkeypatch.setitem(sys.modules, "psycopg.rows", rows_module)


def test_database_connect_closes_postgres_session_after_success(monkeypatch):
    from backend import database

    raw = RawPostgresConnection()
    _install_fake_psycopg(monkeypatch, raw)
    monkeypatch.setattr(database.settings, "database_url", "postgresql://test/db")

    with database.connect(autocommit=True) as db:
        assert db._connection is raw

    assert raw.committed is True
    assert raw.closed is True


def test_database_connect_rolls_back_and_closes_postgres_session_on_error(monkeypatch):
    from backend import database

    raw = RawPostgresConnection()
    _install_fake_psycopg(monkeypatch, raw)
    monkeypatch.setattr(database.settings, "database_url", "postgresql://test/db")

    with pytest.raises(RuntimeError, match="simulated cycle failure"):
        with database.connect(autocommit=True):
            raise RuntimeError("simulated cycle failure")

    assert raw.rolled_back is True
    assert raw.closed is True



def test_advisory_lock_namespaces_are_unique():
    from backend.position_monitor import MONITOR_LOCK_ID

    assert len({
        721904221,  # paper-trade transaction lock
        vike_api._VIKE_CYCLE_ADVISORY_LOCK_KEY,
        MONITOR_LOCK_ID,
    }) == 3
