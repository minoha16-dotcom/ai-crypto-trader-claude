#!/usr/bin/env python3
"""Read-only Phase 0.1 audit of round-trip execution costs in funding-aware labels."""
from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from scripts import vike_v31_automated_strategy_research_phase0 as phase0


def quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return float("nan")
    pos = (len(ordered) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def cost_summary(rows: list[dict]) -> dict:
    fees = [float(r["fee_r"]) for r in rows]
    gross_abs = [abs(float(r["gross_r"])) for r in rows]
    ratios = [f / g for f, g in zip(fees, gross_abs) if g > 1e-12]
    net = [float(r["net_r"]) for r in rows]
    return {
        "trade_count": len(rows),
        "mean_fee_r": statistics.fmean(fees),
        "median_fee_r": statistics.median(fees),
        "fee_r_p90": quantile(fees, .90),
        "fee_r_p95": quantile(fees, .95),
        "fee_r_p99": quantile(fees, .99),
        "max_fee_r": max(fees),
        "mean_abs_gross_r": statistics.fmean(gross_abs),
        "mean_fee_to_abs_gross_ratio": statistics.fmean(ratios) if ratios else None,
        "fee_exceeds_abs_gross_count": sum(f > g for f, g in zip(fees, gross_abs)),
        "mean_net_r": statistics.fmean(net),
    }


def run(labels_csv: Path, output_root: Path) -> dict:
    labels_csv = labels_csv.resolve()
    if labels_csv.name.lower() != "labels.csv":
        raise ValueError("--labels-csv must point to the original labels.csv")
    source_report, _, hashes = phase0.validate_bundle(labels_csv)
    rows, skipped = phase0.load_rows(labels_csv, source_report)

    groups = defaultdict(list)
    for row in rows:
        groups[("overall", "ALL")].append(row)
        groups[("symbol", row["symbol"])].append(row)
        groups[("direction", row["side"])].append(row)
        groups[("symbol_direction", f'{row["symbol"]}|{row["side"]}')].append(row)

    summary_rows = []
    for (dimension, group), members in sorted(groups.items()):
        summary_rows.append({"dimension": dimension, "group": group, **cost_summary(members)})

    ranked = sorted(rows, key=lambda r: (r["fee_r"], r["symbol"], r["side"], r["signal_time_ms"]), reverse=True)
    fee_tail = []
    for row in ranked[:max(1, math.ceil(len(ranked) * .01))]:
        fee_tail.append({
            "symbol": row["symbol"], "side": row["side"],
            "signal_time_ms": row["signal_time_ms"], "month": row["month"],
            "gross_r": row["gross_r"], "fee_r": row["fee_r"],
            "funding_r": row["funding_r"], "net_r": row["net_r"],
            "exit_reason": row["exit_reason"],
            "fee_exceeds_abs_gross": row["fee_r"] > abs(row["gross_r"]),
            "review_required": True,
        })

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = output_root.resolve() / run_id
    out_dir.mkdir(parents=True, exist_ok=False)
    for name, data in (("fee_cost_diagnostics.csv", summary_rows), ("fee_cost_tail.csv", fee_tail)):
        with (out_dir / name).open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(data[0]))
            writer.writeheader()
            writer.writerows(data)

    report = {
        "schema_version": 1,
        "run_id": run_id,
        "status": "COMPLETED_READ_ONLY_COST_AUDIT",
        "verdict": "COST_DISTRIBUTION_REVIEW_REQUIRED_BEFORE_PHASE1_BACKTEST",
        "source": {
            **hashes,
            "source_run_id": source_report["run_id"],
            "rows_used": len(rows),
            "rows_skipped_non_funding_aware": skipped,
            "funding_attestation_status": source_report.get("funding_attestation_status"),
            "funding_completeness_status": source_report.get("funding_completeness_status"),
        },
        "overall": cost_summary(rows),
        "outputs": ["fee_cost_diagnostics.csv", "fee_cost_tail.csv"],
        "safety": {
            "source_labels_modified": False, "source_sidecars_modified": False,
            "holdout_accessed": False, "labels_regenerated": False,
            "model_training_started": False, "trading_enabled": False,
        },
        "limitations": [
            "Fee R is reconstructed from the source per-unit entry and exit fees divided by 1.5 ATR.",
            "This audit does not prove exchange fee schedules or actual fills.",
            "Funding provenance remains hash-attested only.",
            "Maintenance margin, leverage, isolated-wallet evolution and liquidation are not modeled.",
            "Fee-tail rows are review-only; no clipping or exclusion is performed.",
        ],
    }
    (out_dir / "fee_cost_audit_report.json").write_text(
        json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    return {"output_dir": str(out_dir), "report": report}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels-csv", required=True, type=Path)
    parser.add_argument("--output-root", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = run(args.labels_csv, args.output_root)
        report = result["report"]
        print(json.dumps({
            "status": report["status"], "verdict": report["verdict"],
            "output_dir": result["output_dir"],
            "trade_count": report["overall"]["trade_count"],
            "mean_fee_r": report["overall"]["mean_fee_r"],
            "fee_r_p99": report["overall"]["fee_r_p99"],
            "max_fee_r": report["overall"]["max_fee_r"],
            "source_labels_modified": False, "holdout_accessed": False,
            "trading_enabled": False,
        }, indent=2))
        return 0
    except Exception as exc:
        parser.exit(2, f"ERROR: {exc}\\n")


if __name__ == "__main__":
    raise SystemExit(main())
