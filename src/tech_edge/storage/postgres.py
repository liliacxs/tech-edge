"""PostgreSQL storage (SQLAlchemy async with the asyncpg driver), and the job queue.

Articles are the queue. Workers claim them with ``FOR UPDATE SKIP LOCKED``, so any
number of workers, in any number of processes, can claim at once without waiting for
each other or receiving the same article. A claim is a lease with a random token and
an expiry that the worker keeps extending while it works. If the worker dies, the
lease expires and another worker claims the article. Writes of results require the
current token, so a worker that lost its lease cannot overwrite newer results.

Status changes lock the article's batch row before touching the article, then
recount the batch, all in one transaction. The stored batch status therefore always
matches its articles, even when several finish at once. Every transaction takes
batch locks before article locks, and several batch locks in id order, so these
transactions cannot deadlock each other.
"""

import uuid
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, insert, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.domain import (
    MAX_URL_LENGTH,
    Article,
    ArticleStatus,
    Batch,
    Claim,
    JobError,
    next_batch_state,
)
from tech_edge.processing.extractor import ExtractedArticle
from tech_edge.storage.repository import ArticleNotRetryableError, LeaseLostError, NotFoundError
from tech_edge.storage.tables import AnalysisRow, ArticleRow, BatchRow

NO_LEASE: dict[str, Any] = {"lease_token": None, "lease_expires_at": None}


def create_engine(url: str, *, pool_size: int) -> AsyncEngine:
    # pre_ping replaces connections the server has dropped (restart, idle timeout).
    return create_async_engine(url, pool_size=pool_size, pool_pre_ping=True)


async def check_database(engine: AsyncEngine) -> None:
    """Fail fast at startup if the database is unreachable or not migrated."""
    async with engine.connect() as connection:
        try:
            await connection.execute(select(ArticleRow.lease_token).limit(0))
        except ProgrammingError as exc:
            raise RuntimeError(
                "the database schema is missing or out of date; run: uv run alembic upgrade head"
            ) from exc


def _batch(row: BatchRow) -> Batch:
    return Batch(
        id=row.id,
        created_at=row.created_at,
        total_urls=row.total_urls,
        status=row.status,
        completed_at=row.completed_at,
    )


def _article(row: ArticleRow) -> Article:
    error = (
        JobError(code=row.error_code, message=row.error_message or "") if row.error_code else None
    )
    return Article(
        id=row.id,
        batch_id=row.batch_id,
        url=row.url,
        created_at=row.created_at,
        updated_at=row.updated_at,
        status=row.status,
        attempts=row.attempts,
        title=row.title,
        canonical_url=row.canonical_url,
        error=error,
    )


def _analysis(row: AnalysisRow) -> ArticleAnalysis:
    return ArticleAnalysis(
        summary=row.summary,
        category=row.category,
        sentiment=row.sentiment,
        companies=row.companies,
        technologies=row.technologies,
        key_takeaways=row.key_takeaways,
    )


def _held_by(claim: Claim) -> Any:
    """Matches the article only while this claim's lease is the current one."""
    return and_(
        ArticleRow.id == claim.article.id,
        ArticleRow.status == ArticleStatus.PROCESSING,
        ArticleRow.lease_token == claim.token,
    )


class PostgresRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self._sessions = async_sessionmaker(engine, expire_on_commit=False)

    # --- reads ----------------------------------------------------------------------

    async def ping(self) -> None:
        async with self._sessions() as session:
            await session.execute(select(1))

    async def create_batch(self, batch: Batch, articles: list[Article]) -> None:
        async with self._sessions.begin() as session:
            session.add(
                BatchRow(
                    id=batch.id,
                    status=batch.status,
                    total_urls=batch.total_urls,
                    created_at=batch.created_at,
                    completed_at=batch.completed_at,
                )
            )
            await session.flush()
            await session.execute(
                insert(ArticleRow),
                [
                    {
                        "id": a.id,
                        "batch_id": a.batch_id,
                        "url": a.url,
                        "status": a.status,
                        "attempts": a.attempts,
                        "created_at": a.created_at,
                        "updated_at": a.updated_at,
                    }
                    for a in articles
                ],
            )

    async def get_batch(self, batch_id: UUID) -> Batch | None:
        async with self._sessions() as session:
            row = await session.get(BatchRow, batch_id)
            return _batch(row) if row else None

    async def count_by_status(self, batch_id: UUID) -> dict[ArticleStatus, int]:
        async with self._sessions() as session:
            return await self._count(session, batch_id)

    async def list_articles(
        self, batch_id: UUID, *, status: ArticleStatus | None, limit: int, offset: int
    ) -> tuple[list[Article], int]:
        conditions = [ArticleRow.batch_id == batch_id]
        if status is not None:
            conditions.append(ArticleRow.status == status)
        async with self._sessions() as session:
            total = await session.scalar(select(func.count()).where(*conditions)) or 0
            rows = await session.scalars(
                select(ArticleRow)
                .where(*conditions)
                .order_by(ArticleRow.id)  # UUIDv7: submission order
                .limit(limit)
                .offset(offset)
            )
            return [_article(row) for row in rows], total

    async def get_article(self, article_id: UUID) -> Article | None:
        async with self._sessions() as session:
            row = await session.get(ArticleRow, article_id)
            return _article(row) if row else None

    async def get_extracted_text(self, article_id: UUID) -> str | None:
        async with self._sessions() as session:
            return await session.scalar(
                select(ArticleRow.extracted_content).where(ArticleRow.id == article_id)
            )

    async def get_analyses(self, article_ids: list[UUID]) -> dict[UUID, ArticleAnalysis]:
        if not article_ids:
            return {}
        async with self._sessions() as session:
            rows = await session.scalars(
                select(AnalysisRow).where(AnalysisRow.article_id.in_(article_ids))
            )
            return {row.article_id: _analysis(row) for row in rows}

    # --- job queue ------------------------------------------------------------------

    async def claim(self, limit: int, lease_seconds: float) -> list[Claim]:
        if limit <= 0:
            return []
        now = datetime.now(UTC)
        claimable = or_(
            ArticleRow.status == ArticleStatus.PENDING,
            and_(
                ArticleRow.status == ArticleStatus.PROCESSING,
                or_(ArticleRow.lease_expires_at.is_(None), ArticleRow.lease_expires_at < now),
            ),
        )
        async with self._sessions.begin() as session:
            # 1. Candidates, unlocked, to learn which batches will change.
            candidates = (
                await session.execute(
                    select(ArticleRow.id, ArticleRow.batch_id)
                    .where(claimable)
                    .order_by(ArticleRow.created_at, ArticleRow.id)
                    .limit(limit)
                )
            ).all()
            if not candidates:
                return []
            # 2. Lock those batches, in id order, before any article (see module doc).
            batches = (
                await session.scalars(
                    select(BatchRow)
                    .where(BatchRow.id.in_({batch_id for _, batch_id in candidates}))
                    .order_by(BatchRow.id)
                    .with_for_update()
                )
            ).all()
            # 3. Claim the oldest articles still claimable in those batches, skipping any
            #    another transaction holds right now. Re-selecting (rather than reusing
            #    step 1's candidates) matters when another worker took them while this
            #    one waited for the batch lock. Each claim gets its own lease token.
            lockable = (
                select(ArticleRow.id)
                .where(ArticleRow.batch_id.in_([batch.id for batch in batches]), claimable)
                .order_by(ArticleRow.created_at, ArticleRow.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            rows = (
                await session.scalars(
                    update(ArticleRow)
                    .where(ArticleRow.id.in_(lockable))
                    .values(
                        status=ArticleStatus.PROCESSING,
                        attempts=ArticleRow.attempts + 1,
                        error_code=None,
                        error_message=None,
                        lease_token=func.gen_random_uuid(),
                        lease_expires_at=now + timedelta(seconds=lease_seconds),
                        updated_at=now,
                    )
                    .returning(ArticleRow),
                    execution_options={"populate_existing": True},
                )
            ).all()
            # 4. Bring the batches' stored status up to date.
            for batch in batches:
                counts = await self._count(session, batch.id)
                batch.status, batch.completed_at = next_batch_state(_batch(batch), counts, now)
            claims = []
            for row in sorted(rows, key=lambda r: (r.created_at, r.id)):
                assert row.lease_token is not None
                claims.append(Claim(article=_article(row), token=row.lease_token))
            return claims

    async def extend_leases(self, claims: list[Claim], lease_seconds: float) -> set[UUID]:
        if not claims:
            return set()
        expires = datetime.now(UTC) + timedelta(seconds=lease_seconds)
        async with self._sessions.begin() as session:
            held = await session.scalars(
                update(ArticleRow)
                .where(
                    ArticleRow.id.in_([c.article.id for c in claims]),  # primary key lookup
                    tuple_(ArticleRow.id, ArticleRow.lease_token).in_(
                        [(c.article.id, c.token) for c in claims]
                    ),
                    ArticleRow.status == ArticleStatus.PROCESSING,
                )
                .values(lease_expires_at=expires)
                .returning(ArticleRow.id)
            )
            return set(held)

    async def release(self, claim: Claim) -> None:
        # Already taken over or finished: then there is nothing to hand back.
        async with self._sessions.begin() as session:
            with suppress(LeaseLostError):
                await self._transition(session, claim, status=ArticleStatus.PENDING, **NO_LEASE)

    async def save_content(self, claim: Claim, content: ExtractedArticle) -> None:
        canonical = content.canonical_url
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(ArticleRow)
                .where(_held_by(claim))
                .values(
                    title=content.title,
                    canonical_url=(
                        canonical if canonical and len(canonical) <= MAX_URL_LENGTH else None
                    ),
                    extracted_content=content.text,
                    updated_at=datetime.now(UTC),
                )
                .returning(ArticleRow.id)
            )
            if result.first() is None:
                raise LeaseLostError(f"lease on article {claim.article.id} is no longer held")

    async def complete(self, claim: Claim, analysis: ArticleAnalysis) -> None:
        values: dict[str, Any] = analysis.model_dump(mode="json")
        now = datetime.now(UTC)
        async with self._sessions.begin() as session:
            # Status first: if the lease is gone this raises and nothing is written.
            await self._transition(
                session,
                claim,
                status=ArticleStatus.COMPLETED,
                error_code=None,
                error_message=None,
                **NO_LEASE,
            )
            upsert = pg_insert(AnalysisRow).values(
                id=uuid.uuid7(), article_id=claim.article.id, created_at=now, **values
            )
            await session.execute(
                upsert.on_conflict_do_update(
                    index_elements=[AnalysisRow.article_id],
                    set_={**values, "created_at": now},
                )
            )

    async def fail(self, claim: Claim, error: JobError) -> None:
        async with self._sessions.begin() as session:
            await self._transition(
                session,
                claim,
                status=ArticleStatus.FAILED,
                error_code=error.code,
                error_message=error.message,
                **NO_LEASE,
            )

    async def reset_for_retry(self, article_id: UUID) -> Article:
        async with self._sessions.begin() as session:
            batch_id = await session.scalar(
                select(ArticleRow.batch_id).where(ArticleRow.id == article_id)
            )
            if batch_id is None:
                raise NotFoundError(f"article {article_id} not found")
            batch = await self._lock_batch(session, batch_id)
            row = await self._update_article(
                session,
                and_(ArticleRow.id == article_id, ArticleRow.status == ArticleStatus.FAILED),
                status=ArticleStatus.PENDING,
                error_code=None,
                error_message=None,
                **NO_LEASE,
            )
            if row is None:
                status = await session.scalar(
                    select(ArticleRow.status).where(ArticleRow.id == article_id)
                )
                raise ArticleNotRetryableError(status or ArticleStatus.PENDING)
            await self._refresh_batch(session, batch)
            return _article(row)

    # --- helpers --------------------------------------------------------------------

    async def _transition(self, session: AsyncSession, claim: Claim, **values: Any) -> ArticleRow:
        """Change a claimed article's status and refresh its batch, under the batch lock."""
        batch = await self._lock_batch(session, claim.article.batch_id)
        row = await self._update_article(session, _held_by(claim), **values)
        if row is None:
            raise LeaseLostError(f"lease on article {claim.article.id} is no longer held")
        await self._refresh_batch(session, batch)
        return row

    @staticmethod
    async def _lock_batch(session: AsyncSession, batch_id: UUID) -> BatchRow:
        batch = await session.scalar(
            select(BatchRow).where(BatchRow.id == batch_id).with_for_update()
        )
        if batch is None:
            raise NotFoundError(f"batch {batch_id} not found")
        return batch

    @staticmethod
    async def _update_article(
        session: AsyncSession, condition: Any, **values: Any
    ) -> ArticleRow | None:
        return await session.scalar(
            update(ArticleRow)
            .where(condition)
            .values(**values, updated_at=datetime.now(UTC))
            .returning(ArticleRow),
            execution_options={"populate_existing": True},
        )

    async def _refresh_batch(self, session: AsyncSession, batch: BatchRow) -> None:
        counts = await self._count(session, batch.id)
        batch.status, batch.completed_at = next_batch_state(
            _batch(batch), counts, datetime.now(UTC)
        )

    @staticmethod
    async def _count(session: AsyncSession, batch_id: UUID) -> dict[ArticleStatus, int]:
        result = await session.execute(
            select(ArticleRow.status, func.count())
            .where(ArticleRow.batch_id == batch_id)
            .group_by(ArticleRow.status)
        )
        found = {status: count for status, count in result}
        return {status: found.get(status, 0) for status in ArticleStatus}
