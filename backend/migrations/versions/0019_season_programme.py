"""Add explicitly recorded theatre season programmes and people.

Revision ID: 0019
Revises: 0018
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op

revision: str = "0019"
down_revision: str | Sequence[str] | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create season assignments without inferring any from existing dates."""
    op.create_table(
        "seasonperson",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("person_id", sa.Uuid(), nullable=False),
        sa.Column("season_start_year", sa.Integer(), nullable=False),
        sa.Column("ensemble", sa.Boolean(), nullable=False),
        sa.Column("functions", sa.JSON(), nullable=False),
        sa.CheckConstraint("season_start_year BETWEEN 1000 AND 9998", name="ck_season_person_year"),
        sa.ForeignKeyConstraint(["organization_id"], ["organization.id"]),
        sa.ForeignKeyConstraint(["person_id"], ["person.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "person_id", "season_start_year", name="uq_season_person"),
    )
    op.create_index(op.f("ix_seasonperson_organization_id"), "seasonperson", ["organization_id"])
    op.create_index(op.f("ix_seasonperson_person_id"), "seasonperson", ["person_id"])
    op.create_table(
        "seasonproduction",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("production_id", sa.Uuid(), nullable=False),
        sa.Column("season_start_year", sa.Integer(), nullable=False),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("date", sa.Date(), nullable=True),
        sa.CheckConstraint("season_start_year BETWEEN 1000 AND 9998", name="ck_season_production_year"),
        sa.CheckConstraint("kind IN ('premiere', 'revival')", name="ck_season_production_kind"),
        sa.ForeignKeyConstraint(["organization_id"], ["organization.id"]),
        sa.ForeignKeyConstraint(["production_id"], ["production.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "production_id", "season_start_year", name="uq_season_production"),
    )
    op.create_index(op.f("ix_seasonproduction_organization_id"), "seasonproduction", ["organization_id"])
    op.create_index(op.f("ix_seasonproduction_production_id"), "seasonproduction", ["production_id"])


def downgrade() -> None:
    """Remove season assignments."""
    op.drop_index(op.f("ix_seasonproduction_production_id"), table_name="seasonproduction")
    op.drop_index(op.f("ix_seasonproduction_organization_id"), table_name="seasonproduction")
    op.drop_table("seasonproduction")
    op.drop_index(op.f("ix_seasonperson_person_id"), table_name="seasonperson")
    op.drop_index(op.f("ix_seasonperson_organization_id"), table_name="seasonperson")
    op.drop_table("seasonperson")
