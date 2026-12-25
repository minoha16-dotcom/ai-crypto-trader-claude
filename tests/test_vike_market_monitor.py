import asyncio
import sqlite3
import threading
from contextlib import contextmanager

import pytest

from backend import vike_market_monitor as monitor




def _use_cooldown_database(monkeypatch, tmp_path):
    database_path = tmp_path / "cooldown.sqlite3"

    @contextmanager
    def connect_test_database():
        db = sqlite3.connect(database_path)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    monkeypatch.setattr(monitor, "connect", connect_test_database)


class FakeExchange:
    def __init__(self, now_ms):
        self.now_ms = now_ms
        self.markets = {symbol: {} for symbol in monitor.SYMBOLS[:1]}
        self.has = {"fetchFundingRateHistory": True}
        self.closed = False
        self.funding_since = None
        self.funding_until = None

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

    async def fetch_funding_rate_history(self, symbol, since=None, limit=None, params=None):
        self.funding_since = since
        self.funding_until = (params or {}).get("until")
        return [{
            "timestamp": self.now_ms - 8 * 3_600_000,
            "fundingRate": 0.0001,
            "markPrice": 100.0,
        }]

    async def close(self):
        self.closed = True


def test_only_fully_closed_candles_are_persisted(monkeypatch):
    now = 1_800_000_000_000
    monitor._RATE_LIMIT_COOLDOWNS.clear()
    persisted = []
    sources = []
    persistence_threads = []
    caller_thread = threading.get_ident()
    monkeypatch.setattr(monitor, "_now_ms", lambda: now)
    def record_candle(symbol, timeframe, candle, collected, exchange_id="binance_usdm", db=None):
        sources.append(exchange_id)
        persisted.append((timeframe, candle[0]))
        persistence_threads.append(threading.get_ident())
        return 1
    monkeypatch.setattr(monitor, "_persist_candle", record_candle)
    monkeypatch.setattr(monitor, "_persist_funding", lambda *args, **kwargs: 1)
    monkeypatch.setattr(monitor, "connect", lambda: _FakeConnection())
    monkeypatch.setattr(monitor, "_load_rate_limit_cooldown", lambda exchange_id: None)
    fake = FakeExchange(now)

    report = asyncio.run(monitor.collect_once(
        exchange=fake, symbols=monitor.SYMBOLS[:1], timeframes=("15m", "1h", "4h")
    ))

    assert report["candles_inserted"] == 3
    assert fake.funding_since == now - monitor.FUNDING_MAX_AGE_MS
    assert fake.funding_until == now
    assert len(persisted) == 3
    assert sources == ["bybit_linear"] * 3
    assert persistence_threads and all(thread_id != caller_thread for thread_id in persistence_threads)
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


def test_collect_once_rejects_stale_funding_even_if_adapter_ignores_since(monkeypatch):
    now = 1_800_000_000_000
    monitor._RATE_LIMIT_COOLDOWNS.clear()
    persisted_funding = []

    class StaleFundingExchange(FakeExchange):
        async def fetch_funding_rate_history(self, symbol, since=None, limit=None, params=None):
            self.funding_since = since
            self.funding_until = (params or {}).get("until")
            return [{
                "timestamp": since - 1,
                "fundingRate": 0.0001,
                "markPrice": 100.0,
            }]

    monkeypatch.setattr(monitor, "_now_ms", lambda: now)
    monkeypatch.setattr(monitor, "_persist_candle", lambda *args, **kwargs: 1)
    monkeypatch.setattr(
        monitor, "_persist_funding",
        lambda symbol, funding, *args, **kwargs: persisted_funding.append(funding) or 1,
    )
    monkeypatch.setattr(monitor, "connect", lambda: _FakeConnection())
    monkeypatch.setattr(monitor, "_load_rate_limit_cooldown", lambda exchange_id: None)
    fake = StaleFundingExchange(now)

    report = asyncio.run(monitor.collect_once(
        exchange=fake, symbols=monitor.SYMBOLS[:1], timeframes=("15m",)
    ))

    assert fake.funding_since == now - monitor.FUNDING_MAX_AGE_MS
    assert fake.funding_until == now
    assert report["funding_inserted"] == 0
    assert persisted_funding == []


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


def test_ddos_protection_stops_collection_immediately_and_sets_process_cooldown(monkeypatch, tmp_path):
    class DDoSProtection(Exception):
        pass

    class LimitedExchange(FakeExchange):
        def __init__(self, now_ms):
            super().__init__(now_ms)
            self.ohlcv_calls = 0
            self.funding_calls = 0

        async def fetch_ohlcv(self, symbol, timeframe, limit):
            self.ohlcv_calls += 1
            raise DDoSProtection("Binance DDoSProtection")

        async def fetch_funding_rate(self, symbol):
            self.funding_calls += 1
            return await super().fetch_funding_rate(symbol)

    async def run():
        now = 1_800_000_000_000
        _use_cooldown_database(monkeypatch, tmp_path)
        monkeypatch.setattr(monitor, "_RATE_LIMIT_COOLDOWNS", {})
        fake = LimitedExchange(now)
        with pytest.raises(monitor.BinanceMarketDataCooldown):
            await monitor.collect_once(
                exchange=fake, provider="bybit", symbols=monitor.SYMBOLS[:2],
                timeframes=("15m", "1h", "4h"),
            )
        assert fake.ohlcv_calls == 1
        assert fake.funding_calls == 0
        with pytest.raises(monitor.BinanceMarketDataCooldown):
            await monitor.collect_once(
                exchange=FakeExchange(now), provider="bybit", symbols=monitor.SYMBOLS[:1],
                timeframes=("15m",),
            )

    asyncio.run(run())


def test_http_429_retry_after_is_respected(monkeypatch, tmp_path):
    class TooManyRequests(Exception):
        status_code = 429

    class Client:
        last_response_headers = {"Retry-After": "125"}

    _use_cooldown_database(monkeypatch, tmp_path)
    monkeypatch.setattr(monitor, "_RATE_LIMIT_COOLDOWNS", {})
    cooldown = monitor._activate_rate_limit_cooldown(Client(), TooManyRequests("429"))
    assert cooldown.retry_after_seconds >= 124
    with pytest.raises(monitor.BinanceMarketDataCooldown):
        monitor._ensure_rate_limit_cooldown("binance_usdm")


def test_non_rate_limit_errors_do_not_activate_provider_cooldown():
    class NetworkError(Exception):
        pass

    assert monitor._activate_rate_limit_cooldown(object(), NetworkError("timeout")) is None


def test_binance_ip_ban_timestamp_extends_local_cooldown(monkeypatch, tmp_path):
    class DDoSProtection(Exception):
        pass

    class Client:
        last_response_headers = {}
        last_http_response = '{"code":-1003,"msg":"IP banned until 2000000000000"}'

    _use_cooldown_database(monkeypatch, tmp_path)
    monkeypatch.setattr(monitor, "_RATE_LIMIT_COOLDOWNS", {})
    monkeypatch.setattr(monitor.time, "time", lambda: 1000.0)
    cooldown = monitor._activate_rate_limit_cooldown(Client(), DDoSProtection("banned"), "binance_usdm")
    assert cooldown.retry_after_seconds >= 999


def test_provider_cooldowns_are_isolated(monkeypatch, tmp_path):
    class TooManyRequests(Exception):
        status_code = 429

    class Client:
        last_response_headers = {}

    _use_cooldown_database(monkeypatch, tmp_path)
    monitor._RATE_LIMIT_COOLDOWNS.clear()
    cooldown = monitor._activate_rate_limit_cooldown(Client(), TooManyRequests("429"), "bybit_linear")
    assert cooldown.exchange_id == "bybit_linear"
    monitor._ensure_rate_limit_cooldown("kucoin_futures")
    with pytest.raises(monitor.MarketDataCooldown):
        monitor._ensure_rate_limit_cooldown("bybit_linear")
    monitor._RATE_LIMIT_COOLDOWNS.clear()


def test_provider_identity_keeps_operational_and_historical_namespaces_distinct():
    assert monitor.provider_identity("bybit") == ("bybit_linear", "BYBIT_LINEAR_PERPETUAL")
    assert monitor.provider_identity("kucoin") == ("kucoin_futures", "KUCOIN_FUTURES_PERPETUAL")
    assert monitor.provider_identity("binance") == ("binance_usdm", "BINANCE_USDM_PERPETUAL")
    assert monitor.PROVIDERS["bybit"]["config"]["options"]["defaultType"] == "swap"
    assert monitor.PROVIDERS["bybit"]["config"]["options"]["defaultSubType"] == "linear"
    assert monitor.PROVIDERS["kucoin"]["config"]["options"]["defaultType"] == "swap"

def test_binance_can_be_collected_explicitly_without_changing_default_provider(monkeypatch):
    now = 1_800_000_000_000
    monitor._RATE_LIMIT_COOLDOWNS.clear()
    persisted_candles = []
    persisted_funding = []
    source_ids = []

    monkeypatch.setattr(monitor, "_now_ms", lambda: now)

    def record_candle(symbol, timeframe, candle, collected, exchange_id="binance_usdm", db=None):
        source_ids.append(exchange_id)
        persisted_candles.append((symbol, timeframe, candle[0]))
        return 1

    def record_funding(symbol, funding, collected, exchange_id="binance_usdm", db=None):
        source_ids.append(exchange_id)
        persisted_funding.append((symbol, monitor._funding_timestamp_ms(funding)))
        return 1

    monkeypatch.setattr(monitor, "_persist_candle", record_candle)
    monkeypatch.setattr(monitor, "_persist_funding", record_funding)
    monkeypatch.setattr(monitor, "connect", lambda: _FakeConnection())
    monkeypatch.setattr(monitor, "_load_rate_limit_cooldown", lambda exchange_id: None)

    fake = FakeExchange(now)
    report = asyncio.run(monitor.collect_once(
        exchange=fake, provider="binance", symbols=monitor.SYMBOLS[:1],
        timeframes=("15m",),
    ))

    assert report["status"] == "OK"
    assert report["source_exchange"] == "binance_usdm"
    assert report["candles_inserted"] == 1
    assert report["funding_inserted"] == 1
    assert persisted_candles[0][0] == "BTC/USDT:USDT"
    assert persisted_funding
    assert source_ids == ["binance_usdm", "binance_usdm"]
    # Explicit Binance collection must not switch the application's default lane.
    assert monitor.DEFAULT_PROVIDER == "bybit"
    assert monitor.provider_identity() == ("bybit_linear", "BYBIT_LINEAR_PERPETUAL")



def test_funding_timestamp_seconds_are_normalized_to_milliseconds(monkeypatch):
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
    assert monitor._persist_funding(
        "BTC/USDT:USDT",
        {"timestamp": 1_800_000_000, "fundingRate": "0.0001", "markPrice": "100"},
        1_800_000_001_000,
        exchange_id="bybit_linear",
    ) == 1
    assert calls[0][1] == (
        "bybit_linear", "BTC/USDT:USDT", 1_800_000_000_000,
        0.0001, 100.0, 1_800_000_001_000,
    )


def test_funding_timestamp_milliseconds_are_preserved_and_preferred(monkeypatch):
    calls = []

    class DB(_FakeDB):
        def execute(self, sql, params=()):
            calls.append(params)
            return _FakeCursor()

    class Connection:
        def __enter__(self):
            return DB()
        def __exit__(self, *args):
            return False

    monkeypatch.setattr(monitor, "connect", Connection)
    assert monitor._persist_funding(
        "BTC/USDT:USDT",
        {"fundingTimestamp": 1_800_000_000_000, "timestamp": 1_700_000_000_000,
         "fundingRate": 0.0002},
        1_800_000_001_000,
        exchange_id="kucoin_futures",
    ) == 1
    assert calls[0][2] == 1_800_000_000_000
    assert calls[0][0] == "kucoin_futures"


@pytest.mark.parametrize("funding", [
    {"timestamp": None, "fundingRate": 0.0001},
    {"timestamp": "not-a-time", "fundingRate": 0.0001},
    {"timestamp": 1_800_000_000_000, "fundingRate": float("nan")},
    {"timestamp": 1_800_000_000_000, "fundingRate": "bad"},
])
def test_invalid_funding_observations_are_not_persisted(monkeypatch, funding):
    def forbidden_connect():
        raise AssertionError("invalid funding row must not reach persistence")

    monkeypatch.setattr(monitor, "connect", forbidden_connect)
    assert monitor._persist_funding(
        "BTC/USDT:USDT", funding, 1_800_000_001_000, "bybit_linear"
    ) == 0


def test_bybit_failure_does_not_silently_switch_to_kucoin(monkeypatch):
    selected = []

    class FailingExchange:
        markets = {}
        has = {}

        async def load_markets(self):
            raise RuntimeError("simulated Bybit outage")

        async def close(self):
            return None

    def factory(provider):
        selected.append(provider)
        return FailingExchange()

    monkeypatch.setattr(monitor, "_RATE_LIMIT_COOLDOWNS", {})
    monkeypatch.setattr(monitor, "_new_exchange", factory)
    with pytest.raises(RuntimeError, match="simulated Bybit outage"):
        asyncio.run(monitor.collect_once(
            symbols=monitor.SYMBOLS[:1], timeframes=("15m",), provider="bybit"
        ))
    assert selected == ["bybit"]


def test_persist_funding_refreshes_duplicate_and_rejects_older_observation(monkeypatch):
    import sqlite3

    db = sqlite3.connect(":memory:")
    db.execute(
        """CREATE TABLE vike_funding_observations (
            exchange TEXT NOT NULL,
            symbol TEXT NOT NULL,
            funding_time_ms BIGINT NOT NULL,
            funding_rate DOUBLE PRECISION NOT NULL,
            mark_price DOUBLE PRECISION,
            collected_at_ms BIGINT NOT NULL,
            UNIQUE(exchange, symbol, funding_time_ms)
        )"""
    )
    monkeypatch.setattr(monitor, "connect", lambda: db)

    funding = {
        "fundingTimestamp": 1_800_000_000_000,
        "fundingRate": 0.0002,
        "markPrice": 101.0,
    }
    first_collected = 1_800_000_010_000
    refreshed_collected = 1_800_000_020_000

    assert monitor._persist_funding(
        "BTC/USDT:USDT", funding, first_collected, exchange_id="bybit_linear"
    ) == 1
    assert monitor._persist_funding(
        "BTC/USDT:USDT",
        {**funding, "fundingRate": 0.0003, "markPrice": 102.0},
        refreshed_collected,
        exchange_id="bybit_linear",
    ) == 1

    row = db.execute(
        """SELECT funding_rate, mark_price, collected_at_ms
        FROM vike_funding_observations
        WHERE exchange=? AND symbol=? AND funding_time_ms=?""",
        ("bybit_linear", "BTC/USDT:USDT", 1_800_000_000_000),
    ).fetchone()
    assert row == (0.0003, 102.0, refreshed_collected)

    # An older worker must not overwrite a more recent observation.
    assert monitor._persist_funding(
        "BTC/USDT:USDT",
        {**funding, "fundingRate": 0.0001, "markPrice": 99.0},
        first_collected,
        exchange_id="bybit_linear",
    ) == 0
    row = db.execute(
        """SELECT funding_rate, mark_price, collected_at_ms
        FROM vike_funding_observations
        WHERE exchange=? AND symbol=? AND funding_time_ms=?""",
        ("bybit_linear", "BTC/USDT:USDT", 1_800_000_000_000),
    ).fetchone()
    assert row == (0.0003, 102.0, refreshed_collected)
    db.close()


def test_conflicting_persisted_candle_logs_safe_identity_and_mismatch_fields(monkeypatch, caplog):
    import sqlite3

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(
        """CREATE TABLE vike_market_candles (
            exchange TEXT, symbol TEXT, timeframe TEXT, open_time_ms BIGINT,
            close_time_ms BIGINT, open DOUBLE PRECISION, high DOUBLE PRECISION,
            low DOUBLE PRECISION, close DOUBLE PRECISION, volume DOUBLE PRECISION,
            collected_at_ms BIGINT,
            UNIQUE(exchange, symbol, timeframe, open_time_ms)
        )"""
    )
    open_time = 1_800_000_000_000
    db.execute(
        """INSERT INTO vike_market_candles
        VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        ("bybit_linear", "ADA/USDT:USDT", "15m", open_time,
         open_time + monitor.TIMEFRAME_MS["15m"] - 1,
         100.0, 110.0, 90.0, 105.0, 12.0, 1_800_000_001_000),
    )
    # The production helper owns a transaction and rolls it back on conflict.
    # Commit the fixture row first so the test verifies immutable persisted data.
    db.commit()
    monkeypatch.setattr(monitor, "connect", lambda: db)
    # Reproduce the production failure shape: volume differs while OHLC is identical.
    incoming = [open_time, 100.0, 110.0, 90.0, 105.0, 13.0]

    with pytest.raises(ValueError, match="Conflicting duplicate candle"):
        monitor._persist_candle(
            "ADA/USDT:USDT", "15m", incoming, 1_800_000_002_000,
            exchange_id="bybit_linear",
        )

    assert "vike_market_candle_conflict" in caplog.text
    assert "symbol=ADA/USDT:USDT" in caplog.text
    assert "timeframe=15m" in caplog.text
    assert "mismatch_fields=volume" in caplog.text
    assert "mismatch_values=volume:stored=12.0,incoming=13.0" in caplog.text
    assert "open_time_ms=1800000000000" in caplog.text
    # The immutable stored row must remain untouched after the diagnostic.
    stored = db.execute(
        "SELECT high, close, volume FROM vike_market_candles "
        "WHERE exchange=? AND symbol=? AND timeframe=? AND open_time_ms=?",
        ("bybit_linear", "ADA/USDT:USDT", "15m", open_time),
    ).fetchone()
    assert tuple(stored) == (110.0, 105.0, 12.0)
    db.close()


def test_candle_conflict_audit_is_append_only_and_preserves_original_row(monkeypatch):
    import json
    import sqlite3

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE vike_market_candles (
        exchange TEXT, symbol TEXT, timeframe TEXT, open_time_ms BIGINT,
        close_time_ms BIGINT, open DOUBLE PRECISION, high DOUBLE PRECISION,
        low DOUBLE PRECISION, close DOUBLE PRECISION, volume DOUBLE PRECISION,
        collected_at_ms BIGINT,
        UNIQUE(exchange, symbol, timeframe, open_time_ms)
    )""")
    db.execute("""CREATE TABLE vike_market_candle_conflicts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        exchange TEXT NOT NULL, market_scope TEXT NOT NULL, symbol TEXT NOT NULL,
        timeframe TEXT NOT NULL, open_time_ms BIGINT NOT NULL,
        collected_at_ms BIGINT NOT NULL, source_adapter TEXT NOT NULL,
        ccxt_version TEXT NOT NULL, mismatch_values_json TEXT NOT NULL,
        incoming_ohlcv_json TEXT NOT NULL, raw_response_available INTEGER NOT NULL DEFAULT 0,
        created_at_ms BIGINT NOT NULL,
        UNIQUE(exchange,symbol,timeframe,open_time_ms,collected_at_ms)
    )""")
    open_time = 1_800_000_000_000
    db.execute(
        "INSERT INTO vike_market_candles VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        ("bybit_linear", "BNB/USDT:USDT", "15m", open_time,
         open_time + monitor.TIMEFRAME_MS["15m"] - 1,
         448.71, 450.0, 448.51, 449.65, 393.49, 1_800_000_001_000),
    )
    db.commit()
    monkeypatch.setattr(monitor, "connect", lambda: db)
    monkeypatch.setattr(monitor, "_now_ms", lambda: 1_800_000_003_000)
    incoming = [open_time, 448.71, 450.0, 448.51, 449.65, 394.25]

    with pytest.raises(monitor.CandleConflictError) as caught:
        monitor._persist_candle(
            "BNB/USDT:USDT", "15m", incoming, 1_800_000_002_000,
            exchange_id="bybit_linear",
        )

    # The production collector writes this only after the batch transaction rolls back.
    assert monitor._persist_candle_conflict_audit(caught.value) == 1
    assert monitor._persist_candle_conflict_audit(caught.value) == 0
    audit = db.execute("SELECT * FROM vike_market_candle_conflicts").fetchone()
    assert audit["market_scope"] == "BYBIT_LINEAR_PERPETUAL"
    assert audit["source_adapter"] == "ccxt.fetch_ohlcv"
    assert audit["raw_response_available"] == 0
    mismatches = json.loads(audit["mismatch_values_json"])
    assert mismatches == [{"field": "volume", "incoming": 394.25, "stored": 393.49}]
    assert json.loads(audit["incoming_ohlcv_json"]) == incoming
    stored = db.execute(
        "SELECT open,high,low,close,volume FROM vike_market_candles "
        "WHERE exchange=? AND symbol=? AND timeframe=? AND open_time_ms=?",
        ("bybit_linear", "BNB/USDT:USDT", "15m", open_time),
    ).fetchone()
    assert tuple(stored) == (448.71, 450.0, 448.51, 449.65, 393.49)
    db.close()


def test_batch_isolates_historical_candle_conflict_and_persists_fresh_rows(monkeypatch):
    import json
    import sqlite3

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE vike_market_candles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        exchange TEXT NOT NULL, symbol TEXT NOT NULL, timeframe TEXT NOT NULL,
        open_time_ms BIGINT NOT NULL, close_time_ms BIGINT NOT NULL,
        open DOUBLE PRECISION NOT NULL, high DOUBLE PRECISION NOT NULL,
        low DOUBLE PRECISION NOT NULL, close DOUBLE PRECISION NOT NULL,
        volume DOUBLE PRECISION NOT NULL, collected_at_ms BIGINT NOT NULL,
        UNIQUE(exchange,symbol,timeframe,open_time_ms)
    )""")
    db.execute("""CREATE TABLE vike_market_candle_conflicts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        exchange TEXT NOT NULL, market_scope TEXT NOT NULL, symbol TEXT NOT NULL,
        timeframe TEXT NOT NULL, open_time_ms BIGINT NOT NULL,
        collected_at_ms BIGINT NOT NULL, source_adapter TEXT NOT NULL,
        ccxt_version TEXT NOT NULL, mismatch_values_json TEXT NOT NULL,
        incoming_ohlcv_json TEXT NOT NULL, raw_response_available INTEGER NOT NULL DEFAULT 0,
        created_at_ms BIGINT NOT NULL,
        UNIQUE(exchange,symbol,timeframe,open_time_ms,collected_at_ms)
    )""")
    old_open = 1_800_000_000_000
    duration = monitor.TIMEFRAME_MS["15m"]
    db.execute(
        "INSERT INTO vike_market_candles "
        "(exchange,symbol,timeframe,open_time_ms,close_time_ms,open,high,low,close,volume,collected_at_ms) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        ("bybit_linear","BNB/USDT:USDT","15m",old_open,old_open+duration-1,
         448.71,450.0,448.51,449.65,393.49,1_800_000_001_000),
    )
    db.commit()
    monkeypatch.setattr(monitor, "connect", lambda: db)
    monkeypatch.setattr(monitor, "_now_ms", lambda: 1_800_000_003_000)

    conflicting = [old_open,448.71,450.0,448.51,449.65,394.25]
    fresh = [old_open+duration,449.65,451.0,449.0,450.5,120.0]
    inserted, funding_inserted = monitor._persist_collected_batch(
        [("BNB/USDT:USDT","15m",conflicting),
         ("BNB/USDT:USDT","15m",fresh)],
        [], 1_800_000_004_000, "bybit_linear",
    )

    assert inserted == 1
    assert funding_inserted == 0
    old = db.execute(
        "SELECT volume FROM vike_market_candles WHERE exchange=? AND symbol=? AND timeframe=? AND open_time_ms=?",
        ("bybit_linear","BNB/USDT:USDT","15m",old_open),
    ).fetchone()
    assert old["volume"] == 393.49
    new = db.execute(
        "SELECT volume FROM vike_market_candles WHERE exchange=? AND symbol=? AND timeframe=? AND open_time_ms=?",
        ("bybit_linear","BNB/USDT:USDT","15m",old_open+duration),
    ).fetchone()
    assert new["volume"] == 120.0
    audit = db.execute("SELECT mismatch_values_json FROM vike_market_candle_conflicts").fetchone()
    mismatch = json.loads(audit["mismatch_values_json"])
    assert mismatch == [{"field":"volume","stored":393.49,"incoming":394.25}]
    db.close()



def test_persisted_cooldown_survives_process_restart_and_expires(monkeypatch, tmp_path):
    _use_cooldown_database(monkeypatch, tmp_path)
    now = [1_800_000_000_000]
    monkeypatch.setattr(monitor, "_now_ms", lambda: now[0])
    monkeypatch.setattr(monitor, "_RATE_LIMIT_COOLDOWNS", {})

    class TooManyRequests(Exception):
        status_code = 429

    class Client:
        last_response_headers = {"Retry-After": "90"}

    cooldown = monitor._activate_rate_limit_cooldown(Client(), TooManyRequests("429"), "bybit_linear")
    assert cooldown.retry_after_seconds >= 90
    monitor._RATE_LIMIT_COOLDOWNS.clear()  # simulate worker restart
    with pytest.raises(monitor.MarketDataCooldown) as caught:
        monitor._ensure_rate_limit_cooldown("bybit_linear")
    assert caught.value.retry_after_seconds >= 89

    now[0] += 91_000
    monitor._RATE_LIMIT_COOLDOWNS.clear()
    monitor._ensure_rate_limit_cooldown("bybit_linear")
    with monitor.connect() as db:
        row = db.execute("SELECT retry_after_ms FROM vike_market_data_cooldowns WHERE exchange=?", ("bybit_linear",)).fetchone()
    assert row is None


def test_cooldown_storage_failure_fails_closed(monkeypatch):
    class TooManyRequests(Exception):
        status_code = 429

    class Client:
        last_response_headers = {}

    @contextmanager
    def broken_database():
        raise OSError("database unavailable")
        yield

    monkeypatch.setattr(monitor, "connect", broken_database)
    with pytest.raises(OSError, match="database unavailable"):
        monitor._activate_rate_limit_cooldown(Client(), TooManyRequests("429"), "bybit_linear")



def test_http_date_retry_after_is_respected(monkeypatch, tmp_path):
    _use_cooldown_database(monkeypatch, tmp_path)
    monkeypatch.setattr(monitor.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(monitor, "_RATE_LIMIT_COOLDOWNS", {})

    class TooManyRequests(Exception):
        status_code = 429

    class Client:
        last_response_headers = {"Retry-After": "Thu, 01 Jan 1970 00:20:00 GMT"}

    cooldown = monitor._activate_rate_limit_cooldown(
        Client(), TooManyRequests("429"), "bybit_linear"
    )
    assert cooldown.retry_after_seconds >= 199
