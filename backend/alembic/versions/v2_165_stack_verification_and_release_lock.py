"""Add honest verification lifecycle and release-lock columns to stack_instances.

Revision ID: v2_165
Revises: v2_164

Package C (GAP C1 + GAP C2):
- Tracks 4 distinct verification flags (infrastructure_created, bnk_ready,
  licensed, traffic_verified), verification_stage, and sanitized non-secret
  verification_summary JSON on stack_instances.
- Persists resolve-once BNK release-lock fields (deployable_release_id FK ->
  bnk_deployable_release.id ON DELETE SET NULL, release_selector,
  locked_resolved_tag, locked_manifest_digest, locked_archive_sha256,
  locked_bom_sha256, release_lock_revision, release_locked_at) on stack_instances.
"""

import sqlalchemy as sa

from alembic import op

revision = "v2_165"
down_revision = "v2_164"
branch_labels = None
depends_on = None

_FK_NAME = "fk_stack_instances_deployable_release_id"


def upgrade() -> None:
    with op.batch_alter_table("stack_instances") as b:
        b.add_column(sa.Column("infrastructure_created", sa.Boolean(), nullable=False, server_default=sa.false()))
        b.add_column(sa.Column("bnk_ready", sa.Boolean(), nullable=False, server_default=sa.false()))
        b.add_column(sa.Column("licensed", sa.Boolean(), nullable=False, server_default=sa.false()))
        b.add_column(sa.Column("traffic_verified", sa.Boolean(), nullable=False, server_default=sa.false()))
        b.add_column(
            sa.Column("verification_stage", sa.String(length=50), nullable=False, server_default="unverified")
        )
        b.add_column(sa.Column("verification_summary", sa.JSON(), nullable=True))
        b.add_column(sa.Column("deployable_release_id", sa.Integer(), nullable=True))
        b.add_column(sa.Column("release_selector", sa.String(length=100), nullable=True))
        b.add_column(sa.Column("locked_resolved_tag", sa.String(length=255), nullable=True))
        b.add_column(sa.Column("locked_manifest_digest", sa.String(length=128), nullable=True))
        b.add_column(sa.Column("locked_archive_sha256", sa.String(length=64), nullable=True))
        b.add_column(sa.Column("locked_bom_sha256", sa.String(length=64), nullable=True))
        b.add_column(sa.Column("release_lock_revision", sa.String(length=64), nullable=True))
        b.add_column(sa.Column("release_locked_at", sa.DateTime(timezone=True), nullable=True))
        b.create_foreign_key(
            _FK_NAME,
            "bnk_deployable_release",
            ["deployable_release_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    bind = op.get_bind()
    cols = [
        "release_locked_at",
        "release_lock_revision",
        "locked_bom_sha256",
        "locked_archive_sha256",
        "locked_manifest_digest",
        "locked_resolved_tag",
        "release_selector",
        "deployable_release_id",
        "verification_summary",
        "verification_stage",
        "traffic_verified",
        "licensed",
        "bnk_ready",
        "infrastructure_created",
    ]
    if bind.dialect.name == "postgresql":
        op.drop_constraint(_FK_NAME, "stack_instances", type_="foreignkey")
        for col in cols:
            op.drop_column("stack_instances", col)
    else:
        with op.batch_alter_table("stack_instances") as b:
            for col in cols:
                b.drop_column(col)
