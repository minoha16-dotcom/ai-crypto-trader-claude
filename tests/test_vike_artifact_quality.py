import csv, hashlib, json
import pytest
from backend.vike_artifact_quality import QualityGateError, derive_export_quality_gates, sha256_file, _event_level_metrics
from backend.ml_shadow import FEATURE_NAMES

def make_inputs(tmp_path, cost_verdict="PASS", cost_positive=True, fees_slippage=True):
    dataset=tmp_path/"development.csv"
    fields=["signal_time_ms","feature_available_time_ms","matured_at_ms","training_eligible"]
    with dataset.open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=fields); w.writeheader()
        for i in range(240):
            ts=1700000000000+i*900000
            w.writerow({"signal_time_ms":ts,"feature_available_time_ms":ts,"matured_at_ms":ts+1,"training_eligible":1})
    facts={"dataset_sha256":sha256_file(dataset),"dataset_row_count":240,
           "max_signal_time_ms":1700000000000+239*900000,
           "max_matured_at_ms":1700000000001+239*900000}
    def fold(number):
        events=[{"event_key":f"BTCUSDT|LONG|{number}|{i}","net_r":0.05 if i<40 else 0.01,
                 "selected":i<40} for i in range(90)]
        return {"fold":number,"verdict":"EVALUATED","oos_count":90,"oos_events":events}
    report={"verdict":"GROUPED_RESEARCH_REPORT_ONLY","feature_names":list(FEATURE_NAMES),
            "development_cutoff_utc":"2026-05-01T00:00:00Z","locked_holdout_read":False,
            "forward_paper_data_used_for_training":False,"dataset_integrity":facts,
            "groups":[{"symbol":"BTCUSDT","side":"LONG","sample_count":240,
                       "fold_reports":[fold(1),fold(2),fold(3)]}]}
    report_path=tmp_path/"research.json"; report_path.write_text(json.dumps(report),encoding="utf-8")
    cost_path=tmp_path/"cost.json"
    cost_doc={"dataset_sha256":facts["dataset_sha256"],"cost_multiplier":2,"verdict":cost_verdict,
              "fees_and_slippage_both_multiplied":fees_slippage,
              "selected_net_expectancy_r":0.01 if cost_positive else -0.01}
    cost_path.write_text(json.dumps(cost_doc),encoding="utf-8")
    funding_path=tmp_path/"funding.json"
    funding_doc={"dataset_sha256":facts["dataset_sha256"],"records":240,"verified_records":240,
                 "missing_records":0,"verdict":"VERIFIED"}
    funding_path.write_text(json.dumps(funding_doc),encoding="utf-8")
    evidence={"research_report_sha256":sha256_file(report_path),
      "double_cost":{"dataset_sha256":facts["dataset_sha256"],"source_report_path":str(cost_path),
        "source_report_sha256":sha256_file(cost_path),"cost_multiplier":2,"verdict":cost_verdict,
        "fees_and_slippage_both_multiplied":fees_slippage,
        "selected_net_expectancy_r":0.01 if cost_positive else -0.01},
      "funding_provenance":{"dataset_sha256":facts["dataset_sha256"],"source_report_path":str(funding_path),
        "source_report_sha256":sha256_file(funding_path),"records":240,"verified_records":240,
        "missing_records":0,"verdict":"VERIFIED"}}
    evidence_path=tmp_path/"evidence.json"; evidence_path.write_text(json.dumps(evidence),encoding="utf-8")
    return dataset,report_path,report,evidence_path

def test_pooled_expectancy_uses_individual_selected_oos_events(tmp_path):
    _,_,report,_=make_inputs(tmp_path)
    events=[event for fold in report["groups"][0]["fold_reports"] for event in fold["oos_events"]]
    metrics=_event_level_metrics(events)
    assert metrics["selected_net_expectancy_r"]==pytest.approx(0.05)
    assert metrics["top_tercile_vs_all_oos_uplift_r"]>0
    assert metrics["uplift_ci_95_lower_r"]>0

def test_export_remains_blocked_until_independent_cost_producer_exists(tmp_path):
    dataset,report_path,report,evidence=make_inputs(tmp_path)
    with pytest.raises(QualityGateError,match="independent OOS fees"):
        derive_export_quality_gates(report,dataset_path=dataset,report_path=report_path,
                                    independent_evidence_path=evidence)

@pytest.mark.parametrize("kwargs",[
    {"cost_verdict":"FAIL"},{"cost_positive":False},{"fees_slippage":False}
])
def test_double_cost_gate_fails_closed(tmp_path,kwargs):
    dataset,report_path,report,evidence=make_inputs(tmp_path,**kwargs)
    with pytest.raises(QualityGateError,match="2x costs blocked"):
        derive_export_quality_gates(report,dataset_path=dataset,report_path=report_path,
                                    independent_evidence_path=evidence)

def test_rejects_wrong_verdict_feature_order_and_cutoff(tmp_path):
    dataset,report_path,report,evidence=make_inputs(tmp_path)
    for key,value in [("verdict","APPROVED"),("feature_names",["wrong"]),("development_cutoff_utc","2026-06-01T00:00:00Z")]:
        bad=dict(report); bad[key]=value
        with pytest.raises(QualityGateError):
            derive_export_quality_gates(bad,dataset_path=dataset,report_path=report_path,
                                        independent_evidence_path=evidence)

def test_rejects_report_byte_change_and_dataset_change(tmp_path):
    dataset,report_path,report,evidence=make_inputs(tmp_path)
    report_path.write_text(report_path.read_text()+" ",encoding="utf-8")
    with pytest.raises(QualityGateError,match="exact research report"):
        derive_export_quality_gates(report,dataset_path=dataset,report_path=report_path,
                                    independent_evidence_path=evidence)

def test_rejects_missing_event_level_records(tmp_path):
    dataset,report_path,report,evidence=make_inputs(tmp_path)
    report["groups"][0]["fold_reports"][0]["oos_events"]=[]
    with pytest.raises(QualityGateError):
        derive_export_quality_gates(report,dataset_path=dataset,report_path=report_path,
                                    independent_evidence_path=evidence)

def test_rejects_nonpositive_pooled_expectancy(tmp_path):
    dataset,report_path,report,evidence=make_inputs(tmp_path)
    for group in report["groups"]:
        for fold in group["fold_reports"]:
            for event in fold["oos_events"]:
                event["net_r"]=-0.1
    with pytest.raises(QualityGateError):
        derive_export_quality_gates(report,dataset_path=dataset,report_path=report_path,
                                    independent_evidence_path=evidence)
