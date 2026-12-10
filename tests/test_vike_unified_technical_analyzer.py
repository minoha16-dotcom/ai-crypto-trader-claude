import math

import pytest

from backend.vike_market_monitor import TIMEFRAME_MS
from backend.vike_technical import (
    VikeTechnicalAnalysisError,
    analyze_closed_candles,
)


def _candles(timeframe, count=60, start=0):
    duration = TIMEFRAME_MS[timeframe]
    rows = []
    for index in range(count):
        close = 100.0 + index * 0.25
        open_ = close - 0.1
        rows.append([
            start + index * duration,
            open_,
            close + 0.5,
            open_ - 0.5,
            close,
            1000.0 + index,
            start + (index + 1) * duration - 1,
        ])
    return rows


@pytest.mark.parametrize("timeframe", ["15m", "1h", "4h"])
def test_unified_technical_analysis_accepts_canonical_closed_candles(timeframe):
    rows = _candles(timeframe)
    report = analyze_closed_candles(rows, timeframe, rows[-1][6])

    assert report["status"] == "OK"
    assert report["timeframe"] == timeframe
    assert report["source_candle_close_time_ms"] == rows[-1][6]
    assert -3 <= report["technical_rank_score"] <= 3
    assert report["technical_bias"] in {"LONG", "SHORT", "NEUTRAL"}
    assert report["diagnostic_only"] is True
    assert report["ml_used"] is False
    assert report["opportunity_generator_modified"] is False
    assert report["orders_enabled"] is False
    for key in ("ema20", "ema50", "rsi14", "atr14", "atr_pct", "adx14", "volume_ratio"):
        assert math.isfinite(report[key])


def test_unified_technical_rank_is_deterministic_and_independent_of_ml():
    rows = _candles("15m")
    first = analyze_closed_candles(rows, "15m", rows[-1][6])
    second = analyze_closed_candles(rows, "15m", rows[-1][6])
    assert first == second
    assert first["ml_used"] is False


def test_unified_technical_analysis_rejects_future_unclosed_candle():
    rows = _candles("1h")
    with pytest.raises(VikeTechnicalAnalysisError, match="not closed"):
        analyze_closed_candles(rows, "1h", rows[-1][6] - 1)


@pytest.mark.parametrize("mutation,match", [
    ("gap", "gap, duplicate, or out-of-order"),
    ("duplicate", "gap, duplicate, or out-of-order"),
    ("out_of_order", "gap, duplicate, or out-of-order"),
    ("close_time", "close timestamp"),
    ("misaligned", "timeframe-aligned"),
    ("nan", "non-finite"),
    ("ohlc", "invalid OHLC range"),
])
def test_unified_technical_analysis_fails_closed_on_bad_market_data(mutation, match):
    rows = _candles("15m")
    duration = TIMEFRAME_MS["15m"]
    if mutation == "gap":
        rows[30][0] += duration
        rows[30][6] += duration
    elif mutation == "duplicate":
        rows[30] = list(rows[29])
    elif mutation == "out_of_order":
        rows[30], rows[31] = rows[31], rows[30]
    elif mutation == "close_time":
        rows[30][6] -= 1
    elif mutation == "misaligned":
        rows[30][0] += 1
        rows[30][6] += 1
    elif mutation == "nan":
        rows[30][4] = float("nan")
    elif mutation == "ohlc":
        rows[30][2] = rows[30][0] - 1
    with pytest.raises(VikeTechnicalAnalysisError, match=match):
        analyze_closed_candles(rows, "15m", rows[-1][6])


def test_unified_technical_analysis_rejects_short_warmup_and_unknown_timeframe():
    rows = _candles("4h", count=54)
    with pytest.raises(VikeTechnicalAnalysisError, match="at least 55"):
        analyze_closed_candles(rows, "4h", rows[-1][6])
    with pytest.raises(VikeTechnicalAnalysisError, match="unsupported timeframe"):
        analyze_closed_candles(_candles("15m"), "1d", _candles("15m")[-1][6])
