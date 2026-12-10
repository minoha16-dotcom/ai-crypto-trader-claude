import pytest

from backend.ai_providers import (
    LocalAdvisorProvider,
    ProviderUnavailableError,
    get_provider,
    provider_catalog,
    register_provider,
)


def test_local_provider_is_registered_and_catalogued_as_available():
    provider = get_provider("local")
    catalog = provider_catalog("local")
    assert isinstance(provider, LocalAdvisorProvider)
    assert catalog["contract_version"] == 1
    assert catalog["selected_provider"] == "local"
    assert catalog["available_providers"][0]["id"] == "local"
    assert catalog["available_providers"][0]["available"] is True
    assert catalog["execution"] == "advisory_only_no_orders"


def test_future_providers_are_visible_but_not_selectable():
    planned = {item["id"]: item for item in provider_catalog("local")["planned_providers"]}
    assert planned["openai"]["available"] is False
    assert planned["openai"]["status"] == "planned"
    assert planned["openai_compatible"]["available"] is False
    assert "API key" in planned["openai"]["description"]


def test_unknown_provider_fails_closed_without_local_fallback():
    with pytest.raises(ProviderUnavailableError):
        get_provider("not_configured")


def test_registry_accepts_a_future_adapter():
    class ExampleAdapter:
        provider_id = "test_adapter"
        display_name = "Test Adapter"
        description = "Test only"

        def recommend(self, scan_results, market_type, timeframe):
            return {"ranked_opportunities": [], "best_candidate": None}

    register_provider(ExampleAdapter())
    assert get_provider("test_adapter").recommend([], "spot", "1h")["ranked_opportunities"] == []
