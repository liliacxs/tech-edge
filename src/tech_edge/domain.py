"""Core records and status rules, independent of the API and of storage."""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

# Longest URL the API accepts. Canonical URLs found in pages are dropped beyond this,
# which also keeps them well inside a database index entry's size limit.
MAX_URL_LENGTH = 2083


class ArticleStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


TERMINAL_STATUSES = frozenset({ArticleStatus.COMPLETED, ArticleStatus.FAILED})
UNFINISHED_STATUSES = frozenset({ArticleStatus.PENDING, ArticleStatus.PROCESSING})


class BatchStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    FAILED = "failed"


FINISHED_BATCH_STATUSES = frozenset(
    {BatchStatus.COMPLETED, BatchStatus.COMPLETED_WITH_ERRORS, BatchStatus.FAILED}
)


@dataclass(frozen=True, slots=True)
class JobError:
    code: str
    message: str


@dataclass(slots=True)
class Article:
    """One URL in a batch: the unit of work. Extracted text and analysis are loaded separately."""

    id: UUID
    batch_id: UUID
    url: str
    created_at: datetime
    updated_at: datetime
    status: ArticleStatus = ArticleStatus.PENDING
    attempts: int = 0  # every run of the pipeline counts; retries never reset it
    title: str | None = None
    canonical_url: str | None = None
    error: JobError | None = None


@dataclass(frozen=True, slots=True)
class Claim:
    """A worker's lease on one article.

    The token proves the lease is still this worker's: once a lease expires and
    another worker claims the article, writes carrying the old token are refused.
    """

    article: Article
    token: UUID


@dataclass(slots=True)
class Batch:
    id: UUID
    created_at: datetime
    total_urls: int
    status: BatchStatus = BatchStatus.PENDING
    completed_at: datetime | None = None


def new_batch(urls: Sequence[str], now: datetime) -> tuple[Batch, list[Article]]:
    """A pending batch and its articles. UUIDv7 ids sort in creation order."""
    batch = Batch(id=uuid.uuid7(), created_at=now, total_urls=len(urls))
    articles = [
        Article(id=uuid.uuid7(), batch_id=batch.id, url=url, created_at=now, updated_at=now)
        for url in urls
    ]
    return batch, articles


def derive_batch_status(counts: Mapping[ArticleStatus, int]) -> BatchStatus:
    """The batch's status based on its articles' statuses.
    The input is a count per status, for example {COMPLETED: 3, FAILED: 1, PROCESSING: 2}
    Note that an empty batch reports PENDING
    """
    total = sum(counts.values())
    completed = counts.get(ArticleStatus.COMPLETED, 0)
    failed = counts.get(ArticleStatus.FAILED, 0)
    if total and completed + failed == total:
        if failed == 0:
            return BatchStatus.COMPLETED
        if completed == 0:
            return BatchStatus.FAILED
        return BatchStatus.COMPLETED_WITH_ERRORS
    if counts.get(ArticleStatus.PENDING, 0) == total:
        return BatchStatus.PENDING
    return BatchStatus.PROCESSING


def next_batch_state(
    batch: Batch, counts: Mapping[ArticleStatus, int], now: datetime
) -> tuple[BatchStatus, datetime | None]:
    """The batch's status and completion time after one of its articles changed.

    completed_at is set when the batch first finishes and cleared if a retry reopens it.
    """
    status = derive_batch_status(counts)
    if status not in FINISHED_BATCH_STATUSES:
        return status, None
    if batch.status in FINISHED_BATCH_STATUSES and batch.completed_at is not None:
        return status, batch.completed_at
    return status, now
