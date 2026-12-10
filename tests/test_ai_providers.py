import json
import urllib.request

import pytest

from backend.ai_providers import (
    ProviderResponseError,
    ProviderUnavailableError,
    get_provider,
    provider_catalog,
)
from backend.config import settings


def test_nvidia_nim_is_the_only_active_provider_and_requires_api_key(monkeypatch):
    monkeypatch.setattr(settings, "nvidia_nim_api_key", "")
    catalog = provider_catalog("nvidia_nim")
    assert catalog["selected_provider"] == "nvidia_nim"
    assert catalog["available_providers"][0]["id"] == "nvidia_nim"
    assert catalog["available_providers"][0]["available"] is False
    assert catalog["available_providers"][0]["status"] == "api_key_required"
    with pytest.raises(ProviderUnavailableError, match="NVIDIA_NIM_API_KEY"):
        get_provider("nvidia_nim")


def test_nvidia_nim_adapter_sends_openai_compatible_chat_completion(monkeypatch):
    monkeypatch.setattr(settings, "nvidia_nim_api_key", "test-secret")
    monkeypatch.setattr(settings, "nvidia_nim_model", "nvidia/test-model")
    monkeypatch.setattr(settings, "nvidia_nim_base_url", "https://nim.example/v1")

    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({
                "choices": [{
                    "message": {
                        "content": json.dumps({
                            "ranking": [
                                {"symbol": "ETH/USDT", "signal": "SHORT", "reason": "Weaker trend."},
                                {"symbol": "BTC/USDT", "signal": "LONG", "reason": "Stronger confluence."},
                            ]
                        })
                    }
                }]
            }).encode()

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.header_items())
        captured["body"] = json.loads(request.data.decode())
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = get_provider("nvidia_nim")
    result = provider.recommend([
        {"symbol": "BTC/USDT", "signal": "LONG", "score": 2, "price": 100},
        {"symbol": "ETH/USDT", "signal": "SHORT", "score": -2, "price": 50},
    ], "spot", "1h")

    assert captured["url"] == "https://nim.example/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer test-secret"
    assert captured["body"]["model"] == "nvidia/test-model"
    assert captured["body"]["stream"] is False
    assert [x["symbol"] for x in result["ranked_opportunities"]] == ["ETH/USDT", "BTC/USDT"]
    assert result["best_candidate"]["symbol"] == "ETH/USDT"
    assert result["ranked_opportunities"][0]["ai_reason"] == "Weaker trend."
    assert "no orders" in result["execution"].lower()


def test_nvidia_nim_rejects_unknown_or_duplicate_model_candidates(monkeypatch):
    monkeypatch.setattr(settings, "nvidia_nim_api_key", "test-secret")

    class FakeResponse:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self):
            return json.dumps({"choices": [{"message": {"content": json.dumps({
                "ranking": [
                    {"symbol": "FAKE/USDT", "signal": "LONG", "reason": "invented"}
                ]
            })}}]}).encode()

    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: FakeResponse())
    with pytest.raises(ProviderResponseError, match="unknown or duplicate"):
        get_provider("nvidia_nim").recommend(
            [{"symbol": "BTC/USDT", "signal": "LONG", "score": 2}], "spot", "1h"
        )


def test_nvidia_nim_empty_candidates_do_not_call_upstream(monkeypatch):
    monkeypatch.setattr(settings, "nvidia_nim_api_key", "test-secret")
    provider = get_provider("nvidia_nim")
    result = provider.recommend(
        [{"symbol": "BTC/USDT", "signal": "NEUTRAL"}], "spot", "1h"
    )
    assert result["ranked_opportunities"] == []
    assert result["best_candidate"] is None


def test_nvidia_nim_provider_catalog_does_not_expose_secret(monkeypatch):
    monkeypatch.setattr(settings, "nvidia_nim_api_key", "super-secret")
    catalog = provider_catalog("nvidia_nim")
    assert catalog["available_providers"][0]["available"] is True
    assert "super-secret" not in json.dumps(catalog)



def test_nvidia_nim_rejects_duplicate_scanner_candidate_keys(monkeypatch):
    monkeypatch.setattr(settings, "nvidia_nim_api_key", "test-secret")
    candidates = [
        {"symbol": "BTC/USDT", "signal": "LONG", "score": 1},
        {"symbol": "BTC/USDT", "signal": "LONG", "score": 2},
    ]
    with pytest.raises(ProviderResponseError, match="duplicate symbol/direction"):
        get_provider("nvidia_nim").recommend(candidates, "spot", "1h")

def test_nvidia_nim_technical_ranking_score_falls_back_to_scanner_score(monkeypatch):
    monkeypatch.setattr(settings, "nvidia_nim_api_key", "test-secret")

    class FakeResponse:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self):
            return json.dumps({"choices": [{"message": {"content": json.dumps({
                "ranking": [
                    {"symbol": "BTC/USDT", "signal": "LONG", "reason": "Scanner score retained."}
                ]
            })}}]}).encode()

    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: FakeResponse())
    result = get_provider("nvidia_nim").recommend(
        [{"symbol": "BTC/USDT", "signal": "LONG", "score": 2.75, "price": 100}],
        "spot", "1h"
    )

    candidate = result["ranked_opportunities"][0]
    assert candidate["technical_ranking_score"] == 2.75
    assert candidate["score"] == 2.75
