"""Fail-closed, evidence-derived Vike LR export gates."""
from __future__ import annotations
import csv, hashlib, json, math
from pathlib import Path
from typing import Any
import numpy as np
from backend.ml_shadow import FEATURE_NAMES

CUTOFF_UTC = "2026-05-01T00:00:00Z"
CUTOFF_MS = 1777593600000
class QualityGateError(ValueError):
    """Research evidence is missing, inconsistent, or fails a frozen gate."""

def sha256_file(path):
    h=hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""): h.update(chunk)
    return h.hexdigest()

def _number(v, name):
    if isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(float(v)):
        raise QualityGateError(f"{name} must be finite numeric")
    return float(v)

def _digest(v,name):
    if not isinstance(v,str) or len(v)!=64 or any(c not in "0123456789abcdef" for c in v):
        raise QualityGateError(f"{name} must be a lowercase SHA-256")
    return v

def _dataset_facts(path):
    h=sha256_file(path); count=0; max_signal=-1; max_matured=-1
    with Path(path).open(newline="",encoding="utf-8-sig") as f:
        reader=csv.DictReader(f)
        required={"signal_time_ms","feature_available_time_ms","matured_at_ms","training_eligible"}
        if not required.issubset(reader.fieldnames or []):
            raise QualityGateError("dataset is missing timestamp/eligibility columns")
        for row in reader:
            count+=1
            ts=int(row["signal_time_ms"]); available=int(row["feature_available_time_ms"]); matured=int(row["matured_at_ms"])
            if ts>=CUTOFF_MS or available>=CUTOFF_MS or matured>=CUTOFF_MS:
                raise QualityGateError("dataset contains locked holdout/post-cutoff timestamps")
            if available>ts: raise QualityGateError("dataset contains feature-time leakage")
            max_signal=max(max_signal,ts); max_matured=max(max_matured,matured)
    if not count: raise QualityGateError("dataset is empty")
    return {"dataset_sha256":h,"dataset_row_count":count,"max_signal_time_ms":max_signal,"max_matured_at_ms":max_matured}

def _evidence_item(evidence,name,dataset_sha,evidence_path):
    item=evidence.get(name)
    if not isinstance(item,dict): raise QualityGateError(f"independent {name} evidence is required")
    if item.get("dataset_sha256")!=dataset_sha: raise QualityGateError(f"{name} dataset digest mismatch")
    source=item.get("source_report_path")
    if not isinstance(source,str) or not Path(source).is_file():
        raise QualityGateError(f"{name} source_report_path must identify an existing report file")
    if sha256_file(source)!=_digest(item.get("source_report_sha256"),f"{name}.source_report_sha256"):
        raise QualityGateError(f"{name} source report hash does not match file bytes")
    try: source_doc=json.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError,json.JSONDecodeError) as exc: raise QualityGateError(f"{name} source report is not valid JSON") from exc
    fields=("dataset_sha256","cost_multiplier","verdict","fees_and_slippage_both_multiplied","selected_net_expectancy_r") if name=="double_cost" else ("dataset_sha256","records","verified_records","missing_records","verdict")
    for field in fields:
        if source_doc.get(field)!=item.get(field):
            raise QualityGateError(f"{name} evidence field {field} does not match source report contents")
    return item

def _bootstrap_uplift(events, iterations=5000, seed=17):
    selected=np.asarray([e["net_r"] for e in events if e["selected"]],dtype=float)
    all_values=np.asarray([e["net_r"] for e in events],dtype=float)
    if len(selected)<2 or len(all_values)<2: raise QualityGateError("insufficient event-level OOS observations for bootstrap CI")
    rng=np.random.default_rng(seed); n=len(events); draws=np.empty(iterations)
    for i in range(iterations):
        sample=[events[j] for j in rng.integers(0,n,size=n)]
        a=[e["net_r"] for e in sample if e["selected"]]
        if not a: draws[i]=float("-inf")
        else: draws[i]=float(np.mean(a)-np.mean([e["net_r"] for e in sample]))
    return float(np.quantile(draws[np.isfinite(draws)],0.025))

def _event_level_metrics(events):
    selected=[e["net_r"] for e in events if e["selected"]]
    if not selected: raise QualityGateError("no selected Top-Tercile OOS events")
    expectancy=float(np.mean(selected))
    uplift=expectancy-float(np.mean([e["net_r"] for e in events]))
    ci=_bootstrap_uplift(events)
    return {"selected_net_expectancy_r":expectancy,"top_tercile_vs_all_oos_uplift_r":uplift,
            "uplift_ci_95_lower_r":ci}

def derive_export_quality_gates(report, *, dataset_path, report_path, independent_evidence_path):
    if not isinstance(report,dict): raise QualityGateError("research report must be a JSON object")
    if report.get("verdict")!="GROUPED_RESEARCH_REPORT_ONLY": raise QualityGateError("unexpected research report verdict")
    if report.get("feature_names")!=list(FEATURE_NAMES): raise QualityGateError("research report feature order does not match runtime schema")
    if report.get("development_cutoff_utc")!=CUTOFF_UTC: raise QualityGateError("development cutoff mismatch")
    if report.get("locked_holdout_read") is not False or report.get("forward_paper_data_used_for_training") is not False:
        raise QualityGateError("holdout exclusion is not explicitly proven")
    facts=_dataset_facts(dataset_path)
    if report.get("dataset_integrity")!=facts: raise QualityGateError("research report dataset hash/row-count/timestamp facts mismatch")
    report_digest=sha256_file(report_path)
    evidence=json.loads(Path(independent_evidence_path).read_text(encoding="utf-8"))
    if not isinstance(evidence,dict): raise QualityGateError("independent evidence must be a JSON object")
    if evidence.get("research_report_sha256")!=report_digest:
        raise QualityGateError("independent evidence is not bound to the exact research report bytes")
    groups=report.get("groups")
    if not isinstance(groups,list) or not groups: raise QualityGateError("grouped walk-forward groups are required")
    all_events=[]; min_examples=10**18; min_folds=10**18
    for group in groups:
        if not isinstance(group,dict): raise QualityGateError("invalid group record")
        n=group.get("sample_count"); folds=group.get("fold_reports")
        if isinstance(n,bool) or not isinstance(n,int) or n<200: raise QualityGateError("every group requires 200+ examples")
        if not isinstance(folds,list): raise QualityGateError("group fold_reports are required")
        evaluated=[f for f in folds if isinstance(f,dict) and f.get("verdict")=="EVALUATED"]
        if len(evaluated)<3: raise QualityGateError("every group requires 3+ evaluated OOS folds")
        group_events=[]
        for fold in evaluated:
            ev=fold.get("oos_events")
            if not isinstance(ev,list) or not ev: raise QualityGateError("event-level OOS records are required in every evaluated fold")
            if len(ev)!=fold.get("oos_count"): raise QualityGateError("OOS event count does not match fold count")
            group_events.extend(ev)
        if len(group_events)==0 or any(not isinstance(e,dict) or not isinstance(e.get("selected"),bool) or _number(e.get("net_r"),"event net_r")!=e.get("net_r") for e in group_events):
            raise QualityGateError("invalid event-level OOS observations")
        if any(e["net_r"]<=-1e9 for e in group_events): raise QualityGateError("invalid OOS net return")
        selected=[e["net_r"] for e in group_events if e["selected"]]
        if not selected: raise QualityGateError("group has no selected Top-Tercile OOS events")
        group_expectancy=float(np.mean(selected))
        if group_expectancy<=0: raise QualityGateError("every group's pooled Top-Tercile OOS expectancy must be positive")
        uplift=float(np.mean(selected)-np.mean([e["net_r"] for e in group_events]))
        if uplift<=0: raise QualityGateError("every group's pooled event-level OOS uplift must be positive")
        min_examples=min(min_examples,n); min_folds=min(min_folds,len(evaluated)); all_events.extend(group_events)
    pooled_metrics=_event_level_metrics(all_events)
    pooled_expectancy=pooled_metrics["selected_net_expectancy_r"]
    pooled_uplift=pooled_metrics["top_tercile_vs_all_oos_uplift_r"]
    ci=pooled_metrics["uplift_ci_95_lower_r"]
    if pooled_expectancy<=0 or pooled_uplift<=0 or ci<=0:
        raise QualityGateError("pooled event-level OOS expectancy/uplift/95% CI failed")
    producer_path=Path(__file__).resolve().parents[1]/"scripts"/"vike_oos_double_cost_stress.py"
    if not producer_path.is_file():
        raise QualityGateError("2x costs blocked: independent OOS fees+slippage producer has not been implemented")
    double=_evidence_item(evidence,"double_cost",facts["dataset_sha256"],independent_evidence_path)
    if double.get("producer_script_sha256")!=sha256_file(producer_path):
        raise QualityGateError("2x costs blocked: evidence was not produced by the reviewed OOS cost-stress script")
    if double.get("verdict")!="PASS" or double.get("cost_multiplier")!=2 or double.get("fees_and_slippage_both_multiplied") is not True:
        raise QualityGateError("2x costs blocked: independent fees+slippage stress PASS is required")
    if _number(double.get("selected_net_expectancy_r"),"2x selected expectancy")<=0:
        raise QualityGateError("2x-cost selected Top-Tercile expectancy must be positive")
    funding=_evidence_item(evidence,"funding_provenance",facts["dataset_sha256"],independent_evidence_path)
    records,verified,missing=(funding.get(k) for k in ("records","verified_records","missing_records"))
    if any(isinstance(v,bool) or not isinstance(v,int) for v in (records,verified,missing)) or records<=0 or verified!=records or missing!=0 or funding.get("verdict")!="VERIFIED":
        raise QualityGateError("funding provenance is incomplete or unverified")
    return {"status":"PASSED","dataset_integrity":facts,"research_report_sha256":sha256_file(report_path),
      "independent_evidence_sha256":sha256_file(independent_evidence_path),
      "walk_forward_folds":min_folds,"minimum_group_examples":min_examples,
      "top_tercile_vs_all_oos_uplift_r":pooled_uplift,"selected_net_expectancy_r":pooled_expectancy,
      "uplift_ci_95_lower_r":ci,"double_costs_pass":True,
      "double_cost_source_report_sha256":double["source_report_sha256"],
      "funding_provenance_verified":True,"funding_source_report_sha256":funding["source_report_sha256"],
      "holdout_excluded":True}
