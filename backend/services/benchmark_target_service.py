"""
Benchmark Target Service — DB and business logic for benchmark targets
and proxy deployments.

Phase 4b: Manages K8s cluster + LLM endpoint targets and the proxy
deployments (envoy, nginx, haproxy, f5-bnk) that route traffic to them.

⚠️  Proxy Helm deployment/uninstall is deferred to Phase 4c.
    This service handles CRUD and status tracking only.
"""

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import desc
from sqlalchemy.orm import joinedload

from core.errors import BadRequestError, ConflictError, NotFoundError
from models.benchmark import BenchmarkTarget, ProxyDeployment
from models.enums import BenchmarkTargetStatus, ProxyDeploymentStatus
from services.base_service import BaseService
from services.proxy_deploy_service import _safe_release_name

logger = logging.getLogger(__name__)

# Valid proxy types (backward-compatible for historical DB rows & read-only customer proxy discovery)
VALID_PROXY_TYPES = frozenset(
    {
        "f5-bnk",
        "f5-bnk-epp",
        "f5-aigateway",
        "direct",
        "external",
        "nodeport",
        "envoy",
        "nginx",
        "haproxy",
        "envoy-ai-gateway",
        "llm-d-router",
    }
)
DEPLOYABLE_PROXY_TYPES = frozenset(
    {"f5-bnk", "f5-bnk-epp", "f5-aigateway", "direct", "external"}
)

DEFAULT_HELM_CHARTS: dict[str, dict[str, str]] = {
    "f5-bnk": {"chart": "", "version": ""},
    "f5-bnk-epp": {"chart": "", "version": ""},
    "f5-aigateway": {"chart": "", "version": ""},
    "direct": {"chart": "", "version": ""},
    "external": {"chart": "", "version": ""},
    "nodeport": {"chart": "", "version": ""},
}


def is_cluster_private_or_internal_url(url: str | None, cluster_id: int | None = None) -> bool:
    """Return True if ``url`` targets cluster-internal DNS (.svc.cluster.local / svc.ns) or a private cluster VIP."""
    import ipaddress
    from urllib.parse import urlparse

    if not url:
        return False
    parsed = urlparse(url if "://" in url else f"http://{url}")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1"):
        return False
    if host.endswith(".svc.cluster.local") or host.endswith(".svc") or ".svc." in host:
        return True
    try:
        ip_obj = ipaddress.ip_address(host)
        return bool(cluster_id is not None and ip_obj.is_private)
    except ValueError:
        pass
    # Single-label or 2-label K8s service DNS name (e.g. `vllm` or `vllm.default`) on a K8s cluster
    labels = host.split(".")
    if cluster_id is not None and len(labels) <= 2:
        # Exclude public TLDs only if 2 labels look like external domain; K8s namespaces rarely match common TLDs,
        # and cluster_id targets without public FQDN live inside the K8s cluster DNS.
        return True
    return False


def _sanitize_and_encrypt_tags(tags: dict | None) -> dict | None:
    if not isinstance(tags, dict):
        return tags
    from core.encryption import encrypt_value

    cleaned = dict(tags)
    raw_vk = str(cleaned.pop("virtual_key", "") or "").strip()
    raw_auth = str(cleaned.pop("auth_header", "") or "").strip()
    if raw_vk and not raw_auth:
        raw_auth = raw_vk if raw_vk.lower().startswith("bearer ") else f"Bearer {raw_vk}"
    if raw_auth:
        cleaned["auth_header_encrypted"] = encrypt_value(raw_auth)
        cleaned["has_auth_header"] = True
    return cleaned


class BenchmarkTargetService(BaseService):
    """Service layer for benchmark targets and proxy deployments."""

    # ================================================================
    # Target CRUD
    # ================================================================

    def list_targets(
        self,
        status: str | None = None,
        cluster_id: int | None = None,
        project_id: int | None = None,
        name: str | None = None,
    ) -> tuple[list[BenchmarkTarget], int]:
        """List all benchmark targets with optional filters."""
        query = self.db.query(BenchmarkTarget).options(
            joinedload(BenchmarkTarget.cluster),
            joinedload(BenchmarkTarget.proxy_deployments),
        )
        if status:
            query = query.filter(BenchmarkTarget.status == status)
        if cluster_id:
            query = query.filter(BenchmarkTarget.cluster_id == cluster_id)
        if project_id is not None:
            from models.kubernetes import KubernetesCluster

            query = query.join(KubernetesCluster, BenchmarkTarget.cluster_id == KubernetesCluster.id).filter(
                KubernetesCluster.project_id == project_id
            )
        if name:
            query = query.filter(BenchmarkTarget.name == name)

        targets = query.order_by(desc(BenchmarkTarget.created_at)).all()
        # Use unique() to deduplicate rows caused by joinedload on a collection
        targets = list({t.id: t for t in targets}.values())
        total = len(targets)
        return targets, total

    def get_target(self, target_id: int, with_details: bool = False) -> BenchmarkTarget:
        """Get a benchmark target by ID."""
        query = self.db.query(BenchmarkTarget).options(
            joinedload(BenchmarkTarget.cluster),
        )
        if with_details:
            query = query.options(
                joinedload(BenchmarkTarget.proxy_deployments),
            )
        target = query.filter(BenchmarkTarget.id == target_id).first()
        if not target:
            raise NotFoundError("benchmark_target", target_id)
        return target

    def create_target(self, data: dict | Any) -> BenchmarkTarget:
        """Create a new benchmark target."""
        if hasattr(data, "model_dump"):
            data = data.model_dump()
        from schemas.benchmarks import validate_benchmark_target_url

        try:
            validate_benchmark_target_url(data["llm_base_url"])
        except ValueError as exc:
            raise BadRequestError(str(exc), code="INVALID_TARGET_URL") from exc
        # Check unique (cluster_id, name)
        existing = self.db.query(BenchmarkTarget).filter(
            BenchmarkTarget.cluster_id == data["cluster_id"],
            BenchmarkTarget.name == data["name"],
        ).first()
        if existing:
            raise ConflictError("benchmark_target", f"Target with name '{data['name']}' already exists for cluster {data['cluster_id']}")

        # Validate cluster_id references a real cluster
        from models.kubernetes import KubernetesCluster
        cluster = self.db.query(KubernetesCluster).filter(
            KubernetesCluster.id == data["cluster_id"]
        ).first()
        if not cluster:
            raise NotFoundError("kubernetes_cluster", data["cluster_id"])

        payload = dict(data)
        if "tags" in payload and isinstance(payload["tags"], dict):
            payload["tags"] = _sanitize_and_encrypt_tags(payload["tags"])
        target = BenchmarkTarget(**payload)
        self.db.add(target)
        self.db.flush()
        logger.info("Created benchmark target: id=%d name=%s cluster_id=%d",
                     target.id, target.name, target.cluster_id)
        return target

    def update_target(self, target_id: int, data: dict | Any) -> BenchmarkTarget:
        """Update a benchmark target."""
        if hasattr(data, "model_dump"):
            data = data.model_dump(exclude_unset=True)
        target = self.get_target(target_id)

        # Check unique (cluster_id, name) if changing
        new_name = data.get("name", target.name)
        new_cluster_id = data.get("cluster_id", target.cluster_id)
        if new_name != target.name or new_cluster_id != target.cluster_id:
            existing = self.db.query(BenchmarkTarget).filter(
                BenchmarkTarget.cluster_id == new_cluster_id,
                BenchmarkTarget.name == new_name,
                BenchmarkTarget.id != target_id,
            ).first()
            if existing:
                raise ConflictError("benchmark_target", f"Target with name '{new_name}' already exists for cluster {new_cluster_id}")

        # Validate cluster_id if changing
        if data.get("cluster_id") and data["cluster_id"] != target.cluster_id:
            from models.kubernetes import KubernetesCluster
            cluster = self.db.query(KubernetesCluster).filter(
                KubernetesCluster.id == data["cluster_id"]
            ).first()
            if not cluster:
                raise NotFoundError("kubernetes_cluster", data["cluster_id"])

        if data.get("llm_base_url") is not None:
            from schemas.benchmarks import validate_benchmark_target_url

            try:
                validate_benchmark_target_url(data["llm_base_url"])
            except ValueError as exc:
                raise BadRequestError(str(exc), code="INVALID_TARGET_URL") from exc

        if "tags" in data and isinstance(data["tags"], dict):
            merged_tags = dict(target.tags) if isinstance(target.tags, dict) else {}
            merged_tags.update(data["tags"])
            data["tags"] = _sanitize_and_encrypt_tags(merged_tags)

        for key, value in data.items():
            if value is not None:
                setattr(target, key, value)

        target.updated_at = datetime.now(UTC)
        self.db.flush()
        return target

    def delete_target(self, target_id: int) -> None:
        """Delete a benchmark target asynchronously (queuing managed K8s cleanup & cancelling active runs)."""
        from models.benchmark import BenchmarkRun, BenchmarkRunGroup
        from models.enums import BenchmarkRunStatus

        target = self.get_target(target_id, with_details=True)
        now = datetime.now(UTC)

        # 1. Cancel/fail any pending or running BenchmarkRuns & BenchmarkRunGroups tied to this target
        active_runs = (
            self.db.query(BenchmarkRun)
            .filter(
                BenchmarkRun.target_id == target_id,
                BenchmarkRun.status.in_([BenchmarkRunStatus.PENDING, BenchmarkRunStatus.RUNNING]),
            )
            .all()
        )
        affected_groups: set[int] = set()
        for run in active_runs:
            run.status = BenchmarkRunStatus.FAILED  # type: ignore[assignment]
            run.error_message = f"Target '{target.name}' (id={target_id}) was deleted before run completed"
            run.completed_at = now  # type: ignore[assignment]
            if run.run_group_id:
                affected_groups.add(int(run.run_group_id))

        active_groups = (
            self.db.query(BenchmarkRunGroup)
            .filter(
                (BenchmarkRunGroup.target_id == target_id) | (BenchmarkRunGroup.id.in_(affected_groups)),
                BenchmarkRunGroup.status.in_([BenchmarkRunStatus.PENDING, BenchmarkRunStatus.RUNNING]),
            )
            .all()
        )
        for grp in active_groups:
            grp.status = BenchmarkRunStatus.FAILED  # type: ignore[assignment]
            grp.error_message = f"Target '{target.name}' (id={target_id}) was deleted"
            grp.completed_at = now  # type: ignore[assignment]

        # 2. Collect Forge-managed K8s route cleanup items for background execution (never block HTTP DELETE)
        cleanup_items: list[dict[str, Any]] = []
        for deploy in list(target.proxy_deployments or []):
            rinfo = deploy.routing_info if isinstance(deploy.routing_info, dict) else {}
            if (
                deploy.status in (ProxyDeploymentStatus.READY, ProxyDeploymentStatus.DEPLOYING)
                and not rinfo.get("is_external")
                and deploy.proxy_type not in ("direct", "external", "nodeport", "f5-aigateway")
                and deploy.helm_release
            ):
                cleanup_items.append(
                    {
                        "proxy_type": deploy.proxy_type,
                        "helm_release": deploy.helm_release,
                        "llm_namespace": target.llm_namespace,
                        "proxy_namespace": target.proxy_namespace,
                    }
                )

        cluster_id = target.cluster_id
        target_name = target.name
        target_tags = target.tags if isinstance(target.tags, dict) else {}
        is_sim_target = bool(
            target_tags.get("is_simulated_gpu")
            or (
                target.llm_namespace == "forge-benchmarks"
                and "forge-vllm-sim" in (target.llm_base_url or "")
            )
        )
        self.db.delete(target)
        self.db.flush()

        if is_sim_target and cluster_id:
            try:
                from services.proxy_deploy_service import teardown_simulator_k8s_resources

                teardown_simulator_k8s_resources(self.db, cluster_id)
            except Exception as exc:
                logger.warning("Could not tear down K8s simulator manifests for deleted target %d: %s", target_id, exc)

        if cleanup_items and cluster_id and not is_sim_target:
            try:
                from tasks.proxy_deploy_tasks import cleanup_target_proxies_task

                cleanup_target_proxies_task.delay(cluster_id, cleanup_items)
            except Exception as exc:
                logger.warning("Could not enqueue async cleanup for target %d proxies: %s", target_id, exc)

        logger.info("Deleted benchmark target: id=%d name=%s (queued %d proxy cleanups)", target_id, target_name, len(cleanup_items))

    def _run_three_step_preflight(
        self,
        target: BenchmarkTarget,
        *,
        deploy: ProxyDeployment | None = None,
        agent_probe_fn: Any = None,
    ) -> tuple[str, str, list[dict[str, Any]], list[str]]:
        """Execute structured 3-step validation preflight for a Target or ProxyDeployment."""
        import time
        from urllib.parse import urlparse

        import requests as http_requests

        from schemas.benchmarks import validate_benchmark_target_url
        from services.proxy_deploy_service import (
            _model_from_container,
            _served_model_from_container,
            inspect_f5_epp_state,
            resolve_proxy_auth_headers,
        )

        probe_url = ((deploy.proxy_url or deploy.external_url) if deploy else target.llm_base_url or "").rstrip("/")
        try:
            validate_benchmark_target_url(probe_url)
        except ValueError as exc:
            err_step = {
                "step": 1,
                "title": "K8s Service & Pods Ready",
                "status": "error",
                "latency_ms": 0.0,
                "detail": f"Validation blocked: {exc}",
                "remediation": "Provide a valid HTTP/HTTPS endpoint URL.",
            }
            return BenchmarkTargetStatus.ERROR, f"Validation blocked: {exc}", [err_step], []

        steps: list[dict[str, Any]] = []
        detected_models: list[str] = []
        target_tags = target.tags if isinstance(target.tags, dict) else {}

        def _add_model(m: str | None) -> None:
            if m and m not in detected_models:
                detected_models.append(m)

        # Resolve K8s API client if available
        api_client = None
        if target.cluster_id and target.cluster is not None:
            try:
                from services.kubernetes_service import KubernetesService

                api_client = KubernetesService(self.db).load_kubeconfig(target.cluster)
            except Exception as exc:
                logger.debug("K8s kubeconfig unavailable during preflight for target %d: %s", target.id, exc)

        # =====================================================================
        # Step 1 — K8s Service & Pods Ready
        # =====================================================================
        t1_start = time.monotonic()
        parsed_target = urlparse(target.llm_base_url or "")
        t_host = parsed_target.hostname or ""
        t_port = parsed_target.port or (443 if parsed_target.scheme == "https" else 8000)
        svc_name = str(target_tags.get("upstream_service") or (t_host.split(".")[0] if not target_tags.get("aigateway") else "")).strip()
        svc_ns = str(target_tags.get("upstream_namespace") or target.llm_namespace or "default")
        svc_port = int(target_tags.get("upstream_port") or t_port)

        is_k8s_svc_target = bool(
            svc_name
            and (
                target_tags.get("upstream_service")
                or t_host in {svc_name, f"{svc_name}.{svc_ns}", f"{svc_name}.{svc_ns}.svc", f"{svc_name}.{svc_ns}.svc.cluster.local"}
            )
        )

        dynamo_workers_expose_9090: bool | None = None
        if target_tags.get("aigateway") and not target_tags.get("upstream_service"):
            steps.append(
                {
                    "step": 1,
                    "title": "K8s Service & Pods Ready",
                    "status": "skipped",
                    "latency_ms": round((time.monotonic() - t1_start) * 1000, 1),
                    "detail": "F5 AI Gateway target fronts upstream AIModel backends; proceeding to Gateway & Virtual-Key checks.",
                    "remediation": None,
                }
            )
        elif not is_k8s_svc_target:
            steps.append(
                {
                    "step": 1,
                    "title": "K8s Service & Pods Ready",
                    "status": "skipped",
                    "latency_ms": round((time.monotonic() - t1_start) * 1000, 1),
                    "detail": f"Target URL '{target.llm_base_url}' is an external/VIP endpoint without upstream_service tag.",
                    "remediation": "Set tags.upstream_service if backed by an in-cluster K8s Service.",
                }
            )
        elif api_client is None:
            steps.append(
                {
                    "step": 1,
                    "title": "K8s Service & Pods Ready",
                    "status": "skipped",
                    "latency_ms": round((time.monotonic() - t1_start) * 1000, 1),
                    "detail": f"Cluster kubeconfig unavailable to inspect Service '{svc_ns}/{svc_name}'.",
                    "remediation": "Ensure cluster kubeconfig is configured in Forge.",
                }
            )
        else:
            try:
                from kubernetes import client as k8s_client
                from kubernetes.client.rest import ApiException

                core = k8s_client.CoreV1Api(api_client)
                disc = k8s_client.DiscoveryV1Api(api_client)
                svc = core.read_namespaced_service(name=svc_name, namespace=svc_ns, _request_timeout=8)
                svc_ports = [int(p.port) for p in (svc.spec.ports or [])]
                if svc_port not in svc_ports:
                    steps.append(
                        {
                            "step": 1,
                            "title": "K8s Service & Pods Ready",
                            "status": "error",
                            "latency_ms": round((time.monotonic() - t1_start) * 1000, 1),
                            "detail": f"Service '{svc_ns}/{svc_name}' exposes ports {svc_ports}, missing port {svc_port}.",
                            "remediation": f"Update target URL/port to one of {svc_ports}.",
                        }
                    )
                else:
                    ready_count = 0
                    total_count = 0
                    try:
                        slices = disc.list_namespaced_endpoint_slice(
                            svc_ns, label_selector=f"kubernetes.io/service-name={svc_name}", _request_timeout=8
                        )
                        for es in slices.items or []:
                            for ep in es.endpoints or []:
                                addrs = ep.addresses or []
                                total_count += len(addrs)
                                conds = ep.conditions
                                if conds is None or getattr(conds, "ready", True) is not False:
                                    ready_count += len(addrs)
                    except Exception:
                        pass

                    selector = svc.spec.selector or {}
                    pod_ports_seen: set[int] = set()
                    if selector:
                        lsel = ",".join(f"{k}={v}" for k, v in selector.items())
                        pods = core.list_namespaced_pod(svc_ns, label_selector=lsel, _request_timeout=8).items or []
                        if total_count == 0:
                            total_count = len(pods)
                            ready_count = sum(
                                1
                                for p in pods
                                if p.status
                                and any(c.type == "Ready" and c.status == "True" for c in (p.status.conditions or []))
                            )
                        for p in pods:
                            raw_pod = api_client.sanitize_for_serialization(p)
                            for c in ((raw_pod.get("spec") or {}).get("containers") or []):
                                for cp in c.get("ports") or []:
                                    if isinstance(cp, dict) and cp.get("containerPort"):
                                        pod_ports_seen.add(int(cp["containerPort"]))
                                m_name = _served_model_from_container(c) or _model_from_container(c)
                                _add_model(m_name)
                    elif total_count == 0:
                        try:
                            eps_obj = core.read_namespaced_endpoints(name=svc_name, namespace=svc_ns, _request_timeout=8)
                            for sub in eps_obj.subsets or []:
                                r_addrs = sub.addresses or []
                                nr_addrs = getattr(sub, "not_ready_addresses", None) or []
                                ready_count += len(r_addrs)
                                total_count += len(r_addrs) + len(nr_addrs)
                        except Exception:
                            pass
                    dynamo_workers_expose_9090 = (9090 in pod_ports_seen) if pod_ports_seen else None

                    if ready_count > 0:
                        kv_note = (
                            ", ZMQ :20080"
                            if 20080 in pod_ports_seen
                            else (", metrics :9090" if 9090 in pod_ports_seen else "")
                        )
                        steps.append(
                            {
                                "step": 1,
                                "title": "K8s Service & Pods Ready",
                                "status": "ok",
                                "latency_ms": round((time.monotonic() - t1_start) * 1000, 1),
                                "detail": f"Service '{svc_ns}/{svc_name}:{svc_port}' has {ready_count}/{max(total_count, ready_count)} ready endpoint(s){kv_note}.",
                                "remediation": None,
                            }
                        )
                    else:
                        steps.append(
                            {
                                "step": 1,
                                "title": "K8s Service & Pods Ready",
                                "status": "error",
                                "latency_ms": round((time.monotonic() - t1_start) * 1000, 1),
                                "detail": f"Service '{svc_ns}/{svc_name}' has 0/{total_count} ready endpoints.",
                                "remediation": f"Check pod logs and readiness probes in namespace '{svc_ns}'.",
                            }
                        )
            except ApiException as exc:
                steps.append(
                    {
                        "step": 1,
                        "title": "K8s Service & Pods Ready",
                        "status": "error",
                        "latency_ms": round((time.monotonic() - t1_start) * 1000, 1),
                        "detail": f"K8s Service '{svc_ns}/{svc_name}' lookup failed (HTTP {exc.status}: {exc.reason}).",
                        "remediation": f"Verify Service '{svc_name}' exists in namespace '{svc_ns}'.",
                    }
                )
            except Exception as exc:
                steps.append(
                    {
                        "step": 1,
                        "title": "K8s Service & Pods Ready",
                        "status": "warn",
                        "latency_ms": round((time.monotonic() - t1_start) * 1000, 1),
                        "detail": f"Could not inspect K8s Service '{svc_ns}/{svc_name}': {exc}",
                        "remediation": "Verify cluster API connectivity.",
                    }
                )

        # =====================================================================
        # Step 2 — Gateway / Proxy Route Programmed
        # =====================================================================
        t2_start = time.monotonic()
        checked_deploy = deploy
        if checked_deploy is None and target.proxy_deployments:
            f5_deploys = [
                d
                for d in target.proxy_deployments
                if d.proxy_type in ("f5-bnk-epp", "f5-bnk", "f5-aigateway")
                and d.status in (ProxyDeploymentStatus.READY, ProxyDeploymentStatus.DISCOVERED)
            ]
            checked_deploy = f5_deploys[0] if f5_deploys else None

        if checked_deploy is None or checked_deploy.proxy_type in ("direct", "nodeport"):
            steps.append(
                {
                    "step": 2,
                    "title": "Gateway / Proxy Route Programmed",
                    "status": "skipped",
                    "latency_ms": round((time.monotonic() - t2_start) * 1000, 1),
                    "detail": "Direct Service baseline — no Gateway or proxy route CRs to verify.",
                    "remediation": None,
                }
            )
        elif api_client is None:
            steps.append(
                {
                    "step": 2,
                    "title": "Gateway / Proxy Route Programmed",
                    "status": "skipped",
                    "latency_ms": round((time.monotonic() - t2_start) * 1000, 1),
                    "detail": f"Cluster kubeconfig unavailable to inspect {checked_deploy.proxy_type} CR conditions.",
                    "remediation": "Configure cluster kubeconfig in Forge to inspect Gateway/HTTPRoute/F5EPP status.",
                }
            )
        else:
            try:
                from kubernetes import client as k8s_client

                custom = k8s_client.CustomObjectsApi(api_client)
                apps = k8s_client.AppsV1Api(api_client)
                core = k8s_client.CoreV1Api(api_client)
                rinfo = checked_deploy.routing_info if isinstance(checked_deploy.routing_info, dict) else {}
                gw_name = rinfo.get("gateway_name")
                gw_ns = rinfo.get("gateway_namespace") or "f5-bnk"
                route_name = rinfo.get("route_name") or checked_deploy.helm_release
                route_ns = rinfo.get("route_namespace") or target.llm_namespace or "default"
                step2_errors: list[str] = []
                step2_warns: list[str] = []
                step2_notes: list[str] = []

                if gw_name:
                    try:
                        gw_obj = custom.get_namespaced_custom_object(
                            "gateway.networking.k8s.io", "v1", gw_ns, "gateways", gw_name, _request_timeout=8
                        )
                        gw_conds = {
                            c.get("type"): c.get("status")
                            for c in (((gw_obj.get("status") or {}).get("conditions")) or [])
                            if isinstance(c, dict)
                        }
                        addrs = ((gw_obj.get("status") or {}).get("addresses") or []) or (
                            (gw_obj.get("spec") or {}).get("addresses") or []
                        )
                        vip = addrs[0].get("value") if addrs and isinstance(addrs[0], dict) else None
                        if gw_conds.get("Programmed") == "False":
                            step2_errors.append(f"Gateway '{gw_ns}/{gw_name}' Programmed=False")
                        elif not vip:
                            step2_errors.append(f"Gateway '{gw_ns}/{gw_name}' has no assigned VIP address")
                        else:
                            step2_notes.append(f"Gateway '{gw_ns}/{gw_name}' VIP {vip}")
                    except Exception as exc:
                        step2_warns.append(f"Gateway '{gw_ns}/{gw_name}' check skipped ({exc})")

                if route_name and checked_deploy.proxy_type in ("f5-bnk", "f5-bnk-epp"):
                    try:
                        rt_obj = custom.get_namespaced_custom_object(
                            "gateway.networking.k8s.io", "v1", route_ns, "httproutes", route_name, _request_timeout=8
                        )
                        parents = ((rt_obj.get("status") or {}).get("parents")) or []
                        for pstat in parents:
                            pconds = {
                                c.get("type"): (c.get("status"), c.get("reason"), c.get("message"))
                                for c in (pstat.get("conditions") or [])
                                if isinstance(c, dict)
                            }
                            acc = pconds.get("Accepted")
                            res_ref = pconds.get("ResolvedRefs")
                            if acc and acc[0] != "True":
                                step2_errors.append(f"HTTPRoute '{route_ns}/{route_name}' Accepted={acc[0]} ({acc[1]})")
                            if res_ref and res_ref[0] != "True":
                                step2_errors.append(
                                    f"HTTPRoute '{route_ns}/{route_name}' ResolvedRefs={res_ref[0]} ({res_ref[1]})"
                                )
                        if not step2_errors:
                            step2_notes.append(f"HTTPRoute '{route_ns}/{route_name}' Accepted & ResolvedRefs=True")
                    except Exception as exc:
                        step2_warns.append(f"HTTPRoute '{route_ns}/{route_name}' check skipped ({exc})")

                if checked_deploy.proxy_type == "f5-bnk-epp":
                    epp_name = str(rinfo.get("epp_name") or (f"{checked_deploy.helm_release}-epp" if checked_deploy.helm_release else ""))
                    epp_ns = str(rinfo.get("epp_namespace") or target.llm_namespace or "default")
                    if epp_name:
                        epp_state = inspect_f5_epp_state(api_client, epp_ns, epp_name)
                        if not epp_state:
                            step2_errors.append(f"F5EPP '{epp_ns}/{epp_name}' CR not found")
                        else:
                            conds = epp_state.get("conditions") or {}
                            for req_c in ("Accepted", "ResolvedRefs", "Programmed", "Available"):
                                if req_c in conds and conds[req_c] != "True":
                                    step2_errors.append(f"F5EPP '{epp_name}' {req_c}={conds[req_c]}")
                            if conds.get("Available") != "True" and "Available" not in conds:
                                step2_errors.append(f"F5EPP '{epp_name}' Available!=True")
                            try:
                                dep = apps.read_namespaced_deployment(epp_name, epp_ns, _request_timeout=6)
                                desired = int((dep.spec.replicas if dep and dep.spec else None) or 1)
                                avail_rep = int((dep.status.available_replicas if dep and dep.status else 0) or 0)
                                if avail_rep < desired:
                                    step2_errors.append(f"Deployment '{epp_name}' {avail_rep}/{desired} available")
                            except Exception:
                                pass

                            # Check Dynamo worker :9090 metrics exposure when engine == 'dynamo'
                            if epp_state.get("engine") == "dynamo":
                                pool_sel = rinfo.get("pool_selector")
                                if isinstance(pool_sel, dict) and pool_sel:
                                    try:
                                        w_lsel = ",".join(f"{k}={v}" for k, v in pool_sel.items())
                                        wpods = core.list_namespaced_pod(epp_ns, label_selector=w_lsel, _request_timeout=6).items or []
                                        has_9090 = any(
                                            getattr(cp, "container_port", None) == 9090
                                            for wp in wpods
                                            for wc in ((wp.spec.containers or []) if wp.spec else [])
                                            for cp in (wc.ports or [])
                                        )
                                        if wpods and not has_9090:
                                            step2_warns.append(
                                                "Dynamo worker pods in InferencePool do not declare containerPort 9090 (F5EPP scrapes worker metrics on :9090 by default)"
                                            )
                                    except Exception:
                                        pass
                                elif dynamo_workers_expose_9090 is False:
                                    step2_warns.append("Dynamo pods do not expose :9090 metrics port")

                            step2_notes.append(
                                f"F5EPP '{epp_name}' ({epp_state.get('engine')}, picker={epp_state.get('picker_type')}, source={epp_state.get('config_source')})"
                            )

                if step2_errors:
                    steps.append(
                        {
                            "step": 2,
                            "title": "Gateway / Proxy Route Programmed",
                            "status": "error",
                            "latency_ms": round((time.monotonic() - t2_start) * 1000, 1),
                            "detail": "; ".join(step2_errors),
                            "remediation": "Verify Gateway listener allowedRoutes.namespaces, BackendRefs, and F5EPP pod logs.",
                        }
                    )
                elif step2_warns:
                    steps.append(
                        {
                            "step": 2,
                            "title": "Gateway / Proxy Route Programmed",
                            "status": "warn",
                            "latency_ms": round((time.monotonic() - t2_start) * 1000, 1),
                            "detail": "; ".join([*step2_notes, *step2_warns]),
                            "remediation": "Ensure Dynamo workers expose Prometheus metrics on :9090 if required.",
                        }
                    )
                else:
                    steps.append(
                        {
                            "step": 2,
                            "title": "Gateway / Proxy Route Programmed",
                            "status": "ok",
                            "latency_ms": round((time.monotonic() - t2_start) * 1000, 1),
                            "detail": "; ".join(step2_notes) or f"Proxy '{checked_deploy.proxy_type}' route programmed.",
                            "remediation": None,
                        }
                    )
            except Exception as exc:
                steps.append(
                    {
                        "step": 2,
                        "title": "Gateway / Proxy Route Programmed",
                        "status": "warn",
                        "latency_ms": round((time.monotonic() - t2_start) * 1000, 1),
                        "detail": f"Gateway/route inspection incomplete: {exc}",
                        "remediation": "Verify Gateway API CRDs and cluster permissions.",
                    }
                )

        # =====================================================================
        # Step 3 — Load Agent `/v1/models` Reachable (HTTP 200 + Model Check)
        # =====================================================================
        t3_start = time.monotonic()
        req_headers = resolve_proxy_auth_headers(self.db, target, checked_deploy)
        models_url = f"{probe_url}/v1/models"
        cluster_internal = is_cluster_private_or_internal_url(probe_url, target.cluster_id)

        agent_ran = False
        if callable(agent_probe_fn):
            try:
                try:
                    probe_res = agent_probe_fn(target, probe_url, headers=req_headers)
                except TypeError:
                    probe_res = agent_probe_fn(target, probe_url)
                if isinstance(probe_res, dict) and not probe_res.get("skipped"):
                    agent_ran = True
                    msg_text = str(probe_res.get("message") or probe_res.get("detail") or "").strip()
                    status_code = probe_res.get("status_code")
                    for m_id in probe_res.get("models") or []:
                        if isinstance(m_id, str):
                            _add_model(m_id)
                    if probe_res.get("ok") and status_code in (None, 200):
                        if (
                            detected_models
                            and target.llm_model
                            and not target.llm_model.startswith("auto-discovered/")
                            and target.llm_model not in detected_models
                        ):
                            steps.append(
                                {
                                    "step": 3,
                                    "title": "Load Agent /v1/models Reachable",
                                    "status": "error",
                                    "latency_ms": round((time.monotonic() - t3_start) * 1000, 1),
                                    "detail": (
                                        f"GET /v1/models returned HTTP 200 with models {detected_models}, "
                                        f"which does not include configured model '{target.llm_model}'."
                                    ),
                                    "remediation": f"Update target.llm_model to one of {detected_models}.",
                                }
                            )
                        else:
                            steps.append(
                                {
                                    "step": 3,
                                    "title": "Load Agent /v1/models Reachable",
                                    "status": "ok",
                                    "latency_ms": round((time.monotonic() - t3_start) * 1000, 1),
                                    "detail": msg_text or f"Agent verified HTTP 200 on {models_url}",
                                    "remediation": None,
                                }
                            )
                    else:
                        remed = "Check endpoint reachability, Host header, and Virtual Key Authorization header."
                        if status_code in (401, 403):
                            remed = "Provide a valid AITenant Virtual Key / Authorization Bearer header."
                        elif status_code == 404:
                            remed = "Verify HTTPRoute Host header and /v1/models path routing on the Gateway."
                        steps.append(
                            {
                                "step": 3,
                                "title": "Load Agent /v1/models Reachable",
                                "status": "error",
                                "latency_ms": round((time.monotonic() - t3_start) * 1000, 1),
                                "detail": msg_text or f"Agent probe failed on {models_url} (status={status_code})",
                                "remediation": remed,
                            }
                        )
            except Exception as exc:
                logger.debug("Agent probe error for target %d: %s", target.id, exc)

        if not agent_ran:
            if cluster_internal:
                # NEVER fall back to forge-local / backend HTTP or raw TCP for .svc.cluster.local or private cluster VIPs!
                steps.append(
                    {
                        "step": 3,
                        "title": "Load Agent /v1/models Reachable",
                        "status": "skipped",
                        "latency_ms": round((time.monotonic() - t3_start) * 1000, 1),
                        "detail": f"No cluster-matched Load Agent connected to probe cluster-internal endpoint '{probe_url}'.",
                        "remediation": "Deploy or connect an In-Cluster Load Agent on this cluster",
                    }
                )
            else:
                try:
                    resp = http_requests.get(
                        models_url,
                        headers=req_headers,
                        timeout=6,
                        verify=("Authorization" in req_headers),
                    )
                    if resp.status_code == 200:
                        try:
                            body = resp.json()
                            for item in (body.get("data") or []) if isinstance(body, dict) else []:
                                if isinstance(item, dict) and item.get("id"):
                                    _add_model(str(item["id"]))
                        except Exception:
                            pass
                        if (
                            detected_models
                            and target.llm_model
                            and not target.llm_model.startswith("auto-discovered/")
                            and target.llm_model not in detected_models
                        ):
                            steps.append(
                                {
                                    "step": 3,
                                    "title": "Load Agent /v1/models Reachable",
                                    "status": "error",
                                    "latency_ms": round((time.monotonic() - t3_start) * 1000, 1),
                                    "detail": (
                                        f"HTTP 200 on /v1/models returned {detected_models}, "
                                        f"missing configured model '{target.llm_model}'."
                                    ),
                                    "remediation": f"Update target.llm_model to one of {detected_models}.",
                                }
                            )
                        else:
                            steps.append(
                                {
                                    "step": 3,
                                    "title": "Load Agent /v1/models Reachable",
                                    "status": "ok",
                                    "latency_ms": round((time.monotonic() - t3_start) * 1000, 1),
                                    "detail": f"HTTP 200 on {models_url}"
                                    + (f" (models: {', '.join(detected_models)})" if detected_models else ""),
                                    "remediation": None,
                                }
                            )
                    else:
                        steps.append(
                            {
                                "step": 3,
                                "title": "Load Agent /v1/models Reachable",
                                "status": "error",
                                "latency_ms": round((time.monotonic() - t3_start) * 1000, 1),
                                "detail": f"Expected HTTP 200 on {models_url}, got HTTP {resp.status_code}.",
                                "remediation": "Verify Authorization / Host headers and upstream model server health.",
                            }
                        )
                except Exception as exc:
                    steps.append(
                        {
                            "step": 3,
                            "title": "Load Agent /v1/models Reachable",
                            "status": "error",
                            "latency_ms": round((time.monotonic() - t3_start) * 1000, 1),
                            "detail": f"GET {models_url} failed: {type(exc).__name__}: {exc}",
                            "remediation": "Verify endpoint reachability or deploy an In-Cluster Load Agent.",
                        }
                    )

        has_error = any(s["status"] == "error" for s in steps)
        has_ok = any(s["status"] == "ok" for s in steps)
        if has_error:
            err_details = [s["detail"] for s in steps if s["status"] == "error"]
            overall_status = BenchmarkTargetStatus.ERROR
            summary_msg = f"Validation failed: {'; '.join(err_details)}"
        elif has_ok:
            ok_details = [s["detail"] for s in steps if s["status"] in ("ok", "warn", "skipped")]
            overall_status = BenchmarkTargetStatus.ACTIVE
            summary_msg = f"Validated: {'; '.join(ok_details)}"
        else:
            overall_status = BenchmarkTargetStatus.ERROR
            summary_msg = "Validation incomplete: cluster API unavailable and no cluster-matched Load Agent connected"

        return overall_status, summary_msg, steps, detected_models

    def validate_target(self, target_id: int, *, agent_probe_fn: Any = None) -> BenchmarkTarget:
        """Run structured 3-step validation preflight on a BenchmarkTarget."""
        target = self.get_target(target_id, with_details=True)
        now = datetime.now(UTC)
        overall_status, summary_msg, steps, detected_models = self._run_three_step_preflight(
            target, deploy=None, agent_probe_fn=agent_probe_fn
        )
        target.last_validated = now  # type: ignore[assignment]
        target.status = overall_status  # type: ignore[assignment]
        target.validation_msg = summary_msg
        target.updated_at = now  # type: ignore[assignment]
        if detected_models:
            ttags = dict(target.tags) if isinstance(target.tags, dict) else {}
            ttags["detected_models"] = detected_models
            target.tags = ttags  # type: ignore[assignment]
        # Attach transient attributes for BenchmarkTargetResponse serialization
        target.steps = steps  # type: ignore[attr-defined]
        target.detected_models = detected_models  # type: ignore[attr-defined]
        self.db.flush()
        return target

    def validate_proxy(
        self,
        target_id: int,
        proxy_id: int,
        *,
        agent_probe_fn: Any = None,
    ) -> dict[str, Any]:
        """Run structured 3-step validation preflight on a specific ProxyDeployment route."""
        target = self.get_target(target_id, with_details=True)
        deploy = self.get_proxy_deployment(target_id, proxy_id)
        overall_status, summary_msg, steps, detected_models = self._run_three_step_preflight(
            target, deploy=deploy, agent_probe_fn=agent_probe_fn
        )
        return {
            "proxy_id": deploy.id,
            "target_id": target.id,
            "proxy_type": deploy.proxy_type,
            "status": overall_status,
            "message": summary_msg,
            "steps": steps,
            "detected_models": detected_models,
        }

    def discover_target_models(
        self,
        target_id: int,
        *,
        agent_probe_fn: Any = None,
    ) -> dict[str, Any]:
        """Discover served model IDs from K8s pod args and cluster-matched agent /v1/models."""
        target = self.get_target(target_id, with_details=True)
        _, _, steps, detected_models = self._run_three_step_preflight(
            target, deploy=None, agent_probe_fn=agent_probe_fn
        )
        sources: list[str] = []
        if steps and steps[0]["status"] == "ok":
            sources.append("k8s_pods")
        if len(steps) >= 3 and steps[2]["status"] == "ok":
            sources.append("v1_models")
        if not detected_models and isinstance(target.tags, dict) and isinstance(target.tags.get("detected_models"), list):
            detected_models = [str(m) for m in target.tags["detected_models"]]
            sources.append("cached_tags")
        return {
            "target_id": target.id,
            "configured_model": target.llm_model,
            "detected_models": detected_models,
            "sources": sources,
        }

    # ================================================================
    # Proxy Deployment CRUD
    # ================================================================

    def list_proxy_deployments(self, target_id: int) -> list[ProxyDeployment]:
        """List all proxy deployments for a target."""
        # Ensure target exists
        self.get_target(target_id)
        return (
            self.db.query(ProxyDeployment)
            .filter(ProxyDeployment.target_id == target_id)
            .order_by(ProxyDeployment.proxy_type)
            .all()
        )

    def get_proxy_deployment(self, target_id: int, proxy_id: int) -> ProxyDeployment:
        """Get a proxy deployment by ID, scoped to a target."""
        deploy = (
            self.db.query(ProxyDeployment)
            .filter(
                ProxyDeployment.id == proxy_id,
                ProxyDeployment.target_id == target_id,
            )
            .first()
        )
        if not deploy:
            raise NotFoundError("proxy_deployment", proxy_id)
        return deploy

    def deploy_proxy(self, target_id: int, data: dict) -> ProxyDeployment:
        """Create a proxy deployment record for a target.

        Phase 4c will add actual Helm install logic. For now, creates
        the record in 'pending' status with default chart info.
        """
        target = self.get_target(target_id)
        proxy_type = data["proxy_type"]

        # Validate deployable proxy type (f5-bnk and nodeport are discovered baselines, not Helm-deployable)
        if proxy_type not in DEPLOYABLE_PROXY_TYPES:
            raise BadRequestError(
                f"Proxy type '{proxy_type}' is not deployable via Forge. "
                f"Must be one of: {', '.join(sorted(DEPLOYABLE_PROXY_TYPES))}",
                code="INVALID_PROXY_TYPE",
            )

        # Check for existing deployment of same type on this target
        existing = (
            self.db.query(ProxyDeployment)
            .filter(
                ProxyDeployment.target_id == target_id,
                ProxyDeployment.proxy_type == proxy_type,
            )
            .first()
        )
        if existing:
            raise ConflictError(
                "proxy_deployment",
                f"Proxy type '{proxy_type}' already deployed to target '{target.name}' (id={existing.id})",
            )

        # Pack structured wiring options into helm_values for ProxyDeployService
        defaults = DEFAULT_HELM_CHARTS.get(proxy_type, {})
        merged_opts: dict[str, Any] = dict(data.get("helm_values") or {})
        for opt_key in (
            "gateway_name",
            "gateway_namespace",
            "hostname",
            "auto_patch_epp_namespaces",
            "engine",
            "nats_url",
            "picker_type",
            "picker_weights",
            "aigateway_name",
            "virtual_key",
            "virtual_key_secret",
            "proxy_url",
            "external_url",
            "service_name",
            "service_namespace",
            "service_port",
            "external_type",
            "custom_label",
            "host_header",
            "auth_header",
            "bnk_version_target",
        ):
            if data.get(opt_key) is not None:
                merged_opts[opt_key] = data[opt_key]

        if merged_opts.get("virtual_key") or merged_opts.get("auth_header"):
            from core.encryption import encrypt_value

            raw_vk = str(merged_opts.pop("virtual_key", "") or "").strip()
            raw_auth = str(merged_opts.pop("auth_header", "") or "").strip()
            if raw_vk and not raw_auth:
                raw_auth = raw_vk if raw_vk.lower().startswith("bearer ") else f"Bearer {raw_vk}"
            if raw_auth:
                merged_opts["auth_header_encrypted"] = encrypt_value(raw_auth)

        deploy = ProxyDeployment(
            target_id=target_id,
            proxy_type=proxy_type,
            helm_release=(
                None
                if proxy_type in ("direct", "external", "f5-aigateway")
                else (data.get("helm_release") or _safe_release_name(proxy_type, target.name))
            ),
            helm_chart=data.get("helm_chart") or defaults.get("chart"),
            helm_version=data.get("helm_version") or defaults.get("version"),
            helm_values=merged_opts or None,
            proxy_url=data.get("proxy_url"),
            external_url=data.get("external_url"),
            status=ProxyDeploymentStatus.PENDING,
        )
        self.db.add(deploy)
        self.db.flush()
        logger.info(
            "Created proxy deployment: id=%d target=%s proxy=%s",
            deploy.id,
            target.name,
            proxy_type,
        )
        return deploy

    def update_proxy_deployment(self, target_id: int, proxy_id: int, data: dict) -> ProxyDeployment:
        """Update a proxy deployment (status, URLs, Helm values)."""
        deploy = self.get_proxy_deployment(target_id, proxy_id)

        for key, value in data.items():
            if value is not None:
                setattr(deploy, key, value)

        # If status changed to "ready", set deployed_at
        if data.get("status") == ProxyDeploymentStatus.READY and not deploy.deployed_at:
            deploy.deployed_at = datetime.now(UTC)

        deploy.updated_at = datetime.now(UTC)
        self.db.flush()
        return deploy

    def delete_proxy_deployment(self, target_id: int, proxy_id: int) -> None:
        """Delete (uninstall) a proxy deployment.

        Phase 4c will add actual Helm uninstall logic.
        """
        deploy = self.get_proxy_deployment(target_id, proxy_id)
        self.db.delete(deploy)
        self.db.flush()
        logger.info("Deleted proxy deployment: id=%d target_id=%d proxy=%s",
                     proxy_id, target_id, deploy.proxy_type)

    def redeploy_proxy(self, target_id: int, proxy_id: int) -> ProxyDeployment:
        """Redeploy a proxy after config change.

        Phase 4c will add actual Helm upgrade logic. For now, resets
        status to 'pending'.
        """
        deploy = self.get_proxy_deployment(target_id, proxy_id)
        # An uninstalled row has no Helm release left: let the deploy derive the
        # name again so it follows the current naming rules (e.g. the ingress-nginx cap).
        if deploy.status == ProxyDeploymentStatus.UNINSTALLED:
            deploy.helm_release = None
        deploy.status = ProxyDeploymentStatus.PENDING
        deploy.status_message = "Redeploy requested — awaiting Helm install (Phase 4c)"
        deploy.deployed_at = None
        deploy.updated_at = datetime.now(UTC)
        self.db.flush()
        return deploy
