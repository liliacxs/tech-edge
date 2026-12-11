"""The Claude adapter, against a fake HTTP transport: no network, no API key needed."""

import json
from typing import Any

import httpx2
import pytest

from tech_edge.analysis.llm import RESPONSE_SCHEMA, ChatMessage
from tech_edge.analysis.providers.anthropic import DEFAULT_MODEL, AnthropicClient
from tech_edge.processing.errors import AnalysisError, LLMProviderError
from tests.helpers import VALID_ANALYSIS

pytestmark = pytest.mark.anyio

REPLY = json.dumps(VALID_ANALYSIS)


def message(text: str = REPLY, stop_reason: str = "end_turn", **extra: Any) -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": DEFAULT_MODEL,
        "content": [{"type": "text", "text": text}] if text else [],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 100, "output_tokens": 50},
        **extra,
    }


class FakeApi:
    """Records requests and answers each with the next scripted response."""

    def __init__(self, *responses: httpx2.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.responses.pop(0)

    def client(self) -> AnthropicClient:
        transport = httpx2.MockTransport(self)
        return AnthropicClient("sk-test", http_client=httpx2.AsyncClient(transport=transport))

    def body(self, index: int = 0) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.requests[index].content)
        return data


def ok(body: dict[str, Any]) -> httpx2.Response:
    return httpx2.Response(200, json=body, headers={"request-id": "req_test"})


def error(status: int, kind: str, headers: dict[str, str] | None = None) -> httpx2.Response:
    body = {"type": "error", "error": {"type": kind, "message": f"{kind} happened"}}
    return httpx2.Response(status, json=body, headers={"request-id": "req_err", **(headers or {})})


async def complete(client: AnthropicClient) -> str:
    return await client.complete(
        system="Analyse.",
        messages=[ChatMessage("user", "<article>…</article>")],
        schema=RESPONSE_SCHEMA,
    )


async def test_sends_a_structured_output_request_and_returns_the_text() -> None:
    api = FakeApi(ok(message()))
    assert await complete(api.client()) == REPLY

    request = api.requests[0]
    assert request.url.path == "/v1/messages"
    # SDK 2.x sends the key as a bearer token; 1.x used x-api-key.
    sent_key = request.headers.get("x-api-key") or request.headers.get("authorization") or ""
    assert sent_key.removeprefix("Bearer ") == "sk-test"
    assert "server-side-fallback-2026-07-01" in request.headers["anthropic-beta"]
    body = api.body()
    assert body["model"] == "claude-opus-5-5"
    assert body["system"] == "Analyse."
    assert body["messages"] == [{"role": "user", "content": "<article>…</article>"}]
    assert body["output_config"] == {
        "effort": "medium",
        "format": {"type": "json_schema", "schema": RESPONSE_SCHEMA},
    }
    assert body["fallbacks"] == "default"


@pytest.mark.parametrize(
    ("status", "kind"),
    [(429, "rate_limit_error"), (529, "overloaded_error"), (500, "api_error")],
)
async def test_provider_outages_are_transient(status: int, kind: str) -> None:
    api = FakeApi(error(status, kind, {"retry-after": "7"}))
    with pytest.raises(LLMProviderError) as info:
        await complete(api.client())
    assert info.value.retryable
    assert info.value.retry_after == 7
    assert "req_err" in str(info.value)
    assert len(api.requests) == 1  # the SDK must not retry on its own


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (401, "authentication_error"),
        (403, "permission_error"),
        (404, "not_found_error"),
        (400, "invalid_request_error"),
    ],
)
async def test_configuration_errors_are_permanent(status: int, kind: str) -> None:
    with pytest.raises(AnalysisError) as info:
        await complete(FakeApi(error(status, kind)).client())
    assert not info.value.retryable
    assert f"HTTP {status}" in str(info.value)


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            message("", "refusal", stop_details={"type": "refusal", "category": "cyber"}),
            "declined",
        ),
        (message('{"summary": "cut', "max_tokens"), "cut off"),
        (message(""), "empty reply"),
    ],
)
async def test_unusable_replies_are_analysis_errors(
    response: dict[str, Any], expected: str
) -> None:
    with pytest.raises(AnalysisError, match=expected):
        await complete(FakeApi(ok(response)).client())


async def test_network_failures_are_transient() -> None:
    def broken(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused", request=request)

    client = AnthropicClient(
        "sk-test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(broken))
    )
    with pytest.raises(LLMProviderError):
        await complete(client)


def test_name_identifies_provider_and_model() -> None:
    assert AnthropicClient("k", model="claude-sonnet-5-5").name == "anthropic/claude-sonnet-5-5"
