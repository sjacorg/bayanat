"""Index media by file name

Serving or signing a media file looks it up by file name. Without an index each
lookup scans the whole media table.

Revision ID: a9d3e5f71c24
Revises: c4e8a1d2f7b3
Create Date: 2026-12-19
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "a9d3e5f71c24"
down_revision = "c4e8a1d2f7b3"
branch_labels = None
depends_on = None

_VALID = """
    SELECT indisvalid FROM pg_index
    WHERE indexrelid = to_regclass('ix_media_media_file') AND indrelid = 'media'::regclass
"""


def upgrade():
    # CONCURRENTLY: media stays readable and writable while a large table is indexed.
    # IF NOT EXISTS: some installs already built this index by hand. An interrupted
    # concurrent build leaves an invalid index that IF NOT EXISTS would keep forever,
    # so such a leftover is dropped and built again.
    conn = op.get_bind()
    with op.get_context().autocommit_block():
        if conn.exec_driver_sql(_VALID).scalar() is False:
            conn.exec_driver_sql("DROP INDEX CONCURRENTLY ix_media_media_file")
        conn.exec_driver_sql(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_media_media_file ON media (media_file)"
        )
        if conn.exec_driver_sql(_VALID).scalar() is not True:
            raise RuntimeError("ix_media_media_file was not built; run the upgrade again")


def downgrade():
    # Left in place: the index may be older than this migration, and nothing depends on its absence
    pass
