"""Read-only Binance cost/regime audit with source, cutoff, and funding gates."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

CUTOFF_MS = 1777593600000
EXPECTED_SOURCE = "binance_usdm"
EXPECTED_SCOPE = "BINANCE_USDM_PERPETUAL"


class AuditError(ValueError):
    pass


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def number(row, key):
    try:
        value = float(row[key])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise AuditError(f"{key}:MISSING_OR_INVALID") from exc
    if not math.isfinite(value):
        raise AuditError(f"{key}:NON_FINITE")
    return value


def verify_funding_attestation(path, dataset_sha256, funding_stream_sha256, stream_record_count):
    try:
        evidence = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuditError("FUNDING_ATTESTATION_UNREADABLE") from exc
    if not isinstance(evidence, dict):
        raise AuditError("FUNDING_ATTESTATION_INVALID")
    if evidence.get("dataset_sha256") != dataset_sha256:
        raise AuditError("FUNDING_ATTESTATION_DATASET_HASH_MISMATCH")
    if evidence.get("funding_stream_sha256") != funding_stream_sha256:
        raise AuditError("FUNDING_ATTESTATION_STREAM_HASH_MISMATCH")
    if evidence.get("source_stream_records") != stream_record_count:
        raise AuditError("FUNDING_ATTESTATION_STREAM_RECORD_COUNT_MISMATCH")
    if evidence.get("source_exchange") != EXPECTED_SOURCE or evidence.get("market_scope") != EXPECTED_SCOPE:
        raise AuditError("FUNDING_ATTESTATION_SOURCE_IDENTITY_MISMATCH")
    if evidence.get("verdict") != "VERIFIED":
        raise AuditError("FUNDING_COVERAGE_NOT_VERIFIED")
    expected = evidence.get("expected_records")
    observed = evidence.get("observed_records")
    missing = evidence.get("missing_records")
    if any(isinstance(x, bool) or not isinstance(x, int) for x in (expected, observed, missing)):
        raise AuditError("FUNDING_COVERAGE_COUNTS_INVALID")
    if expected < 0 or observed != expected or missing != 0:
        raise AuditError("FUNDING_COVERAGE_INCOMPLETE")
    if observed != stream_record_count:
        raise AuditError("FUNDING_ATTESTATION_STREAM_RECORD_COUNT_MISMATCH")
    return {"attestation_sha256": sha256_file(path), "funding_stream_sha256": funding_stream_sha256,
            "source_stream_records": stream_record_count, "expected_records": expected,
            "observed_records": observed, "missing_records": missing}


def load_rows(path):
    dataset_sha = sha256_file(path)
    required = {
        "event_key", "source_exchange", "market_scope", "symbol", "side",
        "signal_time_ms", "feature_available_time_ms", "entry_time_ms", "exit_time_ms",
        "matured_at_ms", "funding_events_applied", "funding_event_keys",
        "training_eligible", "gross_r", "fees_r", "slippage_r", "funding_r", "net_r",
    }
    rows = []
    seen = set()
    with Path(path).open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        missing = required.difference(reader.fieldnames or [])
        if missing:
            raise AuditError("MISSING_COLUMNS:" + ",".join(sorted(missing)))
        for row in reader:
            key = row["event_key"].strip()
            if not key or key in seen:
                raise AuditError("MISSING_OR_DUPLICATE_EVENT_KEY")
            seen.add(key)
            if row["source_exchange"].strip().lower() != EXPECTED_SOURCE:
                raise AuditError("SOURCE_EXCHANGE_MISMATCH")
            if row["market_scope"].strip() != EXPECTED_SCOPE:
                raise AuditError("MARKET_SCOPE_MISMATCH")
            try:
                signal = int(row["signal_time_ms"])
                available = int(row["feature_available_time_ms"])
                matured = int(row["matured_at_ms"])
            except (TypeError, ValueError, OverflowError) as exc:
                raise AuditError("TIMESTAMP_MISSING_OR_INVALID") from exc
            # Check every row, including training_eligible=0, before any filtering.
            if signal >= CUTOFF_MS or available >= CUTOFF_MS or matured >= CUTOFF_MS:
                raise AuditError("LOCKED_HOLDOUT_OR_POST_CUTOFF_TIMESTAMP")
            entry = int(row["entry_time_ms"])
            exit_time = int(row["exit_time_ms"])
            if available > signal:
                raise AuditError("FEATURE_TIME_LEAKAGE")
            if entry < signal or exit_time <= entry or matured < exit_time:
                raise AuditError("INVALID_ENTRY_EXIT_MATURITY_ORDER")
            try:
                event_keys = json.loads(row["funding_event_keys"])
                applied_count = int(row["funding_events_applied"])
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise AuditError("FUNDING_EVENT_IDENTITY_INVALID") from exc
            if not isinstance(event_keys, list) or any(not isinstance(k, str) or not k.strip() for k in event_keys):
                raise AuditError("FUNDING_EVENT_IDENTITY_INVALID")
            if len(event_keys) != len(set(event_keys)) or applied_count != len(event_keys):
                raise AuditError("FUNDING_EVENT_COUNT_MISMATCH")
            row["_funding_event_keys"] = event_keys
            if row["training_eligible"].strip() not in ("0", "1"):
                raise AuditError("TRAINING_ELIGIBLE_INVALID")
            values = {name: number(row, name) for name in
                      ("gross_r", "fees_r", "slippage_r", "funding_r", "net_r")}
            expected_net = values["gross_r"] - values["fees_r"] - values["slippage_r"] - values["funding_r"]
            if not math.isclose(values["net_r"], expected_net, rel_tol=1e-9, abs_tol=1e-10):
                raise AuditError("NET_R_ACCOUNTING_IDENTITY_MISMATCH")
            row["_month"] = datetime.fromtimestamp(signal / 1000, timezone.utc).strftime("%Y-%m")
            rows.append(row)
    if not rows:
        raise AuditError("EMPTY_DATASET")
    return dataset_sha, rows

def verify_funding_stream(path, rows):
    stream_sha = sha256_file(path)
    required = {"funding_event_key", "source_exchange", "market_scope",
                "symbol", "funding_time_ms", "funding_rate"}
    stream = {}
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        missing = required.difference(reader.fieldnames or [])
        if missing:
            raise AuditError("FUNDING_STREAM_MISSING_COLUMNS:" + ",".join(sorted(missing)))
        for item in reader:
            key = item["funding_event_key"].strip()
            if not key or key in stream:
                raise AuditError("FUNDING_STREAM_DUPLICATE_OR_EMPTY_EVENT_KEY")
            if item["source_exchange"].strip().lower() != EXPECTED_SOURCE:
                raise AuditError("FUNDING_STREAM_SOURCE_IDENTITY_MISMATCH")
            if item["market_scope"].strip() != EXPECTED_SCOPE:
                raise AuditError("FUNDING_STREAM_MARKET_SCOPE_MISMATCH")
            symbol = item["symbol"].strip().upper()
            try:
                timestamp = int(item["funding_time_ms"])
                rate = float(item["funding_rate"])
            except (TypeError, ValueError, OverflowError) as exc:
                raise AuditError("FUNDING_STREAM_INVALID_RECORD") from exc
            if not symbol or timestamp <= 0 or not math.isfinite(rate):
                raise AuditError("FUNDING_STREAM_INVALID_RECORD")
            stream[key] = {"symbol": symbol, "funding_time_ms": timestamp, "funding_rate": rate}

    reconciled = 0
    for row in rows:
        expected = {
            key for key, item in stream.items()
            if item["symbol"] == row["symbol"].strip().upper()
            and int(row["entry_time_ms"]) < item["funding_time_ms"] <= int(row["exit_time_ms"])
        }
        actual = set(row["_funding_event_keys"])
        if actual != expected:
            raise AuditError("FUNDING_ROW_STREAM_RECONCILIATION_MISMATCH:" + row["event_key"])
        if int(row["funding_events_applied"]) != len(expected):
            raise AuditError("FUNDING_EVENT_COUNT_MISMATCH:" + row["event_key"])
        reconciled += 1
    return {"funding_stream_sha256": stream_sha, "source_stream_records": len(stream),
            "label_rows_reconciled": reconciled, "row_level_event_identity_verified": True,
            "cashflow_conversion_independently_recomputed": False}



def summarize(rows, keys):
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row.get(k, "") for k in keys)].append(row)
    output = []
    for group, items in sorted(groups.items()):
        n = len(items)
        mean = lambda field: sum(number(item, field) for item in items) / n
        gross, fees, slip, funding, net = (mean(k) for k in
            ("gross_r", "fees_r", "slippage_r", "funding_r", "net_r"))
        output.append({
            **dict(zip(keys, group)), "n": n, "mean_gross_r": gross,
            "mean_fees_r": fees, "mean_slippage_r": slip, "mean_funding_r": funding,
            "mean_cost_burden_r": fees + slip, "mean_net_r": net,
            "positive_net_rate": sum(number(x, "net_r") > 0 for x in items) / n,
            "mean_net_r_2x_execution_cost": gross - 2 * fees - 2 * slip - funding,
        })
    return output


def run_audit(input_path, funding_attestation_path, funding_stream_path, output_dir):
    dataset_sha, rows = load_rows(input_path)
    funding_stream = verify_funding_stream(funding_stream_path, rows)
    funding = verify_funding_attestation(funding_attestation_path, dataset_sha,
                                         funding_stream["funding_stream_sha256"],
                                         funding_stream["source_stream_records"])
    funding.update(funding_stream)
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    reports = {
        "overall": summarize(rows, []),
        "by_symbol": summarize(rows, ["symbol"]),
        "by_month": summarize(rows, ["_month"]),
        "by_side": summarize(rows, ["side"]),
        "by_symbol_side": summarize(rows, ["symbol", "side"]),
        "by_month_side": summarize(rows, ["_month", "side"]),
    }
    for name, data in reports.items():
        with (out / f"{name}.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(data[0]))
            writer.writeheader()
            writer.writerows(data)
    summary = {
        "verdict": "DIAGNOSTIC_ONLY_NOT_MODEL_APPROVAL",
        "source_exchange": EXPECTED_SOURCE, "market_scope": EXPECTED_SCOPE,
        "dataset_sha256": dataset_sha, "rows": len(rows), "unique_event_keys": len(rows),
        "funding_coverage": funding,
        "mean_net_r": sum(number(x, "net_r") for x in rows) / len(rows),
        "double_cost_mean_net_r": sum(number(x, "gross_r") - 2 * number(x, "fees_r")
                                       - 2 * number(x, "slippage_r") - number(x, "funding_r")
                                       for x in rows) / len(rows),
        "locked_holdout_read": False, "source_rows_mutated": False,
        "model_training_performed": False, "database_accessed": False,
        "production_mutation": False,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--funding-attestation", required=True)
    parser.add_argument("--funding-stream", required=True,
                        help="Row-level Binance funding observations with immutable funding_event_key values")
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()
    print(json.dumps(run_audit(args.input, args.funding_attestation, args.funding_stream, args.output_dir),
                     indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
