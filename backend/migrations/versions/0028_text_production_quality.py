"""Add audited quality confirmations for texts and productions.

Revision ID: 0028
Revises: 0027
"""

import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("text", "production"):
        op.add_column(table, sa.Column("quality_verified_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    for table in ("production", "text"):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("quality_verified_at")
