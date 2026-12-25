"""Compatibility gate for the immutable 2026-11-25 Nested LR reference.

The original script and output artifacts are never rewritten. The runner
requires the exact historical input bytes and compares regenerated CSVs to
the preserved reference artifacts. It refuses substitutes and never reads
the sealed 2026-05..2026-10 holdout.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

EXPECTED = {
    "labels.csv": ("34332d75c896c9f94fdddf459987473765e1bdf8305c2cb2d999386f3c2a9f02", 25357156),
    "vike_nested_logistic_walkforward.py": ("d50a3cf32f04e2c30207c25465f4574d06eda829bf5275e84cfc424db3d2c717", 8092),
    "vike_nested_logistic_walkforward_folds.csv": ("b7b9090515e0e86edd7a2e24decfb6b0aed32d6b694c2c10371a4a273498ef52", 3324),
    "vike_nested_logistic_walkforward_oos_predictions.csv": ("5386eb806c509cc2aee72f181158a092b079caca59735007f1284454288068e3", 571536),
    "vike_nested_logistic_walkforward_report.txt": ("26b3c1f5944bca74c95354c9109766edb6e5ee0b1dec23fe1687d57793c98554", 3946),
}


def fingerprint(path):
    data = Path(path).read_bytes()
    return hashlib.sha256(data).hexdigest(), len(data)


def verify_file(path, expected_name):
    actual = fingerprint(path)
    expected = EXPECTED[expected_name]
    if actual != expected:
        raise ValueError(f"REFERENCE_IDENTITY_MISMATCH:{expected_name}:expected={expected}:actual={actual}")
    return {"sha256": actual[0], "bytes": actual[1]}


def run_compatibility_replay(reference_dir, output_path):
    root = Path(reference_dir)
    evidence = {name: verify_file(root / name, name) for name in EXPECTED}
    with tempfile.TemporaryDirectory(prefix="vike-nested-compat-") as temp:
        folds = Path(temp) / "folds.csv"
        predictions = Path(temp) / "oos.csv"
        script = root / "vike_nested_logistic_walkforward.py"
        labels = root / "labels.csv"
        subprocess.run([
            sys.executable, str(script), str(labels), "--folds", "5",
            "--initial-train-frac", "0.50", "--test-window-frac", "0.10",
            "--inner-validation-frac", "0.20", "--min-inner-selected", "50",
            "--out", str(folds), "--oos-out", str(predictions),
        ], check=True, cwd=temp)
        regenerated_folds = list(csv.DictReader(folds.open(newline="", encoding="utf-8-sig")))
        original_folds = list(csv.DictReader((root / "vike_nested_logistic_walkforward_folds.csv").open(newline="", encoding="utf-8-sig")))
        regenerated_oos = list(csv.DictReader(predictions.open(newline="", encoding="utf-8-sig")))
        original_oos = list(csv.DictReader((root / "vike_nested_logistic_walkforward_oos_predictions.csv").open(newline="", encoding="utf-8-sig")))
        if len(regenerated_folds) != len(original_folds) or len(regenerated_oos) != 5839 or len(original_oos) != 5839:
            raise ValueError("REPLAY_ROW_COUNT_MISMATCH")
        def key(row):
            return (row["symbol"], row["side"], row["signal_time_ms"])
        actual_by_key = {key(row): row for row in regenerated_oos}
        expected_by_key = {key(row): row for row in original_oos}
        if len(actual_by_key) != 5839 or actual_by_key.keys() != expected_by_key.keys():
            raise ValueError("REPLAY_EVENT_KEY_SET_MISMATCH")
        max_score_delta = 0.0
        max_net_delta = 0.0
        for event_key, expected in expected_by_key.items():
            actual = actual_by_key[event_key]
            for field in ("label", "exit_reason", "fold", "chosen_C_inner_only",
                          "chosen_top_pct_inner_only", "selected_by_inner_only"):
                if actual[field] != expected[field]:
                    raise ValueError(f"REPLAY_EXACT_FIELD_MISMATCH:{field}:{event_key}")
            max_score_delta = max(max_score_delta, abs(float(actual["score"]) - float(expected["score"])))
            max_net_delta = max(max_net_delta, abs(float(actual["net_r"]) - float(expected["net_r"])))
        if max_score_delta > 1e-10 or max_net_delta > 1e-10:
            raise ValueError("REPLAY_NUMERIC_TOLERANCE_EXCEEDED")
    report = {
        "verdict": "COMPATIBILITY_REPLAY_PASS",
        "reference_profile": "NESTED_GLOBAL_5FOLD_V20261125",
        "reference_artifacts": evidence,
        "oos_rows": 5839, "oos_event_keys_matched": 5839,
        "max_abs_score_delta": max_score_delta, "max_abs_net_r_delta": max_net_delta,
        "holdout_read": False, "source_artifacts_mutated": False,
        "database_accessed": False, "production_mutation": False,
    }
    Path(output_path).write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference-dir", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    print(json.dumps(run_compatibility_replay(args.reference_dir, args.output), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
