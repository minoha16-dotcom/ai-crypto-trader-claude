import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_strategy_validation as validation
from backend.exchanges import ExchangeRegistry


def test_holdout_filter_excludes_candles_at_or_after_cutoff_and_forming_bars():
    cutoff = validation.HOLDOUT_CUTOFF_MS
    interval = validation.TIMEFRAME_MS_BY_INTERVAL["1h"]
    rows = [
        [cutoff - 2 * interval, 100, 101, 99, 100, 10],
        [cutoff - interval, 100, 101, 99, 100, 10],
        [cutoff, 100, 101, 99, 100, 10],
    ]
    eligible = validation._filter_research_candles(
        rows, interval, cutoff, now_ms=cutoff + interval * 10
    )
    assert [row[0] for row in eligible] == [cutoff - 2 * interval, cutoff - interval]
    assert all(row[0] + interval <= cutoff for row in eligible)


def test_holdout_filter_excludes_still_forming_pre_cutoff_candle():
    cutoff = validation.HOLDOUT_CUTOFF_MS
    interval = validation.TIMEFRAME_MS_BY_INTERVAL["4h"]
    row = [cutoff - interval, 100, 101, 99, 100, 10]
    eligible = validation._filter_research_candles(
        [row], interval, cutoff, now_ms=cutoff - 1
    )
    assert eligible == []


def test_holdout_cutoff_is_fixed_at_project_lock_boundary():
    assert validation.HOLDOUT_CUTOFF_UTC.isoformat() == "2026-05-01T00:00:00+00:00"
    assert validation.HOLDOUT_CUTOFF_MS == 1777593600000


def test_ohlcv_until_ms_fetches_only_history_before_exclusive_boundary(monkeypatch):
    cutoff = validation.HOLDOUT_CUTOFF_MS
    interval = 60 * 60 * 1000

    class FakeClient:
        def parse_timeframe(self, timeframe):
            return 3600

        async def fetch_ohlcv(self, symbol, timeframe, since, limit):
            return [
                [cutoff - 3 * interval, 1, 2, 0, 1, 10],
                [cutoff - 2 * interval, 1, 2, 0, 1, 10],
                [cutoff - interval, 1, 2, 0, 1, 10],
                [cutoff, 1, 2, 0, 1, 10],
                [cutoff + interval, 1, 2, 0, 1, 10],
            ]

    async def run():
        registry = ExchangeRegistry()
        client = FakeClient()

        async def load_markets(exchange_id, market_type):
            return client

        async def resolve_symbol(exchange_id, symbol, market_type):
            return symbol

        monkeypatch.setattr(registry, "_load_markets", load_markets)
        monkeypatch.setattr(registry, "resolve_symbol", resolve_symbol)
        candles, metadata = await registry.ohlcv_with_metadata(
            "okx", "BTC/USDT", "1h", 3, "spot", until_ms=cutoff
        )
        assert [row[0] for row in candles] == [
            cutoff - 3 * interval, cutoff - 2 * interval, cutoff - interval
        ]
        assert all(row[0] < cutoff for row in candles)
        assert metadata["received"] == 3
        await registry.close()

    asyncio.run(run())


def test_ohlcv_rejects_invalid_until_ms():
    async def run():
        registry = ExchangeRegistry()
        try:
            try:
                await registry.ohlcv_with_metadata(
                    "okx", "BTC/USDT", "1h", 3, "spot", until_ms=0
                )
            except ValueError as error:
                assert "until_ms" in str(error)
            else:
                raise AssertionError("invalid until_ms must be rejected")
        finally:
            await registry.close()

    asyncio.run(run())
