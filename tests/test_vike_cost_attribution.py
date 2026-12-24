import math

import pytest

from backend.vike_research import _funding_quote_from_rows, _simulation_return_components


@pytest.mark.parametrize(("side", "expected"), [("LONG", 0.1), ("SHORT", -0.1)])
def test_funding_quote_is_signed_by_position_direction(side, expected):
    assert _funding_quote_from_rows(
        [{"funding_rate": 0.001, "mark_price": 100.0}], side=side
    ) == pytest.approx(expected)


@pytest.mark.parametrize("row", [
    {"funding_rate": 0.001},
    {"funding_rate": 0.001, "mark_price": None},
    {"funding_rate": 0.001, "mark_price": 0},
    {"funding_rate": float("nan"), "mark_price": 100},
    {"funding_rate": 0.001, "mark_price": float("inf")},
])
def test_funding_quote_rejects_missing_or_invalid_mark_and_rate(row):
    with pytest.raises(ValueError):
        _funding_quote_from_rows([row], side="LONG")


def test_empty_funding_interval_has_zero_quote_without_fabricating_observation():
    assert _funding_quote_from_rows([], side="LONG") == 0.0


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_entry_and_exit_cost_attribution_reconciles_to_total(side):
    entry, exit_price, risk, fee, slip = 100.0, 103.0, 1.5, 0.0005, 0.0002
    sign_entry = 1 if side == "LONG" else -1
    entry_fill = entry * (1 + sign_entry * slip)
    exit_fill = exit_price * (1 - sign_entry * slip)
    components = _simulation_return_components(
        entry_price=entry, exit_price=exit_price,
        entry_fill=entry_fill, exit_fill=exit_fill,
        side=side, risk_per_unit=risk, fee_rate=fee, funding_quote=0.0,
    )
    entry_fee_r = entry_fill * fee / risk
    exit_fee_r = exit_fill * fee / risk
    entry_slippage_r = abs(entry_fill - entry) / risk
    exit_slippage_r = abs(exit_fill - exit_price) / risk
    assert components["fees_r"] == pytest.approx(entry_fee_r + exit_fee_r)
    assert components["slippage_r"] == pytest.approx(entry_slippage_r + exit_slippage_r)
    assert components["net_r"] == pytest.approx(
        components["gross_r"] - entry_fee_r - exit_fee_r
        - entry_slippage_r - exit_slippage_r - components["funding_r"]
    )
