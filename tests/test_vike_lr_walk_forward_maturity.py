import csv

import pytest

from scripts.vike_lr_walk_forward import CUTOFF_MS, dataset_integrity, load_rows
from backend.ml_shadow import RAW_FEATURE_NAMES


def write_dataset(path, rows):
    fields = ["signal_time_ms", "feature_available_time_ms", "matured_at_ms",
              "training_eligible", "side", "symbol", "label", "net_r", *RAW_FEATURE_NAMES]
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for item in rows:
            row = {name: "0.1" for name in fields}
            row.update({"signal_time_ms": "1000", "feature_available_time_ms": "1000",
                        "matured_at_ms": "2000", "training_eligible": "1",
                        "side": "LONG", "symbol": "BTCUSDT", "label": "1", "net_r": "0.2",
                        "atr_pct": "0.01", "donchian_width_pct": "0.02",
                        "volume_ratio": "1", "rsi14": "0.5"})
            row.update(item)
            writer.writerow(row)


def test_missing_and_invalid_maturity_are_excluded_and_counted(tmp_path):
    path = tmp_path / "labels.csv"
    write_dataset(path, [{"matured_at_ms": ""}, {"matured_at_ms": "bad"}])
    audit = {}
    assert load_rows(path, audit) == []
    assert audit["input_rows"] == 2
    assert audit["excluded_missing_maturity_rows"] == 1
    assert audit["excluded_invalid_maturity_rows"] == 1
    integrity = dataset_integrity(path)
    assert integrity["excluded_missing_maturity_rows"] == 1
    assert integrity["excluded_invalid_maturity_rows"] == 1


def test_holdout_signal_is_rejected_even_when_training_ineligible_and_maturity_missing(tmp_path):
    path = tmp_path / "labels.csv"
    write_dataset(path, [{"signal_time_ms": str(CUTOFF_MS), "training_eligible": "0",
                          "matured_at_ms": ""}])
    with pytest.raises(ValueError, match="locked holdout"):
        load_rows(path, {})


def test_holdout_maturity_is_rejected_even_when_training_ineligible(tmp_path):
    path = tmp_path / "labels.csv"
    write_dataset(path, [{"training_eligible": "0", "matured_at_ms": str(CUTOFF_MS)}])
    with pytest.raises(ValueError, match="locked holdout"):
        load_rows(path, {})
