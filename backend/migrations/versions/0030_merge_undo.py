"""Store guarded merge undo snapshots."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_textcontribution_person_role",
        "textcontribution",
        ["person_id", "role"],
        unique=False,
    )
    op.create_index(
        "ix_reconciliationcase_status_type_operation_created",
        "reconciliationcase",
        ["status", "entity_type", "operation", "created_at", "id"],
        unique=False,
    )
    op.create_table(
        "mergeundo",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "entity_type",
            postgresql.ENUM(
                "ORGANIZATION",
                "PERSON",
                "TEXT",
                "PRODUCTION",
                "AWARD",
                name="entitytype",
                create_type=False,
            ),
            nullable=False,
        ),
        sa.Column("target_id", sa.Uuid(), nullable=False),
        sa.Column("entity_ids", sa.JSON(), nullable=False),
        sa.Column("case_ids", sa.JSON(), nullable=False),
        sa.Column("before", sa.JSON(), nullable=False),
        sa.Column("after_revision", sa.String(), nullable=False),
        sa.Column("actor_id", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("undone_at", sa.DateTime(), nullable=True),
        sa.Column("undone_by", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_mergeundo_entity_type", "mergeundo", ["entity_type"], unique=False)
    op.create_index("ix_mergeundo_target_id", "mergeundo", ["target_id"], unique=False)
    op.create_index("ix_mergeundo_created_at", "mergeundo", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_mergeundo_created_at", table_name="mergeundo")
    op.drop_index("ix_mergeundo_target_id", table_name="mergeundo")
    op.drop_index("ix_mergeundo_entity_type", table_name="mergeundo")
    op.drop_table("mergeundo")
    op.drop_index(
        "ix_reconciliationcase_status_type_operation_created",
        table_name="reconciliationcase",
    )
    op.drop_index("ix_textcontribution_person_role", table_name="textcontribution")
