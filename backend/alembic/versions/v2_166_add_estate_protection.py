"""Add estate protection flags to projects and kubernetes_clusters.

Revision ID: v2_166
Revises: v2_165

Adds ``is_protected BOOLEAN NOT NULL DEFAULT FALSE`` to ``projects`` and
``kubernetes_clusters`` and backfills shared flagship workspaces/clusters so
SA/SE operators and viewers can inspect the live estate without mutating or
deleting protected resources.
"""

import sqlalchemy as sa

from alembic import op

revision = "v2_166"
down_revision = "v2_165"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as b:
        b.add_column(sa.Column("is_protected", sa.Boolean(), nullable=False, server_default=sa.false()))

    with op.batch_alter_table("kubernetes_clusters") as b:
        b.add_column(sa.Column("is_protected", sa.Boolean(), nullable=False, server_default=sa.false()))

    projects_tbl = sa.table(
        "projects",
        sa.column("id", sa.Integer),
        sa.column("is_protected", sa.Boolean),
        sa.column("visibility", sa.String),
    )
    clusters_tbl = sa.table(
        "kubernetes_clusters",
        sa.column("id", sa.Integer),
        sa.column("project_id", sa.Integer),
        sa.column("is_protected", sa.Boolean),
    )

    protected_cluster_project_ids = sa.select(clusters_tbl.c.project_id).where(
        clusters_tbl.c.id.in_([1, 2, 4, 5]),
        clusters_tbl.c.project_id.is_not(None),
    )
    op.execute(
        projects_tbl.update()
        .where(
            sa.or_(
                projects_tbl.c.id.in_([1, 2, 3, 4, 7]),
                projects_tbl.c.id.in_(protected_cluster_project_ids),
            )
        )
        .values(is_protected=sa.true(), visibility="public")
    )
    op.execute(
        clusters_tbl.update()
        .where(clusters_tbl.c.id.in_([1, 2, 4, 5]))
        .values(is_protected=sa.true())
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.drop_column("kubernetes_clusters", "is_protected")
        op.drop_column("projects", "is_protected")
    else:
        with op.batch_alter_table("kubernetes_clusters") as b:
            b.drop_column("is_protected")
        with op.batch_alter_table("projects") as b:
            b.drop_column("is_protected")
