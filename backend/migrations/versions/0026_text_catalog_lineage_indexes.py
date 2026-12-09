"""Add indexes for fast text-lineage catalog anti-joins and contributor search."""

from alembic import op

revision = "0026"
down_revision = "9c238e28ec1a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_textlineage_derived_text_id", "textlineage", ["derived_text_id"])
    op.create_index("ix_textcontribution_person_text", "textcontribution", ["person_id", "text_id"])


def downgrade() -> None:
    op.drop_index("ix_textcontribution_person_text", table_name="textcontribution")
    op.drop_index("ix_textlineage_derived_text_id", table_name="textlineage")
