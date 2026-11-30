"""
Scanner prerequisite analyzers — detect cert-manager, Multus, SR-IOV,
HugePages, storage classes, and Gateway API CRDs.

All functions are pure (dict in → dict out) with no I/O.
"""

import re
from typing import Any

from services.bnk_compatibility_service import BnkCompatibilityService
from services.scanner.constants import (
    CERT_MANAGER_EXPECTED_CRDS,
    DPF_CORE_CRDS,
    DPF_CRD_GROUPS,
    DPF_SERVICE_CRDS,
    GATEWAY_API_CRD_GROUPS,
    GATEWAY_API_RECOMMENDED_CRDS,
    GATEWAY_API_STANDARD_CRDS,
    KAMAJI_CORE_CRDS,
    KAMAJI_CRD_GROUPS,
    PrerequisiteStatus,
)
from services.scanner.nodes import is_kind_cluster, is_local_cluster, parse_cpu_cores, parse_memory_gib

# Fallback Kubernetes minor range when BnkCompatibilityService has no DB session
_BNK_24_MIN_K8S = (1, 32)
_BNK_24_MAX_K8S = (1, 35)

# EC2 instance max-ENI limits by size tier for TMM multi-NIC placement checks.
_EC2_SIZE_MAX_ENIS: dict[str, int] = {
    "nano": 2,
    "micro": 2,
    "small": 3,
    "medium": 3,
    "large": 3,
    "xlarge": 4,
    "2xlarge": 4,
    "4xlarge": 8,
    "8xlarge": 8,
    "9xlarge": 8,
    "12xlarge": 8,
    "16xlarge": 15,
    "18xlarge": 15,
    "24xlarge": 15,
    "32xlarge": 15,
    "48xlarge": 15,
    "metal": 15,
}


def _estimate_ec2_max_enis(instance_type: str | None) -> int | None:
    """Return estimated AWS EC2 max ENIs per instance from its size suffix."""
    if not instance_type or "." not in instance_type:
        return None
    size = instance_type.strip().lower().rsplit(".", 1)[-1]
    return _EC2_SIZE_MAX_ENIS.get(size)


def _parse_mm_string(raw: str | None, fallback: tuple[int, int]) -> tuple[int, int]:
    if not raw:
        return fallback
    m = re.match(r"^\s*v?(\d+)\.(\d+)", str(raw))
    if not m:
        return fallback
    return int(m.group(1)), int(m.group(2))


def _parse_k8s_major_minor(version_info: dict | None) -> tuple[int, int] | None:
    """Parse numeric (major, minor) from version_info (handles EKS suffixes like ``'32+'``)."""
    if not version_info:
        return None
    major_raw = str(version_info.get("major") or "")
    minor_raw = str(version_info.get("minor") or "")
    m_maj = re.match(r"^(\d+)", major_raw.strip())
    m_min = re.match(r"^(\d+)", minor_raw.strip())
    if m_maj and m_min:
        return int(m_maj.group(1)), int(m_min.group(1))
    git_v = str(version_info.get("git_version") or "")
    m_git = re.search(r"v?(\d+)\.(\d+)", git_v)
    if m_git:
        return int(m_git.group(1)), int(m_git.group(2))
    return None


# ---------------------------------------------------------------------------
# Cluster Info
# ---------------------------------------------------------------------------


def analyze_cluster_info(
    cluster,
    version_info: dict | None,
    nodes: list[dict],
    namespaces: list[str],
    *,
    db=None,
    target_track: str = "2.4",
) -> dict[str, Any]:
    """Analyze basic cluster info, track K8s compatibility from BnkCompatibilityService, and worker sizing."""
    compat = BnkCompatibilityService.get_track_compatibility(db, target_track)
    resolved_track = str(compat.get("track") or target_track or "2.4")
    target_label = str(compat.get("label") or f"BNK {resolved_track}")
    min_k8s_str = str(compat.get("k8s_min") or "1.32")
    max_k8s_str = str(compat.get("k8s_max") or "1.35")
    min_k8s_tuple = _parse_mm_string(min_k8s_str, _BNK_24_MIN_K8S)
    max_k8s_tuple = _parse_mm_string(max_k8s_str, _BNK_24_MAX_K8S)
    min_vcpu = float(compat.get("min_worker_vcpu") or 4)
    min_mem_gb = float(compat.get("min_worker_memory_gb") or 8)
    cpu_floor = max(1.0, min_vcpu - 0.5)
    mem_floor = max(1.0, min_mem_gb - 0.5)

    distribution = _detect_distribution(cluster, nodes)
    ready_nodes = [n for n in nodes if n.get("ready")]
    hp_nodes = [n for n in nodes if n.get("is_hp_node")]

    k8s_mm = _parse_k8s_major_minor(version_info)
    if k8s_mm is None:
        version_status = "unknown"
        bnk_241_compatible: bool | None = None
    elif k8s_mm < min_k8s_tuple:
        version_status = "unsupported_old"
        bnk_241_compatible = False
    elif k8s_mm > max_k8s_tuple:
        version_status = "untested_new"
        bnk_241_compatible = True
    else:
        version_status = "supported"
        bnk_241_compatible = True

    worker_nodes = [
        n for n in nodes
        if not set(n.get("roles") or []).issubset({"control-plane", "master"})
    ] or nodes
    worker_cpus: list[float] = []
    worker_mems: list[float] = []
    tmm_capable_nodes = 0
    prod_capable_nodes = 0
    architectures: set[str] = set()

    for n in worker_nodes:
        arch = n.get("architecture")
        if arch:
            architectures.add(str(arch))
        alloc = n.get("allocatable") or {}
        cpu_c = alloc.get("cpu_cores")
        if cpu_c is None and alloc.get("cpu") is not None:
            cpu_c = parse_cpu_cores(alloc.get("cpu"))
        mem_g = alloc.get("memory_gib")
        if mem_g is None and alloc.get("memory") is not None:
            mem_g = parse_memory_gib(alloc.get("memory"))
        if cpu_c is not None:
            worker_cpus.append(float(cpu_c))
        if mem_g is not None:
            worker_mems.append(float(mem_g))
        if cpu_c is not None and mem_g is not None:
            if cpu_c >= cpu_floor and mem_g >= mem_floor:
                tmm_capable_nodes += 1
            if cpu_c >= 7.5 and mem_g >= 15.0:
                prod_capable_nodes += 1

    return {
        "version": version_info.get("git_version") if version_info else None,
        "major": version_info.get("major") if version_info else None,
        "minor": version_info.get("minor") if version_info else None,
        "platform": version_info.get("platform") if version_info else None,
        "distribution": distribution,
        "cloud_provider": cluster.cloud_provider,
        "region": cluster.region,
        "version_status": version_status,
        "bnk_241_k8s_compatible": bnk_241_compatible,
        "target_bnk_track": resolved_track,
        "target_bnk_label": target_label,
        "min_supported_k8s": min_k8s_str,
        "max_supported_k8s": max_k8s_str,
        "architectures": sorted(architectures),
        "sizing_readiness": {
            "worker_nodes": len(worker_nodes) if nodes else 0,
            "tmm_capable_nodes": tmm_capable_nodes,
            "prod_capable_nodes": prod_capable_nodes,
            "max_worker_cpu_cores": max(worker_cpus) if worker_cpus else None,
            "max_worker_memory_gib": max(worker_mems) if worker_mems else None,
            "min_worker_vcpu": int(min_vcpu),
            "min_worker_memory_gb": int(min_mem_gb),
            "min_tmm_enis": int(compat.get("min_tmm_enis") or 3),
            "dssm_quorum_nodes": int(compat.get("dssm_quorum_nodes") or 3),
        },
        "node_count": len(nodes),
        "nodes_ready": len(ready_nodes),
        "hp_nodes": len(hp_nodes),
        "hp_node_details": [
            {
                "name": n["name"],
                "instance_type": n.get("instance_type"),
                "zone": n.get("zone"),
                "ready": n.get("ready"),
            }
            for n in hp_nodes
        ],
        "namespaces": len(namespaces),
        # Cheap local/lab-cluster detection (kind, minikube, Docker Desktop) —
        # Node-API-only, no privileged probe. See node_readiness_service for
        # the privileged CNI-plugin / core_pattern probe (issue #387).
        "is_kind": is_kind_cluster(nodes),
        "is_local": is_local_cluster(nodes),
    }


def analyze_eks_readiness(
    cluster_info: dict[str, Any],
    nodes: list[dict[str, Any]],
    *,
    daemonsets: list[dict[str, Any]] | None = None,
    kube_system_pods: list[dict[str, Any]] | None = None,
    storage: dict[str, Any] | None = None,
    cluster=None,
) -> dict[str, Any]:
    """Evaluate brownfield AWS EKS readiness (VPC CNI, EC2 ENIs, AMI/OS, dSSM quorum, CSI/ALB/OIDC)."""
    dist = (cluster_info.get("distribution") or "").lower()
    cp = (cluster_info.get("cloud_provider") or "").lower()
    if dist != "eks" and cp not in ("aws", "eks"):
        return {"applicable": False}

    sizing = cluster_info.get("sizing_readiness") or {}
    min_tmm_enis = int(sizing.get("min_tmm_enis") or 3)
    quorum_target = int(sizing.get("dssm_quorum_nodes") or 3)

    ds_list = daemonsets or []
    ks_pods = kube_system_pods or []
    vpc_cni_detected = any(
        (ds.get("name") == "aws-node" and ds.get("namespace") == "kube-system")
        for ds in ds_list
    ) or any(
        str(pod.get("name") or "").startswith("aws-node")
        for pod in ks_pods
    )
    alb_controller_detected = any(
        "aws-load-balancer-controller" in str(pod.get("name") or "")
        for pod in ks_pods
    )

    fargate_nodes: list[str] = []
    bottlerocket_nodes: list[str] = []
    role_bnk_nodes: list[str] = []
    undersized_eni_nodes: list[dict[str, Any]] = []
    edge_eni_nodes: list[dict[str, Any]] = []
    eni_capable_nodes = 0
    ready_workers = 0

    for n in nodes:
        labels = n.get("labels") or {}
        name = n.get("name") or "unknown"
        os_image = str(n.get("os_image") or "")
        instance_type = n.get("instance_type")
        if n.get("ready"):
            ready_workers += 1
        if labels.get("eks.amazonaws.com/compute-type") == "fargate" or name.startswith("fargate-"):
            fargate_nodes.append(name)
        if "bottlerocket" in os_image.lower():
            bottlerocket_nodes.append(name)
        if labels.get("role") == "bnk" or labels.get("node-role.kubernetes.io/f5-tmm") is not None:
            role_bnk_nodes.append(name)

        max_enis = _estimate_ec2_max_enis(instance_type)
        if max_enis is not None:
            if max_enis < min_tmm_enis:
                undersized_eni_nodes.append(
                    {"name": name, "instance_type": instance_type, "max_enis": max_enis}
                )
            else:
                eni_capable_nodes += 1
                if max_enis == min_tmm_enis:
                    edge_eni_nodes.append(
                        {"name": name, "instance_type": instance_type, "max_enis": max_enis}
                    )

    meta = getattr(cluster, "meta_data", None) or {}
    oidc_configured = bool(
        meta.get("oidc_issuer_url")
        or meta.get("cluster_oidc_issuer_url")
    )
    stor = storage or {}
    return {
        "applicable": True,
        "vpc_cni_detected": vpc_cni_detected,
        "alb_controller_detected": alb_controller_detected,
        "oidc_configured": oidc_configured,
        "has_ebs_csi_driver": bool(stor.get("has_ebs_csi_driver")),
        "has_gp3": bool(stor.get("has_gp3")),
        "ready_workers": ready_workers,
        "dssm_quorum_target": quorum_target,
        "dssm_quorum_met": ready_workers >= quorum_target,
        "min_tmm_enis": min_tmm_enis,
        "eni_capable_nodes": eni_capable_nodes,
        "undersized_eni_nodes": undersized_eni_nodes,
        "edge_eni_nodes": edge_eni_nodes,
        "fargate_nodes": fargate_nodes,
        "bottlerocket_nodes": bottlerocket_nodes,
        "role_bnk_nodes": role_bnk_nodes,
    }


# Cloud provider → distribution mapping (data-driven)
_CLOUD_DISTRIBUTION: dict[str, str] = {
    "eks": "EKS",
    "aws": "EKS",
    "aks": "AKS",
    "azure": "AKS",
    "gke": "GKE",
    "gcp": "GKE",
    "on-prem": "on-prem",
}

# Node label substring → distribution detection
_LABEL_DISTRIBUTION: list[tuple[str, str]] = [
    ("eks.amazonaws.com", "EKS"),
    ("cloud.google.com", "GKE"),
    ("kubernetes.azure.com", "AKS"),
    ("openshift.io", "OpenShift"),
]


def _detect_distribution(cluster, nodes: list[dict]) -> str:
    """Detect cluster distribution from cloud_provider or node labels."""
    distribution = _CLOUD_DISTRIBUTION.get(cluster.cloud_provider, "generic")

    context = (getattr(cluster, "context", None) or "").strip().lower()
    api_server = (getattr(cluster, "api_server", None) or "").strip().lower()
    if "openshift" in context or "okd" in context or "openshift" in api_server:
        return "OpenShift"

    if distribution == "generic" and nodes:
        for n in nodes:
            labels = n.get("labels", {})
            for substring, dist in _LABEL_DISTRIBUTION:
                if any(substring in label for label in labels):
                    return dist
    return distribution


# ---------------------------------------------------------------------------
# cert-manager
# ---------------------------------------------------------------------------


def analyze_cert_manager(
    crds: list[dict], cert_manager_pods: list[dict], helm_releases: list[dict]
) -> dict[str, Any]:
    """Detect cert-manager installation status."""
    cert_crds = [c for c in crds if c.get("group") == "cert-manager.io"]
    has_crds = len(cert_crds) > 0
    found_kinds = {c["kind"] for c in cert_crds}

    running_pods = [p for p in cert_manager_pods if p.get("phase") == "Running"]
    controller_pods = [
        p for p in running_pods
        if "cert-manager" in p.get("name", "")
        and "webhook" not in p.get("name", "")
        and "cainjector" not in p.get("name", "")
    ]
    webhook_pods = [p for p in running_pods if "webhook" in p.get("name", "")]
    cainjector_pods = [p for p in running_pods if "cainjector" in p.get("name", "")]

    version = _extract_cert_manager_version(cert_manager_pods)

    helm_release = next(
        (r for r in helm_releases if r.get("name") == "cert-manager"),
        None,
    )

    if has_crds and running_pods:
        status = PrerequisiteStatus.DETECTED
    elif has_crds or cert_manager_pods:
        status = PrerequisiteStatus.PARTIAL
    else:
        status = PrerequisiteStatus.MISSING

    return {
        "status": status,
        "version": version,
        "crds_installed": has_crds,
        "crd_count": len(cert_crds),
        "crd_kinds": sorted(found_kinds),
        "missing_crds": sorted(CERT_MANAGER_EXPECTED_CRDS - found_kinds) if has_crds else [],
        "pods": {
            "controller": len(controller_pods),
            "webhook": len(webhook_pods),
            "cainjector": len(cainjector_pods),
            "total_running": len(running_pods),
        },
        "helm_release": helm_release,
    }


def _extract_cert_manager_version(pods: list[dict]) -> str | None:
    """Extract cert-manager version from pod container images."""
    for pod in pods:
        for container in pod.get("containers", []):
            match = re.search(r"cert-manager.*?:v?([\d.]+)", container.get("image", ""))
            if match:
                return match.group(1)
    return None


# ---------------------------------------------------------------------------
# Multus CNI
# ---------------------------------------------------------------------------


def pick_primary_multus_daemonset(daemonsets: list[dict]) -> dict | None:
    """Select the primary Multus DaemonSet from a cluster-wide list.

    This is the single source of truth for "which DaemonSet is Multus" — used
    by both the fetch side (to decide which namespace to query for pods) and
    the analyze side (to report the DaemonSet). If the two ever disagreed, the
    fetch would query namespace A while the analyzer reported namespace B and
    ``running_pods`` would silently drop to 0 (Issue #202 re-armed), so both
    callers MUST route through here.

    Candidates are any DaemonSet whose name contains ``multus``. They are ranked
    deterministically, highest first:

      1. named exactly ``multus`` (upstream OpenShift/ROKS primary),
      2. named ``kube-multus-ds`` (the upstream/Forge-installer name — see
         ``modules/bare_metal/install_multus.py``; the vanilla pod names are
         ``kube-multus-ds-*``),
      3. any remaining ``multus``-named DaemonSet, broken by sorted name so the
         result never depends on API list order.

    Returns the chosen DaemonSet dict, or ``None`` if no candidate matches.
    Tolerates ``name`` being absent or ``None`` (treated as an empty string).
    """
    candidates = [
        ds for ds in daemonsets if "multus" in (ds.get("name") or "").lower()
    ]
    if not candidates:
        return None

    def _rank(ds: dict) -> tuple[int, str]:
        name = (ds.get("name") or "").lower()
        if name == "multus":
            return (0, name)
        if name == "kube-multus-ds":
            return (1, name)
        return (2, name)

    return min(candidates, key=_rank)


def analyze_multus(
    crds: list[dict],
    crd_names: set[str],
    multus_pods: list[dict],
    daemonsets: list[dict],
    nads: list[dict] | None = None,
) -> dict[str, Any]:
    """Detect Multus CNI installation and NetworkAttachmentDefinition CR instances."""
    has_nad_crd = "network-attachment-definitions.k8s.cni.cncf.io" in crd_names
    primary_ds = pick_primary_multus_daemonset(daemonsets)

    running_multus_pods = [
        p
        for p in multus_pods
        if "multus" in (p.get("name") or "").lower() and p.get("phase") == "Running"
    ]

    multus_daemonset_info = None
    ds_has_ready = False
    if primary_ds:
        ready_count = primary_ds.get("ready") or 0
        ds_has_ready = ready_count > 0
        multus_daemonset_info = {
            "name": primary_ds.get("name"),
            "namespace": primary_ds.get("namespace"),
            "desired": primary_ds.get("desired"),
            "ready": ready_count,
        }

    # Require actual running Multus pods OR ready > 0 on the DaemonSet so a 0/N
    # CrashLoopBackOff Multus DaemonSet reports PARTIAL instead of false DETECTED.
    if has_nad_crd and (running_multus_pods or ds_has_ready):
        status = PrerequisiteStatus.DETECTED
    elif has_nad_crd or primary_ds:
        status = PrerequisiteStatus.PARTIAL
    else:
        status = PrerequisiteStatus.MISSING

    nad_list = list(nads or [])
    return {
        "status": status,
        "nad_crd_installed": has_nad_crd,
        "daemonset": multus_daemonset_info,
        "running_pods": len(running_multus_pods),
        "nad_count": len(nad_list),
        "nads": nad_list,
    }


# ---------------------------------------------------------------------------
# SR-IOV
# ---------------------------------------------------------------------------


def analyze_sriov(
    nodes: list[dict], daemonsets: list[dict], kube_system_pods: list[dict]
) -> dict[str, Any]:
    """Detect SR-IOV device plugin and VF availability."""
    sriov_ds = [
        ds
        for ds in daemonsets
        if "sriov" in ds.get("name", "").lower()
        or "device-plugin" in ds.get("name", "").lower()
    ]

    sriov_daemonset_info = None
    if sriov_ds:
        ds = sriov_ds[0]
        sriov_daemonset_info = {
            "name": ds["name"],
            "namespace": ds["namespace"],
            "desired": ds["desired"],
            "ready": ds["ready"],
            "images": ds.get("images", []),
        }

    nodes_with_sriov = []
    total_vfs = 0
    for n in nodes:
        sriov_alloc = n.get("allocatable", {}).get("sriov_resources", {})
        sriov_cap = n.get("capacity", {}).get("sriov_resources", {})
        if sriov_alloc or sriov_cap:
            vf_count = sum(int(v) for v in (sriov_cap or sriov_alloc).values() if v)
            total_vfs += vf_count
            nodes_with_sriov.append(
                {
                    "name": n["name"],
                    "resources": sriov_cap or sriov_alloc,
                    "vf_count": vf_count,
                    "instance_type": n.get("instance_type"),
                }
            )

    if sriov_ds and nodes_with_sriov:
        status = PrerequisiteStatus.DETECTED
    elif sriov_ds or nodes_with_sriov:
        status = PrerequisiteStatus.PARTIAL
    else:
        status = PrerequisiteStatus.MISSING

    return {
        "status": status,
        "device_plugin": sriov_daemonset_info,
        "nodes_with_vfs": len(nodes_with_sriov),
        "total_vfs": total_vfs,
        "node_details": nodes_with_sriov,
    }


# ---------------------------------------------------------------------------
# HugePages
# ---------------------------------------------------------------------------


def analyze_hugepages(nodes: list[dict]) -> dict[str, Any]:
    """Detect HugePages configuration on nodes."""
    nodes_with_hugepages = []
    max_2mi_gib = 0.0
    for n in nodes:
        alloc = n.get("allocatable", {})
        hp_2mi = alloc.get("hugepages_2mi")
        hp_1gi = alloc.get("hugepages_1gi")
        hp_2mi_gib = parse_memory_gib(hp_2mi) or 0.0
        if hp_2mi_gib > max_2mi_gib:
            max_2mi_gib = hp_2mi_gib

        # Explicit parens for clarity (and binds tighter than or)
        if (hp_2mi and hp_2mi != "0") or (hp_1gi and hp_1gi != "0"):
            nodes_with_hugepages.append(
                {
                    "name": n["name"],
                    "hugepages_2mi": hp_2mi,
                    "hugepages_2mi_gib": hp_2mi_gib,
                    "hugepages_1gi": hp_1gi,
                    "instance_type": n.get("instance_type"),
                    "is_hp_node": n.get("is_hp_node", False),
                }
            )

    status = PrerequisiteStatus.DETECTED if nodes_with_hugepages else PrerequisiteStatus.MISSING

    return {
        "status": status,
        "nodes_with_hugepages": len(nodes_with_hugepages),
        "max_2mi_gib": round(max_2mi_gib, 3),
        "meets_lab_2mi_minimum": max_2mi_gib >= 1.9,
        "meets_small_2mi_minimum": max_2mi_gib >= 2.9,
        "node_details": nodes_with_hugepages,
    }


# ---------------------------------------------------------------------------
# Storage Classes
# ---------------------------------------------------------------------------


def analyze_storage(
    storage_classes: list[dict],
    *,
    csi_drivers: frozenset[str] = frozenset(),
    provider: str | None = None,
) -> dict[str, Any]:
    """Analyze available storage classes and EKS EBS CSI driver readiness."""
    default = next((sc for sc in storage_classes if sc.get("is_default")), None)
    has_gp3 = any(
        sc["name"] == "gp3" or "gp3" in sc.get("provisioner", "")
        for sc in storage_classes
    )
    has_gp2 = any(
        sc["name"] == "gp2" or "gp2" in sc.get("provisioner", "")
        for sc in storage_classes
    )
    has_ebs_csi_driver = "ebs.csi.aws.com" in csi_drivers
    has_csi_storage_class = any(sc.get("provisioner") == "ebs.csi.aws.com" for sc in storage_classes)
    has_in_tree_ebs_default = bool(default and default.get("provisioner") == "kubernetes.io/aws-ebs")

    ebs_csi_warning: str | None = None
    is_eks = (provider or "").lower() in ("eks", "aws")
    if is_eks and storage_classes:
        if has_in_tree_ebs_default and not has_ebs_csi_driver:
            ebs_csi_warning = (
                f"Default StorageClass '{default['name']}' uses deprecated in-tree provisioner "
                "kubernetes.io/aws-ebs without ebs.csi.aws.com CSIDriver; PVCs for BNK DSSM will hang Pending."
            )
        elif not has_ebs_csi_driver and not has_csi_storage_class and has_gp2 and not has_gp3:
            ebs_csi_warning = (
                "AWS EBS CSI driver (ebs.csi.aws.com) was not detected. Enable aws-ebs-csi-driver "
                "and configure a gp3 default StorageClass."
            )

    if not storage_classes:
        status = PrerequisiteStatus.MISSING
    elif ebs_csi_warning:
        status = PrerequisiteStatus.PARTIAL
    else:
        status = PrerequisiteStatus.DETECTED

    return {
        "status": status,
        "count": len(storage_classes),
        "default": default.get("name") if default else None,
        "has_gp3": has_gp3,
        "has_gp2": has_gp2,
        "has_ebs_csi_driver": has_ebs_csi_driver,
        "ebs_csi_warning": ebs_csi_warning,
        "classes": storage_classes,
    }


# ---------------------------------------------------------------------------
# Gateway API
# ---------------------------------------------------------------------------


def analyze_gateway_api(
    crds: list[dict],
    crd_names: set[str],
    gateways: list,
    gatewayclasses: list,
) -> dict[str, Any]:
    """Detect Gateway API CRDs and resources."""
    gateway_crds = [
        c for c in crds if c.get("group") in GATEWAY_API_CRD_GROUPS
    ]

    found_standard = GATEWAY_API_STANDARD_CRDS & crd_names
    missing_standard = GATEWAY_API_STANDARD_CRDS - crd_names
    missing_recommended = GATEWAY_API_RECOMMENDED_CRDS - crd_names

    versions: set[str] = set()
    for c in gateway_crds:
        versions.update(c.get("versions", []))

    if found_standard == GATEWAY_API_STANDARD_CRDS:
        status = PrerequisiteStatus.DETECTED
    elif found_standard:
        status = PrerequisiteStatus.PARTIAL
    else:
        status = PrerequisiteStatus.MISSING

    return {
        "status": status,
        "crds_installed": len(gateway_crds),
        "standard_crds_found": sorted(found_standard),
        "standard_crds_missing": sorted(missing_standard),
        "recommended_crds_missing": sorted(missing_recommended),
        "has_reference_grant": "referencegrants.gateway.networking.k8s.io" in crd_names,
        "api_versions": sorted(versions),
        "gatewayclasses": len(gatewayclasses),
        "gateways": len(gateways),
    }


# ---------------------------------------------------------------------------
# NVIDIA DPF (DOCA Platform Framework)
# ---------------------------------------------------------------------------


def analyze_dpf(
    crds: list[dict],
    crd_names: set[str],
    dpf_operator_configs: list,
    dpudevices: list,
    dpusets: list,
    dpuclusters: list,
    dpuservices: list,
    bfbs: list,
    helm_releases: list[dict],
) -> dict[str, Any]:
    """Detect NVIDIA DPF installation and summarize DPU infrastructure."""
    dpf_crds = [c for c in crds if c.get("group") in DPF_CRD_GROUPS]
    has_crds = len(dpf_crds) > 0

    found_core = DPF_CORE_CRDS & crd_names
    found_service = DPF_SERVICE_CRDS & crd_names

    # Extract version from DPFOperatorConfig status or operator pod image
    version = _extract_dpf_version(dpf_operator_configs, helm_releases)

    # Determine operator health from DPFOperatorConfig conditions
    operator_ready = False
    operator_conditions: list[dict[str, str]] = []
    if dpf_operator_configs:
        cfg = dpf_operator_configs[0]
        conditions_list = (
            cfg.get("status", {}).get("conditions") or []
        )
        operator_conditions = [
            {
                "type": c.get("type", ""),
                "status": c.get("status", ""),
                "reason": c.get("reason", ""),
            }
            for c in conditions_list
        ]
        operator_ready = any(
            c.get("type") == "Ready" and c.get("status") == "True"
            for c in conditions_list
        )

    # Count DPU devices by condition
    devices_ready = sum(
        1
        for d in dpudevices
        if any(
            c.get("type") == "Ready" and c.get("status") == "True"
            for c in (d.get("status", {}).get("conditions") or [])
        )
    )

    # Determine status
    if has_crds and dpf_operator_configs and operator_ready:
        status = PrerequisiteStatus.DETECTED
    elif has_crds or dpf_operator_configs:
        status = PrerequisiteStatus.PARTIAL
    else:
        status = PrerequisiteStatus.MISSING

    # Helm release for DPF operator
    dpf_helm = next(
        (r for r in helm_releases if "dpf" in r.get("name", "").lower()),
        None,
    )

    return {
        "status": status,
        "version": version,
        "crds_installed": len(dpf_crds),
        "core_crds_found": sorted(found_core),
        "core_crds_missing": sorted(DPF_CORE_CRDS - found_core),
        "service_crds_found": sorted(found_service),
        "operator": {
            "configured": len(dpf_operator_configs) > 0,
            "ready": operator_ready,
            "conditions": operator_conditions,
        },
        "devices": {
            "total": len(dpudevices),
            "ready": devices_ready,
        },
        "dpusets": len(dpusets),
        "dpuclusters": len(dpuclusters),
        "dpuservices": len(dpuservices),
        "bfbs": len(bfbs),
        "helm_release": dpf_helm,
    }


def _extract_dpf_version(
    dpf_operator_configs: list, helm_releases: list[dict]
) -> str | None:
    """Extract DPF version from operator config status or Helm release."""
    # Prefer version from DPFOperatorConfig status
    for cfg in dpf_operator_configs:
        version = cfg.get("status", {}).get("version")
        if version:
            return version

    # Fallback to Helm release metadata
    for r in helm_releases:
        if "dpf" in r.get("name", "").lower():
            return r.get("version")

    return None


# ---------------------------------------------------------------------------
# Kamaji (multi-tenant K8s control plane)
# ---------------------------------------------------------------------------


def analyze_kamaji(
    crds: list[dict],
    crd_names: set[str],
    kamaji_pods: list[dict],
    kamaji_tcps: list,
    helm_releases: list[dict],
) -> dict[str, Any]:
    """Detect Kamaji multi-tenant control plane manager.

    Kamaji is an optional prerequisite for DPF — it provides managed K8s
    control planes for DPU clusters.  If not installed, DPF can still work
    with static DPU clusters (bring-your-own control plane).
    """
    kamaji_crds = [c for c in crds if c.get("group") in KAMAJI_CRD_GROUPS]
    has_crds = len(kamaji_crds) > 0
    found_core = KAMAJI_CORE_CRDS & crd_names

    # Pod health
    running_pods = [
        p for p in kamaji_pods if p.get("phase") == "Running"
    ]

    # Version from Helm release or pod image
    version = _extract_kamaji_version(kamaji_pods, helm_releases)

    kamaji_helm = next(
        (r for r in helm_releases if "kamaji" in r.get("name", "").lower()),
        None,
    )

    # Determine status
    if has_crds and running_pods:
        status = PrerequisiteStatus.DETECTED
    elif has_crds or kamaji_pods:
        status = PrerequisiteStatus.PARTIAL
    else:
        status = PrerequisiteStatus.MISSING

    return {
        "status": status,
        "version": version,
        "crds_installed": len(kamaji_crds),
        "core_crds_found": sorted(found_core),
        "core_crds_missing": sorted(KAMAJI_CORE_CRDS - found_core),
        "tenant_control_planes": len(kamaji_tcps),
        "pods_running": len(running_pods),
        "helm_release": kamaji_helm,
    }


def _extract_kamaji_version(
    kamaji_pods: list[dict], helm_releases: list[dict]
) -> str | None:
    """Extract Kamaji version from pod images or Helm release."""
    # Try Helm release first
    for r in helm_releases:
        if "kamaji" in r.get("name", "").lower():
            return r.get("version")

    # Fallback: extract from pod container image tag
    for pod in kamaji_pods:
        for c in pod.get("containers", []):
            image = c.get("image", "")
            if "kamaji" in image.lower():
                match = re.search(r":v?(\d+\.\d+\.\d+)", image)
                if match:
                    return match.group(1)

    return None


# ---------------------------------------------------------------------------
# CIS (Container Ingress Services) — D-023 Phase 1
# ---------------------------------------------------------------------------

_CIS_IMAGE_MARKER = "f5networks/k8s-bigip-ctlr"
_CIS_EOL_NOTE = "k8s-bigip-ctlr is End-of-Life as of April 2026"


def analyze_cis(
    cis_controllers: list[dict],
    cis_virtualservers: list[dict],
    cis_transportservers: list[dict],
    cis_ingresslinks: list[dict],
    cis_as3_configmaps: list[dict] | None = None,
    cis_f5_ingresses: list[dict] | None = None,
    openshift_routes: list[dict] | None = None,
) -> dict[str, Any]:
    """Detect CIS controller, parse external BIG-IP identity, and enumerate CIS CRs.

    Pure function — no I/O. All arguments come from fetch_scan_data.

    The ``cis_as3_configmaps``, ``cis_f5_ingresses``, and ``openshift_routes`` lists
    allow the CIS section to be emitted even when no cis.f5.com CRD group is registered
    (AS3-ConfigMap-only, Ingress-only, or Route-only clusters).
    Status rules:
      - DETECTED  → controller with bigip_url
      - PARTIAL   → controller without bigip_url, OR any AS3 ConfigMaps / Ingresses /
                    OpenShift Routes found
      - MISSING   → no controller and no AS3 ConfigMaps and no Ingresses and no Routes
                    and no CRD-based CRs

    Returns:
        {
          status: "detected" | "partial" | "missing",
          controller: {found, image, namespace, replicas_ready, bigip_url,
                       login_secret_ref: {name, namespace}},
          external_bigip: {host, port},
          inventory: {virtual_servers, transport_servers, ingresslinks,
                      as3_configmaps, f5_ingresses, openshift_routes},
          eol_note: str,
        }
    """
    cis_as3_configmaps = cis_as3_configmaps or []
    cis_f5_ingresses = cis_f5_ingresses or []
    openshift_routes = openshift_routes or []

    # Determine whether ANY CIS surface exists before deciding to return MISSING
    has_any_surface = bool(
        cis_controllers
        or cis_virtualservers
        or cis_transportservers
        or cis_ingresslinks
        or cis_as3_configmaps
        or cis_f5_ingresses
        or openshift_routes
    )

    if not has_any_surface:
        return {
            "status": PrerequisiteStatus.MISSING,
            "controller": {"found": False},
            "external_bigip": {},
            "inventory": {
                "virtual_servers": [],
                "transport_servers": [],
                "ingresslinks": [],
                "as3_configmaps": [],
                "f5_ingresses": [],
                "openshift_routes": [],
            },
            "eol_note": _CIS_EOL_NOTE,
        }

    # No controller but other surfaces found — partial / ConfigMap-only / Ingress-only /
    # Route-only mode
    if not cis_controllers:
        return {
            "status": PrerequisiteStatus.PARTIAL,
            "controller": {"found": False},
            "external_bigip": {},
            "inventory": {
                "virtual_servers": cis_virtualservers,
                "transport_servers": cis_transportservers,
                "ingresslinks": cis_ingresslinks,
                "as3_configmaps": cis_as3_configmaps,
                "f5_ingresses": cis_f5_ingresses,
                "openshift_routes": openshift_routes,
            },
            "eol_note": _CIS_EOL_NOTE,
        }

    controller_raw = cis_controllers[0]  # take first match
    image = next(
        (img for img in (controller_raw.get("images") or []) if _CIS_IMAGE_MARKER in (img or "")),
        None,
    )

    bigip_url, login_secret_ref, bigip_partition = _parse_cis_args(controller_raw.get("args") or [])
    host, port = _parse_bigip_url(bigip_url)

    controller_info: dict[str, Any] = {
        "found": True,
        "image": image,
        "namespace": controller_raw.get("namespace"),
        "replicas_ready": controller_raw.get("replicas_ready", 0),
        "bigip_url": bigip_url,
        "bigip_partition": bigip_partition,
        "login_secret_ref": login_secret_ref,
    }

    status = PrerequisiteStatus.DETECTED if bigip_url else PrerequisiteStatus.PARTIAL

    return {
        "status": status,
        "controller": controller_info,
        "external_bigip": {"host": host, "port": port},
        "inventory": {
            "virtual_servers": cis_virtualservers,
            "transport_servers": cis_transportservers,
            "ingresslinks": cis_ingresslinks,
            "as3_configmaps": cis_as3_configmaps,
            "f5_ingresses": cis_f5_ingresses,
            "openshift_routes": openshift_routes,
        },
        "eol_note": _CIS_EOL_NOTE,
    }


def _parse_cis_args(args: list[str]) -> tuple[str | None, dict[str, str | None], str | None]:
    """Parse --bigip-url, --bigip-ctlr-creds, and --bigip-partition from CIS controller args.

    Handles both forms for each flag:
        --bigip-url=https://10.0.0.1
        --bigip-url https://10.0.0.1
        --bigip-partition=Production
        --bigip-partition Production

    Returns:
        (bigip_url, {name: secret_name, namespace: secret_namespace}, bigip_partition)
    """
    bigip_url: str | None = None
    secret_name: str | None = None
    secret_namespace: str | None = None
    bigip_partition: str | None = None

    i = 0
    while i < len(args):
        arg = args[i]
        # --bigip-url=VALUE form
        if arg.startswith("--bigip-url="):
            bigip_url = arg.split("=", 1)[1].strip()
        # --bigip-url VALUE form
        elif arg == "--bigip-url" and i + 1 < len(args):
            bigip_url = args[i + 1].strip()
            i += 1
        # --bigip-ctlr-creds=namespace/name or --bigip-ctlr-creds=name
        elif arg.startswith("--bigip-ctlr-creds="):
            val = arg.split("=", 1)[1].strip()
            if "/" in val:
                secret_namespace, secret_name = val.split("/", 1)
            else:
                secret_name = val
        elif arg == "--bigip-ctlr-creds" and i + 1 < len(args):
            val = args[i + 1].strip()
            if "/" in val:
                secret_namespace, secret_name = val.split("/", 1)
            else:
                secret_name = val
            i += 1
        # --bigip-partition=VALUE form
        elif arg.startswith("--bigip-partition="):
            bigip_partition = arg.split("=", 1)[1].strip()
        # --bigip-partition VALUE form
        elif arg == "--bigip-partition" and i + 1 < len(args):
            bigip_partition = args[i + 1].strip()
            i += 1
        i += 1

    return bigip_url, {"name": secret_name, "namespace": secret_namespace}, bigip_partition


def _parse_bigip_url(bigip_url: str | None) -> tuple[str | None, int | None]:
    """Extract host and port from a BIG-IP management URL.

    Examples:
        https://10.0.0.1        → ("10.0.0.1", 443)
        https://10.0.0.1:8443   → ("10.0.0.1", 8443)
        10.0.0.1                → ("10.0.0.1", None)
    """
    if not bigip_url:
        return None, None
    url = bigip_url.strip()
    # Strip scheme
    if "://" in url:
        url = url.split("://", 1)[1]
    # Strip path
    url = url.split("/")[0]
    # Split host:port
    if ":" in url:
        host, port_str = url.rsplit(":", 1)
        try:
            port = int(port_str)
        except ValueError:
            port = None
        return host, port
    return url, None
