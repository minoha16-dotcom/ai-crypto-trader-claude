import pytest

from scripts.vike_wfo_contract import (
    is_purged_for_test,
    is_test_member,
    is_training_eligible,
    read_maturity_timestamp,
)


def test_training_requires_signal_and_maturity_strictly_before_test():
    assert is_training_eligible(99, 98, 100)
    assert not is_training_eligible(100, 98, 100)
    assert not is_training_eligible(99, 100, 100)
    assert not is_training_eligible(99, 101, 100)


def test_test_window_is_start_inclusive_and_end_exclusive():
    assert is_test_member(100, 100, 200)
    assert is_test_member(199, 100, 200)
    assert not is_test_member(99, 100, 200)
    assert not is_test_member(200, 100, 200)


def test_maturity_equal_to_test_start_is_purged():
    assert is_purged_for_test(99, 100, 100)
    assert not is_training_eligible(99, 100, 100)


@pytest.mark.parametrize("value", [None, "", True, "not-a-timestamp"])
def test_missing_or_invalid_maturity_fails_closed(value):
    assert not is_training_eligible(99, value, 100)


def test_maturity_source_field_is_explicit_and_has_no_fallback():
    assert read_maturity_timestamp({"matured_at_ms": "123"}, "matured_at_ms") == 123
    with pytest.raises(ValueError, match="MATURITY_TIMESTAMP_MISSING"):
        read_maturity_timestamp({"exit_time_ms": "123"}, "matured_at_ms")


def test_invalid_maturity_field_fails_closed():
    with pytest.raises(ValueError, match="MATURITY_TIMESTAMP_INVALID"):
        read_maturity_timestamp({"matured_at_ms": ""}, "matured_at_ms")


def test_fractional_millisecond_timestamps_fail_closed():
    assert not is_training_eligible(99.5, 98, 100)
    assert not is_training_eligible(99, 98.5, 100)
    with pytest.raises(ValueError, match="MATURITY_TIMESTAMP_INVALID"):
        read_maturity_timestamp({"matured_at_ms": "123.5"}, "matured_at_ms")
