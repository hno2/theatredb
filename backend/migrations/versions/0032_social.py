"""Add profiles, friendships, followed theatres, outings and achievements."""

import uuid

import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def _id() -> sa.Column:
    return sa.Column("id", sa.Uuid(), nullable=False)


def _created_at() -> sa.Column:
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False)


def upgrade() -> None:
    op.add_column("user", sa.Column("handle", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.add_column("user", sa.Column("share_with_friends", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index(op.f("ix_user_handle"), "user", ["handle"], unique=True)

    op.create_table(
        "friendship",
        _id(),
        sa.Column("requester_id", sa.Uuid(), nullable=False),
        sa.Column("addressee_id", sa.Uuid(), nullable=False),
        _created_at(),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("requester_id != addressee_id", name="ck_friendship_distinct"),
        sa.ForeignKeyConstraint(["requester_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["addressee_id"], ["user.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("requester_id", "addressee_id"),
    )
    op.create_index(op.f("ix_friendship_requester_id"), "friendship", ["requester_id"])
    op.create_index(op.f("ix_friendship_addressee_id"), "friendship", ["addressee_id"])

    op.create_table(
        "organizationfollow",
        _id(),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["organization_id"], ["organization.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "organization_id"),
    )
    op.create_index(op.f("ix_organizationfollow_user_id"), "organizationfollow", ["user_id"])
    op.create_index(op.f("ix_organizationfollow_organization_id"), "organizationfollow", ["organization_id"])

    op.create_table(
        "outing",
        _id(),
        sa.Column("organizer_id", sa.Uuid(), nullable=False),
        sa.Column("production_id", sa.Uuid(), nullable=False),
        sa.Column("date", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("note", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        _created_at(),
        sa.ForeignKeyConstraint(["organizer_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["production_id"], ["production.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_outing_organizer_id"), "outing", ["organizer_id"])
    op.create_index(op.f("ix_outing_production_id"), "outing", ["production_id"])

    op.create_table(
        "outingguest",
        _id(),
        sa.Column("outing_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("status", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.CheckConstraint("status IN ('invited', 'accepted', 'declined')", name="ck_outingguest_status"),
        sa.ForeignKeyConstraint(["outing_id"], ["outing.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("outing_id", "user_id"),
    )
    op.create_index(op.f("ix_outingguest_outing_id"), "outingguest", ["outing_id"])
    op.create_index(op.f("ix_outingguest_user_id"), "outingguest", ["user_id"])

    achievement = op.create_table(
        "achievement",
        _id(),
        sa.Column("title", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("description", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("icon", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("metric", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("tags", sa.JSON(), nullable=False),
        sa.Column("threshold", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.CheckConstraint("metric IN ('forms', 'visits', 'theatres', 'cities')", name="ck_achievement_metric"),
        sa.CheckConstraint("threshold >= 1", name="ck_achievement_threshold"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("title"),
    )
    op.bulk_insert(
        achievement,
        [
            {
                "id": uuid.uuid5(uuid.NAMESPACE_URL, "theaterdb:achievement:spartenhopping"),
                "title": "Spartenhopping",
                "description": "Schauspiel, Oper, Tanz und Musical gesehen.",
                "icon": "theater_comedy",
                "metric": "forms",
                "tags": ["form.schauspiel", "form.oper", "form.tanz", "form.musical"],
                "threshold": 4,
                "position": 0,
                "active": True,
            },
            {
                "id": uuid.uuid5(uuid.NAMESPACE_URL, "theaterdb:achievement:erste-vorstellung"),
                "title": "Vorhang auf",
                "description": "Den ersten Theaterbesuch eingetragen.",
                "icon": "local_activity",
                "metric": "visits",
                "tags": [],
                "threshold": 1,
                "position": 1,
                "active": True,
            },
            {
                "id": uuid.uuid5(uuid.NAMESPACE_URL, "theaterdb:achievement:zehn-haeuser"),
                "title": "Häuserwechsel",
                "description": "Vorstellungen in zehn verschiedenen Theatern gesehen.",
                "icon": "event_seat",
                "metric": "theatres",
                "tags": [],
                "threshold": 10,
                "position": 2,
                "active": True,
            },
            {
                "id": uuid.uuid5(uuid.NAMESPACE_URL, "theaterdb:achievement:theaterreise"),
                "title": "Theaterreise",
                "description": "In fünf Städten im Theater gewesen.",
                "icon": "travel_explore",
                "metric": "cities",
                "tags": [],
                "threshold": 5,
                "position": 3,
                "active": True,
            },
        ],
    )


def downgrade() -> None:
    op.drop_table("achievement")
    for table in ("outingguest", "outing", "organizationfollow", "friendship"):
        op.drop_table(table)
    op.drop_index(op.f("ix_user_handle"), table_name="user")
    op.drop_column("user", "share_with_friends")
    op.drop_column("user", "handle")
