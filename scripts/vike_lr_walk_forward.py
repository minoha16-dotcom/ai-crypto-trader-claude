"""Strict expanding-window Logistic Regression evaluation for Vike development CSVs.

Input must be a pre-holdout, matured development dataset. This script rejects
any event at/after 2026-05-01 UTC or any label matured after that cutoff.
It never reads the locked holdout and never deploys an artifact.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from backend.ml_shadow import RAW_FEATURE_NAMES, FEATURE_NAMES, direction_aligned_features

CUTOFF_MS = 1777593600000
MIN_GROUP_SAMPLES = 200
FOLDS = 3


def load_rows(path):
    rows = []
    with open(path, newline="", encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            ts = int(row["signal_time_ms"])
            matured = int(row["matured_at_ms"])
            if ts >= CUTOFF_MS or matured >= CUTOFF_MS:
                raise ValueError("Input contains locked holdout or post-cutoff rows; refusing the entire dataset.")
            if row.get("label") not in ("0", "1"):
                raise ValueError("label must be 0 or 1")
            side = row["side"].upper()
            raw = {name: float(row[name]) for name in RAW_FEATURE_NAMES}
            features = direction_aligned_features(raw, side)
            net_r = float(row["net_r"])
            if not math.isfinite(net_r):
                raise ValueError("net_r must be finite")
            rows.append((ts, features, int(row["label"]), net_r, row.get("symbol", "UNKNOWN"), side))
    rows.sort(key=lambda item: item[0])
    return rows


def bootstrap_lower_bound(values, iterations=2000, seed=17):
    rng = np.random.default_rng(seed)
    data = np.asarray(values, dtype=float)
    if len(data) < 2:
        return float("-inf")
    means = np.empty(iterations)
    for i in range(iterations):
        means[i] = np.mean(rng.choice(data, size=len(data), replace=True))
    return float(np.quantile(means, 0.025))


def evaluate(rows):
    if len(rows) < MIN_GROUP_SAMPLES:
        return {"verdict": "REJECTED_INSUFFICIENT_SAMPLES", "sample_count": len(rows)}
    x = np.asarray([[r[1][name] for name in FEATURE_NAMES] for r in rows], dtype=float)
    y = np.asarray([r[2] for r in rows], dtype=int)
    net = np.asarray([r[3] for r in rows], dtype=float)
    # Expanding chronological folds: train strictly before each OOS segment.
    boundaries = np.linspace(0, len(rows), FOLDS + 2, dtype=int)
    fold_reports = []
    all_uplifts = []
    for fold in range(1, FOLDS + 1):
        train_end = boundaries[fold]
        test_start, test_end = boundaries[fold], boundaries[fold + 1]
        if train_end < MIN_GROUP_SAMPLES or test_end - test_start < 30:
            continue
        if len(np.unique(y[:train_end])) < 2:
            continue
        model = make_pipeline(
            StandardScaler(),
            LogisticRegression(C=0.001, max_iter=2000, class_weight=None, random_state=17),
        )
        model.fit(x[:train_end], y[:train_end])
        probabilities = model.predict_proba(x[test_start:test_end])[:, 1]
        truth = y[test_start:test_end]
        auc = float(roc_auc_score(truth, probabilities)) if len(np.unique(truth)) == 2 else None
        count = max(1, int(math.ceil(len(probabilities) / 3)))
        selected_idx = np.argsort(probabilities)[-count:]
        all_mean = float(np.mean(net[test_start:test_end]))
        selected_mean = float(np.mean(net[test_start:test_end][selected_idx]))
        uplift = selected_mean - all_mean
        all_uplifts.append(uplift)
        fold_reports.append({
            "fold": fold, "train_count": int(train_end),
            "oos_count": int(test_end-test_start), "roc_auc": auc,
            "all_oos_mean_net_r": all_mean,
            "top_tercile_mean_net_r": selected_mean,
            "uplift_net_r": uplift,
        })
    lower = bootstrap_lower_bound(all_uplifts)
    valid = len(fold_reports) >= FOLDS
    positive = valid and all(x["uplift_net_r"] > 0 for x in fold_reports) and lower > 0
    return {
        "verdict": "RESEARCH_UPLIFT_CANDIDATE_NOT_APPROVED" if positive else "NO_ROBUST_POSITIVE_EDGE_DEMONSTRATED",
        "sample_count": len(rows), "folds_valid": len(fold_reports),
        "fold_reports": fold_reports, "uplift_bootstrap_95pct_lower": lower,
        "acceptance_requires": {
            "minimum_qualified_examples": MIN_GROUP_SAMPLES,
            "valid_walk_forward_folds": FOLDS,
            "positive_top_tercile_uplift_every_fold": True,
            "positive_bootstrap_lower_bound": True,
            "production_or_trade_authority": False,
        },
        "artifact_created": False, "shadow_only": True,
        "locked_holdout_read": False,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True, help="matured pre-holdout CSV")
    parser.add_argument("--output", required=True, help="JSON report path")
    args = parser.parse_args()
    report = evaluate(load_rows(args.input))
    Path(args.output).write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
