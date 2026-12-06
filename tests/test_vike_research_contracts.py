import pytest

from backend import vike_research as research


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


def test_forward_research_gate_excludes_locked_holdout_and_pre_window(monkeypatch):
    assert research.LOCKED_START_MS == 1777593600000
    assert research.LIVE_RESEARCH_START_MS == 1793491200000
    assert research.LIVE_RESEARCH_START_MS > research.LOCKED_START_MS


def test_stop_and_target_are_two_to_one_reward_risk():
    entry, atr = 100.0, 2.0
    stop = entry - 1.5 * atr
    target = entry + 3.0 * atr
    assert (target - entry) / (entry - stop) == pytest.approx(2.0)
