"""Persist explicitly created empty theatre seasons.

Revision ID: 0020
Revises: 0019
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | Sequence[str] | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create season registry; existing assignments remain discoverable."""
    op.create_table(
        "organizationseason",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("season_start_year", sa.Integer(), nullable=False),
        sa.CheckConstraint("season_start_year BETWEEN 1000 AND 9998", name="ck_organization_season_year"),
        sa.ForeignKeyConstraint(["organization_id"], ["organization.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "season_start_year", name="uq_organization_season"),
    )
    op.create_index(op.f("ix_organizationseason_organization_id"), "organizationseason", ["organization_id"])


def downgrade() -> None:
    """Remove season registry."""
    op.drop_index(op.f("ix_organizationseason_organization_id"), table_name="organizationseason")
    op.drop_table("organizationseason")
