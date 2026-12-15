"""Unified, read-only technical analysis over canonical closed Vike candles.

Input rows use the persisted market-data contract:
[open_time_ms, open, high, low, close, volume, close_time_ms].

This module is diagnostic only. It does not create opportunities, alter sides,
invoke Shadow/ML, simulate trades, or submit orders.
"""
from __future__ import annotations

import math

from .indicators import analyze as analyze_indicators
from .vike_market_monitor import TIMEFRAME_MS


class VikeTechnicalAnalysisError(ValueError):
    """Invalid, incomplete, or non-causal canonical candle input."""


def _validated_candles(rows, timeframe: str, as_of_ms: int) -> list[list[float]]:
    if timeframe not in TIMEFRAME_MS:
        raise VikeTechnicalAnalysisError(f"unsupported timeframe: {timeframe}")
    try:
        as_of = int(as_of_ms)
    except (TypeError, ValueError, OverflowError) as exc:
        raise VikeTechnicalAnalysisError("as_of_ms must be an epoch-millisecond integer") from exc
    if as_of < 0:
        raise VikeTechnicalAnalysisError("as_of_ms must be non-negative")
    duration = TIMEFRAME_MS[timeframe]
    if not isinstance(rows, (list, tuple)) or len(rows) < 55:
        raise VikeTechnicalAnalysisError("at least 55 closed candles are required for indicator warmup")

    result = []
    previous_open = None
    for index, row in enumerate(rows):
        if not isinstance(row, (list, tuple)) or len(row) != 7:
            raise VikeTechnicalAnalysisError(f"candle {index} must contain exactly seven canonical fields")
        try:
            open_time = int(row[0])
            values = [float(value) for value in row[1:6]]
            close_time = int(row[6])
        except (TypeError, ValueError, OverflowError) as exc:
            raise VikeTechnicalAnalysisError(f"candle {index} contains an invalid value") from exc
        if open_time % duration:
            raise VikeTechnicalAnalysisError(f"candle {index} open timestamp is not timeframe-aligned")
        if close_time != open_time + duration - 1:
            raise VikeTechnicalAnalysisError(f"candle {index} close timestamp does not match timeframe")
        if close_time > as_of:
            raise VikeTechnicalAnalysisError(f"candle {index} is not closed as of analysis timestamp")
        if previous_open is not None and open_time - previous_open != duration:
            raise VikeTechnicalAnalysisError("canonical candles contain a gap, duplicate, or out-of-order row")
        open_, high, low, close, volume = values
        if not all(math.isfinite(value) for value in values):
            raise VikeTechnicalAnalysisError(f"candle {index} contains a non-finite OHLCV value")
        if min(open_, high, low, close) <= 0 or volume < 0:
            raise VikeTechnicalAnalysisError(f"candle {index} contains an invalid price or volume")
        if high < max(open_, low, close) or low > min(open_, high, close):
            raise VikeTechnicalAnalysisError(f"candle {index} has an invalid OHLC range")
        result.append([open_time, open_, high, low, close, volume])
        previous_open = open_time
    return result


def analyze_closed_candles(rows, timeframe: str, as_of_ms: int) -> dict:
    """Return a deterministic technical ranking from closed, contiguous candles.

    The score is the existing EMA-alignment + RSI-zone + price-vs-EMA20 vote
    sum (-3..+3). It is not an ML probability, trade instruction, or generator
    input. All source rows must be closed by as_of_ms.
    """
    candles = _validated_candles(rows, timeframe, as_of_ms)
    indicators = analyze_indicators(candles, volume_ratio_threshold=0.0)
    score = int(indicators["score"])
    bias = "LONG" if score > 0 else "SHORT" if score < 0 else "NEUTRAL"
    return {
        "status": "OK",
        "timeframe": timeframe,
        "as_of_ms": int(as_of_ms),
        "source_candle_close_time_ms": int(rows[-1][6]),
        "technical_rank_score": score,
        "technical_rank_min": -3,
        "technical_rank_max": 3,
        "technical_bias": bias,
        "ema20": indicators["ema20"],
        "ema50": indicators["ema50"],
        "rsi14": indicators["rsi14"],
        "atr14": indicators["atr14"],
        "atr_pct": indicators["atr_pct"],
        "adx14": indicators["adx14"],
        "volume_ratio": indicators["volume_ratio"],
        "directional_votes": indicators["directional_votes"],
        "filter_reasons": indicators["filter_reasons"],
        "diagnostic_only": True,
        "ml_used": False,
        "opportunity_generator_modified": False,
        "orders_enabled": False,
    }
