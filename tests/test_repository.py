"""Storage behaviour, run against both the in-memory store and PostgreSQL."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tech_edge.domain import MAX_URL_LENGTH, ArticleStatus, BatchStatus, JobError, new_batch
from tech_edge.storage.postgres import PostgresRepository
from tech_edge.storage.repository import ArticleNotRetryableError, NotFoundError, Repository
from tests.helpers import make_analysis, make_content

pytestmark = pytest.mark.anyio


async def make_batch(repository: Repository, size: int) -> tuple[UUID, list[UUID]]:
    batch, articles = new_batch(
        [f"https://example.com/{i}" for i in range(size)], datetime.now(UTC)
    )
    await repository.create_batch(batch, articles)
    return batch.id, [a.id for a in articles]


async def batch_status(repository: Repository, batch_id: UUID) -> BatchStatus:
    batch = await repository.get_batch(batch_id)
    assert batch is not None
    return batch.status


async def finish(repository: Repository, article_id: UUID, *, ok: bool = True) -> None:
    await repository.start_attempt(article_id)
    if ok:
        await repository.complete(article_id, make_analysis())
    else:
        await repository.fail(article_id, JobError("fetch_failed", "HTTP 404"))


async def test_concurrent_completions_leave_a_correct_batch_status(
    repository: Repository,
) -> None:
    # Each completion recounts the batch. Without the batch row lock, two articles
    # finishing together could each miss the other and leave the batch "processing".
    batch_id, ids = await make_batch(repository, 20)
    await asyncio.gather(*(finish(repository, i, ok=n != 0) for n, i in enumerate(ids)))

    batch = await repository.get_batch(batch_id)
    assert batch is not None
    assert batch.status is BatchStatus.COMPLETED_WITH_ERRORS
    assert batch.completed_at is not None
    counts = await repository.count_by_status(batch_id)
    assert counts == {
        ArticleStatus.PENDING: 0,
        ArticleStatus.PROCESSING: 0,
        ArticleStatus.COMPLETED: 19,
        ArticleStatus.FAILED: 1,
    }


async def test_batch_status_follows_its_articles_through_a_retry(
    repository: Repository,
) -> None:
    batch_id, (first, second) = await make_batch(repository, 2)
    assert await batch_status(repository, batch_id) is BatchStatus.PENDING

    await repository.start_attempt(first)
    assert await batch_status(repository, batch_id) is BatchStatus.PROCESSING

    await repository.complete(first, make_analysis())
    await finish(repository, second, ok=False)
    assert await batch_status(repository, batch_id) is BatchStatus.COMPLETED_WITH_ERRORS

    retried = await repository.reset_for_retry(second)
    assert retried.status is ArticleStatus.PENDING and retried.attempts == 1
    batch = await repository.get_batch(batch_id)
    assert batch is not None
    assert batch.status is BatchStatus.PROCESSING and batch.completed_at is None

    await finish(repository, second)
    batch = await repository.get_batch(batch_id)
    assert batch is not None
    assert batch.status is BatchStatus.COMPLETED and batch.completed_at is not None
    article = await repository.get_article(second)
    assert article is not None and article.attempts == 2 and article.error is None


async def test_failure_is_stored_and_cleared_by_the_next_attempt(repository: Repository) -> None:
    _, (article_id,) = await make_batch(repository, 1)
    await finish(repository, article_id, ok=False)
    article = await repository.get_article(article_id)
    assert article is not None
    assert article.error == JobError("fetch_failed", "HTTP 404")

    await repository.reset_for_retry(article_id)
    started = await repository.start_attempt(article_id)
    assert started.error is None and started.status is ArticleStatus.PROCESSING


async def test_completing_again_replaces_the_analysis(repository: Repository) -> None:
    _, (article_id,) = await make_batch(repository, 1)
    await repository.start_attempt(article_id)
    await repository.complete(article_id, make_analysis(summary="First."))
    await repository.start_attempt(article_id)
    await repository.complete(article_id, make_analysis(summary="Second."))

    analyses = await repository.get_analyses([article_id])
    assert analyses[article_id].summary == "Second."
    assert analyses[article_id] == make_analysis(summary="Second.")


async def test_retry_rules(repository: Repository) -> None:
    _, (article_id,) = await make_batch(repository, 1)
    with pytest.raises(ArticleNotRetryableError):
        await repository.reset_for_retry(article_id)
    with pytest.raises(NotFoundError):
        await repository.reset_for_retry(UUID(int=0))
    with pytest.raises(NotFoundError):
        await repository.start_attempt(UUID(int=0))


async def test_unfinished_articles_are_found_for_resuming(repository: Repository) -> None:
    _, (done, failed, running, waiting) = await make_batch(repository, 4)
    await finish(repository, done)
    await finish(repository, failed, ok=False)
    await repository.start_attempt(running)
    assert await repository.list_unfinished_article_ids() == [running, waiting]


async def test_content_is_saved_with_the_article(repository: Repository) -> None:
    _, (article_id, other) = await make_batch(repository, 2)
    content = replace(make_content(text="Body text.", title="A title"), canonical_url="https://c/1")
    await repository.save_content(article_id, content)
    article = await repository.get_article(article_id)
    assert article is not None
    assert (article.title, article.canonical_url) == ("A title", "https://c/1")
    assert await repository.get_extracted_text(article_id) == "Body text."

    huge = replace(content, canonical_url="https://c/" + "x" * MAX_URL_LENGTH)
    await repository.save_content(other, huge)
    stored = await repository.get_article(other)
    assert stored is not None and stored.canonical_url is None


async def test_listing_pages_in_submission_order(repository: Repository) -> None:
    batch_id, ids = await make_batch(repository, 5)
    await finish(repository, ids[1])
    await finish(repository, ids[3])

    page, total = await repository.list_articles(batch_id, status=None, limit=2, offset=1)
    assert [a.id for a in page] == ids[1:3] and total == 5
    done, total = await repository.list_articles(
        batch_id, status=ArticleStatus.COMPLETED, limit=10, offset=0
    )
    assert [a.id for a in done] == [ids[1], ids[3]] and total == 2


# --- PostgreSQL only -------------------------------------------------------------


async def test_queries_use_the_indexes(postgres_engine: AsyncEngine) -> None:
    repository = PostgresRepository(postgres_engine)
    batch_id, _ = await make_batch(repository, 3)

    queries = {
        "ix_articles_batch_id_status": (
            f"SELECT status, count(*) FROM articles WHERE batch_id = '{batch_id}' GROUP BY status"
        ),
        "ix_articles_unfinished": (
            "SELECT id FROM articles WHERE status IN ('pending', 'processing') ORDER BY created_at"
        ),
        "ix_articles_url": "SELECT id FROM articles WHERE url = 'https://example.com/1'",
        "ix_articles_canonical_url": "SELECT id FROM articles WHERE canonical_url = 'https://c'",
        "uq_analyses_article_id": f"SELECT id FROM analyses WHERE article_id = '{batch_id}'",
    }
    async with postgres_engine.connect() as connection:
        # Tiny test tables are cheaper to scan; make the planner show what it would
        # use on a real-sized table.
        await connection.execute(text("SET enable_seqscan = off"))
        for index, query in queries.items():
            plan = "\n".join((await connection.execute(text(f"EXPLAIN {query}"))).scalars().all())
            assert index in plan, f"{index} not used:\n{plan}"
