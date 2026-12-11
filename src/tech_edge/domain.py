"""Core records and status rules, independent of the API and of storage."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class ArticleStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


TERMINAL_STATUSES = frozenset({ArticleStatus.COMPLETED, ArticleStatus.FAILED})


class BatchStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class JobError:
    code: str
    message: str


@dataclass(slots=True)
class Attempt:
    """One run of the pipeline for an article. Retries add attempts; none are deleted."""

    number: int
    started_at: datetime
    status: ArticleStatus = ArticleStatus.PROCESSING
    finished_at: datetime | None = None
    error: JobError | None = None


@dataclass(slots=True)
class Article:
    """One URL in a batch: the unit of work. Content and analysis are stored separately."""

    id: str
    batch_id: str
    url: str
    created_at: datetime
    status: ArticleStatus = ArticleStatus.PENDING
    error: JobError | None = None
    attempts: list[Attempt] = field(default_factory=list)


@dataclass(slots=True)
class Batch:
    id: str
    created_at: datetime
    article_ids: list[str]


def derive_batch_status(counts: Mapping[ArticleStatus, int]) -> BatchStatus:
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


@dataclass(frozen=True, slots=True)
class BatchProgress:
    counts: Mapping[ArticleStatus, int]
    last_finished_at: datetime | None

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    @property
    def status(self) -> BatchStatus:
        return derive_batch_status(self.counts)

    @property
    def completed_at(self) -> datetime | None:
        """When the last article finished, once every article has finished."""
        finished = self.status in {
            BatchStatus.COMPLETED,
            BatchStatus.COMPLETED_WITH_ERRORS,
            BatchStatus.FAILED,
        }
        return self.last_finished_at if finished else None
