"""Read-only cross-exchange evaluation of a frozen Binance LR artifact on Bybit.

This module never fits a model, writes to a database, or mutates source rows.
The artifact is loaded/validated under the existing Binance-only contract;
Bybit rows are evaluated with its frozen coefficients and exact feature schema.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from collections import defaultdict
from pathlib import Path

import numpy as np
from sklearn.metrics import brier_score_loss, roc_auc_score

from backend.vike_statistical_evidence import StatisticalEvidenceError, temporal_block_bootstrap_metrics
from backend.ml_shadow import (
    BAR_MS, RAW_FEATURE_NAMES, FEATURE_NAMES, ShadowModelError,
    direction_aligned_features, load_artifact, predict_probability,
    validate_causal_timestamps,
)

BYBIT_SOURCE = "bybit_linear"
BYBIT_SCOPE = "BYBIT_LINEAR_PERPETUAL"
TIMEFRAME = "15m"
EVALUATION_START_MS = 1793491200000  # 2026-11-01T00:00:00Z
MAX_HORIZON_MS = 48 * BAR_MS
MIN_GROUP_EXAMPLES = 200
MIN_FOLDS = 3
MIN_FOLD_ROWS = 30


class BybitEvaluationError(ValueError):
    """Bybit evaluation evidence is incomplete or incompatible."""


def _number(row, name):
    try:
        value = float(row[name])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise BybitEvaluationError(f"{name}:MISSING_OR_INVALID") from exc
    if not math.isfinite(value):
        raise BybitEvaluationError(f"{name}:NON_FINITE")
    return value


def _flag(row, name):
    value = str(row.get(name, "")).strip().lower()
    if value not in ("true", "1", "yes"):
        raise BybitEvaluationError(f"{name}:NOT_VERIFIED")
    return True


def validate_frozen_binance_artifact(artifact):
    """Mirror the complete runtime artifact contract; never accept a status-only gate."""
    if not isinstance(artifact, dict):
        raise BybitEvaluationError("BINANCE_ARTIFACT_REQUIRED")
    if artifact.get("schema_version") != 1:
        raise BybitEvaluationError("ARTIFACT_SCHEMA_VERSION_INVALID")
    if artifact.get("market_scope") != "BINANCE_USDM_PERPETUAL":
        raise BybitEvaluationError("ARTIFACT_MUST_REMAIN_BINANCE_SCOPED")
    if artifact.get("timeframe") != TIMEFRAME:
        raise BybitEvaluationError("ARTIFACT_TIMEFRAME_MISMATCH")
    if artifact.get("model_type") != "logistic_regression":
        raise BybitEvaluationError("ONLY_FROZEN_LOGISTIC_REGRESSION_SUPPORTED")
    if artifact.get("feature_names") != list(FEATURE_NAMES):
        raise BybitEvaluationError("ARTIFACT_FEATURE_SCHEMA_MISMATCH")
    if artifact.get("artifact_status") != "SHADOW_ONLY" or artifact.get("approval") != "NOT_APPROVED_RESEARCH_SHADOW_ONLY":
        raise BybitEvaluationError("ARTIFACT_NOT_FROZEN_RESEARCH_ONLY")
    gate = artifact.get("quality_gate_summary")
    if not isinstance(gate, dict) or gate.get("status") != "PASSED":
        raise BybitEvaluationError("ARTIFACT_QUALITY_GATE_NOT_PASSED")
    for key, minimum in (("walk_forward_folds", 3), ("minimum_group_examples", 200)):
        value = gate.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise BybitEvaluationError("ARTIFACT_QUALITY_GATE_INVALID:" + key)
    for key in ("top_tercile_vs_all_oos_uplift_r", "selected_net_expectancy_r", "uplift_ci_95_lower_r"):
        value = gate.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or float(value) <= 0:
            raise BybitEvaluationError("ARTIFACT_QUALITY_GATE_INVALID:" + key)
    for key in ("double_costs_pass", "funding_provenance_verified", "holdout_excluded"):
        if gate.get(key) is not True:
            raise BybitEvaluationError("ARTIFACT_QUALITY_GATE_INVALID:" + key)
    integrity = gate.get("dataset_integrity")
    if not isinstance(integrity, dict) or integrity.get("dataset_sha256") != artifact.get("dataset_sha256"):
        raise BybitEvaluationError("ARTIFACT_DATASET_HASH_EVIDENCE_MISMATCH")
    for key in ("research_report_sha256", "independent_evidence_sha256"):
        value = artifact.get(key)
        if not isinstance(value, str) or len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value.lower()):
            raise BybitEvaluationError("ARTIFACT_EVIDENCE_HASH_INVALID:" + key)
    for key in ("double_cost_source_report_sha256", "funding_source_report_sha256"):
        value = gate.get(key)
        if not isinstance(value, str) or len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value.lower()):
            raise BybitEvaluationError("ARTIFACT_EVIDENCE_HASH_INVALID:" + key)
    if artifact.get("training_cutoff_utc") != "2026-05-01T00:00:00Z":
        raise BybitEvaluationError("ARTIFACT_TRAINING_CUTOFF_MISMATCH")
    if not isinstance(artifact.get("model_version"), str) or not artifact["model_version"].strip():
        raise BybitEvaluationError("ARTIFACT_MODEL_VERSION_REQUIRED")
    scaler, logistic = artifact.get("standard_scaler"), artifact.get("logistic_regression")
    if not isinstance(scaler, dict) or not isinstance(logistic, dict):
        raise BybitEvaluationError("ARTIFACT_PARAMETERS_MISSING")
    for key in ("mean", "scale"):
        values = scaler.get(key)
        if not isinstance(values, list) or len(values) != len(FEATURE_NAMES):
            raise BybitEvaluationError("ARTIFACT_SCALER_INVALID:" + key)
        parsed = [_number({"v": value}, "v") for value in values]
        if key == "scale" and any(value <= 0 for value in parsed):
            raise BybitEvaluationError("ARTIFACT_SCALER_SCALE_INVALID")
    coefficients = logistic.get("coef")
    if not isinstance(coefficients, list) or len(coefficients) != len(FEATURE_NAMES):
        raise BybitEvaluationError("ARTIFACT_COEFFICIENTS_INVALID")
    [_number({"v": value}, "v") for value in coefficients]
    _number({"v": logistic.get("intercept")}, "v")
    return True


def validate_bybit_row(row):
    if row.get("source_exchange", "").strip().lower() != BYBIT_SOURCE:
        raise BybitEvaluationError("BYBIT_SOURCE_IDENTITY_MISMATCH")
    if row.get("market_scope", "").strip() != BYBIT_SCOPE:
        raise BybitEvaluationError("BYBIT_MARKET_SCOPE_MISMATCH")
    if row.get("timeframe", "").strip() != TIMEFRAME:
        raise BybitEvaluationError("BYBIT_TIMEFRAME_MISMATCH")
    if row.get("training_eligible", "").strip() != "0":
        raise BybitEvaluationError("BYBIT_ROWS_MUST_NEVER_BE_TRAINING_ELIGIBLE")

    symbol = row.get("symbol", "").strip().upper()
    side = row.get("side", "").strip().upper()
    if not symbol.endswith("USDT") or side not in ("LONG", "SHORT"):
        raise BybitEvaluationError("INVALID_SYMBOL_OR_SIDE")

    try:
        signal = int(row["signal_time_ms"])
        available = int(row["feature_available_time_ms"])
        htf1 = int(row["htf_1h_close_time_ms"])
        htf4 = int(row["htf_4h_close_time_ms"])
        matured = int(row["matured_at_ms"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise BybitEvaluationError("INVALID_OR_MISSING_TIMESTAMP") from exc

    if signal < EVALUATION_START_MS:
        raise BybitEvaluationError("BYBIT_EVALUATION_MUST_BE_FORWARD_ONLY")
    if matured <= signal or matured - signal > MAX_HORIZON_MS:
        raise BybitEvaluationError("MATURITY_OUTSIDE_48_BAR_CONTRACT")
    try:
        validate_causal_timestamps(signal, available, htf1, htf4)
    except ShadowModelError as exc:
        raise BybitEvaluationError("CAUSAL_TIMESTAMP_FAILURE:" + str(exc)) from exc

    if row.get("label", "").strip() not in ("0", "1"):
        raise BybitEvaluationError("INVALID_MATURED_LABEL")
    components = {name: _number(row, name) for name in
                  ("gross_r", "fees_r", "slippage_r", "funding_r", "net_r")}
    expected = components["gross_r"] - components["fees_r"] - components["slippage_r"] - components["funding_r"]
    if not math.isclose(components["net_r"], expected, rel_tol=1e-9, abs_tol=1e-10):
        raise BybitEvaluationError("NET_R_ACCOUNTING_IDENTITY_MISMATCH")

    _flag(row, "cost_provenance_verified")
    _flag(row, "funding_provenance_verified")
    for digest_name in ("cost_provenance_sha256", "funding_provenance_sha256"):
        digest = str(row.get(digest_name, "")).strip().lower()
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise BybitEvaluationError(digest_name + ":INVALID_SHA256")
    raw = {name: _number(row, name) for name in RAW_FEATURE_NAMES}
    features = direction_aligned_features(raw, side)
    return {
        "event_key": row.get("event_key", "").strip(),
        "symbol": symbol, "side": side, "signal_time_ms": signal,
        "label": int(row["label"]), "net_r": components["net_r"],
        "gross_r": components["gross_r"], "fees_r": components["fees_r"],
        "slippage_r": components["slippage_r"], "funding_r": components["funding_r"],
        "features": features,
    }


def evaluate_bybit_rows(rows, artifact, artifact_sha256):
    validate_frozen_binance_artifact(artifact)
    if not isinstance(artifact_sha256, str) or len(artifact_sha256) != 64:
        raise BybitEvaluationError("FROZEN_ARTIFACT_SHA256_REQUIRED")

    seen = set()
    grouped = defaultdict(list)
    total = 0
    for raw in rows:
        item = validate_bybit_row(raw)
        key = item["event_key"]
        if not key or key in seen:
            raise BybitEvaluationError("MISSING_OR_DUPLICATE_EVENT_KEY")
        seen.add(key)
        item["probability"] = predict_probability(artifact, item["features"])
        grouped[(item["symbol"], item["side"])].append(item)
        total += 1

    reports = []
    all_net = []
    all_events = []
    for (symbol, side), items in sorted(grouped.items()):
        items.sort(key=lambda x: (x["signal_time_ms"], x["event_key"]))
        base, remainder = divmod(len(items), MIN_FOLDS)
        chunks = []
        cursor = 0
        for window_index in range(MIN_FOLDS):
            size = base + (1 if window_index < remainder else 0)
            chunks.append(items[cursor:cursor + size])
            cursor += size
        window_reports = []
        for index, chunk in enumerate(chunks):
            if not chunk:
                window_reports.append({"window": index + 1, "verdict": "EMPTY_WINDOW"})
                continue
            net = np.asarray([x["net_r"] for x in chunk], dtype=float)
            probs = np.asarray([x["probability"] for x in chunk], dtype=float)
            labels = np.asarray([x["label"] for x in chunk], dtype=int)
            top_n = max(1, int(math.ceil(len(chunk) / 3)))
            selected = set(np.argsort(probs)[-top_n:].tolist())
            top_mean = float(np.mean(net[list(selected)]))
            gross = np.asarray([x["gross_r"] for x in chunk], dtype=float)
            fees = np.asarray([x["fees_r"] for x in chunk], dtype=float)
            slippage = np.asarray([x["slippage_r"] for x in chunk], dtype=float)
            funding = np.asarray([x["funding_r"] for x in chunk], dtype=float)
            double_cost_net = gross - 2 * fees - 2 * slippage - funding
            window_reports.append({
                "window": index + 1, "verdict": "DESCRIPTIVE_FORWARD_WINDOW",
                "sample_count": len(chunk), "all_mean_net_r": float(np.mean(net)),
                "top_tercile_mean_net_r": top_mean,
                "top_tercile_vs_all_uplift_r": top_mean - float(np.mean(net)),
                "double_cost_mean_net_r": float(np.mean(double_cost_net)),
                "roc_auc": float(roc_auc_score(labels, probs)) if len(np.unique(labels)) == 2 else None,
                "brier_score": float(brier_score_loss(labels, probs)),
            })
            for j, event in enumerate(chunk):
                event["selected"] = j in selected
            all_events.extend(chunk)
        reports.append({
            "symbol": symbol, "side": side, "sample_count": len(items),
            "evaluation_windows": window_reports,
            "mean_net_r": float(np.mean([x["net_r"] for x in items])),
            "mean_probability": float(np.mean([x["probability"] for x in items])),
            "statistically_sufficient": len(items) >= MIN_GROUP_EXAMPLES and all(
                len(chunk) >= MIN_FOLD_ROWS for chunk in chunks),
        })
        all_net.extend(x["net_r"] for x in items)

    all_net_array = np.asarray(all_net, dtype=float)
    if all_events:
        top_n = max(1, int(math.ceil(len(all_events) / 3)))
        ranked = sorted(range(len(all_events)), key=lambda i: (all_events[i]["probability"], all_events[i]["event_key"]))
        selected_global = set(ranked[-top_n:])
        for i, event in enumerate(all_events):
            event["selected"] = i in selected_global
    try:
        bootstrap = temporal_block_bootstrap_metrics(all_events) if all_events else None
    except StatisticalEvidenceError as exc:
        bootstrap = {"verdict": "INSUFFICIENT_TEMPORAL_SUPPORT", "reason": str(exc)}
    double_cost_values = [
        x["gross_r"] - 2 * x["fees_r"] - 2 * x["slippage_r"] - x["funding_r"]
        for x in all_events
    ]
    sufficient = bool(reports) and all(x["statistically_sufficient"] for x in reports)
    ci_pass = isinstance(bootstrap, dict) and isinstance(bootstrap.get("uplift_ci_95_lower_r"), (int, float)) and bootstrap["uplift_ci_95_lower_r"] > 0
    double_cost_pass = bool(double_cost_values) and float(np.mean(double_cost_values)) > 0
    return {
        "verdict": "BYBIT_FORWARD_TRANSFER_EVIDENCE_REVIEWABLE_NOT_ARTIFACT_APPROVAL"
                   if sufficient and ci_pass and double_cost_pass else "BYBIT_EVIDENCE_INSUFFICIENT",
        "evaluation_design": "FROZEN_MODEL_CHRONOLOGICAL_FORWARD_WINDOWS_NOT_MODEL_WALK_FORWARD",
        "source_exchange": BYBIT_SOURCE, "market_scope": BYBIT_SCOPE,
        "timeframe": TIMEFRAME, "rows_evaluated": total,
        "artifact_market_scope": artifact["market_scope"],
        "frozen_binance_artifact_sha256": artifact_sha256,
        "model_training_performed": False, "bybit_training_performed": False,
        "database_reads": False, "database_writes": False,
        "production_mutation": False, "holdout_read": False,
        "groups": reports,
        "overall_mean_net_r": float(np.mean(all_net_array)) if len(all_net_array) else None,
        "overall_double_cost_mean_net_r": float(np.mean(double_cost_values)) if double_cost_values else None,
        "temporal_block_bootstrap": bootstrap,
        "positive_double_cost_expectancy": double_cost_pass,
        "acceptance_authority": False,
        "note": "The three chronological windows are descriptive transfer-evaluation windows, not model WFO folds. This report cannot approve or register an artifact.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--artifact", required=True, help="Frozen Binance Logistic Regression JSON artifact")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    artifact, digest = load_artifact(args.artifact)
    with Path(args.input).open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        required = {"event_key", "source_exchange", "market_scope", "timeframe",
                    "symbol", "side", "signal_time_ms", "feature_available_time_ms",
                    "htf_1h_close_time_ms", "htf_4h_close_time_ms", "matured_at_ms",
                    "training_eligible", "label", "gross_r", "fees_r", "slippage_r",
                    "funding_r", "net_r", "cost_provenance_verified",
                    "funding_provenance_verified", "cost_provenance_sha256",
                    "funding_provenance_sha256", *RAW_FEATURE_NAMES}
        missing = required.difference(reader.fieldnames or [])
        if missing:
            raise BybitEvaluationError("MISSING_COLUMNS:" + ",".join(sorted(missing)))
        report = evaluate_bybit_rows(reader, artifact, digest)
    Path(args.output).write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
