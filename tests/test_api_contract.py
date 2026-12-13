"""Every error response shares one JSON shape; health reports the database."""

import logging
from collections.abc import AsyncIterator
from uuid import UUID, uuid7

import httpx
import pytest

from tech_edge.api.auth import get_api_key
from tech_edge.api.deps import get_processor, get_repository
from tech_edge.main import app
from tech_edge.storage.memory import InMemoryRepository

pytestmark = pytest.mark.anyio


class IdleProcessor:
    def wake(self) -> None:
        return None


class BrokenRepository(InMemoryRepository):
    async def get_batch(self, batch_id: UUID) -> None:
        raise RuntimeError("database exploded")

    async def ping(self) -> None:
        raise ConnectionError("database down")


async def client_for(repository: InMemoryRepository) -> AsyncIterator[httpx.AsyncClient]:
    app.dependency_overrides[get_repository] = lambda: repository
    app.dependency_overrides[get_api_key] = lambda: None  # auth has its own tests
    app.dependency_overrides[get_processor] = IdleProcessor
    # raise_app_exceptions=False: see the 500 response instead of the exception.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async for c in client_for(InMemoryRepository()):
        yield c


@pytest.fixture
async def broken_client() -> AsyncIterator[httpx.AsyncClient]:
    async for c in client_for(BrokenRepository()):
        yield c


def error(response: httpx.Response) -> dict[str, object]:
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "details"}
    inner: dict[str, object] = body["error"]
    return inner


async def test_not_found(client: httpx.AsyncClient) -> None:
    response = await client.get(f"/api/v1/batches/{uuid7()}")
    assert response.status_code == 404
    assert error(response) == {"code": "not_found", "message": "Batch not found", "details": None}


async def test_unknown_route_uses_the_same_shape(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/v1/nothing-here")
    assert response.status_code == 404
    assert error(response)["code"] == "not_found"


async def test_method_not_allowed(client: httpx.AsyncClient) -> None:
    response = await client.delete("/api/v1/batches")
    assert response.status_code == 405
    assert error(response)["code"] == "method_not_allowed"


async def test_validation_errors_list_each_field(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/v1/batches", json={"urls": ["https://example.com/ok", "not-a-url"]}
    )
    assert response.status_code == 422
    body = error(response)
    assert body["code"] == "validation_error"
    details = body["details"]
    assert isinstance(details, list) and details
    assert details[0]["field"] == "body.urls.1"
    assert details[0]["message"]


async def test_conflict(client: httpx.AsyncClient) -> None:
    created = (await client.post("/api/v1/batches", json={"urls": ["https://a.com/x"]})).json()
    listing = (await client.get(f"/api/v1/batches/{created['batch_id']}/articles")).json()
    article_id = listing["articles"][0]["id"]
    response = await client.post(f"/api/v1/articles/{article_id}/retry")
    assert response.status_code == 409
    assert error(response)["code"] == "conflict"


async def test_unexpected_errors_are_json_and_logged(
    broken_client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    batch_id = uuid7()
    with caplog.at_level(logging.ERROR):
        response = await broken_client.get(f"/api/v1/batches/{batch_id}")
    assert response.status_code == 500
    assert error(response) == {
        "code": "internal_error",
        "message": "An unexpected error occurred.",
        "details": None,
    }
    assert "database exploded" not in response.text  # internals stay out of responses
    record = next(r for r in caplog.records if "unhandled error" in r.getMessage())
    assert f"GET /api/v1/batches/{batch_id}" in record.getMessage()
    assert record.exc_info is not None  # traceback included


async def test_health(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


async def test_health_reports_an_unreachable_database(broken_client: httpx.AsyncClient) -> None:
    response = await broken_client.get("/health")
    assert response.status_code == 503
    assert error(response)["code"] == "service_unavailable"


async def test_openapi_documents_the_error_shape(client: httpx.AsyncClient) -> None:
    spec = (await client.get("/openapi.json")).json()
    get_batch = spec["paths"]["/api/v1/batches/{batch_id}"]["get"]["responses"]
    for status in ("404", "422", "500"):
        ref = get_batch[status]["content"]["application/json"]["schema"]["$ref"]
        assert ref.endswith("/ErrorResponse")
