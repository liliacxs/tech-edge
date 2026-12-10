from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from tech_edge.api.deps import get_processor
from tech_edge.main import app

URL = "/api/v1/batches"


class RecordingProcessor:
    def __init__(self) -> None:
        self.submitted: list[tuple[str, list[str]]] = []

    def submit(self, batch_id: str, urls: list[str]) -> None:
        self.submitted.append((batch_id, urls))


@pytest.fixture
def processor() -> Iterator[RecordingProcessor]:
    fake = RecordingProcessor()
    app.dependency_overrides[get_processor] = lambda: fake
    yield fake
    app.dependency_overrides.clear()


@pytest.fixture
def client(processor: RecordingProcessor) -> TestClient:
    return TestClient(app)


def test_create_batch_returns_202_and_submits_urls(
    client: TestClient, processor: RecordingProcessor
) -> None:
    urls = ["https://techcrunch.com/a", "http://www.theverge.com/b"]
    response = client.post(URL, json={"urls": urls})

    assert response.status_code == 202
    body = response.json()
    assert body["batch_id"].startswith("batch_")
    assert body["status"] == "pending"
    assert body["total_urls"] == 2
    assert "created_at" in body
    assert processor.submitted == [(body["batch_id"], urls)]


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
def test_create_batch_rejects_invalid_input(
    client: TestClient, processor: RecordingProcessor, payload: dict[str, object]
) -> None:
    assert client.post(URL, json=payload).status_code == 422
    assert processor.submitted == []
