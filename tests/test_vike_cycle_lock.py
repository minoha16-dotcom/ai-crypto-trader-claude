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
            return Cursor({"pg_advisory_unlock": True})
        raise AssertionError(f"unexpected SQL: {sql}")


def _fake_connect(db):
    @contextmanager
    def manager(autocommit=False):
        db.autocommit = autocommit
        yield db
    return manager


def test_postgres_cycle_lock_uses_dedicated_session_lock_and_releases(monkeypatch):
    db = FakeDB(acquired=True)
    monkeypatch.setattr(vike_api, "_is_postgres", lambda: True)
    monkeypatch.setattr(vike_api, "connect", _fake_connect(db))

    with vike_api._cycle_guard() as acquired:
        assert acquired is True

    assert db.autocommit is True
    assert len(db.statements) == 2
    assert "pg_try_advisory_lock" in db.statements[0][0]
    assert "pg_advisory_unlock" in db.statements[1][0]
    assert db.statements[0][1] == (vike_api._VIKE_CYCLE_ADVISORY_LOCK_KEY,)
    assert db.statements[1][1] == (vike_api._VIKE_CYCLE_ADVISORY_LOCK_KEY,)


def test_postgres_cycle_lock_releases_after_cycle_exception(monkeypatch):
    db = FakeDB(acquired=True)
    monkeypatch.setattr(vike_api, "_is_postgres", lambda: True)
    monkeypatch.setattr(vike_api, "connect", _fake_connect(db))

    with pytest.raises(RuntimeError, match="cycle failed"):
        with vike_api._cycle_guard() as acquired:
            assert acquired is True
            raise RuntimeError("cycle failed")

    assert any("pg_advisory_unlock" in sql for sql, _ in db.statements)


def test_postgres_cycle_lock_fails_closed_when_another_session_holds_it(monkeypatch):
    db = FakeDB(acquired=False)
    monkeypatch.setattr(vike_api, "_is_postgres", lambda: True)
    monkeypatch.setattr(vike_api, "connect", _fake_connect(db))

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


def test_cycle_endpoint_returns_409_when_cycle_lock_is_busy(monkeypatch):
    monkeypatch.setattr(vike_api, "_is_postgres", lambda: False)

    with vike_api._cycle_guard() as held:
        assert held is True
        with pytest.raises(HTTPException) as exc:
            asyncio.run(vike_api.cycle())

    assert exc.value.status_code == 409
