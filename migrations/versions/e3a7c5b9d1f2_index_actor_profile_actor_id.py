"""Index actor profiles by actor

Loading an actor's profiles, and embedding actors for search by meaning, read
actor_profile by actor_id. Without an index each read scans the whole table.

Revision ID: e3a7c5b9d1f2
Revises: b6d1f3a9e2c7
Create Date: 2026-12-17
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "e3a7c5b9d1f2"
down_revision = "b6d1f3a9e2c7"
branch_labels = None
depends_on = None


def upgrade():
    # IF NOT EXISTS: some installs already built this index by hand
    op.execute("CREATE INDEX IF NOT EXISTS ix_actor_profile_actor_id ON actor_profile (actor_id)")


def downgrade():
    # Left in place: the index may be older than this migration, and nothing depends on its absence
    pass
