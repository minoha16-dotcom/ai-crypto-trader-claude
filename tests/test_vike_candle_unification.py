import asyncio

import pytest

from backend import vike_live
from backend import vike_market_monitor as monitor


def _row(open_time, close_time, close=100.0):
    return [open_time, close, close + 1, close - 1, close, 10.0, close_time]


def test_market_backfill_covers_indicator_warmup_and_48_bar_horizon():
    assert monitor.OHLCV_LIMIT >= 55 + 48
    assert monitor.OHLCV_LIMIT == 200


def test_opportunity_scan_rejects_missing_candle_intervals():
    rows = [
        _row(0, monitor.TIMEFRAME_MS["15m"] - 1),
        _row(monitor.TIMEFRAME_MS["15m"], 2 * monitor.TIMEFRAME_MS["15m"] - 1),
        _row(3 * monitor.TIMEFRAME_MS["15m"], 4 * monitor.TIMEFRAME_MS["15m"] - 1),
    ]
    with pytest.raises(vike_live.VikeMarketDataError, match="gap or duplicate"):
        vike_live._assert_contiguous(rows, monitor.TIMEFRAME_MS["15m"], "BTC 15m")


def test_opportunity_scan_rejects_duplicate_candle_intervals():
    interval = monitor.TIMEFRAME_MS["1h"]
    rows = [
        _row(0, interval - 1),
        _row(interval, 2 * interval - 1),
        _row(interval, 2 * interval - 1),
    ]
    with pytest.raises(vike_live.VikeMarketDataError, match="gap or duplicate"):
        vike_live._assert_contiguous(rows, interval, "BTC 1h")


def test_unclosed_candle_is_never_used_by_opportunity_scan():
    interval = monitor.TIMEFRAME_MS["15m"]
    rows = [
        _row(0, interval - 1),
        _row(interval, 2 * interval - 1),
    ]
    closed = vike_live._closed(rows, 2 * interval - 1)
    assert len(closed) == 1
    assert closed[0][0] == 0


def test_higher_timeframe_context_never_reads_a_candle_closed_after_signal():
    interval = monitor.TIMEFRAME_MS["1h"]
    rows = [
        _row(i * interval, (i + 1) * interval - 1, close=100.0 + i)
        for i in range(7)
    ]
    signal_close_ms = rows[4][6]
    _, _, selected_close_ms = vike_live._context_returns(rows, signal_close_ms, interval)
    assert selected_close_ms == signal_close_ms
    assert selected_close_ms <= signal_close_ms
    assert selected_close_ms < rows[5][6]


def test_candle_persistence_is_idempotent_on_repeated_source_rows(monkeypatch):
    inserted = {"count": 1}

    class Cursor:
        def __init__(self, row=None):
            self.row = row
            self.rowcount = inserted["count"]
        def fetchone(self):
            return self.row

    class DB:
        def execute(self, sql, params=()):
            if sql.lstrip().lower().startswith("select close_time_ms"):
                return Cursor({
                    "close_time_ms": candle[0] + monitor.TIMEFRAME_MS["15m"] - 1,
                    "open": float(candle[1]), "high": float(candle[2]), "low": float(candle[3]),
                    "close": float(candle[4]), "volume": float(candle[5]),
                })
            assert "ON CONFLICT(exchange,symbol,timeframe,open_time_ms) DO NOTHING" in sql
            return Cursor()

    class Connection:
        def __enter__(self):
            return DB()

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(monitor, "connect", Connection)
    candle = [1_800_000_000_000, 100, 110, 90, 105, 12]
    assert monitor._persist_candle("BTC/USDT:USDT", "15m", candle, 1) == 1
    inserted["count"] = 0
    assert monitor._persist_candle("BTC/USDT:USDT", "15m", candle, 2) == 0


def test_opportunity_loader_reads_canonical_persisted_candles_in_ascending_order(monkeypatch):
    rows = [
        {"open_time_ms": 1_800_000_000_000 + i * monitor.TIMEFRAME_MS["15m"],
         "open": 100.0 + i, "high": 102.0 + i, "low": 99.0 + i,
         "close": 101.0 + i, "volume": 10.0 + i,
         "close_time_ms": 1_800_000_000_000 + (i + 1) * monitor.TIMEFRAME_MS["15m"] - 1}
        for i in reversed(range(3))
    ]

    class DB:
        def execute(self, sql, params=()):
            assert "FROM vike_market_candles" in sql
            assert params == ("bybit_linear", "BTC/USDT:USDT", "15m", 3)
            return type("Cursor", (), {"fetchall": lambda self: rows})()

    class Connection:
        def __enter__(self):
            return DB()
        def __exit__(self, *args):
            return False

    monkeypatch.setattr(vike_live, "connect", Connection)
    result = vike_live._load_stored_klines("BTCUSDT", "15m", 3)
    assert [row[0] for row in result] == sorted(row[0] for row in result)


def test_opportunity_scan_uses_one_shared_collection_pass(monkeypatch):
    calls = []

    async def fake_collect_once(symbols):
        calls.append(tuple(symbols))
        return {"status": "OK"}

    monkeypatch.setattr(vike_live, "ensure_market_monitor_schema", lambda: None)
    monkeypatch.setattr(vike_live, "collect_once", fake_collect_once)
    monkeypatch.setattr(vike_live, "_scan_one", lambda symbol, source_exchange=None: {"symbol": symbol, "status": "NO_FRESH_DONCHIAN_EVENT"})

    first = asyncio.run(vike_live.scan_vike_candidates(["BTCUSDT"]))
    second = asyncio.run(vike_live.scan_vike_candidates(["BTCUSDT"], collect=False))

    assert calls == [("BTC/USDT:USDT",)]
    assert first == second == [{"symbol": "BTCUSDT", "status": "NO_FRESH_DONCHIAN_EVENT"}]


def test_opportunity_scan_rejects_misaligned_candle_close_timestamp():
    interval = monitor.TIMEFRAME_MS["15m"]
    rows = [
        _row(0, interval - 2),
        _row(interval, 2 * interval - 1),
    ]
    with pytest.raises(vike_live.VikeMarketDataError, match="close timestamp mismatch"):
        vike_live._assert_contiguous(rows, interval, "BTC 15m")


def test_candle_persistence_rejects_changed_values_for_existing_timestamp(monkeypatch):
    candle = [1_800_000_000_000, 100, 110, 90, 105, 12]

    class Cursor:
        rowcount = 0
        def fetchone(self):
            return {
                "close_time_ms": candle[0] + monitor.TIMEFRAME_MS["15m"] - 1,
                "open": 100.0, "high": 111.0, "low": 90.0,
                "close": 105.0, "volume": 12.0,
            }

    class DB:
        def execute(self, sql, params=()):
            return Cursor()

    class Connection:
        def __enter__(self):
            return DB()
        def __exit__(self, *args):
            return False

    monkeypatch.setattr(monitor, "connect", Connection)
    with pytest.raises(ValueError, match="Conflicting duplicate candle"):
        monitor._persist_candle("BTC/USDT:USDT", "15m", candle, 2)


def test_opportunity_scan_does_not_use_stored_candles_after_incomplete_collection(monkeypatch):
    calls = []

    async def fake_collect_once(symbols):
        return {"status": "PARTIAL", "errors": 1, "candles_inserted": 100}

    def forbidden_scan(symbol):
        calls.append(symbol)
        raise AssertionError("stored candles must not be scanned after partial collection")

    monkeypatch.setattr(vike_live, "ensure_market_monitor_schema", lambda: None)
    monkeypatch.setattr(vike_live, "collect_once", fake_collect_once)
    monkeypatch.setattr(vike_live, "_scan_one", forbidden_scan)

    result = asyncio.run(vike_live.scan_vike_candidates(["BTCUSDT", "ETHUSDT"]))
    assert calls == []
    assert [item["status"] for item in result] == ["DATA_UNAVAILABLE", "DATA_UNAVAILABLE"]
    assert all("collection incomplete" in item["error"] for item in result)
