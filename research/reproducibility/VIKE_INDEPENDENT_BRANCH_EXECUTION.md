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
- signal, feature-availability, entry, exit, and maturity timestamps strictly
  before 2026-05-01T00:00:00Z, including rows marked `training_eligible=0`;
- a row-level `funding_event_keys` list per label reconciled against the
  actual funding stream by immutable event key, symbol, and funding timestamp;
- an attestation bound to both the exact labels SHA-256 and funding-stream
  SHA-256, with record counts reconciled to the source stream;
- exact accounting identity `net_r = gross_r - fees_r - slippage_r - funding_r`.

Legacy labels that do not contain immutable event keys are not backfilled or
reinterpreted. They remain ineligible for this row-level funding qualification
path until a new, separately identified dataset is collected.

Fee and slippage assumptions remain modeled assumptions unless independently
verified execution evidence is supplied.

## Maturity contract

The grouped WFO loader rejects malformed signal/feature timestamps and any
row with signal/feature/maturity timestamps at or beyond the sealed cutoff.
Rows with missing or malformed maturity before the cutoff are excluded and
counted. Training-ineligible rows are counted before maturity exclusion.
Qualification requires a unique `event_key` and all four accounting components;
legacy rows without these fields cannot pass this qualification path.
Training observations are purged by the 48-bar horizon, and OOS outcomes are
excluded if they mature across the next chronological OOS boundary. Holdout
rows are rejected even when `training_eligible=0`.

## Bybit evaluator

The Bybit evaluator validates a frozen Binance-scoped Logistic Regression
artifact, then applies its exact immutable parameters to Bybit rows. It rejects
mixed exchange identity, Bybit training eligibility, invalid HTF causality,
maturity outside the 48-bar horizon, accounting inconsistencies, and missing
funding/cost provenance. It contains no model fitting or database code.


## Follow-up implementation status (2026-12-25)

The current branch now adds strict event identity and full accounting requirements
to the LR qualification loader, safe signal/feature timestamp parsing, explicit
48-bar training purge, and OOS maturity embargo across adjacent evaluation
windows. The Bybit evaluator now rejects status-only artifact quality summaries,
reports descriptive chronological forward windows (not WFO folds), and adds
top-tercile uplift, ROC-AUC/Brier, temporal block-bootstrap confidence bounds,
and doubled execution-cost results.

The funding audit now requires a row-level source funding stream and per-label
funding event keys. This is intentionally fail-closed: the historical labels
format currently inventoried does not expose immutable per-row funding event
keys, so old rows are not rewritten to manufacture them. The cashflow conversion
from funding-rate observations to each trade's funding R is still explicitly
not independently recomputed by this audit.

The exact replay input has been located in the user's recorded Drive inventory:
`derived/funding-aware-labels/20261125T093503Z/labels.csv`, 25,357,156 bytes,
SHA-256 `34332d75c896c9f94fdddf459987473765e1bdf8305c2cb2d999386f3c2a9f02`.
The file bytes themselves are not present in the connected Library or current
conversation uploads, so the fresh compatibility replay remains BLOCKED.
