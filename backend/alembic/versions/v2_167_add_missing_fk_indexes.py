"""Add missing foreign-key indexes for high-cardinality joins and ON DELETE cascades.

Revision ID: v2_167
Revises: v2_166

Adds plain btree indexes matching ORM ``index=True`` declarations across
high-cardinality foreign-key columns (audit_logs, drift_checks,
module_state_transitions, config_snapshots, kubernetes_clusters,
alert_history, projects, bare_metal_hosts, bare_metal_deployments).
Guarded with ``if_not_exists=True`` / ``if_exists=True`` for idempotent replay.
"""

import sqlalchemy as sa  # noqa: F401 — imported for symmetry with other migrations

from alembic import op

revision = "v2_167"
down_revision = "v2_166"
branch_labels = None
depends_on = None

_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("ix_alert_history_project_id", "alert_history", "project_id"),
    ("ix_alert_history_cluster_id", "alert_history", "cluster_id"),
    ("ix_audit_logs_user_id", "audit_logs", "user_id"),
    ("ix_bare_metal_deployments_deployable_release_id", "bare_metal_deployments", "deployable_release_id"),
    ("ix_bare_metal_hosts_ssh_credential_id", "bare_metal_hosts", "ssh_credential_id"),
    ("ix_bare_metal_hosts_dpu_credential_id", "bare_metal_hosts", "dpu_credential_id"),
    ("ix_bare_metal_hosts_version_profile_id", "bare_metal_hosts", "version_profile_id"),
    ("ix_bare_metal_hosts_kubernetes_cluster_id", "bare_metal_hosts", "kubernetes_cluster_id"),
    ("ix_config_snapshots_cluster_id", "config_snapshots", "cluster_id"),
    ("ix_drift_checks_task_id", "drift_checks", "task_id"),
    ("ix_kubernetes_clusters_ssh_credential_id", "kubernetes_clusters", "ssh_credential_id"),
    ("ix_kubernetes_clusters_ssh_credential_template_id", "kubernetes_clusters", "ssh_credential_template_id"),
    ("ix_kubernetes_clusters_deployable_release_id", "kubernetes_clusters", "deployable_release_id"),
    ("ix_kubernetes_clusters_running_release_id", "kubernetes_clusters", "running_release_id"),
    ("ix_module_state_transitions_task_id", "module_state_transitions", "task_id"),
    ("ix_projects_credential_template_id", "projects", "credential_template_id"),
    ("ix_projects_ssh_credential_id", "projects", "ssh_credential_id"),
)


def upgrade() -> None:
    for idx_name, table_name, col_name in _INDEXES:
        op.create_index(idx_name, table_name, [col_name], unique=False, if_not_exists=True)


def downgrade() -> None:
    for idx_name, table_name, _col_name in reversed(_INDEXES):
        op.drop_index(idx_name, table_name=table_name, if_exists=True)
