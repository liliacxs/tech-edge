from datetime import datetime
from enum import StrEnum
from typing import Annotated

from pydantic import AnyUrl, BaseModel, Field, UrlConstraints

MAX_URLS_PER_BATCH = 100

# Only http and https schemes are accepted; anything else fails validation (422).
ArticleUrl = Annotated[AnyUrl, UrlConstraints(allowed_schemes=["http", "https"], max_length=2083)]


class BatchStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    PARTIALLY_FAILED = "partially_failed"
    FAILED = "failed"


class BatchCreate(BaseModel):
    urls: list[ArticleUrl] = Field(min_length=1, max_length=MAX_URLS_PER_BATCH)


class BatchCreated(BaseModel):
    batch_id: str
    status: BatchStatus
    total_urls: int
    created_at: datetime
