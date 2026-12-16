from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "backend" / "dashboard.html"


def test_dashboard_api_requests_are_bounded_and_released():
    source = DASHBOARD.read_text(encoding="utf-8")
    assert "const API_MAX_IN_FLIGHT=3;" in source
    assert "async function acquireApiSlot()" in source
    assert "function releaseApiSlot()" in source
    assert "await acquireApiSlot();" in source
    assert "finally{\n  releaseApiSlot();\n }" in source


def test_non_json_http_errors_are_reported_as_http_errors():
    source = DASHBOARD.read_text(encoding="utf-8")
    http_error = source.index("if(!response.ok){")
    invalid_json = source.index("if(parseError){", http_error)
    assert http_error < invalid_json
    assert "nonJson:!!parseError" in source


def test_periodic_refreshes_do_not_overlap():
    source = DASHBOARD.read_text(encoding="utf-8")
    for guard in (
        "if(systemStatusBusy)return;",
        "if(dashboardRefreshBusy)return;",
        "if(watchRefreshBusy)return;",
        "if(marketChartBusy)return;",
        "if(shadowObservationsBusy)return;",
        "if(vikeResearchBusy)return;",
    ):
        assert guard in source
    assert "}finally{dashboardRefreshBusy=false;}" in source


def test_dashboard_polling_cadence_is_reduced_without_disabling_refresh():
    source = DASHBOARD.read_text(encoding="utf-8")
    assert "setInterval(refreshSystemStatus,60000)" in source
    assert "setInterval(refresh,30000)" in source
    assert "setInterval(refreshWatchlist,60000)" in source
    assert "setInterval(loadMarketChart,120000)" in source
    assert "setInterval(loadVikeShadowObservations,120000)" in source
    assert "setInterval(refreshVikeResearch,60000)" in source
    assert "refreshSystemStatus();setInterval" in source
    assert "refreshVikeResearch();setInterval" in source


def test_vike_mutating_actions_remain_explicit_user_actions():
    source = DASHBOARD.read_text(encoding="utf-8")
    assert "async function runVikeCycle()" in source
    assert "async function runVikeSimulation()" in source
    assert "async function matureVikeLabels()" in source
    assert "refreshVikeResearch();setInterval(refreshVikeResearch,60000);" in source
