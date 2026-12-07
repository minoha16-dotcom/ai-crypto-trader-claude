import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_strategy_validation as validation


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
