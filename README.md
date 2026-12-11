# Tech Edge

Asynchronous service that accepts batches of article URLs, extracts and analyses each article with an LLM, and stores the results.

Status: early MVP. Batches are processed in the background and results can be read back through the API. Storage is an in-memory placeholder until the database integration exists, so data is lost on restart. Analysis uses an offline mock until an LLM provider adapter is added.

## Processing pipeline

Each URL runs through its own pipeline, so one failure never affects the rest of the batch.

1. **Fetch** the page with httpx. A global limit and a per-host limit bound concurrency. Each attempt has connect, read and overall timeouts, and the response size is capped.
2. **Extract** the title, article text, canonical URL and publication date with [trafilatura](https://trafilatura.readthedocs.io/). Navigation, ads, comments and tables are dropped. Text is cut to a maximum length before analysis.
3. **Save the content.** The extracted content is stored apart from the analysis.
4. **Analyse** with the configured analyser, and validate the result against the `ArticleAnalysis` schema.
5. **Save the analysis** and mark the article completed.

Timeouts, connection errors, `408`, `425`, `429` and `5xx` responses are retried up to 3 attempts in total. Retries use exponential backoff with jitter and honour `Retry-After`. Other failures are recorded at once with an error code:

| Code | Meaning |
|---|---|
| `fetch_transient` | Still failing after all retries. |
| `fetch_failed` | Permanent HTTP error such as `404`, or too many redirects. |
| `access_denied` | `401`, `402`, `403` or `451`, usually a login wall or paywall. |
| `unsupported_content_type` | Not an HTML page, for example a PDF. |
| `response_too_large` | Body larger than the size limit. |
| `extraction_failed` | No readable article found, or too little text. |
| `analysis_failed` | The analyser's output was still invalid after asking it to correct itself. |
| `analysis_provider_unavailable` | The LLM provider kept failing after retries. |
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

## Concurrency

Each pipeline stage uses the kind of concurrency that suits its work.

| Stage | Work | Concurrency | Limit |
|---|---|---|---|
| Fetch | Network I/O | asyncio tasks on the event loop | `MAX_CONCURRENT_FETCHES`, and `MAX_CONCURRENT_FETCHES_PER_HOST` per site |
| Extract | CPU-bound parsing | Worker pool, separate from the event loop | `EXTRACTION_WORKERS`, one per CPU by default |
| Analyse | Network I/O to an LLM | asyncio tasks on the event loop | `MAX_CONCURRENT_ANALYSES` |

The GIL stops ordinary threads from parsing in parallel. Measured on a 12-core machine, extracting 32 copies of a large Wikipedia page took 10.6s on one thread, 12.3s on 8 threads and 2.3s on 8 processes. The pool therefore uses processes on a normal Python build. On the free-threaded build (`python3.15t`) threads do run in parallel, 3.1 times faster in the same test, so `EXTRACTION_EXECUTOR=auto` uses threads there. If a page crashes a worker process, the pool restarts and only that page fails.

Run a single server process for now. With storage in memory, each extra worker process would have its own separate data.

## Analysis

Analysers implement one interface, so the pipeline never knows which one runs.

- **Mock** is the default, set by `ANALYSER=mock`. It uses keyword heuristics, needs no credentials, and prints each article's first 100 words to stdout.
- **LLM**, set by `ANALYSER=llm`, works with any provider. A provider adapter is one small class with a single `complete` method, written with that provider's own SDK and registered in `src/tech_edge/analysis/factory.py`. Prompting, JSON parsing, schema validation, retries and asking the model to fix a malformed reply are shared by all providers. No adapter exists yet.

The analysis contract is in `src/tech_edge/analysis/models.py`.

## Storage

`src/tech_edge/storage/repository.py` defines the storage interface. `InMemoryRepository` is a placeholder that keeps everything in process memory. A database implementation replaces it by implementing the same methods and changing one line in `src/tech_edge/main.py`.

## API

Interactive docs are at `/docs` while the server runs.

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/batches` | Submit 1 to 100 URLs. Returns `202` with a batch ID. |
| `GET /api/v1/batches/{batch_id}` | Batch status and counts per article status. |
| `GET /api/v1/batches/{batch_id}/articles` | Articles with status, analysis or error. Takes `limit`, `offset` and `status`. |
| `POST /api/v1/articles/{article_id}/retry` | Requeue one failed article. Returns `409` if it has not failed. |

A batch is `completed_with_errors` when every article has finished, at least one failed and at least one succeeded.

`POST /api/v1/batches` accepts 1 to 100 `http`/`https` URLs.

```json
{ "urls": ["https://techcrunch.com/example-article-1"] }
```

Returns `202`:

```json
{ "batch_id": "batch_0193…", "status": "pending", "total_urls": 1, "created_at": "2026-12-10T12:00:00Z" }
```

Invalid input returns `422`.
