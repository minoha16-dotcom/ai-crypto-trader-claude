"""Leakage-guarded, grouped expanding-window Logistic Regression research.

This evaluator accepts development labels only. Forward Paper observations are
not development data and must never be exported as training_eligible=1.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from collections import defaultdict
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from backend.ml_shadow import RAW_FEATURE_NAMES, FEATURE_NAMES, direction_aligned_features

CUTOFF_MS = 1777593600000  # 2026-05-01T00:00:00Z, exclusive
MIN_GROUP_SAMPLES = 200
MIN_TRAIN_SAMPLES = 100
MIN_OOS_SAMPLES_PER_FOLD = 30
FOLDS = 3


def load_rows(path):
    rows = []
    required = {"signal_time_ms", "feature_available_time_ms", "matured_at_ms",
                "training_eligible", "side", "symbol", "label", "net_r", *RAW_FEATURE_NAMES}
    with open(path, newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        missing = required.difference(reader.fieldnames or [])
        if missing:
            raise ValueError("Missing required columns: " + ", ".join(sorted(missing)))
        for row in reader:
            ts = int(row["signal_time_ms"])
            available = int(row["feature_available_time_ms"])
            matured = int(row["matured_at_ms"])
            if ts >= CUTOFF_MS or available >= CUTOFF_MS or matured >= CUTOFF_MS:
                raise ValueError("Input contains locked holdout or post-cutoff timestamps; refusing the entire dataset.")
            if available > ts:
                raise ValueError("Feature availability occurs after signal time; refusing time leakage.")
            if row["training_eligible"].strip() != "1":
                continue
            if row.get("label") not in ("0", "1"):
                raise ValueError("label must be 0 or 1")
            side = row["side"].upper()
            if side not in ("LONG", "SHORT"):
                raise ValueError("side must be LONG or SHORT")
            raw = {name: float(row[name]) for name in RAW_FEATURE_NAMES}
            if not all(math.isfinite(value) for value in raw.values()):
                raise ValueError("features must be finite")
            features = direction_aligned_features(raw, side)
            net_r = float(row["net_r"])
            if not math.isfinite(net_r):
                raise ValueError("net_r must be finite")
            rows.append({
                "signal_time_ms": ts, "feature_available_time_ms": available,
                "matured_at_ms": matured, "features": features,
                "label": int(row["label"]), "net_r": net_r,
                "symbol": row["symbol"].upper(), "side": side,
            })
    rows.sort(key=lambda item: (item["signal_time_ms"], item["symbol"], item["side"]))
    return rows


def bootstrap_lower_bound(values, iterations=2000, seed=17):
    data = np.asarray(values, dtype=float)
    if len(data) < 2:
        return float("-inf")
    rng = np.random.default_rng(seed)
    means = np.empty(iterations)
    for i in range(iterations):
        means[i] = np.mean(rng.choice(data, size=len(data), replace=True))
    return float(np.quantile(means, 0.025))


def _rejected_group(symbol, side, count, reason):
    return {
        "symbol": symbol, "side": side, "sample_count": count,
        "verdict": reason, "folds_valid": 0, "fold_reports": [],
        "artifact_created": False, "shadow_only": True,
    }


def evaluate_group(rows, symbol, side):
    rows = sorted(rows, key=lambda item: item["signal_time_ms"])
    n = len(rows)
    if n < MIN_GROUP_SAMPLES:
        return _rejected_group(symbol, side, n, "REJECTED_INSUFFICIENT_GROUP_SAMPLES")

    # Reserve the first half for initial training; divide the later half into
    # three chronological OOS windows. Each fold's training labels must have
    # matured strictly before that fold's first OOS signal.
    first_oos = n // 2
    oos_indices = np.array_split(np.arange(first_oos, n), FOLDS)
    fold_reports, uplifts = [], []
    for fold_number, indices in enumerate(oos_indices, 1):
        if len(indices) < MIN_OOS_SAMPLES_PER_FOLD:
            continue
        test_start_time = rows[int(indices[0])]["signal_time_ms"]
        train = [r for r in rows[:int(indices[0])] if r["matured_at_ms"] < test_start_time]
        test = [rows[int(i)] for i in indices]
        if len(train) < MIN_TRAIN_SAMPLES:
            fold_reports.append({
                "fold": fold_number, "verdict": "REJECTED_INSUFFICIENT_MATURED_TRAINING_ROWS",
                "train_count": len(train), "oos_count": len(test),
            })
            continue
        x_train = np.asarray([[r["features"][name] for name in FEATURE_NAMES] for r in train], dtype=float)
        y_train = np.asarray([r["label"] for r in train], dtype=int)
        if len(np.unique(y_train)) < 2:
            fold_reports.append({
                "fold": fold_number, "verdict": "REJECTED_SINGLE_CLASS_TRAINING",
                "train_count": len(train), "oos_count": len(test),
            })
            continue
        x_test = np.asarray([[r["features"][name] for name in FEATURE_NAMES] for r in test], dtype=float)
        y_test = np.asarray([r["label"] for r in test], dtype=int)
        net_test = np.asarray([r["net_r"] for r in test], dtype=float)
        model = make_pipeline(
            StandardScaler(),
            LogisticRegression(C=0.001, max_iter=2000, class_weight=None, random_state=17),
        )
        model.fit(x_train, y_train)
        probabilities = model.predict_proba(x_test)[:, 1]
        auc = float(roc_auc_score(y_test, probabilities)) if len(np.unique(y_test)) == 2 else None
        selected_count = max(1, int(math.ceil(len(probabilities) / 3)))
        selected = np.argsort(probabilities)[-selected_count:]
        all_mean = float(np.mean(net_test))
        selected_mean = float(np.mean(net_test[selected]))
        uplift = selected_mean - all_mean
        uplifts.append(uplift)
        fold_reports.append({
            "fold": fold_number, "verdict": "EVALUATED",
            "train_count": len(train), "oos_count": len(test),
            "train_max_matured_at_ms": max(r["matured_at_ms"] for r in train),
            "oos_min_signal_time_ms": test_start_time,
            "roc_auc": auc, "all_oos_mean_net_r": all_mean,
            "top_tercile_mean_net_r": selected_mean, "uplift_net_r": uplift,
        })

    evaluated = [f for f in fold_reports if f["verdict"] == "EVALUATED"]
    lower_raw = bootstrap_lower_bound(uplifts)
    lower = lower_raw if math.isfinite(lower_raw) else None
    valid = len(evaluated) == FOLDS
    positive = valid and lower is not None and all(f["uplift_net_r"] > 0 for f in evaluated) and lower > 0
    verdict = (
        "RESEARCH_UPLIFT_CANDIDATE_NOT_APPROVED" if positive
        else "REJECTED_INSUFFICIENT_VALID_FOLDS" if not valid
        else "NO_ROBUST_POSITIVE_EDGE_DEMONSTRATED"
    )
    return {
        "symbol": symbol, "side": side, "sample_count": n,
        "verdict": verdict, "folds_valid": len(evaluated),
        "fold_reports": fold_reports, "uplift_bootstrap_95pct_lower": lower,
        "acceptance_requires": {
            "minimum_qualified_examples": MIN_GROUP_SAMPLES,
            "valid_walk_forward_folds": FOLDS,
            "minimum_matured_training_rows_per_fold": MIN_TRAIN_SAMPLES,
            "minimum_oos_rows_per_fold": MIN_OOS_SAMPLES_PER_FOLD,
            "positive_top_tercile_uplift_every_fold": True,
            "positive_bootstrap_lower_bound": True,
            "production_or_trade_authority": False,
        },
        "artifact_created": False, "shadow_only": True,
    }


def evaluate(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[(row["symbol"], row["side"])].append(row)
    reports = [
        evaluate_group(group_rows, symbol, side)
        for (symbol, side), group_rows in sorted(groups.items())
    ]
    return {
        "verdict": "GROUPED_RESEARCH_REPORT_ONLY",
        "development_cutoff_utc": "2026-05-01T00:00:00Z",
        "groups_evaluated": len(reports),
        "groups": reports,
        "locked_holdout_read": False,
        "forward_paper_data_used_for_training": False,
        "artifact_created": False, "shadow_only": True,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True, help="matured development CSV with eligibility and timing columns")
    parser.add_argument("--output", required=True, help="JSON grouped research report path")
    args = parser.parse_args()
    report = evaluate(load_rows(args.input))
    Path(args.output).write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False), encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
