"""
Cluster scanner package — detects prerequisites and BNK components.

Re-exports the ``ClusterScanner`` class for backward compatibility with
``from services.scanner import ClusterScanner`` and also allows
``from services.cluster_scanner import ClusterScanner`` via the shim.

Modules:
    constants        — PrerequisiteStatus and expected CRD sets
    fetch            — parallel K8s API data collection (only I/O module)
    nodes            — V1Node parsing
    prereqs          — prerequisite analyzers (cert-manager, Multus, etc.)
    bnk_install      — BNK installation analysis
    recommendations  — data-driven recommendation builder
"""

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

from services.bnk_pod_discovery import BNK_NAMESPACES
from services.kubernetes_service import KubernetesService
from services.platform_context_service import PlatformContextService
from services.scanner.bnk_install import analyze_bnk_install
from services.scanner.constants import PrerequisiteStatus
from services.scanner.fetch import fetch_scan_data
from services.scanner.prereqs import (
    analyze_cert_manager,
    analyze_cis,
    analyze_cluster_info,
    analyze_dpf,
    analyze_eks_readiness,
    analyze_gateway_api,
    analyze_hugepages,
    analyze_kamaji,
    analyze_multus,
    analyze_sriov,
    analyze_storage,
)
from services.scanner.recommendations import build_proxy_recommendations, build_recommendations


class ClusterScanner:
    """
    Scans a Kubernetes cluster for installed prerequisites and BNK components.

    Orchestrates parallel data fetching and analysis via the scanner sub-modules.
    """

    def __init__(self, db: Session):
        self.db = db
        self.k8s_service = KubernetesService(db)

    def scan(self, cluster_id: int) -> dict[str, Any]:
        """
        Perform a full cluster scan.

        Returns a structured result with:
          - cluster_info: version, distribution, node count
          - prerequisites: cert-manager, multus, sriov, hugepages, storage, gateway_api
          - bnk_install: existing BNK installation status
          - recommendations: what needs to be deployed
          - scan_metadata: timing info
        """
        start_time = datetime.now(UTC)

        cluster = self.k8s_service.get_cluster(cluster_id)
        api_client = self.k8s_service.load_kubeconfig(cluster)

        # Seed BNK pod discovery from previously persisted namespaces (if any).
        # NULL / empty list → first run: static BNK_NAMESPACES seed is used.
        # Use getattr for forward-compat with test stubs that may not have this column.
        persisted_ns: list[str] = list(getattr(cluster, "discovered_namespaces", None) or [])

        # Parallel data collection (~1-2s)
        data = fetch_scan_data(
            api_client, self.k8s_service, cluster_id, extra_namespaces=persisted_ns
        )

        # Persist the namespaces where F5 components were found so subsequent
        # scans can use them as the fast-path seed (Issue #139).
        all_f5_pods = list(data.get("f5_tenant_pods") or []) + list(data.get("f5_utils_pods") or [])
        newly_discovered: list[str] = sorted({
            pod.get("namespace") for pod in all_f5_pods if pod.get("namespace")
        } | set(persisted_ns) | set(BNK_NAMESPACES))
        existing_ns = getattr(cluster, "discovered_namespaces", None) or []
        if newly_discovered != sorted(existing_ns):
            try:
                cluster.discovered_namespaces = newly_discovered
                self.db.flush()
            except AttributeError:
                pass  # test stub without this column — non-fatal

        # Analysis (pure functions — no I/O)
        cluster_info = analyze_cluster_info(
            cluster, data["version_info"], data["nodes"], data["namespaces"], db=self.db
        )
        cert_manager = analyze_cert_manager(
            data["crds"], data["cert_manager_pods"], data["helm_releases"]
        )
        multus = analyze_multus(
            data["crds"],
            data["crd_names"],
            data["multus_pods"],
            data["daemonsets"],
            nads=data.get("nads"),
        )
        sriov = analyze_sriov(data["nodes"], data["daemonsets"], data["kube_system_pods"])
        hugepages = analyze_hugepages(data["nodes"])
        storage = analyze_storage(
            data["storage_classes"],
            csi_drivers=data.get("csi_drivers", frozenset()),
            provider=cluster_info.get("distribution") or getattr(cluster, "cloud_provider", None),
        )
        eks_readiness = analyze_eks_readiness(
            cluster_info,
            data["nodes"],
            daemonsets=data.get("daemonsets"),
            kube_system_pods=data.get("kube_system_pods"),
            storage=storage,
            cluster=cluster,
        )
        gateway_api = analyze_gateway_api(
            data["crds"], data["crd_names"], data["gateways"], data["gatewayclasses"]
        )
        dpf = analyze_dpf(
            data["crds"],
            data["crd_names"],
            data["dpf_operator_configs"],
            data["dpudevices"],
            data["dpusets"],
            data["dpuclusters"],
            data["dpuservices"],
            data["bfbs"],
            data["helm_releases"],
        )
        kamaji = analyze_kamaji(
            data["crds"],
            data["crd_names"],
            data["kamaji_pods"],
            data["kamaji_tcps"],
            data["helm_releases"],
        )
        cis = analyze_cis(
            data["cis_controllers"],
            data["cis_virtualservers"],
            data["cis_transportservers"],
            data["cis_ingresslinks"],
            data.get("cis_as3_configmaps") or [],
            data.get("cis_f5_ingresses") or [],
            data.get("openshift_routes") or [],
        )
        bnk_install = analyze_bnk_install(
            data["crds"],
            data["crd_names"],
            data["crd_groups"],
            data["f5_tenant_pods"],
            data["f5_utils_pods"],
            data["helm_releases"],
            data["cneinstances"],
            data["vlans"],
            data["namespaces"],
        )

        # ADR-494 Phase B: persist the running BNK release line identified by this scan.
        # FLO chart version (e.g. "2.21.13-0.0.28") resolves to a release-line registry
        # row (version-line granularity, not exact build).  Unrecognised versions upsert
        # an observed row so the information is preserved for the drift signal.
        running_release_currency: dict[str, Any] | None = None
        try:
            from services.bnk_upgrade_service import detect_current_bnk_version
            from services.release_registry_service import ReleaseRegistryService

            running_flo = detect_current_bnk_version(bnk_install)
            if running_flo is not None:
                registry = ReleaseRegistryService(self.db)
                ga = registry.resolve_ga(flo_version=running_flo)
                running_release_currency = registry.get_track_currency(
                    (ga.manifest_version if ga and ga.manifest_version else None)
                    or (ga.label if ga else None)
                    or bnk_install.get("bnk_version")
                )
                # SAVEPOINT: if get_or_create_observed's internal flush raises a
                # DB-level error, only this savepoint is rolled back, leaving the
                # outer session intact for the subsequent platform-context flush.
                with self.db.begin_nested():
                    cluster.running_release_id = (
                        ga.release_id if ga is not None else registry.get_or_create_observed(running_flo)
                    )
        except Exception as exc:
            # Broad except is deliberate: discovery write-back must never fail the scan
            # (mirrors the adjacent proxy-inventory pattern above).
            logger.warning("running_release_id write-back failed (non-fatal): %s", exc)

        # Proxy inventory (deliberate exception to "fetch is the only I/O module":
        # reuse outranks one-I/O-module here; proxy I/O lives in ProxyDiscoveryService)
        existing_proxies: dict[str, Any] = {"status": "none", "proxies": [], "discovered_count": 0, "total_scanned": 0}
        try:
            from services.proxy_discovery_service import ProxyDiscoveryService
            proxy_svc = ProxyDiscoveryService(self.db)
            proxy_items = proxy_svc.discover_inventory(api_client, cluster_id=cluster.id)
            existing_proxies = {
                "status": "detected" if proxy_items else "none",
                "proxies": proxy_items,
                "discovered_count": len(proxy_items),
                "total_scanned": len(proxy_items),
            }
        except Exception as exc:
            logger.warning("Proxy inventory failed (non-fatal): %s", exc)

        platform_context = PlatformContextService.apply_cluster_context(
            cluster,
            {
                "cluster_info": cluster_info,
                "crd_groups": data["crd_groups"],
                "prerequisites": {
                    "multus": multus,
                    "sriov": sriov,
                    "hugepages": hugepages,
                    "gateway_api": gateway_api,
                },
            },
        )
        self.db.flush()

        # Persist cluster metadata discovered by the scan so list/detail views
        # can surface it without re-querying the cluster.
        self._persist_cluster_metadata(cluster, cluster_info, data["nodes"])

        from services.scanner.recommendations import resolve_enabled_prereqs

        enabled_prereq_set = resolve_enabled_prereqs(
            cluster.enabled_prerequisites,
            cloud_provider=getattr(cluster, "cloud_provider", None),
        )

        auth_diag = data.get("auth_diagnostics") or {}
        is_unauthorized = bool(auth_diag.get("unauthorized")) or (
            not data.get("reached") and auth_diag.get("status_code") in (401, 403)
        )
        forbidden_resources: list[str] = list(auth_diag.get("forbidden_resources") or [])

        auth_status = "ok"
        auth_error: dict[str, Any] | None = None

        if is_unauthorized:
            auth_status = "unauthorized"
            caller_arn = (
                self.k8s_service._resolve_aws_caller_arn(cluster)
                if getattr(cluster, "cloud_provider", None) in ("aws", "eks")
                else None
            )
            remediation = (
                f"Create an EKS Access Entry (or update aws-auth) for {caller_arn or 'the bound IAM role'} "
                f"with AmazonEKSClusterAdminPolicy or AmazonEKSViewPolicy."
                if getattr(cluster, "cloud_provider", None) in ("aws", "eks")
                else "Verify the uploaded kubeconfig credentials or bearer token has API access."
            )
            auth_error = {
                "status_code": auth_diag.get("status_code") or 401,
                "caller_arn": caller_arn,
                "message": auth_diag.get("k8s_message") or "Kubernetes API rejected authentication",
                "remediation": remediation,
            }
            recommendations = [
                {
                    "id": "k8s-auth-access-entry",
                    "category": "access",
                    "severity": "required",
                    "title": f"Cluster authentication denied ({auth_error['status_code']})",
                    "description": (
                        f"API server rejected Forge's token ({auth_error['message']}). "
                        + (f"Caller identity: {caller_arn}. " if caller_arn else "")
                        + remediation
                    ),
                    "module": None,
                    "status": "investigate",
                }
            ]
        else:
            recommendations = build_recommendations(
                cert_manager,
                multus,
                sriov,
                hugepages,
                storage,
                gateway_api,
                bnk_install,
                dpf,
                kamaji,
                platform_context.detected_platform_profile,
                platform_context.to_dict(),
                enabled_prereq_set,
                cluster_info=cluster_info,
                eks_readiness=eks_readiness,
                release_currency=running_release_currency,
            )
            recommendations.extend(build_proxy_recommendations(existing_proxies))
            if forbidden_resources:
                auth_status = "insufficient_rbac"
                caller_arn = (
                    self.k8s_service._resolve_aws_caller_arn(cluster)
                    if getattr(cluster, "cloud_provider", None) in ("aws", "eks")
                    else None
                )
                auth_error = {
                    "status_code": 403,
                    "caller_arn": caller_arn,
                    "forbidden_resources": forbidden_resources,
                    "message": f"RBAC denied access to: {', '.join(forbidden_resources)}",
                    "remediation": (
                        f"Grant read RBAC (nodes, namespaces, storageclasses, daemonsets) to {caller_arn or 'this principal'}."
                    ),
                }
                recommendations.insert(
                    0,
                    {
                        "id": "k8s-rbac-insufficient",
                        "category": "access",
                        "severity": "required",
                        "title": "Partial Kubernetes RBAC (403 Forbidden)",
                        "description": (
                            f"Scan reached the cluster but lacked permission to list {', '.join(forbidden_resources)}. "
                            + (f"Caller identity: {caller_arn}. " if caller_arn else "")
                            + auth_error["remediation"]
                        ),
                        "module": None,
                        "status": "investigate",
                    },
                )

        end_time = datetime.now(UTC)
        duration_ms = int((end_time - start_time).total_seconds() * 1000)

        # Issue #194: record when this cluster was last successfully scanned so
        # "never scanned" (last_synced_at IS NULL) is distinguishable from
        # "scanned and genuinely empty". Set only after all analysis has
        # completed — a scan that raises earlier must NOT stamp a sync time.
        # Every scan path routes through scan(), so this is the single place the
        # stamp is written. It is FLUSHED here, not committed — the row is
        # persisted only if the caller commits. Most callers do (the async
        # registration/PUT task, the sync /scan route, the upgrade health gate,
        # which commits each iteration), but some deliberately do NOT
        # (get_adaptive_module_plan / get_adaptive_module_plan_from_scan run
        # read-only and never commit), so for those the stamp is rolled back
        # with the rest of their session — a missed stamp, never wrong data.
        #
        # CRITICAL: stamp ONLY when the scan genuinely reached the cluster's API
        # server (data["reached"], derived from the version/namespace/API-group
        # preflight in fetch_scan_data). Every fetcher swallows its exception and
        # returns an empty default, so an expired-token / unreachable cluster
        # otherwise produces a fully-shaped EMPTY dict and would stamp a fresh
        # sync time over a panel with no data — the exact failure #194 reported,
        # where a timestamp over an empty panel is strictly worse than NULL.
        # A genuinely-empty-but-reachable cluster still stamps (reached is True);
        # an unreachable / 401 one does not (reached is False) and stays NULL.
        #
        # Stamp start_time (NOT end_time): this is the same instant surfaced as
        # scan_metadata.scanned_at, so "when was this scanned" has ONE answer
        # across the DB stamp and the result payload (bonnyr-f5 r2 nit). It is a
        # safe lower bound on freshness — the data is at most as old as the scan
        # start; the scan duration remains available as scan_metadata.duration_ms.
        result_payload = {
            "cluster_id": cluster_id,
            "cluster_name": cluster.name,
            "cluster_info": cluster_info,
            "prerequisites": {
                "cert_manager": cert_manager,
                "multus": multus,
                "sriov": sriov,
                "hugepages": hugepages,
                "storage": storage,
                "gateway_api": gateway_api,
                "dpf": dpf,
                "kamaji": kamaji,
                "existing_proxies": existing_proxies,
                "cis": cis,
            },
            "bnk_install": bnk_install,
            "eks_readiness": eks_readiness,
            "release_currency": running_release_currency,
            "recommendations": recommendations,
            # Effective enabled-prereq set for this cluster, so the UI can
            # render only the prerequisite status cards the user opted into.
            "enabled_prerequisites": sorted(enabled_prereq_set),
            "scan_metadata": {
                "scanned_at": start_time.isoformat(),
                "duration_ms": duration_ms,
                "api_calls": 22,
                "auth_status": auth_status,
                "auth_error": auth_error,
            },
            "platform_context": platform_context.to_dict(),
        }

        if data.get("reached"):
            cluster.last_synced_at = start_time
            from services.stack_verification_service import sync_cluster_verification_to_stacks

            sync_cluster_verification_to_stacks(self.db, cluster_id, scan_result=result_payload)
            self.db.flush()

        return result_payload

    def _persist_cluster_metadata(
        self,
        cluster,
        cluster_info: dict[str, Any],
        nodes: list[dict[str, Any]],
    ) -> None:
        """Write scan-derived metadata back to the cluster record.

        Updates version, node_count, zones, connectivity, integration, and
        access_method so fleet/list/detail views can read them without extra
        cloud/operator lookups. ``last_synced_at`` and ``connectivity_status``
        are stamped only when the scan actually reached the API server (the
        fetch returned a server version): every fetcher swallows its exception
        and returns an empty default, so an unreachable or expired-token cluster
        yields a fully shaped empty scan, and stamping it would show a fresh
        sync time and "connected" over a panel with no data (#194). A scan that
        didn't reach the server marks the cluster "unreachable".
        """
        from services.operator_registry import is_operator_live_connected

        now = datetime.now(UTC)

        cluster.version = cluster_info.get("version") or getattr(cluster, "version", None)
        cluster.node_count = cluster_info.get("node_count") or len(nodes) or getattr(cluster, "node_count", None)
        cluster.zones = sorted({
            n.get("zone") for n in nodes if n.get("zone")
        }) or getattr(cluster, "zones", None)
        if cluster_info.get("version"):
            cluster.last_synced_at = now
            cluster.connectivity_status = "connected"
        else:
            cluster.connectivity_status = "unreachable"
        if getattr(cluster, "access_method", None) not in ("outbound_agent", "operator"):
            cluster.access_method = "ssh_tunnel" if getattr(cluster, "ssh_tunnel_enabled", False) else "kubeconfig"

        try:
            from models import ConnectedOperator
            linked_op = (
                self.db.query(ConnectedOperator)
                .filter(ConnectedOperator.cluster_id == cluster.id)
                .first()
            )
            if linked_op:
                cluster.integration_status = (
                    "agent_connected" if is_operator_live_connected(linked_op) else "agent_disconnected"
                )
            else:
                cluster.integration_status = "direct"
        except Exception as exc:
            logger.warning("Failed to determine cluster integration status (non-fatal): %s", exc)
            cluster.integration_status = getattr(cluster, "integration_status", None) or "direct"

        try:
            self.db.flush()
        except Exception as exc:
            logger.warning("Failed to persist scan metadata for cluster %s: %s", cluster.id, exc)


__all__ = [
    "ClusterScanner",
    "PrerequisiteStatus",
    # Analysis functions (for direct use / testing)
    "analyze_cluster_info",
    "analyze_cert_manager",
    "analyze_multus",
    "analyze_sriov",
    "analyze_hugepages",
    "analyze_storage",
    "analyze_gateway_api",
    "analyze_dpf",
    "analyze_kamaji",
    "analyze_cis",
    "analyze_bnk_install",
    "build_recommendations",
    "build_proxy_recommendations",
    "fetch_scan_data",
]
