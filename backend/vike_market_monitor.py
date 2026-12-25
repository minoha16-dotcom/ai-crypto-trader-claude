"""Read-only multi-venue perpetual market-data collector for Vike research.

This module never submits exchange orders. It stores only fully closed OHLCV
candles and timestamped funding-rate observations. Continuous polling is an
explicit CLI choice; importing the module or starting the web app does not
start a background task.
"""
from __future__ import annotations

import argparse
from email.utils import parsedate_to_datetime
import asyncio
import logging
import json
import math
import os
import re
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
# (12-hour) paper horizon. Keep the request bounded across all venues.
OHLCV_LIMIT = 200
# Keep the funding query inside the same freshness contract used by the cycle gate.
FUNDING_MAX_AGE_MS = 24 * 60 * 60 * 1000
CLIENT_CLOSE_TIMEOUT_SECONDS = 10

# Serialize collector cycles in this process and pause after exchange rate limits.
_COLLECTION_LOCK = asyncio.Lock()
# Cooldowns are isolated by provider so one venue's 418/429 never blocks another.
_RATE_LIMIT_COOLDOWNS = {}


PROVIDERS = {
    "bybit": {
        "exchange_id": "bybit_linear",
        "market_scope": "BYBIT_LINEAR_PERPETUAL",
        "factory_name": "bybit",
        "config": {
            "enableRateLimit": True, "timeout": 20000,
            "options": {"defaultType": "swap", "defaultSubType": "linear"},
        },
    },
    "kucoin": {
        "exchange_id": "kucoin_futures",
        "market_scope": "KUCOIN_FUTURES_PERPETUAL",
        "factory_name": "kucoinfutures",
        "config": {
            "enableRateLimit": True, "timeout": 20000,
            "options": {"defaultType": "swap"},
        },
    },
    "binance": {
        "exchange_id": "binance_usdm",
        "market_scope": "BINANCE_USDM_PERPETUAL",
        "factory_name": "binanceusdm",
        "config": {
            "enableRateLimit": True, "timeout": 20000,
            "options": {"defaultType": "future"},
        },
    },
}
DEFAULT_PROVIDER = os.getenv("VIKE_MARKET_DATA_EXCHANGE", "bybit").strip().lower()
if DEFAULT_PROVIDER not in ("bybit", "kucoin"):
    raise ValueError("VIKE_MARKET_DATA_EXCHANGE must be bybit or kucoin")


class MarketDataCooldown(RuntimeError):
    """Fail-closed provider-specific cooldown after an exchange rate limit."""

    def __init__(self, exchange_id, retry_after_seconds, reason):
        self.exchange_id = str(exchange_id)
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        self.reason = reason
        super().__init__(
            f"{self.exchange_id} market-data cooldown active for "
            f"{self.retry_after_seconds}s ({reason}); no request was sent"
        )


# Backward-compatible exception name for older callers/tests.
BinanceMarketDataCooldown = MarketDataCooldown


def provider_identity(provider=None):
    """Return the immutable database source ID and market scope for a provider."""
    selected = str(provider or DEFAULT_PROVIDER).strip().lower()
    if selected not in PROVIDERS:
        raise ValueError("provider must be bybit, kucoin, or binance")
    item = PROVIDERS[selected]
    return item["exchange_id"], item["market_scope"]


def _new_exchange(provider):
    item = PROVIDERS[provider]
    # Resolve at call time so tests and controlled adapters can inject a client factory.
    factory = getattr(ccxt, item["factory_name"])
    return factory(dict(item["config"]))


def _rate_limit_status(exc):
    current, visited = exc, set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        name = type(current).__name__.lower()
        if name == "ddosprotection":
            return 418
        if name == "ratelimitexceeded":
            return 429
        for attr in ("status_code", "http_status", "status"):
            try:
                code = int(getattr(current, attr, None))
            except (TypeError, ValueError):
                continue
            if code in (418, 429):
                return code
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    return None


def _ensure_cooldown_storage(db):
    """Create the additive provider cooldown ledger on SQLite or PostgreSQL."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS vike_market_data_cooldowns (
            exchange TEXT PRIMARY KEY,
            retry_after_ms BIGINT NOT NULL,
            reason TEXT NOT NULL,
            status_code INTEGER,
            updated_at_ms BIGINT NOT NULL
        )"""
    )


def _persist_rate_limit_cooldown(exchange_id, retry_after_ms, reason, status_code):
    """Persist the maximum provider deadline; fail closed if storage is unavailable."""
    now_ms = _now_ms()
    with connect() as db:
        _ensure_cooldown_storage(db)
        db.execute(
            """INSERT INTO vike_market_data_cooldowns
               (exchange,retry_after_ms,reason,status_code,updated_at_ms)
               VALUES(?,?,?,?,?)
               ON CONFLICT(exchange) DO UPDATE SET
                 retry_after_ms=CASE
                   WHEN excluded.retry_after_ms > vike_market_data_cooldowns.retry_after_ms
                   THEN excluded.retry_after_ms
                   ELSE vike_market_data_cooldowns.retry_after_ms END,
                 reason=CASE
                   WHEN excluded.retry_after_ms >= vike_market_data_cooldowns.retry_after_ms
                   THEN excluded.reason ELSE vike_market_data_cooldowns.reason END,
                 status_code=CASE
                   WHEN excluded.retry_after_ms >= vike_market_data_cooldowns.retry_after_ms
                   THEN excluded.status_code ELSE vike_market_data_cooldowns.status_code END,
                 updated_at_ms=excluded.updated_at_ms""",
            (exchange_id, int(retry_after_ms), str(reason), status_code, now_ms),
        )
        row = db.execute(
            "SELECT retry_after_ms,reason FROM vike_market_data_cooldowns WHERE exchange=?",
            (exchange_id,),
        ).fetchone()
    if not row:
        raise RuntimeError("Could not verify persisted market-data cooldown")
    return int(row["retry_after_ms"]), str(row["reason"])


def _load_rate_limit_cooldown(exchange_id):
    with connect() as db:
        _ensure_cooldown_storage(db)
        row = db.execute(
            "SELECT retry_after_ms,reason FROM vike_market_data_cooldowns WHERE exchange=?",
            (exchange_id,),
        ).fetchone()
    return row


def _activate_rate_limit_cooldown(client, exc, exchange_id="binance_usdm"):
    status = _rate_limit_status(exc)
    if status is None:
        return None
    delay = 300 if status == 418 else 60
    headers = getattr(client, "last_response_headers", None) or {}
    if hasattr(headers, "items"):
        for key, value in headers.items():
            if str(key).lower() == "retry-after":
                try:
                    delay = max(delay, int(float(value)))
                except (TypeError, ValueError, OverflowError):
                    try:
                        retry_at = parsedate_to_datetime(str(value)).timestamp()
                        delay = max(delay, int(math.ceil(retry_at - time.time())))
                    except (TypeError, ValueError, OverflowError, IndexError):
                        pass
    response_text = " ".join((
        str(exc), str(getattr(client, "last_http_response", "") or "")
    ))
    banned = re.search(
        r"(?:IP\s+)?banned\s+until\s+(\d{10,13})",
        response_text, re.IGNORECASE,
    )
    if banned:
        ban_until = int(banned.group(1))
        if ban_until > 10_000_000_000:
            ban_until //= 1000
        delay = max(delay, int(ban_until - time.time()))
    reason = f"{type(exc).__name__} HTTP {status}"
    now_ms = _now_ms()
    retry_after_ms = now_ms + max(1, delay) * 1000
    retry_after_ms, reason = _persist_rate_limit_cooldown(
        exchange_id, retry_after_ms, reason, status
    )
    remaining = max(1, int((retry_after_ms - _now_ms() + 999) / 1000))
    _RATE_LIMIT_COOLDOWNS[exchange_id] = (
        time.monotonic() + remaining, reason
    )
    return MarketDataCooldown(exchange_id, remaining, reason)


def _ensure_rate_limit_cooldown(exchange_id):
    # The database deadline is authoritative across worker/process restarts.
    row = _load_rate_limit_cooldown(exchange_id)
    if row:
        retry_after_ms = int(row["retry_after_ms"])
        reason = str(row["reason"] or "rate limit")
        remaining_ms = retry_after_ms - _now_ms()
        if remaining_ms > 0:
            remaining = max(1, int((remaining_ms + 999) / 1000))
            _RATE_LIMIT_COOLDOWNS[exchange_id] = (
                time.monotonic() + remaining, reason
            )
            raise MarketDataCooldown(exchange_id, remaining, reason)
        with connect() as db:
            _ensure_cooldown_storage(db)
            db.execute(
                "DELETE FROM vike_market_data_cooldowns WHERE exchange=? AND retry_after_ms<=?",
                (exchange_id, _now_ms()),
            )
    until, reason = _RATE_LIMIT_COOLDOWNS.get(exchange_id, (0.0, ""))
    remaining = until - time.monotonic()
    if remaining > 0:
        raise MarketDataCooldown(exchange_id, int(remaining + 0.999), reason or "rate limit")
    _RATE_LIMIT_COOLDOWNS.pop(exchange_id, None)


def ensure_market_monitor_schema():
    """Create additive research tables; safe on SQLite and PostgreSQL."""
    identity = "BIGSERIAL PRIMARY KEY" if _is_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"
    with connect() as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS vike_market_data_cooldowns (
                exchange TEXT PRIMARY KEY,
                retry_after_ms BIGINT NOT NULL,
                reason TEXT NOT NULL,
                status_code INTEGER,
                updated_at_ms BIGINT NOT NULL
            )"""
        )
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
            f"""CREATE TABLE IF NOT EXISTS vike_market_candle_conflicts (
                id {identity},
                exchange TEXT NOT NULL,
                market_scope TEXT NOT NULL,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                open_time_ms BIGINT NOT NULL,
                collected_at_ms BIGINT NOT NULL,
                source_adapter TEXT NOT NULL,
                ccxt_version TEXT NOT NULL,
                mismatch_values_json TEXT NOT NULL,
                incoming_ohlcv_json TEXT NOT NULL,
                raw_response_available INTEGER NOT NULL DEFAULT 0,
                created_at_ms BIGINT NOT NULL,
                UNIQUE(exchange,symbol,timeframe,open_time_ms,collected_at_ms)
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
                details TEXT NOT NULL,
                source_exchange TEXT NOT NULL DEFAULT 'binance_usdm'
            )"""
        )
        if _is_postgres():
            db.execute(
                "ALTER TABLE vike_market_monitor_runs ADD COLUMN IF NOT EXISTS "
                "source_exchange TEXT NOT NULL DEFAULT 'binance_usdm'"
            )
        else:
            run_columns = {
                row["name"] for row in db.execute(
                    "PRAGMA table_info(vike_market_monitor_runs)"
                ).fetchall()
            }
            if "source_exchange" not in run_columns:
                db.execute(
                    "ALTER TABLE vike_market_monitor_runs ADD COLUMN "
                    "source_exchange TEXT NOT NULL DEFAULT 'binance_usdm'"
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


class CandleConflictError(ValueError):
    """Structured, safe-to-audit immutable historical candle conflict."""

    def __init__(self, *, exchange_id, symbol, timeframe, open_time_ms,
                 collected_at_ms, mismatch_pairs, incoming_candle):
        self.exchange_id = str(exchange_id)
        self.symbol = str(symbol)
        self.timeframe = str(timeframe)
        self.open_time_ms = int(open_time_ms)
        self.collected_at_ms = int(collected_at_ms)
        self.mismatch_pairs = tuple(mismatch_pairs)
        self.incoming_candle = tuple(incoming_candle[:6])
        super().__init__("Conflicting duplicate candle differs from the stored OHLCV row")


def _persist_candle_conflict_audit(exc):
    """Persist conflict evidence on a fresh connection after the candle transaction rolls back."""
    if not isinstance(exc, CandleConflictError):
        return 0
    _, market_scope = provider_identity({
        "bybit_linear": "bybit", "kucoin_futures": "kucoin",
        "binance_usdm": "binance",
    }.get(exc.exchange_id, "bybit"))
    mismatch_payload = [
        {"field": name, "stored": stored, "incoming": incoming}
        for name, stored, incoming in exc.mismatch_pairs
    ]
    with connect() as db:
        cursor = db.execute(
            """INSERT INTO vike_market_candle_conflicts
            (exchange,market_scope,symbol,timeframe,open_time_ms,collected_at_ms,
             source_adapter,ccxt_version,mismatch_values_json,incoming_ohlcv_json,
             raw_response_available,created_at_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(exchange,symbol,timeframe,open_time_ms,collected_at_ms) DO NOTHING""",
            (exc.exchange_id, market_scope, exc.symbol, exc.timeframe,
             exc.open_time_ms, exc.collected_at_ms, "ccxt.fetch_ohlcv",
             str(getattr(ccxt, "__version__", "unknown")),
             json.dumps(mismatch_payload, sort_keys=True, allow_nan=False),
             json.dumps(list(exc.incoming_candle), allow_nan=False),
             0, _now_ms()),
        )
        return max(0, cursor.rowcount)


def _persist_candle(symbol, timeframe, candle, collected_at_ms, exchange_id="binance_usdm", db=None):
    """Idempotently persist a candle; accept a shared transaction for batch writes."""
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
    if db is None:
        with connect() as connection:
            return _persist_candle(
                symbol, timeframe, candle, collected_at_ms, exchange_id, db=connection
            )
    cursor = db.execute(
        """INSERT INTO vike_market_candles
        (exchange,symbol,timeframe,open_time_ms,close_time_ms,open,high,low,close,volume,collected_at_ms)
        VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(exchange,symbol,timeframe,open_time_ms) DO NOTHING""",
        (exchange_id, symbol, timeframe, int(open_time), close_time,
         *values, int(collected_at_ms)),
    )
    if cursor.rowcount > 0:
        return cursor.rowcount
    existing = db.execute(
        "SELECT close_time_ms,open,high,low,close,volume FROM vike_market_candles "
        "WHERE exchange=? AND symbol=? AND timeframe=? AND open_time_ms=?",
        (exchange_id, symbol, timeframe, int(open_time)),
    ).fetchone()
    field_names = ("close_time_ms", "open", "high", "low", "close", "volume")
    expected = (close_time, *values)
    actual = tuple(existing[name] for name in field_names) if existing else None
    if actual != expected:
        mismatch_pairs = [
            (name, stored, incoming)
            for name, stored, incoming in zip(field_names, actual or (), expected)
            if stored != incoming
        ]
        mismatches = [name for name, _, _ in mismatch_pairs]
        mismatch_values = ",".join(
            f"{name}:stored={stored!r},incoming={incoming!r}"
            for name, stored, incoming in mismatch_pairs
        ) or "stored_row_missing"
        # Preserve immutable historical OHLCV and fail closed. Log only the
        # conflicting numeric fields and row identity; never request URLs/headers.
        logger.error(
            "vike_market_candle_conflict exchange=%s symbol=%s timeframe=%s "
            "open_time_ms=%s mismatch_fields=%s mismatch_values=%s",
            exchange_id, symbol, timeframe, int(open_time),
            ",".join(mismatches) if mismatches else "stored_row_missing",
            mismatch_values,
        )
        raise CandleConflictError(
            exchange_id=exchange_id, symbol=symbol, timeframe=timeframe,
            open_time_ms=int(open_time), collected_at_ms=int(collected_at_ms),
            mismatch_pairs=mismatch_pairs, incoming_candle=candle,
        )
    return 0


def _funding_timestamp_ms(funding):
    """Normalize CCXT funding timestamps to epoch milliseconds."""
    raw = funding.get("fundingTimestamp")
    if raw is None:
        raw = funding.get("timestamp")
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if value <= 0:
        return None
    # CCXT normally exposes milliseconds; accept second-based adapters too.
    return value * 1000 if value < 100_000_000_000 else value


def _persist_funding(symbol, funding, collected_at_ms, exchange_id="binance_usdm", db=None):
    funding_time = _funding_timestamp_ms(funding)
    rate = funding.get("fundingRate")
    if funding_time is None or rate is None:
        return 0
    try:
        rate = float(rate)
        if not math.isfinite(rate):
            return 0
        info = funding.get("info") or {}
        mark = funding.get("markPrice")
        if mark is None:
            mark = info.get("markPrice")
        mark = float(mark) if mark is not None else None
        if mark is not None and (not math.isfinite(mark) or mark <= 0):
            mark = None
    except (TypeError, ValueError, OverflowError):
        return 0
    if db is None:
        with connect() as connection:
            return _persist_funding(
                symbol, funding, collected_at_ms, exchange_id, db=connection
            )
    cursor = db.execute(
        """INSERT INTO vike_funding_observations
        (exchange,symbol,funding_time_ms,funding_rate,mark_price,collected_at_ms)
        VALUES(?,?,?,?,?,?) ON CONFLICT(exchange,symbol,funding_time_ms) DO UPDATE SET
            funding_rate=excluded.funding_rate,
            mark_price=excluded.mark_price,
            collected_at_ms=excluded.collected_at_ms
        WHERE excluded.collected_at_ms >= vike_funding_observations.collected_at_ms""",
        (exchange_id, symbol, funding_time, rate, mark, int(collected_at_ms)),
    )
    return max(0, cursor.rowcount)


def _persist_collected_batch(candles, funding_rows, collected_at_ms, exchange_id):
    """Persist a provider pass while isolating immutable historical candle conflicts."""
    candles_inserted = funding_inserted = conflicts = 0
    with connect() as db:
        for index, (symbol, timeframe, candle) in enumerate(candles):
            savepoint = f"vike_candle_{index}"
            db.execute(f"SAVEPOINT {savepoint}")
            try:
                candles_inserted += _persist_candle(
                    symbol, timeframe, candle, collected_at_ms, exchange_id, db=db
                )
            except CandleConflictError as exc:
                # Roll back only this candle. A stale/revised historical bar must
                # never discard fresh candles later in the same provider batch.
                db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                db.execute(f"RELEASE SAVEPOINT {savepoint}")
                _persist_candle_conflict_audit(exc)
                conflicts += 1
                logger.warning(
                    "vike_market_candle_conflict_skipped exchange=%s symbol=%s "
                    "timeframe=%s open_time_ms=%s",
                    exchange_id, symbol, timeframe, int(candle[0]),
                )
            else:
                db.execute(f"RELEASE SAVEPOINT {savepoint}")
        for symbol, funding in funding_rows:
            funding_inserted += _persist_funding(
                symbol, funding, collected_at_ms, exchange_id, db=db
            )
    if conflicts:
        logger.warning(
            "vike_market_batch_conflicts_isolated exchange=%s count=%s",
            exchange_id, conflicts,
        )
    return candles_inserted, funding_inserted


async def collect_once(
    exchange=None, symbols=SYMBOLS, timeframes=TIMEFRAMES, *, provider=None
):
    """Collect one provider-isolated public-data pass; no orders or private APIs."""
    selected_provider = str(provider or DEFAULT_PROVIDER).strip().lower()
    if selected_provider not in ("bybit", "kucoin", "binance"):
        raise ValueError("provider must be bybit, kucoin, or binance")
    exchange_id, _ = provider_identity(selected_provider)
    # Prevent concurrent dashboard requests from creating parallel venue bursts.
    await _COLLECTION_LOCK.acquire()
    own_exchange = exchange is None
    client = None
    started = _now_ms()
    collected = _now_ms()
    candles_inserted = funding_inserted = errors = 0
    pending_candles = []
    pending_funding = []
    details = []
    try:
        _ensure_rate_limit_cooldown(exchange_id)
        client = exchange or _new_exchange(selected_provider)
        try:
            await client.load_markets()
        except Exception as exc:
            cooldown = _activate_rate_limit_cooldown(client, exc, exchange_id)
            if cooldown is not None:
                raise cooldown from exc
            raise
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
                        pending_candles.append((symbol, timeframe, candle))
                except Exception as exc:
                    cooldown = _activate_rate_limit_cooldown(client, exc, exchange_id)
                    if cooldown is not None:
                        # Never continue issuing requests after this venue signals a ban/limit.
                        raise cooldown from exc
                    errors += 1
                    details.append({
                        "symbol": symbol, "timeframe": timeframe,
                        "error": type(exc).__name__,
                    })
            try:
                capabilities = getattr(client, "has", {}) or {}
                if not capabilities.get("fetchFundingRateHistory"):
                    errors += 1
                    details.append({
                        "symbol": symbol, "operation": "funding",
                        "error": "FUNDING_HISTORY_UNSUPPORTED",
                    })
                else:
                    funding_since_ms = max(0, collected - FUNDING_MAX_AGE_MS)
                    funding_rows = await client.fetch_funding_rate_history(
                        symbol, since=funding_since_ms, limit=100,
                        params={"until": collected},
                    )
                    for funding in funding_rows or []:
                        funding_time_ms = _funding_timestamp_ms(funding)
                        # Some venue adapters may ignore the requested start time.
                        # Never let an old or future event masquerade as a fresh observation.
                        if (
                            funding_time_ms is None
                            or funding_time_ms < funding_since_ms
                            or funding_time_ms > collected
                        ):
                            continue
                        pending_funding.append((symbol, funding))
            except Exception as exc:
                cooldown = _activate_rate_limit_cooldown(client, exc, exchange_id)
                if cooldown is not None:
                    raise cooldown from exc
                errors += 1
                details.append({
                    "symbol": symbol, "operation": "funding",
                    "error": type(exc).__name__,
                })
        # PostgreSQL work is deliberately moved off-loop and batched. Persisting
        # thousands of rows synchronously here starves FastAPI health checks.
        candles_inserted, funding_inserted = await asyncio.to_thread(
            _persist_collected_batch, pending_candles, pending_funding,
            collected, exchange_id,
        )
    except asyncio.CancelledError:
        # Preserve already fetched rows if the bounded cycle is cancelled.
        if pending_candles or pending_funding:
            try:
                await asyncio.to_thread(
                    _persist_collected_batch, pending_candles, pending_funding,
                    collected, exchange_id,
                )
            except Exception as persist_exc:
                logger.error(
                    "vike_market_partial_persist_failed error_type=%s",
                    type(persist_exc).__name__,
                )
        logger.warning("vike_market_collection_cancelled")
        raise
    except Exception as exc:
        # The candle batch transaction has exited and rolled back before this
        # independent append-only audit write. Never mutate the historical row.
        if isinstance(exc, CandleConflictError):
            try:
                await asyncio.to_thread(_persist_candle_conflict_audit, exc)
            except Exception as audit_exc:
                logger.error(
                    "vike_market_candle_conflict_audit_failed error_type=%s",
                    type(audit_exc).__name__,
                )
        # Preserve completed symbols/timeframes before propagating a provider error.
        if pending_candles or pending_funding:
            try:
                await asyncio.to_thread(
                    _persist_collected_batch, pending_candles, pending_funding,
                    collected, exchange_id,
                )
            except Exception as persist_exc:
                logger.error(
                    "vike_market_partial_persist_failed error_type=%s",
                    type(persist_exc).__name__,
                )
        # Never log exception text: exchange exceptions may contain request URLs.
        logger.error(
            "vike_market_collection_failed error_type=%s",
            type(exc).__name__,
        )
        raise
    finally:
        try:
            if own_exchange and client is not None:
                close_task = asyncio.create_task(client.close())
                try:
                    await asyncio.wait_for(
                        asyncio.shield(close_task),
                        timeout=CLIENT_CLOSE_TIMEOUT_SECONDS,
                    )
                except asyncio.CancelledError:
                    # Finish closing the owned client before propagating cancellation.
                    try:
                        await asyncio.wait_for(
                            close_task, timeout=CLIENT_CLOSE_TIMEOUT_SECONDS
                        )
                    except asyncio.TimeoutError:
                        logger.error(
                            "vike_market_client_close_timeout timeout_seconds=%s",
                            CLIENT_CLOSE_TIMEOUT_SECONDS,
                        )
                    except Exception as close_exc:
                        logger.error(
                            "vike_market_client_close_failed error_type=%s",
                            type(close_exc).__name__,
                        )
                    raise
                except asyncio.TimeoutError:
                    close_task.cancel()
                    await asyncio.gather(close_task, return_exceptions=True)
                    logger.error(
                        "vike_market_client_close_timeout timeout_seconds=%s",
                        CLIENT_CLOSE_TIMEOUT_SECONDS,
                    )
                except Exception as close_exc:
                    # Do not mask the collection error or leak connection details.
                    logger.error(
                        "vike_market_client_close_failed error_type=%s",
                        type(close_exc).__name__,
                    )
        finally:
            # Release the in-process collector mutex even if close() fails/hangs.
            _COLLECTION_LOCK.release()

    finished = _now_ms()
    status = "OK" if errors == 0 else ("PARTIAL" if candles_inserted or funding_inserted else "FAILED")
    with connect() as db:
        db.execute(
            """INSERT INTO vike_market_monitor_runs
            (started_at_ms,finished_at_ms,candles_inserted,funding_inserted,errors,status,details,source_exchange)
            VALUES(?,?,?,?,?,?,?,?)""",
            (started, finished, candles_inserted, funding_inserted, errors,
             status, str(details), exchange_id),
        )
    return {
        "status": status,
        "source_exchange": exchange_id,
        "candles_inserted": candles_inserted,
        "funding_inserted": funding_inserted,
        "errors": errors,
        "started_at_ms": started,
        "finished_at_ms": finished,
        "details": details,
    }


async def run_loop(
    interval_seconds=60, max_backoff_seconds=900, stop_after_cycles=None, provider=None
):
    """Opt-in polling loop with bounded exponential backoff after failed cycles."""
    if interval_seconds < 15:
        raise ValueError("interval_seconds must be at least 15")
    if max_backoff_seconds < interval_seconds:
        raise ValueError("max_backoff_seconds must be >= interval_seconds")
    ensure_market_monitor_schema()
    cycles = 0
    backoff = interval_seconds
    while stop_after_cycles is None or cycles < stop_after_cycles:
        try:
            report = await collect_once(provider=provider)
        except Exception as exc:
            # A rate-limit cooldown is a failed cycle, not a reason to terminate
            # the explicitly enabled monitor loop.
            report = {
                "status": "FAILED", "candles_inserted": 0,
                "funding_inserted": 0, "errors": 1,
                "details": [{"error": type(exc).__name__}],
            }
        cycles += 1
        logger.info("Vike market monitor cycle: %s", report)
        if report["status"] == "OK":
            backoff = interval_seconds
        else:
            backoff = min(max_backoff_seconds, max(interval_seconds, backoff * 2))
        if stop_after_cycles is None or cycles < stop_after_cycles:
            await asyncio.sleep(backoff)


def main():
    parser = argparse.ArgumentParser(description="Read-only Vike perpetual market-data monitor")
    parser.add_argument("--once", action="store_true", help="run one collection cycle and exit")
    parser.add_argument("--loop", action="store_true", help="explicitly opt in to continuous polling")
    parser.add_argument("--interval-seconds", type=int, default=60)
    parser.add_argument(
        "--provider", choices=("bybit", "kucoin", "binance"), default=DEFAULT_PROVIDER,
        help="explicit market-data source; Binance remains isolated from the app's Bybit default",
    )
    args = parser.parse_args()
    if not args.once and not args.loop:
        parser.error("choose --once or explicitly opt in with --loop")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ensure_market_monitor_schema()
    if args.once:
        report = asyncio.run(collect_once(provider=args.provider))
        print(report)
    else:
        asyncio.run(run_loop(interval_seconds=args.interval_seconds, provider=args.provider))


if __name__ == "__main__":
    main()
