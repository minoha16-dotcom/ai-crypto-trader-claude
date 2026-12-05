from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from scripts.vike_v31_mlflow_tracking import (
    HOLDOUT_START_MS,
    _local_tracking_uri,
    _numeric_metrics,
    validate_run_bundle,
)


def _write_bundle(root: Path, *, signal_ms: int = 1746058499999,
                  exit_ms: int = 1746073799999, manifest_holdout: bool = False,
                  mismatch_hash: bool = False) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    labels_hash = "a" * 64
    report = {
        "verdict": "RESEARCH_DIAGNOSTICS_ONLY_NOT_MODEL_APPROVAL",
        "research_candidate_status": "STATISTICAL_GATES_NOT_MET",
        "acceptance": {"status": "NOT_APPROVED_FUNDING_AWARE_PRICE_ONLY_SCOPE"},
        "source": {
            "labels_csv_sha256": labels_hash,
            "label_scope": "FUNDING_AWARE_PRICE_ONLY_NO_MARGIN_OR_LIQUIDATION",
            "timeframe": "15m",
        },
        "model": "StandardScaler + LogisticRegression",
        "feature_names": ["f1", "f2"],
        "c_grid": [0.001, 0.01],
        "c_selection_metric": "inner_validation_roc_auc",
        "split_policy": "chronological WFO",
        "oos_event_count": 1,
        "oos_selected_count": 1,
        "oos_all_mean_net_r": -0.2,
        "oos_selected_mean_net_r": -0.1,
        "oos_validation_selected_uplift_net_r": 0.1,
        "oos_selected_fraction": 1.0,
        "scored_fold_count": 3,
        "folds": [{
            "fold": "fold_1",
            "status": "SCORED",
            "test_count": 1,
            "selected_count": 1,
            "all_mean_net_r": -0.2,
            "selected_mean_net_r": -0.1,
            "selected_minus_all_net_r": 0.1,
            "test_metrics": {"roc_auc": 0.5},
        }],
    }
    manifest = {
        "source_label_scope": "FUNDING_AWARE_PRICE_ONLY_NO_MARGIN_OR_LIQUIDATION",
        "locked_holdout_accessed": manifest_holdout,
        "raw_data_mutated": False,
        "source_sha256": ("b" if mismatch_hash else "a") * 64,
        "research_script_sha256": "c" * 64,
    }
    (root / "direction_aligned_report.json").write_text(json.dumps(report), encoding="utf-8")
    (root / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with (root / "oos_predictions.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=[
            "symbol", "side", "timeframe", "signal_time_ms", "exit_time_ms",
            "label", "net_r", "probability", "selected", "fold",
        ])
        writer.writeheader()
        writer.writerow({
            "symbol": "BTCUSDT", "side": "LONG", "timeframe": "15m",
            "signal_time_ms": signal_ms, "exit_time_ms": exit_ms,
            "label": 0, "net_r": -0.2, "probability": 0.34,
            "selected": True, "fold": "fold_1",
        })
    return root


def test_validate_safe_rejected_run_bundle(tmp_path: Path):
    bundle = validate_run_bundle(_write_bundle(tmp_path / "run"))
    assert bundle["prediction_count"] == 1
    assert bundle["labels_sha256"] == "a" * 64


def test_rejects_manifest_that_claims_holdout_access(tmp_path: Path):
    with pytest.raises(ValueError, match="locked_holdout_accessed=false"):
        validate_run_bundle(_write_bundle(tmp_path / "run", manifest_holdout=True))


def test_rejects_report_manifest_label_hash_mismatch(tmp_path: Path):
    with pytest.raises(ValueError, match="SHA-256 does not match"):
        validate_run_bundle(_write_bundle(tmp_path / "run", mismatch_hash=True))


def test_rejects_oos_event_at_locked_holdout_boundary(tmp_path: Path):
    with pytest.raises(ValueError, match="locked holdout timestamp"):
        validate_run_bundle(_write_bundle(
            tmp_path / "run", signal_ms=HOLDOUT_START_MS, exit_ms=HOLDOUT_START_MS + 900_000
        ))


def test_rejects_exit_into_locked_holdout(tmp_path: Path):
    with pytest.raises(ValueError, match="locked holdout timestamp"):
        validate_run_bundle(_write_bundle(
            tmp_path / "run", signal_ms=HOLDOUT_START_MS - 900_001,
            exit_ms=HOLDOUT_START_MS
        ))


def test_rejects_raw_staging_run_directory(tmp_path: Path):
    path = tmp_path / "raw-staging" / "run"
    with pytest.raises(ValueError, match="raw-staging"):
        validate_run_bundle(path)


def test_rejects_remote_tracking_without_explicit_opt_in():
    with pytest.raises(ValueError, match="tracking URI must be local"):
        _local_tracking_uri("https://mlflow.example.com", allow_remote=False)


def test_allows_local_tracking_uris():
    _local_tracking_uri("http://127.0.0.1:5000", allow_remote=False)
    _local_tracking_uri("sqlite:///C:/Vike_Data/mlflow/vike-v31/mlflow.db", allow_remote=False)
    _local_tracking_uri("file:./mlruns", allow_remote=False)


def test_extracts_report_metrics_and_fold_metrics(tmp_path: Path):
    bundle = validate_run_bundle(_write_bundle(tmp_path / "run"))
    metrics = _numeric_metrics(bundle)
    assert metrics["oos_events"] == 1.0
    assert metrics["oos_selected_uplift_net_r"] == pytest.approx(0.1)
    assert metrics["fold_1_roc_auc"] == pytest.approx(0.5)


def test_rejects_non_rejected_or_approved_candidate(tmp_path: Path):
    root = _write_bundle(tmp_path / "run")
    path = root / "direction_aligned_report.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    report["research_candidate_status"] = "STATISTICAL_GATES_PASS"
    path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ValueError, match="known rejected LR baseline"):
        validate_run_bundle(root)
