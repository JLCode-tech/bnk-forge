"""
BNK Platform Recovery routes.

Two recovery workflows for issues that commonly occur after cluster reboots:

1. CWC Cert Re-sync — The CWC pod reads `cwc-license-certs` via K8s API on
   startup. After a reboot, the CWC may revert to the original F5 self-signed
   certs, breaking mTLS from our cert-manager client certs. This endpoint
   re-copies cert-manager certs into `cwc-license-certs` and restarts CWC.

2. Platform Restart — After a reboot, the controller may fail to push config
   to TMM via gRPC (startup ordering issue). VLANs get stuck as
   "Programmed: False (Failed)". Restarting the controller forces a
   re-reconcile. Optionally restart FLO and/or TMM too.

These are safe idempotent operations — they just restart pods that the
Deployment controller will recreate.
"""

import json
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core.cache import cache
from core.errors import handle_route_errors
from database import get_db, release_db_session
from routes.auth import require_cluster_mutable, require_cluster_read_access
from services.kubernetes_service import KubernetesService
from services.qkview_service import (
    CWC_LICENSE_CERTS_SECRET,
    CWC_SERVER_CERT_SECRET,
    QKViewError,
    _cleanup_all_client_pods,
    _copy_cert_to_cwc_license_secret,
    _detect_cwc_namespace,
    _restart_cwc_pod,
    _wait_for_secret,
    invalidate_license_status,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["k8s-recovery"])


# ---------------------------------------------------------------------------
# Request / Response schemas
# ---------------------------------------------------------------------------


class CWCCertResyncResponse(BaseModel):
    """Response for CWC cert re-sync."""

    success: bool
    message: str
    steps: list[dict] = Field(default_factory=list)


class PlatformRestartRequest(BaseModel):
    """Request for platform restart — choose which components to restart."""

    restart_controller: bool = Field(
        default=True,
        description="Restart the CNE Controller pod (fixes VLAN/route gRPC sync issues)",
    )
    restart_flo: bool = Field(
        default=False,
        description="Restart the FLO lifecycle operator pod",
    )
    restart_tmm: bool = Field(
        default=False,
        description="Restart the TMM pod (causes brief traffic interruption!)",
    )


class PlatformRestartResponse(BaseModel):
    """Response for platform restart."""

    success: bool
    message: str
    restarted: list[dict] = Field(default_factory=list)


class RecoveryStatusResponse(BaseModel):
    """Pre-flight check — what needs recovery?"""

    cwc_cert_stale: bool = Field(
        description="True if cwc-license-certs doesn't match cert-manager certs"
    )
    cwc_cert_status: str = Field(
        default="unknown",
        description=(
            "ok | stale | not_applicable | unknown. 'not_applicable' means CWC "
            "certs are managed outside Forge (direct-helm install) — no Forge "
            "cert-manager secret to compare against."
        ),
    )
    vlans_failed: bool = Field(
        description="True if any VLANs have Programmed=False"
    )
    multus_infra_stale: bool = Field(
        default=False,
        description="True if f5-tmm lacks Multus secondary interfaces or Infra is stuck in Programmed=False / VLANCreationFailed",
    )
    multus_infra_status: str = Field(
        default="ok",
        description="ok | needs_recovery | prereq_unhealthy | not_applicable",
    )
    cwc_cert_detail: str | None = None
    vlans_detail: str | None = None
    multus_infra_detail: str | None = None
    platform_healthy: bool = True


class MultusInfraRecoveryResponse(BaseModel):
    """Response for 1-click Multus secondary interface & Infra CR recovery."""

    success: bool
    message: str
    steps: list[dict] = Field(default_factory=list)
    verification: dict = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

from kubernetes import client as k8s_client  # noqa: E402

from services.bnk_pod_discovery import (  # noqa: E402
    BNK_NAMESPACES,
    classify_f5_pods,
    detect_install_shape,
    discover_f5_pods,
)

BNK_DEFAULT_TENANT_NAMESPACE = "f5-bnk"  # Legacy default; auto-detected at runtime

# Pod prefixes that indicate a BNK tenant namespace
# f5ingress covers the direct-helm controller (no FLO) — see bnk_pod_discovery.
_BNK_TENANT_POD_PREFIXES = ("f5-cne-controller", "f5-tmm", "f5ingress")


def _get_install_shape(api_client: k8s_client.ApiClient) -> str:
    """
    Detect how BNK was installed on this cluster ("flo" / "helm" / "unknown").

    Used to distinguish Forge deploy-flow (FLO-provisioned) clusters from
    direct-helm installs so recovery messaging doesn't read as a fault when a
    Forge-managed component (e.g. FLO, cert-manager CWC certs) simply isn't
    present by design.
    """
    try:
        tenant_pods, utils_pods = discover_f5_pods(api_client)
        classified = classify_f5_pods(tenant_pods, utils_pods)
        return detect_install_shape(classified)
    except Exception as e:
        logger.debug(f"Could not detect BNK install shape (non-fatal): {e}")
        return "unknown"


def _detect_bnk_tenant_namespace(
    api_client: k8s_client.ApiClient,
    cluster=None,
) -> str:
    """
    Auto-detect which namespace contains the BNK tenant workload pods
    (f5-cne-controller / f5ingress, f5-tmm).

    Phase 1: Check known BNK namespaces for pods matching tenant prefixes.
    Phase 2: If not found, sweep all namespaces cluster-wide to catch
             BNK components deployed in non-standard namespaces.
    Phase 3: If still not found and a cluster record is available, prefer its
             `default_namespace` (e.g. set from live discovery at registration
             time — direct-helm installs commonly don't use "f5-bnk").

    Falls back to BNK_DEFAULT_TENANT_NAMESPACE ("f5-bnk") only as a last
    resort, so existing clusters keep working.
    """
    core_v1 = k8s_client.CoreV1Api(api_client)

    # Phase 1: known namespaces (fast)
    for ns in BNK_NAMESPACES:
        try:
            pods = core_v1.list_namespaced_pod(ns, _request_timeout=(3, 8))
            for pod in (pods.items or []):
                pod_name = pod.metadata.name or ""
                if any(pod_name.startswith(prefix) for prefix in _BNK_TENANT_POD_PREFIXES):
                    logger.debug(f"BNK tenant pods found in namespace '{ns}' (pod: {pod_name})")
                    return ns
        except k8s_client.rest.ApiException:
            continue

    # Phase 2: cluster-wide sweep
    try:
        all_pods = core_v1.list_pod_for_all_namespaces(_request_timeout=(3, 8))
        for pod in (all_pods.items or []):
            pod_name = pod.metadata.name or ""
            if any(pod_name.startswith(prefix) for prefix in _BNK_TENANT_POD_PREFIXES):
                ns = pod.metadata.namespace
                logger.info(
                    f"BNK tenant pods found in non-standard namespace '{ns}' "
                    f"via cluster-wide sweep (pod: {pod_name})"
                )
                return ns
    except Exception as e:
        logger.debug(f"Cluster-wide tenant pod sweep failed (non-fatal): {e}")

    # Phase 3: cluster record's own default_namespace (e.g. direct-helm installs)
    cluster_default_ns = getattr(cluster, "default_namespace", None)
    if isinstance(cluster_default_ns, str) and cluster_default_ns and cluster_default_ns != "default":
        logger.info(
            f"BNK tenant pods not found via discovery; using cluster's "
            f"default_namespace '{cluster_default_ns}'."
        )
        return cluster_default_ns

    logger.warning(
        f"BNK tenant pods not found in any namespace. "
        f"Falling back to '{BNK_DEFAULT_TENANT_NAMESPACE}'."
    )
    return BNK_DEFAULT_TENANT_NAMESPACE


def _check_cwc_cert_stale(api_client: k8s_client.ApiClient) -> tuple[bool, str, str]:
    """
    Check if cwc-license-certs is out of sync with the cert-manager server cert.

    Returns (is_stale, detail_message, status), where status is one of:
      "ok" | "stale" | "not_applicable" | "unknown".

    "not_applicable" is returned when the Forge-managed cert-manager secret is
    absent on a direct-helm install — CWC certs there are managed entirely
    outside Forge, so there's nothing for the re-sync workflow to fix.
    """
    core_v1 = k8s_client.CoreV1Api(api_client)
    cwc_ns = _detect_cwc_namespace(api_client)

    try:
        cm_secret = core_v1.read_namespaced_secret(
            CWC_SERVER_CERT_SECRET, cwc_ns,
        )
    except k8s_client.rest.ApiException:
        if _get_install_shape(api_client) == "helm":
            return (
                False,
                "CWC certs are managed outside Forge (helm/cert-manager) — no Forge re-sync needed",
                "not_applicable",
            )
        return (
            False,
            "cert-manager server cert not found — setup may not have run yet",
            "unknown",
        )

    try:
        cwc_secret = core_v1.read_namespaced_secret(
            CWC_LICENSE_CERTS_SECRET, cwc_ns,
        )
    except k8s_client.rest.ApiException:
        return True, "cwc-license-certs secret not found", "stale"

    # Compare: the server-cert in cwc-license-certs should match tls.crt from cert-manager
    cm_cert = (cm_secret.data or {}).get("tls.crt", "")
    cwc_cert = (cwc_secret.data or {}).get("server-cert", "")

    if cm_cert != cwc_cert:
        return True, "cwc-license-certs has stale certs (doesn't match cert-manager)", "stale"
    return False, "cwc-license-certs matches cert-manager — OK", "ok"


def _check_vlans_failed(api_client: k8s_client.ApiClient) -> tuple[bool, str]:
    """
    Check if any F5SPKVlan CRDs have Programmed=False.

    Returns (has_failures, detail_message).
    """
    custom_api = k8s_client.CustomObjectsApi(api_client)

    try:
        vlans = custom_api.list_cluster_custom_object(
            group="k8s.f5net.com",
            version="v1",
            plural="f5spkvlans",
        )
    except k8s_client.rest.ApiException:
        return False, "VLAN CRD not available on this cluster"

    items = vlans.get("items", [])
    if not items:
        return False, "No VLANs configured"

    failed = []
    for v in items:
        name = v.get("metadata", {}).get("name", "?")
        conditions = v.get("status", {}).get("conditions", [])
        for c in conditions:
            if c.get("type") == "Programmed" and c.get("status") != "True":
                msg = c.get("message", "unknown reason")
                failed.append(f"{name}: {msg}")

    if failed:
        return True, "; ".join(failed)
    return False, f"All {len(items)} VLANs programmed — OK"


def _parse_multus_networks(raw: str, default_ns: str) -> list[tuple[str, str, str | None]]:
    """Parse k8s.v1.cni.cncf.io/networks annotation (JSON array or comma-separated)."""
    text = (raw or "").strip()
    if not text:
        return []
    out: list[tuple[str, str, str | None]] = []
    if text.startswith("["):
        try:
            items = json.loads(text)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get("name"):
                        out.append((
                            str(item.get("namespace") or default_ns),
                            str(item["name"]),
                            str(item["interface"]) if item.get("interface") else None,
                        ))
                return out
        except (ValueError, TypeError):
            pass
    for token in text.split(","):
        part = token.strip()
        if not part:
            continue
        iface = None
        if "@" in part:
            part, iface = part.split("@", 1)
        if "/" in part:
            ns, name = part.split("/", 1)
            out.append((ns.strip() or default_ns, name.strip(), iface.strip() if iface else None))
        else:
            out.append((default_ns, part, iface.strip() if iface else None))
    return out


def _extract_infra_nad_refs(obj: object, default_ns: str) -> set[tuple[str, str]]:
    """Extract referenced NetworkAttachmentDefinition (namespace, name) pairs from Infra.spec."""
    refs: set[tuple[str, str]] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = k.lower()
            if kl in ("networkattachmentdefinition", "nad", "nadname", "networkattachment") and isinstance(v, str) and v:
                if "/" in v:
                    ns, name = v.split("/", 1)
                    refs.add((ns or default_ns, name))
                else:
                    refs.add((default_ns, v))
            elif kl in ("networkattachmentdefinitions", "nads") and isinstance(v, list):
                for item in v:
                    if isinstance(item, str) and item:
                        refs.add((default_ns, item))
                    elif isinstance(item, dict) and item.get("name"):
                        refs.add((str(item.get("namespace") or default_ns), str(item["name"])))
            else:
                refs.update(_extract_infra_nad_refs(v, default_ns))
    elif isinstance(obj, list):
        for item in obj:
            refs.update(_extract_infra_nad_refs(item, default_ns))
    return refs


def _inspect_multus_and_infra(api_client: k8s_client.ApiClient, cluster=None) -> dict:
    """Inspect f5-tmm Multus secondary interfaces, Infra CRs, Multus DS, and NADs."""
    from services.scanner.prereqs import pick_primary_multus_daemonset

    core_v1 = k8s_client.CoreV1Api(api_client)
    apps_v1 = k8s_client.AppsV1Api(api_client)
    custom_api = k8s_client.CustomObjectsApi(api_client)
    bnk_ns = _detect_bnk_tenant_namespace(api_client, cluster)

    referenced_nads: set[tuple[str, str]] = set()
    multus_tmm_pods: list[str] = []
    degraded_tmm: list[str] = []

    try:
        pods = core_v1.list_namespaced_pod(bnk_ns, _request_timeout=(3, 8)).items or []
    except k8s_client.rest.ApiException:
        pods = []

    for p in pods:
        meta = p.metadata
        if not meta or not (meta.name or "").startswith("f5-tmm") or getattr(meta, "deletion_timestamp", None):
            continue
        ann = meta.annotations or {}
        req_nets = _parse_multus_networks(ann.get("k8s.v1.cni.cncf.io/networks", ""), meta.namespace or bnk_ns)
        if not req_nets:
            continue
        multus_tmm_pods.append(meta.name)
        for ns, nad_name, _ in req_nets:
            referenced_nads.add((ns, nad_name))

        raw_status = ann.get("k8s.v1.cni.cncf.io/network-status", "")
        secondary_ifaces: set[str] = set()
        if raw_status:
            try:
                parsed = json.loads(raw_status)
                if isinstance(parsed, list):
                    for entry in parsed:
                        if isinstance(entry, dict) and not entry.get("default"):
                            iface = str(entry.get("interface") or "")
                            if iface and iface != "eth0":
                                secondary_ifaces.add(iface)
            except (ValueError, TypeError):
                pass
        expected_ifaces = {
            iface or f"net{idx + 1}"
            for idx, (_, _, iface) in enumerate(req_nets)
        }
        missing_ifaces = sorted(expected_ifaces - secondary_ifaces)
        if not raw_status or len(secondary_ifaces) < len(req_nets) or missing_ifaces:
            label = ", ".join(missing_ifaces) if missing_ifaces else "network-status missing"
            degraded_tmm.append(f"{meta.name} (missing {label})")

    infra_items: list[tuple[str, str, str, dict]] = []
    stuck_infras: list[tuple[str, str, str, str]] = []
    for ver in ("v1alpha1", "v1"):
        try:
            resp = custom_api.list_cluster_custom_object(
                group="gateway.k8s.f5.com", version=ver, plural="infras", _request_timeout=(3, 8)
            )
            for item in resp.get("items", []) or []:
                meta = item.get("metadata") or {}
                i_ns = meta.get("namespace") or bnk_ns
                i_name = meta.get("name") or "?"
                infra_items.append((i_ns, i_name, ver, item))
                referenced_nads.update(_extract_infra_nad_refs(item.get("spec") or {}, i_ns))
                for cond in (item.get("status") or {}).get("conditions") or []:
                    c_type = cond.get("type")
                    c_status = cond.get("status")
                    c_reason = cond.get("reason") or ""
                    c_msg = cond.get("message") or ""
                    if (c_type == "Programmed" and c_status != "True") or c_reason == "VLANCreationFailed" or "VLANCreationFailed" in c_msg:
                        stuck_infras.append((i_ns, i_name, ver, c_reason or c_msg or "Programmed=False"))
                        break
            break
        except k8s_client.rest.ApiException:
            continue

    ds_dicts: list[dict] = []
    try:
        for ds in apps_v1.list_daemon_set_for_all_namespaces(_request_timeout=(3, 8)).items or []:
            ds_dicts.append({
                "name": ds.metadata.name or "",
                "namespace": ds.metadata.namespace or "kube-system",
                "desired": ds.status.desired_number_scheduled or 0,
                "ready": ds.status.number_ready or 0,
            })
    except k8s_client.rest.ApiException:
        pass
    multus_ds = pick_primary_multus_daemonset(ds_dicts)
    multus_ready = bool(multus_ds and multus_ds["desired"] > 0 and multus_ds["ready"] >= multus_ds["desired"])

    existing_nads: set[tuple[str, str]] = set()
    existing_nad_names: set[str] = set()
    try:
        nad_resp = custom_api.list_cluster_custom_object(
            group="k8s.cni.cncf.io", version="v1", plural="network-attachment-definitions", _request_timeout=(3, 8)
        )
        for nad in nad_resp.get("items", []) or []:
            n_meta = nad.get("metadata") or {}
            if n_meta.get("name"):
                existing_nads.add((n_meta.get("namespace") or bnk_ns, n_meta["name"]))
                existing_nad_names.add(n_meta["name"])
    except k8s_client.rest.ApiException:
        pass

    missing_nads = sorted(
        f"{ns}/{name}"
        for (ns, name) in referenced_nads
        if (ns, name) not in existing_nads and name not in existing_nad_names
    )

    return {
        "bnk_ns": bnk_ns,
        "multus_tmm_pods": multus_tmm_pods,
        "degraded_tmm": degraded_tmm,
        "infra_items": infra_items,
        "stuck_infras": stuck_infras,
        "multus_ds": multus_ds,
        "multus_ready": multus_ready,
        "referenced_nads": sorted(f"{ns}/{name}" for ns, name in referenced_nads),
        "existing_nad_count": len(existing_nads),
        "missing_nads": missing_nads,
    }


def _check_multus_infra_issue(api_client: k8s_client.ApiClient, cluster=None) -> tuple[bool, str, str]:
    """Return (needs_recovery, detail_message, status) for TMM Multus & Infra CR health."""
    info = _inspect_multus_and_infra(api_client, cluster)
    if not info["multus_tmm_pods"] and not info["infra_items"]:
        return False, "No secondary Multus networks or Infra CRs configured", "not_applicable"

    prereqs_ok = info["multus_ready"] and not info["missing_nads"]
    issues: list[str] = []
    if info["degraded_tmm"]:
        issues.append(f"TMM missing Multus secondary interfaces: {'; '.join(info['degraded_tmm'])}")
    if info["stuck_infras"] and prereqs_ok:
        stuck_desc = "; ".join(f"{ns}/{name} ({reason})" for ns, name, _, reason in info["stuck_infras"])
        issues.append(f"Infra stuck while Multus & NADs healthy: {stuck_desc}")

    if issues:
        status = "needs_recovery" if prereqs_ok else "prereq_unhealthy"
        return True, " | ".join(issues), status

    if info["stuck_infras"] and not prereqs_ok:
        prereq_bits = []
        if not info["multus_ready"]:
            prereq_bits.append("kube-multus-ds not ready")
        if info["missing_nads"]:
            prereq_bits.append(f"missing NADs: {', '.join(info['missing_nads'])}")
        return False, f"Infra not programmed ({', '.join(prereq_bits)})", "prereq_unhealthy"

    parts = []
    if info["multus_tmm_pods"]:
        parts.append(f"{len(info['multus_tmm_pods'])} f5-tmm pod(s) with Multus secondary interfaces")
    if info["infra_items"]:
        parts.append(f"{len(info['infra_items'])} Infra CR(s) programmed")
    return False, f"{' and '.join(parts)} — OK", "ok"


def _find_and_restart_pods(
    api_client: k8s_client.ApiClient,
    namespace: str,
    label_selector: str,
    component_name: str,
) -> dict:
    """Find pods by label and delete them (Deployment will recreate)."""
    core_v1 = k8s_client.CoreV1Api(api_client)
    pods = core_v1.list_namespaced_pod(namespace, label_selector=label_selector)

    if not pods.items:
        return {
            "component": component_name,
            "status": "not_found",
            "message": f"No {component_name} pods found (label: {label_selector})",
        }

    deleted = []
    for p in pods.items:
        pod_name = p.metadata.name
        core_v1.delete_namespaced_pod(pod_name, namespace, grace_period_seconds=10)
        deleted.append(pod_name)
        logger.info(f"Recovery: deleted {component_name} pod {pod_name}")

    return {
        "component": component_name,
        "status": "restarted",
        "deleted_pods": deleted,
        "message": f"Deleted {len(deleted)} {component_name} pod(s) — Deployment will recreate",
    }


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get(
    "/k8s/clusters/{cluster_id}/recovery/status",
    response_model=RecoveryStatusResponse,
    dependencies=[Depends(require_cluster_read_access)],
)
@handle_route_errors("check recovery status")
def get_recovery_status(
    cluster_id: int,
    force: bool = False,
    db: Session = Depends(get_db),
):
    """
    Pre-flight check: what (if anything) needs recovery on this cluster?

    Checks:
    - CWC cert staleness (cwc-license-certs vs cert-manager)
    - VLAN programming failures (Programmed: False)
    """
    cache_key = f"recovery:status:{cluster_id}"
    if not force:
        cached = cache.get(cache_key)
        if cached is not None:
            release_db_session(db)
            return cached

    k8s_service = KubernetesService(db)
    cluster = k8s_service.get_cluster(cluster_id)
    api_client = k8s_service.load_kubeconfig(cluster)
    release_db_session(db)

    cert_stale, cert_detail, cert_status = _check_cwc_cert_stale(api_client)
    vlans_failed, vlans_detail = _check_vlans_failed(api_client)
    multus_stale, multus_detail, multus_status = _check_multus_infra_issue(api_client, cluster)

    res = RecoveryStatusResponse(
        cwc_cert_stale=cert_stale,
        cwc_cert_status=cert_status,
        vlans_failed=vlans_failed,
        multus_infra_stale=multus_stale,
        multus_infra_status=multus_status,
        cwc_cert_detail=cert_detail,
        vlans_detail=vlans_detail,
        multus_infra_detail=multus_detail,
        platform_healthy=not cert_stale and not vlans_failed and not multus_stale,
    )
    cache.set(cache_key, res.model_dump(), ttl_seconds=60)
    return res


def _invalidate_cwc_caches(cluster_id: int) -> None:
    """Drop cached CWC-derived status once the certs have been changed."""
    cache.delete(f"recovery:status:{cluster_id}")
    cache.delete(f"cwc:setup_status:{cluster_id}")
    cache.delete(f"cwc:available:{cluster_id}")
    invalidate_license_status(cluster_id)


@router.post(
    "/k8s/clusters/{cluster_id}/recovery/cwc-certs",
    response_model=CWCCertResyncResponse,
    dependencies=[Depends(require_cluster_mutable)],
)
@handle_route_errors("resync CWC certs")
def resync_cwc_certs(
    cluster_id: int,
    db: Session = Depends(get_db),
):
    """
    Re-sync cwc-license-certs from cert-manager and restart CWC.
    """
    k8s_service = KubernetesService(db)
    cluster = k8s_service.get_cluster(cluster_id)
    api_client = k8s_service.load_kubeconfig(cluster)
    release_db_session(db)

    cwc_ns = _detect_cwc_namespace(api_client)
    steps: list[dict] = []

    # Step 1: Check if cert-manager server cert exists
    try:
        cert_data = _wait_for_secret(
            api_client, CWC_SERVER_CERT_SECRET, cwc_ns, timeout_sec=10,
        )
        steps.append({"step": "read_cert_manager_cert", "status": "ok"})
    except QKViewError as e:
        if _get_install_shape(api_client) == "helm":
            return CWCCertResyncResponse(
                success=True,
                message=(
                    "CWC certs are managed outside Forge (helm/cert-manager) on "
                    "this cluster — no Forge re-sync needed."
                ),
                steps=[{
                    "step": "read_cert_manager_cert",
                    "status": "skipped",
                    "detail": "No Forge-managed cert-manager secret on this cluster (direct-helm install)",
                }],
            )
        return CWCCertResyncResponse(
            success=False,
            message=f"cert-manager server cert not found: {e}. Run QKView setup first.",
            steps=[{"step": "read_cert_manager_cert", "status": "failed", "error": str(e)}],
        )

    # From here on the secret may have changed: clear the caches on every exit path.
    try:
        # Step 2: Copy to cwc-license-certs
        try:
            _copy_cert_to_cwc_license_secret(api_client, cert_data, cwc_ns)
            steps.append({"step": "update_cwc_license_certs", "status": "ok"})
        except QKViewError as e:
            return CWCCertResyncResponse(
                success=False,
                message=f"Failed to update cwc-license-certs: {e}",
                steps=steps + [{"step": "update_cwc_license_certs", "status": "failed", "error": str(e)}],
            )

        # Step 3: Restart CWC pod
        try:
            deleted_pod = _restart_cwc_pod(api_client, cwc_ns)
            steps.append({
                "step": "restart_cwc_pod",
                "status": "ok",
                "detail": f"Deleted pod: {deleted_pod}",
            })
        except QKViewError as e:
            steps.append({
                "step": "restart_cwc_pod",
                "status": "failed",
                "error": str(e),
            })
            # Continue — cert update was successful

        # Step 4: Clean up stale agent pods
        try:
            _cleanup_all_client_pods(api_client, cwc_ns)
            steps.append({"step": "cleanup_agent_pods", "status": "ok"})
        except Exception as e:
            steps.append({
                "step": "cleanup_agent_pods",
                "status": "warning",
                "error": str(e),
            })
            # Non-fatal — agent pod will be recreated on next request

        return CWCCertResyncResponse(
            success=True,
            message=(
                "CWC certs re-synced from cert-manager. "
                "Licensing and QKView should work after CWC pod restarts (~30s)."
            ),
            steps=steps,
        )
    finally:
        _invalidate_cwc_caches(cluster_id)


@router.post(
    "/k8s/clusters/{cluster_id}/recovery/platform-restart",
    response_model=PlatformRestartResponse,
    dependencies=[Depends(require_cluster_mutable)],
)
@handle_route_errors("platform restart")
def platform_restart(
    cluster_id: int,
    request: PlatformRestartRequest,
    db: Session = Depends(get_db),
):
    """
    Restart BNK platform components to recover from gRPC sync issues.
    """
    k8s_service = KubernetesService(db)
    cluster = k8s_service.get_cluster(cluster_id)
    api_client = k8s_service.load_kubeconfig(cluster)
    release_db_session(db)

    restarted: list[dict] = []
    bnk_ns = _detect_bnk_tenant_namespace(api_client, cluster)

    # The controller label is a dynamic one — search by pod name prefix.
    # "f5ingress" covers the direct-helm controller (f5ingress-f5ingress),
    # which has no FLO/Forge deploy-flow naming.
    if request.restart_controller:
        core_v1 = k8s_client.CoreV1Api(api_client)
        pods = core_v1.list_namespaced_pod(bnk_ns)
        controller_pods = [
            p for p in pods.items
            if p.metadata.name.startswith("f5-cne-controller")
            or p.metadata.name.startswith("f5ingress")
        ]
        if controller_pods:
            deleted = []
            for p in controller_pods:
                core_v1.delete_namespaced_pod(
                    p.metadata.name, bnk_ns, grace_period_seconds=10,
                )
                deleted.append(p.metadata.name)
                logger.info(f"Recovery: deleted controller pod {p.metadata.name}")
            restarted.append({
                "component": "CNE Controller",
                "status": "restarted",
                "deleted_pods": deleted,
                "message": (
                    f"Deleted {len(deleted)} controller pod(s). "
                    "VLANs and routes will re-sync within ~60s."
                ),
            })
        else:
            restarted.append({
                "component": "CNE Controller",
                "status": "not_found",
                "message": f"No controller pods found in {bnk_ns} namespace",
            })

    if request.restart_flo:
        # FLO uses a known label pattern
        result = _find_and_restart_pods(
            api_client, bnk_ns,
            label_selector="app.kubernetes.io/name=f5-lifecycle-operator",
            component_name="FLO Operator",
        )
        # Fallback: try by pod name prefix if label doesn't match
        if result["status"] == "not_found":
            core_v1 = k8s_client.CoreV1Api(api_client)
            pods = core_v1.list_namespaced_pod(bnk_ns)
            flo_pods = [
                p for p in pods.items
                if "lifecycle-operator" in (p.metadata.name or "")
            ]
            if flo_pods:
                deleted = []
                for p in flo_pods:
                    core_v1.delete_namespaced_pod(
                        p.metadata.name, bnk_ns, grace_period_seconds=10,
                    )
                    deleted.append(p.metadata.name)
                result = {
                    "component": "FLO Operator",
                    "status": "restarted",
                    "deleted_pods": deleted,
                    "message": f"Deleted {len(deleted)} FLO pod(s)",
                }
            else:
                # No FLO pod anywhere — most likely a direct-helm install where
                # FLO (Forge deploy-flow) was never deployed. Not a fault.
                result = {
                    "component": "FLO Operator",
                    "status": "not_found",
                    "message": (
                        f"No FLO Operator pods found in {bnk_ns}. FLO is only "
                        "present on Forge deploy-flow installs — this is expected "
                        "on a direct-helm install, not necessarily a fault."
                    ),
                }
        restarted.append(result)

    if request.restart_tmm:
        # TMM pods are DaemonSet-managed
        core_v1 = k8s_client.CoreV1Api(api_client)
        pods = core_v1.list_namespaced_pod(bnk_ns)
        tmm_pods = [
            p for p in pods.items
            if p.metadata.name.startswith("f5-tmm")
        ]
        if tmm_pods:
            deleted = []
            for p in tmm_pods:
                core_v1.delete_namespaced_pod(
                    p.metadata.name, bnk_ns, grace_period_seconds=30,
                )
                deleted.append(p.metadata.name)
                logger.info(f"Recovery: deleted TMM pod {p.metadata.name}")
            restarted.append({
                "component": "TMM",
                "status": "restarted",
                "deleted_pods": deleted,
                "message": (
                    f"Deleted {len(deleted)} TMM pod(s). "
                    "WARNING: Traffic processing interrupted until TMM restarts (~2-3 min)."
                ),
            })
        else:
            restarted.append({
                "component": "TMM",
                "status": "not_found",
                "message": f"No TMM pods found in {bnk_ns} namespace",
            })

    cache.delete(f"recovery:status:{cluster_id}")
    cache.delete(f"bnk:pods:{cluster_id}")
    cache.delete_pattern(f"bnk:data:{cluster_id}:*")
    cache.delete(f"tmm:debug:pods:{cluster_id}")

    component_list = ", ".join(r["component"] for r in restarted if r["status"] == "restarted")
    return PlatformRestartResponse(
        success=any(r["status"] == "restarted" for r in restarted),
        message=f"Restarted: {component_list}" if component_list else "No components restarted",
        restarted=restarted,
    )


@router.post(
    "/k8s/clusters/{cluster_id}/recovery/multus-infra",
    response_model=MultusInfraRecoveryResponse,
    dependencies=[Depends(require_cluster_mutable)],
)
@handle_route_errors("recover Multus and Infra")
def recover_multus_infra(
    cluster_id: int,
    db: Session = Depends(get_db),
):
    """
    1-click recovery for TMM Multus secondary interfaces & stuck Infra CRs.

    Pre-verifies kube-multus-ds readiness and referenced NADs, patches
    daemonset/f5-tmm for a rolling restart, reconciles stuck Infra CRs,
    and returns crisp verification state.
    """
    k8s_service = KubernetesService(db)
    cluster = k8s_service.get_cluster(cluster_id)
    api_client = k8s_service.load_kubeconfig(cluster)
    release_db_session(db)

    info = _inspect_multus_and_infra(api_client, cluster)
    bnk_ns = info["bnk_ns"]
    steps: list[dict] = []

    multus_ds = info["multus_ds"]
    if not info["multus_ready"]:
        ds_detail = (
            f"{multus_ds['namespace']}/{multus_ds['name']} ({multus_ds['ready']}/{multus_ds['desired']} ready)"
            if multus_ds
            else "kube-multus-ds not found"
        )
        return MultusInfraRecoveryResponse(
            success=False,
            message=f"Multus DaemonSet is not ready ({ds_detail}). Fix Multus before restarting TMM.",
            steps=[{"step": "verify_multus_daemonset", "status": "failed", "detail": ds_detail}],
            verification={"multus_ready": False, "nads_verified": False},
        )
    steps.append({
        "step": "verify_multus_daemonset",
        "status": "ok",
        "detail": f"{multus_ds['namespace']}/{multus_ds['name']} ({multus_ds['ready']}/{multus_ds['desired']} ready)",
    })

    if info["missing_nads"]:
        missing_str = ", ".join(info["missing_nads"])
        return MultusInfraRecoveryResponse(
            success=False,
            message=f"Referenced NetworkAttachmentDefinition(s) missing: {missing_str}",
            steps=steps + [{"step": "verify_network_attachment_definitions", "status": "failed", "detail": missing_str}],
            verification={"multus_ready": True, "nads_verified": False, "missing_nads": info["missing_nads"]},
        )
    steps.append({
        "step": "verify_network_attachment_definitions",
        "status": "ok",
        "detail": f"{len(info['referenced_nads'])} referenced NAD(s) verified",
    })

    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    apps_v1 = k8s_client.AppsV1Api(api_client)
    custom_api = k8s_client.CustomObjectsApi(api_client)
    tmm_restarted = False
    reconciled_infras: list[str] = []

    try:
        ds_name = "f5-tmm"
        try:
            ds_list = apps_v1.list_namespaced_daemon_set(bnk_ns, _request_timeout=(3, 8)).items or []
            for ds in ds_list:
                if (ds.metadata.name or "").startswith("f5-tmm"):
                    ds_name = ds.metadata.name
                    break
        except k8s_client.rest.ApiException:
            pass

        try:
            apps_v1.patch_namespaced_daemon_set(
                name=ds_name,
                namespace=bnk_ns,
                body={"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": now_iso}}}}},
                _request_timeout=(3, 10),
            )
            tmm_restarted = True
            steps.append({
                "step": "rolling_restart_f5_tmm",
                "status": "ok",
                "detail": f"Patched daemonset/{ds_name} in {bnk_ns} (restartedAt={now_iso})",
            })
        except k8s_client.rest.ApiException as exc:
            return MultusInfraRecoveryResponse(
                success=False,
                message=f"Failed to patch daemonset/{ds_name} in {bnk_ns}: {exc.reason}",
                steps=steps + [{"step": "rolling_restart_f5_tmm", "status": "failed", "detail": str(exc.reason)}],
                verification={"multus_ready": True, "nads_verified": True, "tmm_restarted": False},
            )

        targets = info["stuck_infras"] or [(ns, name, ver, "reconcile") for ns, name, ver, _ in info["infra_items"]]
        if targets:
            for i_ns, i_name, ver, _ in targets:
                try:
                    custom_api.patch_namespaced_custom_object(
                        group="gateway.k8s.f5.com",
                        version=ver,
                        namespace=i_ns,
                        plural="infras",
                        name=i_name,
                        body={"metadata": {"annotations": {"bnk-forge.f5.com/reconciledAt": now_iso}}},
                        _request_timeout=(3, 10),
                    )
                    reconciled_infras.append(f"{i_ns}/{i_name}")
                except k8s_client.rest.ApiException as exc:
                    steps.append({
                        "step": "reconcile_infra_cr",
                        "status": "warning",
                        "detail": f"{i_ns}/{i_name}: {exc.reason}",
                    })
            if reconciled_infras:
                steps.append({
                    "step": "reconcile_infra_cr",
                    "status": "ok",
                    "detail": f"Reconciled {', '.join(reconciled_infras)}",
                })
        else:
            steps.append({"step": "reconcile_infra_cr", "status": "skipped", "detail": "No Infra CRs present"})

        return MultusInfraRecoveryResponse(
            success=True,
            message=(
                f"Triggered rolling restart on daemonset/{ds_name} in {bnk_ns}"
                + (f" and reconciled {', '.join(reconciled_infras)}" if reconciled_infras else "")
                + ". TMM secondary Multus interfaces (net1/net2) and Infra programming settle within ~60-90s."
            ),
            steps=steps,
            verification={
                "namespace": bnk_ns,
                "multus_ready": True,
                "nads_verified": True,
                "referenced_nads": info["referenced_nads"],
                "tmm_daemonset": ds_name,
                "tmm_restarted": tmm_restarted,
                "reconciled_infras": reconciled_infras,
                "restarted_at": now_iso,
            },
        )
    finally:
        cache.delete(f"recovery:status:{cluster_id}")
        cache.delete(f"bnk:pods:{cluster_id}")
        cache.delete_pattern(f"bnk:data:{cluster_id}:*")
        cache.delete(f"tmm:debug:pods:{cluster_id}")
