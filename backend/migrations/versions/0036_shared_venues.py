"""Add independently addressed venues and explicit performances.

Revision ID: 0036
Revises: 0035
"""

import uuid

import sqlalchemy as sa
from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "venue",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organization.id")),
        sa.Column("capacity", sa.Integer()),
        sa.Column("street_address", sa.String()),
        sa.Column("postal_code", sa.String()),
        sa.Column("address_locality", sa.String()),
        sa.Column("address_country", sa.String()),
        sa.Column("latitude", sa.Float()),
        sa.Column("longitude", sa.Float()),
        sa.UniqueConstraint("organization_id", "name", name="uq_venue_organization_name"),
        sa.CheckConstraint("length(trim(name)) > 0", name="ck_venue_name"),
        sa.CheckConstraint("capacity IS NULL OR capacity >= 0", name="ck_venue_capacity"),
        sa.CheckConstraint("latitude IS NULL OR latitude BETWEEN -90 AND 90", name="ck_venue_latitude"),
        sa.CheckConstraint("longitude IS NULL OR longitude BETWEEN -180 AND 180", name="ck_venue_longitude"),
    )
    op.create_index("ix_venue_name", "venue", ["name"])
    op.create_index("ix_venue_organization_id", "venue", ["organization_id"])
    op.create_table(
        "organizationvenue",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organization.id"), nullable=False),
        sa.Column("venue_id", sa.Uuid(), sa.ForeignKey("venue.id"), nullable=False),
        sa.UniqueConstraint("organization_id", "venue_id", name="uq_organization_venue"),
    )
    op.create_index("ix_organizationvenue_organization_id", "organizationvenue", ["organization_id"])
    op.create_index("ix_organizationvenue_venue_id", "organizationvenue", ["venue_id"])
    op.create_table(
        "performance",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("production_id", sa.Uuid(), sa.ForeignKey("production.id"), nullable=False),
        sa.Column("date", sa.String(), nullable=False),
        sa.Column("venue_id", sa.Uuid(), sa.ForeignKey("venue.id"), nullable=False),
        sa.UniqueConstraint("production_id", "date", name="uq_performance_production_date"),
    )
    op.create_index("ix_performance_production_id", "performance", ["production_id"])
    op.create_index("ix_performance_venue_id", "performance", ["venue_id"])

    organization = sa.table("organization", sa.column("id", sa.Uuid()), sa.column("venues", sa.JSON()))
    venue = sa.table(
        "venue",
        sa.column("id", sa.Uuid()),
        sa.column("name", sa.String()),
        sa.column("organization_id", sa.Uuid()),
        sa.column("capacity", sa.Integer()),
    )
    connection = op.get_bind()
    for organization_id, stored in connection.execute(sa.select(organization.c.id, organization.c.venues)):
        if not stored:
            continue
        groups = stored if isinstance(stored, list) else [stored]
        seen = set()
        for group in groups:
            if not isinstance(group, dict):
                raise TypeError(f"Invalid legacy venues for organization {organization_id}")
            for raw_name, raw_capacity in group.items():
                if not isinstance(raw_name, str) or not raw_name.strip():
                    raise ValueError(f"Invalid legacy venue name for organization {organization_id}")
                name = raw_name.strip()
                if name in seen:
                    raise ValueError(f"Duplicate legacy venue {name!r} for organization {organization_id}")
                seen.add(name)
                capacity = int(raw_capacity) if raw_capacity not in (None, "") else None
                if capacity is not None and capacity < 0:
                    raise ValueError(f"Invalid capacity for venue {name!r}")
                connection.execute(
                    venue.insert().values(
                        id=uuid.uuid4(), name=name, organization_id=organization_id, capacity=capacity
                    )
                )


def downgrade() -> None:
    op.drop_table("performance")
    op.drop_table("organizationvenue")
    op.drop_table("venue")
