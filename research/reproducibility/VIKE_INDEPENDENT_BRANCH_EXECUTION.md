# VIKE independent evidence branch — scope and validation

This branch is based on production commit `31346a2e053c2e5b5e21a39c728646efbb9d6956`.
It is a review-only research change set. It does not authorize merge, deployment,
database writes, Shadow activation, live trading, or model registration.

## Historical Nested LR compatibility reference

The immutable reference artifacts were recovered from the previously uploaded
`vike-lr-recovery-20261222-101254.zip`. The archive SHA-256 is
`2d3e286c4bce8890046cb8ccb287f541800c34bca3389616aeb0bdcd89f5e74c`.
The original script, folds, OOS predictions, and report match the byte sizes and
SHA-256 values recorded in `VIKE_NESTED_LOGISTIC_REFERENCE_20261125.md`.

The exact historical input labels file (25,357,156 bytes; SHA-256
`34332d75c896c9f94fdddf459987473765e1bdf8305c2cb2d999386f3c2a9f02`) was
not present in the recovered ZIP. The available `labels.csv` files have
different hashes and are not substitutes. Consequently, the compatibility
runner is implemented but a fresh replay remains BLOCKED until that exact input
is available locally. No replay is claimed by this branch.

## Funding and cost audit

The read-only audit requires:
- `source_exchange=binance_usdm` and `market_scope=BINANCE_USDM_PERPETUAL`;
- signal, feature-availability, and maturity timestamps strictly before
  2026-05-01T00:00:00Z, including rows marked `training_eligible=0`;
- exact funding-attestation binding to the dataset SHA-256, with all expected
  observations verified and zero missing records;
- exact accounting identity `net_r = gross_r - fees_r - slippage_r - funding_r`.

Fee and slippage assumptions remain modeled assumptions unless independently
verified execution evidence is supplied.

## Maturity contract

The grouped WFO loader rejects any row with signal/feature/maturity timestamps
at or beyond the sealed cutoff. Rows with missing or malformed maturity before
the cutoff are excluded and counted, not silently hidden and not used for
training. Holdout rows are rejected even when `training_eligible=0`.

## Bybit evaluator

The Bybit evaluator validates a frozen Binance-scoped Logistic Regression
artifact, then applies its exact immutable parameters to Bybit rows. It rejects
mixed exchange identity, Bybit training eligibility, invalid HTF causality,
maturity outside the 48-bar horizon, accounting inconsistencies, and missing
funding/cost provenance. It contains no model fitting or database code.
