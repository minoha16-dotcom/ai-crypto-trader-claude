from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "backend" / "dashboard.html"


def test_legacy_market_selector_listener_is_optional():
    source = DASHBOARD.read_text(encoding="utf-8")
    assert "const marketSelect=$('market');" in source
    assert "if(marketSelect)marketSelect.addEventListener('change',syncFuturesControls);" in source
    assert "$('market').addEventListener('change',syncFuturesControls);" not in source


def test_futures_control_sync_returns_when_legacy_controls_are_absent():
    source = DASHBOARD.read_text(encoding="utf-8")
    expected = (
        "function syncFuturesControls(){"
        "const marketSelect=$('market');"
        "const futuresControls=$('futures-controls');"
        "if(!marketSelect||!futuresControls)return;"
        "const visible=marketSelect.value==='futures';"
        "futuresControls.classList.toggle('is-visible',visible);"
        "futuresControls.setAttribute('aria-hidden',visible?'false':'true')"
        "}"
    )
    assert expected in source


def test_live_status_bootstrap_and_read_only_api_calls_remain_enabled():
    source = DASHBOARD.read_text(encoding="utf-8")
    for path in (
        "/api/ready",
        "/api/vike/research/status",
        "/api/vike/research/monitoring",
        "/api/ml-shadow/status",
    ):
        assert path in source
    assert "refreshSystemStatus();setInterval(refreshSystemStatus,60000);" in source
    assert "refreshVikeResearch();setInterval(refreshVikeResearch,60000);" in source
