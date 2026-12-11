"""In-memory storage, used by fast tests and when DATABASE_URL is not set.

Everything is lost when the process stops. Records are copied in and out so callers
cannot change stored state, which is how a database behaves.
"""

from collections import Counter
from copy import copy
from datetime import UTC, datetime
from uuid import UUID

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


class InMemoryRepository:
    def __init__(self) -> None:
        self._batches: dict[UUID, Batch] = {}
        self._articles: dict[UUID, Article] = {}  # insertion order is submission order
        self._texts: dict[UUID, str] = {}
        self._analyses: dict[UUID, ArticleAnalysis] = {}

    def _article(self, article_id: UUID) -> Article:
        try:
            return self._articles[article_id]
        except KeyError:
            raise NotFoundError(f"article {article_id} not found") from None

    def _batch_articles(self, batch_id: UUID) -> list[Article]:
        return [a for a in self._articles.values() if a.batch_id == batch_id]

    def _set_status(self, article: Article, status: ArticleStatus, error: JobError | None) -> None:
        now = datetime.now(UTC)
        article.status = status
        article.error = error
        article.updated_at = now
        batch = self._batches[article.batch_id]
        counts = Counter(a.status for a in self._batch_articles(batch.id))
        batch.status, batch.completed_at = next_batch_state(batch, counts, now)

    async def create_batch(self, batch: Batch, articles: list[Article]) -> None:
        self._batches[batch.id] = copy(batch)
        for article in articles:
            self._articles[article.id] = copy(article)

    async def get_batch(self, batch_id: UUID) -> Batch | None:
        batch = self._batches.get(batch_id)
        return copy(batch) if batch else None

    async def count_by_status(self, batch_id: UUID) -> dict[ArticleStatus, int]:
        counts = Counter({status: 0 for status in ArticleStatus})
        counts.update(a.status for a in self._batch_articles(batch_id))
        return dict(counts)

    async def list_articles(
        self, batch_id: UUID, *, status: ArticleStatus | None, limit: int, offset: int
    ) -> tuple[list[Article], int]:
        articles = self._batch_articles(batch_id)
        if status is not None:
            articles = [a for a in articles if a.status is status]
        return [copy(a) for a in articles[offset : offset + limit]], len(articles)

    async def get_article(self, article_id: UUID) -> Article | None:
        article = self._articles.get(article_id)
        return copy(article) if article else None

    async def get_extracted_text(self, article_id: UUID) -> str | None:
        return self._texts.get(article_id)

    async def get_analyses(self, article_ids: list[UUID]) -> dict[UUID, ArticleAnalysis]:
        return {i: self._analyses[i] for i in article_ids if i in self._analyses}

    async def list_unfinished_article_ids(self) -> list[UUID]:
        return [a.id for a in self._articles.values() if a.status in UNFINISHED_STATUSES]

    async def start_attempt(self, article_id: UUID) -> Article:
        article = self._article(article_id)
        article.attempts += 1
        self._set_status(article, ArticleStatus.PROCESSING, None)
        return copy(article)

    async def save_content(self, article_id: UUID, content: ExtractedArticle) -> None:
        article = self._article(article_id)
        article.title = content.title
        canonical = content.canonical_url
        if canonical and len(canonical) > MAX_URL_LENGTH:
            canonical = None
        article.canonical_url = canonical
        article.updated_at = datetime.now(UTC)
        self._texts[article_id] = content.text

    async def complete(self, article_id: UUID, analysis: ArticleAnalysis) -> None:
        article = self._article(article_id)
        self._analyses[article_id] = analysis
        self._set_status(article, ArticleStatus.COMPLETED, None)

    async def fail(self, article_id: UUID, error: JobError) -> None:
        self._set_status(self._article(article_id), ArticleStatus.FAILED, error)

    async def reset_for_retry(self, article_id: UUID) -> Article:
        article = self._article(article_id)
        if article.status is not ArticleStatus.FAILED:
            raise ArticleNotRetryableError(article.status)
        self._set_status(article, ArticleStatus.PENDING, None)
        return copy(article)
