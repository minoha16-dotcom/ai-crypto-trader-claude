from backend.vike_research import _adverse_fill


def test_slippage_is_adverse_for_long_and_short_entries_and_exits():
    price = 100.0
    slip = 0.001
    assert _adverse_fill(price, "LONG", "ENTRY", slip) > price
    assert _adverse_fill(price, "LONG", "EXIT", slip) < price
    assert _adverse_fill(price, "SHORT", "ENTRY", slip) < price
    assert _adverse_fill(price, "SHORT", "EXIT", slip) > price


def test_paper_simulation_uses_48_closed_15m_bars():
    from backend.vike_research import HORIZON_BARS, SIMULATION_CONTRACT_VERSION, BAR_MS

    assert HORIZON_BARS == 48
    assert SIMULATION_CONTRACT_VERSION == 2
    assert HORIZON_BARS * BAR_MS == 12 * 60 * 60 * 1000


def test_pr76_legacy_horizon_is_distinct_from_v2():
    from backend.vike_research import HORIZON_BARS

    legacy_pr76_horizon_bars = 16
    assert HORIZON_BARS == 3 * legacy_pr76_horizon_bars
