"""
Kubernetes Cluster Management routes.

Thin HTTP handlers delegating to ClusterManagementService and KubernetesService.
"""

import logging
import time
from threading import Lock

from fastapi import APIRouter, Body, Depends
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from core.cache import cache
from core.errors import NotFoundError, handle_route_errors
from core.k8s_resource_registry import list_resource_types
from database import get_db
from models import KubernetesCluster, User
from routes.auth import (
    ROLE_ADMIN,
    effective_role,
    is_cluster_readable,
    require_cluster_explore,
    require_cluster_mutable,
    require_cluster_owner,
    require_cluster_read_access,
    require_project_owner,
    require_project_read_access,
    require_viewer,
)
from routes.k8s._shared import (
    AdaptiveModuleRequest,
    ClusterCreateRequest,
    ClusterUpdateRequest,
    DetectClustersRequest,
)
from schemas.k8s import (
    BatchConnectivityResponse,
    BnkClusterConfigCreateRequest,
    BnkClusterConfigSummary,
    BnkClusterMemberAssignRequest,
    BnkClusterMemberAssignResponse,
    ClusterConnectionTestResponse,
    ClusterConnectivityResponse,
    ClusterCreateResponse,
    ClusterDetailResponse,
    ClusterListResponse,
    ClusterOperationResponse,
    ClusterRefreshResponse,
    ClusterScanEnvelope,
    ClusterSummary,
    HugePagesDeployRequest,
    HugePagesDeployResponse,
    NamespaceListResponse,
    NodeCountResponse,
    NodeReadinessProbeRequest,
    NodeReadinessProbeResponse,
    ResourceTypeCatalogResponse,
    ServiceAccountHandoffResponse,
)
from services.cluster_discovery_service import ClusterDiscoveryService
from services.cluster_management_service import ClusterManagementService
from services.kubernetes_service import KubernetesService
from tasks.cluster_scan_task import enqueue_cluster_scan

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["k8s-clusters"])


# ============================================================================
# Cluster CRUD
# ============================================================================


@router.post("/projects/{project_id}/k8s/clusters/detect-eks")
@handle_route_errors("detect managed clusters")
def detect_and_register_eks_clusters(
    project_id: int,
    request: DetectClustersRequest | None = Body(default=None),
    user: User = Depends(require_project_owner),
    db: Session = Depends(get_db),
):
    """Detect deployed managed-cluster modules in the project and register them (owner or admin only)."""
    svc = ClusterManagementService(db)
    result = (
        svc.detect_managed_clusters(project_id, steady_state_mode=request.steady_state_mode)
        if request is not None
        else svc.detect_managed_clusters(project_id)
    )
    db.commit()
    return result


@router.post("/projects/{project_id}/k8s/clusters/detect-credentials")
@handle_route_errors("detect clusters from credentials")
def detect_and_register_clusters_from_credentials(
    project_id: int,
    request: DetectClustersRequest | None = Body(default=None),
    user: User = Depends(require_project_owner),
    db: Session = Depends(get_db),
):
    """Discover Kubernetes clusters via the project's bound cloud credential template."""
    svc = ClusterDiscoveryService(db)
    result = (
        svc.detect_clusters_from_credentials(project_id, steady_state_mode=request.steady_state_mode)
        if request is not None
        else svc.detect_clusters_from_credentials(project_id)
    )
    db.commit()
    for cluster in result["registered"]:
        enqueue_cluster_scan(cluster["id"])
    return result


@router.post("/projects/{project_id}/k8s/clusters", response_model=ClusterCreateResponse)
@handle_route_errors("add cluster")
def add_cluster_to_project(
    project_id: int,
    cluster_data: ClusterCreateRequest,
    user: User = Depends(require_project_owner),
    db: Session = Depends(get_db),
):
    """Add a Kubernetes cluster configuration to a project (owner or admin only)."""
    result = ClusterManagementService(db).create_cluster(project_id, cluster_data)
    db.commit()
    enqueue_cluster_scan(result["id"])
    if isinstance(result, dict) and "is_protected" not in result:
        result = {**result, "is_protected": False}
    return result


@router.get("/k8s/clusters", response_model=ClusterListResponse)
@handle_route_errors("list all clusters")
def list_all_clusters(user: User = Depends(require_viewer), db: Session = Depends(get_db)):
    """List all readable Kubernetes clusters (global)."""
    result = ClusterManagementService(db).list_all_clusters()
    if effective_role(user) == ROLE_ADMIN and getattr(user, "request_project_ids", None) is None:
        return result
    readable_ids = {
        c.id
        for c in db.query(KubernetesCluster).all()
        if is_cluster_readable(user, c, db)
    }
    visible = [item for item in result.get("clusters", []) if item.get("id") in readable_ids]
    return {"clusters": visible, "count": len(visible)}


@router.get("/k8s/clusters/connectivity", response_model=BatchConnectivityResponse)
@handle_route_errors("batch connectivity check")
def batch_connectivity_check(user: User = Depends(require_viewer), db: Session = Depends(get_db)):
    """Probe connectivity for all readable clusters in parallel. Fast, lightweight network check."""
    from services.connectivity_probe_service import ConnectivityProbeService

    if effective_role(user) == ROLE_ADMIN and getattr(user, "request_project_ids", None) is None:
        return ConnectivityProbeService(db, release_session=True).probe_all_clusters()
    readable = [c for c in db.query(KubernetesCluster).all() if is_cluster_readable(user, c, db)]
    return ConnectivityProbeService(db, release_session=True)._probe_clusters_batch(readable)


@router.get(
    "/projects/{project_id}/connectivity",
    response_model=BatchConnectivityResponse,
    dependencies=[Depends(require_project_read_access)],
)
@handle_route_errors("project batch connectivity check")
def project_batch_connectivity_check(project_id: int, db: Session = Depends(get_db)):
    """Probe connectivity for all clusters in a project in parallel."""
    from services.connectivity_probe_service import ConnectivityProbeService

    return ConnectivityProbeService(db, release_session=True).probe_project_clusters(project_id)


@router.get(
    "/projects/{project_id}/k8s/clusters",
    response_model=ClusterListResponse,
    dependencies=[Depends(require_project_read_access)],
)
@handle_route_errors("list project clusters")
def list_project_clusters(project_id: int, db: Session = Depends(get_db)):
    """List all Kubernetes clusters for a project."""
    return ClusterManagementService(db).list_project_clusters(project_id)


@router.get(
    "/k8s/clusters/{cluster_id}",
    response_model=ClusterDetailResponse,
    dependencies=[Depends(require_cluster_read_access)],
)
@handle_route_errors("get cluster details")
def get_cluster_details(cluster_id: int, db: Session = Depends(get_db)):
    """Get cluster details."""
    detail = ClusterManagementService(db).get_cluster_details(cluster_id)
    if isinstance(detail, dict) and "is_protected" not in detail:
        cluster = db.get(KubernetesCluster, cluster_id)
        detail = {**detail, "is_protected": bool(cluster.is_protected) if cluster else False}
    return detail


@router.put("/k8s/clusters/{cluster_id}", response_model=ClusterSummary)
@handle_route_errors("update cluster")
def update_cluster(
    cluster_id: int,
    cluster_data: ClusterUpdateRequest,
    user: User = Depends(require_cluster_owner),
    db: Session = Depends(get_db),
):
    """Update cluster configuration (owner or admin only)."""
    result = ClusterManagementService(db).update_cluster(cluster_id, cluster_data)
    db.commit()
    enqueue_cluster_scan(cluster_id)
    return result


@router.delete("/k8s/clusters/{cluster_id}", response_model=ClusterOperationResponse)
@handle_route_errors("delete cluster")
def delete_cluster(cluster_id: int, user: User = Depends(require_cluster_owner), db: Session = Depends(get_db)):
    """Delete cluster configuration (owner or admin only)."""
    result = ClusterManagementService(db).delete_cluster(cluster_id)
    db.commit()
    return result


@router.delete("/projects/{project_id}/k8s/clusters/{cluster_id}", response_model=ClusterOperationResponse)
@handle_route_errors("delete project cluster")
def delete_project_cluster(
    project_id: int,
    cluster_id: int,
    user: User = Depends(require_cluster_owner),
    db: Session = Depends(get_db),
):
    """Delete a cluster of this project (owner or admin only); 404 if it belongs elsewhere."""
    cluster = db.get(KubernetesCluster, cluster_id)
    if cluster is None or cluster.project_id != project_id:
        raise NotFoundError("cluster", cluster_id)
    result = ClusterManagementService(db).delete_cluster(cluster_id)
    db.commit()
    return result


# ============================================================================
# Cluster Operations (delegated to KubernetesService)
# ============================================================================


@router.post("/k8s/clusters/{cluster_id}/refresh-kubeconfig", response_model=ClusterRefreshResponse)
@handle_route_errors("refresh kubeconfig")
def refresh_cluster_kubeconfig(
    cluster_id: int, user: User = Depends(require_cluster_owner), db: Session = Depends(get_db)
):
    """Refresh kubeconfig — EKS via AWS CLI or on-prem via SSH probe (owner or admin only)."""
    result = ClusterManagementService(db).refresh_kubeconfig(cluster_id)
    db.commit()
    enqueue_cluster_scan(cluster_id)
    return result


@router.post(
    "/k8s/clusters/{cluster_id}/bootstrap-service-account",
    response_model=ServiceAccountHandoffResponse,
)
@handle_route_errors("bootstrap cluster service account")
def bootstrap_cluster_service_account(
    cluster_id: int,
    user: User = Depends(require_cluster_mutable),
    db: Session = Depends(get_db),
):
    """Upgrade a cluster credential to a 24/7 static K8s ServiceAccount token (mutable access required)."""
    result = ClusterManagementService(db).bootstrap_service_account(cluster_id)
    db.commit()
    enqueue_cluster_scan(cluster_id)
    return result


@router.post(
    "/k8s/clusters/{cluster_id}/rotate-service-account",
    response_model=ServiceAccountHandoffResponse,
)
@handle_route_errors("rotate cluster service account")
def rotate_cluster_service_account(
    cluster_id: int,
    user: User = Depends(require_cluster_mutable),
    db: Session = Depends(get_db),
):
    """Zero-downtime rotate a cluster's 24/7 K8s ServiceAccount token (mutable access required)."""
    result = ClusterManagementService(db).rotate_service_account(cluster_id)
    db.commit()
    enqueue_cluster_scan(cluster_id)
    return result


@router.post("/k8s/clusters/{cluster_id}/test", response_model=ClusterConnectionTestResponse)
@handle_route_errors("test cluster connection")
def test_cluster_connection(
    cluster_id: int, user: User = Depends(require_cluster_explore), db: Session = Depends(get_db)
):
    """Test connection to Kubernetes cluster (SA-SE or admin on readable cluster)."""
    return KubernetesService(db).test_connection(cluster_id)


@router.get(
    "/k8s/clusters/{cluster_id}/namespaces",
    response_model=NamespaceListResponse,
    dependencies=[Depends(require_cluster_read_access)],
)
@handle_route_errors("list cluster namespaces")
def list_cluster_namespaces(cluster_id: int, force: bool = False, db: Session = Depends(get_db)):
    """List all namespaces in a cluster."""
    k8s_service = KubernetesService(db)
    namespaces = k8s_service.list_namespaces(cluster_id, force=force)
    namespace_objects = [{"name": ns, "status": "Active", "created_at": None} for ns in namespaces]
    return {"namespaces": namespace_objects, "count": len(namespace_objects), "cluster_id": cluster_id}


@router.get(
    "/k8s/clusters/{cluster_id}/nodes/count",
    response_model=NodeCountResponse,
    dependencies=[Depends(require_cluster_read_access)],
)
@handle_route_errors("get cluster node count")
def get_cluster_node_count(cluster_id: int, force: bool = False, db: Session = Depends(get_db)):
    """Get the total number of nodes in a cluster."""
    return {"cluster_id": cluster_id, "node_count": KubernetesService(db).get_node_count(cluster_id, force=force)}


@router.get("/k8s/resource-types", response_model=ResourceTypeCatalogResponse, dependencies=[Depends(require_viewer)])
@handle_route_errors("list resource types")
def list_supported_resource_types():
    """List all supported Kubernetes resource types."""
    resource_types = list_resource_types()
    result = []
    for key, rt in resource_types.items():
        result.append(
            {
                "key": key,
                "kind": rt.kind,
                "api_group": rt.api_group,
                "api_version": rt.api_version,
                "plural": rt.plural,
                "namespaced": rt.namespaced,
                "display_name": rt.display_name,
                "description": rt.description,
                "category": rt.category,
            }
        )
    result.sort(key=lambda x: (x["category"], x["display_name"]))
    return {"resource_types": result, "count": len(result)}


# ============================================================================
# Cluster Connectivity Probes
# ============================================================================


@router.get(
    "/k8s/clusters/{cluster_id}/connectivity",
    response_model=ClusterConnectivityResponse,
    dependencies=[Depends(require_cluster_read_access)],
)
@handle_route_errors("cluster connectivity check")
def check_cluster_connectivity(cluster_id: int, db: Session = Depends(get_db)):
    """Probe connectivity to a single cluster. Tests ICMP, TCP port, and K8s API."""
    from services.connectivity_probe_service import ConnectivityProbeService

    return ConnectivityProbeService(db, release_session=True).probe_cluster(cluster_id)


# ============================================================================
# Cluster Scanner & Adaptive Module Planning
# ============================================================================

# Per-cluster cache of scan results. The scanner does ~25 K8s API calls and
# transfers the full CRD list (~15 MB on mature clusters), so a single scan
# can take 30–60s on real fleets. Cache per cluster for ten minutes — scan
# results (installed prerequisites, BNK install state, platform profile)
# don't change on a minute scale, and the user-initiated "Rescan" action
# always bypasses the cache by passing force=true.
_SCAN_CACHE_TTL_SEC = 600.0
_scan_cache: dict[int, tuple[float, dict]] = {}
_scan_cache_lock = Lock()


@router.get(
    "/k8s/clusters/{cluster_id}/scan",
    response_model=ClusterScanEnvelope | None,
    dependencies=[Depends(require_cluster_read_access)],
)
@handle_route_errors("get cluster scan")
def get_cluster_scan(cluster_id: int, db: Session = Depends(get_db)):
    """Return last stored scan results for a readable cluster without triggering a live scan."""
    now = time.monotonic()
    with _scan_cache_lock:
        cached = _scan_cache.get(cluster_id)
        if cached and (now - cached[0]) < _SCAN_CACHE_TTL_SEC:
            return cached[1]
    try:
        shared_cached = cache.get(f"cluster_scan:{cluster_id}")
        if isinstance(shared_cached, dict):
            return shared_cached
    except Exception:
        pass
    cluster = db.get(KubernetesCluster, cluster_id)
    if cluster is None:
        raise NotFoundError("cluster", cluster_id)
    if isinstance(cluster.meta_data, dict) and isinstance(cluster.meta_data.get("last_scan"), dict):
        return cluster.meta_data["last_scan"]
    return None


@router.post("/k8s/clusters/{cluster_id}/scan", response_model=ClusterScanEnvelope)
@handle_route_errors("scan cluster")
def scan_cluster(
    cluster_id: int,
    force: bool = False,
    user: User = Depends(require_cluster_explore),
    db: Session = Depends(get_db),
):
    """Scan a cluster to detect installed prerequisites and BNK components (SA-SE or admin on readable cluster).

    Results are cached per cluster for ~10 minutes. Pass `?force=true` to bypass
    the cache and run a fresh scan (used by the "Rescan" action in the UI).
    """
    from services.cluster_scanner import ClusterScanner

    now = time.monotonic()
    if not force:
        with _scan_cache_lock:
            cached = _scan_cache.get(cluster_id)
            if cached and (now - cached[0]) < _SCAN_CACHE_TTL_SEC:
                return cached[1]
        try:
            shared_cached = cache.get(f"cluster_scan:{cluster_id}")
            if isinstance(shared_cached, dict):
                return shared_cached
        except Exception:
            pass

    result = ClusterScanner(db).scan(cluster_id)
    cluster = db.get(KubernetesCluster, cluster_id)
    if cluster is not None and isinstance(result, dict):
        meta = dict(cluster.meta_data or {}) if isinstance(cluster.meta_data, dict) else {}
        meta["last_scan"] = result
        cluster.meta_data = meta
        flag_modified(cluster, "meta_data")
    db.commit()

    write_mono = time.monotonic()
    with _scan_cache_lock:
        # Opportunistic eviction of stale entries so the cache can't grow
        # unbounded across cluster churn.
        stale_cutoff = write_mono - _SCAN_CACHE_TTL_SEC
        for key in [k for k, (t, _) in _scan_cache.items() if t < stale_cutoff]:
            _scan_cache.pop(key, None)
        _scan_cache[cluster_id] = (write_mono, result)
    try:
        cache.set(f"cluster_scan:{cluster_id}", result, ttl_seconds=int(_SCAN_CACHE_TTL_SEC))
    except Exception:
        pass
    return result


@router.post("/k8s/clusters/{cluster_id}/adaptive-modules")
@handle_route_errors("get adaptive module plan")
def get_adaptive_module_plan(
    cluster_id: int,
    request: AdaptiveModuleRequest,
    user: User = Depends(require_cluster_explore),
    db: Session = Depends(get_db),
):
    """Scan a cluster and produce an adaptive deployment plan (SA-SE or admin on readable cluster)."""
    from services.adaptive_module_selector import AdaptiveModuleSelector
    from services.cluster_scanner import ClusterScanner

    scan_data = ClusterScanner(db).scan(cluster_id)
    selector = AdaptiveModuleSelector(scan_data)

    if request.template_slug:
        plan = selector.plan_for_template(request.template_slug, sizing_profile=request.sizing_profile)
    elif request.module_paths:
        plan = selector.plan_for_modules(request.module_paths)
    else:
        plan = selector.plan_for_template("f5-bnk-2.4", sizing_profile=request.sizing_profile)
    return plan.to_dict()


@router.post(
    "/k8s/clusters/{cluster_id}/recommendations/hugepages/deploy",
    response_model=HugePagesDeployResponse,
)
@handle_route_errors("deploy HugePages")
def deploy_hugepages(
    cluster_id: int,
    request: HugePagesDeployRequest,
    user: User = Depends(require_cluster_owner),
    db: Session = Depends(get_db),
):
    """Reserve 2Mi HugePages on TMM nodes (owner or admin only).

    Drives the "Deploy" action on the HugePages recommendation. Dispatches a
    one-shot Kubernetes Job (one pod per TMM node) that sets
    ``vm.nr_hugepages`` at runtime and persists it to ``/etc/sysctl.d/`` for
    reboot survival where the host filesystem allows.
    """
    from services.hugepages_deploy_service import HugePagesDeployService

    # Invalidate the scan cache so the next scan reflects the new HugePages.
    _scan_cache.pop(cluster_id, None)

    return HugePagesDeployService(db).deploy(
        cluster_id=cluster_id,
        size=request.size,
        namespace=request.namespace,
        image=request.image,
    )


@router.post(
    "/k8s/clusters/{cluster_id}/node-readiness/probe",
    response_model=NodeReadinessProbeResponse,
)
@handle_route_errors("probe node readiness")
def probe_node_readiness(
    cluster_id: int,
    request: NodeReadinessProbeRequest,
    user: User = Depends(require_cluster_explore),
    db: Session = Depends(get_db),
):
    """Probe every node for CNI delegate plugins + core_pattern (SA-SE or admin on readable cluster).

    On-demand, privileged detection (issue #387 part A) — NOT part of the
    normal cluster scan. Dispatches a one-shot Kubernetes Job (one pod per
    node, all nodes) and waits for it to complete before reading pod logs.
    """
    from services.node_readiness_service import NodeReadinessService

    return NodeReadinessService(db).probe(
        cluster_id=cluster_id,
        namespace=request.namespace,
        image=request.image,
    )


@router.post("/k8s/clusters/{cluster_id}/adaptive-modules/from-scan")
@handle_route_errors("get adaptive module plan from scan")
def get_adaptive_module_plan_from_scan(
    cluster_id: int,
    request: AdaptiveModuleRequest,
    user: User = Depends(require_cluster_explore),
    db: Session = Depends(get_db),
):
    """Produce an adaptive deployment plan from cached scan results (owner or admin only)."""
    from services.adaptive_module_selector import AdaptiveModuleSelector
    from services.cluster_scanner import ClusterScanner

    scan_data = ClusterScanner(db).scan(cluster_id)
    selector = AdaptiveModuleSelector(scan_data)

    if request.template_slug:
        plan = selector.plan_for_template(request.template_slug, sizing_profile=request.sizing_profile)
    elif request.module_paths:
        plan = selector.plan_for_modules(request.module_paths)
    else:
        plan = selector.plan_for_template("f5-bnk-2.4", sizing_profile=request.sizing_profile)
    return plan.to_dict()


@router.post(
    "/k8s/clusters/{cluster_id}/bnk-config",
    response_model=BnkClusterConfigSummary,
)
@handle_route_errors("configure BNK cluster settings")
def configure_bnk_cluster(
    cluster_id: int,
    request: BnkClusterConfigCreateRequest,
    user: User = Depends(require_cluster_owner),
    db: Session = Depends(get_db),
):
    """Configure BNK cluster side-table options (tmfifo CIDR pool, join transport, CP host)."""
    from services.bnk_cluster_service import BnkClusterService

    service = BnkClusterService(db)
    cfg = service.get_or_create_config(
        cluster_id=cluster_id,
        tmfifo_pool_cidr=request.tmfifo_pool_cidr,
        join_transport=request.join_transport,
        control_plane_host_id=request.control_plane_host_id,
    )
    db.commit()
    db.refresh(cfg)
    host_ids, dpu_ids = service.cluster_membership(cluster_id)
    return BnkClusterConfigSummary(
        id=cfg.id,
        cluster_id=cfg.cluster_id,
        tmfifo_pool_cidr=cfg.tmfifo_pool_cidr,
        join_transport=cfg.join_transport,
        control_plane_host_id=cfg.control_plane_host_id,
        host_ids=host_ids,
        dpu_ids=dpu_ids,
    )


@router.post(
    "/k8s/clusters/{cluster_id}/bnk-members",
    response_model=BnkClusterMemberAssignResponse,
)
@handle_route_errors("assign BNK cluster members")
def assign_bnk_cluster_members(
    cluster_id: int,
    request: BnkClusterMemberAssignRequest,
    user: User = Depends(require_cluster_owner),
    db: Session = Depends(get_db),
):
    """Assign bare-metal hosts and DPUs to a BNK cluster and perform tmfifo IP allocations."""
    from services.bnk_cluster_service import BnkClusterService

    result = BnkClusterService(db).assign_members(
        cluster_id=cluster_id,
        control_plane_host_id=request.control_plane_host_id,
        host_ids=request.host_ids,
        dpu_ids=request.dpu_ids,
        tmfifo_pool_cidr=request.tmfifo_pool_cidr,
    )
    db.commit()
    return BnkClusterMemberAssignResponse(**result)
