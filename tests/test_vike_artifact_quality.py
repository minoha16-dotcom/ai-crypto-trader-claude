import pytest

from backend.vike_artifact_quality import QualityGateError, validate_export_quality_gates


def passing_report():
    return {
        "quality_gates": {
            "walk_forward_folds": 3,
            "minimum_group_examples": 200,
            "top_tercile_vs_all_oos_uplift_r": 0.01,
            "selected_net_expectancy_r": 0.02,
            "uplift_ci_95_lower_r": 0.001,
            "double_costs_pass": True,
            "funding_provenance_verified": True,
            "holdout_excluded": True,
        }
    }


def test_all_explicit_quality_gates_must_pass():
    result = validate_export_quality_gates(passing_report())
    assert result["status"] == "PASSED"
    assert result["holdout_excluded"] is True


@pytest.mark.parametrize("key,value", [
    ("walk_forward_folds", 2),
    ("minimum_group_examples", 199),
    ("top_tercile_vs_all_oos_uplift_r", 0.0),
    ("selected_net_expectancy_r", -0.01),
    ("uplift_ci_95_lower_r", -0.001),
    ("double_costs_pass", False),
    ("funding_provenance_verified", False),
    ("holdout_excluded", False),
])
def test_failed_quality_gate_blocks_export(key, value):
    report = passing_report()
    report["quality_gates"][key] = value
    with pytest.raises(QualityGateError):
        validate_export_quality_gates(report)


def test_missing_quality_gate_blocks_export():
    report = passing_report()
    del report["quality_gates"]["funding_provenance_verified"]
    with pytest.raises(QualityGateError, match="missing quality gates"):
        validate_export_quality_gates(report)


def test_non_object_report_blocks_export():
    with pytest.raises(QualityGateError):
        validate_export_quality_gates([])
