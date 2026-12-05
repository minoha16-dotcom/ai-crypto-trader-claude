import csv
import hashlib
import json
from pathlib import Path

import pytest

from scripts import vike_v31_automated_strategy_research_phase0 as phase0


def make_row(**overrides):
    signal = 1698815699999
    entry = signal + 1
    exit_time = entry + 3 * phase0.BAR_MS - 1
    atr = 10.0
    gross = -1.0
    entry_fee = 0.5
    exit_fee = 0.5
    funding = 0.1
    net = (gross - entry_fee - exit_fee + funding) / (1.5 * atr)
    row = {
        "symbol": "BTCUSDT", "signal_time_ms": str(signal),
        "feature_available_time_ms": str(signal),
        "htf_1h_close_time_ms": str(signal),
        "htf_4h_close_time_ms": str(signal),
        "entry_time_ms": str(entry), "side": "LONG", "atr": str(atr),
        "overlap_status": "ELIGIBLE_NON_OVERLAPPING",
        "label_status": "LABELED_FUNDING_AWARE", "label_reason": "",
        "label": "0", "net_r": str(net), "exit_time_ms": str(exit_time),
        "exit_reason": "stop_loss", "entry_fill": "100", "exit_fill": "99",
        "stop_price": "98", "target_price": "103",
        "gross_pnl_per_unit": str(gross),
        "entry_fee_per_unit": str(entry_fee),
        "exit_fee_per_unit": str(exit_fee),
        "funding_cashflow_per_unit": str(funding),
        "funding_events_applied": "1",
        "atr_pct": "0.01", "donchian_width_pct": "0.02",
        "volume_ratio": "1.2", "channel_position": "0.3",
    }
    row.update({key: str(value) for key, value in overrides.items()})
    return row


def write_csv(path: Path, rows):
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def write_bundle(tmp_path, rows):
    labels = tmp_path / "labels.csv"
    write_csv(labels, rows)
    digest = hashlib.sha256(labels.read_bytes()).hexdigest()
    source_hashes = [{"path": "archive.csv", "sha256": "a" * 64}]
    report = {
        "run_id": "20261125T085718Z",
        "label_scope": phase0.SCOPE,
        "timeframe": "15m",
        "funding_local_csv_hashes_match": True,
        "funding_attestation_status": "VERIFIED_HASH_MATCH_ONLY",
        "funding_completeness_status": "HASH_ATTESTED_ONLY_RETRIEVAL_PROVENANCE_NOT_INDEPENDENTLY_VERIFIED",
        "source_file_hashes": source_hashes,
        "locked_holdout_accessed": False,
        "raw_data_mutated": False,
        "model_training_started": False,
        "event_count": len(rows),
        "labeled_event_count": sum(r["label_status"] == "LABELED_FUNDING_AWARE" for r in rows),
        "labels_csv_sha256": digest,
    }
    manifest = {
        "run_id": report["run_id"], "label_scope": phase0.SCOPE,
        "funding_attestation_sha256": "b" * 64,
        "source_file_hashes": source_hashes,
        "locked_holdout_accessed": False, "raw_data_mutated": False,
        "model_training_started": False, "labels_csv_sha256": digest,
    }
    (tmp_path / "research_report.json").write_text(json.dumps(report), encoding="utf-8")
    (tmp_path / "dataset_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return labels, report


def test_valid_bundle_and_accounting(tmp_path):
    labels, report = write_bundle(tmp_path, [make_row()])
    checked_report, _, hashes = phase0.validate_bundle(labels)
    rows, skipped = phase0.load_rows(labels, checked_report)
    assert hashes["labels_csv_sha256"] == hashlib.sha256(labels.read_bytes()).hexdigest()
    assert skipped == 0
    assert len(rows) == 1
    assert rows[0]["gross_r"] == pytest.approx(-1 / 15)
    assert rows[0]["fee_r"] == pytest.approx(1 / 15)
    assert rows[0]["funding_r"] == pytest.approx(.1 / 15)
    assert rows[0]["net_r"] == pytest.approx(-1.9 / 15)


def test_non_funding_aware_rows_are_skipped(tmp_path):
    excluded = make_row(label_status="EXCLUDED")
    labels, _ = write_bundle(tmp_path, [make_row(), excluded])
    report = phase0.read_json(labels.parent / "research_report.json")
    rows, skipped = phase0.load_rows(labels, report)
    assert len(rows) == 1
    assert skipped == 1


def test_rejects_accounting_mismatch(tmp_path):
    labels, report = write_bundle(tmp_path, [make_row(net_r="0.25")])
    with pytest.raises(ValueError, match="accounting mismatch"):
        phase0.load_rows(labels, report)


def test_rejects_future_feature_time(tmp_path):
    labels, report = write_bundle(tmp_path, [make_row(feature_available_time_ms=1698815700000)])
    with pytest.raises(ValueError, match="future feature/HTF"):
        phase0.load_rows(labels, report)


def test_rejects_holdout_entry(tmp_path):
    labels, report = write_bundle(tmp_path, [make_row(entry_time_ms=phase0.DEV_END_MS)])
    with pytest.raises(ValueError, match="outside frozen development"):
        phase0.load_rows(labels, report)


def test_rejects_duplicate_event_key(tmp_path):
    labels, report = write_bundle(tmp_path, [make_row(), make_row()])
    report["event_count"] = 2
    report["labeled_event_count"] = 2
    with pytest.raises(ValueError, match="duplicate event key"):
        phase0.load_rows(labels, report)


def test_rejects_unclosed_15m_signal(tmp_path):
    labels, report = write_bundle(tmp_path, [make_row(signal_time_ms=1698815700000)])
    with pytest.raises(ValueError, match="closed 15m"):
        phase0.load_rows(labels, report)


def test_rejects_sidecar_scope_mismatch(tmp_path):
    labels, _ = write_bundle(tmp_path, [make_row()])
    manifest_path = tmp_path / "dataset_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["label_scope"] = "PRICE_ONLY"
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="required funding-aware scope"):
        phase0.validate_bundle(labels)


def test_rejects_source_hash_mismatch(tmp_path):
    labels, _ = write_bundle(tmp_path, [make_row()])
    manifest_path = tmp_path / "dataset_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["source_file_hashes"] = []
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="source_file_hashes mismatch"):
        phase0.validate_bundle(labels)


def test_summary_and_outliers_are_descriptive_only():
    rows = [
        {"net_r": -1.0, "gross_r": -.5, "fee_r": .5, "funding_r": 0.0, "holding_bars": 2},
        {"net_r": 1.0, "gross_r": 1.5, "fee_r": .5, "funding_r": 0.0, "holding_bars": 4},
    ]
    summary = phase0.summarize(rows)
    assert summary["trade_count"] == 2
    assert summary["mean_net_r"] == pytest.approx(0.0)
    assert summary["win_rate"] == pytest.approx(0.5)


def test_outlier_export_never_clips_or_excludes():
    row = {
        "symbol": "BTCUSDT", "side": "SHORT", "signal_time_ms": 1,
        "month": "2024-01", "gross_r": -4.0, "fee_r": .1,
        "funding_r": 0.0, "net_r": -4.1, "exit_reason": "stop_loss",
        "holding_bars": 1, "atr_pct": .06, "donchian_width_pct": .25,
        "volume_ratio": 60.0, "channel_position": 4.0,
    }
    result = phase0.outlier_rows([row])[0]
    assert result["auto_clipped"] is False
    assert result["auto_excluded"] is False
    assert "ABS_NET_R_GE_3" in result["review_flags"]
