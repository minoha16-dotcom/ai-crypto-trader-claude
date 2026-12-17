#!/usr/bin/env python3
"""Export a fitted sklearn pipeline only after evidence-derived research gates pass."""
from __future__ import annotations
import argparse, hashlib, json
from datetime import datetime, timezone
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import joblib
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.linear_model import LogisticRegression
from backend.vike_artifact_quality import QualityGateError, derive_export_quality_gates

FEATURES = (
 "dir_ret_1","dir_ret_4","dir_ret_16","log_atr_pct","log_donchian_width_pct",
 "dir_breakout_distance","log_volume_ratio","dir_rsi14","hour_sin","hour_cos",
 "dir_htf_1h_ret_1","dir_htf_1h_ret_4","dir_htf_4h_ret_1","dir_htf_4h_ret_4",
)
def sha(path: Path) -> str:
    h=hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""): h.update(chunk)
    return h.hexdigest()

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--model",required=True,type=Path)
    p.add_argument("--dataset",required=True,type=Path)
    p.add_argument("--research-report",required=True,type=Path)
    p.add_argument("--independent-evidence",required=True,type=Path,
      help="JSON containing independently generated double_cost and funding_provenance evidence")
    p.add_argument("--model-version",required=True)
    p.add_argument("--output",required=True,type=Path)
    p.add_argument("--training-cutoff-utc",required=True)
    p.add_argument("--confirm-training-feature-order",required=True)
    args=p.parse_args()
    if args.confirm_training_feature_order != ",".join(FEATURES):
        p.error("confirmed feature order does not exactly match the frozen Direction-Aligned order")
    if args.training_cutoff_utc != "2026-05-01T00:00:00Z":
        p.error("training cutoff must equal the frozen development cutoff; locked holdout remains excluded")
    try:
        report=json.loads(args.research_report.read_text(encoding="utf-8"))
        evidence=json.loads(args.independent_evidence.read_text(encoding="utf-8"))
    except (OSError,json.JSONDecodeError) as exc:
        p.error(f"research/evidence report is unreadable: {exc}")
    try:
        quality_gate_summary=derive_export_quality_gates(
            report,dataset_path=args.dataset,report_path=args.research_report,
            independent_evidence_path=args.independent_evidence)
    except QualityGateError as exc:
        p.error(f"evidence-derived research quality gates failed; export refused: {exc}")
    if not args.model.is_file():
        p.error("model file must exist")
    # WARNING: only load a model artifact you created and trust.
    fitted=joblib.load(args.model)
    if not isinstance(fitted,Pipeline):
        p.error("expected a fitted sklearn Pipeline; refusing implicit estimator conversion")
    steps=[step for _,step in fitted.steps]
    if len(steps)!=2 or not isinstance(steps[0],StandardScaler) or not isinstance(steps[1],LogisticRegression):
        p.error("pipeline steps must be exactly StandardScaler followed by LogisticRegression")
    scaler,model=steps
    if getattr(scaler,"n_features_in_",None)!=len(FEATURES) or getattr(model,"n_features_in_",None)!=len(FEATURES):
        p.error("fitted feature count does not match the frozen 14-feature contract")
    if list(getattr(model,"classes_",[])) != [0,1]:
        p.error("positive class must be encoded as 1 with classes [0, 1]")
    if model.class_weight is not None:
        p.error("research baseline requires class_weight=None; weighted provisional model export refused")
    if getattr(model,"coef_",None) is None or model.coef_.shape != (1,len(FEATURES)):
        p.error("expected binary logistic regression coefficient shape (1,14)")
    artifact={
      "schema_version":1,"artifact_status":"SHADOW_ONLY","model_type":"logistic_regression",
      "model_version":args.model_version,"feature_names":list(FEATURES),
      "market_scope":"BINANCE_USDM_PERPETUAL","timeframe":"15m",
      "training_cutoff_utc":args.training_cutoff_utc,
      "dataset_sha256":sha(args.dataset),"research_report_sha256":sha(args.research_report),
      "independent_evidence_sha256":sha(args.independent_evidence),
      "exported_at_utc":datetime.now(timezone.utc).isoformat(),
      "standard_scaler":{"mean":[float(x) for x in scaler.mean_],"scale":[float(x) for x in scaler.scale_]},
      "logistic_regression":{"coef":[float(x) for x in model.coef_[0]],"intercept":float(model.intercept_[0])},
      "source_pipeline_steps":[name for name,_ in fitted.steps],
      "class_weight":model.class_weight,"random_state":model.random_state,
      "approval":"NOT_APPROVED_RESEARCH_SHADOW_ONLY",
      "quality_gate_summary":quality_gate_summary,
    }
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(artifact,indent=2,allow_nan=False)+"\n",encoding="utf-8")
    print(json.dumps({"output":str(args.output),"artifact_sha256":sha(args.output),
      "dataset_sha256":artifact["dataset_sha256"],"research_report_sha256":artifact["research_report_sha256"],
      "feature_count":len(FEATURES),"status":artifact["approval"]},indent=2))
if __name__=="__main__": main()
