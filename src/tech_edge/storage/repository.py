from typing import Protocol
from uuid import UUID

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.domain import Article, ArticleStatus, Batch, JobError
from tech_edge.processing.extractor import ExtractedArticle


class NotFoundError(Exception):
    pass


class ArticleNotRetryableError(Exception):
    def __init__(self, status: ArticleStatus) -> None:
        super().__init__(f"only failed articles can be retried; this one is {status}")
        self.status = status


class Repository(Protocol):
    """Persistence for batches, articles and analyses.

    Every method that changes an article's status also brings its batch's stored
    status up to date in the same transaction.
    """

    async def create_batch(self, batch: Batch, articles: list[Article]) -> None: ...

    async def get_batch(self, batch_id: UUID) -> Batch | None: ...

    async def count_by_status(self, batch_id: UUID) -> dict[ArticleStatus, int]:
        """Article counts for every status, zeros included."""
        ...

    async def list_articles(
        self, batch_id: UUID, *, status: ArticleStatus | None, limit: int, offset: int
    ) -> tuple[list[Article], int]:
        """One page of a batch's articles in submission order, and the total matching."""
        ...

    async def get_article(self, article_id: UUID) -> Article | None: ...

    async def get_extracted_text(self, article_id: UUID) -> str | None: ...

    async def get_analyses(self, article_ids: list[UUID]) -> dict[UUID, ArticleAnalysis]: ...

    async def list_unfinished_article_ids(self) -> list[UUID]:
        """Pending and processing articles across all batches, oldest first."""
        ...

    async def start_attempt(self, article_id: UUID) -> Article:
        """Mark the article processing and count a new attempt."""
        ...

    async def save_content(self, article_id: UUID, content: ExtractedArticle) -> None: ...

    async def complete(self, article_id: UUID, analysis: ArticleAnalysis) -> None:
        """Store the analysis (replacing any earlier one) and mark the article completed."""
        ...

    async def fail(self, article_id: UUID, error: JobError) -> None:
        """Record the error and mark the article failed."""
        ...

    async def reset_for_retry(self, article_id: UUID) -> Article:
        """Move a failed article back to pending, keeping its attempt count.

        Raises NotFoundError or ArticleNotRetryableError.
        """
        ...
