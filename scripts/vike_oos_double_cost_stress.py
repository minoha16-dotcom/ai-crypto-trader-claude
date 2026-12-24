#!/usr/bin/env python3
"""Independent event-level 2x fee/slippage stress for frozen LR OOS events.

Funding is intentionally unchanged: NetR_2x = GrossR - 2*FeesR -
2*SlippageR - FundingR. This is research evidence only; it grants no approval.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Any

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from backend.vike_statistical_evidence import (StatisticalEvidenceError, parse_training_eligible,
                                                temporal_block_bootstrap_metrics, validate_group_identity)

COMPONENTS = ("gross_r", "fees_r", "slippage_r", "funding_r", "net_r")
REPORT_VERDICT = "GROUPED_RESEARCH_REPORT_ONLY"
DEVELOPMENT_CUTOFF = "2026-05-01T00:00:00Z"
DEVELOPMENT_CUTOFF_MS = 1777593600000


class EvidenceError(ValueError):
    """Input evidence is malformed, inconsistent, or violates the frozen contract."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_event_set_sha256(events: list[dict[str, Any]]) -> str:
    payload = "\n".join(sorted(event["event_key"] for event in events)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _finite_number(value: Any, field: str, event_key: str) -> float:
    if isinstance(value, bool):
        raise EvidenceError(f"{field} is not a valid finite number for {event_key}")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise EvidenceError(f"{field} is not a valid finite number for {event_key}") from exc
    if not math.isfinite(number):
        raise EvidenceError(f"{field} is not a valid finite number for {event_key}")
    return number


def _integer(value: Any, field: str, event_key: str) -> int:
    if isinstance(value, bool):
        raise EvidenceError(f"{field} is not a valid integer for {event_key}")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise EvidenceError(f"{field} is not a valid integer for {event_key}") from exc
    if str(parsed) != str(value).strip():
        raise EvidenceError(f"{field} is not a canonical integer for {event_key}")
    return parsed


def _load_dataset(path: Path) -> tuple[str, dict[str, dict[str, Any]], int]:
    dataset_sha = sha256_file(path)
    source: dict[str, dict[str, Any]] = {}
    count = 0
    required = {"event_key", "training_eligible", "symbol", "side", "signal_time_ms", "feature_available_time_ms", "matured_at_ms", *COMPONENTS}
    try:
        with path.open(newline="", encoding="utf-8-sig") as stream:
            reader = csv.DictReader(stream)
            if not required.issubset(reader.fieldnames or []):
                raise EvidenceError("dataset missing event identity/accounting columns")
            for row in reader:
                count += 1
                key = (row.get("event_key") or "").strip()
                if not key or key in source:
                    raise EvidenceError("dataset has missing or duplicate event_key")
                if not row.get("symbol", "").strip() or not row.get("side", "").strip():
                    raise EvidenceError(f"dataset has missing symbol/side for {key}")
                timestamps = {
                    field: _integer(row.get(field), field, key)
                    for field in ("signal_time_ms", "feature_available_time_ms", "matured_at_ms")
                }
                if any(value >= DEVELOPMENT_CUTOFF_MS for value in timestamps.values()):
                    rejected_fields = ", ".join(
                        field for field, value in timestamps.items()
                        if value >= DEVELOPMENT_CUTOFF_MS
                    )
                    raise EvidenceError(
                        f"Holdout/post-cutoff dataset row rejected ({rejected_fields}) for event_key {key}"
                    )
                timestamp = timestamps["signal_time_ms"]
                try:
                    eligible = parse_training_eligible((row.get("training_eligible") or "").strip())
                except StatisticalEvidenceError as exc:
                    raise EvidenceError(str(exc)) from exc
                values = {name: _finite_number(row.get(name), name, key) for name in COMPONENTS}
                expected = values["gross_r"] - values["fees_r"] - values["slippage_r"] - values["funding_r"]
                if not math.isclose(values["net_r"], expected, rel_tol=1e-9, abs_tol=1e-10):
                    raise EvidenceError(f"source NetR accounting mismatch: {key}")
                source[key] = {
                    "training_eligible": "1" if eligible else "0",
                    "symbol": row["symbol"].strip().upper(),
                    "side": row["side"].strip().upper(),
                    "signal_time_ms": timestamp,
                    **values,
                }
    except OSError as exc:
        raise EvidenceError(f"cannot read dataset: {exc}") from exc
    if count == 0:
        raise EvidenceError("dataset is empty")
    return dataset_sha, source, count


def build_evidence(dataset_path: Path, research_report_path: Path) -> dict[str, Any]:
    dataset_sha, source, row_count = _load_dataset(dataset_path)
    report_sha = sha256_file(research_report_path)
    try:
        report = json.loads(research_report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvidenceError(f"research report is unreadable or invalid JSON: {exc}") from exc
    if not isinstance(report, dict):
        raise EvidenceError("research report must be a JSON object")
    if report.get("verdict") != REPORT_VERDICT:
        raise EvidenceError("unexpected research report verdict")
    integrity = report.get("dataset_integrity")
    if not isinstance(integrity, dict) or integrity.get("dataset_sha256") != dataset_sha:
        raise EvidenceError("research report dataset SHA-256 does not match dataset bytes")
    if integrity.get("dataset_row_count") != row_count:
        raise EvidenceError("research report dataset row count does not match dataset")
    if report.get("development_cutoff_utc") != DEVELOPMENT_CUTOFF:
        raise EvidenceError("research report development cutoff mismatch")
    if report.get("locked_holdout_read") is not False or report.get("forward_paper_data_used_for_training") is not False:
        raise EvidenceError("research report does not explicitly prove holdout/forward-data exclusion")
    groups = report.get("groups")
    if not isinstance(groups, list) or not groups:
        raise EvidenceError("research report groups must be a non-empty list")

    events: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            raise EvidenceError("invalid research group record")
        if not isinstance(group.get("symbol"), str) or not group["symbol"].strip() or not isinstance(group.get("side"), str) or not group["side"].strip():
            raise EvidenceError("research group requires explicit symbol and side identity")
        folds = group.get("fold_reports")
        if not isinstance(folds, list):
            raise EvidenceError("group fold_reports must be a list")
        for fold in folds:
            if not isinstance(fold, dict):
                raise EvidenceError("invalid fold record")
            if fold.get("verdict") != "EVALUATED":
                continue
            fold_events = fold.get("oos_events")
            if not isinstance(fold_events, list) or not fold_events:
                raise EvidenceError("evaluated fold must contain OOS events")
            if fold.get("oos_count") != len(fold_events):
                raise EvidenceError("evaluated fold OOS count does not match event records")
            for event in fold_events:
                if not isinstance(event, dict):
                    raise EvidenceError("invalid OOS event record")
                key = str(event.get("event_key", "<missing>"))
                try:
                    validate_group_identity(event, group)
                except StatisticalEvidenceError as exc:
                    raise EvidenceError(f"group identity mismatch for {key}: {exc}") from exc
            events.extend(fold_events)

    keys = [event.get("event_key") if isinstance(event, dict) else None for event in events]
    if not events or any(not isinstance(key, str) or not key.strip() for key in keys):
        raise EvidenceError("OOS event keys are empty or missing")
    if len(keys) != len(set(keys)):
        raise EvidenceError("OOS event keys are duplicated")

    output_events: list[dict[str, Any]] = []
    for event in events:
        key = event["event_key"].strip()
        if not isinstance(event.get("selected"), bool):
            raise EvidenceError(f"selected must be an explicit Boolean for {key}")
        row = source.get(key)
        if row is None or row["training_eligible"] != "1":
            raise EvidenceError(f"OOS event missing from eligible source dataset: {key}")
        for field in ("symbol", "side"):
            if not isinstance(event.get(field), str) or event[field].strip().upper() != row[field]:
                raise EvidenceError(f"OOS {field} mismatch for {key}")
        event_timestamp = _integer(event.get("signal_time_ms"), "signal_time_ms", key)
        if event_timestamp != row["signal_time_ms"]:
            raise EvidenceError(f"OOS signal_time_ms mismatch for {key}")
        for field in COMPONENTS:
            value = _finite_number(event.get(field), field, key)
            if not math.isclose(value, row[field], rel_tol=1e-9, abs_tol=1e-10):
                raise EvidenceError(f"OOS component mismatch {field} for {key}")
        net2 = row["gross_r"] - 2 * row["fees_r"] - 2 * row["slippage_r"] - row["funding_r"]
        output_events.append({"event_key": key, "signal_time_ms": row["signal_time_ms"],
                              **{field: row[field] for field in COMPONENTS},
                              "net_r_2x": net2, "selected": event["selected"]})

    selected = [event["net_r_2x"] for event in output_events if event["selected"]]
    if not selected:
        raise EvidenceError("no selected OOS events")
    all_mean = sum(event["net_r_2x"] for event in output_events) / len(output_events)
    selected_mean = sum(selected) / len(selected)
    uplift = selected_mean - all_mean
    try:
        confidence = temporal_block_bootstrap_metrics(output_events, value_getter=lambda event: event["net_r_2x"])
    except StatisticalEvidenceError as exc:
        raise EvidenceError(str(exc)) from exc
    verdict = "PASS" if (selected_mean > 0 and uplift > 0
                          and confidence["selected_net_expectancy_ci_95_lower_r"] > 0
                          and confidence["uplift_ci_95_lower_r"] > 0) else "FAIL"
    return {
        "schema_version": 1,
        "dataset_sha256": dataset_sha,
        "research_report_sha256": report_sha,
        "oos_event_set_sha256": canonical_event_set_sha256(output_events),
        "event_count": len(output_events),
        "cost_multiplier": 2,
        "fees_and_slippage_both_multiplied": True,
        "funding_multiplied": False,
        "selected_net_expectancy_r": selected_mean,
        "selected_net_expectancy_ci_95_lower_r": confidence["selected_net_expectancy_ci_95_lower_r"],
        "all_oos_mean_net_r_2x": all_mean,
        "selected_vs_all_uplift_r_2x": uplift,
        "uplift_ci_95_lower_r_2x": confidence["uplift_ci_95_lower_r"],
        "temporal_bucket_count": confidence["bucket_count"],
        "temporal_contiguous_run_count": confidence["contiguous_run_count"],
        # Legacy field remains for the current Artifact quality contract.
        "temporal_independent_block_count": confidence["independent_block_count"],
        "temporal_non_overlapping_block_equivalents": confidence["non_overlapping_block_equivalents"],
        "temporal_block_independence_established": confidence["block_independence_established"],
        "temporal_invalid_bootstrap_draw_count": confidence["invalid_draw_count"],
        "temporal_block_size_buckets": confidence["block_size_buckets"],
        "verdict": verdict,
        "events": output_events,
        "approval": "NOT_APPROVED_RESEARCH_ONLY",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True, type=Path)
    parser.add_argument("--research-report", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        document = build_evidence(args.dataset, args.research_report)
    except EvidenceError as exc:
        parser.error(str(exc))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(document, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    summary_fields = ("verdict", "dataset_sha256", "research_report_sha256", "oos_event_set_sha256",
                      "event_count", "selected_net_expectancy_r", "selected_net_expectancy_ci_95_lower_r",
                      "selected_vs_all_uplift_r_2x", "uplift_ci_95_lower_r_2x", "temporal_bucket_count", "approval")
    print(json.dumps({field: document[field] for field in summary_fields}, indent=2))
    if document["verdict"] != "PASS":
        raise SystemExit(2)


if __name__ == "__main__":
    main()
