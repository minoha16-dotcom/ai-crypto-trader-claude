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
        @property
        def rowcount(self):
            return inserted["count"]

    class DB:
        def execute(self, sql, params=()):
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
