"""add performance venues

Revision ID: 9c238e28ec1a
Revises: 0025
Create Date: 2026-12-03 11:47:30.304524

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9c238e28ec1a"
down_revision: str | Sequence[str] | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "production",
        sa.Column("performance_venues", sa.JSON(), nullable=False, server_default="{}"),
    )
    with op.batch_alter_table("production") as batch:
        batch.alter_column("performance_venues", server_default=None)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("production", "performance_venues")
