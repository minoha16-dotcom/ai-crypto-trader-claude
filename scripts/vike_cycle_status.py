"""Pure status classification for the Vike scheduled-cycle monitor.

The API persists cycle checkpoints. A GitHub runner may finish before the
server-side cycle does; only COMPLETED is a successful terminal outcome.
"""
from __future__ import annotations

import sys


def classify_cycle_status(status: str) -> str:
    """Return the scheduler action for a normalized Vike cycle status."""
    normalized = (status or "").strip().upper()
    if normalized == "COMPLETED":
        return "success"
    if normalized == "RETRYABLE":
        # A later scheduled invocation must re-enter the API resume path.
        return "resume"
    if normalized in {"FAILED", "CANCELLED", "ERROR", "REJECTED"}:
        return "failure"
    if normalized in {"QUEUED", "RUNNING"}:
        return "pending"
    return "unknown"


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: vike_cycle_status.py STATUS")
    print(classify_cycle_status(sys.argv[1]))
