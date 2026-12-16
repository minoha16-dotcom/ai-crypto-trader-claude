"""Evidence-derived, fail-closed quality gates for Vike LR export.

Never trust a caller-supplied quality_gates dictionary. Metrics are derived
from the grouped walk-forward report; independent cost/funding evidence must
be supplied as structured reports tied to the same dataset digest.
"""
from __future__ import annotations
import hashlib
import math
from pathlib import Path
from typing import Any

CUTOFF_UTC = "2026-05-01T00:00:00Z"

class QualityGateError(ValueError):
    """Research evidence is missing, inconsistent, or fails a frozen gate."""

def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

def _finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QualityGateError(f"{label} must be numeric")
    value = float(value)
    if not math.isfinite(value):
        raise QualityGateError(f"{label} must be finite")
    return value

def _read_evidence(evidence: dict, name: str, dataset_sha256: str) -> dict:
    item = evidence.get(name)
    if not isinstance(item, dict):
        raise QualityGateError(f"independent {name} evidence is required")
    if item.get("dataset_sha256") != dataset_sha256:
        raise QualityGateError(f"{name} evidence dataset digest mismatch")
    digest = item.get("source_report_sha256")
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise QualityGateError(f"{name} evidence must identify its source report by SHA-256")
    return item

def derive_export_quality_gates(report: dict, *, dataset_path: str | Path,
                                independent_evidence: dict | None = None) -> dict:
    """Derive metrics from raw research outputs; never consume report.quality_gates."""
    if not isinstance(report, dict):
        raise QualityGateError("research report must be a JSON object")
    dataset_path = Path(dataset_path)
    if not dataset_path.is_file():
        raise QualityGateError("the exact research dataset file is required")
    dataset_sha = sha256_file(dataset_path)
    groups = report.get("groups")
    if not isinstance(groups, list) or not groups:
        raise QualityGateError("grouped walk-forward source report is required")
    qualified = []
    for group in groups:
        if not isinstance(group, dict):
            raise QualityGateError("invalid group record")
        count, folds = group.get("sample_count"), group.get("fold_reports")
        if isinstance(count, bool) or not isinstance(count, int):
            raise QualityGateError("group sample_count must be an integer")
        if not isinstance(folds, list):
            raise QualityGateError("group fold_reports are required")
        evaluated = [f for f in folds if isinstance(f, dict) and f.get("verdict") == "EVALUATED"]
        if count < 200 or len(evaluated) < 3:
            raise QualityGateError("every exported group requires 200 examples and 3 evaluated OOS folds")
        uplifts = [_finite_number(f.get("uplift_net_r"), "fold uplift") for f in evaluated]
        selected = [_finite_number(f.get("top_tercile_mean_net_r"), "top tercile expectancy") for f in evaluated]
        if any(v <= 0 for v in uplifts):
            raise QualityGateError("every OOS fold must have positive top-tercile uplift")
        lower = _finite_number(group.get("uplift_bootstrap_95pct_lower"), "bootstrap lower bound")
        if lower <= 0:
            raise QualityGateError("every group must have a positive 95% bootstrap lower bound")
        qualified.append({"sample_count": count, "fold_count": len(evaluated),
                          "uplifts": uplifts, "selected": selected, "ci_lower": lower})
    min_examples = min(g["sample_count"] for g in qualified)
    min_folds = min(g["fold_count"] for g in qualified)
    uplift = min(sum(g["uplifts"]) / len(g["uplifts"]) for g in qualified)
    selected_expectancy = min(sum(g["selected"]) / len(g["selected"]) for g in qualified)
    ci_lower = min(g["ci_lower"] for g in qualified)
    if uplift <= 0 or selected_expectancy <= 0 or ci_lower <= 0:
        raise QualityGateError("derived OOS performance gates failed")

    evidence = independent_evidence if isinstance(independent_evidence, dict) else {}
    double_cost = _read_evidence(evidence, "double_cost", dataset_sha)
    if double_cost.get("cost_multiplier") != 2 or double_cost.get("verdict") != "PASS":
        raise QualityGateError("independent double-cost evaluation must pass at 2x costs")
    if _finite_number(double_cost.get("selected_net_expectancy_r"), "double-cost selected expectancy") <= 0:
        raise QualityGateError("double-cost selected expectancy must be positive")

    funding = _read_evidence(evidence, "funding_provenance", dataset_sha)
    records, verified, missing = (funding.get(k) for k in ("records", "verified_records", "missing_records"))
    if any(isinstance(v, bool) or not isinstance(v, int) for v in (records, verified, missing)):
        raise QualityGateError("funding evidence record counts must be integers")
    if records <= 0 or verified != records or missing != 0 or funding.get("verdict") != "VERIFIED":
        raise QualityGateError("funding provenance is incomplete or unverified")

    if report.get("development_cutoff_utc") != CUTOFF_UTC or report.get("locked_holdout_read") is not False:
        raise QualityGateError("development report does not prove the frozen holdout exclusion")
    if report.get("forward_paper_data_used_for_training") is not False:
        raise QualityGateError("forward Paper data must be explicitly excluded from training")

    return {
        "status": "PASSED", "dataset_sha256": dataset_sha,
        "walk_forward_folds": min_folds, "minimum_group_examples": min_examples,
        "top_tercile_vs_all_oos_uplift_r": uplift,
        "selected_net_expectancy_r": selected_expectancy,
        "uplift_ci_95_lower_r": ci_lower, "double_costs_pass": True,
        "double_cost_source_report_sha256": double_cost["source_report_sha256"],
        "funding_provenance_verified": True,
        "funding_source_report_sha256": funding["source_report_sha256"],
        "holdout_excluded": True,
    }
