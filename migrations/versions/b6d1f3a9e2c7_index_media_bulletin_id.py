"""Index media by bulletin

Listing the media of a bulletin, and searching the documents of chosen bulletins,
read media by bulletin_id. Without an index each read scans the whole table.

Revision ID: b6d1f3a9e2c7
Revises: a9d3e5f71c24
Create Date: 2026-12-15
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "b6d1f3a9e2c7"
down_revision = "a9d3e5f71c24"
branch_labels = None
depends_on = None


_VALID = """
    SELECT indisvalid FROM pg_index
    WHERE indexrelid = to_regclass('ix_media_bulletin_id') AND indrelid = 'media'::regclass
"""


def upgrade():
    # CONCURRENTLY: media stays readable and writable while a large table is indexed.
    # IF NOT EXISTS: some installs already built this index by hand. An interrupted
    # concurrent build leaves an invalid index that IF NOT EXISTS would keep forever,
    # so such a leftover is dropped and built again.
    conn = op.get_bind()
    with op.get_context().autocommit_block():
        if conn.exec_driver_sql(_VALID).scalar() is False:
            conn.exec_driver_sql("DROP INDEX CONCURRENTLY ix_media_bulletin_id")
        conn.exec_driver_sql(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_media_bulletin_id ON media (bulletin_id)"
        )
        if conn.exec_driver_sql(_VALID).scalar() is not True:
            raise RuntimeError("ix_media_bulletin_id was not built; run the upgrade again")


def downgrade():
    # Left in place: the index may be older than this migration, and nothing depends on its absence
    pass
