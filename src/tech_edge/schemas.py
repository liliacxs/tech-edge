"""Request and response bodies for the HTTP API."""

from datetime import datetime
from typing import Annotated

from pydantic import AnyUrl, BaseModel, Field, UrlConstraints

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.domain import ArticleStatus, BatchStatus

MAX_URLS_PER_BATCH = 100

# Only http and https schemes are accepted; anything else fails validation (422).
ArticleUrl = Annotated[AnyUrl, UrlConstraints(allowed_schemes=["http", "https"], max_length=2083)]


class BatchCreate(BaseModel):
    urls: list[ArticleUrl] = Field(min_length=1, max_length=MAX_URLS_PER_BATCH)


class BatchCreated(BaseModel):
    batch_id: str
    status: BatchStatus
    total_urls: int
    created_at: datetime


class BatchProgressOut(BaseModel):
    batch_id: str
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
    id: str
    url: str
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
    batch_id: str
    articles: list[ArticleOut]
    pagination: Pagination


class AttemptOut(BaseModel):
    number: int
    status: ArticleStatus
    started_at: datetime
    finished_at: datetime | None
    error: ErrorOut | None


class ArticleDetailOut(ArticleOut):
    batch_id: str
    attempts: list[AttemptOut]
