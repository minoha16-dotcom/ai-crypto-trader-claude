import csv

import pytest

from scripts.vike_lr_walk_forward import CUTOFF_MS, MAX_HORIZON_MS, ResearchInputError, dataset_integrity, load_rows, evaluate_group
from backend.ml_shadow import RAW_FEATURE_NAMES, FEATURE_NAMES


def write_dataset(path, rows):
    fields = ["event_key", "signal_time_ms", "feature_available_time_ms", "matured_at_ms",
              "training_eligible", "side", "symbol", "label",
              "gross_r", "fees_r", "slippage_r", "funding_r", "net_r", *RAW_FEATURE_NAMES]
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for item in rows:
            row = {name: "0.1" for name in fields}
            row.update({"event_key": f"event-{len(list(path.parent.glob('*.csv')))}-{item.get('event_key', 'x')}-{len(item)}",
                        "signal_time_ms": "1000", "feature_available_time_ms": "1000",
                        "matured_at_ms": "2000", "training_eligible": "1",
                        "side": "LONG", "symbol": "BTCUSDT", "label": "1",
                        "gross_r": "0.28", "fees_r": "0.04", "slippage_r": "0.03",
                        "funding_r": "0.01", "net_r": "0.2",
                        "atr_pct": "0.01", "donchian_width_pct": "0.02",
                        "volume_ratio": "1", "rsi14": "0.5"})
            row.update(item)
            writer.writerow(row)


def test_missing_and_invalid_maturity_are_excluded_and_counted(tmp_path):
    path = tmp_path / "labels.csv"
    write_dataset(path, [{"event_key": "e1", "matured_at_ms": ""}, {"event_key": "e2", "matured_at_ms": "bad"}])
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
    write_dataset(path, [{"event_key": "e1", "signal_time_ms": str(CUTOFF_MS), "training_eligible": "0",
                          "matured_at_ms": ""}])
    with pytest.raises(ValueError, match="locked holdout"):
        load_rows(path, {})


def test_holdout_maturity_is_rejected_even_when_training_ineligible(tmp_path):
    path = tmp_path / "labels.csv"
    write_dataset(path, [{"event_key": "e1", "training_eligible": "0", "matured_at_ms": str(CUTOFF_MS)}])
    with pytest.raises(ValueError, match="locked holdout"):
        load_rows(path, {})

def test_invalid_signal_timestamp_fails_closed_with_structured_code(tmp_path):
    path = tmp_path / "labels.csv"
    write_dataset(path, [{"event_key": "e1", "signal_time_ms": "not-a-timestamp"}])
    with pytest.raises(ResearchInputError, match="INVALID_OR_MISSING_SIGNAL_OR_FEATURE_TIMESTAMP") as error:
        dataset_integrity(path)
    assert error.value.audit == {
        "verdict": "REJECTED_INPUT_INTEGRITY",
        "error_code": "INVALID_OR_MISSING_SIGNAL_OR_FEATURE_TIMESTAMP",
        "row_number": 2, "field": "signal_time_ms",
    }


def test_event_identity_and_full_accounting_are_required(tmp_path):
    path = tmp_path / "labels.csv"
    write_dataset(path, [{"event_key": "e1"}])
    text = path.read_text(encoding="utf-8")
    text = text.replace("event_key,", "")
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="Missing required columns"):
        load_rows(path, {})


def test_walk_forward_enforces_48_bar_training_purge_and_oos_maturity_embargo():
    start = 1_700_000_000_000
    rows = []
    for i in range(600):
        signal = start + i * 15 * 60 * 1000
        rows.append({
            "event_key": f"e-{i}", "symbol": "BTCUSDT", "side": "LONG",
            "signal_time_ms": signal, "matured_at_ms": signal + MAX_HORIZON_MS,
            "features": {name: float((i % 11) / 10.0) for name in FEATURE_NAMES},
            "label": i % 2, "net_r": 0.1 if i % 2 else -0.05,
            "gross_r": 0.2, "fees_r": 0.04, "slippage_r": 0.03, "funding_r": 0.01,
        })
    report = evaluate_group(rows, "BTCUSDT", "LONG")
    assert report["folds_valid"] == 3
    evaluated = [fold for fold in report["fold_reports"] if fold["verdict"] == "EVALUATED"]
    assert len(evaluated) == 3
    for fold in evaluated:
        assert fold["purge_embargo_ms"] == 48 * 15 * 60 * 1000
        assert fold["train_max_matured_at_ms"] < fold["oos_min_signal_time_ms"]
        if fold["next_oos_start_time_ms"] is not None:
            assert fold["oos_max_matured_at_ms"] < fold["next_oos_start_time_ms"]
        assert fold["oos_count"] >= 30
