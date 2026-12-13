# Tech Edge

Asynchronous service that accepts batches of article URLs, extracts and analyses each article with an LLM, and stores the results.

Status: early MVP. Batches are processed in the background and results can be read back through the API. Data is stored in PostgreSQL, which also serves as a durable job queue: work survives crashes and restarts, and any number of server processes can share it. Analysis uses Claude when an API key is configured, and an offline mock otherwise, so everything works without any key.

## Processing pipeline

Each URL runs through its own pipeline, so one failure never affects the rest of the batch.

1. **Fetch** the page with httpx. A global limit and a per-host limit bound concurrency. Each attempt has connect, read and overall timeouts, and the response size is capped. Redirects are followed one hop at a time, and every hop passes the SSRF checks below.
2. **Extract** the title, article text, canonical URL and publication date with [trafilatura](https://trafilatura.readthedocs.io/). Navigation, ads, comments and tables are dropped. Text is cut to a maximum length before analysis.
3. **Save the content.** The extracted content is stored apart from the analysis.
4. **Analyse** with the configured analyser, and validate the result against the `ArticleAnalysis` schema.
5. **Save the analysis** and mark the article completed.

The whole pipeline for one article, retries included, is also bounded by `ARTICLE_TIMEOUT_SECONDS` (10 minutes), so no article can hold a worker forever.

Timeouts, connection errors, temporary DNS failures, `408`, `425`, `429` and `5xx` responses are retried up to 3 attempts in total. Retries use exponential backoff with jitter and honour `Retry-After`. Other failures are recorded at once with an error code:

| Code | Meaning |
|---|---|
| `fetch_transient` | Still failing after all retries. |
| `fetch_failed` | Permanent HTTP error such as `404`, or too many redirects. |
| `dns_not_found` | The host name does not exist. |
| `blocked_destination` | The URL, a redirect, or the host's DNS answer points at an internal address or a disallowed port. |
| `access_denied` | `401`, `402`, `403` or `451`, usually a login wall or paywall. |
| `unsupported_content_type` | Not an HTML page, for example a PDF. |
| `response_too_large` | Body larger than the size limit. |
| `extraction_failed` | No readable article found, or too little text. |
| `analysis_failed` | The analyser's output was still invalid after asking it to correct itself. |
| `analysis_provider_unavailable` | The LLM provider kept failing after retries. |
| `article_timeout` | The article's whole pipeline ran past `ARTICLE_TIMEOUT_SECONDS`. |
| `internal_error` | Unexpected bug, logged with a traceback. |

All limits are set through environment variables or a `.env` file, named after the settings in capitals, such as `MAX_FETCH_ATTEMPTS`. See `src/tech_edge/config.py`.

## Job queue

Articles in the database are the queue, so a job exists as soon as its batch is accepted. Each server process runs a worker that claims up to `MAX_ARTICLES_IN_FLIGHT` articles at a time.

- **Claiming** uses `SELECT … FOR UPDATE SKIP LOCKED`, so workers in any number of processes never receive the same article and never wait on each other.
- **Leases.** A claim is a lease of `LEASE_SECONDS` with a random token. The worker extends it every third of that time while it works. If the worker crashes, the lease expires and another worker claims the article again. Each claim counts as an attempt.
- **Fencing.** Saving content, the analysis or a failure requires the current lease token, all in one transaction with the status change. A worker that lost its lease, for example after a long pause, cannot overwrite the newer worker's result: its write is refused and it drops its work. Its heartbeat also notices the lost lease and stops the work early.
- **Shutdown.** Running articles get `SHUTDOWN_GRACE_SECONDS` to finish. The rest are handed back as pending at once, rather than waiting for their leases to expire.
- **Waking.** A new batch or a retry wakes the local worker immediately. Other processes find the work at their next poll, every `QUEUE_POLL_SECONDS`.

## SSRF protection

Clients choose what this service fetches, so it refuses to reach anything internal. Code: `src/tech_edge/processing/network_guard.py`.

- **Addresses.** Only globally routable unicast addresses are allowed. Loopback, private ranges, link-local (including `169.254.169.254`, the AWS, Azure and GCP metadata address), carrier-grade NAT (including Alibaba Cloud's metadata address), unique-local IPv6 (including `fd00:ec2::254`), multicast and reserved ranges are refused. So are IPv6 forms that embed one of those IPv4 addresses (mapped, 6to4, Teredo, NAT64).
- **Names and ports.** `localhost`, `*.local`, `*.internal`, `metadata.google.internal` and similar names are refused. Only ports in `ALLOWED_PORTS` (80 and 443) and the `http` and `https` schemes are allowed.
- **At submission**, URLs with an internal host, IP literal or disallowed port are rejected with `422`. The URL parser also turns disguised forms such as `http://2130706433/` into `127.0.0.1`.
- **On every connection**, the host name is resolved by the service itself. Every address returned is checked, and the socket connects to the exact address that was checked. A name that answers differently on a second lookup (DNS rebinding) cannot slip through, because there is no second lookup. A name with any internal address is refused outright. TLS still verifies the certificate against the original host name.
- **Redirects** are followed by the fetcher, not httpx. Every target is checked before it is requested, and its connection goes through the same address checks.
- **Proxies.** Environment proxy settings are ignored, because a proxy would choose the destination address itself.

## Run with Docker Compose

Requires Docker with Compose. Nothing else: no Python, no API keys.

```sh
cp .env.example .env          # optional: adjust settings, or add LLM_API_KEY
docker compose up --build     # http://127.0.0.1:8000/docs
```

Compose starts PostgreSQL, applies the migrations with a one-off `migrate` service, and then starts the app once the database is ready. The app reports ready at `/health`. Data lives in the `tech-edge-pgdata` volume, so it survives `docker compose down`. Only `docker compose down --volumes` deletes it. Ports are bound to `127.0.0.1`. Override `APP_PORT`, `POSTGRES_PORT` and the `POSTGRES_*` credentials in your shell or in `.env`.

## Development setup

Requires [uv](https://docs.astral.sh/uv/). uv installs Python 3.15 automatically.

```sh
uv sync
docker compose up -d db       # PostgreSQL 18 on localhost:5432, plus a tech_edge_test database
uv run alembic upgrade head   # create or update the tables
uv run fastapi dev src/tech_edge/main.py --reload-dir src   # http://127.0.0.1:8000/docs
```

The server needs `DATABASE_URL` (see `.env.example`) and refuses to start without it, so records always persist.

Pass the file path and `--reload-dir src` rather than running a bare `fastapi dev`. If the project sits in an iCloud-synced folder, macOS marks files inside `.venv` as hidden. Python then skips the editable-install `.pth` file and cannot import `tech_edge`. The flag changes also make the file watcher reload the server non-stop. Passing the path puts `src` on the import path directly, and `--reload-dir src` watches only the source code. Moving the project out of iCloud fixes the problem at its root.

## Configuration

Every setting, external services included, comes from environment variables or `.env`. `.env.example` lists them all with their defaults. Real environment variables win over `.env`.

| Service | Settings |
|---|---|
| API access | `API_KEY`, `REQUIRE_API_KEY` |
| PostgreSQL | `DATABASE_URL`, `DATABASE_POOL_SIZE` (Compose: `POSTGRES_*`) |
| LLM provider | `ANALYSER`, `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL`, `LLM_TIMEOUT_SECONDS` |
| Websites fetched | `USER_AGENT`, timeouts, size limits, `ALLOWED_PORTS` |

## Checks

```sh
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests migrations
uv run alembic check   # the migrations match the table definitions
```

Tests run every storage test twice, against memory and against PostgreSQL. The Postgres run uses `TEST_DATABASE_URL`, or `DATABASE_URL` with `_test` added to the database name. It is skipped if that database is unreachable. It builds the schema with the real migrations and empties the tables before each test.

## Concurrency

Each pipeline stage uses the kind of concurrency that suits its work.

| Stage | Work | Concurrency | Limit |
|---|---|---|---|
| Fetch | Network I/O | asyncio tasks on the event loop | `MAX_CONCURRENT_FETCHES`, and `MAX_CONCURRENT_FETCHES_PER_HOST` per site |
| Extract | CPU-bound parsing | Worker pool, separate from the event loop | `EXTRACTION_WORKERS`, one per CPU by default |
| Analyse | Network I/O to an LLM | asyncio tasks on the event loop | `MAX_CONCURRENT_ANALYSES` |

The GIL stops ordinary threads from parsing in parallel. Measured on a 12-core machine, extracting 32 copies of a large Wikipedia page took 10.6s on one thread, 12.3s on 8 threads and 2.3s on 8 processes. The pool therefore uses processes on a normal Python build. On the free-threaded build (`python3.15t`) threads do run in parallel, 3.1 times faster in the same test, so `EXTRACTION_EXECUTOR=auto` uses threads there. If a page crashes a worker process, the pool restarts and only that page fails.

Several server processes, or machines, can share one database. Each runs its own worker and its own extraction pool, so size `EXTRACTION_WORKERS` for the machine and `MAX_ARTICLES_IN_FLIGHT` for the share of work each process should hold.

## Analysis

The analyser is chosen at startup and logged as `analyser: …`:

| `ANALYSER` | `LLM_API_KEY` | Uses |
|---|---|---|
| `auto` (default) | set | The LLM provider in `LLM_PROVIDER` |
| `auto` (default) | empty | The offline mock |
| `mock` | any | The offline mock |
| `llm` | required | The LLM provider. Startup fails without a key. |

**Mock.** Keyword heuristics produce a full, schema-valid analysis with no network access or credentials. It also prints each article's first 100 words to stdout.

**Claude** (`LLM_PROVIDER=anthropic`, the default) uses Anthropic's official Python SDK.

- **Key.** Create an API key in the Claude Console (https://platform.claude.com) and set `LLM_API_KEY`.
- **Model.** `LLM_MODEL` defaults to `claude-opus-5-5`. Effort is `medium`, enough for summarising and classifying news.
- **Reply format.** Replies are constrained to the analysis JSON schema with structured outputs.
- **Refusals.** If Claude declines an article on safety grounds, the API retries it on a fallback model it picks.
- **Errors.** Rate limits, overload and network errors are retried with backoff. Bad keys, unknown models and refusals fail the article as `analysis_failed`, with the provider's request ID in the message.

**Adding a provider.** Prompting, schema validation, retries and asking the model to fix a malformed reply are shared, so a provider is one small class:

1. Create `src/tech_edge/analysis/providers/<name>.py` with a class that has a `name` property, an async `complete(system=, messages=, schema=)` returning the reply text, and a `from_settings(settings)` constructor. Use the provider's own SDK. Pass `schema` to its structured-output feature if it has one. Raise `LLMProviderError` for transient failures and `AnalysisError` for permanent ones, and do not retry inside the adapter. `providers/anthropic.py` is the example.
2. Register it in `LLM_PROVIDERS` in `src/tech_edge/analysis/factory.py`.
3. Set `LLM_PROVIDER=<name>`, `LLM_API_KEY` and, if needed, `LLM_MODEL`.

The analysis contract is in `src/tech_edge/analysis/models.py`.

## Storage

PostgreSQL 18, through SQLAlchemy 2 (async) and asyncpg. Tables are defined in `src/tech_edge/storage/tables.py` and created by Alembic migrations in `migrations/`. `src/tech_edge/storage/repository.py` defines the storage interface, which `PostgresRepository` and the in-memory `InMemoryRepository` both implement.

| Table | Holds |
|---|---|
| `batches` | One row per submitted batch: its status, URL count, and when it finished. |
| `articles` | One row per URL: status, attempt count, last error, and the extracted title, canonical URL and text. |
| `analyses` | The LLM analysis, at most one per article. A retry replaces it. |

| Index | Used for |
|---|---|
| `ix_articles_batch_id_status` | Batch progress counts and article listings, with or without a status filter. It also covers the `batch_id` foreign key, which Postgres does not index on its own. |
| `ix_articles_unfinished` | Finding pending and processing articles at startup. It is partial, so it holds only unfinished rows and stays small. |
| `ix_articles_url`, `ix_articles_canonical_url` | Looking articles up by submitted or canonical URL. |
| `uq_analyses_article_id` | Loading analyses for a page of articles, and enforcing one analysis per article. |

A batch's status is stored on its row. Every change to an article's status locks the batch row, updates the article and recounts the batch in one transaction, so the stored status stays correct when several articles finish at once.

`lease_token` and `lease_expires_at` on `articles` implement the job queue (see Job queue). The claim query uses `ix_articles_unfinished`, and lease updates go by primary key.

To change the schema, edit `tables.py`, then run `uv run alembic revision --autogenerate -m "what changed"`. Review the generated file and apply it with `uv run alembic upgrade head`.

## API

Interactive docs are at `/docs` while the server runs.

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/batches` | Submit 1 to `MAX_URLS_PER_BATCH` URLs (default 10). Returns `202` with a batch ID. |
| `GET /api/v1/batches/{batch_id}` | Batch status and counts per article status. |
| `GET /api/v1/batches/{batch_id}/articles` | Articles with status, analysis or error. Takes `limit`, `offset` and `status`. |
| `POST /api/v1/articles/{article_id}/retry` | Requeue one failed article. Its record and attempt count are kept. Returns `409` if it has not failed. |
| `GET /health` | `200` when the app and database are up, else `503`. |

### Authentication

When `API_KEY` is set, every `/api/v1` request must send it in the `X-API-Key` header. A missing or wrong key gets `401`. `/health` and `/docs` stay public; in `/docs`, use **Authorize** to enter the key.

```sh
curl -H "X-API-Key: $API_KEY" http://127.0.0.1:8000/api/v1/batches/<batch_id>
```

- The key is compared in constant time (`secrets.compare_digest`), so response timing reveals nothing about it.
- It must be at least 16 characters. Generate one with `openssl rand -hex 32`.
- With `API_KEY` empty the check is off, for local development, and startup logs a warning. `REQUIRE_API_KEY=true` makes startup fail without a key instead, so a deployment can never be left open by a missing secret. Set it in production.
- Code: `src/tech_edge/api/auth.py`, applied to the whole `/api/v1` router.

IDs are UUIDs (version 7, so they sort by creation time). An unknown or malformed ID returns `404`.

A batch is `completed_with_errors` when every article has finished, at least one failed and at least one succeeded.

`POST /api/v1/batches` accepts 1 to `MAX_URLS_PER_BATCH` (default 10) `http`/`https` URLs.

```json
{ "urls": ["https://techcrunch.com/example-article-1"] }
```

Returns `202`:

```json
{ "batch_id": "019b0f3e-7a9c-7d21-9c4e-3f1a2b3c4d5e", "status": "pending", "total_urls": 1, "created_at": "2026-12-10T12:00:00Z" }
```

Every endpoint returns at once. Processing happens in the background, and clients poll for progress.

### Errors

Every error, whatever its status, has the same shape. `code` is stable for programs to check, and `message` is for people. `details` lists each invalid field when a request fails validation, and is `null` otherwise.

```json
{ "error": { "code": "validation_error", "message": "The request is invalid.",
             "details": [{ "field": "body.urls.0", "message": "Input should be a valid URL" }] } }
```

| Status | `code` |
|---|---|
| 401 | `unauthorized` |
| 404 | `not_found` |
| 405 | `method_not_allowed` |
| 409 | `conflict` |
| 422 | `validation_error` |
| 500 | `internal_error`. Details stay in the server log, not the response. |
| 503 | `service_unavailable` |

An article's own `error` field in responses uses the same `code` and `message` pair, with the codes listed under Processing pipeline.

## Logging

Logs go to stdout with a timestamp, level and logger name, at `LOG_LEVEL` (default `INFO`). Every article failure is one line with the error code, the message, and the article, batch, attempt and URL it concerns. Unexpected errors include a traceback.

```
2026-12-11T16:42:21+0000 WARNING tech_edge.processing.processor: failed after 0.3s [fetch_failed] HTTP 404: article=01a265fb-… batch=01a265fb-… attempt=1 url=https://example.com/missing
```

Retries, lease losses and completions are logged the same way. Errors from the LLM provider include its request ID. An unexpected error in an API request is logged with the method, path and traceback.
