"""Shared temporal membership rules for VIKE Logistic Regression WFO profiles.

This module does not define fold geometry or choose a maturity source. Callers
must pass the exact maturity field from the versioned dataset contract.
"""
from __future__ import annotations

import math


def _parse_timestamp(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except (TypeError, ValueError, OverflowError):
        try:
            numeric = float(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(numeric) or not numeric.is_integer():
            return None
        return int(numeric)


def read_maturity_timestamp(row: dict, source_field: str) -> int:
    """Read one explicitly declared maturity field; never fall back to aliases."""
    if not isinstance(source_field, str) or not source_field.strip():
        raise ValueError("MATURITY_SOURCE_FIELD_REQUIRED")
    if not isinstance(row, dict) or source_field not in row:
        raise ValueError("MATURITY_TIMESTAMP_MISSING")
    parsed = _parse_timestamp(row[source_field])
    if parsed is None:
        raise ValueError("MATURITY_TIMESTAMP_INVALID")
    return parsed


def is_training_eligible(signal_time_ms, maturity_time_ms, test_start_ms) -> bool:
    """True only when both the signal and label maturity are strictly pre-test."""
    values = (signal_time_ms, maturity_time_ms, test_start_ms)
    if any(isinstance(value, bool) or value is None for value in values):
        return False
    parsed = tuple(_parse_timestamp(value) for value in values)
    if any(value is None for value in parsed):
        return False
    signal, maturity, boundary = parsed
    return signal < boundary and maturity < boundary


def is_test_member(signal_time_ms, test_start_ms, test_end_exclusive_ms) -> bool:
    """Test windows are half-open: start inclusive, end exclusive."""
    values = (signal_time_ms, test_start_ms, test_end_exclusive_ms)
    if any(isinstance(value, bool) or value is None for value in values):
        return False
    parsed = tuple(_parse_timestamp(value) for value in values)
    if any(value is None for value in parsed):
        return False
    signal, start, end = parsed
    return start <= signal < end


def is_purged_for_test(signal_time_ms, maturity_time_ms, test_start_ms) -> bool:
    """A pre-test signal is purged when its label is not mature strictly pre-test."""
    values = (signal_time_ms, maturity_time_ms, test_start_ms)
    if any(isinstance(value, bool) or value is None for value in values):
        return False
    parsed = tuple(_parse_timestamp(value) for value in values)
    if any(value is None for value in parsed):
        return False
    signal, maturity, boundary = parsed
    return signal < boundary and maturity >= boundary
