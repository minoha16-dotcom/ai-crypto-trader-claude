"""Shared temporal membership rules for VIKE Logistic Regression WFO profiles.

This module does not define fold geometry or choose a maturity source. Callers
must pass the exact maturity field from the versioned dataset contract.
"""
from __future__ import annotations


def read_maturity_timestamp(row: dict, source_field: str) -> int:
    """Read one explicitly declared maturity field; never fall back to aliases."""
    if not isinstance(source_field, str) or not source_field.strip():
        raise ValueError("MATURITY_SOURCE_FIELD_REQUIRED")
    if not isinstance(row, dict) or source_field not in row:
        raise ValueError("MATURITY_TIMESTAMP_MISSING")
    value = row[source_field]
    if isinstance(value, bool) or value is None or str(value).strip() == "":
        raise ValueError("MATURITY_TIMESTAMP_INVALID")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("MATURITY_TIMESTAMP_INVALID") from exc
    if str(value).strip() not in (str(parsed), f"{parsed}.0"):
        raise ValueError("MATURITY_TIMESTAMP_INVALID")
    return parsed


def is_training_eligible(signal_time_ms, maturity_time_ms, test_start_ms) -> bool:
    """True only when both the signal and label maturity are strictly pre-test."""
    values = (signal_time_ms, maturity_time_ms, test_start_ms)
    if any(isinstance(value, bool) or value is None for value in values):
        return False
    try:
        signal, maturity, boundary = (int(value) for value in values)
    except (TypeError, ValueError, OverflowError):
        return False
    return signal < boundary and maturity < boundary


def is_test_member(signal_time_ms, test_start_ms, test_end_exclusive_ms) -> bool:
    """Test windows are half-open: start inclusive, end exclusive."""
    values = (signal_time_ms, test_start_ms, test_end_exclusive_ms)
    if any(isinstance(value, bool) or value is None for value in values):
        return False
    try:
        signal, start, end = (int(value) for value in values)
    except (TypeError, ValueError, OverflowError):
        return False
    return start <= signal < end


def is_purged_for_test(signal_time_ms, maturity_time_ms, test_start_ms) -> bool:
    """A pre-test signal is purged when its label is not mature strictly pre-test."""
    values = (signal_time_ms, maturity_time_ms, test_start_ms)
    if any(isinstance(value, bool) or value is None for value in values):
        return False
    try:
        signal, maturity, boundary = (int(value) for value in values)
    except (TypeError, ValueError, OverflowError):
        return False
    return signal < boundary and maturity >= boundary
