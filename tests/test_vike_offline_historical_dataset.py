import pytest

from backend.ml_shadow import RAW_FEATURE_NAMES
from backend import vike_research as research
from scripts import vike_offline_historical_dataset as builder


def _event(side="LONG", verified="true"):
    signal = 1_700_000_000_000
    return {
        "event_key": "binance|BTCUSDT|15m|1700000000000|LONG",
        "source_exchange": "binance_usdm",
        "market_scope": "BINANCE_USDM_PERPETUAL",
        "symbol": "BTCUSDT", "side": side,
        "signal_time_ms": signal, "feature_available_time_ms": signal,
        "entry_price": 100.0, "atr": 1.0,
        "funding_coverage_verified": verified,
        "feature_json": {name: 0.25 for name in RAW_FEATURE_NAMES},
    }


def _bar(index, high=100.5, low=99.5, close=100.0):
    start = 1_700_000_000_000 + 1 + index * research.BAR_MS
    return {
        "open_time_ms": start, "close_time_ms": start + research.BAR_MS - 1,
        "open": 100.0, "high": high, "low": low, "close": close,
    }


def test_offline_time_exit_matches_vike_v3_accounting_contract():
    event = _event()
    bars = [_bar(i) for i in range(48)]
    result = builder.build_event_label(event, bars, [], fee_rate=0.0005, slippage_rate=0.0002)
    assert result["exit_reason"] == "TIME"
    assert result["exit_bar"] == result["bars_held"] == 48
    assert result["gross_r"] == pytest.approx(0.0)
    expected = research._simulation_return_components(
        entry_price=100.0, exit_price=100.0,
        entry_fill=research._adverse_fill(100.0, "LONG", "ENTRY", 0.0002),
        exit_fill=research._adverse_fill(100.0, "LONG", "EXIT", 0.0002),
        side="LONG", risk_per_unit=1.5, fee_rate=0.0005, funding_quote=0.0,
    )
    for key in ("gross_r", "fees_r", "slippage_r", "funding_r", "net_r"):
        assert result[key] == pytest.approx(expected[key])


@pytest.mark.parametrize(("side", "high", "low", "expected"), [
    ("LONG", 104.0, 100.0, "TARGET"),
    ("LONG", 100.0, 98.0, "STOP"),
    ("SHORT", 100.0, 96.0, "TARGET"),
    ("SHORT", 102.0, 100.0, "STOP"),
])
def test_stop_target_exit_matches_vike_barrier_rules(side, high, low, expected):
    bars = [_bar(0, high=high, low=low)]
    result = builder.build_event_label(_event(side), bars, [], fee_rate=0.0005, slippage_rate=0.0002)
    assert result["exit_reason"] == expected
    assert result["exit_bar"] == 1


def test_same_bar_stop_and_target_uses_stop_first():
    result = builder.build_event_label(
        _event(), [_bar(0, high=104.0, low=98.0)], [],
        fee_rate=0.0005, slippage_rate=0.0002,
    )
    assert result["exit_reason"] == "STOP"


def test_missing_funding_mark_price_is_rejected_not_replaced():
    with pytest.raises(ValueError, match="FUNDING_OBSERVATION_INCOMPLETE"):
        builder._funding_quote(
            [{"funding_time_ms": 1_700_000_000_100, "funding_rate": 0.001}],
            side="LONG", entry_fill=100.0, coverage_verified=True,
        )


def test_unverified_funding_coverage_is_rejected_even_when_no_rows():
    with pytest.raises(ValueError, match="FUNDING_COVERAGE_NOT_VERIFIED"):
        builder._funding_quote([], side="LONG", entry_fill=100.0, coverage_verified=False)


def test_zero_funding_rows_allowed_only_with_explicit_verified_coverage():
    assert builder._funding_quote([], side="LONG", entry_fill=100.0, coverage_verified=True) == 0.0


def test_funding_after_early_stop_is_not_charged():
    event = _event()
    bars = [_bar(0, low=98.0)]
    exit_time = bars[0]["close_time_ms"]
    funding = [
        {"funding_time_ms": exit_time - 1, "funding_rate": 0.001, "mark_price": 100.0},
        {"funding_time_ms": exit_time + 1, "funding_rate": 0.5, "mark_price": 100.0},
    ]
    result = builder.build_event_label(event, bars, funding, fee_rate=0.0, slippage_rate=0.0)
    assert result["exit_reason"] == "STOP"
    assert result["funding_r"] == pytest.approx(0.001 * 100.0 / 1.5)


def test_builder_rejects_holdout_and_feature_time_leakage():
    event = _event()
    event["signal_time_ms"] = research.LOCKED_START_MS
    with pytest.raises(ValueError, match="LOCKED_HOLDOUT"):
        builder.build_event_label(event, [_bar(i) for i in range(48)], [], fee_rate=0, slippage_rate=0)
    event = _event()
    event["feature_available_time_ms"] += 1
    with pytest.raises(ValueError, match="FEATURE_TIME_LEAKAGE"):
        builder.build_event_label(event, [_bar(i) for i in range(48)], [], fee_rate=0, slippage_rate=0)



def test_builder_rejects_label_maturing_inside_locked_holdout():
    event = _event()
    event["signal_time_ms"] = research.LOCKED_START_MS - 6 * 60 * 60 * 1000
    event["feature_available_time_ms"] = event["signal_time_ms"]
    bars = []
    for i in range(48):
        start = event["signal_time_ms"] + 1 + i * research.BAR_MS
        bars.append({
            "open_time_ms": start, "close_time_ms": start + research.BAR_MS - 1,
            "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0,
        })
    with pytest.raises(ValueError, match="LABEL_MATURITY_AT_OR_AFTER_LOCKED_CUTOFF"):
        builder.build_event_label(event, bars, [], fee_rate=0, slippage_rate=0)


def test_funding_at_or_before_entry_is_rejected():
    event = _event()
    funding = [{
        "funding_time_ms": event["signal_time_ms"],
        "funding_rate": 0.001, "mark_price": 100.0,
    }]
    with pytest.raises(ValueError, match="FUNDING_BEFORE_OR_AT_ENTRY"):
        builder.build_event_label(
            event, [_bar(0, low=98.0)], funding,
            fee_rate=0.0, slippage_rate=0.0,
        )


def test_event_key_is_required_and_preserved_in_label():
    event = _event()
    bars = [_bar(i) for i in range(48)]
    result = builder.build_event_label(
        event, bars, [], fee_rate=0.0, slippage_rate=0.0,
    )
    assert result["event_key"] == event["event_key"]
    event.pop("event_key")
    with pytest.raises(ValueError, match="EVENT_KEY_MISSING"):
        builder.build_event_label(
            event, bars, [], fee_rate=0.0, slippage_rate=0.0,
        )
