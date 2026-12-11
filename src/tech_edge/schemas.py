"""Request and response bodies for the HTTP API."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import AnyUrl, BaseModel, Field, UrlConstraints, field_validator

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.config import get_settings
from tech_edge.domain import ArticleStatus, BatchStatus
from tech_edge.processing.errors import BlockedDestinationError
from tech_edge.processing.network_guard import DestinationPolicy

MAX_URLS_PER_BATCH = 100

# Only http and https schemes are accepted; anything else fails validation (422).
ArticleUrl = Annotated[AnyUrl, UrlConstraints(allowed_schemes=["http", "https"], max_length=2083)]


class BatchCreate(BaseModel):
    urls: list[ArticleUrl] = Field(min_length=1, max_length=MAX_URLS_PER_BATCH)

    @field_validator("urls")
    @classmethod
    def reject_internal_destinations(cls, urls: list[AnyUrl]) -> list[AnyUrl]:
        # Catches the obvious cases early: localhost, private IP literals, internal
        # names, disallowed ports. Where a name resolves to is checked when fetching.
        policy = DestinationPolicy(frozenset(get_settings().allowed_ports))
        for url in urls:
            try:
                policy.check_url(str(url))
            except BlockedDestinationError as exc:
                raise ValueError(f"{url}: {exc}") from None
        return urls


class BatchCreated(BaseModel):
    batch_id: UUID
    status: BatchStatus
    total_urls: int
    created_at: datetime


class BatchProgressOut(BaseModel):
    batch_id: UUID
    status: BatchStatus
    total_urls: int
    completed: int
    failed: int
    pending: int
    processing: int
    created_at: datetime
    completed_at: datetime | None


class ErrorOut(BaseModel):
    code: str
    message: str


class ArticleOut(BaseModel):
    id: UUID
    url: str
    canonical_url: str | None
    title: str | None
    status: ArticleStatus
    analysis: ArticleAnalysis | None
    error: ErrorOut | None
    attempt_count: int


class Pagination(BaseModel):
    total: int
    limit: int
    offset: int
    next_offset: int | None


class ArticleListOut(BaseModel):
    batch_id: UUID
    articles: list[ArticleOut]
    pagination: Pagination


class ArticleDetailOut(ArticleOut):
    batch_id: UUID
    created_at: datetime
    updated_at: datetime
