"""Claude, through Anthropic's official Python SDK.

Get an API key from the Claude Console (https://platform.claude.com) and set
LLM_API_KEY. LLM_MODEL defaults to Claude Opus 5.5.
"""

import logging
from typing import Any, Literal

import anthropic
import httpx2
from anthropic.types.beta import (
    BetaAssistantMessageParam,
    BetaOutputConfigParam,
    BetaUserMessageParam,
)

from tech_edge.analysis.llm import ChatMessage
from tech_edge.config import Settings
from tech_edge.processing.errors import AnalysisError, LLMProviderError
from tech_edge.processing.fetcher import parse_retry_after

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
MAX_TOKENS = 16_000  # thinking plus the JSON reply; a typical reply is far shorter
# Summarising and classifying news needs no deep reasoning.
EFFORT: Literal["low", "medium", "high"] = "medium"

# If Claude declines a request on safety grounds, the API reruns it on a fallback
# model it picks, within the same call. Rarely needed for news, but cheap insurance.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# Worth another attempt: rate limits, overload and other 5xx, timeouts, network errors.
TRANSIENT_ERRORS = (
    anthropic.RateLimitError,
    anthropic.InternalServerError,
    anthropic.RequestTimeoutError,
    anthropic.ConflictError,
    anthropic.APIConnectionError,
)


class AnthropicClient:
    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_MODEL,
        timeout: float = 60.0,
        base_url: str | None = None,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self._model = model
        # max_retries=0: LLMAnalyser retries, honouring Retry-After. Retrying here as
        # well would multiply the attempts.
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            max_retries=0,
            http_client=http_client,
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> AnthropicClient:
        if settings.llm_api_key is None:
            raise ValueError("the anthropic provider needs LLM_API_KEY")
        return cls(
            settings.llm_api_key.get_secret_value(),
            model=settings.llm_model or DEFAULT_MODEL,
            timeout=settings.llm_timeout_seconds,
            base_url=settings.llm_base_url,
        )

    @property
    def name(self) -> str:
        return f"anthropic/{self._model}"

    async def complete(
        self, *, system: str, messages: list[ChatMessage], schema: dict[str, Any] | None = None
    ) -> str:
        output_config: BetaOutputConfigParam = {"effort": EFFORT}
        if schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": schema}
        params = [_message(m) for m in messages]
        try:
            response = await self._client.beta.messages.create(
                model=self._model,
                max_tokens=MAX_TOKENS,
                system=system,
                messages=params,
                output_config=output_config,
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        except TRANSIENT_ERRORS as exc:
            raise LLMProviderError(
                f"{self.name}: {_describe(exc)}", retry_after=_retry_after(exc)
            ) from exc
        except anthropic.APIStatusError as exc:
            # Bad key, no permission, unknown model, invalid request: retrying won't help.
            raise AnalysisError(f"{self.name}: {_describe(exc)}") from exc

        if response.stop_reason == "refusal":
            category = response.stop_details.category if response.stop_details else None
            raise AnalysisError(
                f"{self.name} declined to analyse this article (category: {category}, "
                f"request {response._request_id})"
            )
        if response.stop_reason == "max_tokens":
            raise AnalysisError(
                f"{self.name}: reply cut off at {MAX_TOKENS} tokens "
                f"(request {response._request_id})"
            )
        text = "".join(block.text for block in response.content if block.type == "text")
        if not text:
            raise AnalysisError(f"{self.name}: empty reply (request {response._request_id})")
        return text


def _message(message: ChatMessage) -> BetaUserMessageParam | BetaAssistantMessageParam:
    if message.role == "user":
        return BetaUserMessageParam(role="user", content=message.content)
    return BetaAssistantMessageParam(role="assistant", content=message.content)


def _describe(exc: anthropic.APIError) -> str:
    status = getattr(exc, "status_code", None)
    request_id = getattr(exc, "request_id", None)
    parts = [type(exc).__name__]
    if status:
        parts.append(f"HTTP {status}")
    parts.append(exc.message)
    if request_id:
        parts.append(f"request {request_id}")
    return ", ".join(parts)


def _retry_after(exc: anthropic.APIError) -> float | None:
    response = getattr(exc, "response", None)
    return parse_retry_after(response.headers.get("retry-after")) if response else None
