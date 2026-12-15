"""Index media by bulletin

Listing the media of a bulletin, and searching the documents of chosen bulletins,
read media by bulletin_id. Without an index each read scans the whole table.

Revision ID: b6d1f3a9e2c7
Revises: c4e8a1d2f7b3
Create Date: 2026-12-15
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "b6d1f3a9e2c7"
down_revision = "c4e8a1d2f7b3"
branch_labels = None
depends_on = None


def upgrade():
    # IF NOT EXISTS: some installs already built this index by hand
    op.execute("CREATE INDEX IF NOT EXISTS ix_media_bulletin_id ON media (bulletin_id)")


def downgrade():
    # Left in place: the index may be older than this migration, and nothing depends on its absence
    pass
