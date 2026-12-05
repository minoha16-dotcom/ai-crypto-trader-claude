#!/usr/bin/env python3
"""Log a completed Vike Direction-Aligned OOS run to a LOCAL MLflow server.

Tracking only: no fitting, tuning, model export/registration, or trading.
Raw labels and event-level OOS predictions are not uploaded by default.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import tempfile
from pathlib import Path
from urllib.parse import urlparse

HOLDOUT_START_MS = 1777593600000  # 2026-05-01T00:00:00Z
EXPECTED_LABEL_SCOPE = "FUNDING_AWARE_PRICE_ONLY_NO_MARGIN_OR_LIQUIDATION"
EXPECTED_VERDICT = "RESEARCH_DIAGNOSTICS_ONLY_NOT_MODEL_APPROVAL"


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_run_bundle(run_dir: Path) -> dict:
    """Validate provenance and holdout boundaries before any MLflow write."""
    run_dir = run_dir.expanduser().resolve()
    if any(part.lower() == "raw-staging" for part in run_dir.parts):
        raise ValueError("run directory must not be inside raw-staging")

    report_path = run_dir / "direction_aligned_report.json"
    manifest_path = run_dir / "run_manifest.json"
    predictions_path = run_dir / "oos_predictions.csv"
    for path in (report_path, manifest_path, predictions_path):
        if not path.is_file():
            raise ValueError(f"required run artifact missing: {path.name}")

    report = _read_json(report_path)
    manifest = _read_json(manifest_path)

    if report.get("verdict") != EXPECTED_VERDICT:
        raise ValueError("unexpected report verdict; refusing to track this bundle")
    if report.get("research_candidate_status") != "STATISTICAL_GATES_NOT_MET":
        raise ValueError("this logger only accepts the known rejected LR baseline")
    if report.get("acceptance", {}).get("status") in (None, "", "APPROVED"):
        raise ValueError("report does not explicitly carry a non-approval status")
    if manifest.get("source_label_scope") != EXPECTED_LABEL_SCOPE:
        raise ValueError("run manifest is not the expected funding-aware research scope")
    if manifest.get("locked_holdout_accessed") is not False:
        raise ValueError("run manifest does not attest locked_holdout_accessed=false")
    if manifest.get("raw_data_mutated") is not False:
        raise ValueError("run manifest does not attest raw_data_mutated=false")

    report_source = report.get("source")
    if not isinstance(report_source, dict):
        raise ValueError("report source provenance is missing")
    labels_hash = report_source.get("labels_csv_sha256")
    manifest_hash = manifest.get("source_sha256")
    if not labels_hash or not manifest_hash or labels_hash != manifest_hash:
        raise ValueError("labels CSV SHA-256 does not match between report and run manifest")
    if not manifest.get("research_script_sha256"):
        raise ValueError("research script SHA-256 is missing")
    if report_source.get("label_scope") != EXPECTED_LABEL_SCOPE:
        raise ValueError("report label scope does not match expected funding-aware scope")
    if report_source.get("timeframe") != "15m":
        raise ValueError("report timeframe must be 15m")

    rows = []
    with predictions_path.open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        required = {"symbol", "side", "timeframe", "signal_time_ms", "exit_time_ms",
                    "label", "net_r", "probability", "selected", "fold"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"oos_predictions.csv missing columns: {sorted(missing)}")
        for line, row in enumerate(reader, 2):
            try:
                signal_ms = int(row["signal_time_ms"])
                exit_ms = int(row["exit_time_ms"])
                net_r = float(row["net_r"])
                probability = float(row["probability"])
                label = int(row["label"])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid OOS prediction values at CSV line {line}") from exc
            if signal_ms >= HOLDOUT_START_MS or exit_ms >= HOLDOUT_START_MS:
                raise ValueError(f"locked holdout timestamp found in OOS predictions at line {line}")
            if exit_ms <= signal_ms:
                raise ValueError(f"invalid signal/exit ordering at CSV line {line}")
            if row["timeframe"] != "15m" or row["side"] not in ("LONG", "SHORT"):
                raise ValueError(f"unexpected timeframe or side at CSV line {line}")
            if label not in (0, 1) or not math.isfinite(net_r) or not math.isfinite(probability):
                raise ValueError(f"invalid label/net_r/probability at CSV line {line}")
            if not 0.0 <= probability <= 1.0:
                raise ValueError(f"probability outside [0,1] at CSV line {line}")
            rows.append(row)

    if len(rows) != int(report.get("oos_event_count", -1)):
        raise ValueError("OOS prediction row count does not match report oos_event_count")
    if not rows:
        raise ValueError("OOS predictions are empty")

    return {
        "run_dir": run_dir, "report": report, "manifest": manifest,
        "report_path": report_path, "manifest_path": manifest_path,
        "predictions_path": predictions_path, "prediction_count": len(rows),
        "report_sha256": _sha256(report_path),
        "manifest_sha256": _sha256(manifest_path),
        "predictions_sha256": _sha256(predictions_path),
        "labels_sha256": labels_hash,
    }


def _numeric_metrics(bundle: dict) -> dict[str, float]:
    report = bundle["report"]
    metrics: dict[str, float] = {}
    direct = {
        "oos_events": report.get("oos_event_count"),
        "oos_selected_events": report.get("oos_selected_count"),
        "oos_all_mean_net_r": report.get("oos_all_mean_net_r"),
        "oos_selected_mean_net_r": report.get("oos_selected_mean_net_r"),
        "oos_selected_uplift_net_r": report.get("oos_validation_selected_uplift_net_r"),
        "oos_selected_fraction": report.get("oos_selected_fraction"),
        "scored_folds": report.get("scored_fold_count"),
    }
    for key, value in direct.items():
        if isinstance(value, (int, float)) and math.isfinite(float(value)):
            metrics[key] = float(value)

    for fold in report.get("folds", []):
        if fold.get("status") != "SCORED":
            continue
        prefix = str(fold.get("fold", "fold")).lower()
        test_metrics = fold.get("test_metrics", {})
        candidates = {
            "roc_auc": test_metrics.get("roc_auc"),
            "all_mean_net_r": fold.get("all_mean_net_r"),
            "selected_mean_net_r": fold.get("selected_mean_net_r"),
            "selected_uplift_net_r": fold.get("selected_minus_all_net_r"),
            "selected_events": fold.get("selected_count"),
            "oos_events": fold.get("test_count"),
        }
        for name, value in candidates.items():
            if isinstance(value, (int, float)) and math.isfinite(float(value)):
                metrics[f"{prefix}_{name}"] = float(value)

    ranking_path = bundle["run_dir"] / "oos_ranking_metrics.csv"
    if ranking_path.is_file():
        with ranking_path.open("r", newline="", encoding="utf-8-sig") as handle:
            for row in csv.DictReader(handle):
                prefix = str(row.get("fold", "fold")).lower()
                for column, metric_name in (
                    ("roc_auc", "roc_auc"),
                    ("average_precision", "average_precision"),
                    ("brier_score", "brier_score"),
                    ("spearman_probability_net_r", "spearman_probability_net_r"),
                    ("mean_net_r", "ranking_mean_net_r"),
                    ("positive_rate", "positive_rate"),
                ):
                    raw = row.get(column)
                    if raw not in (None, ""):
                        value = float(raw)
                        if math.isfinite(value):
                            metrics[f"{prefix}_{metric_name}"] = value
    return metrics


def _local_tracking_uri(uri: str, allow_remote: bool) -> None:
    if allow_remote:
        return
    if uri.startswith(("file:", "sqlite:")):
        return
    parsed = urlparse(uri)
    if parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return
    raise ValueError(
        "tracking URI must be local (localhost, file:, or sqlite:); "
        "remote tracking requires the explicit --allow-remote-tracking flag"
    )


def log_run(
    run_dir: Path,
    tracking_uri: str,
    experiment_name: str = "Vike-V3.1-Direction-Aligned-LR",
    run_name: str = "Direction-Aligned LR baseline — rejected",
    allow_remote_tracking: bool = False,
) -> str:
    """Log summary metrics and sanitized reports; never logs event-level CSV or model."""
    _local_tracking_uri(tracking_uri, allow_remote_tracking)
    bundle = validate_run_bundle(run_dir)
    try:
        import mlflow
    except ImportError as exc:
        raise RuntimeError("MLflow is not installed; install requirements-mlflow.txt") from exc

    report = bundle["report"]
    manifest = bundle["manifest"]
    metrics = _numeric_metrics(bundle)
    mlflow.set_tracking_uri(tracking_uri)
    mlflow.set_experiment(experiment_name)

    with mlflow.start_run(run_name=run_name) as active_run:
        mlflow.set_tags({
            "project": "Vike V3.1",
            "model_family": "LogisticRegression",
            "model_scope": "direction_aligned_15m_funding_aware",
            "candidate_status": report.get("research_candidate_status", "UNKNOWN"),
            "approval_status": report.get("acceptance", {}).get("status", "UNKNOWN"),
            "trading_enabled": "false",
            "model_registered": "false",
            "locked_holdout_accessed": "false",
            "raw_data_mutated": "false",
            "label_scope": EXPECTED_LABEL_SCOPE,
            "source_labels_sha256": bundle["labels_sha256"],
            "research_script_sha256": manifest["research_script_sha256"],
        })
        params = {
            "model": report.get("model", "unknown"),
            "feature_count": len(report.get("feature_names", [])),
            "features": ",".join(report.get("feature_names", [])),
            "c_grid": ",".join(str(value) for value in report.get("c_grid", [])),
            "c_selection_metric": report.get("c_selection_metric", "unknown"),
            "split_policy": report.get("split_policy", "unknown"),
            "timeframe": "15m",
            "development_start": "2023-11-01",
            "development_end_exclusive": "2026-05-01",
            "oos_prediction_rows": bundle["prediction_count"],
            "labels_sha256": bundle["labels_sha256"],
        }
        mlflow.log_params({key: str(value) for key, value in params.items()})
        if metrics:
            mlflow.log_metrics(metrics)

        # Do not upload the raw labels CSV or event-level OOS predictions.
        mlflow.log_artifact(str(bundle["report_path"]), artifact_path="reports")
        for filename, artifact_path in (
            ("oos_ranking_metrics.csv", "diagnostics"),
            ("oos_equal_frequency_bins.csv", "diagnostics"),
            ("direction_aligned_report.md", "reports"),
        ):
            path = bundle["run_dir"] / filename
            if path.is_file():
                mlflow.log_artifact(str(path), artifact_path=artifact_path)

        sanitized_manifest = {
            "source_labels_file": "labels.csv (not uploaded)",
            "source_labels_sha256": bundle["labels_sha256"],
            "research_script_sha256": manifest["research_script_sha256"],
            "report_sha256": bundle["report_sha256"],
            "run_manifest_sha256": bundle["manifest_sha256"],
            "oos_predictions_sha256": bundle["predictions_sha256"],
            "oos_prediction_rows": bundle["prediction_count"],
            "locked_holdout_accessed": False,
            "raw_data_mutated": False,
            "model_registered": False,
            "trading_enabled": False,
            "approval_status": report.get("acceptance", {}).get("status"),
        }
        with tempfile.TemporaryDirectory(prefix="vike-mlflow-") as temp_dir:
            sanitized_path = Path(temp_dir) / "mlflow_sanitized_manifest.json"
            sanitized_path.write_text(
                json.dumps(sanitized_manifest, indent=2) + "\n", encoding="utf-8"
            )
            mlflow.log_artifact(str(sanitized_path), artifact_path="provenance")
        return active_run.info.run_id


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--tracking-uri", default="http://127.0.0.1:5000")
    parser.add_argument("--experiment-name", default="Vike-V3.1-Direction-Aligned-LR")
    parser.add_argument("--run-name", default="Direction-Aligned LR baseline — rejected")
    parser.add_argument("--allow-remote-tracking", action="store_true")
    parser.add_argument("--dry-run", action="store_true",
                        help="validate the run bundle and print metrics without contacting MLflow")
    args = parser.parse_args()
    try:
        bundle = validate_run_bundle(args.run_dir)
        metrics = _numeric_metrics(bundle)
        if args.dry_run:
            print(json.dumps({
                "status": "VALIDATED_NOT_LOGGED",
                "events": bundle["prediction_count"],
                "labels_sha256": bundle["labels_sha256"],
                "metrics": metrics,
                "raw_labels_uploaded": False,
                "event_level_predictions_uploaded": False,
                "model_registered": False,
                "trading_enabled": False,
            }, indent=2))
            return 0
        run_id = log_run(
            args.run_dir, args.tracking_uri, args.experiment_name,
            args.run_name, args.allow_remote_tracking,
        )
        print(json.dumps({"status": "LOGGED", "run_id": run_id,
                          "experiment": args.experiment_name,
                          "tracking_uri": args.tracking_uri}, indent=2))
        return 0
    except Exception as exc:
        parser.exit(2, f"ERROR: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
