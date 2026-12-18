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

# Valid proxy types (nodeport/f5-bnk = discovered/direct baselines; DEPLOYABLE_PROXY_TYPES = Forge-deployable)
VALID_PROXY_TYPES = frozenset(
    {"envoy", "nginx", "haproxy", "f5-bnk", "f5-bnk-epp", "nodeport", "envoy-ai-gateway", "llm-d-router"}
)
DEPLOYABLE_PROXY_TYPES = frozenset(
    {"envoy", "nginx", "haproxy", "f5-bnk-epp", "envoy-ai-gateway", "llm-d-router"}
)

# Real Helm chart references — used when deploying proxies that aren't already on cluster.
# Verified against official docs as of 2026-03-13.
DEFAULT_HELM_CHARTS: dict[str, dict[str, str]] = {
    "envoy": {
        "chart": "oci://docker.io/envoyproxy/gateway-helm",
        "version": "v1.7.1",
        "repo": "",  # OCI — no repo add needed
    },
    "nginx": {
        "chart": "ingress-nginx/ingress-nginx",
        "version": "4.15.0",
        "repo": "https://kubernetes.github.io/ingress-nginx",
    },
    "haproxy": {
        "chart": "haproxytech/haproxy",
        "version": "1.28.0",
        "repo": "https://haproxytech.github.io/helm-charts",
    },
    # F5 BNK uses Gateway API CRDs (GatewayClass + Gateway + HTTPRoute),
    # not a single Helm chart. Discovery re-uses the BNK page's fetch logic.
    "f5-bnk": {
        "chart": "",  # No single chart — uses Gateway API CRDs
        "version": "",
        "repo": "",
    },
    # nodeport = direct to LLM service, no proxy layer to deploy
    "nodeport": {
        "chart": "",
        "version": "",
        "repo": "",
    },
    # Envoy AI Gateway — LLM-aware gateway. Multi-step OCI install: Envoy Gateway
    # base + AI Gateway CRDs + AI Gateway controller. The row's `chart`/`version`
    # below identify the PRIMARY release (the AI Gateway controller); the auxiliary
    # releases (gateway-helm, ai-gateway-crds-helm) are pinned in proxy_deploy_service.
    # Versions verified against ai-gateway repo release v0.6.0 (~/go/src/ai-gateway,
    # site/versioned_docs/version-0.6/_vars.json: aigwVersion=0.6.0, egVersion=1.7.0).
    # The data plane behind the AI Gateway is a per-target GAIE InferencePool +
    # Endpoint Picker (EPP) with approximate prefix-cache-aware routing, applied as
    # raw manifests in proxy_deploy_service (no separate Helm chart).
    "envoy-ai-gateway": {
        "chart": "oci://docker.io/envoyproxy/ai-gateway-helm",
        "version": "v0.6.0",
        "repo": "",  # OCI — no repo add needed
    },
    # llm-d-router — llm-d's router with PRECISE (KV-event-driven) prefix-cache-aware
    # routing. The PRIMARY release below is llm-d-router's own gateway chart (EPP +
    # InferencePool), fronted by AGENTGATEWAY (its own control plane + `agentgateway`
    # GatewayClass) — NOT Envoy AI Gateway; llm-d-router shares no gateway infra with
    # envoy-ai-gateway. Version pairing per llm-d/llm-d v0.10.0 guides/env.sh.
    "llm-d-router": {
        "chart": "oci://ghcr.io/llm-d/charts/llm-d-router-gateway",
        "version": "v0.11.0",
        "repo": "",  # OCI — no repo add needed
    },
    # f5-bnk-epp — BNK 2.4's F5 Endpoint Picker on an existing BNK Gateway: F5EPP +
    # InferencePool + an HTTPRoute of its own hostname (proxy_deploy_service._deploy_f5_epp).
    "f5-bnk-epp": {"chart": "", "version": ""},
}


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

        target = BenchmarkTarget(**data)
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

        for key, value in data.items():
            if value is not None:
                setattr(target, key, value)

        target.updated_at = datetime.now(UTC)
        self.db.flush()
        return target

    def delete_target(self, target_id: int) -> None:
        """Delete a benchmark target after best-effort cluster proxy cleanup."""
        target = self.get_target(target_id, with_details=True)
        for deploy in list(target.proxy_deployments or []):
            if deploy.status in (ProxyDeploymentStatus.READY, ProxyDeploymentStatus.DEPLOYING):
                try:
                    from services.proxy_deploy_service import ProxyDeployService

                    ProxyDeployService(self.db).undeploy(deploy.id)
                except Exception as exc:
                    logger.warning(
                        "Best-effort undeploy of proxy %d during target %d delete failed: %s",
                        deploy.id,
                        target_id,
                        exc,
                    )
        self.db.delete(target)
        self.db.flush()
        logger.info("Deleted benchmark target: id=%d name=%s", target_id, target.name)

    def validate_target(self, target_id: int, *, agent_probe_fn: Any = None) -> BenchmarkTarget:
        """Test connectivity to the target's LLM endpoint (preferring connected agent perspective)."""
        import socket
        from urllib.parse import urlparse

        import requests as http_requests

        from schemas.benchmarks import validate_benchmark_target_url

        target = self.get_target(target_id)
        now = datetime.now(UTC)
        target.last_validated = now

        probe_url = (target.llm_base_url or "").rstrip("/")
        try:
            validate_benchmark_target_url(probe_url)
        except ValueError as exc:
            target.status = BenchmarkTargetStatus.ERROR
            target.validation_msg = f"Validation blocked: {exc}"
            target.updated_at = now
            self.db.flush()
            return target

        parsed = urlparse(probe_url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)

        http_ok = False
        http_msg = ""

        # --- Layer 0: Connected Benchmark Agent probe (authoritative in-cluster/VPC perspective) ---
        if callable(agent_probe_fn):
            try:
                probe_res = agent_probe_fn(target, probe_url)
                if isinstance(probe_res, dict) and probe_res.get("ok"):
                    http_ok = True
                    http_msg = f"Agent probe OK ({probe_res.get('detail') or probe_res.get('status_code')})"
            except Exception as exc:
                logger.debug("Agent probe skipped for target %d: %s", target_id, exc)

        # --- Layer 1: HTTP probe from Forge (only when Layer 0 did not already validate) ---
        if not http_ok:
            for probe_path in ["/v1/models", "/health", "/healthz", "/"]:
                try:
                    resp = http_requests.get(
                        f"{probe_url}{probe_path}",
                        timeout=6,
                        verify=False,  # Internal K8s services / BNK VIPs often use self-signed certs
                    )
                    if resp.status_code < 500:
                        http_ok = True
                        http_msg = f"HTTP {resp.status_code} on {probe_path}"
                        break
                except http_requests.ConnectionError:
                    http_msg = f"Connection refused on {probe_path}"
                except http_requests.Timeout:
                    http_msg = f"Timeout on {probe_path}"
                except Exception as e:
                    http_msg = f"Error on {probe_path}: {type(e).__name__}"

        # --- Layer 2: TCP fallback if HTTP failed ---
        if not http_ok:
            try:
                sock = socket.create_connection((host, port), timeout=4)
                sock.close()
                http_ok = True
                http_msg = f"TCP connect OK to {host}:{port} (HTTP probes failed: {http_msg})"
            except (TimeoutError, OSError) as e:
                http_msg = f"Unreachable — TCP connect to {host}:{port} failed: {e}"

        # --- Layer 3: Kubernetes Service / Pod check fallback ---
        # Only for URLs that name a Service in llm_namespace (svc, svc.ns, svc.ns.svc...);
        # an external hostname's first label is not a Service reference.
        svc_name = host.split(".")[0]
        svc_ns = target.llm_namespace or "default"
        in_cluster_host = host in {
            svc_name, f"{svc_name}.{svc_ns}", f"{svc_name}.{svc_ns}.svc", f"{svc_name}.{svc_ns}.svc.cluster.local",
        }
        if not http_ok and target.cluster_id and in_cluster_host:
            try:
                from kubernetes import client as k8s_client

                from services.kubernetes import KubernetesService

                k8s = KubernetesService(self.db)
                api_client = k8s.load_kubeconfig(target.cluster)
                core = k8s_client.CoreV1Api(api_client)

                svc = core.read_namespaced_service(name=svc_name, namespace=svc_ns, _request_timeout=10)
                selector = svc.spec.selector
                if port not in [p.port for p in (svc.spec.ports or [])]:
                    http_msg = f"K8s Service '{svc_name}.{svc_ns}' found but does not expose port {port}"
                elif selector:
                    label_selector = ",".join(f"{k}={v}" for k, v in selector.items())
                    pods = core.list_namespaced_pod(svc_ns, label_selector=label_selector, _request_timeout=10)
                    ready_pods = [
                        p for p in (pods.items or [])
                        if any(c.type == "Ready" and c.status == "True" for c in (p.status.conditions or []))
                    ]
                    if ready_pods:
                        http_ok = True
                        http_msg = f"K8s Service '{svc_name}.{svc_ns}' healthy ({len(ready_pods)} ready pod(s))"
                    else:
                        http_msg = f"K8s Service '{svc_name}.{svc_ns}' found but 0 ready pods"
                else:
                    # Selectorless Service: healthy only if its Endpoints carry ready addresses.
                    eps = core.read_namespaced_endpoints(name=svc_name, namespace=svc_ns, _request_timeout=10)
                    if any(s.addresses for s in (eps.subsets or [])):
                        http_ok = True
                        http_msg = f"K8s Service '{svc_name}.{svc_ns}' has ready endpoints"
                    else:
                        http_msg = f"K8s Service '{svc_name}.{svc_ns}' found but has no ready endpoints"
            except Exception as k8s_err:
                logger.debug("K8s validation fallback failed for target %d: %s", target_id, k8s_err)

        if http_ok:
            target.status = BenchmarkTargetStatus.ACTIVE
            target.validation_msg = f"Validated: {http_msg}"
            logger.info("Benchmark target %d validated: %s", target_id, http_msg)
        else:
            target.status = BenchmarkTargetStatus.ERROR
            target.validation_msg = f"Validation failed: {http_msg}"
            logger.warning("Benchmark target %d validation failed: %s", target_id, http_msg)

        target.updated_at = now
        self.db.flush()
        return target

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

        # Get default chart info
        defaults = DEFAULT_HELM_CHARTS.get(proxy_type, {})

        deploy = ProxyDeployment(
            target_id=target_id,
            proxy_type=proxy_type,
            helm_release=data.get("helm_release") or _safe_release_name(proxy_type, target.name),
            helm_chart=data.get("helm_chart") or defaults.get("chart"),
            helm_version=data.get("helm_version") or defaults.get("version"),
            helm_values=data.get("helm_values"),
            status=ProxyDeploymentStatus.PENDING,
        )
        self.db.add(deploy)
        self.db.flush()
        logger.info(
            "Created proxy deployment: id=%d target=%s proxy=%s chart=%s",
            deploy.id, target.name, proxy_type, deploy.helm_chart,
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
