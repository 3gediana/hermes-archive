"""Tavily rotating web search plugin — user plugin, opt-in via plugins.enabled.

Registers the ``tavily-rotating`` WebSearchProvider so ``web.search_backend`` /
``web.extract_backend`` can route ``web_search`` / ``web_extract`` through the
rotating API-key pool shared with the OpenClaw tavily-rotating plugin.
"""

from __future__ import annotations

from .provider import TavilyRotatingProvider


def register(ctx) -> None:
    """Register the rotating Tavily provider with the plugin context."""
    ctx.register_web_search_provider(TavilyRotatingProvider())
