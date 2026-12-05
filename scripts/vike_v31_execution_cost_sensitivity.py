#!/usr/bin/env python3
"""Vike V3.1 execution-cost sensitivity on frozen funding-aware development labels.

Research-only. Reads an existing labels CSV, never regenerates labels, never
reads raw-staging, never accesses the locked holdout, and never connects to an
exchange or trading endpoint.

Important accounting boundary:
- gross_pnl_per_unit is calculated from the already-slipped entry/exit fills.
  Slippage is therefore embedded in gross R and cannot be independently
  multiplied from this CSV alone.
- This experiment stress-tests explicit entry/exit fee components only.
- Funding cashflow is held fixed across fee scenarios.
- Margin, leverage, maintenance tiers and liquidation are not modeled.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

DEV_START_MS = 1698796800000  # 2023-11-01T00:00:00Z
HOLDOUT_START_MS = 1777593600000  # 2026-05-01T00:00:00Z
BAR_MS = 900_000
STOP_ATR = 1.5
EXPERIMENT_NAME = "Vike-V3.1-Execution-Cost-Sensitivity"
LABEL_STATUS = "LABELED_FUNDING_AWARE"
LABEL_SCOPE = "FUNDING_AWARE_PRICE_ONLY_NO_MARGIN_OR_LIQUIDATION"
COST_MULTIPLIERS = (1.0, 1.5, 2.0, 3.0)
REQUIRED = {
    "symbol", "side", "signal_time_ms", "entry_time_ms", "exit_time_ms",
    "label_status", "gross_pnl_per_unit", "entry_fee_per_unit",
    "exit_fee_per_unit", "funding_cashflow_per_unit", "atr", "net_r",
    "exit_reason",
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _number(row: dict, key: str, *, positive: bool = False,
            nonnegative: bool = False) -> float:
    try:
        value = float(row[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"missing/non-numeric {key}") from exc
    if not math.isfinite(value):
        raise ValueError(f"non-finite {key}")
    if positive and value <= 0:
        raise ValueError(f"{key} must be positive")
    if nonnegative and value < 0:
        raise ValueError(f"{key} must be nonnegative")
    return value


def _month(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).strftime("%Y-%m")


def _load_source_attestation(source: Path) -> dict:
    """Validate the original Labels sidecars; scope is not a CSV column."""
    report_path = source.parent / "research_report.json"
    manifest_path = source.parent / "dataset_manifest.json"
    if not report_path.is_file() or not manifest_path.is_file():
        raise ValueError(
            "labels source requires sibling research_report.json and dataset_manifest.json"
        )

    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("could not read Labels source attestation JSON") from exc

    if not isinstance(report, dict) or not isinstance(manifest, dict):
        raise ValueError("Labels source attestation files must contain JSON objects")

    report_run = report.get("run_id")
    manifest_run = manifest.get("run_id")
    if not report_run or report_run != manifest_run:
        raise ValueError("research_report.json and dataset_manifest.json run_id mismatch")

    if report.get("label_scope") != LABEL_SCOPE or manifest.get("label_scope") != LABEL_SCOPE:
        raise ValueError("source attestation label_scope mismatch")

    if report.get("timeframe") != "15m":
        raise ValueError("source report timeframe must be 15m")

    safety_flags = {
        "report.locked_holdout_months_accessed": report.get("locked_holdout_months_accessed"),
        "report.raw_data_mutated": report.get("raw_data_mutated"),
        "report.model_training_started": report.get("model_training_started"),
        "manifest.locked_holdout_accessed": manifest.get("locked_holdout_accessed"),
        "manifest.raw_data_mutated": manifest.get("raw_data_mutated"),
        "manifest.model_training_started": manifest.get("model_training_started"),
    }
    unsafe = [name for name, value in safety_flags.items() if value is not False]
    if unsafe:
        raise ValueError(f"source attestation safety flags must all be false: {unsafe}")

    if report.get("funding_local_csv_hashes_match") is not True:
        raise ValueError("source report does not attest matching local funding CSV hashes")
    if not manifest.get("funding_attestation_sha256"):
        raise ValueError("dataset manifest is missing funding_attestation_sha256")

    report_sources = report.get("source_file_hashes")
    manifest_sources = manifest.get("source_file_hashes")
    if not isinstance(report_sources, list) or not isinstance(manifest_sources, list):
        raise ValueError("source_file_hashes must be arrays in both attestation files")
    if report_sources != manifest_sources:
        raise ValueError("research report and dataset manifest source_file_hashes mismatch")

    event_count = report.get("event_count")
    labeled_count = report.get("labeled_event_count")
    if not isinstance(event_count, int) or event_count < 1:
        raise ValueError("research report event_count must be a positive integer")
    if not isinstance(labeled_count, int) or labeled_count < 1 or labeled_count > event_count:
        raise ValueError("research report labeled_event_count is invalid")

    return {
        "source_run_id": report_run,
        "source_label_scope": LABEL_SCOPE,
        "source_timeframe": "15m",
        "source_event_count_expected": event_count,
        "source_labeled_count_expected": labeled_count,
        "source_file_hash_count": len(report_sources),
        "source_funding_attestation_sha256": manifest["funding_attestation_sha256"],
        "source_funding_attestation_status": report.get("funding_attestation_status"),
        "source_funding_completeness_status": report.get("funding_completeness_status"),
        "research_report_sha256": _sha256(report_path),
        "dataset_manifest_sha256": _sha256(manifest_path),
        "source_report_name": report_path.name,
        "source_manifest_name": manifest_path.name,
    }


def load_and_decompose(labels_csv: Path) -> tuple[list[dict], dict]:
    source = labels_csv.expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    if any(part.lower() == "raw-staging" for part in source.parts):
        raise ValueError("source labels must be in derived research output, not raw-staging")

    attestation = _load_source_attestation(source)
    rows: list[dict] = []
    seen: set[tuple[str, str, int]] = set()
    skipped_non_funding = 0
    with source.open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        missing = REQUIRED - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"labels CSV missing required columns: {sorted(missing)}")
        for line, raw in enumerate(reader, 2):
            if raw.get("label_status") != LABEL_STATUS:
                skipped_non_funding += 1
                continue
            try:
                symbol = raw["symbol"].strip().upper()
                side = raw["side"].strip().upper()
                signal_ms = int(raw["signal_time_ms"])
                entry_ms = int(raw["entry_time_ms"])
                exit_ms = int(raw["exit_time_ms"])
            except (AttributeError, TypeError, ValueError) as exc:
                raise ValueError(f"invalid identity/timestamps at CSV line {line}") from exc

            if not symbol or side not in ("LONG", "SHORT"):
                raise ValueError(f"invalid symbol/side at CSV line {line}")
            if signal_ms < DEV_START_MS or signal_ms >= HOLDOUT_START_MS:
                raise ValueError(f"signal outside frozen development window at CSV line {line}")
            if entry_ms <= signal_ms or exit_ms <= entry_ms or exit_ms >= HOLDOUT_START_MS:
                raise ValueError(f"invalid entry/exit or locked-holdout timestamp at CSV line {line}")
            if signal_ms % BAR_MS != BAR_MS - 1:
                raise ValueError(f"signal is not a closed 15m candle timestamp at CSV line {line}")
            if entry_ms != signal_ms + 1 or entry_ms % BAR_MS != 0:
                raise ValueError(f"entry is not the next 15m bar open at CSV line {line}")
            if exit_ms % BAR_MS != BAR_MS - 1:
                raise ValueError(f"exit is not a closed 15m candle timestamp at CSV line {line}")

            key = (symbol, side, signal_ms)
            if key in seen:
                raise ValueError(f"duplicate funding-aware label key at CSV line {line}: {key}")
            seen.add(key)

            atr = _number(raw, "atr", positive=True)
            gross = _number(raw, "gross_pnl_per_unit")
            entry_fee = _number(raw, "entry_fee_per_unit", nonnegative=True)
            exit_fee = _number(raw, "exit_fee_per_unit", nonnegative=True)
            funding = _number(raw, "funding_cashflow_per_unit")
            net_r = _number(raw, "net_r")
            risk_distance = STOP_ATR * atr
            gross_r = gross / risk_distance
            fee_r = (entry_fee + exit_fee) / risk_distance
            funding_r = funding / risk_distance
            reconstructed = gross_r - fee_r + funding_r
            if not math.isclose(net_r, reconstructed, rel_tol=0.0, abs_tol=1e-8):
                raise ValueError(
                    f"Net R decomposition mismatch at CSV line {line}: "
                    f"stored={net_r:.12g}, reconstructed={reconstructed:.12g}"
                )

            rows.append({
                "symbol": symbol,
                "side": side,
                "signal_time_ms": signal_ms,
                "entry_time_ms": entry_ms,
                "exit_time_ms": exit_ms,
                "month": _month(signal_ms),
                "exit_reason": (raw.get("exit_reason") or "UNKNOWN").strip().lower(),
                "gross_r": gross_r,
                "fee_r": fee_r,
                "funding_r": funding_r,
                "net_r": net_r,
            })

    csv_event_count = len(rows) + skipped_non_funding
    if csv_event_count != attestation["source_event_count_expected"]:
        raise ValueError(
            "labels CSV event count does not match research_report.json: "
            f"csv={csv_event_count}, report={attestation['source_event_count_expected']}"
        )
    if len(rows) != attestation["source_labeled_count_expected"]:
        raise ValueError(
            "funding-aware CSV row count does not match research_report.json: "
            f"csv={len(rows)}, report={attestation['source_labeled_count_expected']}"
        )
    if not rows:
        raise ValueError("no LABELED_FUNDING_AWARE rows found")
    rows.sort(key=lambda row: (row["signal_time_ms"], row["symbol"], row["side"]))
    metadata = {
        **attestation,
        "source_labels_sha256": _sha256(source),
        "source_labels_name": source.name,
        "source_labels_bytes": source.stat().st_size,
        "source_path_recorded": False,
        "rows_used": len(rows),
        "rows_skipped_non_funding_aware": skipped_non_funding,
        "min_signal_time_ms": min(row["signal_time_ms"] for row in rows),
        "max_exit_time_ms": max(row["exit_time_ms"] for row in rows),
        "locked_holdout_accessed": False,
        "raw_data_mutated": False,
    }
    return rows, metadata


def _summarize(rows: list[dict], multiplier: float) -> dict:
    count = len(rows)
    gross = [row["gross_r"] for row in rows]
    fees = [row["fee_r"] for row in rows]
    funding = [row["funding_r"] for row in rows]
    stressed = [row["gross_r"] - multiplier * row["fee_r"] + row["funding_r"]
                for row in rows]
    return {
        "trade_count": count,
        "cost_multiplier": multiplier,
        "mean_gross_r": sum(gross) / count,
        "mean_fee_r": sum(fees) / count,
        "mean_funding_r": sum(funding) / count,
        "mean_net_r": sum(stressed) / count,
        "total_net_r": sum(stressed),
        "win_rate": sum(value > 0 for value in stressed) / count,
        "positive_net_r_trades": sum(value > 0 for value in stressed),
        "negative_net_r_trades": sum(value < 0 for value in stressed),
        "zero_net_r_trades": sum(value == 0 for value in stressed),
    }


def build_report(rows: list[dict], metadata: dict) -> tuple[dict, list[dict]]:
    dimensions = (
        ("overall", ()),
        ("symbol", ("symbol",)),
        ("symbol_direction", ("symbol", "side")),
        ("month", ("month",)),
        ("symbol_direction_month", ("symbol", "side", "month")),
        ("exit_reason", ("exit_reason",)),
    )
    summaries: list[dict] = []
    for dimension, keys in dimensions:
        groups: dict[tuple, list[dict]] = defaultdict(list)
        for row in rows:
            groups[tuple(row[key] for key in keys)].append(row)
        for group_key, group_rows in sorted(groups.items(), key=lambda item: tuple(map(str, item[0]))):
            for multiplier in COST_MULTIPLIERS:
                summary = _summarize(group_rows, multiplier)
                summaries.append({
                    "dimension": dimension,
                    "group": "|".join(map(str, group_key)) if group_key else "ALL",
                    **summary,
                })

    overall = {str(item["cost_multiplier"]): item for item in summaries
               if item["dimension"] == "overall"}
    base = overall["1.0"]
    report = {
        "experiment_name": EXPERIMENT_NAME,
        "verdict": "EXECUTION_COST_DIAGNOSTIC_ONLY_NOT_STRATEGY_OR_MODEL_APPROVAL",
        "label_scope": LABEL_SCOPE,
        "timeframe": "15m",
        "development_window": {
            "start_utc": "2023-11-01T00:00:00Z",
            "end_exclusive_utc": "2026-05-01T00:00:00Z",
        },
        "cost_method": {
            "multipliers": list(COST_MULTIPLIERS),
            "stress_applies_to": "entry_fee_per_unit + exit_fee_per_unit",
            "funding_treatment": "held fixed at observed funding cashflow",
            "slippage_treatment": (
                "already embedded in entry_fill/exit_fill and gross_pnl_per_unit; "
                "not independently stress-tested by this CSV-only experiment"
            ),
            "risk_denominator": "1.5 * ATR",
        },
        "scope_limitations": [
            "Funding provenance is hash-attested only and is not independently verified here.",
            "Maintenance margin, leverage, isolated-wallet evolution and liquidation are not modeled.",
            "This experiment is descriptive cost sensitivity, not a strategy acceptance test.",
            "No model training, feature tuning, threshold selection or trading is performed.",
        ],
        "source": metadata,
        "overall": {
            "trade_count": base["trade_count"],
            "mean_gross_r": base["mean_gross_r"],
            "mean_fee_r": base["mean_fee_r"],
            "mean_funding_r": base["mean_funding_r"],
            "baseline_mean_net_r": base["mean_net_r"],
            "baseline_total_net_r": base["total_net_r"],
            "baseline_win_rate": base["win_rate"],
            "scenario_mean_net_r": {
                multiplier: values["mean_net_r"] for multiplier, values in overall.items()
            },
        },
        "safety": {
            "locked_holdout_accessed": False,
            "raw_data_mutated": False,
            "model_registered": False,
            "trading_enabled": False,
            "source_labels_uploaded_to_mlflow": False,
        },
        "group_summary_rows": len(summaries),
    }
    return report, summaries


def _write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        raise ValueError("refusing to write empty summary CSV")
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _assert_local_uri(uri: str) -> None:
    if uri.startswith(("file:", "sqlite:")):
        return
    parsed = urlparse(uri)
    if parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return
    raise ValueError("MLflow tracking URI must be local (loopback, file:, or sqlite:)")


def _log_mlflow(output_dir: Path, report: dict, summaries: list[dict],
                tracking_uri: str) -> str:
    _assert_local_uri(tracking_uri)
    try:
        import mlflow
    except ImportError as exc:
        raise RuntimeError("MLflow is optional; install requirements-mlflow.txt to use --log-mlflow") from exc

    mlflow.set_tracking_uri(tracking_uri)
    mlflow.set_experiment(EXPERIMENT_NAME)
    overall = {str(item["cost_multiplier"]): item for item in summaries
               if item["dimension"] == "overall"}
    with mlflow.start_run(run_name="Funding-aware labels — fee sensitivity diagnostic") as run:
        mlflow.set_tags({
            "project": "Vike V3.1",
            "experiment_type": "execution_cost_sensitivity",
            "label_scope": LABEL_SCOPE,
            "candidate_status": "DIAGNOSTIC_ONLY",
            "locked_holdout_accessed": "false",
            "raw_data_mutated": "false",
            "model_registered": "false",
            "trading_enabled": "false",
            "slippage_independently_stressed": "false",
        })
        mlflow.log_params({
            "timeframe": "15m",
            "risk_denominator": "1.5*ATR",
            "cost_multipliers": ",".join(map(str, COST_MULTIPLIERS)),
            "stress_applies_to": "entry_and_exit_fees_only",
            "funding_treatment": "observed_cashflow_held_fixed",
            "source_labels_sha256": report["source"]["source_labels_sha256"],
        })
        for multiplier, values in overall.items():
            prefix = f"fee_{multiplier.replace('.', '_')}x"
            for key in ("mean_net_r", "total_net_r", "win_rate", "mean_fee_r"):
                mlflow.log_metric(f"{prefix}_{key}", float(values[key]))
        mlflow.log_metric("trades", float(report["overall"]["trade_count"]))
        mlflow.log_metric("baseline_mean_gross_r", float(report["overall"]["mean_gross_r"]))
        mlflow.log_metric("baseline_mean_funding_r", float(report["overall"]["mean_funding_r"]))
        mlflow.log_artifacts(str(output_dir), artifact_path="aggregate_reports")
        return run.info.run_id


def run(args: argparse.Namespace) -> dict:
    labels_path = Path(args.labels_csv).expanduser().resolve()
    output_root = Path(args.output_root).expanduser().resolve()
    if any(part.lower() == "raw-staging" for part in output_root.parts):
        raise ValueError("output directory must not be inside raw-staging")
    if labels_path == output_root or labels_path in output_root.parents:
        raise ValueError("output directory must not contain or overwrite source labels")

    rows, metadata = load_and_decompose(labels_path)
    report, summaries = build_report(rows, metadata)

    output_root.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output_dir = output_root / run_id
    output_dir.mkdir(exist_ok=False)
    report["output_run_id"] = run_id
    report["source"]["research_script_sha256"] = _sha256(Path(__file__).resolve())
    report["source"]["labels_csv_sha256"] = metadata["source_labels_sha256"]

    summary_csv = output_dir / "execution_cost_sensitivity.csv"
    report_json = output_dir / "execution_cost_sensitivity_report.json"
    manifest_json = output_dir / "run_manifest.json"
    _write_csv(summary_csv, summaries)
    report_json.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    manifest = {
        "experiment_name": EXPERIMENT_NAME,
        "source_run_id": metadata["source_run_id"],
        "source_labels_sha256": metadata["source_labels_sha256"],
        "research_report_sha256": metadata["research_report_sha256"],
        "dataset_manifest_sha256": metadata["dataset_manifest_sha256"],
        "source_file_hash_count": metadata["source_file_hash_count"],
        "source_funding_attestation_sha256": metadata["source_funding_attestation_sha256"],
        "research_script_sha256": report["source"]["research_script_sha256"],
        "source_label_scope": LABEL_SCOPE,
        "locked_holdout_accessed": False,
        "raw_data_mutated": False,
        "model_registered": False,
        "trading_enabled": False,
        "cost_multipliers": list(COST_MULTIPLIERS),
        "fee_stress_only": True,
        "slippage_independently_stressed": False,
    }
    manifest_json.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")

    mlflow_run_id = None
    if args.log_mlflow:
        mlflow_run_id = _log_mlflow(output_dir, report, summaries, args.tracking_uri)
    result = {
        "status": "LOGGED" if mlflow_run_id else "COMPLETED_NOT_LOGGED",
        "experiment_name": EXPERIMENT_NAME,
        "output_dir": str(output_dir),
        "trade_count": len(rows),
        "summary_rows": len(summaries),
        "baseline_mean_net_r": report["overall"]["baseline_mean_net_r"],
        "fee_stress_mean_net_r": report["overall"]["scenario_mean_net_r"],
        "mlflow_run_id": mlflow_run_id,
        "safety": report["safety"],
    }
    print(json.dumps(result, indent=2, sort_keys=True))
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels-csv", required=True,
                        help="Existing derived funding-aware labels.csv; never regenerated.")
    parser.add_argument("--output-root", required=True,
                        help="Output root outside raw-staging and separate from source labels.")
    parser.add_argument("--log-mlflow", action="store_true",
                        help="Log aggregate reports to the local MLflow experiment.")
    parser.add_argument("--tracking-uri", default="http://127.0.0.1:5000")
    return parser.parse_args()


if __name__ == "__main__":
    run(parse_args())
