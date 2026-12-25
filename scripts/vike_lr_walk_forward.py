"""Leakage-guarded, grouped expanding-window Logistic Regression research.

This evaluator accepts development labels only. Forward Paper observations are
not development data and must never be exported as training_eligible=1.
"""
from __future__ import annotations
import argparse, csv, json, math, hashlib
from collections import defaultdict
from pathlib import Path
import sys
import numpy as np

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from backend.ml_shadow import BAR_MS, RAW_FEATURE_NAMES, FEATURE_NAMES, direction_aligned_features
from backend.vike_statistical_evidence import StatisticalEvidenceError, parse_training_eligible

CUTOFF_MS = 1777593600000
MAX_HORIZON_MS = 48 * BAR_MS
MIN_GROUP_SAMPLES, MIN_TRAIN_SAMPLES, MIN_OOS_SAMPLES_PER_FOLD, FOLDS = 200, 100, 30, 3


class ResearchInputError(ValueError):
    """Structured fail-closed input error with row and field provenance."""
    def __init__(self, code, row_number, field):
        self.audit = {"verdict": "REJECTED_INPUT_INTEGRITY", "error_code": code,
                      "row_number": row_number, "field": field}
        super().__init__(code)


def _safe_timestamp(row, field):
    raw = str(row.get(field, "")).strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value > 0 else None


def dataset_integrity(path):
    h=hashlib.sha256(); count=0; max_signal=-1; max_matured=-1
    excluded_missing_maturity=0; excluded_invalid_maturity=0
    with open(path,"rb") as raw:
        for chunk in iter(lambda:raw.read(1024*1024),b""): h.update(chunk)
    with open(path,newline="",encoding="utf-8-sig") as stream:
        reader=csv.DictReader(stream)
        required={"signal_time_ms","feature_available_time_ms","matured_at_ms"}
        missing=required.difference(reader.fieldnames or [])
        if missing: raise ValueError("Missing required columns: "+", ".join(sorted(missing)))
        for row_number, row in enumerate(reader, start=2):
            count+=1
            ts=_safe_timestamp(row,"signal_time_ms")
            available=_safe_timestamp(row,"feature_available_time_ms")
            if ts is None:
                raise ResearchInputError("INVALID_OR_MISSING_SIGNAL_OR_FEATURE_TIMESTAMP", row_number, "signal_time_ms")
            if available is None:
                raise ResearchInputError("INVALID_OR_MISSING_SIGNAL_OR_FEATURE_TIMESTAMP", row_number, "feature_available_time_ms")
            if ts>=CUTOFF_MS or available>=CUTOFF_MS:
                raise ValueError("Input contains locked holdout or post-cutoff signal/feature timestamps; refusing the entire dataset.")
            if available>ts: raise ValueError("Feature availability occurs after signal time; refusing time leakage.")
            matured=_safe_timestamp(row,"matured_at_ms")
            if matured is None:
                if str(row.get("matured_at_ms","")).strip(): excluded_invalid_maturity+=1
                else: excluded_missing_maturity+=1
                continue
            if matured>=CUTOFF_MS:
                raise ValueError("Input contains locked holdout or post-cutoff maturity timestamps; refusing the entire dataset.")
            max_signal=max(max_signal,ts); max_matured=max(max_matured,matured)
    return {"dataset_sha256":h.hexdigest(),"dataset_row_count":count,
            "max_signal_time_ms":max_signal,"max_matured_at_ms":max_matured,
            "excluded_missing_maturity_rows":excluded_missing_maturity,
            "excluded_invalid_maturity_rows":excluded_invalid_maturity}


def load_rows(path, audit=None):
    rows=[]
    counts={"input_rows":0,"excluded_missing_maturity_rows":0,
            "excluded_invalid_maturity_rows":0,"excluded_training_ineligible_rows":0}
    accounting_fields={"gross_r","fees_r","slippage_r","funding_r","net_r"}
    required={"event_key","signal_time_ms","feature_available_time_ms","matured_at_ms",
              "training_eligible","side","symbol","label",*RAW_FEATURE_NAMES,*accounting_fields}
    seen_event_keys=set()
    with open(path,newline="",encoding="utf-8-sig") as stream:
        reader=csv.DictReader(stream)
        fieldnames=set(reader.fieldnames or [])
        missing=required.difference(fieldnames)
        if missing: raise ValueError("Missing required columns: "+", ".join(sorted(missing)))
        for row_number, row in enumerate(reader, start=2):
            counts["input_rows"]+=1
            ts=_safe_timestamp(row,"signal_time_ms")
            available=_safe_timestamp(row,"feature_available_time_ms")
            if ts is None:
                raise ResearchInputError("INVALID_OR_MISSING_SIGNAL_OR_FEATURE_TIMESTAMP", row_number, "signal_time_ms")
            if available is None:
                raise ResearchInputError("INVALID_OR_MISSING_SIGNAL_OR_FEATURE_TIMESTAMP", row_number, "feature_available_time_ms")
            if ts>=CUTOFF_MS or available>=CUTOFF_MS:
                raise ValueError("Input contains locked holdout or post-cutoff signal/feature timestamps; refusing the entire dataset.")
            if available>ts: raise ValueError("Feature availability occurs after signal time; refusing time leakage.")
            key=str(row.get("event_key","")).strip()
            if not key or key in seen_event_keys:
                raise ValueError("DUPLICATE_EVENT_KEY_OR_EMPTY")
            seen_event_keys.add(key)
            try:
                eligible=parse_training_eligible(row.get("training_eligible"))
            except (ValueError, TypeError) as exc:
                raise ValueError("training_eligible must be explicitly 0 or 1") from exc
            if not eligible:
                counts["excluded_training_ineligible_rows"]+=1
            raw_maturity=str(row.get("matured_at_ms","")).strip()
            matured=_safe_timestamp(row,"matured_at_ms")
            if matured is None:
                counts["excluded_invalid_maturity_rows" if raw_maturity else "excluded_missing_maturity_rows"]+=1
                continue
            if matured>=CUTOFF_MS:
                raise ValueError("Input contains locked holdout or post-cutoff maturity timestamps; refusing the entire dataset.")
            if not eligible:
                continue
            if row.get("label") not in ("0","1"): raise ValueError("label must be 0 or 1")
            side=row["side"].upper()
            if side not in ("LONG","SHORT"): raise ValueError("side must be LONG or SHORT")
            raw={name:float(row[name]) for name in RAW_FEATURE_NAMES}
            if not all(math.isfinite(v) for v in raw.values()): raise ValueError("features must be finite")
            accounting={name:float(row[name]) for name in accounting_fields}
            if not all(math.isfinite(v) for v in accounting.values()):
                raise ValueError("accounting values must be finite")
            expected_net=accounting["gross_r"]-accounting["fees_r"]-accounting["slippage_r"]-accounting["funding_r"]
            if not math.isclose(accounting["net_r"],expected_net,rel_tol=1e-9,abs_tol=1e-10):
                raise ValueError("NET_R_ACCOUNTING_MISMATCH")
            rows.append({"event_key":key or None,"signal_time_ms":ts,"feature_available_time_ms":available,
              "matured_at_ms":matured,"features":direction_aligned_features(raw,side),
              "label":int(row["label"]),"net_r":accounting["net_r"],
              "gross_r":accounting["gross_r"],"fees_r":accounting["fees_r"],
              "slippage_r":accounting["slippage_r"],"funding_r":accounting["funding_r"],
              "symbol":row["symbol"].upper(),"side":side})
    if audit is not None:
        audit.update(counts)
        audit["accepted_training_rows"]=len(rows)
    return sorted(rows,key=lambda x:(x["signal_time_ms"],x["symbol"],x["side"]))

def bootstrap_lower_bound(values,iterations=2000,seed=17):
    data=np.asarray(values,dtype=float)
    if len(data)<2: return float("-inf")
    rng=np.random.default_rng(seed); means=np.empty(iterations)
    for i in range(iterations): means[i]=np.mean(rng.choice(data,size=len(data),replace=True))
    return float(np.quantile(means,0.025))

def _rejected_group(symbol,side,count,reason):
    return {"symbol":symbol,"side":side,"sample_count":count,"verdict":reason,"folds_valid":0,"fold_reports":[],"artifact_created":False,"shadow_only":True}

def evaluate_group(rows,symbol,side):
    rows=sorted(rows,key=lambda x:x["signal_time_ms"]); n=len(rows)
    if n<MIN_GROUP_SAMPLES: return _rejected_group(symbol,side,n,"REJECTED_INSUFFICIENT_GROUP_SAMPLES")
    first_oos=n//2; oos_indices=np.array_split(np.arange(first_oos,n),FOLDS); fold_reports=[]; uplifts=[]
    if any(len(indices)<MIN_OOS_SAMPLES_PER_FOLD for indices in oos_indices):
        return _rejected_group(symbol,side,n,"REJECTED_INSUFFICIENT_OOS_ROWS_IN_AT_LEAST_ONE_FOLD")
    for fold_index,indices in enumerate(oos_indices):
        fold_number=fold_index+1
        start=rows[int(indices[0])]["signal_time_ms"]
        next_start=(rows[int(oos_indices[fold_index+1][0])]["signal_time_ms"]
                    if fold_index+1<len(oos_indices) else None)
        purge_cutoff=start-MAX_HORIZON_MS
        prior=rows[:int(indices[0])]
        train=[r for r in prior if r["signal_time_ms"]<purge_cutoff and r["matured_at_ms"]<start]
        raw_test=[rows[int(i)] for i in indices]
        test=[r for r in raw_test if next_start is None or r["matured_at_ms"]<next_start]
        purged_oos=len(raw_test)-len(test)
        if len(test)<MIN_OOS_SAMPLES_PER_FOLD:
            fold_reports.append({"fold":fold_number,"verdict":"REJECTED_INSUFFICIENT_OOS_ROWS_AFTER_48_BAR_EMBARGO",
                "train_count":len(train),"oos_count":len(test),"purged_oos_rows":purged_oos,
                "purge_embargo_ms":MAX_HORIZON_MS})
            continue
        if len(train)<MIN_TRAIN_SAMPLES:
            fold_reports.append({"fold":fold_number,"verdict":"REJECTED_INSUFFICIENT_MATURED_TRAINING_ROWS","train_count":len(train),"oos_count":len(test)}); continue
        x_train=np.asarray([[r["features"][k] for k in FEATURE_NAMES] for r in train]); y_train=np.asarray([r["label"] for r in train])
        if len(np.unique(y_train))<2:
            fold_reports.append({"fold":fold_number,"verdict":"REJECTED_SINGLE_CLASS_TRAINING","train_count":len(train),"oos_count":len(test)}); continue
        x_test=np.asarray([[r["features"][k] for k in FEATURE_NAMES] for r in test]); y_test=np.asarray([r["label"] for r in test]); net=np.asarray([r["net_r"] for r in test])
        model=make_pipeline(StandardScaler(),LogisticRegression(C=0.001,max_iter=2000,class_weight=None,random_state=17)); model.fit(x_train,y_train)
        probs=model.predict_proba(x_test)[:,1]; selected_idx=set(np.argsort(probs)[-max(1,int(math.ceil(len(probs)/3))):].tolist())
        all_mean=float(np.mean(net)); selected_mean=float(np.mean(net[list(selected_idx)])); uplift=selected_mean-all_mean; uplifts.append(uplift)
        oos_events=[{"event_key":r["event_key"],"symbol":r["symbol"],"side":r["side"],
          "signal_time_ms":r["signal_time_ms"],"gross_r":float(r["gross_r"]),
          "fees_r":float(r["fees_r"]),"slippage_r":float(r["slippage_r"]),
          "funding_r":float(r["funding_r"]),"net_r":float(r["net_r"]),
          "selected":i in selected_idx} for i,r in enumerate(test)]
        fold_reports.append({"fold":fold_number,"verdict":"EVALUATED","train_count":len(train),"oos_count":len(test),
          "purged_training_rows":len(prior)-len(train),"purged_oos_rows":purged_oos,
          "purge_embargo_ms":MAX_HORIZON_MS,
          "train_max_matured_at_ms":max(r["matured_at_ms"] for r in train),"oos_min_signal_time_ms":start,
          "oos_max_matured_at_ms":max(r["matured_at_ms"] for r in test),
          "next_oos_start_time_ms":next_start,
          "roc_auc":float(roc_auc_score(y_test,probs)) if len(np.unique(y_test))==2 else None,
          "all_oos_mean_net_r":all_mean,"top_tercile_mean_net_r":selected_mean,"uplift_net_r":uplift,
          "oos_events":oos_events})
    evaluated=[f for f in fold_reports if f["verdict"]=="EVALUATED"]; lower_raw=bootstrap_lower_bound(uplifts); lower=lower_raw if math.isfinite(lower_raw) else None
    valid=len(evaluated)==FOLDS; positive=valid and lower is not None and all(f["uplift_net_r"]>0 for f in evaluated) and lower>0
    verdict="RESEARCH_UPLIFT_CANDIDATE_NOT_APPROVED" if positive else "REJECTED_INSUFFICIENT_VALID_FOLDS" if not valid else "NO_ROBUST_POSITIVE_EDGE_DEMONSTRATED"
    return {"symbol":symbol,"side":side,"sample_count":n,"verdict":verdict,"folds_valid":len(evaluated),
      "fold_reports":fold_reports,"uplift_bootstrap_95pct_lower":lower,
      "acceptance_requires":{"minimum_qualified_examples":MIN_GROUP_SAMPLES,"valid_walk_forward_folds":FOLDS,
      "minimum_matured_training_rows_per_fold":MIN_TRAIN_SAMPLES,"minimum_oos_rows_per_fold":MIN_OOS_SAMPLES_PER_FOLD,
      "positive_top_tercile_uplift_every_fold":True,"positive_bootstrap_lower_bound":True,"production_or_trade_authority":False},
      "artifact_created":False,"shadow_only":True}

def evaluate(rows, integrity=None):
    grouped=defaultdict(list)
    for row in rows: grouped[(row["symbol"],row["side"])].append(row)
    groups=[evaluate_group(items,symbol,side) for (symbol,side),items in sorted(grouped.items())]
    return {"verdict":"GROUPED_RESEARCH_REPORT_ONLY","feature_names":list(FEATURE_NAMES),
      "dataset_integrity":integrity,"development_cutoff_utc":"2026-05-01T00:00:00Z","groups_evaluated":len(groups),"groups":groups,
      "locked_holdout_read":False,"forward_paper_data_used_for_training":False,"artifact_created":False,"shadow_only":True}

def main():
    parser=argparse.ArgumentParser(); parser.add_argument("--input",required=True); parser.add_argument("--output",required=True); args=parser.parse_args()
    load_audit={}
    try:
        integrity=dataset_integrity(args.input)
        report=evaluate(load_rows(args.input,load_audit),integrity)
        report["row_exclusion_audit"]=load_audit
        report["row_exclusion_audit"]["dataset_integrity_missing_maturity_rows"]=integrity["excluded_missing_maturity_rows"]
        report["row_exclusion_audit"]["dataset_integrity_invalid_maturity_rows"]=integrity["excluded_invalid_maturity_rows"]
    except ResearchInputError as exc:
        report=exc.audit
    Path(args.output).write_text(json.dumps(report,indent=2,sort_keys=True,allow_nan=False),encoding="utf-8")
    print(json.dumps(report,indent=2,sort_keys=True,allow_nan=False))
    if report.get("verdict") == "REJECTED_INPUT_INTEGRITY":
        raise SystemExit(2)
if __name__=="__main__": main()
