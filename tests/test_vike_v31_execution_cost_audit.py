import csv
import json
from pathlib import Path

import pytest

from scripts import vike_v31_execution_cost_audit as audit


def test_cost_summary_reports_tail_and_fee_dominance():
    rows = [
        {"fee_r": .1, "gross_r": -.2, "net_r": -.3},
        {"fee_r": .3, "gross_r": .1, "net_r": -.2},
        {"fee_r": .2, "gross_r": .4, "net_r": .2},
    ]
    result = audit.cost_summary(rows)
    assert result["trade_count"] == 3
    assert result["mean_fee_r"] == pytest.approx(.2)
    assert result["max_fee_r"] == pytest.approx(.3)
    assert result["fee_exceeds_abs_gross_count"] == 1
    assert result["fee_r_p99"] <= result["max_fee_r"]


def test_cost_summary_handles_zero_gross_without_division_error():
    rows = [{"fee_r": .1, "gross_r": 0.0, "net_r": -.1}]
    result = audit.cost_summary(rows)
    assert result["mean_fee_to_abs_gross_ratio"] is None
    assert result["fee_exceeds_abs_gross_count"] == 1


def test_quantile_interpolates():
    assert audit.quantile([0.0, 10.0], .9) == pytest.approx(9.0)


def test_quantile_empty_is_nan():
    assert audit.quantile([], .5) != audit.quantile([], .5)
