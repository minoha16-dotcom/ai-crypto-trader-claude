import sqlite3
from contextlib import contextmanager

from backend import vike_api


def _use_cycle_database(monkeypatch, tmp_path):
    path = tmp_path / "cycles.sqlite3"

    @contextmanager
    def connect_test_database():
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    monkeypatch.setattr(vike_api, "connect", connect_test_database)
    with connect_test_database() as db:
        db.execute(
            """CREATE TABLE vike_research_cycles (
                cycle_id TEXT PRIMARY KEY,
                request_key TEXT NOT NULL,
                status TEXT NOT NULL,
                current_stage TEXT NOT NULL,
                source_exchange TEXT NOT NULL,
                market_scope TEXT NOT NULL,
                stage_state_json TEXT NOT NULL,
                result_json TEXT NOT NULL,
                error_type TEXT,
                created_at_ms BIGINT NOT NULL,
                updated_at_ms BIGINT NOT NULL,
                started_at_ms BIGINT,
                finished_at_ms BIGINT
            )"""
        )
        db.execute(
            """INSERT INTO vike_research_cycles
               (cycle_id,request_key,status,current_stage,source_exchange,market_scope,
                stage_state_json,result_json,created_at_ms,updated_at_ms)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            ("cycle-retry-001", "previous-run", "RETRYABLE", "market_collection",
             "bybit_linear", "BYBIT_LINEAR_PERPETUAL", "{}", "{}", 1, 1),
        )


def test_new_scheduler_invocation_resumes_same_retryable_cycle(monkeypatch, tmp_path):
    _use_cycle_database(monkeypatch, tmp_path)
    monkeypatch.setattr(vike_api, "DEFAULT_PROVIDER", "bybit")
    monkeypatch.setattr(
        vike_api, "provider_identity",
        lambda provider=None: ("bybit_linear", "BYBIT_LINEAR_PERPETUAL"),
    )

    first = vike_api._create_or_resume_cycle("scheduled-run-100")
    second = vike_api._create_or_resume_cycle("scheduled-run-101")
    assert first == "cycle-retry-001"
    assert second == first

    with vike_api.connect() as db:
        rows = db.execute("SELECT cycle_id,status FROM vike_research_cycles").fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] == "RETRYABLE"


def test_same_request_key_is_idempotent_and_completed_cycle_is_not_resumed(monkeypatch, tmp_path):
    _use_cycle_database(monkeypatch, tmp_path)
    monkeypatch.setattr(vike_api, "DEFAULT_PROVIDER", "bybit")
    monkeypatch.setattr(
        vike_api, "provider_identity",
        lambda provider=None: ("bybit_linear", "BYBIT_LINEAR_PERPETUAL"),
    )
    assert vike_api._create_or_resume_cycle("previous-run") == "cycle-retry-001"
    with vike_api.connect() as db:
        db.execute("UPDATE vike_research_cycles SET status='COMPLETED'")
    new_cycle = vike_api._create_or_resume_cycle("scheduled-run-102")
    assert new_cycle != "cycle-retry-001"
    with vike_api.connect() as db:
        count = db.execute("SELECT COUNT(*) AS n FROM vike_research_cycles").fetchone()["n"]
    assert count == 2
