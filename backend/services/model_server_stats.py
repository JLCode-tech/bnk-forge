"""What the router did during a benchmark run, read from the model-server pods.

vLLM and the llm-d inference simulator both expose per-pod Prometheus counters for
finished requests and prefix-cache lookups. Forge reads them from every pod behind the
target Service (through the API server's pod proxy) when a run starts and when it
completes; the difference shows how the proxy spread requests over the pods and how
much of each prompt came from the KV cache. Works the same for a simulator and for
real GPUs. Best effort: a scrape failure never fails a run.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from kubernetes import client as k8s_client

logger = logging.getLogger(__name__)

# Counter → field name. Supports vLLM v0 (vllm:prefix_cache_*), vLLM v1 / llm-d-sim v1.1+
# (vllm:gpu_prefix_cache_* and bare gpu_prefix_cache_*), and Dynamo mocker metrics.
COUNTERS = {
    "vllm:request_success_total": "requests",
    "vllm:prefix_cache_queries_total": "prefix_queries",
    "vllm:prefix_cache_hits_total": "prefix_hits",
    "vllm:gpu_prefix_cache_queries_total": "gpu_prefix_queries",
    "vllm:gpu_prefix_cache_hits_total": "gpu_prefix_hits",
    "gpu_prefix_cache_queries_total": "bare_gpu_prefix_queries",
    "gpu_prefix_cache_hits_total": "bare_gpu_prefix_hits",
    "vllm:num_preemptions_total": "preemptions",
    "vllm:prompt_tokens_total": "prompt_tokens",
    "vllm:generation_tokens_total": "generation_tokens",
}
_CANONICAL_FIELDS = ("requests", "prefix_queries", "prefix_hits", "preemptions", "prompt_tokens", "generation_tokens")
_TIMEOUT = 5


def parse_counters(text: str) -> dict[str, float]:
    """Sum the COUNTERS series in a Prometheus text exposition without double-counting v0/v1 aliases."""
    raw: dict[str, float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        name = line.split("{", 1)[0].split(" ", 1)[0]
        field = COUNTERS.get(name)
        if field is None:
            continue
        try:
            raw[field] = raw.get(field, 0.0) + float(line.rsplit(" ", 1)[-1])
        except ValueError:
            continue

    out: dict[str, float] = {}
    for key in ("requests", "preemptions", "prompt_tokens", "generation_tokens"):
        if key in raw:
            out[key] = raw[key]

    # Prefer vLLM v1 gpu_prefix_cache_* over bare gpu_prefix_cache_* over v0 vllm:prefix_cache_*
    for q_key, h_key in (
        ("gpu_prefix_queries", "gpu_prefix_hits"),
        ("bare_gpu_prefix_queries", "bare_gpu_prefix_hits"),
        ("prefix_queries", "prefix_hits"),
    ):
        if q_key in raw or h_key in raw:
            if q_key in raw:
                out["prefix_queries"] = raw[q_key]
            if h_key in raw:
                out["prefix_hits"] = raw[h_key]
            break
    return out


def _pod_port(svc: Any, svc_port: int, pods: list) -> int | None:
    """The pod port behind ``svc_port`` (named targetPorts resolved from the pods)."""
    for port in svc.spec.ports or []:
        if port.port != svc_port and len(svc.spec.ports) > 1:
            continue
        target = port.target_port if port.target_port is not None else port.port
        if isinstance(target, int) or str(target).isdigit():
            return int(target)
        for pod in pods:
            for container in pod.spec.containers or []:
                for cport in container.ports or []:
                    if cport.name == target:
                        return cport.container_port
    return None


def snapshot(db: Any, target: Any) -> dict | None:
    """Counters of every Running pod behind the target Service, or None."""
    from models import KubernetesCluster
    from services.kubernetes_service import KubernetesService
    from services.proxy_deploy_service import _svc_name, _svc_port

    try:
        cluster = db.get(KubernetesCluster, target.cluster_id) if target.cluster_id else None
        if cluster is None or not target.llm_base_url:
            return None
        namespace = target.llm_namespace or "default"
        svc_name = _svc_name(target.llm_base_url)
        svc_port = _svc_port(target.llm_base_url)

        # Outbound Agent (bnk-operator) path when cluster has no direct kubeconfig
        has_kubeconfig = bool(getattr(cluster, "kubeconfig_encrypted", None) or getattr(cluster, "kubeconfig_path", None))
        conn_mode = (getattr(cluster, "connection_mode", None) or "").lower()
        if conn_mode == "outbound_agent" or not has_kubeconfig:
            from services.execution.operator_engine import OperatorEngine
            from services.operator_registry import get_operator_for_cluster

            op = get_operator_for_cluster(db, cluster.id, connected_only=True)
            if op:
                engine = OperatorEngine(op.operator_id, connectivity_mode=op.connectivity_mode or "direct_ws")
                res = engine._send_command(
                    action="get_resources",
                    payload={"kind": "pods/metrics", "namespace": namespace, "service_name": svc_name, "port": svc_port},
                    timeout=15,
                )
                op_pods = res.get("pods") if isinstance(res, dict) else None
                if isinstance(op_pods, dict) and op_pods:
                    counters = {
                        pname: {**parse_counters(str(pdata.get("metrics", ""))), "node": pdata.get("node")}
                        for pname, pdata in op_pods.items()
                        if isinstance(pdata, dict)
                    }
                    if counters:
                        return {"at": datetime.now(UTC).isoformat(), "pods": counters}
            if not has_kubeconfig:
                return None

        core = k8s_client.CoreV1Api(KubernetesService(db).load_kubeconfig(cluster))
        svc = core.read_namespaced_service(svc_name, namespace, _request_timeout=_TIMEOUT)
        selector = ",".join(f"{k}={v}" for k, v in (svc.spec.selector or {}).items())
        if not selector:
            return None
        pods = [
            p
            for p in core.list_namespaced_pod(namespace, label_selector=selector, _request_timeout=_TIMEOUT).items
            if p.status and p.status.phase == "Running"
        ]
        port = _pod_port(svc, svc_port, pods)
        if not pods or not port:
            return None
        counters: dict[str, dict] = {}
        for pod in pods:
            name = pod.metadata.name
            try:
                text = core.connect_get_namespaced_pod_proxy_with_path(
                    f"{name}:{port}",
                    namespace,
                    "metrics",
                    _request_timeout=_TIMEOUT,
                )
            except Exception as exc:  # one pod down must not hide the others
                logger.warning("metrics scrape of %s/%s failed: %s", namespace, name, exc)
                continue
            # A fresh pod lists no counter series until its first request: it starts from zero.
            counters[name] = {
                **parse_counters(text if isinstance(text, str) else str(text)),
                "node": pod.spec.node_name,
            }
    except Exception as exc:
        logger.warning("model server snapshot for target %s failed: %s", getattr(target, "id", "?"), exc)
        return None
    if not counters:
        logger.warning("model server snapshot for target %s: no pod answered /metrics", getattr(target, "id", "?"))
        return None
    return {"at": datetime.now(UTC).isoformat(), "pods": counters}


def delta(before: dict | None, after: dict | None) -> dict | None:
    """Per-pod counter differences between two snapshots, with totals.

    A pod whose counters went down restarted during the run; it counts from zero.
    """
    if not after:
        return None
    after_pods = after.get("pods")
    if not isinstance(after_pods, dict):
        return None
    if not any(isinstance(p, dict) and any(f in p for f in _CANONICAL_FIELDS) for p in after_pods.values()):
        return None  # no vLLM-style counters: not a vLLM / llm-d model server
    start_pods = (before or {}).get("pods")
    start = start_pods if isinstance(start_pods, dict) else {}
    pods = []
    for name, now in sorted(after_pods.items()):
        if not isinstance(now, dict):
            continue
        was = start.get(name) if isinstance(start, dict) else None
        if not isinstance(was, dict):
            was = None
        restarted = bool(was) and any(now.get(k, 0) < was.get(k, 0) for k in _CANONICAL_FIELDS)
        base = {} if (was is None or restarted) else was
        row = {"pod": name, "node": now.get("node")}
        for field in _CANONICAL_FIELDS:
            if field in now:
                row[field] = round(now[field] - base.get(field, 0.0))
        if row.get("prefix_queries"):
            row["hit_pct"] = round(100 * row.get("prefix_hits", 0) / row["prefix_queries"], 1)
        if was is None or restarted:
            row["counted_from"] = "pod start"
        pods.append(row)
    requests = [p.get("requests", 0) for p in pods]
    queries = sum(p.get("prefix_queries", 0) for p in pods)
    hits = sum(p.get("prefix_hits", 0) for p in pods)
    total = sum(requests)
    totals: dict[str, Any] = {"pods": len(pods), "requests": total}
    if queries:
        totals["hit_pct"] = round(100 * hits / queries, 1)
    busy = [r for r in requests if r > 0]
    if total and busy:
        totals["load_spread"] = round(max(requests) / min(busy), 2) if len(busy) == len(requests) else None
        totals["max_share_pct"] = round(100 * max(requests) / total, 1)
    if any("preemptions" in p for p in pods):
        totals["preemptions"] = sum(p.get("preemptions", 0) for p in pods)
    if any("prompt_tokens" in p for p in pods):
        totals["prompt_tokens"] = sum(p.get("prompt_tokens", 0) for p in pods)
    if any("generation_tokens" in p for p in pods):
        totals["generation_tokens"] = sum(p.get("generation_tokens", 0) for p in pods)
    for p in pods:
        if total:
            p["share_pct"] = round(100 * p.get("requests", 0) / total, 1)
    return {
        "source": "model-server /metrics",
        "from": (before or {}).get("at"),
        "to": after.get("at"),
        "pods": pods,
        "totals": totals,
    }
