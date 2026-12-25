import csv
import hashlib
import json

import pytest

from scripts.vike_cost_regime_audit import AuditError, load_rows, run_audit, sha256_file


def make_csv(path, **overrides):
    fields = ["event_key", "source_exchange", "market_scope", "symbol", "side",
              "signal_time_ms", "feature_available_time_ms", "entry_time_ms", "exit_time_ms",
              "matured_at_ms", "funding_events_applied", "funding_event_keys",
              "training_eligible", "gross_r", "fees_r", "slippage_r", "funding_r", "net_r"]
    row = {"event_key": "e1", "source_exchange": "binance_usdm",
           "market_scope": "BINANCE_USDM_PERPETUAL", "symbol": "BTCUSDT", "side": "LONG",
           "signal_time_ms": "1700000000000", "feature_available_time_ms": "1700000000000",
           "entry_time_ms": "1700000000000", "exit_time_ms": "1700000900000",
           "matured_at_ms": "1700000900000", "funding_events_applied": "1",
           "funding_event_keys": '["funding-1"]', "training_eligible": "1",
           "gross_r": "0.5", "fees_r": "0.05", "slippage_r": "0.02",
           "funding_r": "0.01", "net_r": "0.42"}
    row.update(overrides)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerow(row)


def make_funding_stream(path, **overrides):
    fields = ["funding_event_key", "source_exchange", "market_scope", "symbol", "funding_time_ms", "funding_rate"]
    row = {"funding_event_key": "funding-1", "source_exchange": "binance_usdm",
           "market_scope": "BINANCE_USDM_PERPETUAL", "symbol": "BTCUSDT",
           "funding_time_ms": "1700000450000", "funding_rate": "0.0001"}
    row.update(overrides)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerow(row)


def make_attestation(path, dataset_sha, funding_stream_sha, **overrides):
    data = {"dataset_sha256": dataset_sha, "funding_stream_sha256": funding_stream_sha,
            "source_stream_records": 1, "source_exchange": "binance_usdm",
            "market_scope": "BINANCE_USDM_PERPETUAL", "verdict": "VERIFIED",
            "expected_records": 1, "observed_records": 1, "missing_records": 0}
    data.update(overrides)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize("overrides,reason", [
    ({"source_exchange": "bybit_linear"}, "SOURCE_EXCHANGE"),
    ({"market_scope": "BYBIT_LINEAR_PERPETUAL"}, "MARKET_SCOPE"),
    ({"signal_time_ms": "1777593600000", "training_eligible": "0"}, "LOCKED_HOLDOUT"),
    ({"feature_available_time_ms": "1777593600000", "training_eligible": "0"}, "LOCKED_HOLDOUT"),
    ({"matured_at_ms": "1777593600000", "training_eligible": "0"}, "LOCKED_HOLDOUT"),
    ({"feature_available_time_ms": "1700000000001"}, "FEATURE_TIME_LEAKAGE"),
    ({"net_r": "0.1"}, "ACCOUNTING"),
])
def test_audit_rejects_wrong_identity_leakage_and_holdout(tmp_path, overrides, reason):
    path = tmp_path / "input.csv"
    make_csv(path, **overrides)
    with pytest.raises(AuditError, match=reason):
        load_rows(path)


def test_funding_attestation_must_bind_exact_dataset_and_complete_coverage(tmp_path):
    path = tmp_path / "input.csv"
    make_csv(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    stream = tmp_path / "funding.csv"
    make_funding_stream(stream)
    attestation = tmp_path / "funding.json"
    make_attestation(attestation, digest, sha256_file(stream), missing_records=1)
    with pytest.raises(AuditError, match="FUNDING_COVERAGE_INCOMPLETE"):
        run_audit(path, attestation, stream, tmp_path / "out")


def test_verified_funding_attestation_allows_diagnostic_only_audit(tmp_path):
    path = tmp_path / "input.csv"
    make_csv(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    stream = tmp_path / "funding.csv"
    make_funding_stream(stream)
    attestation = tmp_path / "funding.json"
    make_attestation(attestation, digest, sha256_file(stream))
    report = run_audit(path, attestation, stream, tmp_path / "out")
    assert report["verdict"] == "DIAGNOSTIC_ONLY_NOT_MODEL_APPROVAL"
    assert report["database_accessed"] is False
    assert report["production_mutation"] is False

def test_row_level_funding_event_must_match_actual_stream(tmp_path):
    path = tmp_path / "input.csv"
    make_csv(path)
    stream = tmp_path / "funding.csv"
    make_funding_stream(stream, funding_time_ms="1700000950000")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    attestation = tmp_path / "funding.json"
    make_attestation(attestation, digest, sha256_file(stream))
    with pytest.raises(AuditError, match="FUNDING_ROW_STREAM_RECONCILIATION_MISMATCH"):
        run_audit(path, attestation, stream, tmp_path / "out")


def test_funding_attestation_without_stream_hash_is_rejected(tmp_path):
    path = tmp_path / "input.csv"
    make_csv(path)
    stream = tmp_path / "funding.csv"
    make_funding_stream(stream)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    attestation = tmp_path / "funding.json"
    make_attestation(attestation, digest, "f" * 64)
    with pytest.raises(AuditError, match="FUNDING_ATTESTATION_STREAM_HASH_MISMATCH"):
        run_audit(path, attestation, stream, tmp_path / "out")
