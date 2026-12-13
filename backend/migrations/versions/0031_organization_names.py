"""Add alternative and historical organization names."""

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    precision = postgresql.ENUM("YEAR", "MONTH", "DAY", "MINUTE", name="dateprecision", create_type=False)
    op.create_table(
        "organizationname",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("name", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("kind", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("start_date", sa.DateTime(), nullable=True),
        sa.Column("start_date_precision", precision, nullable=True),
        sa.Column("end_date", sa.DateTime(), nullable=True),
        sa.Column("end_date_precision", precision, nullable=True),
        sa.Column("evidence", sa.Text(), nullable=True),
        sa.CheckConstraint("length(trim(name)) > 0", name="ck_organizationname_name"),
        sa.CheckConstraint("kind IN ('alternative', 'historical')", name="ck_organizationname_kind"),
        sa.ForeignKeyConstraint(["organization_id"], ["organization.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_organizationname_organization_id"), "organizationname", ["organization_id"])
    if op.get_bind().dialect.name == "postgresql":
        op.create_index(
            "ix_organizationname_search_name",
            "organizationname",
            [sa.func.search_fold(sa.column("name")).label("search_value")],
            postgresql_using="gin",
            postgresql_ops={"search_value": "gin_trgm_ops"},
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.drop_index("ix_organizationname_search_name", table_name="organizationname")
    op.drop_index(op.f("ix_organizationname_organization_id"), table_name="organizationname")
    op.drop_table("organizationname")
