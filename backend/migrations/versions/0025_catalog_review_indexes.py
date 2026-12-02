"""Speed up text name paging and the ordered reconciliation queue."""

from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_text_title_id", "text", ["title", "id"])
    op.create_index("ix_reconciliationcase_status_created_id", "reconciliationcase", ["status", "created_at", "id"])


def downgrade() -> None:
    op.drop_index("ix_reconciliationcase_status_created_id", table_name="reconciliationcase")
    op.drop_index("ix_text_title_id", table_name="text")
