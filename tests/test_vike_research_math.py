from backend.vike_research import _adverse_fill


def test_slippage_is_adverse_for_long_and_short_entries_and_exits():
    price = 100.0
    slip = 0.001
    assert _adverse_fill(price, "LONG", "ENTRY", slip) > price
    assert _adverse_fill(price, "LONG", "EXIT", slip) < price
    assert _adverse_fill(price, "SHORT", "ENTRY", slip) < price
    assert _adverse_fill(price, "SHORT", "EXIT", slip) > price
