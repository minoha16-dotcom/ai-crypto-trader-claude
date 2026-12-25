import hashlib

import pytest

from scripts.vike_nested_lr_compat_replay import EXPECTED, verify_file


def test_reference_hash_registry_contains_original_evidence():
    assert EXPECTED["vike_nested_logistic_walkforward.py"][0] == "d50a3cf32f04e2c30207c25465f4574d06eda829bf5275e84cfc424db3d2c717"
    assert EXPECTED["vike_nested_logistic_walkforward_folds.csv"][0] == "b7b9090515e0e86edd7a2e24decfb6b0aed32d6b694c2c10371a4a273498ef52"
    assert EXPECTED["vike_nested_logistic_walkforward_oos_predictions.csv"][0] == "5386eb806c509cc2aee72f181158a092b079caca59735007f1284454288068e3"


def test_reference_file_verification_rejects_substitute(tmp_path):
    path = tmp_path / "vike_nested_logistic_walkforward.py"
    path.write_text("not the historical script", encoding="utf-8")
    with pytest.raises(ValueError, match="REFERENCE_IDENTITY_MISMATCH"):
        verify_file(path, "vike_nested_logistic_walkforward.py")
