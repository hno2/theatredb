"""Remove previously entered profile image URLs.

Revision ID: 0035
Revises: 0034
"""

from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        'UPDATE "user" SET image_url = NULL WHERE image_url IS NOT NULL '
        "AND image_url NOT LIKE 'upload:%' AND image_url NOT LIKE 'google:%'"
    )


def downgrade() -> None:
    pass
