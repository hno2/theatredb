"""Public profiles, precise diary visits and protected automatic profile lists.

Revision ID: 0034
Revises: 0033
"""

from collections.abc import Sequence
from uuid import uuid4

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op

revision: str = "0034"
down_revision: str | Sequence[str] | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Keep custom lists private; backfill production opinions as undated watches."""
    op.add_column("libraryentry", sa.Column("rated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("libraryvisit", sa.Column("date_precision", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.add_column("libraryvisit", sa.Column("venue", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.add_column("user", sa.Column("bio", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.add_column("user", sa.Column("image_url", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.execute("UPDATE libraryvisit SET date_precision = 'day' WHERE visited_on IS NOT NULL")
    op.add_column("playlist", sa.Column("system_kind", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.add_column("playlist", sa.Column("show_on_profile", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.alter_column("playlist", "show_on_profile", server_default=None)
    op.create_unique_constraint("uq_playlist_user_system_kind", "playlist", ["user_id", "system_kind"])
    op.create_check_constraint(
        "ck_playlist_system_kind", "playlist", "system_kind IS NULL OR system_kind IN ('watched', 'rated')"
    )
    op.create_check_constraint("ck_playlist_system_public", "playlist", "system_kind IS NULL OR show_on_profile")
    op.execute("""
        INSERT INTO libraryvisit (id, entry_id, kind, created_at)
        SELECT gen_random_uuid(), entry.id, 'watched', entry.updated_at
        FROM libraryentry AS entry
        WHERE entry.production_id IS NOT NULL
          AND (entry.rating IS NOT NULL OR NULLIF(BTRIM(entry.review), '') IS NOT NULL)
          AND NOT EXISTS (
              SELECT 1 FROM libraryvisit AS visit WHERE visit.entry_id = entry.id AND visit.kind = 'watched'
          )
    """)
    connection = op.get_bind()
    owners = connection.execute(sa.text('SELECT id FROM "user"')).scalars().all()
    for user_id in owners:
        names = set(
            connection.execute(
                sa.text("SELECT name FROM playlist WHERE user_id = :user_id"), {"user_id": user_id}
            ).scalars()
        )
        for kind, name in (("watched", "Angeschaut"), ("rated", "Bewertet")):
            if name in names:
                # Preserve a same-named custom list without publishing its manually chosen contents.
                replacement = f"{name} (eigene Liste)"
                suffix = 2
                while replacement in names:
                    replacement = f"{name} (eigene Liste {suffix})"
                    suffix += 1
                connection.execute(
                    sa.text("UPDATE playlist SET name = :replacement WHERE user_id = :user_id AND name = :name"),
                    {"replacement": replacement, "user_id": user_id, "name": name},
                )
                names.add(replacement)
            connection.execute(
                sa.text("""
                    INSERT INTO playlist (id, user_id, name, system_kind, show_on_profile)
                    VALUES (:id, :user_id, :name, :kind, true)
                """),
                {"id": uuid4(), "user_id": user_id, "name": name, "kind": kind},
            )


def downgrade() -> None:
    """Remove automatic lists, preserving recorded watches and custom lists."""
    op.execute("DELETE FROM playlistitem WHERE playlist_id IN (SELECT id FROM playlist WHERE system_kind IS NOT NULL)")
    op.execute("DELETE FROM playlist WHERE system_kind IS NOT NULL")
    op.drop_constraint("ck_playlist_system_public", "playlist", type_="check")
    op.drop_constraint("ck_playlist_system_kind", "playlist", type_="check")
    op.drop_constraint("uq_playlist_user_system_kind", "playlist", type_="unique")
    op.drop_column("playlist", "show_on_profile")
    op.drop_column("playlist", "system_kind")
    op.drop_column("libraryentry", "rated_at")
    op.drop_column("user", "image_url")
    op.drop_column("user", "bio")
    op.drop_column("libraryvisit", "venue")
    op.drop_column("libraryvisit", "date_precision")
