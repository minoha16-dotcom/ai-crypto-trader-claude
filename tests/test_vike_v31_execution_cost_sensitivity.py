from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from scripts.vike_v31_execution_cost_sensitivity import (
    BAR_MS,
    DEV_START_MS,
    HOLDOUT_START_MS,
    _assert_local_uri,
    build_report,
    load_and_decompose,
)


def _write_labels(path: Path, rows: list[dict] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if rows is None:
        signal = DEV_START_MS + BAR_MS - 1
        rows = [
            {
                "symbol": "BTCUSDT", "side": "LONG",
                "signal_time_ms": signal, "entry_time_ms": signal + 1,
                "exit_time_ms": signal + BAR_MS,
                "label_status": "LABELED_FUNDING_AWARE",
                "gross_pnl_per_unit": 30, "entry_fee_per_unit": 5,
                "exit_fee_per_unit": 5, "funding_cashflow_per_unit": 1.5,
                "atr": 100, "net_r": (30 - 10 + 1.5) / 150,
                "exit_reason": "time_exit",
            },
            {
                "symbol": "ETHUSDT", "side": "SHORT",
                "signal_time_ms": signal + BAR_MS, "entry_time_ms": signal + BAR_MS + 1,
                "exit_time_ms": signal + 2 * BAR_MS,
                "label_status": "LABELED_FUNDING_AWARE",
                "gross_pnl_per_unit": -15, "entry_fee_per_unit": 4,
                "exit_fee_per_unit": 4, "funding_cashflow_per_unit": -1,
                "atr": 100, "net_r": (-15 - 8 - 1) / 150,
                "exit_reason": "stop_loss",
            },
            {
                "symbol": "BNBUSDT", "side": "LONG",
                "signal_time_ms": signal + 2 * BAR_MS, "entry_time_ms": signal + 2 * BAR_MS + 1,
                "exit_time_ms": signal + 3 * BAR_MS,
                "label_status": "EXCLUDED",
                "gross_pnl_per_unit": 0, "entry_fee_per_unit": 0,
                "exit_fee_per_unit": 0, "funding_cashflow_per_unit": 0,
                "atr": 100, "net_r": 0, "exit_reason": "excluded",
            },
        ]
    # Match the real source CSV: label_scope is attested by sibling JSON files,
    # not duplicated as a per-row CSV field.
    for row in rows:
        row.pop("label_scope", None)
    fields = list(rows[0])
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

    source_hashes = [{"symbol": "BTCUSDT", "month": "2023-11",
                      "stream": "trade_15m", "sha256": "a" * 64, "bytes": 123}]
    report = {
        "run_id": "fixture-run-001",
        "label_scope": "FUNDING_AWARE_PRICE_ONLY_NO_MARGIN_OR_LIQUIDATION",
        "timeframe": "15m",
        "locked_holdout_months_accessed": False,
        "raw_data_mutated": False,
        "model_training_started": False,
        "funding_local_csv_hashes_match": True,
        "funding_attestation_status": "VERIFIED_HASH_MATCH_ONLY",
        "funding_completeness_status": "HASH_ATTESTED_ONLY_RETRIEVAL_PROVENANCE_NOT_INDEPENDENTLY_VERIFIED",
        "event_count": len(rows),
        "labeled_event_count": sum(r["label_status"] == "LABELED_FUNDING_AWARE" for r in rows),
        "source_file_hashes": source_hashes,
    }
    manifest = {
        "run_id": "fixture-run-001",
        "label_scope": "FUNDING_AWARE_PRICE_ONLY_NO_MARGIN_OR_LIQUIDATION",
        "locked_holdout_accessed": False,
        "raw_data_mutated": False,
        "model_training_started": False,
        "funding_attestation_sha256": "b" * 64,
        "source_file_hashes": source_hashes,
    }
    (path.parent / "research_report.json").write_text(json.dumps(report), encoding="utf-8")
    (path.parent / "dataset_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return path


def test_decomposes_funding_aware_rows_and_skips_excluded(tmp_path: Path):
    rows, metadata = load_and_decompose(_write_labels(tmp_path / "labels.csv"))
    assert len(rows) == 2
    assert metadata["rows_skipped_non_funding_aware"] == 1
    assert rows[0]["gross_r"] == pytest.approx(0.2)
    assert rows[0]["fee_r"] == pytest.approx(10 / 150)
    assert rows[0]["funding_r"] == pytest.approx(0.01)
    assert rows[0]["net_r"] == pytest.approx(0.14333333333333334)


def test_fee_stress_changes_fees_only_and_holds_funding_fixed(tmp_path: Path):
    rows, metadata = load_and_decompose(_write_labels(tmp_path / "labels.csv"))
    report, summaries = build_report(rows, metadata)
    overall = {r["cost_multiplier"]: r for r in summaries if r["dimension"] == "overall"}
    assert overall[1.0]["mean_net_r"] == pytest.approx(report["overall"]["baseline_mean_net_r"])
    assert overall[2.0]["mean_net_r"] < overall[1.0]["mean_net_r"]
    assert overall[2.0]["mean_funding_r"] == pytest.approx(overall[1.0]["mean_funding_r"])
    assert report["cost_method"]["slippage_treatment"].startswith("already embedded")


def test_rejects_net_r_decomposition_mismatch(tmp_path: Path):
    rows = [
        {
            "symbol": "BTCUSDT", "side": "LONG",
            "signal_time_ms": DEV_START_MS + BAR_MS - 1,
            "entry_time_ms": DEV_START_MS + BAR_MS,
            "exit_time_ms": DEV_START_MS + 2 * BAR_MS - 1,
            "label_status": "LABELED_FUNDING_AWARE",
            "gross_pnl_per_unit": 30, "entry_fee_per_unit": 5,
            "exit_fee_per_unit": 5, "funding_cashflow_per_unit": 1.5,
            "atr": 100, "net_r": 99, "exit_reason": "time_exit",
        }
    ]
    with pytest.raises(ValueError, match="decomposition mismatch"):
        load_and_decompose(_write_labels(tmp_path / "labels.csv", rows))


def test_rejects_signal_at_locked_holdout_boundary(tmp_path: Path):
    rows = [
        {
            "symbol": "BTCUSDT", "side": "LONG",
            "signal_time_ms": HOLDOUT_START_MS, "entry_time_ms": HOLDOUT_START_MS + 1,
            "exit_time_ms": HOLDOUT_START_MS + BAR_MS - 1,
            "label_status": "LABELED_FUNDING_AWARE",
            "gross_pnl_per_unit": 30, "entry_fee_per_unit": 5,
            "exit_fee_per_unit": 5, "funding_cashflow_per_unit": 1.5,
            "atr": 100, "net_r": (30 - 10 + 1.5) / 150,
            "exit_reason": "time_exit",
        }
    ]
    with pytest.raises(ValueError, match="frozen development window"):
        load_and_decompose(_write_labels(tmp_path / "labels.csv", rows))


def test_rejects_exit_into_locked_holdout(tmp_path: Path):
    rows = [
        {
            "symbol": "BTCUSDT", "side": "LONG",
            "signal_time_ms": HOLDOUT_START_MS - 1,
            "entry_time_ms": HOLDOUT_START_MS,
            "exit_time_ms": HOLDOUT_START_MS + BAR_MS - 1,
            "label_status": "LABELED_FUNDING_AWARE",
            "gross_pnl_per_unit": 30, "entry_fee_per_unit": 5,
            "exit_fee_per_unit": 5, "funding_cashflow_per_unit": 1.5,
            "atr": 100, "net_r": (30 - 10 + 1.5) / 150,
            "exit_reason": "time_exit",
        }
    ]
    with pytest.raises(ValueError, match="locked-holdout timestamp"):
        load_and_decompose(_write_labels(tmp_path / "labels.csv", rows))


def test_rejects_raw_staging_source(tmp_path: Path):
    path = _write_labels(tmp_path / "raw-staging" / "labels.csv")
    with pytest.raises(ValueError, match="raw-staging"):
        load_and_decompose(path)


def test_rejects_duplicate_event_keys(tmp_path: Path):
    path = _write_labels(tmp_path / "labels.csv")
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    path.write_text("\n".join(lines + [lines[1]]) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate funding-aware label key"):
        load_and_decompose(path)


def test_rejects_negative_fee(tmp_path: Path):
    path = _write_labels(tmp_path / "labels.csv")
    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    rows[0]["entry_fee_per_unit"] = "-1"
    with pytest.raises(ValueError, match="nonnegative"):
        load_and_decompose(_write_labels(tmp_path / "negative.csv", rows))


def test_group_reports_include_symbol_direction_month_and_exit_reason(tmp_path: Path):
    rows, metadata = load_and_decompose(_write_labels(tmp_path / "labels.csv"))
    _, summaries = build_report(rows, metadata)
    dimensions = {row["dimension"] for row in summaries}
    assert {
        "overall", "symbol", "symbol_direction", "month",
        "symbol_direction_month", "exit_reason",
    }.issubset(dimensions)


def test_mlflow_tracking_uri_is_loopback_only_by_default():
    _assert_local_uri("http://127.0.0.1:5000")
    _assert_local_uri("sqlite:///C:/Vike_Data/mlflow/vike-v31/mlflow.db")
    with pytest.raises(ValueError, match="must be local"):
        _assert_local_uri("https://mlflow.example.com")


def test_accepts_realistic_csv_without_label_scope_and_records_sidecar_hashes(tmp_path: Path):
    labels = _write_labels(tmp_path / "labels.csv")
    rows, metadata = load_and_decompose(labels)
    assert len(rows) == 2
    assert metadata["source_run_id"] == "fixture-run-001"
    assert metadata["source_label_scope"] == "FUNDING_AWARE_PRICE_ONLY_NO_MARGIN_OR_LIQUIDATION"
    assert metadata["source_file_hash_count"] == 1
    assert len(metadata["research_report_sha256"]) == 64
    assert len(metadata["dataset_manifest_sha256"]) == 64


def test_rejects_sidecar_run_id_mismatch(tmp_path: Path):
    labels = _write_labels(tmp_path / "labels.csv")
    path = labels.parent / "dataset_manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["run_id"] = "different-run"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="run_id mismatch"):
        load_and_decompose(labels)


def test_rejects_sidecar_label_scope_mismatch(tmp_path: Path):
    labels = _write_labels(tmp_path / "labels.csv")
    path = labels.parent / "dataset_manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["label_scope"] = "OTHER_SCOPE"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="label_scope mismatch"):
        load_and_decompose(labels)


def test_rejects_sidecar_event_count_mismatch(tmp_path: Path):
    labels = _write_labels(tmp_path / "labels.csv")
    path = labels.parent / "research_report.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["event_count"] += 1
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="event count does not match"):
        load_and_decompose(labels)


def test_rejects_sidecar_source_hash_mismatch(tmp_path: Path):
    labels = _write_labels(tmp_path / "labels.csv")
    path = labels.parent / "dataset_manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["source_file_hashes"][0]["sha256"] = "c" * 64
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="source_file_hashes mismatch"):
        load_and_decompose(labels)


def test_rejects_source_attestation_that_accessed_holdout(tmp_path: Path):
    labels = _write_labels(tmp_path / "labels.csv")
    path = labels.parent / "research_report.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["locked_holdout_months_accessed"] = True
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="safety flags must all be false"):
        load_and_decompose(labels)
