import base64

from fastapi.testclient import TestClient

from backend.config import settings
from backend.main import app


def auth_headers(request_id="diagnostic-test-123"):
    token = base64.b64encode(b"test-trader:test-only-password").decode()
    return {
        "Authorization": f"Basic {token}",
        "X-Request-ID": request_id,
    }


def test_vike_scan_internal_error_returns_correlated_safe_diagnostic(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'diagnostics.db'}")

    async def fail_scan(*args, **kwargs):
        raise RuntimeError("synthetic internal failure with private detail")

    monkeypatch.setattr("backend.main.scan_vike_candidates", fail_scan)

    with TestClient(app) as client:
        response = client.post(
            "/api/vike/scan?symbols=BTCUSDT",
            headers=auth_headers(),
        )

    assert response.status_code == 502
    body = response.json()["detail"]
    assert body["code"] == "VIKE_SCAN_INTERNAL_ERROR"
    assert body["request_id"] == "diagnostic-test-123"
    assert "private detail" not in response.text


def test_dashboard_api_helper_handles_empty_and_invalid_json_without_unhandled_parse_error():
    from pathlib import Path

    dashboard = Path("backend/dashboard.html").read_text(encoding="utf-8")
    assert "let response,raw='';" in dashboard
    assert "raw=await response.text();" in dashboard
    assert "if(!raw.trim())" in dashboard
    assert "JSON.parse(raw)" in dashboard
    assert "X-Request-ID" in dashboard
    assert "response.status" in dashboard



def test_vike_scan_get_is_read_only_and_uses_persisted_candles(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'scan-get.db'}")
    observed = {}

    async def fake_scan(symbols, *, collect=True, provider=None):
        observed["symbols"] = symbols
        observed["collect"] = collect
        return []

    monkeypatch.setattr("backend.main.scan_vike_candidates", fake_scan)

    with TestClient(app) as client:
        response = client.get(
            "/api/vike/scan?symbols=BTCUSDT",
            headers=auth_headers("scan-get-readonly"),
        )

    assert response.status_code == 200
    assert observed == {"symbols": ["BTCUSDT"], "collect": False}
    assert response.json()["ranked_count"] == 0


def test_vike_scan_post_keeps_explicit_collection_path(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'scan-post.db'}")
    observed = {}

    async def fake_scan(symbols, *, collect=True, provider=None):
        observed["collect"] = collect
        return []

    monkeypatch.setattr("backend.main.scan_vike_candidates", fake_scan)

    with TestClient(app) as client:
        response = client.post(
            "/api/vike/scan?symbols=BTCUSDT",
            headers=auth_headers("scan-post-collect"),
        )

    assert response.status_code == 200
    assert observed["collect"] is True


def test_dashboard_vike_scan_uses_get_without_side_effects():
    from pathlib import Path

    dashboard = Path("backend/dashboard.html").read_text(encoding="utf-8")
    assert "api('/api/vike/scan?'+q,{method:'GET'})" in dashboard
