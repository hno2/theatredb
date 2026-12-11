"""Add text duration and publisher metadata."""

import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add nullable text metadata without changing existing rows."""
    with op.batch_alter_table("text") as batch:
        batch.add_column(sa.Column("duration_minutes", sa.Integer(), nullable=True))
        for field in (
            "duration_note",
            "scenery_note",
            "instrumentation",
            "work_note",
            "publication_note",
            "rights_note",
            "publisher_catalogue_number",
            "additional_note",
        ):
            batch.add_column(sa.Column(field, sa.String(), nullable=True))
        batch.create_check_constraint(
            "ck_text_duration_minutes_nonnegative",
            "duration_minutes IS NULL OR duration_minutes >= 0",
        )


def downgrade() -> None:
    """Remove text metadata fields."""
    with op.batch_alter_table("text") as batch:
        batch.drop_constraint("ck_text_duration_minutes_nonnegative", type_="check")
        for field in (
            "additional_note",
            "publisher_catalogue_number",
            "rights_note",
            "publication_note",
            "work_note",
            "instrumentation",
            "scenery_note",
            "duration_note",
            "duration_minutes",
        ):
            batch.drop_column(field)
