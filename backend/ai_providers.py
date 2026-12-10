"""NVIDIA NIM adapter for provider-neutral AI Choose Best.

Uses NVIDIA's OpenAI-compatible Chat Completions endpoint. The model ranks
scanner candidates only; it cannot execute trades or alter scanner signals.
"""
import json
import urllib.error
import urllib.request

from .config import settings


class ProviderUnavailableError(ValueError):
    """Raised when the requested provider is not configured or available."""


class ProviderResponseError(RuntimeError):
    """Raised when an upstream provider returns an unusable recommendation."""


class RecommendationProvider:
    provider_id = "nvidia_nim"
    display_name = "NVIDIA NIM"
    description = "AI ranking through NVIDIA NIM Chat Completions."

    @property
    def is_available(self) -> bool:
        return bool(settings.nvidia_nim_api_key.strip())

    def recommend(self, scan_results, market_type: str, timeframe: str) -> dict:
        if not self.is_available:
            raise ProviderUnavailableError(
                "NVIDIA NIM is not configured. Set NVIDIA_NIM_API_KEY in the service environment."
            )

        candidates = []
        source_by_key = {}
        for item in scan_results:
            if not isinstance(item, dict):
                continue
            signal = str(item.get("signal") or "").upper()
            symbol = str(item.get("symbol") or "").strip()
            if not symbol or signal not in {"LONG", "SHORT"} or item.get("error"):
                continue
            identity = (symbol, signal)
            if identity in source_by_key:
                raise ProviderResponseError("Scanner returned duplicate symbol/direction candidates.")
            features = item.get("raw_features") if isinstance(item.get("raw_features"), dict) else {}
            candidates.append({
                "symbol": symbol,
                "signal": signal,
                "technical_score": item.get("technical_score", item.get("score")),
                "price": item.get("price"),
                "rsi14": item.get("rsi14", features.get("rsi14")),
                "adx14": item.get("adx14", features.get("adx14")),
                "volume_ratio": item.get("volume_ratio", features.get("volume_ratio")),
                "atr_pct": item.get("atr_pct", features.get("atr_pct")),
                "trend": item.get("trend"),
                "raw_features": features,
            })
            source_by_key[identity] = item

        if not candidates:
            return {
                "mode": "nvidia_nim_ai_ranking",
                "ranked_opportunities": [],
                "best_candidate": None,
                "note": "No LONG or SHORT candidates passed the scanner filters.",
                "learning_ready": False,
                "execution": "Advisory only; no orders are placed automatically.",
            }

        allowed = {(item["symbol"], item["signal"]): item for item in candidates}
        prompt = {
            "market_type": market_type,
            "timeframe": timeframe,
            "ranking_policy": (
                "Rank only the supplied candidates. Evaluate directional alignment, "
                "technical confluence, trend strength, volume confirmation, and volatility "
                "risk using only supplied fields. Do not infer missing values, invent prices, "
                "predict returns, or provide profit probabilities. Every candidate must appear "
                "exactly once in the ranking."
            ),
            "candidates": candidates,
            "required_output": {
                "ranking": [
                    {"symbol": "exact supplied symbol", "signal": "LONG or SHORT",
                     "reason": "brief evidence-based explanation"}
                ]
            },
        }
        body = json.dumps({
            "model": settings.nvidia_nim_model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a cautious cryptocurrency market research ranking assistant. "
                        "Return valid JSON only, with no markdown fences or extra text. "
                        "Rank candidates, do not create trade instructions. Never claim a "
                        "ranking is a calibrated probability or guarantee of profitability."
                    ),
                },
                {"role": "user", "content": json.dumps(prompt, separators=(",", ":"))},
            ],
            "temperature": 0.1,
            "top_p": 0.7,
            "max_tokens": 1400,
            "stream": False,
        }).encode("utf-8")
        url = settings.nvidia_nim_base_url.rstrip("/") + "/chat/completions"
        request = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": "Bearer " + settings.nvidia_nim_api_key,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=settings.nvidia_nim_timeout_seconds) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # Do not include request headers or credentials in logs/errors.
            if exc.code in (401, 403):
                raise ProviderUnavailableError("NVIDIA NIM rejected the configured API credentials.") from exc
            if exc.code == 402:
                raise ProviderUnavailableError("NVIDIA NIM reports insufficient API credits.") from exc
            if exc.code == 429:
                raise ProviderUnavailableError("NVIDIA NIM rate limit reached; retry later.") from exc
            raise ProviderResponseError(f"NVIDIA NIM request failed with HTTP {exc.code}.") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProviderResponseError("Could not reach NVIDIA NIM. Check endpoint and network connectivity.") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderResponseError("NVIDIA NIM returned an invalid response payload.") from exc

        try:
            content = payload["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            ranking = parsed["ranking"]
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise ProviderResponseError("NVIDIA NIM response did not match the required JSON ranking schema.") from exc
        if not isinstance(ranking, list) or len(ranking) != len(allowed):
            raise ProviderResponseError("NVIDIA NIM returned an incomplete or oversized candidate ranking.")

        ranked = []
        seen = set()
        for entry in ranking:
            if not isinstance(entry, dict):
                raise ProviderResponseError("NVIDIA NIM returned a malformed ranking entry.")
            key = (str(entry.get("symbol") or "").strip(), str(entry.get("signal") or "").upper())
            if key not in allowed or key in seen:
                raise ProviderResponseError("NVIDIA NIM returned an unknown or duplicate candidate.")
            seen.add(key)
            original = allowed[key]
            score_value = original.get("technical_score")
            if score_value is None:
                score_value = original.get("score", 0)
            try:
                ranking_score = float(score_value)
            except (TypeError, ValueError) as exc:
                raise ProviderResponseError("Scanner candidate has an invalid technical score.") from exc
            ranked.append({
                **source_by_key[key],
                "technical_ranking_score": ranking_score,
                "ai_reason": str(entry.get("reason") or "No explanation supplied.")[:500],
                "ranking_method": "nvidia_nim",
            })

        return {
            "mode": "nvidia_nim_ai_ranking",
            "ranked_opportunities": ranked,
            "best_candidate": ranked[0] if ranked else None,
            "note": (
                "NVIDIA NIM ranked the current scanner candidates using supplied technical "
                "features. This is qualitative ordering, not a calibrated win probability "
                "or evidence of profitability."
            ),
            "learning_ready": False,
            "model": settings.nvidia_nim_model,
            "execution": "Advisory only; no orders are placed automatically.",
        }


_PROVIDERS = {RecommendationProvider.provider_id: RecommendationProvider()}


def get_provider(provider_id: str):
    normalized = str(provider_id or "").strip().lower()
    provider = _PROVIDERS.get(normalized)
    if provider is None:
        raise ProviderUnavailableError(
            f"AI Choose Best provider is not configured: {normalized or 'empty'}"
        )
    if not provider.is_available:
        raise ProviderUnavailableError(
            "NVIDIA NIM is not configured. Set NVIDIA_NIM_API_KEY in the service environment."
        )
    return provider


def provider_catalog(selected_provider: str) -> dict:
    provider = _PROVIDERS["nvidia_nim"]
    configured = provider.is_available
    return {
        "contract_version": 1,
        "selected_provider": str(selected_provider or "nvidia_nim").strip().lower(),
        "available_providers": [{
            "id": provider.provider_id,
            "name": provider.display_name,
            "description": provider.description,
            "available": configured,
            "selected": str(selected_provider or "nvidia_nim").strip().lower() == provider.provider_id,
            "status": "ready" if configured else "api_key_required",
        }],
        "planned_providers": [
            {
                "id": "openai",
                "name": "OpenAI",
                "description": "Optional future adapter; requires a separately funded API key.",
                "available": False,
                "selected": False,
                "status": "planned",
            },
            {
                "id": "other_provider",
                "name": "Other AI provider",
                "description": "Future provider adapter using the same recommendation contract.",
                "available": False,
                "selected": False,
                "status": "adapter_required",
            },
        ],
        "execution": "advisory_only_no_orders",
    }
