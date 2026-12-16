from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "backend" / "dashboard.html"


def test_legacy_market_selector_listener_is_optional():
    source = DASHBOARD.read_text(encoding="utf-8")
    assert "const marketSelect=$('market');" in source
    assert "if(marketSelect)marketSelect.addEventListener('change',syncFuturesControls);" in source
    assert "$('market').addEventListener('change',syncFuturesControls);" not in source


def test_futures_control_sync_returns_when_legacy_controls_are_absent():
    source = DASHBOARD.read_text(encoding="utf-8")
    match = re.search(r"function syncFuturesControls\(\)\{([^}]*(?:\}[^}]*)?)\}", source)
    assert match is not None
    body = match.group(1)
    assert "const marketSelect=$('market')" in body
    assert "const futuresControls=$('futures-controls')" in body
    assert "if(!marketSelect||!futuresControls)return" in body
    assert "marketSelect.value==='futures'" in body


def test_live_status_bootstrap_and_read_only_api_calls_remain_enabled():
    source = DASHBOARD.read_text(encoding="utf-8")
    for path in (
        "/api/ready",
        "/api/vike/research/status",
        "/api/vike/research/monitoring",
        "/api/ml-shadow/status",
    ):
        assert path in source
    assert "refreshSystemStatus();setInterval(refreshSystemStatus,30000);" in source
    assert "refreshVikeResearch();setInterval(refreshVikeResearch,30000);" in source
