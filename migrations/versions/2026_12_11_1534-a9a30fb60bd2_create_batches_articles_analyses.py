"""create batches, articles and analyses

Indexes (see storage/tables.py for why each exists):
- ix_articles_batch_id_status: per-batch counts and listings; also covers the batch_id
  foreign key, which Postgres does not index on its own
- ix_articles_unfinished: partial, pending/processing only; startup recovery
- ix_articles_url, ix_articles_canonical_url: lookups by URL
- uq_analyses_article_id: one analysis per article; also indexes the foreign key

Revision ID: a9a30fb60bd2
Revises:
Create Date: 2026-12-11 15:34:26.521233+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "a9a30fb60bd2"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "batches",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "processing",
                "completed",
                "completed_with_errors",
                "failed",
                name="batch_status",
            ),
            nullable=False,
        ),
        sa.Column("total_urls", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_batches")),
    )
    op.create_table(
        "articles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("url", sa.String(length=2083), nullable=False),
        sa.Column("canonical_url", sa.String(length=2083), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("extracted_content", sa.Text(), nullable=True),
        sa.Column(
            "status",
            sa.Enum("pending", "processing", "completed", "failed", name="article_status"),
            nullable=False,
        ),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["batches.id"],
            name=op.f("fk_articles_batch_id_batches"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_articles")),
    )
    op.create_index("ix_articles_batch_id_status", "articles", ["batch_id", "status"], unique=False)
    op.create_index(
        "ix_articles_canonical_url",
        "articles",
        ["canonical_url"],
        unique=False,
        postgresql_where=sa.text("canonical_url IS NOT NULL"),
    )
    op.create_index(
        "ix_articles_unfinished",
        "articles",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('pending', 'processing')"),
    )
    op.create_index("ix_articles_url", "articles", ["url"], unique=False)
    op.create_table(
        "analyses",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("article_id", sa.Uuid(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("category", sa.String(length=64), nullable=False),
        sa.Column("sentiment", sa.String(length=16), nullable=False),
        sa.Column("companies", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("technologies", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("key_takeaways", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["article_id"],
            ["articles.id"],
            name=op.f("fk_analyses_article_id_articles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_analyses")),
        sa.UniqueConstraint("article_id", name=op.f("uq_analyses_article_id")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("analyses")
    op.drop_index("ix_articles_url", table_name="articles")
    op.drop_index(
        "ix_articles_unfinished",
        table_name="articles",
        postgresql_where=sa.text("status IN ('pending', 'processing')"),
    )
    op.drop_index(
        "ix_articles_canonical_url",
        table_name="articles",
        postgresql_where=sa.text("canonical_url IS NOT NULL"),
    )
    op.drop_index("ix_articles_batch_id_status", table_name="articles")
    op.drop_table("articles")
    op.drop_table("batches")
    sa.Enum(name="article_status").drop(op.get_bind())
    sa.Enum(name="batch_status").drop(op.get_bind())
