"""
BNK data fetch — parallel retrieval of all F5 BNK CRD types + pods.

This is the only BNK module with I/O (K8s API calls). All analysis
modules (health, topology, etc.) consume the dict returned by
``fetch_all_bnk_data`` and are pure data transformations.
"""

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any

from kubernetes import client as k8s_client

logger = logging.getLogger(__name__)

from kubernetes.client.rest import ApiException

from core.cache import cache
from core.errors import NotFoundError
from services.bnk.helpers import BNK_RESOURCE_TYPES
from services.bnk_pod_discovery import (
    classify_f5_pods,
    discover_f5_pods,
)
from services.kubernetes._metrics import parse_cpu_to_millicores, parse_memory_to_bytes
from services.kubernetes._resources import resolve_resource_type
from services.kubernetes_service import KubernetesService
from services.scanner.nodes import parse_node

# Short-term cache for BNK data fetch. The dashboard polls /f5bnk/data and
# /f5bnk/gateway-topology, and fleet BNK consumption aggregates the same data
# across clusters. A 60-second TTL prevents redundant expensive K8s API bursts
# when the user navigates/polls, while keeping staleness acceptable for views.
_BNK_DATA_CACHE_TTL = 60
_BNK_PARTIAL_CACHE_TTL = 15
_BNK_LAST_GOOD_TTL = 300
_BNK_POD_DISCOVERY_CACHE_TTL = 60
# Overall budget for one fetch burst (queue time on the shared pool included).
_BNK_FETCH_DEADLINE_SECONDS = 12

# Shared executor for BNK CRD/pod fetches. A per-request executor with
# max_workers=20 explodes the process thread count when multiple BNK pages
# are open (100+ threads observed on a laptop). Because this pool is shared
# across all requests, it can hold more workers without that thread explosion;
# the limit is network/batch parallelism to the K8s API.
_BNK_FETCH_WORKERS = 64
_bnk_fetch_executor: ThreadPoolExecutor | None = None


def _get_bnk_fetch_executor() -> ThreadPoolExecutor:
    global _bnk_fetch_executor
    if _bnk_fetch_executor is None:
        _bnk_fetch_executor = ThreadPoolExecutor(
            max_workers=_BNK_FETCH_WORKERS,
            thread_name_prefix="bnk-fetch-",
        )
    return _bnk_fetch_executor


_CRD_INSTALLER_NAMESPACE = "f5-utils"
_CRD_INSTALLER_LABEL = "app=crd-installer"


def _node_enrichment(node) -> dict[str, Any] | None:
    """Extract placement-relevant fields from a V1Node.

    Reuses ``services.scanner.nodes.parse_node`` so the label fallback logic
    for zone and instance-type stays in one place. Also includes allocatable
    and capacity CPU/memory so fleet BNK resources can fall back to node
    capacity when cluster metrics-server is not installed.
    """
    meta = getattr(node, "metadata", None)
    if not meta or not getattr(meta, "name", None):
        return None
    parsed = parse_node(node)
    allocatable = parsed.get("allocatable", {})
    capacity = parsed.get("capacity", {})
    return {
        "name": parsed["name"],
        "zone": parsed.get("zone"),
        "instance_type": parsed.get("instance_type"),
        "labels": parsed.get("labels", {}),
        "allocatable_cpu": parse_cpu_to_millicores(allocatable.get("cpu")),
        "allocatable_memory": parse_memory_to_bytes(allocatable.get("memory")),
        "capacity_cpu": parse_cpu_to_millicores(capacity.get("cpu")),
        "capacity_memory": parse_memory_to_bytes(capacity.get("memory")),
    }


def _fetch_nodes(api_client) -> tuple[dict[str, dict[str, Any]], bool]:
    """Fetch cluster nodes and return a name-indexed enrichment map and success flag."""
    try:
        v1 = k8s_client.CoreV1Api(api_client)
        nodes = v1.list_node(_request_timeout=(3, 8)).items or []
        result: dict[str, dict[str, Any]] = {}
        for node in nodes:
            enriched = _node_enrichment(node)
            if enriched:
                result[enriched["name"]] = enriched
        return result, False
    except Exception as e:
        logger.warning("Failed to fetch nodes: %s", e)
        return {}, True


def _bnk_data_cache_key(cluster_id: int, namespace: str | None, include_nodes: bool) -> str:
    return f"bnk:data:{cluster_id}:{namespace or 'all'}:{include_nodes}"


def _bnk_last_good_key(cluster_id: int, namespace: str | None, include_nodes: bool) -> str:
    return f"bnk_data:last_good:{cluster_id}:{namespace or 'all'}:{include_nodes}"


_BNK_LAST_GOOD_MEM: dict[str, tuple[float, dict[str, Any]]] = {}
_BNK_LAST_GOOD_LOCK = threading.Lock()


def _save_last_good(key: str, data: dict[str, Any]) -> None:
    if hasattr(cache, "_mock_name"):
        return
    now = time.monotonic()
    with _BNK_LAST_GOOD_LOCK:
        stale = [k for k, (ts, _) in _BNK_LAST_GOOD_MEM.items() if (now - ts) >= _BNK_LAST_GOOD_TTL]
        for k in stale:
            _BNK_LAST_GOOD_MEM.pop(k, None)
        _BNK_LAST_GOOD_MEM[key] = (now, data)
    r = getattr(cache, "redis", None)
    if r is not None and not hasattr(r, "_mock_name"):
        try:
            r.setex(key, _BNK_LAST_GOOD_TTL, json.dumps(data, default=str))
        except Exception:
            pass


def _load_last_good(key: str) -> dict[str, Any] | None:
    cached = cache.get(key)
    if isinstance(cached, dict):
        return cached
    if hasattr(cache, "_mock_name"):
        return None
    now = time.monotonic()
    with _BNK_LAST_GOOD_LOCK:
        entry = _BNK_LAST_GOOD_MEM.get(key)
        if entry is not None and (now - entry[0]) < _BNK_LAST_GOOD_TTL:
            return entry[1]
    return None


def _cached_discover_f5_pods(
    cluster_id: int,
    api_client,
    extra_namespaces: list[str],
    force: bool = False,
) -> tuple[list[dict], list[dict]]:
    """Discover F5 pods with a short-lived per-cluster cache.

    Pod discovery is I/O-heavy (parallel namespace queries + optional cluster-
    wide sweep). Caching the result for a few seconds removes the duplicate work
    when the BNK page loads multiple insight endpoints in quick succession.
    """
    from core.cache import cache

    ns_suffix = f":{','.join(sorted(extra_namespaces))}" if extra_namespaces else ""
    cache_key = f"bnk:pods:{cluster_id}{ns_suffix}"
    if not force:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    # Without persisted namespaces (never scanned) the sweep is the only way to
    # find BNK installed outside the standard namespaces.
    result = discover_f5_pods(api_client, include_sweep=not extra_namespaces, extra_namespaces=extra_namespaces)
    cache.set(cache_key, result, ttl_seconds=_BNK_POD_DISCOVERY_CACHE_TTL)
    return result


def fetch_all_bnk_data(
    k8s_service: KubernetesService,
    cluster_id: int,
    namespace: str | None = None,
    *,
    include_nodes: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """
    Fetch all BNK CRD resources + pods in one parallel burst.

    Results are cached for 60 seconds by (cluster_id, namespace, include_nodes).
    Pass ``force=True`` to bypass the cache (used by explicit "Rescan"/refresh
    actions and by operations that need the freshest state).

    Returns a dict with:
      - resources: {resource_type_key: [items...]} for all CRD types
      - pods: {tenant: [...], utils: [...]}
      - classified_pods: {tmm: [...], flo: [...], controller: [...], ...}
      - nodes: {nodeName: {zone, instance_type, labels}} (only if include_nodes=True)
      - cluster_id, namespace
    """
    cache_key = _bnk_data_cache_key(cluster_id, namespace, include_nodes)
    last_good_key = _bnk_last_good_key(cluster_id, namespace, include_nodes)
    if not force:
        reach_snap = cache.get(f"reachability:state:cluster:{cluster_id}")
        if isinstance(reach_snap, str):
            try:
                reach_snap = json.loads(reach_snap)
            except Exception:
                reach_snap = None
        if isinstance(reach_snap, dict) and reach_snap.get("state") == "unreachable":
            last_good = _load_last_good(last_good_key)
            if isinstance(last_good, dict):
                return {**last_good, "partial": True, "stale": True}
            return {
                "resources": {rt: [] for rt in BNK_RESOURCE_TYPES},
                "absent_types": [],
                "pods": {"tenant": [], "utils": []},
                "classified_pods": classify_f5_pods([], []),
                "crd_installer_job": None,
                "nodes": {},
                "cluster_id": cluster_id,
                "namespace": namespace,
                "partial": True,
            }
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    try:
        cluster = k8s_service.get_cluster(cluster_id)
        api_client = k8s_service.load_kubeconfig(cluster)
    except Exception:
        if not force:
            last_good = _load_last_good(last_good_key)
            if isinstance(last_good, dict):
                stale_res = {**last_good, "partial": True, "stale": True}
                cache.set(cache_key, stale_res, ttl_seconds=_BNK_PARTIAL_CACHE_TTL)
                return stale_res
        raise

    # Seed BNK pod discovery with namespaces the scanner has previously
    # observed F5 components in. This lets the fast-path phase find pods
    # in non-standard namespaces without relying on the expensive cluster-
    # wide sweep on every BNK page load.
    persisted_namespaces: list[str] = list(getattr(cluster, "discovered_namespaces", None) or [])

    had_error = False
    absent_types: set[str] = set()

    # Pre-resolve resource types on the calling thread to prevent concurrent
    # multi-threaded access to k8s_service.db (SQLAlchemy Session is not thread-safe).
    resolved_types: dict[str, Any] = {}
    for rt_key in BNK_RESOURCE_TYPES:
        try:
            resolved_types[rt_key] = resolve_resource_type(k8s_service.db, cluster_id, rt_key)
        except NotFoundError:
            logger.debug("Optional CRD %s not registered/installed on cluster %s", rt_key, cluster_id)
            absent_types.add(rt_key)
            resolved_types[rt_key] = None
        except Exception as e:
            logger.warning("Failed to resolve resource type %s for cluster %s: %s", rt_key, cluster_id, e)
            resolved_types[rt_key] = None
            had_error = True

    def safe_fetch(resource_type_key: str) -> tuple[list[dict], bool]:
        if resource_type_key in absent_types:
            return [], False
        rt = resolved_types.get(resource_type_key)
        if rt is None:
            return [], True
        try:
            items = k8s_service._fetch_from_k8s(api_client, rt, namespace, None)
            return [i for i in items if isinstance(i, dict)], False
        except Exception as e:
            if isinstance(e, NotFoundError) or (isinstance(e, ApiException) and getattr(e, "status", None) == 404):
                logger.debug("Optional CRD %s not installed on cluster %s (404)", resource_type_key, cluster_id)
                absent_types.add(resource_type_key)
                return [], False
            logger.warning("Failed to fetch %s for cluster %s: %s", resource_type_key, cluster_id, e)
            return [], True

    def fetch_crd_installer_job() -> tuple[dict | None, bool]:
        """
        Fetch the crd-installer batch/v1 Job status.

        Returns a minimal dict with succeeded/failed/active counts, or None
        if the Job doesn't exist (never-installed). Tries f5-utils first
        (the standard FLO install namespace), then falls back to the
        tenant namespace passed to this fetch — direct-helm installs may
        run crd-installer in the app namespace instead.
        """
        try:
            batch_api = k8s_client.BatchV1Api(api_client)
            candidate_namespaces = [_CRD_INSTALLER_NAMESPACE]
            if namespace and namespace != _CRD_INSTALLER_NAMESPACE:
                candidate_namespaces.append(namespace)

            for ns in candidate_namespaces:
                jobs = batch_api.list_namespaced_job(
                    namespace=ns,
                    label_selector=_CRD_INSTALLER_LABEL,
                    _request_timeout=(3, 8),
                ).items
                if jobs:
                    job = jobs[0]
                    status = job.status or type("_", (), {"succeeded": None, "failed": None, "active": None})()
                    return {
                        "succeeded": status.succeeded or 0,
                        "failed": status.failed or 0,
                        "active": status.active or 0,
                    }, False
            return None, False
        except Exception as e:
            logger.warning("Failed to fetch crd-installer job for cluster %s: %s", cluster_id, e)
            return None, True

    # Fire all CRD fetches + pod discovery + job status + nodes in parallel.
    # Use the module-level shared executor so concurrent BNK page loads do not
    # each spawn 20 threads and overwhelm the backend process.
    executor = _get_bnk_fetch_executor()
    crd_futures = {rt: executor.submit(safe_fetch, rt) for rt in BNK_RESOURCE_TYPES}
    pods_future = executor.submit(_cached_discover_f5_pods, cluster_id, api_client, persisted_namespaces, force)
    job_future = executor.submit(fetch_crd_installer_job)
    nodes_future = executor.submit(_fetch_nodes, api_client) if include_nodes else None

    all_futures = [*crd_futures.values(), pods_future, job_future]
    if nodes_future is not None:
        all_futures.append(nodes_future)
    _, not_done = wait(all_futures, timeout=_BNK_FETCH_DEADLINE_SECONDS)
    for fut in not_done:
        fut.cancel()

    if not_done:
        had_error = True

    failed_rts: set[str] = set()
    succeeded_rts = 0
    resources = {}
    for rt, fut in crd_futures.items():
        if fut in not_done:
            resources[rt] = []
            failed_rts.add(rt)
            had_error = True
            continue
        try:
            items, failed = fut.result()
            resources[rt] = items
            if failed:
                failed_rts.add(rt)
                had_error = True
            else:
                succeeded_rts += 1
        except Exception as e:
            logger.warning("Unexpected exception fetching %s: %s", rt, e)
            resources[rt] = []
            failed_rts.add(rt)
            had_error = True

    tenant_pods, utils_pods = [], []
    pods_ok = False
    if pods_future not in not_done:
        try:
            tenant_pods, utils_pods = pods_future.result()
            pods_ok = True
        except Exception as e:
            logger.warning("Unexpected exception during pod discovery: %s", e)
            had_error = True
    else:
        had_error = True

    crd_installer_job = None
    job_failed = False
    if job_future not in not_done:
        try:
            crd_installer_job, job_failed = job_future.result()
            if job_failed:
                had_error = True
        except Exception as e:
            logger.warning("Unexpected exception fetching crd installer job: %s", e)
            job_failed = True
            had_error = True
    else:
        job_failed = True
        had_error = True

    nodes: dict[str, dict[str, Any]] = {}
    nodes_failed = False
    if nodes_future is not None:
        if nodes_future not in not_done:
            try:
                nodes, nodes_failed = nodes_future.result()
                if nodes_failed:
                    had_error = True
            except Exception as e:
                logger.warning("Unexpected exception fetching nodes: %s", e)
                nodes_failed = True
                had_error = True
        else:
            nodes_failed = True
            had_error = True

    last_good = _load_last_good(last_good_key) if had_error else None
    if isinstance(last_good, dict):
        prev_res = last_good.get("resources")
        if isinstance(prev_res, dict):
            for rt in failed_rts:
                if rt in prev_res:
                    resources[rt] = prev_res[rt]
        if not pods_ok and isinstance(last_good.get("pods"), dict):
            tenant_pods = last_good["pods"].get("tenant", [])
            utils_pods = last_good["pods"].get("utils", [])
        if job_failed and last_good.get("crd_installer_job") is not None:
            crd_installer_job = last_good["crd_installer_job"]
        if nodes_failed and isinstance(last_good.get("nodes"), dict):
            nodes = last_good["nodes"]

    classified = classify_f5_pods(tenant_pods, utils_pods)

    result = {
        "resources": resources,
        "absent_types": sorted(absent_types),
        "pods": {"tenant": tenant_pods, "utils": utils_pods},
        "classified_pods": classified,
        "crd_installer_job": crd_installer_job,
        "nodes": nodes,
        "cluster_id": cluster_id,
        "namespace": namespace,
    }
    if had_error:
        result["partial"] = True
        if isinstance(last_good, dict):
            result["stale"] = True
        if (pods_ok and succeeded_rts > 0) or isinstance(last_good, dict):
            cache.set(cache_key, result, ttl_seconds=_BNK_PARTIAL_CACHE_TTL)
        else:
            logger.warning("Skipped caching BNK data for cluster %s due to partial fetch failures", cluster_id)
    else:
        _save_last_good(last_good_key, result)
        cache.set(cache_key, result, ttl_seconds=_BNK_DATA_CACHE_TTL)
    return result
