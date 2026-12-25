import csv
import hashlib
import json

import pytest

from scripts.vike_cost_regime_audit import AuditError, load_rows, run_audit


def make_csv(path, **overrides):
    fields = ["event_key", "source_exchange", "market_scope", "symbol", "side",
              "signal_time_ms", "feature_available_time_ms", "matured_at_ms",
              "training_eligible", "gross_r", "fees_r", "slippage_r", "funding_r", "net_r"]
    row = {"event_key": "e1", "source_exchange": "binance_usdm",
           "market_scope": "BINANCE_USDM_PERPETUAL", "symbol": "BTCUSDT", "side": "LONG",
           "signal_time_ms": "1700000000000", "feature_available_time_ms": "1700000000000",
           "matured_at_ms": "1700000900000", "training_eligible": "1",
           "gross_r": "0.5", "fees_r": "0.05", "slippage_r": "0.02",
           "funding_r": "0.01", "net_r": "0.42"}
    row.update(overrides)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerow(row)


def make_attestation(path, dataset_sha, **overrides):
    data = {"dataset_sha256": dataset_sha, "source_exchange": "binance_usdm",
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
    attestation = tmp_path / "funding.json"
    make_attestation(attestation, digest, missing_records=1)
    with pytest.raises(AuditError, match="FUNDING_COVERAGE_INCOMPLETE"):
        run_audit(path, attestation, tmp_path / "out")


def test_verified_funding_attestation_allows_diagnostic_only_audit(tmp_path):
    path = tmp_path / "input.csv"
    make_csv(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    attestation = tmp_path / "funding.json"
    make_attestation(attestation, digest)
    report = run_audit(path, attestation, tmp_path / "out")
    assert report["verdict"] == "DIAGNOSTIC_ONLY_NOT_MODEL_APPROVAL"
    assert report["database_accessed"] is False
    assert report["production_mutation"] is False
