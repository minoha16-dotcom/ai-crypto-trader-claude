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


def test_postgres_vike_runtime_lifecycle_v3_acceptance_and_legacy_isolation(postgres_db, monkeypatch):
    """Exercise OPEN marks, CLOSED linkage, V3 costs, and immutable V2 separation on PostgreSQL."""
    import json

    from backend import vike_research as research
    from backend.vike_acceptance_readonly import acceptance_report_read_only

    monkeypatch.setattr(settings, "taker_fee_rate", 0.0005)
    monkeypatch.setattr(settings, "slippage_bps", 2.0)
    research.ensure_research_schema()

    now_ms = int(time.time() * 1000)
    with connect() as db:
        activation = db.execute(
            "SELECT config_value FROM vike_paper_position_config WHERE config_key=?",
            ("lifecycle_enabled_from_ms",),
        ).fetchone()
    activation_ms = int(activation["config_value"])
    created_at_ms = max(now_ms, activation_ms + 1)

    symbol = "VIKEACCEPTUSDT"
    ccxt_symbol = research._ccxt_symbol(symbol)
    source_exchange = "binance_usdm"
    market_scope = "BINANCE_USDM_PERPETUAL"
    side = "LONG"
    signal_time_ms = (now_ms // research.BAR_MS - 60) * research.BAR_MS - 1
    event_key = (
        f"v2|{source_exchange}|{market_scope}|{symbol}|{side}|15m|{signal_time_ms}"
    )
    legacy_signal_ms = signal_time_ms - 20 * research.BAR_MS
    legacy_event_key = (
        f"v2|{source_exchange}|{market_scope}|{symbol}|{side}|15m|{legacy_signal_ms}"
    )
    source_open_ms = signal_time_ms - research.BAR_MS + 1
    h1_close_ms = (signal_time_ms // 3_600_000) * 3_600_000 - 1
    h4_close_ms = (signal_time_ms // 14_400_000) * 14_400_000 - 1

    with connect() as db:
        # A pre-existing V2 chain is deliberately outside this test's acceptance
        # window. Its NULL slippage/reference fields must remain historical facts.
        db.execute(
            """INSERT INTO vike_opportunity_events
            (event_key,source_exchange,market_scope,symbol,side,timeframe,signal_time_ms,
             feature_available_time_ms,htf_1h_close_time_ms,htf_4h_close_time_ms,
             entry_price,atr,stop_price,target_price,feature_json,source_candle_key,
             status,created_at_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                legacy_event_key, source_exchange, market_scope, symbol, side, "15m",
                legacy_signal_ms, legacy_signal_ms, legacy_signal_ms - 1, legacy_signal_ms - 1,
                100.0, 1.0, 98.5, 103.0, "{}", "legacy-v2-source",
                "SIMULATED", created_at_ms - 1_000,
            ),
        )
        legacy_assumptions = json.dumps({
            "simulation_contract_version": 2,
            "horizon_bars": 48,
            "horizon_minutes": 720,
        }, sort_keys=True)
        db.execute(
            """INSERT INTO vike_paper_simulations
            (event_key,source_exchange,market_scope,symbol,side,entry_time_ms,exit_time_ms,
             entry_price,exit_price,entry_reference_price,exit_reference_price,
             stop_price,target_price,exit_reason,gross_r,fees_r,funding_r,net_r,
             bars_held,exit_bar,slippage_r,status,assumptions_json,created_at_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                legacy_event_key, source_exchange, market_scope, symbol, side,
                legacy_signal_ms, legacy_signal_ms + 10 * research.BAR_MS,
                100.0, 99.0, None, None, 98.5, 103.0, "STOP",
                -1.0, 0.1, 0.0, -1.1, 10, None, None, "CLOSED",
                legacy_assumptions, created_at_ms - 900,
            ),
        )
        db.execute(
            """INSERT INTO vike_matured_labels
            (event_key,source_exchange,market_scope,symbol,side,signal_time_ms,feature_json,
             gross_r,fees_r,funding_r,net_r,slippage_r,label,exit_reason,matured_at_ms,training_eligible)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                legacy_event_key, source_exchange, market_scope, symbol, side,
                legacy_signal_ms, "{}", -1.0, 0.1, 0.0, -1.1, 0.0, 0,
                "STOP", created_at_ms - 800, 0,
            ),
        )
        # Capture every persisted column before any V3 processing. Equality
        # after the complete lifecycle proves the legacy V2 rows were untouched.
        legacy_simulation_before = dict(db.execute(
            "SELECT * FROM vike_paper_simulations WHERE event_key=?",
            (legacy_event_key,),
        ).fetchone())
        legacy_label_before = dict(db.execute(
            "SELECT * FROM vike_matured_labels WHERE event_key=?",
            (legacy_event_key,),
        ).fetchone())

        db.execute(
            """INSERT INTO vike_market_candles
            (exchange,symbol,timeframe,open_time_ms,close_time_ms,open,high,low,close,volume,collected_at_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                source_exchange, ccxt_symbol, "15m", source_open_ms, signal_time_ms,
                100.0, 101.0, 99.0, 100.0, 10.0, now_ms,
            ),
        )
        db.execute(
            """INSERT INTO vike_opportunity_events
            (event_key,source_exchange,market_scope,symbol,side,timeframe,signal_time_ms,
             feature_available_time_ms,htf_1h_close_time_ms,htf_4h_close_time_ms,
             entry_price,atr,stop_price,target_price,feature_json,source_candle_key,
             status,created_at_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                event_key, source_exchange, market_scope, symbol, side, "15m",
                signal_time_ms, signal_time_ms, h1_close_ms, h4_close_ms,
                100.0, 1.0, 98.5, 103.0, '{"fixture":"runtime-acceptance"}',
                f"{source_exchange}|{ccxt_symbol}|15m|{source_open_ms}",
                "PENDING", created_at_ms,
            ),
        )
        db.execute(
            """INSERT INTO vike_shadow_observations
            (event_key,symbol,side,timeframe,signal_time_ms,technical_score,features_sha256,
             model_probability,model_version,artifact_sha256,observation_status,outcome_status,payload)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                event_key, symbol, side, "15m", signal_time_ms, 75.0, "a" * 64,
                None, None, None, "OBSERVED", "PENDING", "{}",
            ),
        )

        # First five closed bars create an OPEN lifecycle row and its first mark.
        for index in range(5):
            open_ms = signal_time_ms + 1 + index * research.BAR_MS
            close_ms = open_ms + research.BAR_MS - 1
            close_price = 100.1 + index * 0.1
            db.execute(
                """INSERT INTO vike_market_candles
                (exchange,symbol,timeframe,open_time_ms,close_time_ms,open,high,low,close,volume,collected_at_ms)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    source_exchange, ccxt_symbol, "15m", open_ms, close_ms,
                    100.0, 101.0, 99.0, close_price, 10.0, now_ms,
                ),
            )

    # Opportunities are real, so an empty-scope NO_SIGNAL exception cannot
    # soften the V3 acceptance gate before a V3 simulation exists.
    pre_simulation = acceptance_report_read_only(since_ms=created_at_ms)
    assert pre_simulation["verdict"] == "REJECTED"
    assert "v3_simulations_present" in pre_simulation["blockers"]

    first = research.simulate_pending_events(limit=100)
    assert first["completed"] == 0
    assert first["pending_maturity"] == 1
    first_open = research.list_open_paper_positions(limit=50)
    assert first_open["total"] == 1
    first_position = first_open["items"][0]
    assert first_position["event_key"] == event_key
    assert first_position["status"] == "OPEN"
    assert first_position["bars_observed"] == 5
    assert first_position["mark_price"] == pytest.approx(100.5)
    first_mark_time = first_position["mark_time_ms"]

    # Add four more bars without touching either barrier. The same OPEN row
    # must advance its mark and observed-bar count rather than being skipped.
    with connect() as db:
        for index in range(5, 9):
            open_ms = signal_time_ms + 1 + index * research.BAR_MS
            close_ms = open_ms + research.BAR_MS - 1
            close_price = 100.1 + index * 0.1
            db.execute(
                """INSERT INTO vike_market_candles
                (exchange,symbol,timeframe,open_time_ms,close_time_ms,open,high,low,close,volume,collected_at_ms)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    source_exchange, ccxt_symbol, "15m", open_ms, close_ms,
                    100.0, 101.0, 99.0, close_price, 10.0, now_ms,
                ),
            )

    second = research.simulate_pending_events(limit=100)
    assert second["completed"] == 0
    assert second["pending_maturity"] == 1
    second_open = research.list_open_paper_positions(limit=50)
    assert second_open["total"] == 1
    second_position = second_open["items"][0]
    assert second_position["status"] == "OPEN"
    assert second_position["bars_observed"] == 9
    assert second_position["mark_price"] == pytest.approx(100.9)
    assert second_position["mark_time_ms"] > first_mark_time

    # A non-zero funding observation falls inside the eventual holding period.
    with connect() as db:
        funding_time_ms = signal_time_ms + 5 * research.BAR_MS
        db.execute(
            """INSERT INTO vike_funding_observations
            (exchange,symbol,funding_time_ms,funding_rate,mark_price,collected_at_ms)
            VALUES(?,?,?,?,?,?)""",
            (source_exchange, ccxt_symbol, funding_time_ms, 0.0001, 100.0, now_ms),
        )
        open_ms = signal_time_ms + 1 + 9 * research.BAR_MS
        close_ms = open_ms + research.BAR_MS - 1
        db.execute(
            """INSERT INTO vike_market_candles
            (exchange,symbol,timeframe,open_time_ms,close_time_ms,open,high,low,close,volume,collected_at_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                source_exchange, ccxt_symbol, "15m", open_ms, close_ms,
                100.0, 101.0, 98.0, 98.2, 10.0, now_ms,
            ),
        )

    third = research.simulate_pending_events(limit=100)
    assert third["completed"] == 1
    assert third["pending_maturity"] == 0
    assert research.list_open_paper_positions(limit=50)["total"] == 0

    with connect() as db:
        lifecycle = db.execute(
            """SELECT status,exit_reason,exit_price,mark_price,bars_observed
            FROM vike_paper_positions WHERE event_key=?""",
            (event_key,),
        ).fetchone()
        simulation = db.execute(
            """SELECT * FROM vike_paper_simulations WHERE event_key=?""",
            (event_key,),
        ).fetchone()
        legacy_after = db.execute(
            "SELECT * FROM vike_paper_simulations WHERE event_key=?",
            (legacy_event_key,),
        ).fetchone()
        legacy_label_after = db.execute(
            "SELECT * FROM vike_matured_labels WHERE event_key=?",
            (legacy_event_key,),
        ).fetchone()

    assert lifecycle["status"] == "CLOSED"
    assert lifecycle["exit_reason"] == "STOP"
    assert lifecycle["bars_observed"] == 10
    assert lifecycle["exit_price"] == pytest.approx(98.5)
    assert simulation["status"] == "CLOSED"
    assert simulation["exit_reason"] == "STOP"
    assert simulation["bars_held"] == simulation["exit_bar"] == 10
    assert simulation["entry_reference_price"] == pytest.approx(100.0)
    assert simulation["exit_reference_price"] == pytest.approx(98.5)
    assert simulation["fees_r"] > 0
    assert simulation["slippage_r"] > 0
    assert simulation["funding_r"] > 0
    assert simulation["net_r"] == pytest.approx(
        simulation["gross_r"]
        - simulation["fees_r"]
        - simulation["slippage_r"]
        - simulation["funding_r"]
    )
    assumptions = json.loads(simulation["assumptions_json"])
    assert assumptions["simulation_contract_version"] == 3
    assert assumptions["horizon_bars"] == 48
    assert assumptions["horizon_minutes"] == 720
    assert assumptions["accounting_contract"] == (
        "GROSS_MINUS_FEES_MINUS_SLIPPAGE_MINUS_SIGNED_FUNDING_COST"
    )

    # Full-row equality covers every persisted column, including identifiers,
    # timestamps, payload/assumptions, accounting fields, and eligibility flags.
    assert dict(legacy_after) == legacy_simulation_before
    assert dict(legacy_label_after) == legacy_label_before

    # V2 rows retain their NULL reference/slippage fields and contract identity.
    assert legacy_after["entry_reference_price"] is None
    assert legacy_after["exit_reference_price"] is None
    assert legacy_after["slippage_r"] is None
    assert legacy_after["exit_bar"] is None
    assert json.loads(legacy_after["assumptions_json"])["simulation_contract_version"] == 2
    assert legacy_after["gross_r"] == pytest.approx(-1.0)
    assert legacy_after["fees_r"] == pytest.approx(0.1)
    assert legacy_after["net_r"] == pytest.approx(-1.1)
    assert legacy_label_after["slippage_r"] == pytest.approx(0.0)
    assert legacy_label_after["training_eligible"] == 0

    labels = research.mature_labels(limit=100)
    assert labels["labels_created"] == 1
    assert labels["training_eligible"] == 0
    with connect() as db:
        linked = db.execute(
            """SELECT s.event_key AS simulation_event_key,l.event_key AS label_event_key,
                      l.slippage_r,l.net_r,l.training_eligible
            FROM vike_paper_simulations s
            JOIN vike_matured_labels l USING(event_key)
            WHERE s.event_key=?""",
            (event_key,),
        ).fetchone()
    assert linked["simulation_event_key"] == event_key
    assert linked["label_event_key"] == event_key
    assert linked["slippage_r"] == pytest.approx(simulation["slippage_r"])
    assert linked["net_r"] == pytest.approx(simulation["net_r"])
    assert linked["training_eligible"] == 0

    acceptance = acceptance_report_read_only(since_ms=created_at_ms)
    assert acceptance["verdict"] == "ACCEPTED"
    assert acceptance["mode"] == "READ_ONLY_AUDIT"
    assert acceptance["live_orders_enabled"] is False
    assert acceptance["horizon_bars"] == 48
    assert acceptance["counts"]["opportunities"] == 1
    assert acceptance["counts"]["v3_simulations"] == 1
    assert acceptance["counts"]["v3_matured_labels"] == 1
    assert acceptance["counts"]["legacy_matured_labels"] == 0
    assert acceptance["counts"]["training_eligible_labels"] == 0
    assert all(acceptance["checks"].values())
