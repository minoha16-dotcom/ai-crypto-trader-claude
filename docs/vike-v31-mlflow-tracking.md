# Vike V3.1 — Local MLflow experiment tracking

## Purpose

This integration adds MLflow tracking for completed Direction-Aligned Logistic
Regression research runs. It records the rejected OOS baseline and subsequent
research diagnostics without fitting a model, changing thresholds, exporting a
model, registering a model, or connecting to paper/live trading.

The tracking adapter is intentionally separate from production dependencies.
requirements-mlflow.txt is not referenced by requirements.txt or the Render
build.

## Local setup (Windows PowerShell)

Use the existing Vike research virtual environment:

~~~powershell
$venvPython = "C:\Vike_Data\venvs\vike-v31-funding-aware\Scripts\python.exe"
$mlflowRoot = "C:\Vike_Data\mlflow\vike-v31"
New-Item -ItemType Directory -Force -Path $mlflowRoot | Out-Null
New-Item -ItemType Directory -Force -Path "$mlflowRoot\artifacts" | Out-Null
& $venvPython -m pip install -r .\requirements-mlflow.txt
~~~

Start the local MLflow server in a separate PowerShell window:

~~~powershell
$venvPython = "C:\Vike_Data\venvs\vike-v31-funding-aware\Scripts\python.exe"
& $venvPython -m mlflow server --backend-store-uri "sqlite:///C:/Vike_Data/mlflow/vike-v31/mlflow.db" --default-artifact-root "file:///C:/Vike_Data/mlflow/vike-v31/artifacts" --host 127.0.0.1 --port 5000
~~~

Open the UI at http://127.0.0.1:5000. The server binds only to loopback.

## Validate and log an existing run

First perform a no-write validation:

~~~powershell
$researchOut = "G:\Mon Drive\ai trade\Vike V3.1\derived\direction-aligned-p0\run-20261205-01"
& $venvPython .\scripts\vike_v31_mlflow_tracking.py --run-dir $researchOut --tracking-uri "http://127.0.0.1:5000" --dry-run
~~~

Then log it:

~~~powershell
& $venvPython .\scripts\vike_v31_mlflow_tracking.py --run-dir $researchOut --tracking-uri "http://127.0.0.1:5000"
~~~

The adapter accepts only the explicitly rejected Direction-Aligned funding-aware
research report. It verifies the report/manifest label SHA-256 match, funding-
aware label scope, locked_holdout_accessed=false, raw_data_mutated=false, the
expected OOS row count, and every OOS signal and exit timestamp strictly
before 2026-05-01 UTC.

## What is logged

- Summary OOS metrics and per-fold metrics from the report.
- ROC-AUC, Average Precision, Brier Score, and probability-to-Net-R Spearman
  diagnostics when oos_ranking_metrics.csv is present.
- The JSON/Markdown research report, ranking diagnostics, equal-frequency bins,
  and a sanitized provenance manifest.
- Hashes for the label source, report, run manifest, OOS predictions, and
  research script.

The source labels.csv and event-level oos_predictions.csv are not uploaded
as MLflow artifacts. The model itself is not logged or registered. Local
filesystem paths are removed from the sanitized provenance manifest.

Remote MLflow tracking is rejected by default. The
--allow-remote-tracking flag is an explicit override and should not be used
for private event data without a separate data-handling review.

## Safety and interpretation

- Tracking only: no model fitting, parameter search, threshold selection, or
  inference occurs in this script.
- trading_enabled=false and model_registered=false are recorded as tags.
- The current Logistic Regression run remains STATISTICAL_GATES_NOT_MET.
- MLflow is experiment bookkeeping, not evidence of model validity.
- The 2026-05-01 onward locked holdout remains prohibited.
- Funding source completeness remains hash-attested only, not independently
  verified; maintenance margin, leverage, isolated-wallet evolution, and
  liquidation remain outside this label scope.
- Do not install MLflow in the production Render requirements or connect this
  tracking integration to trading endpoints.
