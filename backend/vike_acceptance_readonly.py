"""Read-only Vike acceptance audit.

This module deliberately does not call ensure_research_schema(), create tables,
alter columns, insert rows, or mutate model artifacts. It is safe to execute
against the production database after migrations have been applied.
"""
from __future__ import annotations

import json
import math
import time

from .database import connect, _is_postgres
from .vike_research import (
    BAR_MS, HORIZON_BARS, LIVE_RESEARCH_START_MS, SIMULATION_CONTRACT_VERSION,
)


REQUIRED_COLUMNS = {
    "vike_paper_positions": {"event_key", "status", "bars_observed", "data_status"},
    "vike_paper_simulations": {
        "event_key", "exit_reason", "exit_bar", "gross_r", "fees_r",
        "slippage_r", "funding_r", "net_r", "entry_reference_price",
        "exit_reference_price", "assumptions_json", "status", "exit_time_ms",
    },
    "vike_matured_labels": {
        "event_key", "exit_reason", "gross_r", "fees_r", "slippage_r",
        "funding_r", "net_r", "training_eligible", "exit_bar", "label_contract_version",
    },
    "vike_shadow_observations": {
        "event_key", "outcome_status", "payload",
    },
}


def _columns(db, table):
    if _is_postgres():
        rows = db.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name=?", (table,),
        ).fetchall()
        return {row["column_name"] for row in rows}
    return {row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}


def acceptance_report_read_only(*, since_ms: int | None = None):
    """Return a V3 and pipeline-integrity report using SELECT statements only.

    When since_ms is supplied, the report is scoped to opportunities created
    during that cycle and their linked Shadow, simulation, and label rows.
    """
    now = int(time.time() * 1000)
    with connect() as db:
        schema_missing = {
            table: sorted(required - _columns(db, table))
            for table, required in REQUIRED_COLUMNS.items()
        }
        schema_ok = all(not missing for missing in schema_missing.values())
        if not schema_ok:
            return {
                "verdict": "REJECTED", "mode": "READ_ONLY_AUDIT",
                "simulation_contract_version": SIMULATION_CONTRACT_VERSION,
                "schema_ok": False, "missing_columns": schema_missing,
                "blockers": ["required_v3_schema_columns_missing"],
                "note": "No schema initialization or writes were attempted.",
            }

        events = [dict(r) for r in db.execute(
            "SELECT event_key,symbol,side,timeframe,signal_time_ms,source_exchange,market_scope,created_at_ms "
            "FROM vike_opportunity_events"
        ).fetchall()]
        shadows = [dict(r) for r in db.execute(
            "SELECT * FROM vike_shadow_observations"
        ).fetchall()]
        simulations = [dict(r) for r in db.execute(
            "SELECT * FROM vike_paper_simulations"
        ).fetchall()]
        labels = [dict(r) for r in db.execute(
            "SELECT * FROM vike_matured_labels"
        ).fetchall()]
        positions = [dict(r) for r in db.execute(
            "SELECT event_key,status,bars_observed,data_status FROM vike_paper_positions"
        ).fetchall()]

    if since_ms is not None:
        scoped_event_keys = {
            r["event_key"] for r in events
            if int(r.get("created_at_ms") or 0) >= int(since_ms)
        }
        events = [r for r in events if r["event_key"] in scoped_event_keys]
        shadows = [r for r in shadows if r["event_key"] in scoped_event_keys]
        simulations = [r for r in simulations if r["event_key"] in scoped_event_keys]
        labels = [r for r in labels if r["event_key"] in scoped_event_keys]
        positions = [r for r in positions if r["event_key"] in scoped_event_keys]

    event_by_key = {r["event_key"]: r for r in events}
    shadow_by_key = {r["event_key"]: r for r in shadows}
    sim_by_key = {r["event_key"]: r for r in simulations}
    label_by_key = {r["event_key"]: r for r in labels}
    position_by_key = {r["event_key"]: r for r in positions}
    event_keys = set(event_by_key)
    shadow_keys = set(shadow_by_key)
    sim_keys = set(sim_by_key)
    label_keys = set(label_by_key)
    # An opportunity without a simulation is not a failure when its persisted
    # Paper position is still inside the 48-bar horizon and has no data-gap flag.
    pending_event_keys = event_keys - sim_keys
    def _valid_pending_position(position):
        if position.get("status") != "OPEN":
            return False
        if position.get("data_status") not in ("WAITING_FOR_CLOSED_BAR", "OK"):
            return False
        try:
            bars_observed = int(position.get("bars_observed"))
        except (TypeError, ValueError, OverflowError):
            return False
        return 0 <= bars_observed < HORIZON_BARS

    valid_pending_keys = {
        key for key in pending_event_keys
        if key in position_by_key and _valid_pending_position(position_by_key[key])
    }
    unaccounted_pending_keys = pending_event_keys - valid_pending_keys

    shadow_identity_mismatches = sum(
        1 for key in event_keys & shadow_keys
        if any(shadow_by_key[key].get(k) != event_by_key[key].get(k)
               for k in ("symbol", "side", "timeframe", "signal_time_ms"))
    )
    simulation_identity_mismatches = sum(
        1 for key in event_keys & sim_keys
        if any(sim_by_key[key].get(k) != event_by_key[key].get(k)
               for k in ("source_exchange", "market_scope", "symbol", "side"))
        or int(sim_by_key[key].get("entry_time_ms") or -1) != int(event_by_key[key]["signal_time_ms"])
    )
    label_identity_mismatches = sum(
        1 for key in sim_keys & label_keys
        if any(label_by_key[key].get(k) != sim_by_key[key].get(k)
               for k in ("source_exchange", "market_scope", "symbol", "side"))
    )

    v3_rows = []
    invalid_v3 = []
    for row in simulations:
        try:
            assumptions = json.loads(row.get("assumptions_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            assumptions = {}
        if assumptions.get("simulation_contract_version") != SIMULATION_CONTRACT_VERSION:
            continue
        v3_rows.append(row)
        try:
            entry_ref = float(row["entry_reference_price"])
            exit_ref = float(row["exit_reference_price"])
            entry_fill = float(row["entry_price"])
            exit_fill = float(row["exit_price"])
            risk = abs(entry_ref - float(row["stop_price"]))
            gross = ((exit_ref - entry_ref) * (1.0 if row["side"] == "LONG" else -1.0)) / risk
            slip = (abs(entry_fill - entry_ref) + abs(exit_fill - exit_ref)) / risk
            expected_net = float(row["gross_r"]) - float(row["fees_r"]) - float(row["slippage_r"]) - float(row["funding_r"])
            ok = (
                risk > 0
                and row["exit_bar"] == row["bars_held"]
                and 1 <= int(row["exit_bar"]) <= HORIZON_BARS
                and (row["exit_reason"] != "TIME" or int(row["exit_bar"]) == HORIZON_BARS)
                and (row["exit_reason"] not in ("STOP", "TARGET") or int(row["exit_bar"]) < HORIZON_BARS)
                and math.isclose(float(row["gross_r"]), gross, rel_tol=1e-9, abs_tol=1e-9)
                and math.isclose(float(row["slippage_r"]), slip, rel_tol=1e-9, abs_tol=1e-9)
                and math.isclose(float(row["net_r"]), expected_net, rel_tol=1e-9, abs_tol=1e-9)
                and assumptions.get("horizon_bars") == HORIZON_BARS
                and assumptions.get("horizon_minutes") == HORIZON_BARS * 15
                and assumptions.get("accounting_contract") == "GROSS_MINUS_FEES_MINUS_SLIPPAGE_MINUS_SIGNED_FUNDING_COST"
            )
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            ok = False
        if not ok:
            invalid_v3.append(row["event_key"])

    closed_keys = {
        r["event_key"] for r in simulations
        if r.get("status") == "CLOSED" and r.get("exit_time_ms") is not None
        and int(r["exit_time_ms"]) <= now
    }
    label_formula_mismatches = []
    label_exit_bar_mismatches = []
    label_contract_version_mismatches = []
    label_result_mismatches = []
    legacy_label_rows = 0
    v3_label_keys = set()
    for row in labels:
        sim = sim_by_key.get(row["event_key"])
        if sim is None:
            continue
        assumptions = {}
        try:
            assumptions = json.loads(sim.get("assumptions_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            pass
        # V3 labels must match the full four-cost accounting identity. Legacy
        # labels are checked for exact Paper parity, not retroactively relabeled.
        if assumptions.get("simulation_contract_version") == SIMULATION_CONTRACT_VERSION:
            v3_label_keys.add(row["event_key"])
            if not math.isclose(
                float(row["net_r"]),
                float(row["gross_r"]) - float(row["fees_r"]) - float(row["slippage_r"]) - float(row["funding_r"]),
                rel_tol=1e-9, abs_tol=1e-9,
            ):
                label_formula_mismatches.append(row["event_key"])
            if int(row.get("label", -1)) != int(float(row["net_r"]) > 0):
                label_result_mismatches.append(row["event_key"])
            raw_label_contract_version = row.get("label_contract_version")
            label_contract_version = None
            if raw_label_contract_version is not None:
                try:
                    label_contract_version = int(raw_label_contract_version)
                except (TypeError, ValueError):
                    label_contract_version = -1
                if label_contract_version != 1:
                    label_contract_version_mismatches.append(row["event_key"])
            if label_contract_version == 1:
                try:
                    label_exit_bar = int(row["exit_bar"])
                    simulation_exit_bar = int(sim["exit_bar"])
                    bars_held = int(sim["bars_held"])
                    reason = str(row["exit_reason"])
                    valid_exit_bar = (
                        label_exit_bar == simulation_exit_bar == bars_held
                        and 1 <= label_exit_bar <= HORIZON_BARS
                        and (reason == "TIME" and label_exit_bar == HORIZON_BARS
                             or reason in ("STOP", "TARGET") and label_exit_bar < HORIZON_BARS)
                    )
                except (KeyError, TypeError, ValueError):
                    valid_exit_bar = False
                if not valid_exit_bar:
                    label_exit_bar_mismatches.append(row["event_key"])
        else:
            legacy_label_rows += 1

    parity_mismatches = []
    for key in sim_keys & label_keys:
        s, l = sim_by_key[key], label_by_key[key]
        numeric_fields = ["gross_r", "fees_r", "funding_r", "net_r"]
        try:
            is_v3 = json.loads(s.get("assumptions_json") or "{}").get("simulation_contract_version") == 3
        except (TypeError, json.JSONDecodeError):
            is_v3 = False
        if is_v3:
            numeric_fields.append("slippage_r")
        numeric_mismatch = False
        for field in numeric_fields:
            left, right = s.get(field), l.get(field)
            if left is None or right is None:
                numeric_mismatch = left != right
            else:
                try:
                    numeric_mismatch = not math.isclose(
                        float(left), float(right), rel_tol=1e-9, abs_tol=1e-9,
                    )
                except (TypeError, ValueError):
                    numeric_mismatch = True
            if numeric_mismatch:
                break
        if numeric_mismatch or s.get("exit_reason") != l.get("exit_reason"):
            parity_mismatches.append(key)

    shadow_lifecycle_mismatches = []
    managed_shadow_keys = set()
    for shadow in shadows:
        raw_payload = shadow.get("payload")
        if isinstance(raw_payload, dict):
            payload = raw_payload
        else:
            try:
                payload = json.loads(raw_payload or "{}")
            except (TypeError, json.JSONDecodeError):
                payload = {}
        if payload.get("outcome_lifecycle_version") != 1:
            continue
        key = shadow["event_key"]
        managed_shadow_keys.add(key)
        expected_status = "MATURED" if key in label_keys else "PENDING"
        if shadow.get("outcome_status") != expected_status:
            shadow_lifecycle_mismatches.append(key)
    shadow_lifecycle_mismatches.extend(sorted(label_keys - shadow_keys))

    duplicates = {
        "opportunities": len(events) - len(event_keys),
        "shadows": len(shadows) - len(shadow_keys),
        "simulations": len(simulations) - len(sim_keys),
        "labels": len(labels) - len(label_keys),
    }
    labels_training_eligible = sum(1 for row in labels if int(row.get("training_eligible", 0)) != 0)
    v3_closed_keys = {
        r["event_key"] for r in v3_rows
        if r.get("status") == "CLOSED" and r.get("exit_time_ms") is not None
        and int(r["exit_time_ms"]) <= now
    }
    v3_labels_not_closed = v3_label_keys - v3_closed_keys
    blockers = []
    checks = {
        "schema_v3_columns_present": schema_ok,
        "every_opportunity_has_shadow": event_keys <= shadow_keys,
        "no_orphan_shadows": shadow_keys <= event_keys,
        "shadow_identity_matches_opportunity": shadow_identity_mismatches == 0,
        "every_simulation_has_opportunity": sim_keys <= event_keys,
        "simulation_identity_matches_opportunity": simulation_identity_mismatches == 0,
        "label_identity_matches_simulation": label_keys <= sim_keys and label_identity_mismatches == 0,
        "all_closed_simulations_have_labels": closed_keys <= label_keys,
        "v3_simulations_present": (
            bool(v3_rows) or (bool(pending_event_keys) and not unaccounted_pending_keys)
        ),
        "v3_pending_positions_valid": not unaccounted_pending_keys,
        "v3_simulation_accounting_valid": not invalid_v3,
        # No label is due until a V3 simulation has closed. Once closed, every
        # such simulation must have its matching, correctly-accounted label.
        "v3_matured_label_accounting_valid": (
            v3_closed_keys <= v3_label_keys and not label_formula_mismatches
        ),
        "shadow_outcome_lifecycle_consistent": not shadow_lifecycle_mismatches,
        "v3_label_exit_bar_consistent": not label_exit_bar_mismatches,
        "v3_label_contract_version_supported": not label_contract_version_mismatches,
        "v3_label_result_consistent": not label_result_mismatches,
        "v3_labels_linked_to_closed_simulations": not v3_labels_not_closed,
        "all_matured_labels_training_ineligible": labels_training_eligible == 0,
        "paper_label_parity": not parity_mismatches,
        "no_duplicate_event_keys": not any(duplicates.values()),
        "holdout_forward_guard": (
            all(int(r["signal_time_ms"]) >= LIVE_RESEARCH_START_MS for r in events)
            and all(int(r["signal_time_ms"]) >= LIVE_RESEARCH_START_MS for r in shadows)
            and all(int(r["entry_time_ms"]) >= LIVE_RESEARCH_START_MS for r in simulations)
            and all(int(r["signal_time_ms"]) >= LIVE_RESEARCH_START_MS for r in labels)
        ),
    }
    blockers.extend(name for name, passed in checks.items() if not passed)
    return {
        "verdict": "ACCEPTED" if not blockers else "REJECTED",
        "mode": "READ_ONLY_AUDIT", "generated_at_ms": now,
        "scope": {"since_ms": since_ms, "event_key_count": len(event_keys)},
        "simulation_contract_version": SIMULATION_CONTRACT_VERSION,
        "horizon_bars": HORIZON_BARS, "horizon_minutes": HORIZON_BARS * 15,
        "live_orders_enabled": False, "schema_ok": schema_ok,
        "checks": checks, "blockers": blockers,
        "counts": {
            "opportunities": len(events), "shadow_observations": len(shadows),
            "paper_simulations": len(simulations), "matured_labels": len(labels),
            "v3_simulations": len(v3_rows), "invalid_v3_simulations": len(invalid_v3),
            "opportunities_pending_maturity": len(valid_pending_keys),
            "unaccounted_pending_opportunities": len(unaccounted_pending_keys),
            "open_paper_positions": sum(1 for r in positions if r.get("status") == "OPEN"),
            "legacy_matured_labels": legacy_label_rows,
            "v3_matured_labels": len(v3_label_keys),
            "closed_v3_simulations_missing_v3_label": len(v3_closed_keys - v3_label_keys),
            "closed_simulations_missing_label": len(closed_keys - label_keys),
            "v3_label_formula_mismatches": len(label_formula_mismatches),
            "v3_label_exit_bar_mismatches": len(label_exit_bar_mismatches),
            "v3_label_contract_version_mismatches": len(label_contract_version_mismatches),
            "v3_label_result_mismatches": len(label_result_mismatches),
            "v3_labels_not_linked_to_closed_simulations": len(v3_labels_not_closed),
            "shadow_outcome_lifecycle_mismatches": len(set(shadow_lifecycle_mismatches)),
            "managed_shadow_lifecycle_rows": len(managed_shadow_keys),
            "training_eligible_labels": labels_training_eligible,
            "paper_label_parity_mismatches": len(set(parity_mismatches)),
        },
        "note": "Pipeline-integrity acceptance only; it does not establish profitability or approve a model. This function performs SELECT-only reads and never initializes schema.",
    }
