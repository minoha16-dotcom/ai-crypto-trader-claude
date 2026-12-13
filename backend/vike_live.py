"""Live, read-only Vike opportunity producer for the configured perpetual venue.

Feature definitions mirror scripts/vike_v31_research_pipeline.py:
Donchian-20 breakout events on closed 15m bars; closed 1h/4h context only.
Every candle used for opportunity generation is also persisted by the shared
market collector contract, so the event's source candle and HTF inputs have
durable, deduplicated lineage. No orders or private exchange endpoints.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time

from .database import connect
from .ml_shadow import SYMBOLS, direction_aligned_features, validate_causal_timestamps
from .vike_market_monitor import (
    DEFAULT_PROVIDER, collect_once, ensure_market_monitor_schema, provider_identity,
)

BAR_MS = 900_000
HOUR_MS = 3_600_000
FOUR_HOUR_MS = 14_400_000

logger = logging.getLogger(__name__)


class VikeMarketDataError(ValueError):
    pass


def vike_event_key(candidate: dict) -> str:
    """Stable identity shared by opportunity, Shadow, simulation, and label rows."""
    try:
        symbol = str(candidate["symbol"]).upper()
        side = str(candidate["side"]).upper()
        timeframe = str(candidate["timeframe"])
        signal_time_ms = int(candidate["signal_time_ms"])
        source_exchange = str(candidate.get("source_exchange", "binance_usdm")).lower()
        market_scope = str(candidate.get("market_scope", "BINANCE_USDM_PERPETUAL")).upper()
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise VikeMarketDataError("candidate cannot be assigned a stable event key") from exc
    if not symbol.endswith("USDT") or side not in ("LONG", "SHORT") or timeframe != "15m":
        raise VikeMarketDataError("candidate identity is outside the frozen Vike scope")
    allowed_scopes = {
        "binance_usdm": "BINANCE_USDM_PERPETUAL",
        "bybit_linear": "BYBIT_LINEAR_PERPETUAL",
        "kucoin_futures": "KUCOIN_FUTURES_PERPETUAL",
    }
    if source_exchange not in allowed_scopes or market_scope != allowed_scopes[source_exchange]:
        raise VikeMarketDataError("candidate source exchange and market scope are inconsistent")
    return f"v2|{source_exchange}|{market_scope}|{symbol}|{side}|{timeframe}|{signal_time_ms}"


def _ccxt_symbol(symbol: str) -> str:
    return f"{symbol.removesuffix('USDT')}/USDT:USDT"


def _load_stored_klines(
    symbol: str, timeframe: str, limit: int, source_exchange: str | None = None
) -> list[list]:
    """Read canonical candles from exactly one provider namespace."""
    source_exchange = source_exchange or provider_identity()[0]
    with connect() as db:
        rows = db.execute(
            "SELECT open_time_ms,open,high,low,close,volume,close_time_ms "
            "FROM vike_market_candles WHERE exchange=? "
            "AND symbol=? AND timeframe=? ORDER BY open_time_ms DESC LIMIT ?",
            (source_exchange, _ccxt_symbol(symbol), timeframe, int(limit)),
        ).fetchall()
    return [
        [int(row["open_time_ms"]), float(row["open"]), float(row["high"]),
         float(row["low"]), float(row["close"]), float(row["volume"]),
         int(row["close_time_ms"])]
        for row in reversed(rows)
    ]


def _closed(rows: list[list], now_ms: int) -> list[list]:
    # Binance kline close_time is inclusive; only use candles fully closed by now.
    result = [row for row in rows if row[6] < now_ms]
    if not result:
        raise VikeMarketDataError("no fully closed candles returned")
    return result


def _assert_contiguous(rows: list[list], interval_ms: int, label: str) -> None:
    """Fail closed on missing or repeated intervals; never calculate across a gap."""
    if len(rows) < 2:
        raise VikeMarketDataError(f"{label}: insufficient candles for continuity check")
    for row in rows:
        if int(row[6]) != int(row[0]) + interval_ms - 1:
            raise VikeMarketDataError(f"{label}: candle close timestamp mismatch")
    for previous, current in zip(rows, rows[1:]):
        delta = int(current[0]) - int(previous[0])
        if delta != interval_ms:
            raise VikeMarketDataError(f"{label}: candle gap or duplicate detected")


def _rsi_normalized(closes: list[float], end: int, period: int = 14) -> float:
    # Wilder RSI, normalized to [0, 1], matching the research feature contract.
    changes = [closes[j] - closes[j - 1] for j in range(1, end + 1)]
    if len(changes) < period:
        raise VikeMarketDataError("RSI warmup incomplete")
    gains = [max(x, 0.0) for x in changes]
    losses = [max(-x, 0.0) for x in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_gain == 0 and avg_loss == 0:
        return 0.5
    if avg_loss == 0:
        return 1.0
    if avg_gain == 0:
        return 0.0
    return (100.0 - 100.0 / (1.0 + avg_gain / avg_loss)) / 100.0


def _wilder_atr(rows: list[list], end: int, period: int = 14) -> float:
    trs = []
    for j in range(1, end + 1):
        high, low, previous_close = rows[j][2], rows[j][3], rows[j - 1][4]
        trs.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
    if len(trs) < period:
        raise VikeMarketDataError("ATR warmup incomplete")
    value = sum(trs[:period]) / period
    for tr in trs[period:]:
        value = (value * (period - 1) + tr) / period
    return value


def _context_returns(rows: list[list], signal_close_ms: int, timeframe_ms: int) -> tuple[float, float, int]:
    eligible = [row for row in rows if row[6] <= signal_close_ms]
    if len(eligible) < 5:
        raise VikeMarketDataError("higher timeframe context warmup incomplete")
    current = eligible[-1]
    if signal_close_ms - current[6] >= timeframe_ms:
        raise VikeMarketDataError("higher timeframe context is stale or not fully closed")
    return current[4] / eligible[-2][4] - 1.0, current[4] / eligible[-5][4] - 1.0, current[6]


def _latest_breakout(
    symbol: str, bars: list[list], h1: list[list], h4: list[list],
    now_ms: int, source_exchange: str | None = None,
) -> dict | None:
    source_exchange = source_exchange or provider_identity()[0]
    source_scopes = {
        "binance_usdm": "BINANCE_USDM_PERPETUAL",
        "bybit_linear": "BYBIT_LINEAR_PERPETUAL",
        "kucoin_futures": "KUCOIN_FUTURES_PERPETUAL",
    }
    if source_exchange not in source_scopes:
        raise VikeMarketDataError("unsupported Vike source namespace")
    # Donchian-20 event generator, same arm/reset behavior as the frozen research.
    armed = {"LONG": True, "SHORT": True}
    last_event = None
    closes = [row[4] for row in bars]
    for i in range(20, len(bars)):
        bar = bars[i]
        prior = bars[i - 20:i]
        upper = max(row[2] for row in prior)
        lower = min(row[3] for row in prior)
        if lower <= bar[4] <= upper:
            armed = {"LONG": True, "SHORT": True}
        side = "LONG" if bar[4] > upper else "SHORT" if bar[4] < lower else None
        if side is None or not armed[side]:
            continue
        signal_time = bar[6]
        if now_ms - signal_time > 2 * BAR_MS:
            armed[side] = False
            continue
        atr = _wilder_atr(bars, i)
        width = upper - lower
        mean_volume = sum(row[5] for row in prior) / 20.0
        if atr <= 0 or width <= 0:
            armed[side] = False
            continue
        h1r1, h1r4, h1close = _context_returns(h1, signal_time, HOUR_MS)
        h4r1, h4r4, h4close = _context_returns(h4, signal_time, FOUR_HOUR_MS)
        hour = (bar[0] // HOUR_MS) % 24
        raw = {
            "ret_1": bar[4] / closes[i - 1] - 1.0,
            "ret_4": bar[4] / closes[i - 4] - 1.0,
            "ret_16": bar[4] / closes[i - 16] - 1.0,
            "atr_pct": atr / bar[4],
            "donchian_width_pct": width / bar[4],
            "channel_position": (bar[4] - lower) / width,
            "volume_ratio": bar[5] / mean_volume if mean_volume > 0 else 0.0,
            "rsi14": _rsi_normalized(closes, i),
            "hour_sin": math.sin(2 * math.pi * hour / 24.0),
            "hour_cos": math.cos(2 * math.pi * hour / 24.0),
            "htf_1h_ret_1": h1r1, "htf_1h_ret_4": h1r4,
            "htf_4h_ret_1": h4r1, "htf_4h_ret_4": h4r4,
        }
        validate_causal_timestamps(signal_time, signal_time, h1close, h4close)
        direction_aligned_features(raw, side)  # fail closed before returning candidate
        last_event = {
            "symbol": symbol, "side": side, "timeframe": "15m",
            "market_scope": source_scopes[source_exchange],
            "source_exchange": source_exchange,
            "signal_time_ms": signal_time, "feature_available_time_ms": signal_time,
            "htf_1h_close_time_ms": h1close, "htf_4h_close_time_ms": h4close,
            "raw_features": raw, "price": bar[4], "atr": atr,
            "donchian_upper": upper, "donchian_lower": lower,
            "event_source": "DONCHIAN_20_CLOSED_15M",
        }
        armed[side] = False
    return last_event


def _scan_one(symbol: str, source_exchange: str | None = None) -> dict:
    now_ms = int(time.time() * 1000)
    source_exchange = source_exchange or provider_identity()[0]
    base = _closed(_load_stored_klines(symbol, "15m", 160, source_exchange), now_ms)
    h1 = _closed(_load_stored_klines(symbol, "1h", 80, source_exchange), now_ms)
    h4 = _closed(_load_stored_klines(symbol, "4h", 80, source_exchange), now_ms)
    _assert_contiguous(base, BAR_MS, f"{symbol} 15m")
    _assert_contiguous(h1, HOUR_MS, f"{symbol} 1h")
    _assert_contiguous(h4, FOUR_HOUR_MS, f"{symbol} 4h")
    if len(base) < 55 or len(h1) < 5 or len(h4) < 5:
        raise VikeMarketDataError(f"{symbol}: insufficient closed 15m/1h/4h context")
    if now_ms - base[-1][6] > 2 * BAR_MS:
        raise VikeMarketDataError(f"{symbol}: stored 15m candle feed is stale")
    candidate = _latest_breakout(symbol, base, h1, h4, now_ms, source_exchange)
    if candidate:
        return candidate
    # Per-symbol evidence for explaining a zero-candidate scan.
    latest = base[-1]
    prior = base[-21:-1]
    upper = max(row[2] for row in prior)
    lower = min(row[3] for row in prior)
    close = float(latest[4])
    raw_side = "LONG" if close > upper else "SHORT" if close < lower else None
    return {
        "symbol": symbol,
        "status": "NO_FRESH_DONCHIAN_EVENT",
        "diagnostics": {
            "timeframe": "15m",
            "lookback_bars": 20,
            "latest_closed_candle_open_time_ms": int(latest[0]),
            "latest_closed_candle_close_time_ms": int(latest[6]),
            "latest_close": close,
            "donchian_upper_20": float(upper),
            "donchian_lower_20": float(lower),
            "raw_breakout_side": raw_side,
            "latest_bar_close_age_ms": max(0, now_ms - int(latest[6])),
            "freshness_limit_ms": 2 * BAR_MS,
            "higher_timeframe_context": "CLOSED_1H_AND_4H_VALIDATED",
        },
    }


async def scan_vike_candidates(
    symbols: list[str] | None = None, *, collect: bool = True,
    provider: str | None = None,
) -> list[dict]:
    """Generate opportunities only from candles persisted by the shared collector."""
    selected = [str(s).upper().replace("/", "") for s in (symbols or list(SYMBOLS))]
    if not selected or len(selected) > 8 or any(s not in SYMBOLS for s in selected):
        raise VikeMarketDataError("symbols must be selected from the frozen 8-symbol Vike universe")
    selected_provider = provider or DEFAULT_PROVIDER
    source_exchange, _ = provider_identity(selected_provider)
    if collect:
        ensure_market_monitor_schema()
        try:
            collect_args = {"symbols": tuple(_ccxt_symbol(symbol) for symbol in selected)}
            if provider is not None:
                collect_args["provider"] = provider
            collection = await collect_once(**collect_args)
            if collection.get("status") != "OK" or int(collection.get("errors", 0)) != 0:
                detail = (
                    f"shared candle collection incomplete: "
                    f"status={collection.get('status')} errors={collection.get('errors')}"
                )
                return [
                    {"symbol": symbol, "status": "DATA_UNAVAILABLE", "error": detail}
                    for symbol in selected
                ]
        except Exception as exc:
            return [
                {"symbol": symbol, "status": "DATA_UNAVAILABLE",
                 "error": f"shared candle collection failed: {type(exc).__name__}"}
                for symbol in selected
            ]
    results = await asyncio.gather(*(asyncio.to_thread(_scan_one, symbol, source_exchange) for symbol in selected),
                                  return_exceptions=True)
    output = []
    for symbol, result in zip(selected, results):
        if isinstance(result, Exception):
            logger.error(
                "vike_symbol_scan_failed source_exchange=%s symbol=%s error_type=%s",
                source_exchange, symbol, type(result).__name__,
                exc_info=(type(result), result, result.__traceback__),
            )
            output.append({
                "symbol": symbol,
                "status": "DATA_UNAVAILABLE",
                "error_type": type(result).__name__,
                "error": str(result),
            })
        else:
            output.append(result)
    return output


def technical_rank_score(candidate: dict) -> dict:
    """Transparent rule-based ordering score; not a probability or profitability estimate."""
    raw = candidate.get("raw_features")
    side = str(candidate.get("side", "")).upper()
    if not isinstance(raw, dict) or side not in ("LONG", "SHORT"):
        raise VikeMarketDataError("candidate is missing valid direction-aligned ranking inputs")
    try:
        sign = 1.0 if side == "LONG" else -1.0
        momentum = [float(raw[name]) * sign for name in ("ret_1", "ret_4", "ret_16")]
        higher_timeframe = [
            float(raw[name]) * sign
            for name in ("htf_1h_ret_1", "htf_1h_ret_4", "htf_4h_ret_1", "htf_4h_ret_4")
        ]
        volume_ratio = float(raw["volume_ratio"])
        channel_position = float(raw["channel_position"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise VikeMarketDataError("candidate ranking inputs are invalid") from exc
    values = momentum + higher_timeframe + [volume_ratio, channel_position]
    if not all(math.isfinite(value) for value in values) or volume_ratio < 0:
        raise VikeMarketDataError("candidate ranking inputs must be finite and nonnegative where required")
    momentum_points = 30.0 * sum(1.0 if value > 0 else 0.0 for value in momentum) / 3.0
    htf_points = 40.0 * sum(1.0 if value > 0 else 0.0 for value in higher_timeframe) / 4.0
    volume_points = 20.0 * min(volume_ratio / 2.0, 1.0)
    breakout_distance = channel_position - 1.0 if sign > 0 else -channel_position
    breakout_points = 10.0 * min(max(breakout_distance, 0.0) / 0.5, 1.0)
    components = {
        "directional_momentum": round(momentum_points, 2),
        "higher_timeframe_alignment": round(htf_points, 2),
        "relative_volume": round(volume_points, 2),
        "breakout_extension": round(breakout_points, 2),
    }
    return {
        "score": round(sum(components.values()), 2),
        "components": components,
        "policy": "TECHNICAL_HEURISTIC_V1_NOT_A_PROBABILITY",
    }
