"""Read-only cost and regime diagnostics for a VIKE historical label CSV.

This utility does not train a model, change strategy rules, read the locked
holdout, or mutate input files. It reports symbol/month/side and optional
volatility/channel-width groups, plus a 2x execution-cost stress.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from collections import defaultdict
from pathlib import Path


def number(row, key):
    value = float(row[key])
    if not math.isfinite(value):
        raise ValueError(f"non-finite {key}")
    return value


def summarize(rows, keys):
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row.get(k, "") for k in keys)].append(row)
    output = []
    for group, items in sorted(groups.items()):
        n = len(items)
        mean = lambda field: sum(number(x, field) for x in items) / n
        gross, fees, slip, funding, net = (mean(k) for k in
            ("gross_r", "fees_r", "slippage_r", "funding_r", "net_r"))
        output.append({
            **dict(zip(keys, group)), "n": n,
            "mean_gross_r": gross, "mean_fees_r": fees,
            "mean_slippage_r": slip, "mean_funding_r": funding,
            "mean_cost_burden_r": fees + slip,
            "mean_net_r": net,
            "positive_net_rate": sum(number(x, "net_r") > 0 for x in items) / n,
            "mean_net_r_2x_execution_cost": gross - 2 * fees - 2 * slip - funding,
        })
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()
    with Path(args.input).open(newline="", encoding="utf-8-sig") as stream:
        rows = list(csv.DictReader(stream))
    required = {"event_key", "symbol", "side", "signal_time_ms",
                "gross_r", "fees_r", "slippage_r", "funding_r", "net_r"}
    if not rows or not required.issubset(rows[0]):
        raise SystemExit("Input is empty or missing required VIKE accounting columns")
    seen = set()
    for row in rows:
        if row["event_key"] in seen:
            raise SystemExit("Duplicate event_key detected; refusing grouped audit")
        seen.add(row["event_key"])
        expected = number(row, "gross_r") - number(row, "fees_r") - number(row, "slippage_r") - number(row, "funding_r")
        if not math.isclose(expected, number(row, "net_r"), rel_tol=1e-8, abs_tol=1e-8):
            raise SystemExit("net_r accounting identity mismatch")
    for row in rows:
        from datetime import datetime, timezone
        row["month"] = datetime.fromtimestamp(int(row["signal_time_ms"]) / 1000, timezone.utc).strftime("%Y-%m")
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    reports = {
        "overall": summarize(rows, []),
        "by_symbol": summarize(rows, ["symbol"]),
        "by_month": summarize(rows, ["month"]),
        "by_side": summarize(rows, ["side"]),
        "by_symbol_side": summarize(rows, ["symbol", "side"]),
        "by_month_side": summarize(rows, ["month", "side"]),
    }
    for name, data in reports.items():
        path = out / f"{name}.csv"
        fields = list(data[0]) if data else []
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            if fields:
                writer.writeheader()
                writer.writerows(data)
    summary = {
        "verdict": "DIAGNOSTIC_ONLY_NOT_MODEL_APPROVAL",
        "rows": len(rows), "unique_event_keys": len(seen),
        "mean_net_r": sum(number(x, "net_r") for x in rows) / len(rows),
        "mean_cost_burden_r": sum(number(x, "fees_r") + number(x, "slippage_r") for x in rows) / len(rows),
        "double_cost_mean_net_r": sum(
            number(x, "gross_r") - 2 * number(x, "fees_r")
            - 2 * number(x, "slippage_r") - number(x, "funding_r") for x in rows
        ) / len(rows),
        "group_reports": list(reports),
        "holdout_read": False, "source_rows_mutated": False,
        "model_training_performed": False,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
