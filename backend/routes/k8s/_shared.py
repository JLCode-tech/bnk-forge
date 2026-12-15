"""
Shared helpers, serializers, and Pydantic models used across the k8s route modules.

Extracted from the monolithic kubernetes.py to avoid duplication.
"""

import base64
import logging
import subprocess
from typing import Literal

import yaml
from pydantic import BaseModel, model_validator

from models import KubernetesCluster
from services.kubernetes.auth_lifecycle import introspect_cluster_auth, validate_kubeconfig_security
from services.platform_context_service import PlatformContextService
from utils.provider_config import normalize_cloud_provider
from utils.validators import (
    validate_aws_region,
    validate_azure_region,
    validate_gcp_region,
    validate_ibm_region,
)

logger = logging.getLogger(__name__)


# ============================================================================
# DRY Serialization Helpers
# ============================================================================

def serialize_cluster(
    cluster: KubernetesCluster,
    include_project_id: bool = True,
    membership: "tuple[list[int], list[int]] | None" = None,
    include_bnk_config: bool = True,
) -> dict:
    """
    Serialize a KubernetesCluster to dict.
    DRY helper to avoid repeated serialization code.

    membership: pre-fetched (host_ids, dpu_ids) for BNK clusters in list
    contexts.  When provided, _serialize_bnk_config uses it directly instead
    of issuing per-cluster queries (eliminates the 2N pattern; ADR-424 finding C).

    include_bnk_config: when False, bnk_config is redacted (None). The
    ADR-424 bnk_config carries cross-project infrastructure membership
    (host_ids, dpu_ids, control_plane_host_id, tmfifo_pool_cidr); the global
    instance-wide list must not leak it to any viewer (#116). The
    project-scoped list and the per-cluster detail keep it (their callers
    are the surfaces that actually consume it).
    """
    platform_context = PlatformContextService.serialize_cluster_context(cluster)
    steady_state_auth_mode, ephemeral_exec_command = introspect_cluster_auth(cluster)
    meta = getattr(cluster, "meta_data", None)
    auth_handoff_warning = (
        meta.get("auth_handoff_warning")
        if isinstance(meta, dict) and isinstance(meta.get("auth_handoff_warning"), str)
        else None
    )

    result = {
        "id": cluster.id,
        "name": cluster.name,
        "context": cluster.context,
        "api_server": cluster.api_server,
        "cloud_provider": cluster.cloud_provider,
        "detected_platform_profile": platform_context.detected_platform_profile,
        "detected_platform_provider": platform_context.detected_platform_provider,
        "platform_capabilities": platform_context.platform_capabilities,
        "platform_constraints": platform_context.platform_constraints,
        "region": cluster.region,
        "account_id": cluster.account_id,
        "discovery_status": cluster.discovery_status,
        "default_namespace": cluster.default_namespace,
        "is_protected": bool(getattr(cluster, "is_protected", False)),
        "status": cluster.status,
        "version": cluster.version,
        "node_count": cluster.node_count,
        "connectivity_status": cluster.connectivity_status,
        "integration_status": cluster.integration_status,
        "zones": list(cluster.zones or []),
        "access_method": cluster.access_method,
        "steady_state_auth_mode": steady_state_auth_mode,
        "ephemeral_exec_command": ephemeral_exec_command,
        "auth_handoff_warning": auth_handoff_warning,
        "last_synced_at": cluster.last_synced_at.isoformat() if cluster.last_synced_at else None,
        "created_at": cluster.created_at.isoformat() if cluster.created_at else None,
        # SSH tunnel per-cluster config
        "ssh_tunnel_enabled": cluster.ssh_tunnel_enabled,
        "ssh_remote_k8s_host": cluster.ssh_remote_k8s_host,
        "ssh_remote_k8s_port": cluster.ssh_remote_k8s_port,
        # First-class SSH credential
        "ssh_credential_id": cluster.ssh_credential_id,
        "ssh_host_override": cluster.ssh_host_override,
        # Per-cluster prereq selection (NULL → defaults; locked entries are
        # always included in the effective set).
        "enabled_prerequisites": cluster.enabled_prerequisites,
        # ADR-478/494: release FK ids — deployable = intent (set at deploy time);
        # running = observed (set by discovery scan). Both nullable.
        "deployable_release_id": cluster.deployable_release_id,
        "running_release_id": cluster.running_release_id,
        # BNK multi-host cluster configuration side-table (ADR-424)
        "bnk_config": (
            _serialize_bnk_config(cluster, membership=membership)
            if include_bnk_config and getattr(cluster, "bnk_config", None)
            else None
        ),
    }
    if include_project_id:
        result["project_id"] = cluster.project_id
    return result


def _serialize_bnk_config(
    cluster: KubernetesCluster,
    membership: "tuple[list[int], list[int]] | None" = None,
) -> dict:
    """Serialize the ADR-424 BnkClusterConfig side-table plus live membership.

    host_ids/dpu_ids reflect the hosts/DPUs whose kubernetes_cluster_id points
    at this cluster; the member dialog seeds its selection from these instead of
    re-applying the B-all default (which would steal sibling clusters' members).
    Only invoked for BNK clusters (bnk_config present), so the extra membership
    queries never touch non-BNK clusters in list responses.

    membership: pre-fetched (host_ids, dpu_ids) from bulk_cluster_membership.
    When provided, no per-cluster queries are issued.  When None (single-cluster
    contexts such as GET or POST), queries via object_session (ADR-424 finding C).
    """
    cfg = cluster.bnk_config
    if membership is not None:
        host_ids, dpu_ids = membership
    else:
        from sqlalchemy.orm import object_session

        from models.bare_metal import BareMetalHost
        from models.dpu import Dpu

        host_ids = []
        dpu_ids = []
        session = object_session(cluster)
        if session is not None:
            host_ids = sorted(
                h.id for h in session.query(BareMetalHost.id)
                .filter(BareMetalHost.kubernetes_cluster_id == cluster.id).all()
            )
            dpu_ids = sorted(
                d.id for d in session.query(Dpu.id)
                .filter(Dpu.kubernetes_cluster_id == cluster.id).all()
            )
    return {
        "id": cfg.id,
        "cluster_id": cfg.cluster_id,
        "tmfifo_pool_cidr": cfg.tmfifo_pool_cidr,
        "join_transport": cfg.join_transport,
        "control_plane_host_id": cfg.control_plane_host_id,
        "host_ids": host_ids,
        "dpu_ids": dpu_ids,
    }


def run_kubectl(cmd, timeout: int = 30):
    """Execute kubectl command and return parsed YAML output.

    Args:
        cmd: Command list to execute
        timeout: Maximum seconds to wait (default 30s, see ADR-019)
    """
    try:
        output = subprocess.check_output(cmd, text=True, timeout=timeout)
        return yaml.safe_load(output)
    except subprocess.TimeoutExpired:
        logger.warning(f"kubectl command timed out after {timeout}s: {' '.join(cmd[:3])}...")
        return None
    except (subprocess.CalledProcessError, FileNotFoundError, Exception) as e:
        logger.warning(f"kubectl command failed: {e}")
        return None


# ============================================================================
# Pydantic Request Models — Cluster CRUD
# ============================================================================

def _prevalidate_b64_kubeconfig_security(kubeconfig_b64: str | None) -> None:
    """Reject forbidden `auth-provider` / `exec` shapes early at the API boundary."""
    if not kubeconfig_b64:
        return
    try:
        decoded = base64.b64decode(kubeconfig_b64).decode("utf-8")
        parsed = yaml.safe_load(decoded)
    except Exception:
        return
    if isinstance(parsed, dict):
        validate_kubeconfig_security(parsed)


class ClusterCreateRequest(BaseModel):
    """Request model for creating a Kubernetes cluster configuration."""
    name: str
    kubeconfig: str | None = None  # Base64 encoded kubeconfig YAML (optional when outbound_agent)
    cloud_provider: str | None = None  # aws, azure, gcp, ibm, on-prem, other
    region: str | None = None
    context: str | None = None  # kubectl context name (optional, will auto-detect)
    default_namespace: str | None = "default"
    steady_state_mode: Literal["service_account", "outbound_agent", "keep_kubeconfig"] = "service_account"
    # SSH tunnel: opt-in per-cluster toggle + remote K8s endpoint
    ssh_tunnel_enabled: bool | None = False
    ssh_remote_k8s_host: str | None = "localhost"
    ssh_remote_k8s_port: int | None = 6443
    ssh_credential_id: int | None = None  # First-class SSH credential
    # Optional: override the SSH endpoint host — use a different host than the credential's host
    # (e.g. kind cluster on a directly-reachable node that shares the same SSH key)
    ssh_host_override: str | None = None

    @model_validator(mode="after")
    def _validate_region(self):
        if self.steady_state_mode != "outbound_agent" and not self.kubeconfig:
            raise ValueError("kubeconfig is required unless steady_state_mode is 'outbound_agent'")
        _prevalidate_b64_kubeconfig_security(self.kubeconfig)
        # Canonicalize provider case so "IBM" == "ibm" everywhere downstream.
        self.cloud_provider = normalize_cloud_provider(self.cloud_provider)
        if self.cloud_provider in {"aws", "eks"}:
            validate_aws_region(self.region, field_name="region")
        if self.cloud_provider == "ibm":
            validate_ibm_region(self.region, field_name="region")
        if self.cloud_provider == "azure":
            validate_azure_region(self.region, field_name="region")
        if self.cloud_provider == "gcp":
            validate_gcp_region(self.region, field_name="region")
        return self


class ClusterUpdateRequest(BaseModel):
    """Request model for updating a Kubernetes cluster configuration."""
    name: str | None = None
    kubeconfig: str | None = None  # Base64 encoded kubeconfig YAML
    cloud_provider: str | None = None
    region: str | None = None
    context: str | None = None
    default_namespace: str | None = None
    steady_state_mode: Literal["service_account", "outbound_agent", "keep_kubeconfig"] | None = None
    # SSH tunnel
    ssh_tunnel_enabled: bool | None = None
    ssh_remote_k8s_host: str | None = None
    ssh_remote_k8s_port: int | None = None
    ssh_credential_id: int | None = None  # First-class SSH credential
    ssh_host_override: str | None = None
    # Per-cluster prereq selection — list of prereq IDs (e.g.
    # ["cert-manager", "multus", "storage"]). Pass an empty list to disable
    # all optional prereqs; pass None to leave the cluster's setting alone.
    enabled_prerequisites: list[str] | None = None

    @model_validator(mode="after")
    def _validate_region(self):
        _prevalidate_b64_kubeconfig_security(self.kubeconfig)
        # Canonicalize provider case so "IBM" == "ibm" everywhere downstream.
        self.cloud_provider = normalize_cloud_provider(self.cloud_provider)
        if self.cloud_provider in {"aws", "eks"}:
            validate_aws_region(self.region, field_name="region")
        if self.cloud_provider == "ibm":
            validate_ibm_region(self.region, field_name="region")
        if self.cloud_provider == "azure":
            validate_azure_region(self.region, field_name="region")
        if self.cloud_provider == "gcp":
            validate_gcp_region(self.region, field_name="region")
        return self


class DetectClustersRequest(BaseModel):
    """Optional steady-state auth handoff preference for cloud/module cluster discovery."""
    steady_state_mode: Literal["service_account", "outbound_agent", "keep_kubeconfig"] = "service_account"


# ============================================================================
# Pydantic Request Models — Resource Operations
# ============================================================================

class ResourceCreateRequest(BaseModel):
    """Request model for creating a Kubernetes resource."""
    resource_yaml: str  # YAML definition of the resource
    namespace: str | None = None
    dry_run: bool = False


class ResourceUpdateRequest(BaseModel):
    """Request model for updating a Kubernetes resource."""
    resource_yaml: str  # YAML definition of the resource
    namespace: str | None = None
    dry_run: bool = False


class ResourceDeleteRequest(BaseModel):
    """Request model for deleting a Kubernetes resource."""
    namespace: str | None = None
    dry_run: bool = False


class ScaleDeploymentRequest(BaseModel):
    """Request model for scaling a deployment."""
    replicas: int
    namespace: str


class ResourcePatchRequest(BaseModel):
    """Request model for patching a Kubernetes resource."""
    patch_data: dict
    namespace: str | None = None
    patch_type: str = "strategic"  # strategic, merge, or json


class LabelResourceRequest(BaseModel):
    """Request model for labeling a resource."""
    labels: dict
    namespace: str | None = None
    overwrite: bool = False


class AnnotateResourceRequest(BaseModel):
    """Request model for annotating a resource."""
    annotations: dict
    namespace: str | None = None
    overwrite: bool = False


# ============================================================================
# Pydantic Request Models — Cluster Scanner
# ============================================================================

class AdaptiveModuleRequest(BaseModel):
    """Request model for adaptive module selection."""
    template_slug: str | None = None         # Stack template to plan for (e.g., "f5-bnk-2.2")
    module_paths: list[str] | None = None    # Or an explicit list of module paths
    sizing_profile: str | None = None        # "lab" applies #387 part C NON-PRODUCTION f5-tmm sizing overrides
