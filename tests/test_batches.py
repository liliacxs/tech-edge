from collections.abc import AsyncIterator, Sequence

import httpx
import pytest

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.api.deps import get_processor, get_repository
from tech_edge.domain import JobError
from tech_edge.main import app
from tech_edge.storage.memory import InMemoryRepository
from tests.helpers import make_analysis, make_content

pytestmark = pytest.mark.anyio

URLS = ["https://techcrunch.com/a", "http://www.theverge.com/b", "https://arstechnica.com/c"]


class RecordingProcessor:
    def __init__(self) -> None:
        self.submitted: list[list[str]] = []

    def submit(self, article_ids: Sequence[str]) -> None:
        self.submitted.append(list(article_ids))


@pytest.fixture
def repository() -> InMemoryRepository:
    return InMemoryRepository()


@pytest.fixture
def processor() -> RecordingProcessor:
    return RecordingProcessor()


@pytest.fixture
async def client(
    repository: InMemoryRepository, processor: RecordingProcessor
) -> AsyncIterator[httpx.AsyncClient]:
    app.dependency_overrides[get_repository] = lambda: repository
    app.dependency_overrides[get_processor] = lambda: processor
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()


async def create_batch(client: httpx.AsyncClient, urls: list[str] = URLS) -> str:
    response = await client.post("/api/v1/batches", json={"urls": urls})
    assert response.status_code == 202
    batch_id: str = response.json()["batch_id"]
    return batch_id


async def article_ids(repository: InMemoryRepository, batch_id: str) -> list[str]:
    batch = await repository.get_batch(batch_id)
    assert batch is not None
    return batch.article_ids


async def complete(
    repository: InMemoryRepository, article_id: str, analysis: ArticleAnalysis | None = None
) -> None:
    await repository.start_attempt(article_id)
    await repository.save_content(article_id, make_content(title=f"Title {article_id}"))
    await repository.complete(article_id, analysis or make_analysis())


async def fail(repository: InMemoryRepository, article_id: str, code: str = "fetch_failed") -> None:
    await repository.start_attempt(article_id)
    await repository.fail(article_id, JobError(code=code, message="HTTP 404"))


# --- POST /batches ---------------------------------------------------------------


async def test_create_batch_persists_and_submits(
    client: httpx.AsyncClient, repository: InMemoryRepository, processor: RecordingProcessor
) -> None:
    response = await client.post("/api/v1/batches", json={"urls": URLS})
    assert response.status_code == 202
    body = response.json()
    assert body["batch_id"].startswith("batch_")
    assert body["status"] == "pending"
    assert body["total_urls"] == 3
    ids = await article_ids(repository, body["batch_id"])
    assert processor.submitted == [ids]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"urls": []},
        {"urls": ["not-a-url"]},
        {"urls": ["ftp://example.com/file"]},
        {"urls": [f"https://example.com/{i}" for i in range(101)]},
    ],
)
async def test_create_batch_rejects_invalid_input(
    client: httpx.AsyncClient, processor: RecordingProcessor, payload: dict[str, object]
) -> None:
    assert (await client.post("/api/v1/batches", json=payload)).status_code == 422
    assert processor.submitted == []


# --- GET /batches/{id} -----------------------------------------------------------


async def test_status_reflects_article_progress(
    client: httpx.AsyncClient, repository: InMemoryRepository
) -> None:
    batch_id = await create_batch(client)
    first, second, _third = await article_ids(repository, batch_id)

    body = (await client.get(f"/api/v1/batches/{batch_id}")).json()
    assert body["status"] == "pending"
    assert (body["pending"], body["processing"], body["completed"], body["failed"]) == (3, 0, 0, 0)

    await complete(repository, first)
    await repository.start_attempt(second)
    body = (await client.get(f"/api/v1/batches/{batch_id}")).json()
    assert body["status"] == "processing"
    assert (body["pending"], body["processing"], body["completed"], body["failed"]) == (1, 1, 1, 0)
    assert body["completed_at"] is None


async def test_status_completed_with_errors(
    client: httpx.AsyncClient, repository: InMemoryRepository
) -> None:
    batch_id = await create_batch(client)
    first, second, third = await article_ids(repository, batch_id)
    await complete(repository, first)
    await complete(repository, second)
    await fail(repository, third)

    body = (await client.get(f"/api/v1/batches/{batch_id}")).json()
    assert body["status"] == "completed_with_errors"
    assert body["total_urls"] == 3
    assert body["completed_at"] is not None


async def test_unknown_batch_returns_404(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/v1/batches/batch_nope")).status_code == 404
    assert (await client.get("/api/v1/batches/batch_nope/articles")).status_code == 404


# --- GET /batches/{id}/articles --------------------------------------------------


async def test_articles_include_analysis_errors_and_pending(
    client: httpx.AsyncClient, repository: InMemoryRepository
) -> None:
    batch_id = await create_batch(client)
    first, second, third = await article_ids(repository, batch_id)
    await complete(repository, first)
    await fail(repository, second, code="access_denied")

    body = (await client.get(f"/api/v1/batches/{batch_id}/articles")).json()
    by_id = {article["id"]: article for article in body["articles"]}

    assert by_id[first]["status"] == "completed"
    assert by_id[first]["title"] == f"Title {first}"
    assert by_id[first]["analysis"]["category"] == "AI & Machine Learning"
    assert by_id[first]["error"] is None

    assert by_id[second]["status"] == "failed"
    assert by_id[second]["analysis"] is None
    assert by_id[second]["error"] == {"code": "access_denied", "message": "HTTP 404"}

    assert by_id[third]["status"] == "pending"
    assert by_id[third]["analysis"] is None and by_id[third]["error"] is None


async def test_articles_pagination_and_status_filter(
    client: httpx.AsyncClient, repository: InMemoryRepository
) -> None:
    urls = [f"https://example.com/{i}" for i in range(5)]
    batch_id = await create_batch(client, urls)
    ids = await article_ids(repository, batch_id)
    await complete(repository, ids[0])
    await complete(repository, ids[3])

    page = (await client.get(f"/api/v1/batches/{batch_id}/articles?limit=2&offset=2")).json()
    assert [a["id"] for a in page["articles"]] == ids[2:4]
    assert page["pagination"] == {"total": 5, "limit": 2, "offset": 2, "next_offset": 4}

    last = (await client.get(f"/api/v1/batches/{batch_id}/articles?limit=2&offset=4")).json()
    assert last["pagination"]["next_offset"] is None

    done = (await client.get(f"/api/v1/batches/{batch_id}/articles?status=completed")).json()
    assert [a["id"] for a in done["articles"]] == [ids[0], ids[3]]
    assert done["pagination"]["total"] == 2

    bad = await client.get(f"/api/v1/batches/{batch_id}/articles?limit=500")
    assert bad.status_code == 422


# --- POST /articles/{id}/retry ---------------------------------------------------


async def test_retry_requeues_only_that_article_and_keeps_history(
    client: httpx.AsyncClient, repository: InMemoryRepository, processor: RecordingProcessor
) -> None:
    batch_id = await create_batch(client)
    first, second, _third = await article_ids(repository, batch_id)
    await complete(repository, first)
    await fail(repository, second)
    processor.submitted.clear()

    response = await client.post(f"/api/v1/articles/{second}/retry")
    assert response.status_code == 202
    body = response.json()
    assert body["id"] == second
    assert body["status"] == "pending"
    assert body["error"] is None
    assert body["attempt_count"] == 1
    assert body["attempts"][0]["status"] == "failed"
    assert body["attempts"][0]["error"]["code"] == "fetch_failed"
    assert processor.submitted == [[second]]

    listing = (await client.get(f"/api/v1/batches/{batch_id}/articles")).json()
    assert len(listing["articles"]) == 3  # no duplicate record
    status = (await client.get(f"/api/v1/batches/{batch_id}")).json()
    assert status["completed"] == 1 and status["pending"] == 2


async def test_retry_rejects_articles_that_have_not_failed(
    client: httpx.AsyncClient, repository: InMemoryRepository, processor: RecordingProcessor
) -> None:
    batch_id = await create_batch(client)
    first, second, _ = await article_ids(repository, batch_id)
    await complete(repository, first)
    processor.submitted.clear()

    assert (await client.post(f"/api/v1/articles/{first}/retry")).status_code == 409
    assert (await client.post(f"/api/v1/articles/{second}/retry")).status_code == 409
    assert (await client.post("/api/v1/articles/article_nope/retry")).status_code == 404
    assert processor.submitted == []
