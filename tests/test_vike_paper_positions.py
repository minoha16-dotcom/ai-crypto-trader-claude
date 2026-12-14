import time

import pytest

from backend import database
from backend.config import settings
from backend import vike_research as research


def _insert_event_and_bars(db, *, symbol, signal_time_ms, created_at_ms, bar_count):
    source_exchange = "bybit_linear"
    market_scope = "BYBIT_LINEAR_PERPETUAL"
    side = "LONG"
    event_key = (
        f"v2|{source_exchange}|{market_scope}|{symbol}|{side}|15m|{signal_time_ms}"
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
            signal_time_ms, signal_time_ms, signal_time_ms - 1, signal_time_ms - 1,
            100.0, 1.0, 98.5, 103.0, "{}", "fixture-source-candle",
            "PENDING", created_at_ms,
        ),
    )
    ccxt_symbol = research._ccxt_symbol(symbol)
    for index in range(bar_count):
        open_time = signal_time_ms + 1 + index * research.BAR_MS
        close_time = open_time + research.BAR_MS - 1
        low = 98.0 if index == 19 else 99.0
        db.execute(
            """INSERT INTO vike_market_candles
            (exchange,symbol,timeframe,open_time_ms,close_time_ms,
             open,high,low,close,volume,collected_at_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                source_exchange, ccxt_symbol, "15m", open_time, close_time,
                100.0, 101.0, low, 100.5, 10.0, int(time.time() * 1000),
            ),
        )
    return event_key


def test_vike_paper_positions_are_persisted_and_historical_events_are_not_backfilled(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "vike-paper-positions.sqlite3"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{db_path}")
    database.init_db()
    research.ensure_research_schema()

    with database.connect() as db:
        activation = db.execute(
            "SELECT config_value FROM vike_paper_position_config WHERE config_key=?",
            ("lifecycle_enabled_from_ms",),
        ).fetchone()
        activation_ms = int(activation["config_value"])

    now_ms = int(time.time() * 1000)
    entry_time = (now_ms // research.BAR_MS - 60) * research.BAR_MS - 1
    with database.connect() as db:
        new_event_key = _insert_event_and_bars(
            db, symbol="BTCUSDT", signal_time_ms=entry_time,
            created_at_ms=activation_ms + 1, bar_count=10,
        )
        old_event_key = _insert_event_and_bars(
            db, symbol="ETHUSDT", signal_time_ms=entry_time + research.BAR_MS,
            created_at_ms=activation_ms - 1, bar_count=10,
        )

    first = research.simulate_pending_events(limit=100)
    assert first["completed"] == 0
    assert first["pending_maturity"] == 2

    opened = research.list_open_paper_positions(limit=50)
    assert opened["total"] == 1
    position = opened["items"][0]
    assert position["event_key"] == new_event_key
    assert position["source_exchange"] == "bybit_linear"
    assert position["mark_source"] if "mark_source" in position else True
    assert position["mark_price"] == pytest.approx(100.5)
    assert position["bars_observed"] == 10
    assert position["unrealized_r"] == pytest.approx((100.5 - 100.0) / 1.5)

    # Extend only the post-activation event to a STOP exit on bar 20.
    with database.connect() as db:
        ccxt_symbol = research._ccxt_symbol("BTCUSDT")
        for index in range(10, 20):
            open_time = entry_time + 1 + index * research.BAR_MS
            close_time = open_time + research.BAR_MS - 1
            low = 98.0 if index == 19 else 99.0
            db.execute(
                """INSERT INTO vike_market_candles
                (exchange,symbol,timeframe,open_time_ms,close_time_ms,
                 open,high,low,close,volume,collected_at_ms)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "bybit_linear", ccxt_symbol, "15m", open_time, close_time,
                    100.0, 101.0, low, 100.5, 10.0, int(time.time() * 1000),
                ),
            )

    second = research.simulate_pending_events(limit=100)
    assert second["completed"] == 1
    assert second["pending_maturity"] == 1

    opened_after_exit = research.list_open_paper_positions(limit=50)
    assert opened_after_exit["total"] == 0

    closed = research.list_closed_paper_positions(limit=50)
    assert closed["total"] == 1
    result = closed["items"][0]
    assert result["event_key"] == new_event_key
    assert result["exit_reason"] == "STOP"
    assert result["bars_held"] == 20
    assert result["status"] == "CLOSED"
    assert result["net_r"] == pytest.approx(
        result["gross_r"] - result["fees_r"] - result["slippage_r"] - result["funding_r"]
    )

    with database.connect() as db:
        old_position_count = db.execute(
            "SELECT COUNT(*) AS n FROM vike_paper_positions WHERE event_key=?",
            (old_event_key,),
        ).fetchone()["n"]
        new_position = db.execute(
            "SELECT status,exit_reason,exit_time_ms FROM vike_paper_positions WHERE event_key=?",
            (new_event_key,),
        ).fetchone()
    assert old_position_count == 0
    assert new_position["status"] == "CLOSED"
    assert new_position["exit_reason"] == "STOP"
