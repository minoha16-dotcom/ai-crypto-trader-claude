"""Fail-closed, evidence-derived Vike LR export gates."""
from __future__ import annotations
import csv, hashlib, json, math
from pathlib import Path
from typing import Any
import numpy as np
from backend.ml_shadow import FEATURE_NAMES
from backend.vike_statistical_evidence import (
    StatisticalEvidenceError, parse_training_eligible, temporal_block_bootstrap_metrics, validate_group_identity,
)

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
    h=sha256_file(path); count=0; max_signal=-1; max_matured=-1; event_index={}
    with Path(path).open(newline="",encoding="utf-8-sig") as f:
        reader=csv.DictReader(f)
        required={"event_key","signal_time_ms","feature_available_time_ms","matured_at_ms","training_eligible","symbol","side","gross_r","fees_r","slippage_r","funding_r","net_r"}
        if not required.issubset(reader.fieldnames or []):
            raise QualityGateError("dataset is missing event identity/accounting/timestamp columns")
        for row in reader:
            count+=1
            key=row["event_key"].strip()
            if not key or key in event_index: raise QualityGateError("dataset contains missing or duplicate event_key")
            ts=int(row["signal_time_ms"]); available=int(row["feature_available_time_ms"]); matured=int(row["matured_at_ms"])
            if ts>=CUTOFF_MS or available>=CUTOFF_MS or matured>=CUTOFF_MS:
                raise QualityGateError("dataset contains locked holdout/post-cutoff timestamps")
            if available>ts: raise QualityGateError("dataset contains feature-time leakage")
            try:
                components={k:_number(float(row[k]),"dataset "+k) for k in ("gross_r","fees_r","slippage_r","funding_r","net_r")}
            except (TypeError,ValueError,OverflowError) as exc:
                raise QualityGateError("dataset accounting component is missing or invalid: "+key) from exc
            expected=components["gross_r"]-components["fees_r"]-components["slippage_r"]-components["funding_r"]
            if not math.isclose(components["net_r"],expected,rel_tol=1e-9,abs_tol=1e-10):
                raise QualityGateError("dataset NetR accounting mismatch: "+key)
            try:
                eligible = parse_training_eligible(row["training_eligible"].strip(), context="dataset training_eligible")
            except StatisticalEvidenceError as exc:
                raise QualityGateError(str(exc)) from exc
            event_index[key]={"symbol":row["symbol"].upper(),"side":row["side"].upper(),"signal_time_ms":ts,
                              "training_eligible":"1" if eligible else "0",**components}
            max_signal=max(max_signal,ts); max_matured=max(max_matured,matured)
    if not count: raise QualityGateError("dataset is empty")
    return {"dataset_sha256":h,"dataset_row_count":count,"max_signal_time_ms":max_signal,
            "max_matured_at_ms":max_matured,"_event_index":event_index}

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
    fields=("dataset_sha256","research_report_sha256","oos_event_set_sha256","event_count","cost_multiplier","verdict","fees_and_slippage_both_multiplied","selected_net_expectancy_r","selected_net_expectancy_ci_95_lower_r","selected_vs_all_uplift_r_2x","uplift_ci_95_lower_r_2x","temporal_bucket_count","temporal_contiguous_run_count","temporal_independent_block_count") if name=="double_cost" else ("dataset_sha256","records","verified_records","missing_records","verdict")
    for field in fields:
        if source_doc.get(field)!=item.get(field):
            raise QualityGateError(f"{name} evidence field {field} does not match source report contents")
    return item

def _event_level_metrics(events):
    selected=[e["net_r"] for e in events if e["selected"]]
    if not selected: raise QualityGateError("no selected Top-Tercile OOS events")
    expectancy=float(np.mean(selected))
    uplift=expectancy-float(np.mean([e["net_r"] for e in events]))
    try:
        ci=temporal_block_bootstrap_metrics(events)
    except StatisticalEvidenceError as exc:
        raise QualityGateError(str(exc)) from exc
    return {"selected_net_expectancy_r":expectancy,"top_tercile_vs_all_oos_uplift_r":uplift,
            "selected_net_expectancy_ci_95_lower_r":ci["selected_net_expectancy_ci_95_lower_r"],
            "uplift_ci_95_lower_r":ci["uplift_ci_95_lower_r"],
            "temporal_bucket_count":ci["bucket_count"],"temporal_contiguous_run_count":ci["contiguous_run_count"],
            "temporal_independent_block_count":ci["independent_block_count"],"temporal_block_size_buckets":ci["block_size_buckets"]}

def _event_set_sha256(events):
    payload="\n".join(sorted(e["event_key"] for e in events)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()

def derive_export_quality_gates(report, *, dataset_path, report_path, independent_evidence_path):
    if not isinstance(report,dict): raise QualityGateError("research report must be a JSON object")
    if report.get("verdict")!="GROUPED_RESEARCH_REPORT_ONLY": raise QualityGateError("unexpected research report verdict")
    if report.get("feature_names")!=list(FEATURE_NAMES): raise QualityGateError("research report feature order does not match runtime schema")
    if report.get("development_cutoff_utc")!=CUTOFF_UTC: raise QualityGateError("development cutoff mismatch")
    if report.get("locked_holdout_read") is not False or report.get("forward_paper_data_used_for_training") is not False:
        raise QualityGateError("holdout exclusion is not explicitly proven")
    facts=_dataset_facts(dataset_path)
    public_facts={k:v for k,v in facts.items() if not k.startswith("_")}
    if report.get("dataset_integrity")!=public_facts: raise QualityGateError("research report dataset hash/row-count/timestamp facts mismatch")
    report_digest=sha256_file(report_path)
    evidence=json.loads(Path(independent_evidence_path).read_text(encoding="utf-8"))
    if not isinstance(evidence,dict): raise QualityGateError("independent evidence must be a JSON object")
    if evidence.get("research_report_sha256")!=report_digest:
        raise QualityGateError("independent evidence is not bound to the exact research report bytes")
    event_index=facts.pop("_event_index")
    groups=report.get("groups")
    if not isinstance(groups,list) or not groups: raise QualityGateError("grouped walk-forward groups are required")
    all_events=[]; seen_keys=set(); min_examples=10**18; min_folds=10**18
    for group in groups:
        if not isinstance(group,dict): raise QualityGateError("invalid group record")
        n=group.get("sample_count"); folds=group.get("fold_reports")
        if not isinstance(group.get("symbol"),str) or not group["symbol"].strip() or not isinstance(group.get("side"),str) or not group["side"].strip():
            raise QualityGateError("research group requires explicit symbol and side identity")
        if isinstance(n,bool) or not isinstance(n,int) or n<200: raise QualityGateError("every group requires 200+ examples")
        if not isinstance(folds,list): raise QualityGateError("group fold_reports are required")
        evaluated=[f for f in folds if isinstance(f,dict) and f.get("verdict")=="EVALUATED"]
        if len(evaluated)<3: raise QualityGateError("every group requires 3+ evaluated OOS folds")
        group_events=[]
        for fold in evaluated:
            ev=fold.get("oos_events")
            if not isinstance(ev,list) or not ev: raise QualityGateError("event-level OOS records are required in every evaluated fold")
            if len(ev)!=fold.get("oos_count"): raise QualityGateError("OOS event count does not match fold count")
            for event in ev:
                if not isinstance(event,dict) or not isinstance(event.get("selected"),bool):
                    raise QualityGateError("invalid event-level OOS observation")
                key=event.get("event_key")
                if not isinstance(key,str) or not key or key in seen_keys:
                    raise QualityGateError("OOS event_key is missing or duplicated across folds/groups")
                seen_keys.add(key)
                try:
                    validate_group_identity(event, group)
                except StatisticalEvidenceError as exc:
                    raise QualityGateError(str(exc)+": "+key) from exc
                source=event_index.get(key)
                if source is None or source["training_eligible"]!="1":
                    raise QualityGateError("OOS event is missing from eligible dataset: "+key)
                for field in ("symbol","side"):
                    if str(event.get(field,"")).upper()!=source[field]:
                        raise QualityGateError("OOS event identity mismatch: "+key)
                if event.get("signal_time_ms")!=source["signal_time_ms"]:
                    raise QualityGateError("OOS event timestamp mismatch: "+key)
                for field in ("gross_r","fees_r","slippage_r","funding_r","net_r"):
                    value=_number(event.get(field),"OOS "+field)
                    if not math.isclose(value,source[field],rel_tol=1e-9,abs_tol=1e-10):
                        raise QualityGateError("OOS accounting component mismatch "+field+": "+key)
                group_events.append(event)
        if not group_events: raise QualityGateError("group has no OOS events")
        selected=[e["net_r"] for e in group_events if e["selected"]]
        if not selected: raise QualityGateError("group has no selected Top-Tercile OOS events")
        group_expectancy=float(np.mean(selected))
        if group_expectancy<=0: raise QualityGateError("every group's pooled Top-Tercile OOS expectancy must be positive")
        uplift=group_expectancy-float(np.mean([e["net_r"] for e in group_events]))
        if uplift<=0: raise QualityGateError("every group's pooled event-level OOS uplift must be positive")
        min_examples=min(min_examples,n); min_folds=min(min_folds,len(evaluated)); all_events.extend(group_events)
    pooled_metrics=_event_level_metrics(all_events)
    pooled_expectancy=pooled_metrics["selected_net_expectancy_r"]
    pooled_uplift=pooled_metrics["top_tercile_vs_all_oos_uplift_r"]
    expectancy_ci=pooled_metrics["selected_net_expectancy_ci_95_lower_r"]
    ci=pooled_metrics["uplift_ci_95_lower_r"]
    if pooled_expectancy<=0 or pooled_uplift<=0 or expectancy_ci<=0 or ci<=0:
        raise QualityGateError("pooled event-level OOS expectancy/uplift/95% temporal block-bootstrap CI failed")
    oos_event_set_sha=_event_set_sha256(all_events)
    producer_path=Path(__file__).resolve().parents[1]/"scripts"/"vike_oos_double_cost_stress.py"
    if not producer_path.is_file():
        raise QualityGateError("2x costs blocked: independent OOS fees+slippage producer has not been implemented")
    double=_evidence_item(evidence,"double_cost",facts["dataset_sha256"],independent_evidence_path)
    if double.get("producer_script_sha256")!=sha256_file(producer_path):
        raise QualityGateError("2x costs blocked: evidence was not produced by the reviewed OOS cost-stress script")
    if double.get("verdict")!="PASS" or double.get("cost_multiplier")!=2 or double.get("fees_and_slippage_both_multiplied") is not True:
        raise QualityGateError("2x costs blocked: independent fees+slippage stress PASS is required")
    if double.get("research_report_sha256")!=report_digest or double.get("oos_event_set_sha256")!=oos_event_set_sha or double.get("event_count")!=len(all_events):
        raise QualityGateError("2x costs blocked: report/OOS event-set provenance mismatch")
    cost_doc=json.loads(Path(double["source_report_path"]).read_text(encoding="utf-8"))
    cost_events=cost_doc.get("events")
    if not isinstance(cost_events,list) or len(cost_events)!=len(all_events):
        raise QualityGateError("2x costs blocked: event-level cost evidence is incomplete")
    cost_by_key={}
    for item in cost_events:
        key=item.get("event_key") if isinstance(item,dict) else None
        if not isinstance(key,str) or not key or key in cost_by_key: raise QualityGateError("2x cost event keys are missing or duplicated")
        cost_by_key[key]=item
    if set(cost_by_key)!=seen_keys: raise QualityGateError("2x cost event set differs from OOS event set")
    for event in all_events:
        item=cost_by_key[event["event_key"]]
        expected=event["gross_r"]-2*event["fees_r"]-2*event["slippage_r"]-event["funding_r"]
        if item.get("selected") is not event["selected"] or not math.isclose(_number(item.get("net_r_2x"),"event net_r_2x"),expected,rel_tol=1e-9,abs_tol=1e-10):
            raise QualityGateError("2x cost event accounting/selection mismatch: "+event["event_key"])
    selected_2x=[item["net_r_2x"] for item in cost_events if item["selected"]]
    try:
        cost_ci=temporal_block_bootstrap_metrics(cost_events, value_getter=lambda item: item["net_r_2x"])
    except StatisticalEvidenceError as exc:
        raise QualityGateError("2x costs blocked: "+str(exc)) from exc
    selected_2x_mean=float(np.mean(selected_2x)) if selected_2x else float("nan")
    all_2x_mean=float(np.mean([item["net_r_2x"] for item in cost_events])) if cost_events else float("nan")
    uplift_2x=selected_2x_mean-all_2x_mean
    if (not selected_2x or not math.isclose(_number(double.get("selected_net_expectancy_r"),"2x selected expectancy"),selected_2x_mean,rel_tol=1e-9,abs_tol=1e-10)
        or not math.isclose(_number(double.get("selected_net_expectancy_ci_95_lower_r"),"2x selected expectancy CI"),cost_ci["selected_net_expectancy_ci_95_lower_r"],rel_tol=1e-9,abs_tol=1e-10)
        or not math.isclose(_number(double.get("selected_vs_all_uplift_r_2x"),"2x uplift"),uplift_2x,rel_tol=1e-9,abs_tol=1e-10)
        or not math.isclose(_number(double.get("uplift_ci_95_lower_r_2x"),"2x uplift CI"),cost_ci["uplift_ci_95_lower_r"],rel_tol=1e-9,abs_tol=1e-10)
        or double.get("temporal_bucket_count")!=cost_ci["bucket_count"]
        or double.get("temporal_contiguous_run_count")!=cost_ci["contiguous_run_count"]
        or double.get("temporal_independent_block_count")!=cost_ci["independent_block_count"]
        or selected_2x_mean<=0 or uplift_2x<=0
        or cost_ci["selected_net_expectancy_ci_95_lower_r"]<=0 or cost_ci["uplift_ci_95_lower_r"]<=0):
        raise QualityGateError("2x-cost selected expectancy/uplift and temporal 95% confidence bounds must all be positive and independently recomputed")
    funding=_evidence_item(evidence,"funding_provenance",facts["dataset_sha256"],independent_evidence_path)
    records,verified,missing=(funding.get(k) for k in ("records","verified_records","missing_records"))
    if any(isinstance(v,bool) or not isinstance(v,int) for v in (records,verified,missing)) or records<=0 or verified!=records or missing!=0 or funding.get("verdict")!="VERIFIED":
        raise QualityGateError("funding provenance is incomplete or unverified")
    return {"status":"PASSED","dataset_integrity":facts,"research_report_sha256":sha256_file(report_path),
      "independent_evidence_sha256":sha256_file(independent_evidence_path),
      "walk_forward_folds":min_folds,"minimum_group_examples":min_examples,
      "top_tercile_vs_all_oos_uplift_r":pooled_uplift,"selected_net_expectancy_r":pooled_expectancy,
      "selected_net_expectancy_ci_95_lower_r":expectancy_ci,"uplift_ci_95_lower_r":ci,
      "temporal_bucket_count":pooled_metrics["temporal_bucket_count"],
      "temporal_contiguous_run_count":pooled_metrics["temporal_contiguous_run_count"],
      "temporal_independent_block_count":pooled_metrics["temporal_independent_block_count"],
      "oos_event_count":len(all_events),"oos_event_set_sha256":oos_event_set_sha,"double_costs_pass":True,
      "double_cost_selected_net_expectancy_ci_95_lower_r":cost_ci["selected_net_expectancy_ci_95_lower_r"],
      "double_cost_uplift_ci_95_lower_r":cost_ci["uplift_ci_95_lower_r"],
      "double_cost_temporal_contiguous_run_count":cost_ci["contiguous_run_count"],
      "double_cost_temporal_independent_block_count":cost_ci["independent_block_count"],
      "double_cost_source_report_sha256":double["source_report_sha256"],
      "funding_provenance_verified":True,"funding_source_report_sha256":funding["source_report_sha256"],
      "holdout_excluded":True}
