"""Read-only Binance USD-M market-data collector for Vike research.

This module never submits exchange orders. It stores only fully closed OHLCV
candles and timestamped funding-rate observations. Continuous polling is an
explicit CLI choice; importing the module or starting the web app does not
start a background task.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import time

import ccxt.async_support as ccxt

from .database import connect, _is_postgres

logger = logging.getLogger("ai_crypto_trader.vike_market_monitor")

SYMBOLS = (
    "BTC/USDT:USDT", "ETH/USDT:USDT", "BNB/USDT:USDT", "SOL/USDT:USDT",
    "XRP/USDT:USDT", "DOGE/USDT:USDT", "ADA/USDT:USDT", "LINK/USDT:USDT",
)
TIMEFRAMES = ("15m", "1h", "4h")
TIMEFRAME_MS = {"15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
# Backfill enough history for Donchian/indicator warmup and the 48-bar
# (12-hour) paper horizon. Binance USD-M supports this bounded page size.
OHLCV_LIMIT = 200


def ensure_market_monitor_schema():
    """Create additive research tables; safe on SQLite and PostgreSQL."""
    identity = "BIGSERIAL PRIMARY KEY" if _is_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"
    with connect() as db:
        db.execute(
            f"""CREATE TABLE IF NOT EXISTS vike_market_candles (
                id {identity},
                exchange TEXT NOT NULL,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                open_time_ms BIGINT NOT NULL,
                close_time_ms BIGINT NOT NULL,
                open DOUBLE PRECISION NOT NULL,
                high DOUBLE PRECISION NOT NULL,
                low DOUBLE PRECISION NOT NULL,
                close DOUBLE PRECISION NOT NULL,
                volume DOUBLE PRECISION NOT NULL,
                collected_at_ms BIGINT NOT NULL,
                UNIQUE(exchange, symbol, timeframe, open_time_ms)
            )"""
        )
        db.execute(
            f"""CREATE TABLE IF NOT EXISTS vike_funding_observations (
                id {identity},
                exchange TEXT NOT NULL,
                symbol TEXT NOT NULL,
                funding_time_ms BIGINT NOT NULL,
                funding_rate DOUBLE PRECISION NOT NULL,
                mark_price DOUBLE PRECISION,
                collected_at_ms BIGINT NOT NULL,
                UNIQUE(exchange, symbol, funding_time_ms)
            )"""
        )
        db.execute(
            f"""CREATE TABLE IF NOT EXISTS vike_market_monitor_runs (
                id {identity},
                started_at_ms BIGINT NOT NULL,
                finished_at_ms BIGINT NOT NULL,
                candles_inserted INTEGER NOT NULL,
                funding_inserted INTEGER NOT NULL,
                errors INTEGER NOT NULL,
                status TEXT NOT NULL,
                details TEXT NOT NULL
            )"""
        )


def _now_ms():
    return int(time.time() * 1000)


def _normalize_ohlcv_batch(rows, timeframe):
    """Sort and deduplicate identical rows; reject conflicting, malformed, or gapped pages."""
    if timeframe not in TIMEFRAME_MS:
        raise ValueError(f"Unsupported timeframe: {timeframe}")
    duration = TIMEFRAME_MS[timeframe]
    unique = {}
    for candle in rows:
        if len(candle) < 6 or candle[0] is None:
            raise ValueError("Malformed OHLCV response row")
        open_time = int(candle[0])
        if open_time % duration != 0:
            raise ValueError("OHLCV open timestamp is not aligned to timeframe")
        normalized = [open_time, *[float(value) for value in candle[1:6]]]
        previous = unique.get(open_time)
        if previous is not None and previous != normalized:
            raise ValueError("Conflicting duplicate OHLCV timestamp")
        unique[open_time] = normalized
    ordered = [unique[key] for key in sorted(unique)]
    if not ordered:
        raise ValueError("Empty OHLCV response")
    for previous, current in zip(ordered, ordered[1:]):
        if current[0] - previous[0] != duration:
            raise ValueError("OHLCV response contains a missing candle interval")
    return ordered


def _persist_candle(symbol, timeframe, candle, collected_at_ms):
    """Idempotently persist a candle using its exchange/timeframe/open-time identity."""
    if timeframe not in TIMEFRAME_MS:
        raise ValueError(f"Unsupported timeframe: {timeframe}")
    if len(candle) < 6 or candle[0] is None:
        raise ValueError("Malformed OHLCV candle")
    open_time, open_, high, low, close, volume = candle[:6]
    values = tuple(float(value) for value in (open_, high, low, close, volume))
    if not all(__import__("math").isfinite(value) for value in values):
        raise ValueError("Non-finite OHLCV value")
    if min(values[:4]) <= 0 or values[4] < 0:
        raise ValueError("Invalid OHLCV value")
    if values[1] < max(values[0], values[3]) or values[2] > min(values[0], values[3]) or values[1] < values[2]:
        raise ValueError("Invalid OHLC candle range")
    if int(open_time) % TIMEFRAME_MS[timeframe] != 0:
        raise ValueError("Candle open timestamp is not aligned to timeframe")
    close_time = int(open_time) + TIMEFRAME_MS[timeframe] - 1
    with connect() as db:
        cursor = db.execute(
            """INSERT INTO vike_market_candles
            (exchange,symbol,timeframe,open_time_ms,close_time_ms,open,high,low,close,volume,collected_at_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(exchange,symbol,timeframe,open_time_ms) DO NOTHING""",
            ("binance_usdm", symbol, timeframe, int(open_time), close_time,
             *values, int(collected_at_ms)),
        )
        if cursor.rowcount > 0:
            return cursor.rowcount
        existing = db.execute(
            "SELECT close_time_ms,open,high,low,close,volume FROM vike_market_candles "
            "WHERE exchange=? AND symbol=? AND timeframe=? AND open_time_ms=?",
            ("binance_usdm", symbol, timeframe, int(open_time)),
        ).fetchone()
        expected = (close_time, *values)
        actual = tuple(existing[name] for name in (
            "close_time_ms", "open", "high", "low", "close", "volume"
        )) if existing else None
        if actual != expected:
            raise ValueError("Conflicting duplicate candle differs from the stored OHLCV row")
        return 0


def _persist_funding(symbol, funding, collected_at_ms):
    funding_time = funding.get("fundingTimestamp") or funding.get("timestamp")
    rate = funding.get("fundingRate")
    if funding_time is None or rate is None:
        return 0
    info = funding.get("info") or {}
    mark = funding.get("markPrice")
    if mark is None:
        mark = info.get("markPrice")
    with connect() as db:
        cursor = db.execute(
            """INSERT INTO vike_funding_observations
            (exchange,symbol,funding_time_ms,funding_rate,mark_price,collected_at_ms)
            VALUES(?,?,?,?,?,?) ON CONFLICT(exchange,symbol,funding_time_ms) DO NOTHING""",
            ("binance_usdm", symbol, int(funding_time), float(rate),
             float(mark) if mark is not None else None, int(collected_at_ms)),
        )
        return max(0, cursor.rowcount)


async def collect_once(exchange=None, symbols=SYMBOLS, timeframes=TIMEFRAMES):
    """Collect one bounded public-data pass. Only fully closed candles are stored."""
    own_exchange = exchange is None
    client = exchange or ccxt.binanceusdm({
        "enableRateLimit": True,
        "timeout": 20000,
        "options": {"defaultType": "future"},
    })
    started = _now_ms()
    collected = _now_ms()
    candles_inserted = funding_inserted = errors = 0
    details = []
    try:
        await client.load_markets()
        for symbol in symbols:
            if symbol not in client.markets:
                errors += 1
                details.append({"symbol": symbol, "error": "MARKET_NOT_AVAILABLE"})
                continue
            for timeframe in timeframes:
                if timeframe not in TIMEFRAME_MS:
                    raise ValueError(f"Unsupported timeframe: {timeframe}")
                try:
                    rows = await client.fetch_ohlcv(
                        symbol, timeframe=timeframe, limit=OHLCV_LIMIT
                    )
                    normalized = _normalize_ohlcv_batch(rows, timeframe)
                    now = _now_ms()
                    for candle in normalized:
                        # A bar is closed only when its full interval has elapsed.
                        if candle[0] + TIMEFRAME_MS[timeframe] > now:
                            continue
                        candles_inserted += _persist_candle(
                            symbol, timeframe, candle, collected
                        )
                except Exception as exc:
                    errors += 1
                    details.append({
                        "symbol": symbol, "timeframe": timeframe,
                        "error": type(exc).__name__,
                    })
            try:
                funding = await client.fetch_funding_rate(symbol)
                funding_inserted += _persist_funding(symbol, funding, collected)
            except Exception as exc:
                errors += 1
                details.append({
                    "symbol": symbol, "operation": "funding",
                    "error": type(exc).__name__,
                })
    finally:
        if own_exchange:
            await client.close()

    finished = _now_ms()
    status = "OK" if errors == 0 else ("PARTIAL" if candles_inserted or funding_inserted else "FAILED")
    with connect() as db:
        db.execute(
            """INSERT INTO vike_market_monitor_runs
            (started_at_ms,finished_at_ms,candles_inserted,funding_inserted,errors,status,details)
            VALUES(?,?,?,?,?,?,?)""",
            (started, finished, candles_inserted, funding_inserted, errors,
             status, str(details)),
        )
    return {
        "status": status,
        "candles_inserted": candles_inserted,
        "funding_inserted": funding_inserted,
        "errors": errors,
        "started_at_ms": started,
        "finished_at_ms": finished,
        "details": details,
    }


async def run_loop(interval_seconds=60, max_backoff_seconds=900, stop_after_cycles=None):
    """Opt-in polling loop with bounded exponential backoff after failed cycles."""
    if interval_seconds < 15:
        raise ValueError("interval_seconds must be at least 15")
    if max_backoff_seconds < interval_seconds:
        raise ValueError("max_backoff_seconds must be >= interval_seconds")
    ensure_market_monitor_schema()
    cycles = 0
    backoff = interval_seconds
    while stop_after_cycles is None or cycles < stop_after_cycles:
        report = await collect_once()
        cycles += 1
        logger.info("Vike market monitor cycle: %s", report)
        if report["status"] == "OK":
            backoff = interval_seconds
        else:
            backoff = min(max_backoff_seconds, max(interval_seconds, backoff * 2))
        if stop_after_cycles is None or cycles < stop_after_cycles:
            await asyncio.sleep(backoff)


def main():
    parser = argparse.ArgumentParser(description="Read-only Vike Binance USD-M market monitor")
    parser.add_argument("--once", action="store_true", help="run one collection cycle and exit")
    parser.add_argument("--loop", action="store_true", help="explicitly opt in to continuous polling")
    parser.add_argument("--interval-seconds", type=int, default=60)
    args = parser.parse_args()
    if not args.once and not args.loop:
        parser.error("choose --once or explicitly opt in with --loop")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ensure_market_monitor_schema()
    if args.once:
        report = asyncio.run(collect_once())
        print(report)
    else:
        asyncio.run(run_loop(interval_seconds=args.interval_seconds))


if __name__ == "__main__":
    main()
