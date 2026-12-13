from collections.abc import AsyncIterator
from uuid import UUID, uuid7

import httpx
import pytest

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.api.auth import get_api_key
from tech_edge.api.deps import get_processor, get_repository
from tech_edge.config import get_settings
from tech_edge.domain import Claim, JobError
from tech_edge.main import app
from tech_edge.storage.repository import Repository
from tests.helpers import make_analysis, make_content

pytestmark = pytest.mark.anyio

URLS = ["https://techcrunch.com/a", "http://www.theverge.com/b", "https://arstechnica.com/c"]


class RecordingProcessor:
    def __init__(self) -> None:
        self.wakes = 0

    def wake(self) -> None:
        self.wakes += 1


@pytest.fixture
def processor() -> RecordingProcessor:
    return RecordingProcessor()


@pytest.fixture
async def client(
    repository: Repository, processor: RecordingProcessor
) -> AsyncIterator[httpx.AsyncClient]:
    app.dependency_overrides[get_repository] = lambda: repository
    app.dependency_overrides[get_api_key] = lambda: None  # auth has its own tests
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


async def article_ids(repository: Repository, batch_id: str) -> list[str]:
    articles, _ = await repository.list_articles(UUID(batch_id), status=None, limit=100, offset=0)
    return [str(article.id) for article in articles]


async def claim_next(repository: Repository, article_id: str) -> Claim:
    """Claim the next article from the queue, which hands them out in submission order."""
    (claim,) = await repository.claim(1, lease_seconds=60)
    assert str(claim.article.id) == article_id
    return claim


async def complete(
    repository: Repository, article_id: str, analysis: ArticleAnalysis | None = None
) -> None:
    claim = await claim_next(repository, article_id)
    await repository.save_content(claim, make_content(title=f"Title {article_id}"))
    await repository.complete(claim, analysis or make_analysis())


async def fail(repository: Repository, article_id: str, code: str = "fetch_failed") -> None:
    claim = await claim_next(repository, article_id)
    await repository.fail(claim, JobError(code=code, message="HTTP 404"))


# --- POST /batches ---------------------------------------------------------------


async def test_create_batch_persists_and_submits(
    client: httpx.AsyncClient, repository: Repository, processor: RecordingProcessor
) -> None:
    response = await client.post("/api/v1/batches", json={"urls": URLS})
    assert response.status_code == 202
    body = response.json()
    assert UUID(body["batch_id"]).version == 7
    assert body["status"] == "pending"
    assert body["total_urls"] == 3
    assert len(await article_ids(repository, body["batch_id"])) == 3
    assert processor.wakes == 1
    (claim, *_) = await repository.claim(10, lease_seconds=60)
    assert claim.article.url == URLS[0]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"urls": []},
        {"urls": ["not-a-url"]},
        {"urls": ["ftp://example.com/file"]},
        {
            "urls": [
                f"https://example.com/{i}" for i in range(get_settings().max_urls_per_batch + 1)
            ]
        },
        # Server-side request forgery: internal destinations are refused up front.
        {"urls": ["http://localhost/admin"]},
        {"urls": ["http://127.0.0.1/"]},
        {"urls": ["http://[::1]/"]},
        {"urls": ["http://10.0.0.5/"]},
        {"urls": ["http://169.254.169.254/latest/meta-data/"]},
        {"urls": ["http://metadata.google.internal/computeMetadata/v1/"]},
        {"urls": ["https://example.com:8443/a"]},
        {"urls": ["https://example.com/ok", "http://192.168.1.1/router"]},
    ],
)
async def test_create_batch_rejects_invalid_input(
    client: httpx.AsyncClient, processor: RecordingProcessor, payload: dict[str, object]
) -> None:
    assert (await client.post("/api/v1/batches", json=payload)).status_code == 422
    assert processor.wakes == 0


# --- GET /batches/{id} -----------------------------------------------------------


async def test_status_reflects_article_progress(
    client: httpx.AsyncClient, repository: Repository
) -> None:
    batch_id = await create_batch(client)
    first, second, _third = await article_ids(repository, batch_id)

    body = (await client.get(f"/api/v1/batches/{batch_id}")).json()
    assert body["status"] == "pending"
    assert (body["pending"], body["processing"], body["completed"], body["failed"]) == (3, 0, 0, 0)

    await complete(repository, first)
    await claim_next(repository, second)
    body = (await client.get(f"/api/v1/batches/{batch_id}")).json()
    assert body["status"] == "processing"
    assert (body["pending"], body["processing"], body["completed"], body["failed"]) == (1, 1, 1, 0)
    assert body["completed_at"] is None


async def test_status_completed_with_errors(
    client: httpx.AsyncClient, repository: Repository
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


@pytest.mark.parametrize("batch_id", ["batch_nope", str(uuid7())])
async def test_unknown_batch_returns_404(client: httpx.AsyncClient, batch_id: str) -> None:
    assert (await client.get(f"/api/v1/batches/{batch_id}")).status_code == 404
    assert (await client.get(f"/api/v1/batches/{batch_id}/articles")).status_code == 404


# --- GET /batches/{id}/articles --------------------------------------------------


async def test_articles_include_analysis_errors_and_pending(
    client: httpx.AsyncClient, repository: Repository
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
    client: httpx.AsyncClient, repository: Repository
) -> None:
    urls = [f"https://example.com/{i}" for i in range(5)]
    batch_id = await create_batch(client, urls)
    ids = await article_ids(repository, batch_id)
    await complete(repository, ids[0])
    await complete(repository, ids[1])

    page = (await client.get(f"/api/v1/batches/{batch_id}/articles?limit=2&offset=2")).json()
    assert [a["id"] for a in page["articles"]] == ids[2:4]
    assert page["pagination"] == {"total": 5, "limit": 2, "offset": 2, "next_offset": 4}

    last = (await client.get(f"/api/v1/batches/{batch_id}/articles?limit=2&offset=4")).json()
    assert last["pagination"]["next_offset"] is None

    done = (await client.get(f"/api/v1/batches/{batch_id}/articles?status=completed")).json()
    assert [a["id"] for a in done["articles"]] == [ids[0], ids[1]]
    assert done["pagination"]["total"] == 2

    bad = await client.get(f"/api/v1/batches/{batch_id}/articles?limit=500")
    assert bad.status_code == 422


# --- POST /articles/{id}/retry ---------------------------------------------------


async def test_retry_requeues_only_that_article_and_keeps_history(
    client: httpx.AsyncClient, repository: Repository, processor: RecordingProcessor
) -> None:
    batch_id = await create_batch(client)
    first, second, _third = await article_ids(repository, batch_id)
    await complete(repository, first)
    await fail(repository, second)
    processor.wakes = 0

    response = await client.post(f"/api/v1/articles/{second}/retry")
    assert response.status_code == 202
    body = response.json()
    assert body["id"] == second
    assert body["status"] == "pending"
    assert body["error"] is None
    assert body["attempt_count"] == 1  # kept, not reset
    assert body["batch_id"] == batch_id
    assert processor.wakes == 1

    listing = (await client.get(f"/api/v1/batches/{batch_id}/articles")).json()
    assert len(listing["articles"]) == 3  # no duplicate record
    status = (await client.get(f"/api/v1/batches/{batch_id}")).json()
    assert status["completed"] == 1 and status["pending"] == 2


async def test_retry_rejects_articles_that_have_not_failed(
    client: httpx.AsyncClient, repository: Repository, processor: RecordingProcessor
) -> None:
    batch_id = await create_batch(client)
    first, second, _ = await article_ids(repository, batch_id)
    await complete(repository, first)
    processor.wakes = 0

    assert (await client.post(f"/api/v1/articles/{first}/retry")).status_code == 409
    assert (await client.post(f"/api/v1/articles/{second}/retry")).status_code == 409
    assert (await client.post("/api/v1/articles/article_nope/retry")).status_code == 404
    assert (await client.post(f"/api/v1/articles/{uuid7()}/retry")).status_code == 404
    assert processor.wakes == 0
