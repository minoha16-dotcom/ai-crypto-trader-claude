import json
import time
import threading

from backend import database, vike_api, vike_market_monitor


def _setup_monitor_db(monkeypatch, tmp_path):
    monkeypatch.setattr(
        database.settings, "database_url",
        f"sqlite:///{tmp_path / 'vike-monitoring.sqlite'}",
    )
    monkeypatch.setattr(vike_api, "connect", database.connect)
    monkeypatch.setattr(vike_api, "_is_postgres", lambda: False)
    vike_api.ensure_cycle_schema()
    with database.connect() as db:
        db.execute("""CREATE TABLE vike_market_candles (
            exchange TEXT, symbol TEXT, timeframe TEXT,
            open_time_ms BIGINT, close_time_ms BIGINT,
            UNIQUE(exchange,symbol,timeframe,open_time_ms)
        )""")


def _insert_cycle(cycle_id, status, created_at_ms, *, stages=None, results=None, error_type=None):
    with database.connect() as db:
        db.execute(
            """INSERT INTO vike_research_cycles
            (cycle_id,request_key,status,current_stage,source_exchange,market_scope,
             stage_state_json,result_json,error_type,created_at_ms,updated_at_ms,
             started_at_ms,finished_at_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cycle_id, "request-" + cycle_id, status, "complete",
                "bybit_linear", "BYBIT_LINEAR_PERPETUAL",
                json.dumps(stages or {}), json.dumps(results or {}),
                error_type, created_at_ms, created_at_ms, created_at_ms, created_at_ms,
            ),
        )


def _insert_fresh_market(now_ms, *, stale_symbol=None):
    with database.connect() as db:
        for symbol in vike_market_monitor.SYMBOLS:
            close_ms = now_ms - (31 * 60_000 if symbol == stale_symbol else 2 * 60_000)
            db.execute(
                "INSERT INTO vike_market_candles VALUES(?,?,?,?,?)",
                ("bybit_linear", symbol, "15m", close_ms - 899_999, close_ms),
            )


def test_monitoring_alerts_after_two_consecutive_failed_cycles_and_stale_market(
    monkeypatch, tmp_path
):
    _setup_monitor_db(monkeypatch, tmp_path)
    now_ms = int(time.time() * 1000)
    _insert_cycle("failed-newest", "RETRYABLE", now_ms - 1000)
    _insert_cycle("failed-previous", "RETRYABLE", now_ms - 2000)
    _insert_fresh_market(now_ms, stale_symbol=vike_market_monitor.SYMBOLS[-1])

    report = vike_api.monitoring()

    assert report["cycle_monitor"]["failure_streak"] == 2
    assert report["market_data"]["stale"] is True
    assert report["market_data"]["symbols_fresh"] == 7
    assert {item["code"] for item in report["alerts"]} == {
        "TWO_CONSECUTIVE_CYCLE_FAILURES", "MARKET_DATA_STALE",
    }
    assert report["live_orders_enabled"] is False


def test_clean_no_signal_cycle_is_not_a_failure_and_fresh_market_is_healthy(
    monkeypatch, tmp_path
):
    _setup_monitor_db(monkeypatch, tmp_path)
    now_ms = int(time.time() * 1000)
    _insert_cycle(
        "clean-no-signal", "COMPLETED", now_ms,
        stages={"market_collection": {"status": "COMPLETED", "finished_at_ms": now_ms - 1000}},
        results={"cycle_outcome": "NO_SIGNAL", "no_signal_reason": "NO_FRESH_DONCHIAN_20_EVENT"},
    )
    _insert_fresh_market(now_ms)

    report = vike_api.monitoring()

    assert report["cycle_monitor"]["failure_streak"] == 0
    assert report["cycle_monitor"]["latest_outcome"] == "NO_SIGNAL"
    assert report["cycle_monitor"]["last_successful_collection_ms"] == now_ms - 1000
    assert report["market_data"]["stale"] is False
    assert report["market_data"]["symbols_fresh"] == 8
    assert report["alerts"] == []
    assert report["status"] == "HEALTHY"


def test_waiting_for_forward_maturity_is_not_counted_as_cycle_failure(monkeypatch, tmp_path):
    _setup_monitor_db(monkeypatch, tmp_path)
    now_ms = int(time.time() * 1000)
    acceptance_blockers = sorted(vike_api.MATURITY_ACCEPTANCE_BLOCKERS)
    _insert_cycle(
        "waiting-maturity", "RETRYABLE", now_ms,
        error_type="AcceptanceRejected",
        stages={"simulation": {"status": "COMPLETED"}},
        results={
            "simulation": {"pending_maturity": 1},
            "acceptance": {
                "blockers": acceptance_blockers,
                "counts": {
                    "opportunities": 1, "v3_simulations": 0, "v3_matured_labels": 0,
                },
            },
        },
    )
    _insert_fresh_market(now_ms)

    report = vike_api.monitoring()

    assert report["cycle_monitor"]["latest_outcome"] == "WAITING_FOR_MATURITY"
    assert report["cycle_monitor"]["maturity_waiting"] is True
    assert report["cycle_monitor"]["pending_maturity"] == 1
    assert report["cycle_monitor"]["failure_streak"] == 0
    assert all(item["code"] != "TWO_CONSECUTIVE_CYCLE_FAILURES" for item in report["alerts"])


def test_unrelated_acceptance_blocker_remains_a_cycle_failure(monkeypatch, tmp_path):
    _setup_monitor_db(monkeypatch, tmp_path)
    now_ms = int(time.time() * 1000)
    _insert_cycle(
        "not-maturity-only", "RETRYABLE", now_ms,
        error_type="AcceptanceRejected",
        results={
            "simulation": {"pending_maturity": 1},
            "acceptance": {
                "blockers": sorted(vike_api.MATURITY_ACCEPTANCE_BLOCKERS | {"holdout_forward_guard"}),
                "counts": {
                    "opportunities": 1, "v3_simulations": 0, "v3_matured_labels": 0,
                },
            },
        },
    )
    _insert_fresh_market(now_ms)

    report = vike_api.monitoring()

    assert report["cycle_monitor"]["latest_outcome"] == "FAILED"
    assert report["cycle_monitor"]["maturity_waiting"] is False
    assert report["cycle_monitor"]["failure_streak"] == 1


def test_one_retryable_cycle_does_not_trigger_two_failure_alert(monkeypatch, tmp_path):
    _setup_monitor_db(monkeypatch, tmp_path)
    now_ms = int(time.time() * 1000)
    _insert_cycle("failed-one", "RETRYABLE", now_ms)
    _insert_fresh_market(now_ms)

    report = vike_api.monitoring()

    assert report["cycle_monitor"]["failure_streak"] == 1
    assert all(item["code"] != "TWO_CONSECUTIVE_CYCLE_FAILURES" for item in report["alerts"])


def test_repeated_retry_of_same_durable_cycle_triggers_failure_alert(monkeypatch, tmp_path):
    _setup_monitor_db(monkeypatch, tmp_path)
    now_ms = int(time.time() * 1000)
    _insert_fresh_market(now_ms)

    cycle_id = vike_api._create_or_resume_cycle("retry-same-cycle")
    calls = {"scan": 0}

    async def collect(provider=None):
        return {"status": "OK", "source_exchange": "bybit_linear", "errors": 0}

    async def scan(collect=False, provider=None):
        calls["scan"] += 1
        raise RuntimeError("temporary scan failure")

    monkeypatch.setattr(vike_api, "ensure_market_monitor_schema", lambda: None)
    monkeypatch.setattr(vike_api, "ensure_research_schema", lambda: None)
    monkeypatch.setattr(vike_api, "collect_once", collect)
    monkeypatch.setattr(vike_api, "scan_vike_candidates", scan)
    monkeypatch.setattr(vike_api, "_validate_market_data_coverage", lambda *args: {
        "passed": True, "blockers": [], "source_exchange": "bybit_linear",
    })

    import asyncio
    asyncio.run(vike_api._run_cycle(cycle_id))
    asyncio.run(vike_api._run_cycle(cycle_id))

    state = vike_api._get_cycle(cycle_id)
    assert state["status"] == "RETRYABLE"
    assert state["results"]["_monitoring"]["consecutive_failures"] == 2
    report = vike_api.monitoring()
    assert report["cycle_monitor"]["failure_streak"] == 2
    assert any(item["code"] == "TWO_CONSECUTIVE_CYCLE_FAILURES" for item in report["alerts"])

    # The alert remains visible while the durable cycle is retrying; only
    # successful completion clears the consecutive-failure counter.
    vike_api._update_cycle(cycle_id, status="RUNNING")
    retrying_report = vike_api.monitoring()
    assert retrying_report["cycle_monitor"]["failure_streak"] == 2
    assert any(
        item["code"] == "TWO_CONSECUTIVE_CYCLE_FAILURES"
        for item in retrying_report["alerts"]
    )
