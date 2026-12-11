"""PostgreSQL storage (SQLAlchemy async with the asyncpg driver).

Status changes lock the article's batch row first, then update the article and
recount the batch, all in one transaction. Two articles of one batch finishing at
the same moment therefore update the batch one after the other, and its stored
status always matches its articles. Locks are always taken batch first, then
article, so these transactions cannot deadlock each other.
"""

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.domain import (
    MAX_URL_LENGTH,
    UNFINISHED_STATUSES,
    Article,
    ArticleStatus,
    Batch,
    JobError,
    next_batch_state,
)
from tech_edge.processing.extractor import ExtractedArticle
from tech_edge.storage.repository import ArticleNotRetryableError, NotFoundError
from tech_edge.storage.tables import AnalysisRow, ArticleRow, BatchRow


def create_engine(url: str, *, pool_size: int) -> AsyncEngine:
    # pre_ping replaces connections the server has dropped (restart, idle timeout).
    return create_async_engine(url, pool_size=pool_size, pool_pre_ping=True)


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


class PostgresRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self._sessions = async_sessionmaker(engine, expire_on_commit=False)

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

    async def list_unfinished_article_ids(self) -> list[UUID]:
        async with self._sessions() as session:
            ids = await session.scalars(
                select(ArticleRow.id)
                .where(ArticleRow.status.in_(UNFINISHED_STATUSES))
                .order_by(ArticleRow.created_at, ArticleRow.id)
            )
            return list(ids)

    async def start_attempt(self, article_id: UUID) -> Article:
        async with self._sessions.begin() as session:
            row = await self._transition(
                session,
                article_id,
                status=ArticleStatus.PROCESSING,
                attempts=ArticleRow.attempts + 1,
                error_code=None,
                error_message=None,
            )
            assert row is not None
            return _article(row)

    async def save_content(self, article_id: UUID, content: ExtractedArticle) -> None:
        canonical = content.canonical_url
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(ArticleRow)
                .where(ArticleRow.id == article_id)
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
                raise NotFoundError(f"article {article_id} not found")

    async def complete(self, article_id: UUID, analysis: ArticleAnalysis) -> None:
        values: dict[str, Any] = analysis.model_dump(mode="json")
        now = datetime.now(UTC)
        async with self._sessions.begin() as session:
            await self._transition(
                session,
                article_id,
                status=ArticleStatus.COMPLETED,
                error_code=None,
                error_message=None,
            )
            upsert = pg_insert(AnalysisRow).values(
                id=uuid.uuid7(), article_id=article_id, created_at=now, **values
            )
            await session.execute(
                upsert.on_conflict_do_update(
                    index_elements=[AnalysisRow.article_id],
                    set_={**values, "created_at": now},
                )
            )

    async def fail(self, article_id: UUID, error: JobError) -> None:
        async with self._sessions.begin() as session:
            await self._transition(
                session,
                article_id,
                status=ArticleStatus.FAILED,
                error_code=error.code,
                error_message=error.message,
            )

    async def reset_for_retry(self, article_id: UUID) -> Article:
        async with self._sessions.begin() as session:
            row = await self._transition(
                session,
                article_id,
                only_if=ArticleStatus.FAILED,
                status=ArticleStatus.PENDING,
                error_code=None,
                error_message=None,
            )
            if row is None:
                status = await session.scalar(
                    select(ArticleRow.status).where(ArticleRow.id == article_id)
                )
                raise ArticleNotRetryableError(status or ArticleStatus.PENDING)
            return _article(row)

    async def _transition(
        self,
        session: AsyncSession,
        article_id: UUID,
        *,
        only_if: ArticleStatus | None = None,
        **values: Any,
    ) -> ArticleRow | None:
        """Change an article's status and refresh its batch, under the batch row lock.

        Returns the updated row, or None when ``only_if`` did not match.
        """
        batch_id = await session.scalar(
            select(ArticleRow.batch_id).where(ArticleRow.id == article_id)
        )
        if batch_id is None:
            raise NotFoundError(f"article {article_id} not found")
        batch = await session.scalar(
            select(BatchRow).where(BatchRow.id == batch_id).with_for_update()
        )
        assert batch is not None  # the foreign key guarantees it

        now = datetime.now(UTC)
        statement = (
            update(ArticleRow)
            .where(ArticleRow.id == article_id)
            .values(**values, updated_at=now)
            .returning(ArticleRow)
        )
        if only_if is not None:
            statement = statement.where(ArticleRow.status == only_if)
        row = await session.scalar(statement, execution_options={"populate_existing": True})
        if row is None:
            return None

        counts = await self._count(session, batch_id)
        batch.status, batch.completed_at = next_batch_state(_batch(batch), counts, now)
        return row

    @staticmethod
    async def _count(session: AsyncSession, batch_id: UUID) -> dict[ArticleStatus, int]:
        result = await session.execute(
            select(ArticleRow.status, func.count())
            .where(ArticleRow.batch_id == batch_id)
            .group_by(ArticleRow.status)
        )
        found: Mapping[ArticleStatus, int] = {status: count for status, count in result}
        return {status: found.get(status, 0) for status in ArticleStatus}
