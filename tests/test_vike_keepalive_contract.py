from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "render-free-keepalive.yml"


def test_keepalive_checks_liveness_and_database_readiness():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert 'cron: "4,14,24,34,44,54 * * * *"' in workflow
    assert "/api/health" in workflow
    assert "/api/ready" in workflow
    assert "jq -e '.status == \"ok\" and .mode == \"paper-only\"'" in workflow
    assert "jq -e '.status == \"ready\" and .database == \"ok\"'" in workflow


def test_keepalive_is_read_only_and_never_starts_a_research_cycle():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "--request POST" not in workflow
    assert "/api/vike/research/cycle" not in workflow
    assert "No market collection or research-cycle endpoint was called." in workflow


def test_keepalive_uses_bounded_retries_and_https_validation():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "https://*" in workflow
    assert workflow.count("--retry 3 --retry-all-errors") == 2
    assert workflow.count("--connect-timeout 10 --max-time 40") == 2
