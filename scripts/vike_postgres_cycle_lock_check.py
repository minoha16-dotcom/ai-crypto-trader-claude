#!/usr/bin/env python3
"""Safely verify Vike's PostgreSQL session advisory lock with two sessions.

This script performs lock-only checks against POSTGRES_TEST_URL. It does not
call the Vike HTTP API, create research cycles, or modify application tables.
Use a disposable PostgreSQL test database, never a production DATABASE_URL.
"""
from __future__ import annotations

import os
import sys
from contextlib import closing
from urllib.parse import urlparse


LOCK_KEY = 721904222


def main() -> int:
    url = os.getenv("POSTGRES_TEST_URL")
    if not url:
        print("FAIL: set POSTGRES_TEST_URL to a disposable PostgreSQL test database.")
        return 2

    parsed = urlparse(url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        print("FAIL: POSTGRES_TEST_URL must be a PostgreSQL URL.")
        return 2

    try:
        import psycopg
    except ImportError:
        print("FAIL: install project requirements (psycopg[binary]).")
        return 2

    conn_a = conn_b = None
    a_locked = b_locked = False
    try:
        connect_kwargs = {
            "autocommit": True,
            "connect_timeout": 10,
            "sslmode": os.getenv("DATABASE_SSLMODE", "require"),
        }
        conn_a = psycopg.connect(url, **connect_kwargs)
        conn_b = psycopg.connect(url, **connect_kwargs)

        identity_a = conn_a.execute(
            "SELECT pg_backend_pid(), current_database()"
        ).fetchone()
        identity_b = conn_b.execute(
            "SELECT pg_backend_pid(), current_database()"
        ).fetchone()
        pid_a, db_a = identity_a
        pid_b, db_b = identity_b

        if pid_a == pid_b or db_a != db_b:
            raise RuntimeError(
                "Expected two independent backend sessions on the same database."
            )
        print(
            f"[PASS] independent_sessions: pid_a={pid_a}, pid_b={pid_b}, "
            f"same_database={db_a == db_b}"
        )

        a_locked = conn_a.execute(
            "SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,)
        ).fetchone()[0]
        if not a_locked:
            raise RuntimeError("Session A could not acquire the Vike lock.")
        print(f"[PASS] session_a_acquires_lock: key={LOCK_KEY}")

        b_locked = conn_b.execute(
            "SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,)
        ).fetchone()[0]
        if b_locked:
            raise RuntimeError("Session B unexpectedly acquired a held Vike lock.")
        print("[PASS] session_b_rejected_while_a_holds_lock")

        a_released = conn_a.execute(
            "SELECT pg_advisory_unlock(%s)", (LOCK_KEY,)
        ).fetchone()[0]
        a_locked = False
        if not a_released:
            raise RuntimeError("Session A did not release its Vike lock.")
        print("[PASS] session_a_releases_lock")

        b_locked = conn_b.execute(
            "SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,)
        ).fetchone()[0]
        if not b_locked:
            raise RuntimeError("Session B could not acquire the released Vike lock.")
        print("[PASS] session_b_acquires_released_lock")

        b_released = conn_b.execute(
            "SELECT pg_advisory_unlock(%s)", (LOCK_KEY,)
        ).fetchone()[0]
        b_locked = False
        if not b_released:
            raise RuntimeError("Session B did not release its Vike lock.")
        print("[PASS] session_b_releases_lock")

        print("RESULT: PASS — PostgreSQL session-lock contention verified.")
        return 0

    except Exception as exc:
        print(f"RESULT: FAIL — {type(exc).__name__}: {exc}")
        return 1
    finally:
        # Explicit unlock first; closing each owning session is the final
        # safety net because PostgreSQL releases session locks on disconnect.
        if conn_a is not None:
            try:
                if a_locked:
                    conn_a.execute(
                        "SELECT pg_advisory_unlock(%s)", (LOCK_KEY,)
                    )
            except Exception:
                pass
            try:
                conn_a.close()
            except Exception:
                pass
        if conn_b is not None:
            try:
                if b_locked:
                    conn_b.execute(
                        "SELECT pg_advisory_unlock(%s)", (LOCK_KEY,)
                    )
            except Exception:
                pass
            try:
                conn_b.close()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
