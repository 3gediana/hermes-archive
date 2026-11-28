"""Aether provider profile — OpenAI-compatible relay (api.aisz.mom).

Hosts gpt-6-sol / gpt-6-luna / gpt-6-astra. Uses the OpenAI
chat/completions wire format (verified live). Key: AETHER_API_KEY.
The relay rejects provider-prefixed model ids ("aether/gpt-6-sol" ->
503 model_not_found), so we strip the prefix in build_api_kwargs_extras.
"""
from typing import Any

from providers import register_provider
from providers.base import ProviderProfile


class AetherProfile(ProviderProfile):
    def build_api_kwargs_extras(
        self, *, reasoning_config: dict | None = None, model: str | None = None, **context: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        # api.aisz.mom expects the bare model id; Hermes passes "aether/gpt-6-sol".
        bare = (model or "").rsplit("/", 1)[-1]
        return {}, {"model": bare}


aether = AetherProfile(
    name="aether",
    aliases=("ae", "aether-gpt"),
    display_name="Aether",
    description="Aether GPT-6 (sol/luna/astra) OpenAI-compatible relay via api.aisz.mom",
    env_vars=("AETHER_API_KEY",),
    base_url="https://api.aisz.mom/v1",
    api_mode="chat_completions",
    supports_prompt_cache_key=True,
    default_aux_model="deepseek-v4-flash",
)

register_provider(aether)
