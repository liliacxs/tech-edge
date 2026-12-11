"""Chooses the analyser: an LLM provider when an API key is configured, else the mock.

Adding a provider:
1. Write an adapter in tech_edge/analysis/providers/<name>.py implementing LLMClient
   (a ``name`` property and an async ``complete`` method) with the provider's SDK,
   plus a ``from_settings`` constructor.
2. Register it in LLM_PROVIDERS below.
3. Set LLM_PROVIDER=<name>, LLM_API_KEY and optionally LLM_MODEL.
Prompting, validation, retries and repairs are shared, so nothing else changes.
"""

import logging
from collections.abc import Callable

from tech_edge.analysis.base import ArticleAnalyser
from tech_edge.analysis.llm import LLMAnalyser, LLMClient
from tech_edge.analysis.mock import MockAnalyser
from tech_edge.analysis.providers.anthropic import AnthropicClient
from tech_edge.config import Settings

logger = logging.getLogger(__name__)

type LLMClientFactory = Callable[[Settings], LLMClient]

LLM_PROVIDERS: dict[str, LLMClientFactory] = {
    "anthropic": AnthropicClient.from_settings,
}


def build_analyser(settings: Settings) -> ArticleAnalyser:
    """Fails fast at startup on a misconfiguration, rather than on the first article."""
    use_llm = settings.analyser == "llm" or (
        settings.analyser == "auto" and settings.llm_api_key is not None
    )
    if not use_llm:
        reason = "ANALYSER=mock" if settings.analyser == "mock" else "no LLM_API_KEY set"
        logger.info("analyser: offline mock (%s)", reason)
        return MockAnalyser()

    if settings.llm_api_key is None:
        raise ValueError("ANALYSER=llm needs LLM_API_KEY. Unset ANALYSER to use the mock.")
    factory = LLM_PROVIDERS.get(settings.llm_provider)
    if factory is None:
        available = ", ".join(sorted(LLM_PROVIDERS))
        raise ValueError(f"unknown LLM_PROVIDER {settings.llm_provider!r}; available: {available}")
    client = factory(settings)
    logger.info("analyser: LLM %s", client.name)
    return LLMAnalyser(
        client,
        max_attempts=settings.llm_max_attempts,
        max_repair_attempts=settings.llm_max_repair_attempts,
    )
