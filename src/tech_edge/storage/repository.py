from typing import Protocol
from uuid import UUID

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.domain import Article, ArticleStatus, Batch, Claim, JobError
from tech_edge.processing.extractor import ExtractedArticle


class NotFoundError(Exception):
    pass


class ArticleNotRetryableError(Exception):
    def __init__(self, status: ArticleStatus) -> None:
        super().__init__(f"only failed articles can be retried; this one is {status}")
        self.status = status


class LeaseLostError(Exception):
    """The claim expired and the article may now belong to another worker.

    The write was not applied. The worker should drop its result.
    """


class Repository(Protocol):
    """Persistence for batches, articles and analyses, and the job queue over articles.

    Every method that changes an article's status also brings its batch's stored
    status up to date in the same transaction.
    """

    async def ping(self) -> None:
        """Raise if storage cannot be reached. Used by the health check."""
        ...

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

    # --- job queue ------------------------------------------------------------------

    async def claim(self, limit: int, lease_seconds: float) -> list[Claim]:
        """Lease up to ``limit`` articles, oldest first, and mark them processing.

        Claimable: pending articles, and processing ones whose lease has expired
        because their worker stopped. Each claim counts as an attempt. Concurrent
        callers, in this process or others, never receive the same article.
        """
        ...

    async def extend_leases(self, claims: list[Claim], lease_seconds: float) -> set[UUID]:
        """Push back the expiry of leases still held. Returns the ids of those that were."""
        ...

    async def release(self, claim: Claim) -> None:
        """Hand an unfinished article back to the queue as pending (used at shutdown)."""
        ...

    async def save_content(self, claim: Claim, content: ExtractedArticle) -> None:
        """Raises LeaseLostError if the claim is no longer held."""
        ...

    async def complete(self, claim: Claim, analysis: ArticleAnalysis) -> None:
        """Store the analysis (replacing any earlier one) and mark the article completed.

        Raises LeaseLostError if the claim is no longer held.
        """
        ...

    async def fail(self, claim: Claim, error: JobError) -> None:
        """Record the error and mark the article failed.

        Raises LeaseLostError if the claim is no longer held.
        """
        ...

    async def reset_for_retry(self, article_id: UUID) -> Article:
        """Move a failed article back to pending, keeping its attempt count.

        Raises NotFoundError or ArticleNotRetryableError.
        """
        ...
