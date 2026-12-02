"""Add tree_sha256 (synced module directory digest) to module_library.

Revision ID: v2_164
Revises: v2_163

GAP E3: ModuleSyncService records a deterministic SHA-256 over every synced
module directory (sorted relative paths + file bytes). Execution verifies the
materialized source tree against it and fails closed on drift. NULL marks a
legacy row synced before the digest existed. sibling_tree_digests records the
digests of in-repo ../sibling trees a module co-fetches at execution.
"""
import sqlalchemy as sa

from alembic import op

revision = "v2_164"
down_revision = "v2_163"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("module_library") as batch:
        batch.add_column(sa.Column("tree_sha256", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("sibling_tree_digests", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("module_library") as batch:
        batch.drop_column("sibling_tree_digests")
        batch.drop_column("tree_sha256")
