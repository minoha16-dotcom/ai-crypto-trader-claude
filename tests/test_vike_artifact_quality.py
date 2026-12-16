import json
import pytest

from backend.vike_artifact_quality import QualityGateError, derive_export_quality_gates, sha256_file


def source_report():
    folds = [
        {"fold": i, "verdict": "EVALUATED", "uplift_net_r": 0.03,
         "top_tercile_mean_net_r": 0.04, "all_oos_mean_net_r": 0.01}
        for i in range(1, 4)
    ]
    return {
        "verdict": "GROUPED_RESEARCH_REPORT_ONLY",
        "feature_names": ["f1"],
        "development_cutoff_utc": "2026-05-01T00:00:00Z",
        "locked_holdout_read": False,
        "forward_paper_data_used_for_training": False,
        "groups": [{"symbol": "BTCUSDT", "side": "LONG", "sample_count": 240,
                    "fold_reports": folds, "uplift_bootstrap_95pct_lower": 0.01}],
        # This untrusted field must be ignored, even when every value says PASS.
        "quality_gates": {"walk_forward_folds": 999, "minimum_group_examples": 999,
                          "top_tercile_vs_all_oos_uplift_r": 999,
                          "selected_net_expectancy_r": 999, "uplift_ci_95_lower_r": 999,
                          "double_costs_pass": True, "funding_provenance_verified": True,
                          "holdout_excluded": True},
    }


def evidence_for(dataset):
    digest = sha256_file(dataset)
    return {
        "double_cost": {"dataset_sha256": digest, "source_report_sha256": "a" * 64,
                        "cost_multiplier": 2, "verdict": "PASS",
                        "selected_net_expectancy_r": 0.01},
        "funding_provenance": {"dataset_sha256": digest, "source_report_sha256": "b" * 64,
                              "records": 240, "verified_records": 240, "missing_records": 0,
                              "verdict": "VERIFIED"},
    }


def test_gates_are_derived_from_source_rows_and_independent_evidence(tmp_path):
    dataset = tmp_path / "development.csv"
    dataset.write_text("immutable fixture bytes", encoding="utf-8")
    result = derive_export_quality_gates(source_report(), dataset_path=dataset,
                                         independent_evidence=evidence_for(dataset))
    assert result["status"] == "PASSED"
    assert result["walk_forward_folds"] == 3
    assert result["minimum_group_examples"] == 240
    assert result["top_tercile_vs_all_oos_uplift_r"] == pytest.approx(0.03)
    assert result["selected_net_expectancy_r"] == pytest.approx(0.04)
    assert result["uplift_ci_95_lower_r"] == pytest.approx(0.01)
    assert result["dataset_sha256"] == sha256_file(dataset)


@pytest.mark.parametrize("mutation", [
    lambda r: r["groups"][0].update(sample_count=199),
    lambda r: r["groups"][0].update(fold_reports=r["groups"][0]["fold_reports"][:2]),
    lambda r: r["groups"][0]["fold_reports"][0].update(uplift_net_r=-0.1),
    lambda r: r["groups"][0]["fold_reports"][1].update(top_tercile_mean_net_r=-0.1),
    lambda r: r["groups"][0].update(uplift_bootstrap_95pct_lower=-0.001),
    lambda r: r.update(locked_holdout_read=True),
    lambda r: r.update(forward_paper_data_used_for_training=True),
])
def test_source_metric_tampering_blocks_export(tmp_path, mutation):
    dataset = tmp_path / "development.csv"
    dataset.write_text("dataset", encoding="utf-8")
    report = source_report()
    mutation(report)
    with pytest.raises(QualityGateError):
        derive_export_quality_gates(report, dataset_path=dataset,
                                    independent_evidence=evidence_for(dataset))


def test_hand_edited_quality_gates_cannot_override_failed_source_data(tmp_path):
    dataset = tmp_path / "development.csv"
    dataset.write_text("dataset", encoding="utf-8")
    report = source_report()
    report["groups"][0]["fold_reports"][0]["uplift_net_r"] = -1
    report["quality_gates"].update({"walk_forward_folds": 1000,
                                    "minimum_group_examples": 100000,
                                    "top_tercile_vs_all_oos_uplift_r": 10,
                                    "selected_net_expectancy_r": 10,
                                    "uplift_ci_95_lower_r": 10})
    with pytest.raises(QualityGateError):
        derive_export_quality_gates(report, dataset_path=dataset,
                                    independent_evidence=evidence_for(dataset))


def test_missing_independent_evidence_blocks_export(tmp_path):
    dataset = tmp_path / "development.csv"
    dataset.write_text("dataset", encoding="utf-8")
    with pytest.raises(QualityGateError, match="independent double_cost evidence"):
        derive_export_quality_gates(source_report(), dataset_path=dataset)


@pytest.mark.parametrize("key,change", [
    ("double_cost", {"verdict": "FAIL"}),
    ("double_cost", {"cost_multiplier": 1}),
    ("double_cost", {"selected_net_expectancy_r": -0.1}),
    ("funding_provenance", {"verdict": "UNVERIFIED"}),
    ("funding_provenance", {"missing_records": 1}),
    ("funding_provenance", {"verified_records": 239}),
])
def test_invalid_independent_evidence_blocks_export(tmp_path, key, change):
    dataset = tmp_path / "development.csv"
    dataset.write_text("dataset", encoding="utf-8")
    evidence = evidence_for(dataset)
    evidence[key].update(change)
    with pytest.raises(QualityGateError):
        derive_export_quality_gates(source_report(), dataset_path=dataset,
                                    independent_evidence=evidence)


def test_dataset_digest_mismatch_blocks_export(tmp_path):
    dataset = tmp_path / "development.csv"
    dataset.write_text("dataset", encoding="utf-8")
    evidence = evidence_for(dataset)
    evidence["double_cost"]["dataset_sha256"] = "0" * 64
    with pytest.raises(QualityGateError, match="digest mismatch"):
        derive_export_quality_gates(source_report(), dataset_path=dataset,
                                    independent_evidence=evidence)


def test_report_without_source_groups_is_rejected(tmp_path):
    dataset = tmp_path / "development.csv"
    dataset.write_text("dataset", encoding="utf-8")
    with pytest.raises(QualityGateError, match="grouped walk-forward"):
        derive_export_quality_gates({"quality_gates": source_report()["quality_gates"]},
                                    dataset_path=dataset,
                                    independent_evidence=evidence_for(dataset))
