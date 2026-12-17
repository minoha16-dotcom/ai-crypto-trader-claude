"""Strict, fail-closed research quality gates for Vike LR artifact export.

The exporter accepts only an explicit, auditable gate summary. Missing metrics,
unknown schemas, or failed gates are rejection conditions; this module never
approves a model for trading or enables runtime inference.
"""
from __future__ import annotations

REQUIRED_METRICS = {
    "walk_forward_folds",
    "minimum_group_examples",
    "top_tercile_vs_all_oos_uplift_r",
    "selected_net_expectancy_r",
    "uplift_ci_95_lower_r",
    "double_costs_pass",
    "funding_provenance_verified",
    "holdout_excluded",
}


class QualityGateError(ValueError):
    """Research report does not satisfy the frozen artifact-export contract."""


def validate_export_quality_gates(report: dict) -> dict:
    if not isinstance(report, dict):
        raise QualityGateError("research report must be a JSON object")
    gates = report.get("quality_gates")
    if not isinstance(gates, dict):
        raise QualityGateError("research report quality_gates object is required")
    missing = sorted(REQUIRED_METRICS - set(gates))
    if missing:
        raise QualityGateError("research report is missing quality gates: " + ", ".join(missing))

    folds = gates["walk_forward_folds"]
    examples = gates["minimum_group_examples"]
    if isinstance(folds, bool) or not isinstance(folds, int) or folds < 3:
        raise QualityGateError("quality gate failed: at least 3 walk-forward folds are required")
    if isinstance(examples, bool) or not isinstance(examples, int) or examples < 200:
        raise QualityGateError("quality gate failed: at least 200 examples per group are required")

    for key in ("top_tercile_vs_all_oos_uplift_r", "selected_net_expectancy_r", "uplift_ci_95_lower_r"):
        value = gates[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise QualityGateError(f"quality gate {key} must be numeric")
        if not float("-inf") < float(value) < float("inf") or float(value) <= 0:
            raise QualityGateError(f"quality gate failed: {key} must be finite and positive")

    for key in ("double_costs_pass", "funding_provenance_verified", "holdout_excluded"):
        if gates[key] is not True:
            raise QualityGateError(f"quality gate failed: {key} must be true")

    return {
        "status": "PASSED",
        "walk_forward_folds": folds,
        "minimum_group_examples": examples,
        "selected_net_expectancy_r": float(gates["selected_net_expectancy_r"]),
        "top_tercile_vs_all_oos_uplift_r": float(gates["top_tercile_vs_all_oos_uplift_r"]),
        "uplift_ci_95_lower_r": float(gates["uplift_ci_95_lower_r"]),
        "double_costs_pass": True,
        "funding_provenance_verified": True,
        "holdout_excluded": True,
    }
