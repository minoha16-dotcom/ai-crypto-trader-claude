"""Database-level idempotency for concurrent ML Shadow prediction writes."""
from backend import database


def test_shadow_prediction_unique_index_makes_duplicate_insert_atomic(tmp_path, monkeypatch):
    db_path = tmp_path / "shadow-idempotency.sqlite3"
    monkeypatch.setattr(database.settings, "database_url", f"sqlite:///{db_path}")

    database.init_db()
    database.init_db()  # Migration must be safe to run repeatedly.

    values = (
        "model-v1", "a" * 64, "DOGEUSDT", "LONG", "15m",
        1796543099999, 0.61, "b" * 64, "{}",
    )
    insert = (
        "INSERT INTO ml_shadow_predictions("
        "model_version,artifact_sha256,symbol,side,timeframe,signal_time_ms,"
        "probability,features_sha256,payload) "
        "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING RETURNING id"
    )

    with database.connect() as db:
        first = db.execute(insert, values).fetchone()
        second = db.execute(insert, values).fetchone()
        count = db.execute(
            "SELECT COUNT(*) AS count FROM ml_shadow_predictions "
            "WHERE model_version=? AND symbol=? AND side=? AND timeframe=? AND signal_time_ms=?",
            ("model-v1", "DOGEUSDT", "LONG", "15m", 1796543099999),
        ).fetchone()["count"]

    assert first is not None
    assert second is None
    assert count == 1
