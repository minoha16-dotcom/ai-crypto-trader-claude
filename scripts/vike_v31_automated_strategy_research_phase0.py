#!/usr/bin/env python3
"""Vike V3.1 Phase-0 diagnostics for funding-aware labels.

Read-only descriptive diagnostics. Does not generate events, relabel data,
train models, select strategy parameters, or access the locked holdout.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

BAR_MS = 900_000
DEV_START_MS = 1_698_796_800_000  # 2023-11-01T00:00:00Z
DEV_END_MS = 1_777_593_600_000    # 2026-05-01T00:00:00Z
SCOPE = "FUNDING_AWARE_PRICE_ONLY_NO_MARGIN_OR_LIQUIDATION"
REQUIRED = {
    "symbol", "signal_time_ms", "feature_available_time_ms",
    "htf_1h_close_time_ms", "htf_4h_close_time_ms", "entry_time_ms",
    "side", "atr", "label_status", "net_r", "exit_time_ms", "exit_reason",
    "gross_pnl_per_unit", "entry_fee_per_unit", "exit_fee_per_unit",
    "funding_cashflow_per_unit", "atr_pct", "donchian_width_pct",
    "volume_ratio", "channel_position",
}
FEATURES = ("atr_pct", "donchian_width_pct", "volume_ratio", "channel_position")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read valid JSON sidecar {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def finite(row: dict, key: str, *, positive=False, nonnegative=False) -> float:
    try:
        value = float(row[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"missing/non-numeric {key}") from exc
    if not math.isfinite(value):
        raise ValueError(f"non-finite {key}")
    if positive and value <= 0:
        raise ValueError(f"{key} must be > 0")
    if nonnegative and value < 0:
        raise ValueError(f"{key} must be >= 0")
    return value


def integer(row: dict, key: str) -> int:
    try:
        value = int(row[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"missing/non-integer {key}") from exc
    return value


def false_flag(obj: dict, keys: tuple[str, ...], label: str) -> None:
    present = [key for key in keys if key in obj]
    if not present:
        raise ValueError(f"{label}: none of {keys} is present")
    if any(obj[key] is not False for key in present):
        raise ValueError(f"{label} must be false")


def validate_bundle(labels_path: Path) -> tuple[dict, dict, dict]:
    report_path = labels_path.parent / "research_report.json"
    manifest_path = labels_path.parent / "dataset_manifest.json"
    report = read_json(report_path)
    manifest = read_json(manifest_path)

    if report.get("run_id") != manifest.get("run_id"):
        raise ValueError("report/manifest run_id mismatch")
    if report.get("label_scope") != SCOPE or manifest.get("label_scope") != SCOPE:
        raise ValueError("source sidecars are not the required funding-aware scope")
    if report.get("timeframe") != "15m":
        raise ValueError("source report timeframe must be 15m")
    if report.get("funding_local_csv_hashes_match") is not True:
        raise ValueError("funding local CSV hash attestation is not true")
    if not manifest.get("funding_attestation_sha256"):
        raise ValueError("manifest funding attestation SHA-256 is missing")
    if report.get("source_file_hashes") != manifest.get("source_file_hashes"):
        raise ValueError("report/manifest source_file_hashes mismatch")

    false_flag(report, ("locked_holdout_accessed", "locked_holdout_months_accessed"), "report holdout flag")
    false_flag(manifest, ("locked_holdout_accessed", "locked_holdout_months_accessed"), "manifest holdout flag")
    false_flag(report, ("raw_data_mutated",), "report raw_data_mutated")
    false_flag(manifest, ("raw_data_mutated",), "manifest raw_data_mutated")
    false_flag(report, ("model_training_started",), "report model_training_started")
    false_flag(manifest, ("model_training_started",), "manifest model_training_started")

    actual_hash = sha256(labels_path)
    for obj, name in ((report, "report"), (manifest, "manifest")):
        declared = obj.get("labels_csv_sha256")
        if declared is not None and declared != actual_hash:
            raise ValueError(f"{name} labels_csv_sha256 mismatch")
    if report.get("event_count") is None or report.get("labeled_event_count") is None:
        raise ValueError("source report lacks event/labeled counts")
    return report, manifest, {
        "labels_csv_sha256": actual_hash,
        "research_report_sha256": sha256(report_path),
        "dataset_manifest_sha256": sha256(manifest_path),
        "funding_attestation_sha256": manifest["funding_attestation_sha256"],
    }


def load_rows(labels_path: Path, report: dict) -> tuple[list[dict], int]:
    with labels_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError("labels CSV has no header")
        missing = REQUIRED - set(reader.fieldnames)
        if missing:
            raise ValueError(f"labels CSV missing required columns: {sorted(missing)}")
        source_rows = list(reader)

    if len(source_rows) != int(report["event_count"]):
        raise ValueError("CSV row count does not match source report event_count")

    selected = []
    seen = set()
    for row in source_rows:
        if row.get("label_status") != "LABELED_FUNDING_AWARE":
            continue
        symbol = str(row["symbol"]).upper()
        side = str(row["side"]).upper()
        if side not in ("LONG", "SHORT"):
            raise ValueError(f"invalid side {side}")
        signal = integer(row, "signal_time_ms")
        entry = integer(row, "entry_time_ms")
        exit_time = integer(row, "exit_time_ms")
        feature_time = integer(row, "feature_available_time_ms")
        htf1 = integer(row, "htf_1h_close_time_ms")
        htf4 = integer(row, "htf_4h_close_time_ms")
        key = (symbol, side, signal)
        if key in seen:
            raise ValueError(f"duplicate event key {key}")
        seen.add(key)

        if not DEV_START_MS <= signal < DEV_END_MS:
            raise ValueError(f"signal outside frozen development window: {key}")
        if not DEV_START_MS <= entry < DEV_END_MS or not DEV_START_MS <= exit_time < DEV_END_MS:
            raise ValueError(f"entry/exit outside frozen development window: {key}")
        if signal % BAR_MS != BAR_MS - 1:
            raise ValueError(f"signal is not a closed 15m candle: {key}")
        if entry != signal + 1:
            raise ValueError(f"entry is not next 15m bar open: {key}")
        if exit_time <= entry or (exit_time + 1 - entry) % BAR_MS != 0:
            raise ValueError(f"invalid 15m exit timing: {key}")
        if feature_time > signal or htf1 > signal or htf4 > signal:
            raise ValueError(f"future feature/HTF context: {key}")

        atr = finite(row, "atr", positive=True)
        gross = finite(row, "gross_pnl_per_unit")
        entry_fee = finite(row, "entry_fee_per_unit", nonnegative=True)
        exit_fee = finite(row, "exit_fee_per_unit", nonnegative=True)
        funding = finite(row, "funding_cashflow_per_unit")
        net = finite(row, "net_r")
        denominator = 1.5 * atr
        gross_r = gross / denominator
        fee_r = (entry_fee + exit_fee) / denominator
        funding_r = funding / denominator
        reconstructed = gross_r - fee_r + funding_r
        if not math.isclose(net, reconstructed, rel_tol=0.0, abs_tol=1e-8):
            raise ValueError(f"Net R accounting mismatch for {key}: stored={net}, rebuilt={reconstructed}")

        item = {
            "symbol": symbol, "side": side, "signal_time_ms": signal,
            "entry_time_ms": entry, "exit_time_ms": exit_time,
            "month": datetime.fromtimestamp(signal / 1000, tz=timezone.utc).strftime("%Y-%m"),
            "exit_reason": str(row["exit_reason"] or "UNKNOWN").lower(),
            "gross_r": gross_r, "fee_r": fee_r, "funding_r": funding_r,
            "net_r": net,
            "holding_bars": int((exit_time + 1 - entry) / BAR_MS),
        }
        for feature in FEATURES:
            item[feature] = finite(row, feature)
        selected.append(item)

    if len(selected) != int(report["labeled_event_count"]):
        raise ValueError("funding-aware row count does not match source report labeled_event_count")
    if not selected:
        raise ValueError("no LABELED_FUNDING_AWARE rows")
    return selected, len(source_rows) - len(selected)


def quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return float("nan")
    pos = (len(ordered) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def summarize(rows: list[dict]) -> dict:
    def vals(key):
        return [float(row[key]) for row in rows]
    net, gross, fee, funding = (vals(k) for k in ("net_r", "gross_r", "fee_r", "funding_r"))
    n = len(rows)
    return {
        "trade_count": n,
        "win_rate": sum(x > 0 for x in net) / n,
        "mean_net_r": statistics.fmean(net),
        "median_net_r": statistics.median(net),
        "std_net_r": statistics.stdev(net) if n > 1 else 0.0,
        "net_r_p10": quantile(net, .10), "net_r_p25": quantile(net, .25),
        "net_r_p50": quantile(net, .50), "net_r_p75": quantile(net, .75),
        "net_r_p90": quantile(net, .90),
        "mean_gross_r": statistics.fmean(gross),
        "mean_fee_r": statistics.fmean(fee),
        "mean_funding_r": statistics.fmean(funding),
        "total_net_r": math.fsum(net),
        "mean_holding_bars": statistics.fmean(vals("holding_bars")),
    }


def bucket(value: float, cuts: tuple[float, ...], labels: tuple[str, ...]) -> str:
    for cut, label in zip(cuts, labels):
        if value <= cut:
            return label
    return labels[-1]


def diagnostic_groups(rows: list[dict]) -> list[dict]:
    dimensions = {
        "symbol": lambda r: r["symbol"],
        "direction": lambda r: r["side"],
        "symbol_direction": lambda r: f'{r["symbol"]}|{r["side"]}',
        "month": lambda r: r["month"],
        "exit_reason": lambda r: r["exit_reason"],
        "holding_duration": lambda r: bucket(r["holding_bars"], (1, 4, 12, 24, 48), ("1", "2-4", "5-12", "13-24", "25-48")),
        "atr_pct_band": lambda r: bucket(r["atr_pct"], (.0025, .005, .01, .02, .04), ("<=0.25%", "0.25-0.5%", "0.5-1%", "1-2%", "2-4%", ">4%")),
        "donchian_width_band": lambda r: bucket(r["donchian_width_pct"], (.005, .01, .02, .04, .08), ("<=0.5%", "0.5-1%", "1-2%", "2-4%", "4-8%", ">8%")),
        "volume_ratio_band": lambda r: bucket(r["volume_ratio"], (.5, 1, 1.5, 2, 5, 10, 50), ("<=0.5", "0.5-1", "1-1.5", "1.5-2", "2-5", "5-10", "10-50", ">50")),
        "channel_position_band": lambda r: bucket(r["channel_position"], (-1, -.5, 0, .5, 1, 2, 3), ("<=-1", "-1--0.5", "-0.5-0", "0-0.5", "0.5-1", "1-2", "2-3", ">3")),
    }
    grouped = defaultdict(list)
    for row in rows:
        for dimension, getter in dimensions.items():
            grouped[(dimension, getter(row))].append(row)
    output = []
    for (dimension, group), members in sorted(grouped.items()):
        output.append({"dimension": dimension, "group": group, **summarize(members)})
    return output


def outlier_rows(rows: list[dict]) -> list[dict]:
    ranked = sorted(rows, key=lambda r: (abs(r["net_r"]), r["symbol"], r["side"], r["signal_time_ms"]), reverse=True)
    count = max(1, math.ceil(len(ranked) * .01))
    result = []
    for row in ranked[:count]:
        flags = []
        if abs(row["net_r"]) >= 3:
            flags.append("ABS_NET_R_GE_3")
        if abs(row["atr_pct"]) > .05:
            flags.append("ATR_PCT_GT_5")
        if abs(row["donchian_width_pct"]) > .20:
            flags.append("DONCHIAN_WIDTH_PCT_GT_20")
        if row["volume_ratio"] > 50:
            flags.append("VOLUME_RATIO_GT_50")
        if abs(row["channel_position"]) > 3:
            flags.append("ABS_CHANNEL_POSITION_GT_3")
        result.append({
            "symbol": row["symbol"], "side": row["side"],
            "signal_time_ms": row["signal_time_ms"], "month": row["month"],
            "gross_r": row["gross_r"], "fee_r": row["fee_r"],
            "funding_r": row["funding_r"], "net_r": row["net_r"],
            "exit_reason": row["exit_reason"], "holding_bars": row["holding_bars"],
            "atr_pct": row["atr_pct"], "donchian_width_pct": row["donchian_width_pct"],
            "volume_ratio": row["volume_ratio"], "channel_position": row["channel_position"],
            "review_flags": "|".join(flags) if flags else "TOP_ABS_NET_R_1PCT_REVIEW",
            "auto_clipped": False, "auto_excluded": False,
        })
    return result


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def run(labels_csv: Path, output_root: Path) -> dict:
    labels_csv = labels_csv.resolve()
    if labels_csv.name.lower() != "labels.csv":
        raise ValueError("--labels-csv must point to the original labels.csv")
    report, manifest, hashes = validate_bundle(labels_csv)
    rows, skipped = load_rows(labels_csv, report)
    summaries = diagnostic_groups(rows)
    outliers = outlier_rows(rows)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output_dir = output_root.resolve() / run_id
    output_dir.mkdir(parents=True, exist_ok=False)

    write_csv(output_dir / "phase0_diagnostics.csv", summaries)
    write_csv(output_dir / "phase0_outliers.csv", outliers)
    overall = summarize(rows)
    report_out = {
        "schema_version": 1,
        "experiment_name": "Vike-V3.1-Automated-Strategy-Research-Engine-Phase-0",
        "run_id": run_id,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "status": "COMPLETED_DIAGNOSTICS_ONLY",
        "verdict": "DIAGNOSIS_REQUIRED_BEFORE_STRATEGY_SEARCH",
        "source": {
            **hashes, "source_run_id": report["run_id"],
            "source_label_scope": report["label_scope"],
            "source_timeframe": report["timeframe"],
            "source_event_count": int(report["event_count"]),
            "source_labeled_count": int(report["labeled_event_count"]),
            "rows_used": len(rows), "rows_skipped_non_funding_aware": skipped,
            "funding_attestation_status": report.get("funding_attestation_status"),
            "funding_completeness_status": report.get("funding_completeness_status"),
        },
        "scope": {
            "venue": "Binance USD-M", "market_type": "USDT perpetual futures",
            "timeframe": "15m", "context_timeframes": ["1h", "4h"],
            "symbols": sorted({r["symbol"] for r in rows}),
            "development_start_utc": "2023-11-01T00:00:00Z",
            "development_end_exclusive_utc": "2026-05-01T00:00:00Z",
            "locked_holdout_accessed": False, "raw_data_mutated": False,
            "labels_regenerated": False, "model_training_started": False,
            "strategy_parameters_changed": False, "trading_enabled": False,
        },
        "overall": overall,
        "diagnostic_dimensions": sorted({r["dimension"] for r in summaries}),
        "diagnostic_row_count": len(summaries),
        "outlier_review": {
            "rows_exported": len(outliers),
            "selection": "top 1 percent by absolute net_r, minimum one row",
            "auto_clipped": False, "auto_excluded": False,
            "requires_manual_raw_OHLC_review": True,
        },
        "limitations": [
            "Funding source is hash-attested only; independent retrieval completeness/provenance is not verified.",
            "Maintenance margin, leverage, isolated wallet evolution and liquidation are not modeled.",
            "This phase is descriptive and does not test or select strategies.",
            "Outlier rows are flagged for review only; no clipping or automatic exclusion is performed.",
        ],
        "acceptance": {
            "strategy_search_authorized": False,
            "reason": "Phase 0 diagnostics must be reviewed and signed off before hypothesis generation.",
        },
    }
    (output_dir / "phase0_report.json").write_text(
        json.dumps(report_out, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    (output_dir / "run_manifest.json").write_text(json.dumps({
        "run_id": run_id, "source_hashes": hashes,
        "outputs": ["phase0_report.json", "phase0_diagnostics.csv", "phase0_outliers.csv"],
        "source_files_modified": False, "source_labels_uploaded": False,
        "holdout_accessed": False, "trading_enabled": False,
    }, indent=2) + "\n", encoding="utf-8")
    return {"output_dir": str(output_dir), "report": report_out}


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
            "output_dir": result["output_dir"], "trade_count": report["overall"]["trade_count"],
            "mean_gross_r": report["overall"]["mean_gross_r"],
            "mean_net_r": report["overall"]["mean_net_r"],
            "summary_rows": report["diagnostic_row_count"],
            "locked_holdout_accessed": False, "trading_enabled": False,
        }, indent=2))
        return 0
    except Exception as exc:
        parser.exit(2, f"ERROR: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
