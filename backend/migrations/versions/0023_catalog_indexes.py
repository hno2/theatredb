"""Cover distinct person-production counts and text production lookups."""

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_productionmembership_person_production", "productionmembership", ["person_id", "production_id"])
    op.create_index("ix_production_text_id", "production", ["text_id"])


def downgrade() -> None:
    op.drop_index("ix_production_text_id", table_name="production")
    op.drop_index("ix_productionmembership_person_production", table_name="productionmembership")
