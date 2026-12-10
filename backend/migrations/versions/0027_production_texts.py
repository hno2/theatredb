"""Allow a production to link to multiple texts via productiontext."""

import uuid

import sqlalchemy as sa
from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create productiontext, backfill from production.text_id, and drop production.text_id."""
    op.create_table(
        "productiontext",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("production_id", sa.Uuid(), sa.ForeignKey("production.id", ondelete="CASCADE"), nullable=False),
        sa.Column("text_id", sa.Uuid(), sa.ForeignKey("text.id", ondelete="CASCADE"), nullable=False),
        sa.UniqueConstraint("production_id", "text_id"),
    )
    op.create_index("ix_productiontext_production_id", "productiontext", ["production_id"])
    op.create_index("ix_productiontext_text_id", "productiontext", ["text_id"])
    op.create_index("ix_productiontext_text_production", "productiontext", ["text_id", "production_id"])

    connection = op.get_bind()
    rows = connection.execute(sa.text("SELECT id, text_id FROM production WHERE text_id IS NOT NULL")).fetchall()
    if rows:
        productiontext = sa.table(
            "productiontext",
            sa.column("id", sa.Uuid()),
            sa.column("production_id", sa.Uuid()),
            sa.column("text_id", sa.Uuid()),
        )
        connection.execute(
            productiontext.insert(),
            [
                {"id": uuid.uuid4(), "production_id": uuid.UUID(str(prod_id)), "text_id": uuid.UUID(str(text_id))}
                for prod_id, text_id in rows
            ],
        )

    op.drop_index("ix_production_text_id", table_name="production")
    with op.batch_alter_table("production") as batch_op:
        batch_op.drop_column("text_id")


def downgrade() -> None:
    """Restore single production.text_id (retaining one text per production) and drop productiontext."""
    with op.batch_alter_table("production") as batch_op:
        batch_op.add_column(
            sa.Column("text_id", sa.Uuid(), sa.ForeignKey("text.id", name="production_text_id_fkey"), nullable=True)
        )
    op.create_index("ix_production_text_id", "production", ["text_id"])

    connection = op.get_bind()
    seen: set[object] = set()
    rows = connection.execute(sa.text("SELECT production_id, text_id FROM productiontext ORDER BY id")).fetchall()
    for prod_id, text_id in rows:
        if prod_id in seen:
            continue
        seen.add(prod_id)
        connection.execute(
            sa.text("UPDATE production SET text_id = :text_id WHERE id = :prod_id"),
            {"text_id": text_id, "prod_id": prod_id},
        )

    op.drop_index("ix_productiontext_text_production", table_name="productiontext")
    op.drop_index("ix_productiontext_text_id", table_name="productiontext")
    op.drop_index("ix_productiontext_production_id", table_name="productiontext")
    op.drop_table("productiontext")
