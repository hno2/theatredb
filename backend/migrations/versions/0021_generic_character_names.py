"""Clear generic character labels from production credits.

Revision ID: 0021
Revises: f68d712b6aeb
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | Sequence[str] | None = "f68d712b6aeb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Remove placeholders without changing task names or source observations."""
    op.execute(
        sa.text(
            """UPDATE productionmembership
               SET character_name = NULL
               WHERE lower(trim(character_name)) IN
                 ('', 'spiel', 'ensemble', 'diverse rollen', 'verschiedene',
                  'verschiedene rollen', 'hauptrolle')"""
        )
    )


def downgrade() -> None:
    """Generic labels cannot be reconstructed."""
