from collections.abc import Callable

from tech_edge.analysis.base import ArticleAnalyser
from tech_edge.analysis.llm import LLMAnalyser, LLMClient
from tech_edge.analysis.mock import MockAnalyser
from tech_edge.config import Settings

type LLMClientFactory = Callable[[Settings], LLMClient]

# Real providers register here, keyed by the LLM_PROVIDER setting. Each adapter is a
# small class implementing LLMClient with that provider's own SDK, for example
# "anthropic": AnthropicClient.from_settings. Nothing else in the app changes.
LLM_PROVIDERS: dict[str, LLMClientFactory] = {}


def build_analyser(settings: Settings) -> ArticleAnalyser:
    if settings.analyser == "mock":
        return MockAnalyser()

    provider = settings.llm_provider
    if provider not in LLM_PROVIDERS:
        available = ", ".join(sorted(LLM_PROVIDERS)) or "none yet"
        raise ValueError(
            f"ANALYSER=llm needs LLM_PROVIDER set to a registered provider "
            f"(got {provider!r}; available: {available}). Use ANALYSER=mock meanwhile."
        )
    return LLMAnalyser(
        LLM_PROVIDERS[provider](settings),
        max_attempts=settings.llm_max_attempts,
        max_repair_attempts=settings.llm_max_repair_attempts,
    )
