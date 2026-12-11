"""add job queue leases

A worker holding an article sets lease_token and lease_expires_at. Expired leases
mark work abandoned by a crashed worker, which any worker may then claim again.
Articles left "processing" by earlier versions have no lease and are claimable.

Revision ID: 62e1ca7391a2
Revises: a9a30fb60bd2
Create Date: 2026-12-11 16:05:28.898954+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "62e1ca7391a2"
down_revision: str | Sequence[str] | None = "a9a30fb60bd2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("articles", sa.Column("lease_token", sa.Uuid(), nullable=True))
    op.add_column(
        "articles", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("articles", "lease_expires_at")
    op.drop_column("articles", "lease_token")
