"""Offline Binance USD-M historical label builder.

Consumes normalized, independently audited CSV extracts. It never connects to
the database, mutates source files, reads the locked holdout, or creates orders.
Funding is accepted only with an explicit per-event coverage attestation and
valid mark prices on every supplied observation.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from collections import defaultdict
from pathlib import Path

from backend.ml_shadow import RAW_FEATURE_NAMES
from backend.vike_research import (
    BAR_MS, HORIZON_BARS, LOCKED_START_MS,
    _adverse_fill, _evaluate_simulation_bars, _simulation_return_components,
)

SOURCE_EXCHANGE = "binance_usdm"
MARKET_SCOPE = "BINANCE_USDM_PERPETUAL"


def _finite_positive(value, field):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field}_INVALID")
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{field}_INVALID")
    return number


def _funding_quote(observations, *, side, entry_fill, coverage_verified):
    """Return signed funding quote; never synthesize a missing mark or rate."""
    if coverage_verified is not True:
        raise ValueError("FUNDING_COVERAGE_NOT_VERIFIED")
    sign = 1.0 if side == "LONG" else -1.0
    total = 0.0
    for row in observations:
        try:
            rate = float(row["funding_rate"])
            mark = float(row["mark_price"])
            timestamp = int(row["funding_time_ms"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError("FUNDING_OBSERVATION_INCOMPLETE")
        if not math.isfinite(rate) or not math.isfinite(mark) or mark <= 0 or timestamp <= 0:
            raise ValueError("FUNDING_OBSERVATION_INVALID")
        total += sign * rate * mark
    if not math.isfinite(total):
        raise ValueError("FUNDING_TOTAL_INVALID")
    return total


def _validate_features(raw):
    if not isinstance(raw, dict):
        raise ValueError("FEATURE_JSON_INVALID")
    missing = set(RAW_FEATURE_NAMES).difference(raw)
    if missing:
        raise ValueError("FEATURES_MISSING:" + ",".join(sorted(missing)))
    values = {}
    for name in RAW_FEATURE_NAMES:
        try:
            value = float(raw[name])
        except (TypeError, ValueError):
            raise ValueError("FEATURE_INVALID:" + name)
        if not math.isfinite(value):
            raise ValueError("FEATURE_NONFINITE:" + name)
        values[name] = value
    return values


def build_event_label(event, candles, funding_rows, *, fee_rate, slippage_rate):
    """Build one auditable label using the current VIKE v3 exit/accounting rules."""
    if str(event.get("source_exchange", SOURCE_EXCHANGE)).lower() != SOURCE_EXCHANGE:
        raise ValueError("NON_BINANCE_SOURCE")
    if str(event.get("market_scope", MARKET_SCOPE)).upper() != MARKET_SCOPE:
        raise ValueError("NON_BINANCE_MARKET_SCOPE")
    side = str(event.get("side", "")).upper()
    if side not in ("LONG", "SHORT"):
        raise ValueError("SIDE_INVALID")
    event_key = str(event.get("event_key", "")).strip()
    if not event_key:
        raise ValueError("EVENT_KEY_MISSING")
    signal = int(event["signal_time_ms"])
    available = int(event["feature_available_time_ms"])
    if signal >= LOCKED_START_MS:
        raise ValueError("LOCKED_HOLDOUT_OR_POST_CUTOFF")
    if available > signal:
        raise ValueError("FEATURE_TIME_LEAKAGE")
    entry = _finite_positive(event["entry_price"], "ENTRY_PRICE")
    atr = _finite_positive(event["atr"], "ATR")
    features = _validate_features(json.loads(event["feature_json"]) if isinstance(event["feature_json"], str) else event["feature_json"])
    stop = entry - 1.5 * atr if side == "LONG" else entry + 1.5 * atr
    target = entry + 3.0 * atr if side == "LONG" else entry - 3.0 * atr
    normalized = sorted(candles, key=lambda x: int(x["open_time_ms"]))
    outcome = _evaluate_simulation_bars(
        {"signal_time_ms": signal, "side": side, "stop_price": stop, "target_price": target},
        normalized, max((int(x["close_time_ms"]) for x in normalized), default=signal) + 1,
    )
    if outcome["state"] != "CLOSED":
        raise ValueError("SIMULATION_" + str(outcome.get("reason", "NOT_MATURED")))
    exit_time_ms = int(outcome["exit_time_ms"])
    # A pre-cutoff signal is not eligible when its outcome matures in the
    # locked holdout. The holdout is never read or used to build a label.
    if exit_time_ms >= LOCKED_START_MS:
        raise ValueError("LABEL_MATURITY_AT_OR_AFTER_LOCKED_CUTOFF")
    exit_price = float(outcome["exit_price"])
    entry_fill = _adverse_fill(entry, side, "ENTRY", float(slippage_rate))
    exit_fill = _adverse_fill(exit_price, side, "EXIT", float(slippage_rate))
    risk = abs(entry - stop)
    # Funding observations strictly after the actual exit are irrelevant.
    # Keep the existing signed funding quote and accounting formula unchanged.
    eligible_funding_rows = []
    for row in funding_rows:
        try:
            funding_time_ms = int(row["funding_time_ms"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError("FUNDING_OBSERVATION_INCOMPLETE")
        if funding_time_ms <= signal:
            raise ValueError("FUNDING_BEFORE_OR_AT_ENTRY")
        if funding_time_ms <= exit_time_ms:
            eligible_funding_rows.append(row)
    funding_quote = _funding_quote(
        eligible_funding_rows, side=side, entry_fill=entry_fill,
        coverage_verified=str(event.get("funding_coverage_verified", "")).lower() == "true",
    )
    components = _simulation_return_components(
        entry_price=entry, exit_price=exit_price, entry_fill=entry_fill,
        exit_fill=exit_fill, side=side, risk_per_unit=risk,
        fee_rate=float(fee_rate), funding_quote=funding_quote,
    )
    exit_bar = int(outcome["bars_held"])
    if outcome["exit_reason"] == "TIME" and exit_bar != HORIZON_BARS:
        raise ValueError("TIME_EXIT_NOT_48_BARS")
    return {
        "event_key": event_key,
        "source_exchange": SOURCE_EXCHANGE, "market_scope": MARKET_SCOPE,
        "symbol": str(event["symbol"]).upper(), "side": side,
        "signal_time_ms": signal, "feature_available_time_ms": available,
        "matured_at_ms": exit_time_ms, "training_eligible": 1,
        "entry_price": entry, "stop_price": stop, "target_price": target,
        "exit_price": exit_price, "exit_reason": outcome["exit_reason"],
        "exit_bar": exit_bar, "bars_held": exit_bar,
        **components, "label": int(components["net_r"] > 0), **features,
    }


def _read_csv(path):
    with Path(path).open(newline="", encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", required=True)
    parser.add_argument("--candles", required=True)
    parser.add_argument("--funding", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument("--fee-rate", type=float, default=0.0005)
    parser.add_argument("--slippage-rate", type=float, default=0.0002)
    args = parser.parse_args()
    events, candles, funding = map(_read_csv, (args.events, args.candles, args.funding))
    candle_index, funding_index = defaultdict(list), defaultdict(list)
    for row in candles:
        candle_index[str(row["symbol"]).upper()].append(row)
    for row in funding:
        funding_index[str(row["symbol"]).upper()].append(row)
    accepted, rejected = [], []
    for event in events:
        symbol = str(event.get("symbol", "")).upper()
        try:
            end = int(event["signal_time_ms"]) + HORIZON_BARS * BAR_MS
            start = int(event["signal_time_ms"])
            bars = [x for x in candle_index[symbol]
                    if int(x["open_time_ms"]) > start and int(x["close_time_ms"]) <= end]
            frows = [x for x in funding_index[symbol]
                     if start < int(x["funding_time_ms"]) <= end]
            accepted.append(build_event_label(
                event, bars, frows, fee_rate=args.fee_rate,
                slippage_rate=args.slippage_rate,
            ))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            rejected.append({"symbol": symbol, "signal_time_ms": event.get("signal_time_ms"),
                             "reason": str(exc)})
    fields = ["event_key", "source_exchange", "market_scope", "symbol", "side",
              "signal_time_ms", "feature_available_time_ms", "matured_at_ms",
              "training_eligible", "entry_price", "stop_price", "target_price",
              "exit_price", "exit_reason", "exit_bar", "bars_held",
              "gross_r", "fees_r", "slippage_r", "funding_r", "net_r", "label",
              *RAW_FEATURE_NAMES]
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(accepted)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    report = {
        "verdict": "BUILT_NOT_APPROVED" if accepted else "NO_QUALIFIED_LABELS",
        "source_exchange": SOURCE_EXCHANGE, "market_scope": MARKET_SCOPE,
        "simulation_contract_version": 3, "horizon_bars": HORIZON_BARS,
        "accepted_rows": len(accepted), "rejected_rows": len(rejected),
        "rejections": rejected, "dataset_sha256": digest,
        "locked_holdout_read": False, "maintenance_brackets_used": False,
        "funding_fallback_used": False, "training_or_model_approval": False,
    }
    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    Path(args.report).write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
