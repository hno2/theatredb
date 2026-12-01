"""Clear further generic character labels from production credits.

Revision ID: 0022
Revises: 0021
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | Sequence[str] | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Remove placeholders without changing task names or source observations."""
    op.execute(
        sa.text(
            """UPDATE productionmembership
               SET character_name = NULL
               WHERE lower(trim(character_name)) IN
                 ('diverse', 'schauspiel', 'div. rollen', 'mehrere rollen', 'alle rollen')"""
        )
    )


def downgrade() -> None:
    """Generic labels cannot be reconstructed."""
