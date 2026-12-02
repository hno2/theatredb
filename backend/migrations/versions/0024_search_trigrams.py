"""Index deterministic accent/umlaut folding and public trigram search."""

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None

SEARCH_COLUMNS = {
    "organization": ("name", "address_locality", "address_country"),
    "production": ("name",),
    "person": ("name",),
    "text": ("title",),
    "texttitle": ("title",),
}


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute(r"""
        CREATE FUNCTION search_fold(value text) RETURNS text
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
            SELECT replace(replace(replace(replace(
                regexp_replace(normalize(lower(value), NFKD), U&'[\0300-\036f]', '', 'g'),
                U&'\00df', 'ss'), 'ae', 'a'), 'oe', 'o'), 'ue', 'u')
        $$
    """)
    for table, columns in SEARCH_COLUMNS.items():
        for column in columns:
            op.create_index(
                f"ix_{table}_search_{column}",
                table,
                [sa.func.search_fold(sa.column(column)).label("search_value")],
                postgresql_using="gin",
                postgresql_ops={"search_value": "gin_trgm_ops"},
            )


def downgrade() -> None:
    for table, columns in reversed(SEARCH_COLUMNS.items()):
        for column in reversed(columns):
            op.drop_index(f"ix_{table}_search_{column}", table_name=table)
    op.execute("DROP FUNCTION search_fold(text)")
    # pg_trgm may be shared with other applications; leave it installed.
