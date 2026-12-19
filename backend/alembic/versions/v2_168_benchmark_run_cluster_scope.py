"""Add persisted cluster_id and project_id scope columns to benchmark_runs.

Revision ID: v2_168
Revises: v2_167

Persists ``cluster_id`` and ``project_id`` directly on ``benchmark_runs`` (with
``ON DELETE SET NULL``) so deleting a temporary or simulated ``BenchmarkTarget``
never erases historical cluster run counts or cluster-scoped run queries.
Backfills existing rows from ``benchmark_targets``, ``benchmark_agents``
(``incluster-cluster-<id>`` / ``tags.cluster_id``), and ``kubernetes_clusters``.
"""

from __future__ import annotations

import json
import re

import sqlalchemy as sa

from alembic import op

revision = "v2_168"
down_revision = "v2_167"
branch_labels = None
depends_on = None

_FK_CLUSTER = "fk_benchmark_runs_cluster_id"
_FK_PROJECT = "fk_benchmark_runs_project_id"
_IX_CLUSTER = "ix_benchmark_runs_cluster_id"
_IX_PROJECT = "ix_benchmark_runs_project_id"
_INCLUSTER_RE = re.compile(r"^incluster-cluster-(\d+)$")


def _extract_tag_cluster_id(raw_tags: object) -> int | None:
    data = raw_tags
    if isinstance(raw_tags, str):
        try:
            data = json.loads(raw_tags)
        except Exception:
            return None
    if isinstance(data, dict):
        val = data.get("cluster_id")
        if isinstance(val, int):
            return val
        if isinstance(val, str) and val.isdigit():
            return int(val)
    return None


def upgrade() -> None:
    with op.batch_alter_table("benchmark_runs") as b:
        b.add_column(sa.Column("cluster_id", sa.Integer(), nullable=True))
        b.add_column(sa.Column("project_id", sa.Integer(), nullable=True))
        b.create_foreign_key(
            _FK_CLUSTER,
            "kubernetes_clusters",
            ["cluster_id"],
            ["id"],
            ondelete="SET NULL",
        )
        b.create_foreign_key(
            _FK_PROJECT,
            "projects",
            ["project_id"],
            ["id"],
            ondelete="SET NULL",
        )

    op.create_index(_IX_CLUSTER, "benchmark_runs", ["cluster_id"], unique=False, if_not_exists=True)
    op.create_index(_IX_PROJECT, "benchmark_runs", ["project_id"], unique=False, if_not_exists=True)

    bind = op.get_bind()
    cluster_rows = bind.execute(sa.text("SELECT id, project_id FROM kubernetes_clusters")).fetchall()
    valid_clusters: dict[int, int | None] = {int(r[0]): (int(r[1]) if r[1] is not None else None) for r in cluster_rows}
    valid_projects: set[int] = {
        int(r[0]) for r in bind.execute(sa.text("SELECT id FROM projects")).fetchall()
    }
    target_clusters: dict[int, int] = {
        int(r[0]): int(r[1])
        for r in bind.execute(sa.text("SELECT id, cluster_id FROM benchmark_targets")).fetchall()
        if r[1] is not None and int(r[1]) in valid_clusters
    }
    agent_info: dict[int, tuple[int | None, int | None]] = {}
    for row in bind.execute(sa.text("SELECT id, name, project_id, tags FROM benchmark_agents")).fetchall():
        aid = int(row[0])
        aname = str(row[1] or "")
        aproj = int(row[2]) if row[2] is not None and int(row[2]) in valid_projects else None
        acid = _extract_tag_cluster_id(row[3])
        if acid is None:
            m = _INCLUSTER_RE.match(aname)
            if m:
                acid = int(m.group(1))
        if acid is not None and acid not in valid_clusters:
            acid = None
        agent_info[aid] = (acid, aproj)

    run_rows = bind.execute(
        sa.text("SELECT id, target_id, agent_id, tags, cluster_id, project_id FROM benchmark_runs")
    ).fetchall()
    for r in run_rows:
        rid = int(r[0])
        tid = int(r[1]) if r[1] is not None else None
        aid = int(r[2]) if r[2] is not None else None
        cid = int(r[4]) if r[4] is not None else None
        pid = int(r[5]) if r[5] is not None else None

        if cid is None and tid is not None:
            cid = target_clusters.get(tid)
        if cid is None:
            tag_cid = _extract_tag_cluster_id(r[3])
            if tag_cid is not None and tag_cid in valid_clusters:
                cid = tag_cid
        if cid is None and aid is not None:
            cid = agent_info.get(aid, (None, None))[0]

        if pid is None and cid is not None:
            cproj = valid_clusters.get(cid)
            if cproj is not None and cproj in valid_projects:
                pid = cproj
        if pid is None and aid is not None:
            pid = agent_info.get(aid, (None, None))[1]

        if cid != r[4] or pid != r[5]:
            bind.execute(
                sa.text("UPDATE benchmark_runs SET cluster_id = :cid, project_id = :pid WHERE id = :rid"),
                {"cid": cid, "pid": pid, "rid": rid},
            )


def downgrade() -> None:
    bind = op.get_bind()
    op.drop_index(_IX_PROJECT, table_name="benchmark_runs", if_exists=True)
    op.drop_index(_IX_CLUSTER, table_name="benchmark_runs", if_exists=True)
    if bind.dialect.name == "postgresql":
        op.drop_constraint(_FK_PROJECT, "benchmark_runs", type_="foreignkey")
        op.drop_constraint(_FK_CLUSTER, "benchmark_runs", type_="foreignkey")
        op.drop_column("benchmark_runs", "project_id")
        op.drop_column("benchmark_runs", "cluster_id")
    else:
        with op.batch_alter_table("benchmark_runs") as b:
            b.drop_column("project_id")
            b.drop_column("cluster_id")
