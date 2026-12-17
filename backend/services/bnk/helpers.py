"""
Shared helpers for BNK data analysis.

Pure utility functions for traversing K8s resource dicts, checking
conditions, and computing severity rollups. Used across all BNK
analysis modules (health, topology, backends, policy associations).

Also used by ``runbook_service`` — these are the canonical versions
of ``has_condition`` / ``get_condition_message``.
"""

import re
from typing import Any

# ---------------------------------------------------------------------------
# Dict traversal
# ---------------------------------------------------------------------------


def safe_get(obj: Any, *keys: str, default: Any = None) -> Any:
    """Safely traverse nested dicts: ``safe_get(d, "a", "b") == d["a"]["b"]``."""
    for key in keys:
        if not isinstance(obj, dict):
            return default
        obj = obj.get(key)
        if obj is None:
            return default
    return obj


def resource_name(resource: dict) -> str:
    """Extract ``metadata.name`` from a K8s resource dict."""
    result: str = safe_get(resource, "metadata", "name", default="")
    return result


def resource_ns(resource: dict) -> str:
    """Extract ``metadata.namespace`` from a K8s resource dict."""
    result: str = safe_get(resource, "metadata", "namespace", default="")
    return result


def resource_key(resource: dict) -> str:
    """Return ``namespace/name`` key for a K8s resource dict."""
    return f"{resource_ns(resource)}/{resource_name(resource)}"


# ---------------------------------------------------------------------------
# K8s condition helpers
# ---------------------------------------------------------------------------


def has_condition(resource: dict, cond_type: str, expected: str | bool = "True") -> bool:
    """Check if a K8s resource (or status/conditions container) has a condition of given type with expected status."""
    if not isinstance(resource, dict):
        return False
    conditions = resource.get("conditions")
    if conditions is None:
        conditions = safe_get(resource, "status", "conditions", default=[])
    if not isinstance(conditions, list):
        return False
    exp_str = str(expected).lower()
    return any(
        isinstance(c, dict)
        and str(c.get("type", "")).lower() == cond_type.lower()
        and str(c.get("status", "")).lower() == exp_str
        for c in conditions
    )


def get_condition_message(resource: dict, cond_type: str) -> str:
    """Get the message string from a K8s resource condition."""
    if not isinstance(resource, dict):
        return ""
    conditions = resource.get("conditions")
    if conditions is None:
        conditions = safe_get(resource, "status", "conditions", default=[])
    if not isinstance(conditions, list):
        return ""
    type_lower = cond_type.lower()
    for c in conditions:
        if isinstance(c, dict) and str(c.get("type", "")).lower() == type_lower:
            msg: str = c.get("message", "") or c.get("reason", "")
            return msg
    return ""


def get_policy_operational_status(resource: dict) -> dict[str, Any]:
    """Derive resolved/programmed operational state from a BNK policy resource (BNKSecPolicy, BNKNetPolicy)."""
    if not isinstance(resource, dict):
        return {"resolved": False, "programmed": False, "messages": {"resolved": "", "programmed": ""}}

    status = resource.get("status", {}) or {}
    ancestors = status.get("ancestors")
    descendants = status.get("descendants")

    if (isinstance(ancestors, list) and len(ancestors) > 0) or (isinstance(descendants, list) and len(descendants) > 0):
        ancestors_list = ancestors if isinstance(ancestors, list) else []
        descendants_list = descendants if isinstance(descendants, list) else []

        ancestor_errors: list[str] = []
        descendant_errors: list[str] = []

        for a in ancestors_list:
            if not isinstance(a, dict):
                continue
            a_conds = a.get("conditions", [])
            is_ok = any(
                isinstance(c, dict) and str(c.get("status", "")).lower() == "true" and c.get("reason") != "RefNotFound"
                for c in a_conds
            )
            if not is_ok:
                for c in a_conds:
                    if isinstance(c, dict) and c.get("message"):
                        ancestor_errors.append(str(c.get("message")))
                        break

        for d in descendants_list:
            if not isinstance(d, dict):
                continue
            d_conds = d.get("conditions", [])
            is_ok = any(
                isinstance(c, dict) and str(c.get("status", "")).lower() == "true" and c.get("reason") != "RefNotFound"
                for c in d_conds
            )
            if not is_ok:
                for c in d_conds:
                    if isinstance(c, dict) and c.get("message"):
                        descendant_errors.append(str(c.get("message")))
                        break

        all_ok = len(ancestor_errors) == 0 and len(descendant_errors) == 0
        resolved_msg = "; ".join(ancestor_errors) if ancestor_errors else ""
        programmed_msg = "; ".join(descendant_errors) if descendant_errors else ""

        return {
            "resolved": all_ok or (len(ancestor_errors) == 0 and len(ancestors_list) > 0),
            "programmed": all_ok,
            "messages": {
                "resolved": resolved_msg,
                "programmed": programmed_msg,
            },
        }

    resolved = (
        has_condition(resource, "Resolved")
        or has_condition(resource, "ResolvedRefs")
        or has_condition(resource, "Accepted")
        or has_condition(resource, "Ready")
    )
    has_programmed_false = has_condition(resource, "Programmed", "False")
    programmed = (
        has_condition(resource, "Programmed")
        or (has_condition(resource, "Ready") and not has_programmed_false)
        or (resolved and not has_programmed_false and not get_condition_message(resource, "Programmed"))
    )
    return {
        "resolved": resolved,
        "programmed": programmed,
        "messages": {
            "resolved": get_condition_message(resource, "Resolved")
            or get_condition_message(resource, "ResolvedRefs")
            or get_condition_message(resource, "Accepted"),
            "programmed": get_condition_message(resource, "Programmed"),
        },
    }


# ---------------------------------------------------------------------------
# Severity helpers
# ---------------------------------------------------------------------------

from models.enums import HealthSeverity

# Legacy ordering — kept for backward compatibility with code that still
# uses the old "critical"/"warning" vocabulary.  New code should use
# HealthSeverity.ordering() directly.
_SEVERITY_ORDER = {"critical": 0, "unhealthy": 0, "warning": 1, "degraded": 1, "unknown": 2, "healthy": 3}

# Mapping from legacy BNK severity terms to canonical HealthSeverity.
# BNK health analysis historically used "critical" and "warning";
# the canonical model uses "unhealthy" and "degraded".
_LEGACY_TO_CANONICAL: dict[str, HealthSeverity] = {
    "critical": HealthSeverity.UNHEALTHY,
    "warning": HealthSeverity.DEGRADED,
    "healthy": HealthSeverity.HEALTHY,
    "unknown": HealthSeverity.UNKNOWN,
    # Canonical values map to themselves
    "unhealthy": HealthSeverity.UNHEALTHY,
    "degraded": HealthSeverity.DEGRADED,
}


def calc_severity(healthy_count: int, total_count: int) -> str:
    """Map healthy/total counts to a severity string.

    Returns legacy vocabulary ("critical"/"warning") for backward compatibility.
    Use ``HealthSeverity.from_counts()`` for canonical values in new code.
    """
    if total_count == 0:
        return "unknown"
    if healthy_count == total_count:
        return "healthy"
    if healthy_count == 0:
        return "critical"
    return "warning"


def rollup_severity(severities: list[str]) -> str:
    """Combine multiple severity values into a single worst-case severity.

    Accepts both legacy ("critical"/"warning") and canonical ("unhealthy"/"degraded")
    terms. Returns in the same vocabulary as the input (legacy by default).
    Use ``HealthSeverity.worst()`` for canonical values in new code.
    """
    if not severities:
        return "unknown"
    return min(severities, key=lambda s: _SEVERITY_ORDER.get(s, 2))


def to_canonical_severity(legacy: str) -> HealthSeverity:
    """Convert a legacy BNK severity string to canonical HealthSeverity."""
    return _LEGACY_TO_CANONICAL.get(legacy, HealthSeverity.UNKNOWN)


def make_resource_map(items: list[dict]) -> dict[str, dict]:
    """Create a ``namespace/name → resource`` lookup dict."""
    return {resource_key(r): r for r in items}


def resolve_list_refs(
    names: set[str] | list[str] | None,
    resource_map: dict[str, dict],
    namespace: str,
    spec_key: str,
) -> list[dict]:
    """Resolve address/port list references to their spec data."""
    if not names:
        return []
    resolved = []
    for name in names:
        res = resource_map.get(f"{namespace}/{name}") or {}
        spec = res.get("spec") or {}
        raw_items = spec.get(spec_key) or []
        if spec_key == "ports":
            items = [str(p) for p in raw_items if p is not None]
        else:
            items = list(raw_items)
        resolved.append(
            {
                "name": name,
                spec_key: items,
            }
        )
    return resolved


def resolve_egress_config(egress_gateway: dict, gs_map: dict[str, dict]) -> dict | None:
    """Return the GatewaySettings egressConfigs entry a BNK 2.4 EgressGateway selects.

    The EgressGateway names a GatewaySettings in its own namespace via
    spec.infrastructure.parametersRef, and the entry via sectionName. Returns
    None when the GatewaySettings or the entry is not found.
    """
    spec = egress_gateway.get("spec") or {}
    ref = (spec.get("infrastructure") or {}).get("parametersRef") or {}
    gs = gs_map.get(f"{resource_ns(egress_gateway)}/{ref.get('name', '')}")
    if not gs:
        return None
    configs = [c for c in (gs.get("spec") or {}).get("egressConfigs") or [] if isinstance(c, dict)]
    section = ref.get("sectionName")
    if section:
        return next((c for c in configs if c.get("name") == section), None)
    return configs[0] if len(configs) == 1 else None


# ---------------------------------------------------------------------------
# Topology traversal
# ---------------------------------------------------------------------------


def build_route_ref_map(topology: list[dict]) -> dict[tuple[str, str], list[dict]]:
    """
    Build a map of (namespace, name) → route references from the topology tree.

    Walks gateways → listeners → routes → backends to produce a lookup from
    backend service coordinates to the routes that reference them. Used by both
    ``backends`` (service cross-reference) and ``a2a_discovery`` (agent scanning).
    """
    ref_map: dict[tuple[str, str], list[dict]] = {}
    for gw in topology:
        for listener in gw.get("listeners", []):
            for route in listener.get("routes", []):
                for backend in route.get("backends", []):
                    backend_ns = backend.get("namespace") or route.get("namespace", "")
                    key = (backend_ns, backend.get("name", ""))
                    ref_map.setdefault(key, []).append(
                        {
                            "kind": route.get("kind", "HTTPRoute"),
                            "name": route.get("name", ""),
                            "namespace": route.get("namespace", ""),
                            "gatewayName": gw.get("name", ""),
                            "listenerName": listener.get("name", ""),
                            "port": backend.get("port"),
                            "weight": backend.get("weight"),
                        }
                    )
    return ref_map


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# CRD types fetched for all BNK insight views.
BNK_RESOURCE_TYPES: list[str] = [
    # Gateway API core + extensions
    "gatewayclass",
    "gateway",
    "httproute",
    "grpcroute",
    "tcproute",
    "udproute",
    "tlsroute",
    "backendtlspolicy",
    "l4route",
    "l4route_24",
    "referencegrant",
    # BNK 2.4+ Gateway & Tenant CRDs
    "gatewaysettings",
    "egressgateway",
    "infra",
    "f5bnkgateway",
    # Policies (2.4.1 + 2.4 + legacy)
    "apppolicy",
    "secpolicy",
    "netpolicy",
    "bnksecpolicy",
    "bnknetpolicy",
    # BNK 2.4.1+ LLM Gateway (inference.k8s.f5.com & k8s.f5.com)
    "aitenant",
    "aicredential",
    "aiprovider",
    "aimodel",
    "aigatewayprofile",
    "aigateway",
    # BNK 2.4.1+ Metrics (metrics.f5.com)
    "scrapetemplate",
    "scrapeclass",
    "scrape",
    # F5 CRDs & AI Gateway / GAIE
    "f5bigfwpolicy",
    "f5bigcneirule",
    "f5biganalyzer",
    "f5bigcneaddresslist",
    "f5bigcneportlist",
    "f5epp",
    "inferencepool",
    "inferencemodelrewrite",
    "inferenceobjective",
    "f5bigpersistenceprofile",
    "observer",
    # Zero-Trust Access / OAuth / JWT / SAML (curated top-level)
    "accesspolicymanagement",
    "f5bigaccessprofile",
    "f5bigaccessaccesspolicy",
    "f5bigaccessoauthserver",
    "f5bigaccessoauthprovider",
    "f5bigaccessjwtconfig",
    "f5bigaccesssamlserver",
    "f5bigoauthjwkconfig",
    # BGP / Routing & Overlay (curated top-level)
    "globalroutingconfig",
    "routingconfig",
    "routingtemplate",
    "vrf",
    "vxlan",
    # DNS & GSLB (k8s.f5net.com)
    "f5bigdnscache",
    "f5biggslbinstance",
    "f5biggslbzone",
    "f5biggslbpool",
    "f5biggslbwideip",
    # Data plane & Release BOM (legacy 2.3 + shared)
    "f5spkvlan",
    "cneinstance",
    "cnemanifest",
    "f5spkstaticroute",
    "f5spksnatpool",
    "f5spkegress",
    # Logging
    "f5bigloghslpub",
    "f5biglogprofile",
    # Core K8s
    "service",
]

BNK_RESOURCE_KEYS: list[str] = BNK_RESOURCE_TYPES

# Sidecars, debug containers, logging, and helpers that must NOT be mistaken for the primary BNK version
_NON_VERSION_CONTAINER_NAMES: frozenset[str] = frozenset(
    {
        "blobd",
        "debug",
        "f5-debug",
        "f5-debug-sidecar",
        "f5-fluentbit",
        "fluentbit",
        "observer",
        "f5-toda-observer",
        "pause",
        "crd-installer",
        "observer-crdinstaller",
    }
)

_FLO_PREFIX_TO_BNK: list[tuple[str, str]] = [
    ("2.30.0-0.11.8", "2.4.3"),
    ("2.30.0-0.11", "2.4.1"),
    ("2.30.1", "2.4.1"),
    ("2.30", "2.4"),
    ("2.21", "2.3"),
    ("2.20", "2.3"),
    ("2.9", "2.2"),
    ("1.198", "2.1"),
    ("1.197", "2.0"),
]


def _resolve_flo_version_to_bnk(tag: str) -> str | None:
    """Resolve a FLO chart version / image tag to a human BNK release version string."""
    if not tag:
        return None
    cleaned = tag.lstrip("v").strip()
    if not cleaned:
        return None

    # 1. DB ReleaseRegistryService if database is reachable
    try:
        from database import SessionLocal
        from services.release_registry_service import ReleaseRegistryService

        with SessionLocal() as db:
            info = ReleaseRegistryService(db).resolve_ga(flo_version=cleaned)
            if info and info.label:
                m = re.search(r"(\d+\.\d+(?:\.\d+)?)", info.label)
                if m:
                    return m.group(1)
    except Exception:
        pass

    # 2. Match known FLO chart release prefixes (e.g. 2.30.0-0.11.8 -> 2.4.3, 2.9 -> 2.2)
    for prefix, bnk_ver in _FLO_PREFIX_TO_BNK:
        if cleaned.startswith(prefix):
            return bnk_ver

    # 3. In-memory bnk_upgrade_service version ranges (only for known FLO chart prefixes)
    if cleaned.startswith("1.19") or cleaned.startswith("2.9.") or cleaned.startswith("2.2") or cleaned.startswith("2.30."):
        try:
            from services.bnk_upgrade_service import get_known_version_info

            info = get_known_version_info(cleaned)
            if info and info.get("label"):
                m = re.search(r"(\d+\.\d+(?:\.\d+)?)", info["label"])
                if m:
                    return m.group(1)
        except Exception:
            pass

    # 4. Direct semver if tag is already a BNK version (e.g. 2.4.1, 2.5.0)
    # Exclude internal TMOS kernel versions (10.x.x+) and ingress controller versions (14.x.x+)
    m = re.match(r"^(\d+\.\d+(?:\.\d+)?)", cleaned)
    if m:
        major = int(m.group(1).split(".")[0])
        if major < 10:
            return m.group(1)

    return None


def extract_bnk_version(data: dict[str, Any] | None) -> str | None:
    """
    Extract BNK version from FLO, controller, or TMM container images.

    Accepts either a full cluster BNK data dict or a classified_pods mapping directly.
    Prioritizes FLO operator (f5-lifecycle-operator), which is the authoritative source
    of the BNK platform release line. Filters out internal sidecars (blobd, debug,
    fluentbit, observer) and internal TMOS kernel versions.
    """
    if not data or not isinstance(data, dict):
        return None
    classified = data.get("classified_pods", data)
    if not isinstance(classified, dict):
        return None

    # 1. FLO role is primary source of truth for BNK platform version
    flo_pods = classified.get("flo", [])
    if isinstance(flo_pods, list):
        for pod in flo_pods:
            if not isinstance(pod, dict):
                continue
            for container in pod.get("containers", []):
                if not isinstance(container, dict):
                    continue
                cname = container.get("name", "").lower()
                if cname in _NON_VERSION_CONTAINER_NAMES:
                    continue
                image = container.get("image", "")
                if ":" in image:
                    tag = image.rsplit(":", 1)[-1].split("@")[0].strip()
                    ver = _resolve_flo_version_to_bnk(tag)
                    if ver:
                        return ver

    # 2. Fallback to controller and tmm roles
    for role in ("controller", "tmm"):
        pods = classified.get(role, [])
        if not isinstance(pods, list):
            continue
        for pod in pods:
            if not isinstance(pod, dict):
                continue
            for container in pod.get("containers", []):
                if not isinstance(container, dict):
                    continue
                cname = container.get("name", "").lower()
                if cname in _NON_VERSION_CONTAINER_NAMES:
                    continue
                image = container.get("image", "")
                m = re.search(r":v?(\d+\.\d+(?:\.\d+)?)", image)
                if m:
                    ver_str = m.group(1)
                    major = int(ver_str.split(".")[0])
                    # Skip internal TMOS (10.x.x+), ingress controller (14.x.x+)
                    if major >= 10:
                        continue
                    resolved = _resolve_flo_version_to_bnk(ver_str)
                    return resolved or ver_str

    return None
