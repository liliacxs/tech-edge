import pytest
from fastapi.testclient import TestClient

from tech_edge.main import app

client = TestClient(app)
URL = "/api/v1/batches"


def test_create_batch_returns_202() -> None:
    urls = ["https://techcrunch.com/a", "http://www.theverge.com/b"]
    response = client.post(URL, json={"urls": urls})

    assert response.status_code == 202
    body = response.json()
    assert body["batch_id"].startswith("batch_")
    assert body["status"] == "pending"
    assert body["total_urls"] == 2
    assert "created_at" in body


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
def test_create_batch_rejects_invalid_input(payload: dict[str, object]) -> None:
    assert client.post(URL, json=payload).status_code == 422
