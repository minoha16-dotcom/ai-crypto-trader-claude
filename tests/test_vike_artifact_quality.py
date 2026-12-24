import csv, hashlib, json
from pathlib import Path
import pytest
from backend.vike_artifact_quality import QualityGateError, derive_export_quality_gates, sha256_file, _event_level_metrics
from backend.ml_shadow import FEATURE_NAMES

def make_inputs(tmp_path, cost_verdict="PASS", cost_positive=True, fees_slippage=True):
    dataset=tmp_path/"development.csv"
    fields=["event_key","signal_time_ms","feature_available_time_ms","matured_at_ms","training_eligible","symbol","side","gross_r","fees_r","slippage_r","funding_r","net_r"]
    events_by_fold=[]
    rows=[]
    for fold_number in range(1,4):
        fold_events=[]
        for i in range(90):
            ts=1700000000000+((fold_number-1)*90+i)*900000
            key=f"BTCUSDT|LONG|{fold_number}|{i}"
            net=0.05 if i<40 else 0.01
            gross=net+0.01
            row={"event_key":key,"signal_time_ms":ts,"feature_available_time_ms":ts,
                 "matured_at_ms":ts+1,"training_eligible":1,"symbol":"BTCUSDT","side":"LONG",
                 "gross_r":gross,"fees_r":0.005,"slippage_r":0.005,"funding_r":0.0,"net_r":net}
            rows.append(row)
            fold_events.append({"event_key":key,"symbol":"BTCUSDT","side":"LONG","signal_time_ms":ts,
                "gross_r":gross,"fees_r":0.005,"slippage_r":0.005,"funding_r":0.0,
                "net_r":net,"selected":i<40})
        events_by_fold.append(fold_events)
    with dataset.open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=fields); w.writeheader(); w.writerows(rows)
    facts={"dataset_sha256":sha256_file(dataset),"dataset_row_count":270,
           "max_signal_time_ms":rows[-1]["signal_time_ms"],"max_matured_at_ms":rows[-1]["matured_at_ms"]}
    def fold(number):
        events=events_by_fold[number-1]
        return {"fold":number,"verdict":"EVALUATED","oos_count":len(events),"oos_events":events}
    report={"verdict":"GROUPED_RESEARCH_REPORT_ONLY","feature_names":list(FEATURE_NAMES),
            "development_cutoff_utc":"2026-05-01T00:00:00Z","locked_holdout_read":False,
            "forward_paper_data_used_for_training":False,"dataset_integrity":facts,
            "groups":[{"symbol":"BTCUSDT","side":"LONG","sample_count":270,
                       "fold_reports":[fold(1),fold(2),fold(3)]}]}
    report_path=tmp_path/"research.json"; report_path.write_text(json.dumps(report),encoding="utf-8")
    # Build a real producer report from the same exact event set.
    import subprocess, sys
    cost_path=tmp_path/"cost.json"
    producer=Path(__file__).resolve().parents[1]/"scripts"/"vike_oos_double_cost_stress.py"
    subprocess.run([sys.executable,str(producer),"--dataset",str(dataset),"--research-report",str(report_path),"--output",str(cost_path)],check=cost_verdict=="PASS")
    if cost_verdict!="PASS":
        cost_doc=json.loads(cost_path.read_text()); cost_doc["verdict"]="FAIL"; cost_path.write_text(json.dumps(cost_doc))
    cost_doc=json.loads(cost_path.read_text())
    if not cost_positive:
        cost_doc["selected_net_expectancy_r"]=-0.01; cost_doc["verdict"]="FAIL"; cost_path.write_text(json.dumps(cost_doc))
    if not fees_slippage:
        cost_doc["fees_and_slippage_both_multiplied"]=False; cost_doc["verdict"]="FAIL"; cost_path.write_text(json.dumps(cost_doc))
    funding_path=tmp_path/"funding.json"
    funding_doc={"dataset_sha256":facts["dataset_sha256"],"records":270,"verified_records":270,
                 "missing_records":0,"verdict":"VERIFIED"}
    funding_path.write_text(json.dumps(funding_doc),encoding="utf-8")
    evidence={"research_report_sha256":sha256_file(report_path),
      "double_cost":{"dataset_sha256":facts["dataset_sha256"],"source_report_path":str(cost_path),
        "source_report_sha256":sha256_file(cost_path),"producer_script_sha256":sha256_file(producer),
        "research_report_sha256":cost_doc["research_report_sha256"],"oos_event_set_sha256":cost_doc["oos_event_set_sha256"],
        "event_count":cost_doc["event_count"],"cost_multiplier":2,"verdict":cost_doc["verdict"],
        "fees_and_slippage_both_multiplied":cost_doc["fees_and_slippage_both_multiplied"],
        "selected_net_expectancy_r":cost_doc["selected_net_expectancy_r"],
        "selected_net_expectancy_ci_95_lower_r":cost_doc["selected_net_expectancy_ci_95_lower_r"],
        "selected_vs_all_uplift_r_2x":cost_doc["selected_vs_all_uplift_r_2x"],
        "uplift_ci_95_lower_r_2x":cost_doc["uplift_ci_95_lower_r_2x"],
        "temporal_bucket_count":cost_doc["temporal_bucket_count"],
        "temporal_contiguous_run_count":cost_doc["temporal_contiguous_run_count"],
        "temporal_independent_block_count":cost_doc["temporal_independent_block_count"]},
      "funding_provenance":{"dataset_sha256":facts["dataset_sha256"],"source_report_path":str(funding_path),
        "source_report_sha256":sha256_file(funding_path),"records":270,"verified_records":270,
        "missing_records":0,"verdict":"VERIFIED"}}
    evidence_path=tmp_path/"evidence.json"; evidence_path.write_text(json.dumps(evidence),encoding="utf-8")
    return dataset,report_path,report,evidence_path

def test_pooled_expectancy_uses_individual_selected_oos_events(tmp_path):
    _,_,report,_=make_inputs(tmp_path)
    events=[event for fold in report["groups"][0]["fold_reports"] for event in fold["oos_events"]]
    metrics=_event_level_metrics(events)
    assert metrics["selected_net_expectancy_r"]==pytest.approx(0.05)
    assert metrics["top_tercile_vs_all_oos_uplift_r"]>0
    assert metrics["selected_net_expectancy_ci_95_lower_r"]>0
    assert metrics["uplift_ci_95_lower_r"]>0
    assert metrics["temporal_bucket_count"] >= 6

def test_export_quality_gate_accepts_fully_bound_event_level_evidence(tmp_path):
    dataset,report_path,report,evidence=make_inputs(tmp_path)
    result=derive_export_quality_gates(report,dataset_path=dataset,report_path=report_path,
                                       independent_evidence_path=evidence)
    assert result["status"] == "PASSED"
    assert result["double_costs_pass"] is True
    assert result["selected_net_expectancy_ci_95_lower_r"] > 0
    assert result["double_cost_selected_net_expectancy_ci_95_lower_r"] > 0
    assert result["double_cost_uplift_ci_95_lower_r"] > 0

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


def test_rejects_duplicate_oos_event_key(tmp_path):
    dataset,report_path,report,evidence=make_inputs(tmp_path)
    report["groups"][0]["fold_reports"][1]["oos_events"][0] = dict(report["groups"][0]["fold_reports"][0]["oos_events"][0])
    with pytest.raises(QualityGateError,match="duplicated"):
        derive_export_quality_gates(report,dataset_path=dataset,report_path=report_path,independent_evidence_path=evidence)

def test_rejects_foreign_oos_event_key(tmp_path):
    dataset,report_path,report,evidence=make_inputs(tmp_path)
    report["groups"][0]["fold_reports"][0]["oos_events"][0]["event_key"] = "FOREIGN"
    with pytest.raises(QualityGateError,match="missing from eligible dataset"):
        derive_export_quality_gates(report,dataset_path=dataset,report_path=report_path,independent_evidence_path=evidence)

def test_rejects_oos_component_mismatch(tmp_path):
    dataset,report_path,report,evidence=make_inputs(tmp_path)
    report["groups"][0]["fold_reports"][0]["oos_events"][0]["fees_r"] += 0.01
    with pytest.raises(QualityGateError,match="accounting component mismatch"):
        derive_export_quality_gates(report,dataset_path=dataset,report_path=report_path,independent_evidence_path=evidence)

def test_rejects_2x_cost_event_set_mismatch(tmp_path):
    dataset,report_path,report,evidence=make_inputs(tmp_path)
    doc=json.loads(evidence.read_text()); cost=Path(doc["double_cost"]["source_report_path"])
    cost_doc=json.loads(cost.read_text()); cost_doc["events"].pop(); cost.write_text(json.dumps(cost_doc))
    doc["double_cost"]["source_report_sha256"]=sha256_file(cost)
    evidence.write_text(json.dumps(doc))
    with pytest.raises(QualityGateError,match="event-level cost evidence is incomplete"):
        derive_export_quality_gates(report,dataset_path=dataset,report_path=report_path,independent_evidence_path=evidence)


def test_rejects_nonpositive_double_cost_confidence_bounds(tmp_path):
    dataset,report_path,report,evidence=make_inputs(tmp_path)
    doc=json.loads(evidence.read_text())
    cost_path=Path(doc["double_cost"]["source_report_path"])
    cost_doc=json.loads(cost_path.read_text())
    cost_doc["selected_net_expectancy_ci_95_lower_r"]=-0.001
    cost_path.write_text(json.dumps(cost_doc),encoding="utf-8")
    doc["double_cost"]["source_report_sha256"]=sha256_file(cost_path)
    doc["double_cost"]["selected_net_expectancy_ci_95_lower_r"]=-0.001
    evidence.write_text(json.dumps(doc),encoding="utf-8")
    with pytest.raises(QualityGateError,match="2x costs blocked|2x-cost"):
        derive_export_quality_gates(report,dataset_path=dataset,report_path=report_path,
                                    independent_evidence_path=evidence)


def test_rejects_unknown_training_eligibility_in_dataset(tmp_path):
    dataset,report_path,report,evidence=make_inputs(tmp_path)
    rows=list(csv.DictReader(dataset.open()))
    rows[0]["training_eligible"]="yes"
    with dataset.open("w",newline="") as stream:
        writer=csv.DictWriter(stream,fieldnames=rows[0].keys())
        writer.writeheader(); writer.writerows(rows)
    with pytest.raises(QualityGateError,match="training_eligible"):
        derive_export_quality_gates(report,dataset_path=dataset,report_path=report_path,
                                    independent_evidence_path=evidence)


def test_quality_gate_rejects_event_in_wrong_symbol_group(tmp_path):
    dataset, report_path, report, evidence_path = make_inputs(tmp_path)
    report["groups"][0]["symbol"] = "ETHUSDT"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    evidence_doc = json.loads(evidence_path.read_text(encoding="utf-8"))
    evidence_doc["research_report_sha256"] = sha256_file(report_path)
    evidence_path.write_text(json.dumps(evidence_doc), encoding="utf-8")
    with pytest.raises(QualityGateError, match="symbol"):
        derive_export_quality_gates(report, dataset_path=dataset, report_path=report_path,
                                    independent_evidence_path=evidence_path)


def test_quality_gate_rejects_event_in_wrong_side_group(tmp_path):
    dataset, report_path, report, evidence_path = make_inputs(tmp_path)
    report["groups"][0]["side"] = "SHORT"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    evidence_doc = json.loads(evidence_path.read_text(encoding="utf-8"))
    evidence_doc["research_report_sha256"] = sha256_file(report_path)
    evidence_path.write_text(json.dumps(evidence_doc), encoding="utf-8")
    with pytest.raises(QualityGateError, match="side"):
        derive_export_quality_gates(report, dataset_path=dataset, report_path=report_path,
                                    independent_evidence_path=evidence_path)
