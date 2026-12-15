"""PostgreSQL integration tests. Run against a disposable CI database only."""
import os
import time

import pytest

from backend.config import settings
from backend.database import connect, init_db
from backend.paper import close_trade, open_trade


@pytest.fixture
def postgres_db(monkeypatch):
    url = os.getenv("POSTGRES_TEST_URL")
    if not url:
        pytest.skip("POSTGRES_TEST_URL is not configured")
    monkeypatch.setattr(settings, "database_url", url)
    monkeypatch.setenv("DATABASE_SSLMODE", "disable")

    import psycopg

    # Start from a legacy trades schema to verify the production migration path.
    with psycopg.connect(url) as raw:
        raw.execute("DROP TABLE IF EXISTS trades CASCADE")
        raw.execute("""
            CREATE TABLE trades (
                id BIGSERIAL PRIMARY KEY,
                opened_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                closed_at TIMESTAMPTZ,
                exchange TEXT NOT NULL,
                symbol TEXT NOT NULL,
                market_type TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity DOUBLE PRECISION NOT NULL,
                entry DOUBLE PRECISION NOT NULL,
                stop DOUBLE PRECISION NOT NULL,
                target DOUBLE PRECISION,
                exit_price DOUBLE PRECISION,
                pnl DOUBLE PRECISION DEFAULT 0,
                status TEXT DEFAULT 'OPEN',
                signal_id BIGINT,
                notes TEXT DEFAULT ''
            )
        """)
        raw.execute("""
            INSERT INTO trades(
                exchange, symbol, market_type, side, quantity, entry, stop,
                target, pnl, status
            ) VALUES ('binance', 'BTC/USDT:USDT', 'futures', 'LONG', 2, 60000, 59000,
                      62000, 125, 'CLOSED')
        """)

    init_db()
    with connect() as db:
        migrated = db.execute(
            "SELECT contract_size, contract_type FROM trades WHERE symbol=?",
            ("BTC/USDT:USDT",),
        ).fetchone()
        assert migrated["contract_size"] == pytest.approx(1.0)
        assert migrated["contract_type"] == "legacy_base"
        db.execute("TRUNCATE trades, signals, daily_equity_snapshots RESTART IDENTITY")

    yield

    with connect() as db:
        db.execute("TRUNCATE trades, signals, daily_equity_snapshots RESTART IDENTITY")


def test_postgres_schema_migration_and_paper_trade_round_trip(postgres_db):
    # Startup migrations must be safe to run more than once.
    init_db()

    opened = open_trade(
        "binance", "ETH/USDT", "spot", "LONG", 100, 95, target=110
    )
    with connect() as db:
        row = db.execute(
            "SELECT status, contract_type, contract_size FROM trades WHERE id=?",
            (opened["id"],),
        ).fetchone()
    assert row["status"] == "OPEN"
    assert row["contract_type"] == "spot"
    assert row["contract_size"] == pytest.approx(1.0)

    closed = close_trade(opened["id"], 108)
    with connect() as db:
        row = db.execute(
            "SELECT status, exit_price, pnl FROM trades WHERE id=?",
            (opened["id"],),
        ).fetchone()
    assert closed["status"] == "CLOSED"
    assert row["status"] == "CLOSED"
    assert row["exit_price"] == pytest.approx(108)
    assert row["pnl"] == pytest.approx(closed["pnl"])


def test_postgres_futures_contract_metadata_persists(postgres_db):
    opened = open_trade(
        "bybit",
        "BTC/USDT:USDT",
        "futures",
        "SHORT",
        100,
        105,
        target=90,
        instrument={
            "contract_size": 0.001,
            "contract_type": "linear",
            "amount_precision": 3,
            "precision_mode": 2,
            "min_amount": 0.001,
            "max_amount": 100000,
        },
    )
    with connect() as db:
        row = db.execute(
            "SELECT market_type, quantity, contract_size, contract_type, "
            "leverage, initial_margin, maintenance_margin_rate, liquidation_price, "
            "funding_rate, funding_interval_hours, funding_paid, funding_events, "
            "next_funding_at FROM trades WHERE id=?",
            (opened["id"],),
        ).fetchone()
    assert row["market_type"] == "futures"
    assert row["quantity"] == pytest.approx(opened["quantity"])
    assert row["contract_size"] == pytest.approx(0.001)
    assert row["contract_type"] == "linear"
    assert row["leverage"] == pytest.approx(1.0)
    assert row["initial_margin"] > 0
    assert row["maintenance_margin_rate"] == pytest.approx(0.005)
    assert row["liquidation_price"] is not None
    assert row["funding_rate"] == pytest.approx(0.0001)
    assert row["funding_interval_hours"] == pytest.approx(8.0)
    assert row["funding_paid"] == pytest.approx(0.0)
    assert row["funding_events"] == 0
    assert row["next_funding_at"] is not None


def test_postgres_monitor_advisory_lock_has_one_leader(postgres_db):
    import psycopg
    from backend.position_monitor import MONITOR_LOCK_ID, _monitor_leader_lock

    url = os.environ["POSTGRES_TEST_URL"]
    with _monitor_leader_lock() as first:
        assert first is True
        with _monitor_leader_lock() as second:
            assert second is False

    # Exiting the monitor context must make the namespace available again.
    with psycopg.connect(url, autocommit=True) as verifier:
        assert verifier.execute(
            "SELECT pg_try_advisory_lock(%s)", (MONITOR_LOCK_ID,)
        ).fetchone()[0] is True
        assert verifier.execute(
            "SELECT pg_advisory_unlock(%s)", (MONITOR_LOCK_ID,)
        ).fetchone()[0] is True


def test_postgres_session_advisory_lock_releases_on_connection_termination(postgres_db):
    """PostgreSQL must release a session lock even if explicit unlock is skipped."""
    from contextlib import closing
    import psycopg
    from backend.position_monitor import MONITOR_LOCK_ID

    url = os.environ["POSTGRES_TEST_URL"]
    owner = psycopg.connect(url, autocommit=True)
    assert owner.execute(
        "SELECT pg_try_advisory_lock(%s)", (MONITOR_LOCK_ID,)
    ).fetchone()[0] is True
    owner_pid = owner.execute("SELECT pg_backend_pid()").fetchone()[0]

    # Simulate process/socket termination: deliberately do not call unlock.
    owner.close()

    with closing(psycopg.connect(url, autocommit=True)) as verifier:
        assert verifier.execute(
            "SELECT pg_try_advisory_lock(%s)", (MONITOR_LOCK_ID,)
        ).fetchone()[0] is True
        assert verifier.execute(
            "SELECT pg_advisory_unlock(%s)", (MONITOR_LOCK_ID,)
        ).fetchone()[0] is True
        remaining = verifier.execute(
            "SELECT COUNT(*) FROM pg_locks "
            "WHERE locktype='advisory' AND granted AND pid=%s",
            (owner_pid,),
        ).fetchone()[0]
        assert remaining == 0



def test_postgres_vike_event_key_schema_and_shadow_prediction_idempotency(postgres_db):
    from backend.vike_research import ensure_research_schema

    init_db()
    ensure_research_schema()
    event_key = f"BTCUSDT:LONG:15m:{time.time_ns()}"
    values = (
        "postgres-shadow-test", "a" * 64, "BTCUSDT", "LONG", "15m",
        1796543099999, 0.64, "b" * 64, "{}", event_key,
    )
    insert = (
        "INSERT INTO ml_shadow_predictions(model_version,artifact_sha256,symbol,side,timeframe,"
        "signal_time_ms,probability,features_sha256,payload,event_key) "
        "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING RETURNING id"
    )

    with connect() as db:
        first = db.execute(insert, values).fetchone()
        duplicate = db.execute(
            insert,
            ("postgres-shadow-test", "c" * 64, "BTCUSDT", "LONG", "15m",
             1796543099999, 0.81, "d" * 64, "{}", event_key),
        ).fetchone()
        count = db.execute(
            "SELECT COUNT(*) AS count FROM ml_shadow_predictions WHERE event_key=? AND model_version=?",
            (event_key, "postgres-shadow-test"),
        ).fetchone()["count"]
        event_table = db.execute(
            "SELECT to_regclass('public.vike_opportunity_events') AS table_name"
        ).fetchone()["table_name"]

    assert first is not None
    assert duplicate is None
    assert count == 1
    assert event_table == "vike_opportunity_events"


def test_postgres_vike_cycle_lock_serializes_sessions_and_endpoint_returns_202(postgres_db, monkeypatch):
    """A real PostgreSQL session lock must reject overlap and release on exit."""
    import asyncio
    import json
    from contextlib import closing

    import psycopg
    from fastapi import HTTPException

    from backend import vike_api

    url = os.environ["POSTGRES_TEST_URL"]
    lock_key = vike_api._VIKE_CYCLE_ADVISORY_LOCK_KEY

    # _cycle_guard owns one dedicated connection for the full guarded scope.
    with vike_api._cycle_guard() as acquired:
        assert acquired is True

        # An independent PostgreSQL backend cannot acquire the same session lock.
        with closing(psycopg.connect(url, autocommit=True)) as contender:
            contender_pid = contender.execute(
                "SELECT pg_backend_pid()"
            ).fetchone()[0]
            owner_pid = contender.execute(
                "SELECT pid FROM pg_locks "
                "WHERE locktype='advisory' AND granted "
                "AND classid=0 AND objid=%s",
                (lock_key,),
            ).fetchone()[0]
            assert contender_pid != owner_pid
            assert contender.execute(
                "SELECT pg_try_advisory_lock(%s)", (lock_key,)
            ).fetchone()[0] is False

        # Queueing returns immediately; the background worker observes the busy lock.
        monkeypatch.setattr(vike_api, "_schedule_cycle_task", lambda cycle_id: None)
        response = asyncio.run(vike_api.cycle("postgres-lock-busy-test"))
        assert response.status_code == 202
        payload = json.loads(response.body)
        assert payload["status"] == "QUEUED"
        assert payload["live_orders_enabled"] is False

    # Leaving _cycle_guard must unlock and close its owner connection.
    with closing(psycopg.connect(url, autocommit=True)) as verifier:
        assert verifier.execute(
            "SELECT pg_try_advisory_lock(%s)", (lock_key,)
        ).fetchone()[0] is True
        assert verifier.execute(
            "SELECT pg_advisory_unlock(%s)", (lock_key,)
        ).fetchone()[0] is True


def test_postgres_vike_incremental_paper_simulation_and_acceptance(postgres_db, monkeypatch):
    """PostgreSQL persists early exits idempotently while immature 48-bar events remain pending."""
    import json
    from backend import vike_research as research

    monkeypatch.setattr(settings, "taker_fee_rate", 0.0005)
    monkeypatch.setattr(settings, "slippage_bps", 2.0)
    research.ensure_research_schema()

    # This is a disposable CI database. Isolate this integration case from prior tests.
    with connect() as db:
        for table in ("vike_matured_labels", "vike_paper_simulations", "vike_paper_positions",
                      "vike_shadow_observations", "vike_opportunity_events"):
            db.execute(f"DELETE FROM {table}")

    now_ms = int(time.time() * 1000)
    entry_time = (now_ms // research.BAR_MS - 60) * research.BAR_MS - 1
    created_at = now_ms
    event_keys = []
    with connect() as db:
        for symbol, side, signal_time, bar_count, stop_at in (
            ("BTCUSDT", "LONG", entry_time, 10, 10),
            ("ETHUSDT", "LONG", entry_time + research.BAR_MS, 47, None),
        ):
            ccxt_symbol = research._ccxt_symbol(symbol)
            source_open = signal_time - research.BAR_MS + 1
            h1_close = ((signal_time + 1) // 3_600_000) * 3_600_000 - 1
            h4_close = ((signal_time + 1) // 14_400_000) * 14_400_000 - 1
            event_key = f"v2|binance_usdm|BINANCE_USDM_PERPETUAL|{symbol}|{side}|15m|{signal_time}"
            event_keys.append(event_key)
            db.execute(
                "INSERT INTO vike_market_candles(exchange,symbol,timeframe,open_time_ms,close_time_ms,"
                "open,high,low,close,volume,collected_at_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("binance_usdm", ccxt_symbol, "15m", source_open, signal_time,
                 100.0, 101.0, 99.0, 100.0, 10.0, created_at),
            )
            for timeframe, close_time, duration in (
                ("1h", h1_close, 3_600_000), ("4h", h4_close, 14_400_000)
            ):
                open_time = close_time - duration + 1
                db.execute(
                    "INSERT INTO vike_market_candles(exchange,symbol,timeframe,open_time_ms,close_time_ms,"
                    "open,high,low,close,volume,collected_at_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    ("binance_usdm", ccxt_symbol, timeframe, open_time, close_time,
                     100.0, 101.0, 99.0, 100.0, 10.0, created_at),
                )
            db.execute(
                "INSERT INTO vike_opportunity_events(event_key,source_exchange,market_scope,symbol,side,timeframe,"
                "signal_time_ms,feature_available_time_ms,htf_1h_close_time_ms,htf_4h_close_time_ms,"
                "entry_price,atr,stop_price,target_price,feature_json,source_candle_key,status,created_at_ms) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (event_key, "binance_usdm", "BINANCE_USDM_PERPETUAL", symbol, side, "15m",
                 signal_time, signal_time, h1_close, h4_close, 100.0, 1.0, 98.5, 103.0,
                 "{}", f"binance_usdm|{symbol}|15m|{source_open}", "PENDING", created_at),
            )
            db.execute(
                "INSERT INTO vike_shadow_observations(event_key,symbol,side,timeframe,signal_time_ms,"
                "technical_score,features_sha256,model_probability,model_version,artifact_sha256,"
                "observation_status,outcome_status,payload) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (event_key, symbol, side, "15m", signal_time, 75.0, "b" * 64,
                 None, None, None, "OBSERVED", "PENDING", "{}"),
            )
            for index in range(bar_count):
                open_time = signal_time + 1 + index * research.BAR_MS
                close_time = open_time + research.BAR_MS - 1
                low = 98.0 if stop_at == index + 1 else 99.0
                db.execute(
                    "INSERT INTO vike_market_candles(exchange,symbol,timeframe,open_time_ms,close_time_ms,"
                    "open,high,low,close,volume,collected_at_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    ("binance_usdm", ccxt_symbol, "15m", open_time, close_time,
                     100.0, 101.0, low, 100.0, 10.0, created_at),
                )

    first = research.simulate_pending_events(limit=100)
    assert first["completed"] == 1
    assert first["pending_maturity"] == 1
    with connect() as db:
        stopped = db.execute(
            "SELECT exit_reason,bars_held,status,assumptions_json FROM vike_paper_simulations WHERE event_key=?",
            (event_keys[0],),
        ).fetchone()
        pending = db.execute(
            "SELECT COUNT(*) AS n FROM vike_paper_simulations WHERE event_key=?",
            (event_keys[1],),
        ).fetchone()["n"]
    assert stopped["exit_reason"] == "STOP"
    assert stopped["bars_held"] == 10
    assert stopped["status"] == "CLOSED"
    assumptions = json.loads(stopped["assumptions_json"])
    assert assumptions["horizon_bars"] == 48
    assert assumptions["horizon_minutes"] == 720
    assert pending == 0

    # Re-running the engine cannot duplicate or rewrite the already closed event.
    second = research.simulate_pending_events(limit=100)
    assert second["completed"] == 0
    assert second["pending_maturity"] == 1
    research.mature_labels(limit=100)
    acceptance = research.acceptance_report()
    # This focused integration fixture validates the maturity gate itself.
    # The independent source-lineage/causality checks remain authoritative and
    # are exercised by the broader strategy-validation workflow.
    assert acceptance["counts"]["opportunities_pending_maturity"] == 1
    assert acceptance["counts"]["mature_opportunities_missing_simulation"] == 0
    assert acceptance["checks"]["every_mature_opportunity_has_simulation"]

    with connect() as db:
        for table in ("vike_matured_labels", "vike_paper_simulations", "vike_paper_positions",
                      "vike_shadow_observations", "vike_opportunity_events"):
            db.execute(f"DELETE FROM {table}")
        for symbol in ("BTC/USDT:USDT", "ETH/USDT:USDT"):
            db.execute(
                "DELETE FROM vike_market_candles WHERE exchange='binance_usdm' AND symbol=? "
                "AND open_time_ms>=? AND open_time_ms<?",
                (symbol, entry_time - 3 * research.BAR_MS, entry_time + 50 * research.BAR_MS),
            )



def test_postgres_vike_market_cooldown_survives_worker_restart(postgres_db, monkeypatch):
    from backend import vike_market_monitor as monitor

    monitor.ensure_market_monitor_schema()
    now = [1_800_000_000_000]
    monkeypatch.setattr(monitor, "_now_ms", lambda: now[0])
    monkeypatch.setattr(monitor, "_RATE_LIMIT_COOLDOWNS", {})

    class TooManyRequests(Exception):
        status_code = 429

    class Client:
        last_response_headers = {"Retry-After": "75"}

    cooldown = monitor._activate_rate_limit_cooldown(
        Client(), TooManyRequests("429"), "bybit_linear"
    )
    assert cooldown.retry_after_seconds >= 75

    # Clear process-local state to model a Render worker restart.
    monitor._RATE_LIMIT_COOLDOWNS.clear()
    with pytest.raises(monitor.MarketDataCooldown):
        monitor._ensure_rate_limit_cooldown("bybit_linear")

    with connect() as db:
        row = db.execute(
            "SELECT retry_after_ms,reason,status_code FROM vike_market_data_cooldowns WHERE exchange=?",
            ("bybit_linear",),
        ).fetchone()
    assert row["retry_after_ms"] == now[0] + 75_000
    assert row["status_code"] == 429
    assert "429" in row["reason"]
