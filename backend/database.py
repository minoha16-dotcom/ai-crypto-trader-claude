from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import sqlite3
from urllib.parse import urlsplit, parse_qs

from .config import settings


class _PostgresConnection:
    """Small compatibility adapter for the existing qmark-style SQL calls."""

    def __init__(self, connection):
        self._connection = connection

    def execute(self, sql, params=()):
        statement = sql.strip()
        if statement.upper() == "BEGIN IMMEDIATE":
            # Serialize paper-trade risk checks across concurrent web requests.
            return self._connection.execute("SELECT pg_advisory_xact_lock(721904221)")
        statement = statement.replace("?", "%s")
        statement = statement.replace("date('now')", "CURRENT_DATE")
        statement = statement.replace("date(closed_at)", "CAST(closed_at AS DATE)")
        return self._connection.execute(statement, params)

    def executescript(self, script):
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _is_postgres():
    return settings.database_url.startswith(("postgres://", "postgresql://"))


@contextmanager
def connect(autocommit=False):
    url = settings.database_url
    if _is_postgres():
        import psycopg
        from psycopg.rows import dict_row

        connection = psycopg.connect(
            url, row_factory=dict_row, connect_timeout=10,
            sslmode=os.getenv("DATABASE_SSLMODE", "require"),
            autocommit=autocommit,
        )
        db = _PostgresConnection(connection)
        try:
            yield db
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return

    if not url.startswith("sqlite:///"):
        raise ValueError("DATABASE_URL must use sqlite:/// or postgresql://")
    path = url.replace("sqlite:///", "", 1)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=15000")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:

        db.close()


def _resolve_lock_database_url():
    """Return a connection URL suitable for session-scoped advisory locks.

    VIKE_LOCK_DATABASE_URL may point to Supabase direct PostgreSQL or the
    Supavisor session pooler (normally port 5432). Falling back to DATABASE_URL
    is safe only when it is not the transaction pooler (port 6543).
    """
    url = os.getenv("VIKE_LOCK_DATABASE_URL") or settings.database_url
    parsed = urlsplit(url)
    if parsed.scheme not in ("postgres", "postgresql") or not parsed.hostname:
        raise RuntimeError("VIKE cycle lock requires a PostgreSQL connection URL")
    query = {key.lower(): values for key, values in parse_qs(parsed.query).items()}
    pool_mode = (query.get("pool_mode") or [""])[0].lower()
    if parsed.port == 6543 or pool_mode == "transaction":
        raise RuntimeError(
            "VIKE cycle lock cannot use Supabase transaction pooling; "
            "set VIKE_LOCK_DATABASE_URL to a direct or session-pooled PostgreSQL URL"
        )
    return url


@contextmanager
def connect_lock():
    """Open one dedicated PostgreSQL session for an advisory-lock lifetime.

    This intentionally does not use the general transaction-pool connection
    path. The caller must release its session lock before leaving the context;
    closing the dedicated session is the final server-side safety net.
    """
    url = _resolve_lock_database_url()
    import psycopg
    from psycopg.rows import dict_row

    connection = psycopg.connect(
        url,
        row_factory=dict_row,
        connect_timeout=10,
        sslmode=os.getenv("DATABASE_SSLMODE", "require"),
        autocommit=True,
        application_name="vike-cycle-advisory-lock",
    )
    db = _PostgresConnection(connection)
    try:
        yield db
    finally:
        connection.close()


def init_db():
    if _is_postgres():
        schema = """
        CREATE TABLE IF NOT EXISTS signals(
            id BIGSERIAL PRIMARY KEY, created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
            exchange TEXT NOT NULL, symbol TEXT NOT NULL, market_type TEXT NOT NULL,
            timeframe TEXT NOT NULL, signal TEXT NOT NULL, score INTEGER NOT NULL,
            price DOUBLE PRECISION NOT NULL, rsi DOUBLE PRECISION, trend TEXT, payload TEXT NOT NULL,
            archived_at TIMESTAMPTZ
        );
        CREATE TABLE IF NOT EXISTS trades(
            id BIGSERIAL PRIMARY KEY, opened_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
            closed_at TIMESTAMPTZ, exchange TEXT NOT NULL, symbol TEXT NOT NULL,
            market_type TEXT NOT NULL, side TEXT NOT NULL, quantity DOUBLE PRECISION NOT NULL,
            entry DOUBLE PRECISION NOT NULL, stop DOUBLE PRECISION NOT NULL, target DOUBLE PRECISION,
            exit_price DOUBLE PRECISION, pnl DOUBLE PRECISION DEFAULT 0,
            contract_size DOUBLE PRECISION NOT NULL DEFAULT 1, contract_type TEXT NOT NULL DEFAULT 'spot',
            leverage DOUBLE PRECISION NOT NULL DEFAULT 1,
            initial_margin DOUBLE PRECISION NOT NULL DEFAULT 0,
            maintenance_margin_rate DOUBLE PRECISION NOT NULL DEFAULT 0.005,
            liquidation_fee_rate DOUBLE PRECISION NOT NULL DEFAULT 0.005,
            liquidation_price DOUBLE PRECISION,
            funding_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
            funding_interval_hours DOUBLE PRECISION NOT NULL DEFAULT 8,
            funding_paid DOUBLE PRECISION NOT NULL DEFAULT 0,
            funding_events INTEGER NOT NULL DEFAULT 0,
            next_funding_at DOUBLE PRECISION,
            exit_reason TEXT,
            status TEXT DEFAULT 'OPEN', signal_id BIGINT, notes TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS daily_equity_snapshots(
            trading_date DATE PRIMARY KEY, starting_equity DOUBLE PRECISION NOT NULL,
            created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS ml_shadow_predictions(
            id BIGSERIAL PRIMARY KEY, created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
            model_version TEXT NOT NULL, artifact_sha256 TEXT NOT NULL,
            symbol TEXT NOT NULL, side TEXT NOT NULL, timeframe TEXT NOT NULL,
            signal_time_ms BIGINT NOT NULL, probability DOUBLE PRECISION NOT NULL,
            features_sha256 TEXT NOT NULL, payload TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS vike_shadow_observations(
            id BIGSERIAL PRIMARY KEY, created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
            event_key TEXT NOT NULL UNIQUE, symbol TEXT NOT NULL, side TEXT NOT NULL,
            timeframe TEXT NOT NULL, signal_time_ms BIGINT NOT NULL,
            technical_score DOUBLE PRECISION NOT NULL, features_sha256 TEXT NOT NULL,
            model_probability DOUBLE PRECISION, model_version TEXT, artifact_sha256 TEXT,
            observation_status TEXT NOT NULL DEFAULT 'OBSERVED',
            outcome_status TEXT NOT NULL DEFAULT 'PENDING', payload TEXT NOT NULL
        );
        """
    else:
        schema = """
        CREATE TABLE IF NOT EXISTS signals(
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            exchange TEXT NOT NULL, symbol TEXT NOT NULL, market_type TEXT NOT NULL,
            timeframe TEXT NOT NULL, signal TEXT NOT NULL, score INTEGER NOT NULL,
            price REAL NOT NULL, rsi REAL, trend TEXT, payload TEXT NOT NULL,
            archived_at TEXT
        );
        CREATE TABLE IF NOT EXISTS trades(
            id INTEGER PRIMARY KEY AUTOINCREMENT, opened_at TEXT DEFAULT CURRENT_TIMESTAMP,
            closed_at TEXT, exchange TEXT NOT NULL, symbol TEXT NOT NULL,
            market_type TEXT NOT NULL, side TEXT NOT NULL, quantity REAL NOT NULL,
            entry REAL NOT NULL, stop REAL NOT NULL, target REAL, exit_price REAL,
            pnl REAL DEFAULT 0, leverage REAL NOT NULL DEFAULT 1,
            initial_margin REAL NOT NULL DEFAULT 0,
            maintenance_margin_rate REAL NOT NULL DEFAULT 0.005,
            liquidation_fee_rate REAL NOT NULL DEFAULT 0.005,
            liquidation_price REAL, funding_rate REAL NOT NULL DEFAULT 0,
            funding_interval_hours REAL NOT NULL DEFAULT 8,
            funding_paid REAL NOT NULL DEFAULT 0,
            funding_events INTEGER NOT NULL DEFAULT 0,
            next_funding_at REAL, exit_reason TEXT,
            status TEXT DEFAULT 'OPEN', signal_id INTEGER, notes TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS daily_equity_snapshots(
            trading_date TEXT PRIMARY KEY, starting_equity REAL NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS ml_shadow_predictions(
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            model_version TEXT NOT NULL, artifact_sha256 TEXT NOT NULL,
            symbol TEXT NOT NULL, side TEXT NOT NULL, timeframe TEXT NOT NULL,
            signal_time_ms INTEGER NOT NULL, probability REAL NOT NULL,
            features_sha256 TEXT NOT NULL, payload TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS vike_shadow_observations(
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            event_key TEXT NOT NULL UNIQUE, symbol TEXT NOT NULL, side TEXT NOT NULL,
            timeframe TEXT NOT NULL, signal_time_ms INTEGER NOT NULL,
            technical_score REAL NOT NULL, features_sha256 TEXT NOT NULL,
            model_probability REAL, model_version TEXT, artifact_sha256 TEXT,
            observation_status TEXT NOT NULL DEFAULT 'OBSERVED',
            outcome_status TEXT NOT NULL DEFAULT 'PENDING', payload TEXT NOT NULL
        );
        """
    with connect() as db:
        db.executescript(schema)
        if _is_postgres():
            db.execute("ALTER TABLE signals ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ")
            db.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS contract_size DOUBLE PRECISION NOT NULL DEFAULT 1")
            db.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS contract_type TEXT NOT NULL DEFAULT 'spot'")
            db.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS leverage DOUBLE PRECISION NOT NULL DEFAULT 1")
            db.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS initial_margin DOUBLE PRECISION NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS maintenance_margin_rate DOUBLE PRECISION NOT NULL DEFAULT 0.005")
            db.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS liquidation_fee_rate DOUBLE PRECISION NOT NULL DEFAULT 0.005")
            db.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS liquidation_price DOUBLE PRECISION")
            db.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS funding_rate DOUBLE PRECISION NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS funding_interval_hours DOUBLE PRECISION NOT NULL DEFAULT 8")
            db.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS funding_paid DOUBLE PRECISION NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS funding_events INTEGER NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS next_funding_at DOUBLE PRECISION")
            db.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS exit_reason TEXT")
            db.execute("UPDATE trades SET contract_type = 'legacy_base' WHERE market_type = 'futures' AND contract_type = 'spot'")
        else:
            signal_columns = {row["name"] for row in db.execute("PRAGMA table_info(signals)").fetchall()}
            if "archived_at" not in signal_columns:
                db.execute("ALTER TABLE signals ADD COLUMN archived_at TEXT")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(trades)").fetchall()}
            if "contract_size" not in columns:
                db.execute("ALTER TABLE trades ADD COLUMN contract_size REAL NOT NULL DEFAULT 1")
            if "contract_type" not in columns:
                db.execute("ALTER TABLE trades ADD COLUMN contract_type TEXT NOT NULL DEFAULT 'spot'")
            futures_columns = {
                "leverage": "REAL NOT NULL DEFAULT 1",
                "initial_margin": "REAL NOT NULL DEFAULT 0",
                "maintenance_margin_rate": "REAL NOT NULL DEFAULT 0.005",
                "liquidation_fee_rate": "REAL NOT NULL DEFAULT 0.005",
                "liquidation_price": "REAL",
                "funding_rate": "REAL NOT NULL DEFAULT 0",
                "funding_interval_hours": "REAL NOT NULL DEFAULT 8",
                "funding_paid": "REAL NOT NULL DEFAULT 0",
                "funding_events": "INTEGER NOT NULL DEFAULT 0",
                "next_funding_at": "REAL",
                "exit_reason": "TEXT",
            }
            for column, definition in futures_columns.items():
                if column not in columns:
                    db.execute(f"ALTER TABLE trades ADD COLUMN {column} {definition}")
            db.execute("UPDATE trades SET contract_type = 'legacy_base' WHERE market_type = 'futures' AND contract_type = 'spot'")
        # Attach each Vike model prediction to the same stable event key used
        # by opportunity, Shadow observation, paper simulation and matured label rows.
        if _is_postgres():
            db.execute("ALTER TABLE ml_shadow_predictions ADD COLUMN IF NOT EXISTS event_key TEXT")
        else:
            shadow_columns = {row["name"] for row in db.execute("PRAGMA table_info(ml_shadow_predictions)").fetchall()}
            if "event_key" not in shadow_columns:
                db.execute("ALTER TABLE ml_shadow_predictions ADD COLUMN event_key TEXT")
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_ml_shadow_event_model "
            "ON ml_shadow_predictions(event_key, model_version) WHERE event_key IS NOT NULL"
        )
        # Support the monitor, account, journal and latest-signal read paths.
        db.execute("CREATE INDEX IF NOT EXISTS idx_trades_status_id ON trades(status, id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_trades_status_closed_at ON trades(status, closed_at)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_trades_exchange_symbol_market ON trades(exchange, symbol, market_type, status)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_signals_market_symbol_timeframe_id ON signals(exchange, market_type, symbol, timeframe, id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_signals_archived_id ON signals(archived_at, id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_ml_shadow_created_id ON ml_shadow_predictions(created_at, id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_ml_shadow_symbol_side_time ON ml_shadow_predictions(symbol, side, signal_time_ms)")
        # Preserve any historical duplicates, but enforce uniqueness for every
        # prediction row created after this migration. The partial unique index
        # avoids destructive cleanup while closing concurrent insert races.
        max_prediction_id = db.execute(
            "SELECT COALESCE(MAX(id), 0) AS max_id FROM ml_shadow_predictions"
        ).fetchone()["max_id"]
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_ml_shadow_prediction_event "
            f"ON ml_shadow_predictions(model_version, symbol, side, timeframe, signal_time_ms) "
            f"WHERE id > {int(max_prediction_id)}"
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_vike_shadow_time ON vike_shadow_observations(signal_time_ms, id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_vike_shadow_symbol_side ON vike_shadow_observations(symbol, side, signal_time_ms)")


def archive_expired_signals(retention_days=None):
    """Soft-archive old signals; rows remain recoverable and are never deleted."""
    if retention_days is None:
        raw_days = os.getenv("SIGNAL_RETENTION_DAYS", "365")
        try:
            retention_days = int(raw_days)
        except (TypeError, ValueError):
            retention_days = 365
    retention_days = max(30, min(int(retention_days), 3650))
    cutoff_at = datetime.now(timezone.utc) - timedelta(days=retention_days)
    cutoff = cutoff_at if _is_postgres() else cutoff_at.strftime("%Y-%m-%d %H:%M:%S")
    with connect() as db:
        cursor = db.execute(
            "UPDATE signals SET archived_at=CURRENT_TIMESTAMP "
            "WHERE archived_at IS NULL AND created_at < ?", (cutoff,)
        )
        return max(0, cursor.rowcount)
