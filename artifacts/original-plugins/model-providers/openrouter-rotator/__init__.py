"""Hermes provider profile for the local OpenRouter rotator.

The local proxy owns the real OpenRouter credential pool and its free-model
filter. Hermes only talks to the loopback OpenAI-compatible endpoint; the
placeholder key is intentionally not an OpenRouter credential and is accepted
by the local proxy for routing compatibility.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from typing import Any

from providers import register_provider
from providers.base import ProviderProfile, _profile_user_agent

log = logging.getLogger(__name__)

_BASE_URL = "http://127.0.0.1:15730/v1"
_MODELS_URL = f"{_BASE_URL}/models"


class OpenRouterRotatorProfile(ProviderProfile):
    """Local OpenAI-compatible proxy with a live filtered free-model catalog."""

    def fetch_models(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 8.0,
    ) -> list[str] | None:
        endpoint = (base_url or _BASE_URL).rstrip("/") + "/models?catalog=all&free_only=true&include_unready=true"
        request = urllib.request.Request(
            endpoint,
            headers={
                "Accept": "application/json",
                "User-Agent": _profile_user_agent(),
                "Connection": "close",
            },
        )
        try:
            with urllib.request.build_opener(
                urllib.request.ProxyHandler({})
            ).open(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            rows = payload.get("data", []) if isinstance(payload, dict) else []
            return [
                row["id"]
                for row in rows
                if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]
            ]
        except Exception as exc:
            log.debug("openrouter-rotator model discovery failed: %s", type(exc).__name__)
            return None


openrouter_rotator = OpenRouterRotatorProfile(
    # Keep this profile name distinct from the user-defined endpoint key
    # ``openrouter-rotator`` in config.yaml. Otherwise Hermes treats the
    # endpoint as a canonical API-key provider and bypasses the local custom
    # provider resolver.
    name="openrouter-rotator-profile",
    aliases=("or-rotator-profile",),
    display_name="OpenRouter Rotator (Local)",
    description="Local provider-neutral free model pool (OpenRouter + registered providers)",
    env_vars=("HERMES_OPENROUTER_ROTATOR_KEY",),
    base_url=_BASE_URL,
    models_url=_MODELS_URL,
    auth_type="api_key",
    api_mode="chat_completions",
    supports_vision=False,
    fallback_models=(
        "stealth/ox-alpha",
        "z-ai/glm-5.2:free",
        "nvidia/nemotron-3-ultra-550b-a55b:free",
    ),
)

register_provider(openrouter_rotator)
