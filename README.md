# Tech Edge

Asynchronous service that accepts batches of article URLs, extracts and analyses each article with an LLM, and stores the results.

Status: skeleton. `POST /api/v1/batches` validates input and returns `202 Accepted`, but nothing is persisted or processed yet.

## Setup

Requires [uv](https://docs.astral.sh/uv/). uv installs Python 3.15 automatically.

```sh
uv sync
uv run fastapi dev        # http://127.0.0.1:8000/docs
```

## Checks

```sh
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
```

## API

`POST /api/v1/batches` accepts 1 to 100 `http`/`https` URLs.

```json
{ "urls": ["https://techcrunch.com/example-article-1"] }
```

Returns `202`:

```json
{ "batch_id": "batch_0193…", "status": "pending", "total_urls": 1, "created_at": "2026-12-10T12:00:00Z" }
```

Invalid input returns `422`.
