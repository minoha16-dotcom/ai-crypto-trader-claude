"""Provider-neutral recommendation interface for AI Choose Best."""
from typing import Protocol, runtime_checkable

from .advisor import analyze_closed_trade_history


class ProviderUnavailableError(ValueError):
    """Raised when a requested provider has no registered adapter."""


@runtime_checkable
class RecommendationProvider(Protocol):
    provider_id: str
    display_name: str
    description: str

    def recommend(self, scan_results, market_type: str, timeframe: str) -> dict:
        """Return the normalized recommendation response."""


class LocalAdvisorProvider:
    provider_id = "local"
    display_name = "Local Advisor"
    description = "Free local ranking from closed signal-linked paper outcomes."

    def recommend(self, scan_results, market_type: str, timeframe: str) -> dict:
        return analyze_closed_trade_history(scan_results, market_type, timeframe)


_PROVIDERS: dict[str, RecommendationProvider] = {}


def register_provider(provider: RecommendationProvider) -> None:
    """Register an adapter implementing the stable recommendation contract."""
    provider_id = str(provider.provider_id).strip().lower()
    if not provider_id or not provider_id.replace("_", "").isalnum():
        raise ValueError("provider_id must contain only letters, digits or underscores")
    if provider_id in _PROVIDERS:
        raise ValueError(f"Recommendation provider already registered: {provider_id}")
    _PROVIDERS[provider_id] = provider


def get_provider(provider_id: str) -> RecommendationProvider:
    normalized = str(provider_id or "").strip().lower()
    provider = _PROVIDERS.get(normalized)
    if provider is None:
        raise ProviderUnavailableError(
            f"AI Choose Best provider is not configured: {normalized or 'empty'}"
        )
    return provider


def provider_catalog(selected_provider: str) -> dict:
    """Expose safe provider metadata; never expose credentials or environment values."""
    selected = str(selected_provider or "local").strip().lower()
    available = [
        {
            "id": provider.provider_id,
            "name": provider.display_name,
            "description": provider.description,
            "available": True,
            "selected": provider.provider_id == selected,
        }
        for provider in _PROVIDERS.values()
    ]
    planned = [
        {
            "id": "openai",
            "name": "OpenAI",
            "description": "Optional future adapter; requires a separately funded API key.",
            "available": False,
            "selected": False,
            "status": "planned",
        },
        {
            "id": "openai_compatible",
            "name": "Other AI provider",
            "description": "Future adapter slot for another provider using the same contract.",
            "available": False,
            "selected": False,
            "status": "adapter_required",
        },
    ]
    return {
        "contract_version": 1,
        "selected_provider": selected,
        "available_providers": available,
        "planned_providers": planned,
        "execution": "advisory_only_no_orders",
    }


register_provider(LocalAdvisorProvider())
