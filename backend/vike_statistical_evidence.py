"""Shared fail-closed statistical evidence for Vike research gates."""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Callable

import numpy as np

BUCKET_MS = 15 * 60 * 1000
MIN_EFFECTIVE_BLOCKS = 20


class StatisticalEvidenceError(ValueError):
    """Statistical evidence is insufficient or malformed."""


def parse_training_eligible(value: Any, *, context: str = "training_eligible") -> bool:
    """Accept only canonical 1/0 eligibility values; never silently coerce."""
    if value == "1":
        return True
    if value == "0":
        return False
    raise StatisticalEvidenceError(f"{context} must be exactly '1' or '0'")


def _finite(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise StatisticalEvidenceError(f"{field} must be finite numeric")
    return float(value)


def validate_group_identity(event: dict[str, Any], group: dict[str, Any]) -> None:
    """Fail closed unless an OOS event belongs to its declared symbol/side group."""
    if not isinstance(group, dict):
        raise StatisticalEvidenceError("research group must be an object")
    group_symbol = group.get("symbol")
    group_side = group.get("side")
    event_symbol = event.get("symbol")
    event_side = event.get("side")
    if not all(isinstance(value, str) and value.strip() for value in
               (group_symbol, group_side, event_symbol, event_side)):
        raise StatisticalEvidenceError("group and event symbol/side must be non-empty strings")
    if event_symbol.strip().upper() != group_symbol.strip().upper():
        raise StatisticalEvidenceError("OOS event symbol does not match research group symbol")
    if event_side.strip().upper() != group_side.strip().upper():
        raise StatisticalEvidenceError("OOS event side does not match research group side")


def _contiguous_bucket_runs(ordered_keys: list[int]) -> list[list[int]]:
    """Split observed 15m buckets at every missing UTC bucket."""
    if not ordered_keys:
        return []
    runs: list[list[int]] = [[ordered_keys[0]]]
    for key in ordered_keys[1:]:
        if key == runs[-1][-1] + 1:
            runs[-1].append(key)
        else:
            runs.append([key])
    return runs


def temporal_block_bootstrap_metrics(
    events: list[dict[str, Any]],
    *,
    value_getter: Callable[[dict[str, Any]], float] = lambda event: event["net_r"],
    iterations: int = 5000,
    seed: int = 17,
    min_buckets: int = 6,
) -> dict[str, float | int]:
    """Moving-block bootstrap on fixed UTC 15m buckets without crossing gaps.

    Events sharing a bucket are sampled together. Candidate blocks are drawn
    only from contiguous observed-bucket runs, so a block can never bridge a
    missing 15m bucket. The predeclared minimum is 20 non-overlapping block
    equivalents across those runs; insufficient temporal support fails closed.
    """
    if not isinstance(events, list) or not events:
        raise StatisticalEvidenceError("events must be a non-empty list")
    buckets: dict[int, list[tuple[float, bool]]] = defaultdict(list)
    for event in events:
        if not isinstance(event, dict) or not isinstance(event.get("selected"), bool):
            raise StatisticalEvidenceError("each event requires an explicit selected Boolean")
        timestamp = event.get("signal_time_ms")
        if isinstance(timestamp, bool) or not isinstance(timestamp, int) or timestamp < 0:
            raise StatisticalEvidenceError("signal_time_ms must be a non-negative integer")
        value = _finite(value_getter(event), "bootstrap event value")
        buckets[timestamp // BUCKET_MS].append((value, event["selected"]))

    ordered_keys = sorted(buckets)
    bucket_count = len(ordered_keys)
    if bucket_count < min_buckets:
        raise StatisticalEvidenceError(
            f"insufficient distinct 15m OOS buckets for temporal bootstrap: {bucket_count} < {min_buckets}"
        )
    if not any(selected for bucket in buckets.values() for _, selected in bucket):
        raise StatisticalEvidenceError("no selected events for temporal bootstrap")
    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 100:
        raise StatisticalEvidenceError("bootstrap iterations must be an integer >= 100")

    block_size = max(2, int(math.ceil(bucket_count ** (1.0 / 3.0))))
    runs = _contiguous_bucket_runs(ordered_keys)
    non_overlapping_block_equivalents = sum(len(run) // block_size for run in runs)
    if non_overlapping_block_equivalents < MIN_EFFECTIVE_BLOCKS:
        raise StatisticalEvidenceError(
            "insufficient non-overlapping contiguous temporal block equivalents: "
            f"{non_overlapping_block_equivalents} < {MIN_EFFECTIVE_BLOCKS} "
            f"(buckets={bucket_count}, block_size={block_size}, runs={len(runs)})"
        )

    # Overlapping moving-block starts are permitted only within a contiguous
    # run. No circular wrap is allowed because it would join the end of the
    # sample to its beginning and could bridge a real temporal discontinuity.
    valid_starts = [
        (run, offset)
        for run in runs
        if len(run) >= block_size
        for offset in range(0, len(run) - block_size + 1)
    ]
    if not valid_starts:
        raise StatisticalEvidenceError("no contiguous temporal blocks available")

    rng = np.random.default_rng(seed)
    selected_draws = np.empty(iterations, dtype=float)
    uplift_draws = np.empty(iterations, dtype=float)
    for draw in range(iterations):
        sampled: list[tuple[float, bool]] = []
        sampled_bucket_count = 0
        while sampled_bucket_count < bucket_count:
            run, offset = valid_starts[int(rng.integers(0, len(valid_starts)))]
            take = min(block_size, bucket_count - sampled_bucket_count)
            for bucket_key in run[offset:offset + take]:
                sampled.extend(buckets[bucket_key])
            sampled_bucket_count += take
        chosen = [value for value, selected in sampled if selected]
        if not chosen:
            selected_draws[draw] = np.nan
            uplift_draws[draw] = np.nan
            continue
        all_mean = float(np.mean([value for value, _ in sampled]))
        selected_mean = float(np.mean(chosen))
        selected_draws[draw] = selected_mean
        uplift_draws[draw] = selected_mean - all_mean

    finite = np.isfinite(selected_draws) & np.isfinite(uplift_draws)
    invalid_draw_count = int(iterations - finite.sum())
    if invalid_draw_count:
        raise StatisticalEvidenceError(
            "temporal bootstrap CI rejected: "
            f"{invalid_draw_count}/{iterations} replicates contained no selected events"
        )
    return {
        "bucket_count": bucket_count,
        "contiguous_run_count": len(runs),
        # Compatibility alias retained for existing Artifact quality contracts.
        # This is NOT a claim that the blocks are statistically independent.
        "independent_block_count": non_overlapping_block_equivalents,
        "non_overlapping_block_equivalents": non_overlapping_block_equivalents,
        "block_independence_established": False,
        "invalid_draw_count": invalid_draw_count,
        "block_size_buckets": block_size,
        "selected_net_expectancy_ci_95_lower_r": float(np.quantile(selected_draws, 0.025)),
        "uplift_ci_95_lower_r": float(np.quantile(uplift_draws, 0.025)),
    }
