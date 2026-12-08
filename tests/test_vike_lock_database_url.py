import pytest

from backend import database


def test_vike_lock_rejects_supavisor_transaction_pooler(monkeypatch):
    monkeypatch.setenv(
        "VIKE_LOCK_DATABASE_URL",
        "postgresql://postgres.example:secret@aws-0-eu-west-1.pooler.supabase.com:6543/postgres",
    )

    with pytest.raises(RuntimeError, match="transaction pooling"):
        database._resolve_lock_database_url()


def test_vike_lock_accepts_session_pooler(monkeypatch):
    url = (
        "postgresql://postgres.example:secret@aws-0-eu-west-1.pooler.supabase.com"
        ":5432/postgres"
    )
    monkeypatch.setenv("VIKE_LOCK_DATABASE_URL", url)

    assert database._resolve_lock_database_url() == url


def test_vike_lock_rejects_explicit_transaction_pool_mode(monkeypatch):
    monkeypatch.setenv(
        "VIKE_LOCK_DATABASE_URL",
        "postgresql://user:secret@db.example:5432/postgres?pool_mode=transaction",
    )

    with pytest.raises(RuntimeError, match="transaction pooling"):
        database._resolve_lock_database_url()


def test_vike_lock_requires_postgresql_url(monkeypatch):
    monkeypatch.setenv("VIKE_LOCK_DATABASE_URL", "sqlite:///tmp/vike.db")

    with pytest.raises(RuntimeError, match="requires a PostgreSQL"):
        database._resolve_lock_database_url()
