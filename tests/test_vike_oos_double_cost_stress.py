import csv
import hashlib
import json
from pathlib import Path

import pytest

from scripts.vike_oos_double_cost_stress import EvidenceError, build_evidence, sha256_file, _load_dataset

FIELDS = ["event_key", "signal_time_ms", "feature_available_time_ms", "matured_at_ms", "training_eligible", "symbol", "side",
          "gross_r", "fees_r", "slippage_r", "funding_r", "net_r"]


@pytest.fixture
def evidence_files(tmp_path):
    dataset = tmp_path / "dataset.csv"
    rows = []
    for bucket in range(100):
        for selected, net in ((True, 0.10), (False, -0.02)):
            index = bucket * 2 + (1 if selected else 2)
            rows.append({
                "event_key": f"BTCUSDT|LONG|{index}",
                "signal_time_ms": str(1700000000000 + bucket * 900000),
                "feature_available_time_ms": str(1700000000000 + bucket * 900000),
                "matured_at_ms": str(1700000000000 + bucket * 900000 + 1),
                "training_eligible": "1", "symbol": "BTCUSDT", "side": "LONG",
                "gross_r": str(net + 0.025), "fees_r": "0.01", "slippage_r": "0.01",
                "funding_r": "0.005", "net_r": str(net),
            })
    with dataset.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    events = []
    for row in rows:
        selected = int(row["event_key"].rsplit("|", 1)[1]) % 2 == 1
        events.append({
            "event_key": row["event_key"], "symbol": row["symbol"], "side": row["side"],
            "signal_time_ms": int(row["signal_time_ms"]),
            **{name: float(row[name]) for name in ("gross_r", "fees_r", "slippage_r", "funding_r", "net_r")},
            "selected": selected,
        })
    report = {
        "verdict": "GROUPED_RESEARCH_REPORT_ONLY",
        "development_cutoff_utc": "2026-05-01T00:00:00Z",
        "locked_holdout_read": False,
        "forward_paper_data_used_for_training": False,
        "dataset_integrity": {"dataset_sha256": sha256_file(dataset), "dataset_row_count": len(rows)},
        "groups": [{"symbol": "BTCUSDT", "side": "LONG", "fold_reports": [
            {"fold": 1, "verdict": "EVALUATED", "oos_count": len(events), "oos_events": events}
        ]}],
    }
    report_path = tmp_path / "research.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    return dataset, report_path, rows, report


def test_builds_exact_2x_fee_slippage_evidence_and_preserves_funding(evidence_files):
    dataset, report_path, rows, _ = evidence_files
    result = build_evidence(dataset, report_path)
    assert result["verdict"] == "PASS"
    assert result["dataset_sha256"] == sha256_file(dataset)
    assert result["event_count"] == 200
    assert result["temporal_bucket_count"] == 100
    assert result["temporal_independent_block_count"] >= 20  # legacy contract field
    assert result["temporal_non_overlapping_block_equivalents"] == result["temporal_independent_block_count"]
    assert result["temporal_block_independence_established"] is False
    assert result["temporal_invalid_bootstrap_draw_count"] == 0
    assert result["selected_net_expectancy_ci_95_lower_r"] > 0
    assert result["uplift_ci_95_lower_r_2x"] > 0
    assert result["fees_and_slippage_both_multiplied"] is True
    assert result["funding_multiplied"] is False
    # First event: .125 - .020 - .020 - .005 = .080; funding is not doubled.
    assert result["events"][0]["net_r_2x"] == pytest.approx(0.08)
    assert result["approval"] == "NOT_APPROVED_RESEARCH_ONLY"


def test_rejects_dataset_digest_mismatch(evidence_files):
    dataset, report_path, _, report = evidence_files
    report["dataset_integrity"]["dataset_sha256"] = "0" * 64
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(EvidenceError, match="dataset SHA-256"):
        build_evidence(dataset, report_path)


@pytest.mark.parametrize("bad_value", [None, 0, 1, "true", "false"])
def test_rejects_non_boolean_selected(evidence_files, bad_value):
    dataset, report_path, _, report = evidence_files
    report["groups"][0]["fold_reports"][0]["oos_events"][0]["selected"] = bad_value
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(EvidenceError, match="explicit Boolean"):
        build_evidence(dataset, report_path)


def test_rejects_non_finite_dataset_accounting(evidence_files):
    dataset, report_path, rows, _ = evidence_files
    rows[0]["fees_r"] = "NaN"
    with dataset.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises(EvidenceError, match="finite number"):
        build_evidence(dataset, report_path)


def test_rejects_non_finite_oos_accounting(evidence_files):
    dataset, report_path, _, report = evidence_files
    report["groups"][0]["fold_reports"][0]["oos_events"][0]["gross_r"] = float("inf")
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(EvidenceError, match="finite number"):
        build_evidence(dataset, report_path)


def test_rejects_duplicate_oos_event_key(evidence_files):
    dataset, report_path, _, report = evidence_files
    events = report["groups"][0]["fold_reports"][0]["oos_events"]
    events[1]["event_key"] = events[0]["event_key"]
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(EvidenceError, match="duplicated"):
        build_evidence(dataset, report_path)


def test_rejects_fold_event_count_mismatch(evidence_files):
    dataset, report_path, _, report = evidence_files
    report["groups"][0]["fold_reports"][0]["oos_count"] = 99
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(EvidenceError, match="OOS count"):
        build_evidence(dataset, report_path)


def test_rejects_holdout_or_forward_data_flag(evidence_files):
    dataset, report_path, _, report = evidence_files
    report["locked_holdout_read"] = True
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(EvidenceError, match="holdout/forward-data exclusion"):
        build_evidence(dataset, report_path)


def test_rejects_oos_component_mismatch(evidence_files):
    dataset, report_path, _, report = evidence_files
    report["groups"][0]["fold_reports"][0]["oos_events"][0]["fees_r"] += 0.001
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(EvidenceError, match="component mismatch"):
        build_evidence(dataset, report_path)


def test_rejects_no_selected_oos_events(evidence_files):
    dataset, report_path, _, report = evidence_files
    for event in report["groups"][0]["fold_reports"][0]["oos_events"]:
        event["selected"] = False
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(EvidenceError, match="no selected OOS events"):
        build_evidence(dataset, report_path)


def test_rejects_event_assigned_to_wrong_group_symbol(evidence_files):
    dataset, report_path, _, report = evidence_files
    report["groups"][0]["symbol"] = "ETHUSDT"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(EvidenceError, match="group identity mismatch.*symbol"):
        build_evidence(dataset, report_path)


def test_rejects_event_assigned_to_wrong_group_side(evidence_files):
    dataset, report_path, _, report = evidence_files
    report["groups"][0]["side"] = "SHORT"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(EvidenceError, match="group identity mismatch.*side"):
        build_evidence(dataset, report_path)


def _rewrite_dataset_rows(dataset, rows):
    with dataset.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def test_rejects_dataset_row_exactly_at_development_cutoff(evidence_files):
    dataset, report_path, rows, _ = evidence_files
    rows[0]["signal_time_ms"] = "1777593600000"
    _rewrite_dataset_rows(dataset, rows)

    with pytest.raises(EvidenceError, match="Holdout/post-cutoff.*BTCUSDT\\|LONG\\|1"):
        build_evidence(dataset, report_path)


def test_rejects_dataset_row_after_development_cutoff(evidence_files):
    dataset, report_path, rows, _ = evidence_files
    rows[0]["signal_time_ms"] = "1777593600001"
    _rewrite_dataset_rows(dataset, rows)

    with pytest.raises(EvidenceError, match="Holdout/post-cutoff.*BTCUSDT\\|LONG\\|1"):
        build_evidence(dataset, report_path)


def test_rejects_ineligible_dataset_row_at_development_cutoff(evidence_files):
    dataset, report_path, rows, _ = evidence_files
    rows[0]["signal_time_ms"] = "1777593600000"
    rows[0]["training_eligible"] = "0"
    _rewrite_dataset_rows(dataset, rows)

    with pytest.raises(EvidenceError, match="Holdout/post-cutoff.*BTCUSDT\\|LONG\\|1"):
        build_evidence(dataset, report_path)


@pytest.mark.parametrize("timestamp_field", ["feature_available_time_ms", "matured_at_ms"])
def test_rejects_holdout_timestamp_fields_at_cutoff(evidence_files, timestamp_field):
    dataset, _, rows, _ = evidence_files
    rows[0][timestamp_field] = "1777593600000"
    with dataset.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises(EvidenceError, match=rf"Holdout/post-cutoff.*{timestamp_field}"):
        _load_dataset(dataset)


def test_rejects_holdout_timestamps_even_when_training_ineligible(evidence_files):
    dataset, _, rows, _ = evidence_files
    rows[0]["training_eligible"] = "0"
    rows[0]["matured_at_ms"] = "1777593600000"
    with dataset.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises(EvidenceError, match=r"Holdout/post-cutoff.*matured_at_ms"):
        _load_dataset(dataset)
