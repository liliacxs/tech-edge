from typing import Protocol

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.domain import Article, ArticleStatus, Batch, BatchProgress, JobError
from tech_edge.processing.extractor import ExtractedArticle


class NotFoundError(Exception):
    pass


class ArticleNotRetryableError(Exception):
    def __init__(self, status: ArticleStatus) -> None:
        super().__init__(f"only failed articles can be retried; this one is {status}")
        self.status = status


class Repository(Protocol):
    """Persistence for batches, articles, extracted content and analyses.

    Content and analyses are kept apart from article records (separate tables in a
    database). Methods are async so a database implementation can drop in unchanged.
    """

    async def create_batch(self, batch: Batch, articles: list[Article]) -> None: ...

    async def get_batch(self, batch_id: str) -> Batch | None: ...

    async def get_progress(self, batch_id: str) -> BatchProgress: ...

    async def list_articles(
        self, batch_id: str, *, status: ArticleStatus | None, limit: int, offset: int
    ) -> tuple[list[Article], int]: ...

    async def get_article(self, article_id: str) -> Article | None: ...

    async def get_contents(self, article_ids: list[str]) -> dict[str, ExtractedArticle]: ...

    async def get_analyses(self, article_ids: list[str]) -> dict[str, ArticleAnalysis]: ...

    async def start_attempt(self, article_id: str) -> Article:
        """Mark the article processing and open a new attempt."""
        ...

    async def save_content(self, article_id: str, content: ExtractedArticle) -> None: ...

    async def complete(self, article_id: str, analysis: ArticleAnalysis) -> None:
        """Store the analysis and mark the article and its attempt completed, atomically."""
        ...

    async def fail(self, article_id: str, error: JobError) -> None:
        """Record the error and mark the article and its attempt failed."""
        ...

    async def reset_for_retry(self, article_id: str) -> Article:
        """Move a failed article back to pending, keeping its attempt history.

        Raises NotFoundError or ArticleNotRetryableError.
        """
        ...
