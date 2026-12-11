"""
DPF fetch — parallel K8s API data collection for DPF CRD resources.

This is the ONLY I/O module in the DPF service package.  All other modules
are pure functions that transform the dicts returned by ``fetch_all_dpf_data``.
"""

import logging
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any

from core.cache import cache
from services.dpf.constants import DPF_DETECT_TYPES, DPF_RESOURCE_TYPES
from services.kubernetes._resources import resolve_resource_type

logger = logging.getLogger(__name__)

_DPF_CACHE_TTL_SEC = 60
_DPF_FETCH_DEADLINE_SEC = 8.0
_dpf_executor: ThreadPoolExecutor | None = None


def _get_dpf_executor() -> ThreadPoolExecutor:
    global _dpf_executor
    if _dpf_executor is None:
        _dpf_executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="dpf-fetch-")
    return _dpf_executor


def _safe_fetch_resolved(k8s_service, api_client, rt) -> list[dict]:
    """Fetch pre-resolved CRD resources without touching SQLAlchemy across threads."""
    if rt is None:
        return []
    try:
        items = k8s_service._fetch_from_k8s(api_client, rt, None, None)
        return [i for i in items if isinstance(i, dict)]
    except Exception:
        return []


def _fetch_types_parallel(k8s_service, cluster_id: int, resource_types: tuple[str, ...] | list[str]) -> dict[str, list[dict]]:
    cluster = k8s_service.get_cluster(cluster_id)
    api_client = k8s_service.load_kubeconfig(cluster)
    resolved: dict[str, Any] = {}
    for rt_key in resource_types:
        try:
            resolved[rt_key] = resolve_resource_type(k8s_service.db, cluster_id, rt_key)
        except Exception:
            resolved[rt_key] = None

    executor = _get_dpf_executor()
    futures = {
        rt_key: executor.submit(_safe_fetch_resolved, k8s_service, api_client, rt_obj)
        for rt_key, rt_obj in resolved.items()
    }
    _, not_done = wait(futures.values(), timeout=_DPF_FETCH_DEADLINE_SEC)
    for fut in not_done:
        fut.cancel()

    resources: dict[str, list[dict]] = {}
    for rt_key, fut in futures.items():
        if fut in not_done:
            resources[rt_key] = []
            continue
        try:
            resources[rt_key] = fut.result()
        except Exception:
            resources[rt_key] = []
    return resources


def fetch_all_dpf_data(k8s_service, cluster_id: int, *, force: bool = False) -> dict[str, Any]:
    """
    Fetch all DPF CRD resources in one parallel burst.

    Returns a flat dict keyed by resource type (matching RESOURCE_REGISTRY keys).
    """
    cache_key = f"dpf:data:{cluster_id}"
    if not force:
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return cached

    resources = _fetch_types_parallel(k8s_service, cluster_id, DPF_RESOURCE_TYPES)
    result = {
        "resources": resources,
        "cluster_id": cluster_id,
    }
    cache.set(cache_key, result, ttl_seconds=_DPF_CACHE_TTL_SEC)
    return result


def detect_dpf(k8s_service, cluster_id: int, *, force: bool = False) -> dict[str, Any]:
    """
    Lightweight DPF detection — fetches only core CRDs to check presence.

    Much faster than fetch_all_dpf_data for the common case where DPF
    is not installed.
    """
    cache_key = f"dpf:detect:{cluster_id}"
    if not force:
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return cached

    resources = _fetch_types_parallel(k8s_service, cluster_id, DPF_DETECT_TYPES)

    has_operator = len(resources.get("dpfoperatorconfig", [])) > 0
    has_devices = len(resources.get("dpudevice", [])) > 0

    # Extract version from DPFOperatorConfig if present
    version = None
    for cfg in resources.get("dpfoperatorconfig", []):
        version = cfg.get("status", {}).get("version")
        if version:
            break

    # Check operator readiness
    operator_ready = False
    for cfg in resources.get("dpfoperatorconfig", []):
        conditions = cfg.get("status", {}).get("conditions") or []
        if any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions):
            operator_ready = True
            break

    result = {
        "detected": has_operator or has_devices,
        "version": version,
        "operator": {
            "configured": has_operator,
            "ready": operator_ready,
        },
        "devices": {
            "total": len(resources.get("dpudevice", [])),
        },
        "dpuclusters": len(resources.get("dpucluster", [])),
        "cluster_id": cluster_id,
    }
    cache.set(cache_key, result, ttl_seconds=_DPF_CACHE_TTL_SEC)
    return result
