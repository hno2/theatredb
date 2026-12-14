"""public profiles and precise diary visits

Revision ID: 13c27ab44b17
Revises: 0033
Create Date: 2026-12-14 11:05:07.898122

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op

revision: str = "13c27ab44b17"
down_revision: str | Sequence[str] | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("libraryentry", sa.Column("rated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("libraryvisit", sa.Column("date_precision", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.add_column("libraryvisit", sa.Column("venue", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.add_column("user", sa.Column("bio", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.add_column("user", sa.Column("image_url", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.execute("UPDATE libraryvisit SET date_precision = 'day' WHERE visited_on IS NOT NULL")


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("libraryentry", "rated_at")
    op.drop_column("user", "image_url")
    op.drop_column("user", "bio")
    op.drop_column("libraryvisit", "venue")
    op.drop_column("libraryvisit", "date_precision")
