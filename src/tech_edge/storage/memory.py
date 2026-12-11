"""PLACEHOLDER: in-memory storage until the database integration exists.

Everything is lost when the process stops. Replace this with a database-backed
Repository (same methods) and change the one line in main.py that builds it.
Records are deep-copied in and out so callers cannot mutate stored state, which is
how a database would behave.
"""

from collections import Counter
from copy import deepcopy
from datetime import UTC, datetime

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.domain import (
    Article,
    ArticleStatus,
    Attempt,
    Batch,
    BatchProgress,
    JobError,
)
from tech_edge.processing.extractor import ExtractedArticle
from tech_edge.storage.repository import ArticleNotRetryableError, NotFoundError


class InMemoryRepository:
    def __init__(self) -> None:
        self._batches: dict[str, Batch] = {}
        self._articles: dict[str, Article] = {}
        self._contents: dict[str, ExtractedArticle] = {}
        self._analyses: dict[str, ArticleAnalysis] = {}

    def _article(self, article_id: str) -> Article:
        try:
            return self._articles[article_id]
        except KeyError:
            raise NotFoundError(f"article {article_id} not found") from None

    def _batch_articles(self, batch_id: str) -> list[Article]:
        try:
            batch = self._batches[batch_id]
        except KeyError:
            raise NotFoundError(f"batch {batch_id} not found") from None
        return [self._articles[article_id] for article_id in batch.article_ids]

    async def create_batch(self, batch: Batch, articles: list[Article]) -> None:
        self._batches[batch.id] = deepcopy(batch)
        for article in articles:
            self._articles[article.id] = deepcopy(article)

    async def get_batch(self, batch_id: str) -> Batch | None:
        batch = self._batches.get(batch_id)
        return deepcopy(batch) if batch else None

    async def get_progress(self, batch_id: str) -> BatchProgress:
        articles = self._batch_articles(batch_id)
        counts = Counter({status: 0 for status in ArticleStatus})
        counts.update(article.status for article in articles)
        finished = [
            article.attempts[-1].finished_at
            for article in articles
            if article.attempts and article.attempts[-1].finished_at
        ]
        return BatchProgress(counts=dict(counts), last_finished_at=max(finished, default=None))

    async def list_articles(
        self, batch_id: str, *, status: ArticleStatus | None, limit: int, offset: int
    ) -> tuple[list[Article], int]:
        articles = self._batch_articles(batch_id)
        if status is not None:
            articles = [article for article in articles if article.status is status]
        return deepcopy(articles[offset : offset + limit]), len(articles)

    async def get_article(self, article_id: str) -> Article | None:
        article = self._articles.get(article_id)
        return deepcopy(article) if article else None

    async def get_contents(self, article_ids: list[str]) -> dict[str, ExtractedArticle]:
        return {i: self._contents[i] for i in article_ids if i in self._contents}

    async def get_analyses(self, article_ids: list[str]) -> dict[str, ArticleAnalysis]:
        return {i: self._analyses[i] for i in article_ids if i in self._analyses}

    async def start_attempt(self, article_id: str) -> Article:
        article = self._article(article_id)
        article.status = ArticleStatus.PROCESSING
        article.error = None
        article.attempts.append(
            Attempt(number=len(article.attempts) + 1, started_at=datetime.now(UTC))
        )
        return deepcopy(article)

    async def save_content(self, article_id: str, content: ExtractedArticle) -> None:
        self._article(article_id)
        self._contents[article_id] = content

    async def complete(self, article_id: str, analysis: ArticleAnalysis) -> None:
        article = self._article(article_id)
        self._analyses[article_id] = analysis
        self._finish(article, ArticleStatus.COMPLETED, None)

    async def fail(self, article_id: str, error: JobError) -> None:
        self._finish(self._article(article_id), ArticleStatus.FAILED, error)

    async def reset_for_retry(self, article_id: str) -> Article:
        article = self._article(article_id)
        if article.status is not ArticleStatus.FAILED:
            raise ArticleNotRetryableError(article.status)
        article.status = ArticleStatus.PENDING
        article.error = None
        return deepcopy(article)

    @staticmethod
    def _finish(article: Article, status: ArticleStatus, error: JobError | None) -> None:
        article.status = status
        article.error = error
        if article.attempts:
            attempt = article.attempts[-1]
            attempt.status = status
            attempt.error = error
            attempt.finished_at = datetime.now(UTC)
