# Tech Edge

Asynchronous service that accepts batches of article URLs, extracts and analyses each article with an LLM, and stores the results.

Status: early MVP. Batches are processed in the background and results can be read back through the API. Data is stored in PostgreSQL, which also serves as a durable job queue: work survives crashes and restarts, and any number of server processes can share it. Analysis uses an offline mock until an LLM provider adapter is added.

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

## Setup

Requires [uv](https://docs.astral.sh/uv/). uv installs Python 3.15 automatically.

```sh
uv sync
docker compose up -d          # PostgreSQL 18 on localhost:5432, plus a tech_edge_test database
uv run alembic upgrade head   # create or update the tables
uv run fastapi dev src/tech_edge/main.py --reload-dir src   # http://127.0.0.1:8000/docs
```

The database URL is `DATABASE_URL` in `.env`. Without it the server still starts, but keeps data in memory and logs a warning.

Pass the file path and `--reload-dir src` rather than running a bare `fastapi dev`. If the project sits in an iCloud-synced folder, macOS marks files inside `.venv` as hidden. Python then skips the editable-install `.pth` file and cannot import `tech_edge`. The flag changes also make the file watcher reload the server non-stop. Passing the path puts `src` on the import path directly, and `--reload-dir src` watches only the source code. Moving the project out of iCloud fixes the problem at its root.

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

Analysers implement one interface, so the pipeline never knows which one runs.

- **Mock** is the default, set by `ANALYSER=mock`. It uses keyword heuristics, needs no credentials, and prints each article's first 100 words to stdout.
- **LLM**, set by `ANALYSER=llm`, works with any provider. A provider adapter is one small class with a single `complete` method, written with that provider's own SDK and registered in `src/tech_edge/analysis/factory.py`. Prompting, JSON parsing, schema validation, retries and asking the model to fix a malformed reply are shared by all providers. No adapter exists yet.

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
| `POST /api/v1/batches` | Submit 1 to 100 URLs. Returns `202` with a batch ID. |
| `GET /api/v1/batches/{batch_id}` | Batch status and counts per article status. |
| `GET /api/v1/batches/{batch_id}/articles` | Articles with status, analysis or error. Takes `limit`, `offset` and `status`. |
| `POST /api/v1/articles/{article_id}/retry` | Requeue one failed article. Its record and attempt count are kept. Returns `409` if it has not failed. |

IDs are UUIDs (version 7, so they sort by creation time). An unknown or malformed ID returns `404`.

A batch is `completed_with_errors` when every article has finished, at least one failed and at least one succeeded.

`POST /api/v1/batches` accepts 1 to 100 `http`/`https` URLs.

```json
{ "urls": ["https://techcrunch.com/example-article-1"] }
```

Returns `202`:

```json
{ "batch_id": "019b0f3e-7a9c-7d21-9c4e-3f1a2b3c4d5e", "status": "pending", "total_urls": 1, "created_at": "2026-12-10T12:00:00Z" }
```

Invalid input returns `422`.
