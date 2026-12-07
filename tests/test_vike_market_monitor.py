import asyncio

import pytest

from backend import vike_market_monitor as monitor


class FakeExchange:
    def __init__(self, now_ms):
        self.now_ms = now_ms
        self.markets = {symbol: {} for symbol in monitor.SYMBOLS[:1]}
        self.closed = False

    async def load_markets(self):
        return self.markets

    async def fetch_ohlcv(self, symbol, timeframe, limit):
        duration = monitor.TIMEFRAME_MS[timeframe]
        closed_open = (self.now_ms // duration - 1) * duration
        forming_open = closed_open + duration
        return [
            [closed_open, 100, 110, 90, 105, 12],
            [forming_open, 105, 115, 95, 110, 15],
        ]

    async def fetch_funding_rate(self, symbol):
        return {
            "fundingTimestamp": self.now_ms + 3_600_000,
            "fundingRate": 0.0001,
            "markPrice": 100.0,
        }

    async def close(self):
        self.closed = True


def test_only_fully_closed_candles_are_persisted(monkeypatch):
    now = 1_800_000_000_000
    persisted = []
    monkeypatch.setattr(monitor, "_now_ms", lambda: now)
    monkeypatch.setattr(
        monitor, "_persist_candle",
        lambda symbol, timeframe, candle, collected: persisted.append((timeframe, candle[0])) or 1,
    )
    monkeypatch.setattr(monitor, "_persist_funding", lambda *args: 1)
    monkeypatch.setattr(monitor, "connect", lambda: _FakeConnection())
    fake = FakeExchange(now)

    report = asyncio.run(monitor.collect_once(
        exchange=fake, symbols=monitor.SYMBOLS[:1], timeframes=("15m", "1h", "4h")
    ))

    assert report["candles_inserted"] == 3
    assert len(persisted) == 3
    for timeframe, open_time in persisted:
        assert open_time + monitor.TIMEFRAME_MS[timeframe] <= now
    assert fake.closed is False  # Injected clients remain caller-owned.


class _FakeCursor:
    rowcount = 1


class _FakeDB:
    def execute(self, *args):
        return _FakeCursor()


class _FakeConnection:
    def __enter__(self):
        return _FakeDB()

    def __exit__(self, *args):
        return False


def test_persist_candle_uses_idempotent_event_key(monkeypatch):
    calls = []

    class DB(_FakeDB):
        def execute(self, sql, params=()):
            calls.append((sql, params))
            return _FakeCursor()

    class Connection:
        def __enter__(self):
            return DB()
        def __exit__(self, *args):
            return False

    monkeypatch.setattr(monitor, "connect", Connection)
    row = [1_800_000_000_000, 1, 2, 0.5, 1.5, 10]
    assert monitor._persist_candle("BTC/USDT:USDT", "15m", row, 1) == 1
    assert "ON CONFLICT(exchange,symbol,timeframe,open_time_ms) DO NOTHING" in calls[0][0]
    assert calls[0][1][0:4] == ("binance_usdm", "BTC/USDT:USDT", "15m", row[0])


def test_loop_requires_safe_minimum_interval():
    import pytest
    with pytest.raises(ValueError):
        asyncio.run(monitor.run_loop(interval_seconds=1))



def test_collector_normalizes_order_and_identical_duplicate_rows():
    interval = monitor.TIMEFRAME_MS["15m"]
    first = [0, 100, 110, 90, 105, 12]
    second = [interval, 105, 115, 95, 110, 15]
    result = monitor._normalize_ohlcv_batch([second, first, first], "15m")
    assert [row[0] for row in result] == [0, interval]


def test_collector_rejects_conflicting_duplicate_and_missing_intervals():
    interval = monitor.TIMEFRAME_MS["15m"]
    first = [0, 100, 110, 90, 105, 12]
    conflicting = [0, 100, 111, 90, 106, 12]
    second = [interval, 105, 115, 95, 110, 15]
    with pytest.raises(ValueError, match="Conflicting duplicate"):
        monitor._normalize_ohlcv_batch([first, conflicting], "15m")
    gap = [3 * interval, 105, 115, 95, 110, 15]
    with pytest.raises(ValueError, match="missing candle interval"):
        monitor._normalize_ohlcv_batch([first, gap], "15m")
