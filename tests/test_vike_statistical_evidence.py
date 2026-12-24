import math

import pytest

from backend.vike_statistical_evidence import (
    StatisticalEvidenceError,
    parse_training_eligible,
    temporal_block_bootstrap_metrics,
)


def test_training_eligibility_accepts_only_canonical_binary_strings():
    assert parse_training_eligible("1") is True
    assert parse_training_eligible("0") is False
    for value in (None, "", "true", "false", "2", 1, 0, " 1", "01"):
        with pytest.raises(StatisticalEvidenceError):
            parse_training_eligible(value)


def test_temporal_bootstrap_keeps_synchronous_events_in_same_bucket():
    events = []
    for bucket in range(100):
        # Two symbols/events in the same 15m bucket must travel together.
        events.extend([
            {"signal_time_ms": 1_700_000_000_000 + bucket * 900_000, "net_r": 0.10, "selected": True},
            {"signal_time_ms": 1_700_000_000_000 + bucket * 900_000 + 1, "net_r": -0.02, "selected": False},
        ])
    result = temporal_block_bootstrap_metrics(events, iterations=500, seed=17)
    assert result["bucket_count"] == 100
    assert result["independent_block_count"] >= 20  # compatibility alias
    assert result["non_overlapping_block_equivalents"] == result["independent_block_count"]
    assert result["block_independence_established"] is False
    assert result["invalid_draw_count"] == 0
    assert result["block_size_buckets"] >= 2
    assert result["selected_net_expectancy_ci_95_lower_r"] > 0
    assert result["uplift_ci_95_lower_r"] > 0


def test_temporal_bootstrap_rejects_fewer_than_six_distinct_buckets():
    events = [
        {"signal_time_ms": 1_700_000_000_000 + bucket * 900_000, "net_r": 0.1, "selected": True}
        for bucket in range(5)
    ]
    with pytest.raises(StatisticalEvidenceError, match="distinct 15m OOS buckets"):
        temporal_block_bootstrap_metrics(events, iterations=500)


def test_temporal_bootstrap_rejects_missing_selection_and_bad_timestamp():
    with pytest.raises(StatisticalEvidenceError, match="selected Boolean"):
        temporal_block_bootstrap_metrics([{"signal_time_ms": 1_700_000_000_000, "net_r": 0.1}])
    with pytest.raises(StatisticalEvidenceError, match="signal_time_ms"):
        temporal_block_bootstrap_metrics([{"signal_time_ms": True, "net_r": 0.1, "selected": True}])


def test_walk_forward_loader_rejects_unknown_eligibility_and_skips_explicit_zero(tmp_path):
    import csv
    from backend.ml_shadow import RAW_FEATURE_NAMES
    from scripts.vike_lr_walk_forward import load_rows

    path = tmp_path / "eligibility.csv"
    fields = ["event_key", "signal_time_ms", "feature_available_time_ms", "matured_at_ms",
              "training_eligible", "side", "symbol", "label", "gross_r", "fees_r",
              "slippage_r", "funding_r", "net_r", *RAW_FEATURE_NAMES]
    row = {name: "0.5" for name in RAW_FEATURE_NAMES}
    row.update({"event_key": "event-1", "signal_time_ms": "1700000000000",
                "feature_available_time_ms": "1700000000000", "matured_at_ms": "1700000000001",
                "training_eligible": "0", "side": "LONG", "symbol": "BTCUSDT",
                "label": "1", "gross_r": "0.02", "fees_r": "0.005",
                "slippage_r": "0.005", "funding_r": "0", "net_r": "0.01"})
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader(); writer.writerow(row)
    assert load_rows(path) == []
    row["training_eligible"] = "unknown"
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader(); writer.writerow(row)
    with pytest.raises(ValueError, match="training_eligible"):
        load_rows(path)


def test_temporal_bootstrap_splits_gaps_and_never_treats_them_as_contiguous():
    from backend.vike_statistical_evidence import _contiguous_bucket_runs, BUCKET_MS

    keys = list(range(50)) + list(range(1000, 1050))
    runs = _contiguous_bucket_runs(keys)
    assert [len(run) for run in runs] == [50, 50]
    events = [
        {"signal_time_ms": key * BUCKET_MS, "net_r": 0.10, "selected": True}
        for key in keys
    ]
    result = temporal_block_bootstrap_metrics(events, iterations=300)
    assert result["contiguous_run_count"] == 2
    assert result["independent_block_count"] >= 20


def test_temporal_bootstrap_rejects_many_buckets_without_enough_contiguous_blocks():
    from backend.vike_statistical_evidence import BUCKET_MS

    # 100 observations, but each is separated by a missing 15m bucket.
    events = [
        {"signal_time_ms": index * 2 * BUCKET_MS, "net_r": 0.10, "selected": True}
        for index in range(100)
    ]
    with pytest.raises(StatisticalEvidenceError, match="non-overlapping contiguous temporal block equivalents"):
        temporal_block_bootstrap_metrics(events, iterations=300)


def test_group_identity_rejects_wrong_symbol_or_side():
    from backend.vike_statistical_evidence import validate_group_identity

    group = {"symbol": "BTCUSDT", "side": "LONG"}
    validate_group_identity({"symbol": "btcusdt", "side": "long"}, group)
    with pytest.raises(StatisticalEvidenceError, match="symbol"):
        validate_group_identity({"symbol": "ETHUSDT", "side": "LONG"}, group)
    with pytest.raises(StatisticalEvidenceError, match="side"):
        validate_group_identity({"symbol": "BTCUSDT", "side": "SHORT"}, group)


def test_temporal_bootstrap_rejects_any_replicate_without_selected_events(monkeypatch):
    from backend import vike_statistical_evidence as evidence

    # Selected observations are concentrated in the first 20 buckets. Force
    # every sampled block to come from the final, unselected part of the series.
    events = [
        {"signal_time_ms": 1_700_000_000_000 + bucket * evidence.BUCKET_MS,
         "net_r": 0.1 if bucket < 20 else -0.1,
         "selected": bucket < 20}
        for bucket in range(100)
    ]

    class LastBlockRng:
        def integers(self, low, high):
            return high - 1

    monkeypatch.setattr(evidence.np.random, "default_rng", lambda seed: LastBlockRng())
    with pytest.raises(StatisticalEvidenceError, match="CI rejected.*replicates contained no selected events"):
        evidence.temporal_block_bootstrap_metrics(events, iterations=100)


def test_temporal_bootstrap_reports_block_count_as_support_proxy_for_correlated_data():
    from backend.vike_statistical_evidence import BUCKET_MS

    # Values are perfectly correlated within consecutive five-bucket groups.
    events = []
    for bucket in range(100):
        regime_value = 0.2 if (bucket // 5) % 2 == 0 else -0.1
        events.append({
            "signal_time_ms": 1_700_000_000_000 + bucket * BUCKET_MS,
            "net_r": regime_value,
            "selected": True,
        })
    result = temporal_block_bootstrap_metrics(events, iterations=500, seed=29)
    assert result["non_overlapping_block_equivalents"] >= 20
    assert result["block_independence_established"] is False
    assert result["invalid_draw_count"] == 0
    assert math.isfinite(result["selected_net_expectancy_ci_95_lower_r"])
    assert math.isfinite(result["uplift_ci_95_lower_r"])
