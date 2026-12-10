# Tech Edge

Asynchronous service that accepts batches of article URLs, extracts and analyses each article with an LLM, and stores the results.

Status: early MVP. `POST /api/v1/batches` validates input, returns `202 Accepted` and processes the URLs in the background. Nothing is saved to a database yet, and the LLM step only prints a preview.

## Processing pipeline

Each URL runs through its own pipeline, so one failure never affects the rest of the batch.

1. **Fetch** the page with httpx. A global limit and a per-host limit bound concurrency. Each attempt has connect, read and overall timeouts, and the response size is capped.
2. **Extract** the title, article text, canonical URL and publication date with [trafilatura](https://trafilatura.readthedocs.io/). Navigation, ads, comments and tables are dropped. Text is cut to a maximum length before analysis.
3. **Analyse.** For now this prints the title and first 100 words to stdout.
4. **Persist.** Not built yet.

Timeouts, connection errors, `408`, `425`, `429` and `5xx` responses are retried up to 3 attempts in total. Retries use exponential backoff with jitter and honour `Retry-After`. Other failures are recorded at once with an error code:

| Code | Meaning |
|---|---|
| `fetch_transient` | Still failing after all retries. |
| `fetch_failed` | Permanent HTTP error such as `404`, or too many redirects. |
| `access_denied` | `401`, `402`, `403` or `451`, usually a login wall or paywall. |
| `unsupported_content_type` | Not an HTML page, for example a PDF. |
| `response_too_large` | Body larger than the size limit. |
| `extraction_failed` | No readable article found, or too little text. |
| `internal_error` | Unexpected bug, logged with a traceback. |

All limits are set through environment variables or a `.env` file, named after the settings in capitals, such as `MAX_FETCH_ATTEMPTS`. See `src/tech_edge/config.py`.

Jobs run as tasks inside the API process. On shutdown, running batches get a short grace period before being cancelled, and a crash or restart loses in-flight work. A database-backed job queue will fix that.

## Setup

Requires [uv](https://docs.astral.sh/uv/). uv installs Python 3.15 automatically.

```sh
uv sync
uv run fastapi dev src/tech_edge/main.py --reload-dir src   # http://127.0.0.1:8000/docs
```

Pass the file path and `--reload-dir src` rather than running a bare `fastapi dev`. If the project sits in an iCloud-synced folder, macOS marks files inside `.venv` as hidden. Python then skips the editable-install `.pth` file and cannot import `tech_edge`. The flag changes also make the file watcher reload the server non-stop. Passing the path puts `src` on the import path directly, and `--reload-dir src` watches only the source code. Moving the project out of iCloud fixes the problem at its root.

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
