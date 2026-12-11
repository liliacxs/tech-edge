"""Storage behaviour, run against both the in-memory store and PostgreSQL."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tech_edge.domain import (
    MAX_URL_LENGTH,
    ArticleStatus,
    BatchStatus,
    Claim,
    JobError,
    new_batch,
)
from tech_edge.storage.postgres import PostgresRepository
from tech_edge.storage.repository import (
    ArticleNotRetryableError,
    LeaseLostError,
    NotFoundError,
    Repository,
)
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


async def claim_one(repository: Repository, lease_seconds: float = 60) -> Claim:
    (claim,) = await repository.claim(1, lease_seconds)
    return claim


async def finish(repository: Repository, *, ok: bool = True) -> UUID:
    """Claim the next article and complete or fail it."""
    claim = await claim_one(repository)
    if ok:
        await repository.complete(claim, make_analysis())
    else:
        await repository.fail(claim, JobError("fetch_failed", "HTTP 404"))
    return claim.article.id


# --- batch status ----------------------------------------------------------------


async def test_concurrent_workers_leave_a_correct_batch_status(repository: Repository) -> None:
    # Every status change recounts the batch. Without the batch row lock, two articles
    # finishing together could each miss the other and leave the batch "processing".
    batch_id, _ = await make_batch(repository, 20)
    finished = await asyncio.gather(*(finish(repository, ok=n != 0) for n in range(20)))
    assert len(set(finished)) == 20  # every worker got a different article

    batch = await repository.get_batch(batch_id)
    assert batch is not None
    assert batch.status is BatchStatus.COMPLETED_WITH_ERRORS
    assert batch.completed_at is not None
    assert await repository.count_by_status(batch_id) == {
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

    claim = await claim_one(repository)
    assert claim.article.id == first
    assert await batch_status(repository, batch_id) is BatchStatus.PROCESSING

    await repository.complete(claim, make_analysis())
    await finish(repository, ok=False)
    assert await batch_status(repository, batch_id) is BatchStatus.COMPLETED_WITH_ERRORS

    retried = await repository.reset_for_retry(second)
    assert retried.status is ArticleStatus.PENDING and retried.attempts == 1
    batch = await repository.get_batch(batch_id)
    assert batch is not None
    assert batch.status is BatchStatus.PROCESSING and batch.completed_at is None

    assert await finish(repository) == second
    batch = await repository.get_batch(batch_id)
    assert batch is not None
    assert batch.status is BatchStatus.COMPLETED and batch.completed_at is not None
    article = await repository.get_article(second)
    assert article is not None and article.attempts == 2 and article.error is None


# --- job queue -------------------------------------------------------------------


async def test_claims_are_oldest_first_and_count_as_attempts(repository: Repository) -> None:
    _, ids = await make_batch(repository, 3)
    claims = await repository.claim(2, lease_seconds=60)
    assert [c.article.id for c in claims] == ids[:2]
    assert all(c.article.status is ArticleStatus.PROCESSING for c in claims)
    assert all(c.article.attempts == 1 for c in claims)
    assert len({c.token for c in claims}) == 2

    (last,) = await repository.claim(5, lease_seconds=60)
    assert last.article.id == ids[2]
    assert await repository.claim(5, lease_seconds=60) == []  # all leased


async def test_concurrent_claimers_never_share_an_article(repository: Repository) -> None:
    await make_batch(repository, 12)
    await make_batch(repository, 12)
    results = await asyncio.gather(*(repository.claim(5, lease_seconds=60) for _ in range(6)))
    claimed = [c.article.id for claims in results for c in claims]
    assert len(claimed) == len(set(claimed))
    # Contention may leave some claimers short, but every article is claimable once.
    leftovers = await repository.claim(100, lease_seconds=60)
    assert len(claimed) + len(leftovers) == 24


async def test_an_expired_lease_is_claimed_again(repository: Repository) -> None:
    _, (article_id,) = await make_batch(repository, 1)
    stale = await claim_one(repository, lease_seconds=0)  # its worker "crashed"
    await asyncio.sleep(0.01)

    fresh = await claim_one(repository)
    assert fresh.article.id == article_id
    assert fresh.token != stale.token
    assert fresh.article.attempts == 2


async def test_a_worker_that_lost_its_lease_cannot_write(repository: Repository) -> None:
    _, (article_id,) = await make_batch(repository, 1)
    stale = await claim_one(repository, lease_seconds=0)
    await asyncio.sleep(0.01)
    fresh = await claim_one(repository)

    with pytest.raises(LeaseLostError):
        await repository.save_content(stale, make_content(title="Stale"))
    with pytest.raises(LeaseLostError):
        await repository.complete(stale, make_analysis(summary="Stale."))
    with pytest.raises(LeaseLostError):
        await repository.fail(stale, JobError("fetch_failed", "stale"))
    assert await repository.extend_leases([stale, fresh], 60) == {article_id}

    await repository.save_content(fresh, make_content(title="Fresh"))
    await repository.complete(fresh, make_analysis(summary="Fresh."))
    article = await repository.get_article(article_id)
    assert article is not None
    assert (article.status, article.title, article.error) == (
        ArticleStatus.COMPLETED,
        "Fresh",
        None,
    )
    assert (await repository.get_analyses([article_id]))[article_id].summary == "Fresh."

    # A finished article's lease is gone, so even its own worker cannot write again.
    with pytest.raises(LeaseLostError):
        await repository.fail(fresh, JobError("fetch_failed", "late"))


async def test_leases_can_be_extended_while_held(repository: Repository) -> None:
    await make_batch(repository, 1)
    claim = await claim_one(repository, lease_seconds=0.05)
    assert await repository.extend_leases([claim], 60) == {claim.article.id}
    await asyncio.sleep(0.1)  # past the original expiry
    assert await repository.claim(1, lease_seconds=60) == []


async def test_release_hands_the_article_back(repository: Repository) -> None:
    batch_id, (article_id,) = await make_batch(repository, 1)
    claim = await claim_one(repository)
    await repository.release(claim)
    article = await repository.get_article(article_id)
    assert article is not None and article.status is ArticleStatus.PENDING
    assert await batch_status(repository, batch_id) is BatchStatus.PENDING

    again = await claim_one(repository)
    assert again.article.id == article_id and again.article.attempts == 2
    await repository.release(claim)  # stale: ignored
    still = await repository.get_article(article_id)
    assert still is not None and still.status is ArticleStatus.PROCESSING


async def test_failure_is_stored_and_cleared_by_the_next_attempt(repository: Repository) -> None:
    _, (article_id,) = await make_batch(repository, 1)
    await finish(repository, ok=False)
    article = await repository.get_article(article_id)
    assert article is not None
    assert article.error == JobError("fetch_failed", "HTTP 404")

    await repository.reset_for_retry(article_id)
    claim = await claim_one(repository)
    assert claim.article.error is None and claim.article.status is ArticleStatus.PROCESSING


async def test_retry_rules(repository: Repository) -> None:
    _, (article_id,) = await make_batch(repository, 1)
    with pytest.raises(ArticleNotRetryableError):
        await repository.reset_for_retry(article_id)
    with pytest.raises(NotFoundError):
        await repository.reset_for_retry(UUID(int=0))


async def test_content_is_saved_with_the_article(repository: Repository) -> None:
    _, (first, second) = await make_batch(repository, 2)
    claim, other = await repository.claim(2, lease_seconds=60)
    content = replace(make_content(text="Body text.", title="A title"), canonical_url="https://c/1")
    await repository.save_content(claim, content)
    article = await repository.get_article(first)
    assert article is not None
    assert (article.title, article.canonical_url) == ("A title", "https://c/1")
    assert await repository.get_extracted_text(first) == "Body text."

    huge = replace(content, canonical_url="https://c/" + "x" * MAX_URL_LENGTH)
    await repository.save_content(other, huge)
    stored = await repository.get_article(second)
    assert stored is not None and stored.canonical_url is None


async def test_listing_pages_in_submission_order(repository: Repository) -> None:
    batch_id, ids = await make_batch(repository, 5)
    await finish(repository)
    await finish(repository)

    page, total = await repository.list_articles(batch_id, status=None, limit=2, offset=1)
    assert [a.id for a in page] == ids[1:3] and total == 5
    done, total = await repository.list_articles(
        batch_id, status=ArticleStatus.COMPLETED, limit=10, offset=0
    )
    assert [a.id for a in done] == ids[:2] and total == 2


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
