import csv

import pytest

from backend import vike_research as research
from backend.ml_shadow import RAW_FEATURE_NAMES, FEATURE_NAMES
from backend.vike_live import vike_event_key
from scripts import vike_lr_walk_forward as wfo


def test_event_key_is_deterministic_and_direction_specific():
    base = {
        "symbol": "BTCUSDT", "side": "LONG", "timeframe": "15m",
        "signal_time_ms": 1800000000899999,
        "event_source": "DONCHIAN_20_CLOSED_15M",
    }
    assert research._event_key(base) == research._event_key(dict(base))
    changed = dict(base, side="SHORT")
    assert research._event_key(base) != research._event_key(changed)


@pytest.mark.parametrize(("symbol", "expected"), [
    ("BTCUSDT", "BTC/USDT:USDT"),
    ("DOGEUSDT", "DOGE/USDT:USDT"),
    ("LINKUSDT", "LINK/USDT:USDT"),
])
def test_ccxt_symbol_mapping_handles_variable_base_lengths(symbol, expected):
    assert research._ccxt_symbol(symbol) == expected



def test_opportunity_and_shadow_share_the_same_event_key():
    candidate = {
        "symbol": "BTCUSDT", "side": "LONG", "timeframe": "15m",
        "signal_time_ms": 1800000000899999,
        "event_source": "DONCHIAN_20_CLOSED_15M",
    }
    expected = "BTCUSDT:LONG:15m:1800000000899999"
    assert vike_event_key(candidate) == expected
    assert research._event_key(candidate) == expected


def test_simulation_horizon_requires_exact_next_48_contiguous_closed_bars():
    entry_time = 1_800_000_000_000
    bars = []
    for index in range(research.HORIZON_BARS):
        open_time = entry_time + 1 + index * research.BAR_MS
        bars.append({
            "open_time_ms": open_time,
            "close_time_ms": open_time + research.BAR_MS - 1,
        })
    now = bars[-1]["close_time_ms"] + 1
    assert research._has_complete_horizon(bars, entry_time, now)

    gap = [dict(bar) for bar in bars]
    gap[20]["open_time_ms"] += research.BAR_MS
    gap[20]["close_time_ms"] += research.BAR_MS
    assert not research._has_complete_horizon(gap, entry_time, now)

    missing_first = bars[1:]
    assert not research._has_complete_horizon(missing_first, entry_time, now)



def test_forward_research_gate_is_after_locked_holdout():
    assert research.LOCKED_START_MS == 1777593600000
    assert research.LIVE_RESEARCH_START_MS == 1793491200000
    assert research.LIVE_RESEARCH_START_MS > research.LOCKED_START_MS


def test_stop_and_target_are_two_to_one_reward_risk():
    entry, atr = 100.0, 2.0
    stop = entry - 1.5 * atr
    target = entry + 3.0 * atr
    assert (target - entry) / (entry - stop) == pytest.approx(2.0)


def _wfo_rows(count=240, symbol="BTCUSDT", side="LONG"):
    rows = []
    for i in range(count):
        ts = 1700000000000 + i * 900000
        rows.append({
            "signal_time_ms": ts,
            "feature_available_time_ms": ts,
            "matured_at_ms": ts + 4 * 900000,
            "features": {name: float((i % 11) / 10) for name in FEATURE_NAMES},
            "label": i % 2,
            "net_r": 0.1 if i % 3 == 0 else -0.05,
            "symbol": symbol,
            "side": side,
        })
    return rows


def test_grouped_wfo_reports_each_symbol_and_side():
    rows = _wfo_rows() + _wfo_rows(symbol="ETHUSDT", side="SHORT")
    report = wfo.evaluate(rows)
    assert report["groups_evaluated"] == 2
    assert {(g["symbol"], g["side"]) for g in report["groups"]} == {
        ("BTCUSDT", "LONG"), ("ETHUSDT", "SHORT")
    }


def test_grouped_wfo_rejects_small_symbol_direction_group():
    report = wfo.evaluate_group(_wfo_rows(150), "BTCUSDT", "LONG")
    assert report["verdict"] == "REJECTED_INSUFFICIENT_GROUP_SAMPLES"
    assert report["folds_valid"] == 0


def test_wfo_training_labels_must_mature_before_oos_window():
    report = wfo.evaluate_group(_wfo_rows(240), "BTCUSDT", "LONG")
    evaluated = [f for f in report["fold_reports"] if f["verdict"] == "EVALUATED"]
    assert len(evaluated) == 3
    for fold in evaluated:
        assert fold["train_max_matured_at_ms"] < fold["oos_min_signal_time_ms"]


def test_wfo_rejects_any_post_cutoff_or_holdout_timestamp(tmp_path):
    path = tmp_path / "labels.csv"
    fields = [
        "signal_time_ms", "feature_available_time_ms", "matured_at_ms",
        "training_eligible", "symbol", "side", "label", "net_r", *RAW_FEATURE_NAMES,
    ]
    row = {
        "signal_time_ms": str(wfo.CUTOFF_MS),
        "feature_available_time_ms": str(wfo.CUTOFF_MS),
        "matured_at_ms": str(wfo.CUTOFF_MS),
        "training_eligible": "1", "symbol": "BTCUSDT", "side": "LONG",
        "label": "1", "net_r": "0.5",
        **{name: "0.1" for name in RAW_FEATURE_NAMES},
    }
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerow(row)
    with pytest.raises(ValueError, match="locked holdout or post-cutoff"):
        wfo.load_rows(path)


def test_wfo_excludes_forward_paper_rows_marked_ineligible(tmp_path):
    path = tmp_path / "labels.csv"
    fields = [
        "signal_time_ms", "feature_available_time_ms", "matured_at_ms",
        "training_eligible", "symbol", "side", "label", "net_r", *RAW_FEATURE_NAMES,
    ]
    row = {
        "signal_time_ms": str(wfo.CUTOFF_MS - 10_000),
        "feature_available_time_ms": str(wfo.CUTOFF_MS - 10_000),
        "matured_at_ms": str(wfo.CUTOFF_MS - 1),
        "training_eligible": "0", "symbol": "BTCUSDT", "side": "LONG",
        "label": "1", "net_r": "0.5",
        **{name: "0.1" for name in RAW_FEATURE_NAMES},
    }
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerow(row)
    assert wfo.load_rows(path) == []
