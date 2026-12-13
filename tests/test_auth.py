"""The /api/v1 routes require the X-API-Key header once API_KEY is configured."""

from collections.abc import AsyncIterator
from uuid import uuid7

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from tech_edge.api.auth import get_api_key
from tech_edge.api.deps import get_processor, get_repository
from tech_edge.config import Settings
from tech_edge.main import app
from tech_edge.storage.memory import InMemoryRepository

pytestmark = pytest.mark.anyio

KEY = "a-long-enough-test-key"


class IdleProcessor:
    def wake(self) -> None:
        return None


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    app.dependency_overrides[get_repository] = InMemoryRepository
    app.dependency_overrides[get_processor] = IdleProcessor
    app.dependency_overrides[get_api_key] = lambda: SecretStr(KEY)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()


def batch_url() -> str:
    return f"/api/v1/batches/{uuid7()}"


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}, {"X-API-Key": ""}])
async def test_requests_without_the_right_key_are_refused(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    response = await client.get(batch_url(), headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "APIKey"
    assert response.json()["error"]["code"] == "unauthorized"


async def test_the_right_key_is_let_through(client: httpx.AsyncClient) -> None:
    # 404 rather than 401: the request got past the check to the route itself.
    response = await client.get(batch_url(), headers={"X-API-Key": KEY})
    assert response.status_code == 404


async def test_the_key_is_checked_before_the_body(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/v1/batches", json={"urls": ["https://example.com/a"]})
    assert response.status_code == 401


async def test_health_stays_public(client: httpx.AsyncClient) -> None:
    assert (await client.get("/health")).status_code == 200


async def test_without_a_configured_key_the_check_is_off(client: httpx.AsyncClient) -> None:
    app.dependency_overrides[get_api_key] = lambda: None
    assert (await client.get(batch_url())).status_code == 404


async def test_openapi_documents_the_key(client: httpx.AsyncClient) -> None:
    spec = (await client.get("/openapi.json")).json()
    assert spec["components"]["securitySchemes"]["APIKeyHeader"]["name"] == "X-API-Key"
    assert "401" in spec["paths"]["/api/v1/batches"]["post"]["responses"]


def test_a_required_key_must_be_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("API_KEY", raising=False)
    with pytest.raises(ValidationError, match="API_KEY is not set"):
        Settings(_env_file=None, require_api_key=True)


def test_short_keys_are_rejected() -> None:
    with pytest.raises(ValidationError, match="at least 16 characters"):
        Settings(_env_file=None, api_key="short")
