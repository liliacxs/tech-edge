"""Database tables. Alembic migrations in migrations/ are generated from these."""

from datetime import datetime
from enum import StrEnum
from typing import Any, ClassVar
from uuid import UUID

from sqlalchemy import DateTime, Enum, ForeignKey, Index, MetaData, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from tech_edge.domain import MAX_URL_LENGTH, UNFINISHED_STATUSES, ArticleStatus, BatchStatus

UNFINISHED_VALUES = sorted(s.value for s in UNFINISHED_STATUSES)  # stable order for migrations

# Predictable constraint and index names, so migrations can refer to them.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def pg_enum(enum: type[StrEnum], name: str) -> Enum:
    """A native Postgres enum storing the lowercase values, not the Python member names."""
    return Enum(enum, name=name, values_callable=lambda members: [m.value for m in members])


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map: ClassVar[dict[Any, Any]] = {datetime: DateTime(timezone=True)}


class BatchRow(Base):
    __tablename__ = "batches"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    status: Mapped[BatchStatus] = mapped_column(pg_enum(BatchStatus, "batch_status"))
    total_urls: Mapped[int]
    created_at: Mapped[datetime]
    completed_at: Mapped[datetime | None]


class ArticleRow(Base):
    __tablename__ = "articles"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    batch_id: Mapped[UUID] = mapped_column(ForeignKey("batches.id", ondelete="CASCADE"))
    url: Mapped[str] = mapped_column(String(MAX_URL_LENGTH))
    canonical_url: Mapped[str | None] = mapped_column(String(MAX_URL_LENGTH))
    title: Mapped[str | None] = mapped_column(Text)
    # Deferred: the article text is only loaded when asked for, never in listings.
    extracted_content: Mapped[str | None] = mapped_column(Text, deferred=True)
    status: Mapped[ArticleStatus] = mapped_column(pg_enum(ArticleStatus, "article_status"))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    # Job queue lease: set while a worker holds the article. Every write of a result
    # must present the token, so a worker whose lease expired cannot overwrite the
    # work of the worker that took over.
    lease_token: Mapped[UUID | None]
    lease_expires_at: Mapped[datetime | None]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]

    __table_args__ = (
        # Serves every per-batch query: progress counts (index-only), the article
        # listing with or without a status filter, and the foreign key on batch_id,
        # which Postgres does not index by itself.
        Index("ix_articles_batch_id_status", "batch_id", "status"),
        # The job queue: workers claim the oldest pending (or abandoned processing)
        # articles. Partial, so it only holds unfinished rows and stays small however
        # many finished articles pile up.
        Index(
            "ix_articles_unfinished",
            "created_at",
            postgresql_where=status.in_(UNFINISHED_VALUES),
        ),
        # Look up articles by the URL that was submitted or by the page's canonical URL,
        # e.g. to reuse an earlier result for the same story.
        Index("ix_articles_url", "url"),
        Index(
            "ix_articles_canonical_url",
            "canonical_url",
            postgresql_where=canonical_url.is_not(None),
        ),
    )


class AnalysisRow(Base):
    __tablename__ = "analyses"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    # Unique: one analysis per article. A retry replaces it instead of adding another.
    article_id: Mapped[UUID] = mapped_column(
        ForeignKey("articles.id", ondelete="CASCADE"), unique=True
    )
    summary: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(64))
    sentiment: Mapped[str] = mapped_column(String(16))
    companies: Mapped[list[str]] = mapped_column(JSONB)
    technologies: Mapped[list[str]] = mapped_column(JSONB)
    key_takeaways: Mapped[list[str]] = mapped_column(JSONB)
    created_at: Mapped[datetime]
