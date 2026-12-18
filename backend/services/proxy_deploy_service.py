"""
Proxy Deploy Service — Helm-based deployment of reverse proxies.

Phase 4c: Deploys envoy, nginx, haproxy, or f5-bnk proxies to a K8s
cluster via Helm, using the target's LLM endpoint as the upstream.

Each proxy type has a values template that wires:
  proxy listen port  →  target LLM endpoint (base_url + llm_endpoint)

The service is called from Celery tasks for async deployment.
"""

import hashlib
import ipaddress
import json
import logging
import os
import re
import subprocess
import time
from datetime import UTC, datetime
from typing import Any, NamedTuple
from urllib.parse import urlparse

import yaml
from kubernetes import client as k8s_client
from kubernetes.client.rest import ApiException
from sqlalchemy.orm import Session

from core.errors import BadRequestError, NotFoundError, ReleaseNotFoundError
from models.benchmark import BenchmarkTarget, ProxyDeployment
from models.enums import ProxyDeploymentStatus
from services.cluster_utils import kubeconfig_for_cluster
from services.entity_lock import EntityLock, set_locked_entity_fields
from services.helm_service import HelmService
from services.kubernetes_service import KubernetesService
from services.proxy_discovery_service import _get_node_ip, _resolve_external_url
from utils.security import validate_cli_arg

logger = logging.getLogger(__name__)

# K8s label values cap at 63 chars.  The envoy gateway-helm chart (our
# longest-suffixed default) appends `-gateway-helm-certgen` (21 chars) to
# the release name when it generates the cert-gen Job's pod labels.
# 63 - 21 = 42 is the safe ceiling for most charts. ingress-nginx is longer:
# it names resources `<release>-ingress-nginx-controller-admission` (35 chars
# after the release), so its ceiling is 63 - 35 = 28.
MAX_RELEASE_NAME_LEN = 42
MAX_RELEASE_NAME_LEN_BY_TYPE: dict[str, int] = {"nginx": 28}


def _safe_release_name(proxy_type: str, target_name: str) -> str:
    """Build a Helm release name short enough for chart-derived k8s labels.

    Auto-discovered targets routinely have names like
    `vllm-agg-router-frontend-dynamo-system` (38 chars) which combined with
    the `perf-{proxy_type}-` prefix and the envoy chart's certgen suffix
    overflow the 63-char k8s label limit.

    Truncate deterministically and append a 6-char hash so different
    long names don't collide and re-deploys of the same target stay idempotent.
    """
    candidate = f"perf-{proxy_type}-{target_name}"
    max_len = MAX_RELEASE_NAME_LEN_BY_TYPE.get(proxy_type, MAX_RELEASE_NAME_LEN)
    if len(candidate) <= max_len:
        return candidate
    digest = hashlib.sha256(candidate.encode()).hexdigest()[:6]
    prefix = candidate[: max_len - 7].rstrip("-")
    return f"{prefix}-{digest}"

# ---------------------------------------------------------------------------
# Default Helm chart references per proxy type
# Verified against official docs as of 2026-03-13.
# ---------------------------------------------------------------------------

DEFAULT_CHARTS: dict[str, dict[str, str]] = {
    "envoy": {
        "chart": "oci://docker.io/envoyproxy/gateway-helm",
        "version": "v1.7.1",
    },
    "nginx": {
        "chart": "ingress-nginx/ingress-nginx",
        "version": "4.15.0",
    },
    "haproxy": {
        "chart": "haproxytech/haproxy",
        "version": "1.28.0",
    },
    # F5 BNK uses Gateway API CRDs — no single chart to deploy.
    "f5-bnk": {
        "chart": "",
        "version": "",
    },
    # Envoy AI Gateway — primary release is the AI Gateway controller. The base
    # Envoy Gateway + AI Gateway CRD releases are deployed first (see AUX_CHARTS).
    "envoy-ai-gateway": {
        "chart": "oci://docker.io/envoyproxy/ai-gateway-helm",
        "version": "v0.6.0",
    },
}

# Classic (non-OCI) Helm repos the default charts come from. A first-time Forge
# has none configured, so deploys add the repo before installing (OCI charts
# need no repo). Mirrors the repo URLs in benchmark_target_service.DEFAULT_HELM_CHARTS.
HELM_REPO_URLS: dict[str, str] = {
    "ingress-nginx": "https://kubernetes.github.io/ingress-nginx",
    "haproxytech": "https://haproxytech.github.io/helm-charts",
}

# ---------------------------------------------------------------------------
# Auxiliary chart / version pins for multi-step proxy installs.
# Verified against:
#   ~/go/src/ai-gateway @ v0.6.0 — site/versioned_docs/version-0.6/_vars.json
#     (aigwVersion=0.6.0, egVersion=1.7.0), manifests/charts/{ai-gateway-crds-helm,
#     ai-gateway-helm}, manifests/envoy-gateway-values.yaml,
#     examples/inference-pool/{envoy-gateway-values-addon.yaml,base.yaml}.
#   ~/go/src/gateway-api-inference-extension — config/charts/inferencepool/values.yaml,
#     config/charts/epplib/templates/_config.yaml (prefix-cache-scorer default).
# ---------------------------------------------------------------------------

# Envoy Gateway base chart (shared dependency of both AI-Gateway and GAIE flows).
ENVOY_GATEWAY_CHART = "oci://docker.io/envoyproxy/gateway-helm"
ENVOY_GATEWAY_VERSION = "v1.7.0"
ENVOY_GATEWAY_NAMESPACE = "envoy-gateway-system"
ENVOY_GATEWAY_RELEASE = "eg"

# Envoy AI Gateway CRDs + controller.
AI_GATEWAY_CRDS_CHART = "oci://docker.io/envoyproxy/ai-gateway-crds-helm"
AI_GATEWAY_CRDS_VERSION = "v0.6.0"
AI_GATEWAY_CRDS_RELEASE = "aieg-crd"
AI_GATEWAY_CONTROLLER_CHART = "oci://docker.io/envoyproxy/ai-gateway-helm"
# Controller chart version — pinned INDEPENDENTLY of the CRDs version so the two
# can't silently diverge. Defaults to the same v0.6.0 line as the CRDs but is its
# own env-overridable constant; never silently falls back to AI_GATEWAY_CRDS_VERSION.
AI_GATEWAY_CONTROLLER_VERSION = os.environ.get("AI_GATEWAY_CONTROLLER_VERSION", "v0.6.0")
AI_GATEWAY_NAMESPACE = "envoy-ai-gateway-system"
AI_GATEWAY_CONTROLLER_DEPLOYMENT = "ai-gateway-controller"
# The controller is a CLUSTER-WIDE SINGLETON, not per-target. Fixed release name
# so repeat deploys reuse (and never collide with) the one control plane. Matches
# the conventional upstream release name.
AI_GATEWAY_CONTROLLER_RELEASE = "aieg"

# GIE (Gateway API Inference Extension) CRD release manifest. Applied via kubectl
# so the per-target InferencePool/InferenceObjective CRs validate.
# v1.0.1 matches the EPP image referenced in the ai-gateway inference-pool example
# (examples/inference-pool/base.yaml: registry.k8s.io/.../epp:v1.0.1).
# Pinned to v1.5.0 to match what F5 BNK's f5-epp (built against GIE v1.5.0) installs
# on the shared cluster — applying an OLDER version with --force-conflicts would
# downgrade the cluster-scoped InferencePool CRD and crashloop f5-epp. Env-overridable.
GIE_CRD_VERSION = os.environ.get("GIE_CRD_VERSION", "v1.5.0")

# NETWORK / AIR-GAP DEPENDENCY: the default source is a live, version-pinned
# (not digest-pinned) GitHub release URL fetched server-side at deploy time. This
# hard-fails in air-gapped clusters and can fight operator-managed CRDs when
# re-applied with --force-conflicts. Override GIE_CRD_MANIFEST_SOURCE with either
# a different URL or a local file path (anything kubectl apply -f accepts) to
# point at a mirror / vendored copy and remove the egress dependency.
GIE_CRD_MANIFEST_SOURCE = os.environ.get(
    "GIE_CRD_MANIFEST_SOURCE",
    "https://github.com/kubernetes-sigs/gateway-api-inference-extension"
    f"/releases/download/{GIE_CRD_VERSION}/manifests.yaml",
)
# Backwards-compatible alias; prefer GIE_CRD_MANIFEST_SOURCE.
GIE_CRD_MANIFEST_URL = GIE_CRD_MANIFEST_SOURCE

# GAIE Endpoint Picker (EPP) — the per-target data plane behind the AI Gateway.
# Image pinned to the same v1.5.0 line as GIE_CRD_VERSION (env-overridable).
GIE_EPP_IMAGE = os.environ.get("GIE_EPP_IMAGE", "registry.k8s.io/gateway-api-inference-extension/epp:v1.5.0")
EPP_GRPC_PORT = 9002
EPP_HEALTH_PORT = 9003

# CPU-only KV-cache-aware GPU simulator defaults (v4.11.0):
#   1. "llm-d-sim" (default): ghcr.io/llm-d/llm-d-inference-sim:v1.1.0 (native ZMQ KV events)
#   2. "nvidia-dynamo-mocker": nvcr.io/nvidia/ai-dynamo/dynamo-planner:1.7.1 (no leading 'v')
DEFAULT_LLM_D_SIM_IMAGE = os.environ.get("LLM_D_SIM_IMAGE", "ghcr.io/llm-d/llm-d-inference-sim:v1.1.0")
DEFAULT_NVIDIA_DYNAMO_MOCKER_IMAGE = os.environ.get(
    "NVIDIA_DYNAMO_MOCKER_IMAGE", "nvcr.io/nvidia/ai-dynamo/dynamo-planner:1.7.1"
)
DYNAMO_MOCKER_IMAGE_NAME = "dynamo-planner"
SIMULATOR_NAMESPACE = "forge-benchmarks"
SIMULATOR_DEPLOYMENT = "forge-vllm-sim"
SIMULATOR_SERVICE = "forge-vllm-sim"

# ---------------------------------------------------------------------------
# llm-d-router — llm-d's router (llm-d/llm-d-router) with PRECISE (KV-event-driven)
# prefix-cache-aware routing, per its deploy/config/epp-precise-prefix-cache-config.yaml.
#
# Data plane: llm-d-router's own gateway chart renders the EPP + InferencePool
# (provider none), fronted by AGENTGATEWAY (_build_agentgateway_manifest) — NOT Envoy
# AI Gateway. llm-d-router shares zero gateway infra with envoy-ai-gateway: it installs
# its own agentgateway control plane (see AGENTGATEWAY_* below) and routes via the
# `agentgateway` GatewayClass directly to the InferencePool backend.
#
# What the EPP needs from the model server (read from the target pods at deploy time):
#   * tokens: vLLM's /v1/chat/completions/render endpoint. When the target doesn't
#     serve it, the EPP falls back to llm-d's estimate tokenizer (precise scoring
#     then degrades toward load-aware).
#   * KV-cache events over ZMQ. vLLM (`--kv-events-config`) listens per pod and the
#     EPP connects to each pod (awsbnkctl's llm-d simulator pods do the same through
#     a relay sidecar).
# ---------------------------------------------------------------------------
LLM_D_ROUTER_CHART = "oci://ghcr.io/llm-d/charts/llm-d-router-gateway"
LLM_D_ROUTER_VERSION = os.environ.get("LLM_D_ROUTER_VERSION", "v0.11.0")
# Charts earlier Forge versions stored on llm-d-router rows; deploys move them to LLM_D_ROUTER_CHART.
_LEGACY_LLM_D_ROUTER_CHARTS = frozenset({
    "oci://registry.k8s.io/gateway-api-inference-extension/charts/inferencepool",
})
# EPP resources: the chart default (8 CPU / 8Gi request) does not fit typical benchmark nodes.
LLM_D_ROUTER_EPP_RESOURCES = {"requests": {"cpu": "1", "memory": "1Gi"}, "limits": {"memory": "4Gi"}}
# Default base ZMQ port vLLM publishes KV-cache events on — used only when
# discovery from the target's model-server pods finds nothing.
LLM_D_ROUTER_DEFAULT_KV_EVENTS_PORT = int(
    os.environ.get("LLM_D_ROUTER_KV_EVENTS_PORT", "5557")
)
# KV-cache block size the prefix-cache token processor hashes on; matches vLLM's
# `--block-size=64` in the llm-d guide so cache-block boundaries line up.
LLM_D_ROUTER_KV_BLOCK_SIZE = 64
# Image name of the llm-d inference simulator (ghcr.io/llm-d/llm-d-inference-sim).
LLM_D_SIM_IMAGE_NAME = "llm-d-inference-sim"
# Port the F5 EPP subscribes to on every pod for KV-cache events (replay on the next port).
F5_EPP_KV_EVENTS_PORT = 20080

# ---------------------------------------------------------------------------
# agentgateway — the inference gateway for llm-d-router (NOT Envoy AI Gateway).
# Verified against ~/rust/src/agentgateway: GatewayClass "agentgateway"
# (controllerName agentgateway.dev/agentgateway), control plane = agentgateway-crds +
# agentgateway charts with the GIE inference extension enabled.
#
# The data-plane Gateway Service defaults to LoadBalancer (controller/pkg/helm/
# agentgateway/templates/service.yaml); on LB-less clusters that stays pending and the
# Gateway never gets an address. We override it to ClusterIP via AgentgatewayParameters
# (spec.service.spec.type) referenced from Gateway.spec.infrastructure.parametersRef —
# the controller then reports the ClusterIP as the Gateway address.
#
# IMPORTANT (BNK coexistence): we deliberately do NOT apply core Gateway API CRDs. They
# are cluster-scoped and shared with F5 BNK, which is pinned to the installed version;
# agentgateway works against the existing Gateway API v1 (parametersRef + HTTPRoute
# timeouts are present in the installed schema). Only the isolated `agentgateway.dev`
# CRD group is installed.
# ---------------------------------------------------------------------------
AGENTGATEWAY_CRDS_CHART = "oci://cr.agentgateway.dev/charts/agentgateway-crds"
AGENTGATEWAY_CHART = "oci://cr.agentgateway.dev/charts/agentgateway"
AGENTGATEWAY_VERSION = os.environ.get("AGENTGATEWAY_VERSION", "v1.2.1")
AGENTGATEWAY_NAMESPACE = "agentgateway-system"
AGENTGATEWAY_CRDS_RELEASE = "agentgateway-crds"
AGENTGATEWAY_RELEASE = "agentgateway"
AGENTGATEWAY_CLASS_NAME = "agentgateway"
AGENTGATEWAY_PARAMS_GROUP = "agentgateway.dev"
AGENTGATEWAY_PARAMS_KIND = "AgentgatewayParameters"
AGENTGATEWAY_PARAMS_API_VERSION = "agentgateway.dev/v1alpha1"

# Proxy types whose install needs multiple ordered Helm/kubectl steps.
_MULTI_STEP_PROXY_TYPES = frozenset({"envoy-ai-gateway", "llm-d-router"})


class TargetRouting(NamedTuple):
    """What the target's Service and pods say about routing to them (see _discover_target_routing)."""

    match_labels: dict[str, str]
    kv_port: int | None = None
    hf_model: str | None = None
    pod_port: int | None = None
    served_model: str | None = None
    simulator: bool = False

# Default proxy listen port inside the cluster (NodePort will be different)
PROXY_LISTEN_PORT = 10080

# Fixed NodePorts for benchmark proxies, so the cluster firewall opens exactly
# these to the load generator (awsbnkctl jumphost) instead of the whole
# NodePort range (clear of BNK's own fixed NodePorts, e.g. f5-spk-cwc on
# 30881). Keep in sync with awsbnkctl bnkconst.BenchmarkProxyNodePorts.
PROXY_NODE_PORTS: dict[str, int] = {
    "haproxy": 30890,
    "nginx": 30891,
    "envoy": 30892,
    "envoy-ai-gateway": 30893,
    "llm-d-router": 30894,
}


class ProxyDeployService:
    """Deploy / undeploy reverse-proxy Helm releases for benchmark targets."""

    def __init__(self, db: Session):
        self.db = db
        self.helm = HelmService(db)

    # ------------------------------------------------------------------
    # Public API (called by Celery tasks)
    # ------------------------------------------------------------------

    def deploy(
        self,
        proxy_id: int,
        *,
        lock: EntityLock | None = None,
        on_status: Any = None,
    ) -> ProxyDeployment:
        """Deploy a proxy via Helm install/upgrade.

        Args:
            proxy_id: ProxyDeployment row ID.
            lock: EntityLock held by the Celery task entrypoint. When provided
                all status writes go through set_locked_entity_fields (fence-
                protected). When None (legacy callers / tests without a lock)
                writes fall back to plain ORM + commit.
            on_status: Optional callback ``(msg: str) -> None`` for streaming output.

        Returns:
            Updated ProxyDeployment row.

        Raises:
            NotFoundError: If proxy_id doesn't exist.
            BadRequestError: If target has no cluster_id.
            RuntimeError: If Helm install fails.
        """
        deploy = self._get_deploy(proxy_id)
        target = self._get_target(deploy.target_id)
        cluster = self._get_cluster(target.cluster_id)

        self._emit(on_status, f"Starting deploy: {deploy.proxy_type} → target '{target.name}'")

        # Mark deploying
        self._write(deploy, lock, status=ProxyDeploymentStatus.DEPLOYING, status_message="Helm install in progress")

        if deploy.proxy_type == "f5-bnk-epp":
            return self._deploy_f5_epp(deploy, target, cluster, lock, on_status)

        # Multi-step proxy types (base + CRDs + controller / EPP) own their own
        # orchestration; the single-install path below doesn't fit them.
        if deploy.proxy_type in _MULTI_STEP_PROXY_TYPES:
            return self._deploy_multi_step(deploy, target, cluster, lock, on_status)

        try:
            values = self._build_values(deploy, target)
            chart = deploy.helm_chart or DEFAULT_CHARTS.get(deploy.proxy_type, {}).get("chart", "")
            version = deploy.helm_version or DEFAULT_CHARTS.get(deploy.proxy_type, {}).get("version")
            namespace = target.proxy_namespace or "perf-proxies"
            release = deploy.helm_release or _safe_release_name(deploy.proxy_type, target.name)

            # H4: Persist the release name BEFORE install so undeploy can always
            # find and clean leaked resources (envoy also applies Gateway/HTTPRoute
            # post-install that would otherwise orphan on a mid-deploy failure).
            self._write(deploy, lock, helm_release=release)

            self._emit(on_status, f"Helm install: release={release} chart={chart} ns={namespace}")

            self._install_with_repo(
                on_status,
                cluster_id=target.cluster_id,
                release_name=release,
                chart=chart,
                namespace=namespace,
                values=values,
                version=version,
                create_namespace=True,
                wait=True,
                timeout="5m",
                context=cluster.context,
                disable_openapi_validation=True,
            )

            # Per-proxy post-install: apply data-plane resources Helm doesn't
            # generate (envoy gateway-helm only ships the controller; we need
            # GatewayClass + Gateway + HTTPRoute to actually serve traffic).
            if deploy.proxy_type == "envoy":
                proxy_url, external_url = self._post_install_envoy(
                    deploy, target, release, namespace, on_status,
                )
            else:
                proxy_url = f"http://{release}.{namespace}:{PROXY_LISTEN_PORT}"
                external_url = self._resolve_service_external_url(
                    cluster, release, namespace, on_status,
                )

            self._write(
                deploy,
                lock,
                proxy_url=proxy_url,
                external_url=external_url,
                helm_release=release,
                helm_values=values,
                status=ProxyDeploymentStatus.READY,
                status_message="Deployed successfully",
                deployed_at=datetime.now(UTC),
            )

            self._emit(on_status, f"Deploy complete: {proxy_url}")
            return deploy

        except ValueError as exc:
            # User-level error (chart not found, release name conflict)
            self._write(
                deploy, lock,
                status=ProxyDeploymentStatus.FAILED,
                status_message=f"Helm install error: {exc}",
            )
            self._emit(on_status, f"Deploy FAILED (user error): {exc}")
            raise
        except Exception as exc:
            self._write(
                deploy, lock,
                status=ProxyDeploymentStatus.FAILED,
                status_message=f"Helm install error: {exc}",
            )
            self._emit(on_status, f"Deploy FAILED: {exc}")
            raise

    def undeploy(
        self,
        proxy_id: int,
        *,
        lock: EntityLock | None = None,
        on_status: Any = None,
    ) -> ProxyDeployment:
        """Undeploy a proxy via Helm uninstall.

        Args:
            proxy_id: ProxyDeployment row ID.
            lock: EntityLock held by the Celery task entrypoint.
            on_status: Optional callback for streaming output.

        Returns:
            Updated ProxyDeployment row.
        """
        deploy = self._get_deploy(proxy_id)
        target = self._get_target(deploy.target_id)
        cluster = self._get_cluster(target.cluster_id)

        if deploy.proxy_type == "f5-bnk-epp":
            return self._undeploy_f5_epp(deploy, target, cluster, lock, on_status)

        # Multi-step proxy types own their own teardown (aux releases + namespaces).
        if deploy.proxy_type in _MULTI_STEP_PROXY_TYPES:
            return self._undeploy_multi_step(deploy, target, cluster, lock, on_status)

        release = deploy.helm_release
        if not release:
            self._write(
                deploy, lock,
                status=ProxyDeploymentStatus.UNINSTALLED,
                status_message="No Helm release to uninstall",
            )
            return deploy

        self._emit(on_status, f"Uninstalling: release={release}")

        self._write(deploy, lock, status=ProxyDeploymentStatus.UNINSTALLING, status_message="Helm uninstall in progress")

        try:
            namespace = target.proxy_namespace or "perf-proxies"

            # Tear down envoy data-plane resources before helm uninstall so
            # the controller can drain in-flight reconciles cleanly.
            if deploy.proxy_type == "envoy":
                self._pre_uninstall_envoy(
                    deploy, target, release, namespace, on_status,
                )

            self._uninstall_release(
                cluster_id=target.cluster_id,
                release_name=release,
                namespace=namespace,
                wait=True,
                timeout="5m",
                context=cluster.context,
            )

            self._write(
                deploy,
                lock,
                status=ProxyDeploymentStatus.UNINSTALLED,
                status_message="Uninstalled successfully",
                proxy_url=None,
                external_url=None,
                deployed_at=None,
            )

            self._emit(on_status, "Uninstall complete")
            return deploy

        except Exception as exc:
            self._write(
                deploy, lock,
                status=ProxyDeploymentStatus.FAILED,
                status_message=f"Helm uninstall error: {exc}",
            )
            self._emit(on_status, f"Uninstall FAILED: {exc}")
            raise

    def _install_with_repo(self, on_status: Any, **install_kwargs: Any) -> None:
        """``helm.install_chart`` with the chart's repo added first when missing.

        A first-time Forge has no Helm repos configured; a stale local index
        lacks newly pinned versions, so a "chart not found" refreshes the repos
        once and retries.
        """
        chart = install_kwargs.get("chart") or ""
        repo = chart.split("/", 1)[0] if "/" in chart and not chart.startswith("oci://") else None
        if repo and repo not in {r.get("name") for r in self.helm.list_repositories()}:
            url = HELM_REPO_URLS.get(repo)
            if not url:
                raise ValueError(
                    f"Helm repo '{repo}' for chart '{chart}' is not configured and has no known URL; "
                    f"add it under Helm repositories",
                )
            self._emit(on_status, f"Adding Helm repo {repo} ({url})")
            self.helm.add_repository(repo, url)
        try:
            self.helm.install_chart(**install_kwargs)
        except ValueError as exc:
            if not repo or "Chart not found" not in str(exc):
                raise
            self._emit(on_status, f"Chart {chart} not in the local index; refreshing Helm repos and retrying")
            self.helm.update_repositories()
            self.helm.install_chart(**install_kwargs)

    def _uninstall_release(self, **kwargs: Any) -> None:
        """``helm uninstall`` that treats an already-removed release as uninstalled.

        A retried undeploy (e.g. after a later step failed) must not fail on it.
        """
        try:
            self.helm.uninstall_release(**kwargs)
        except RuntimeError as exc:
            if "release: not found" not in str(exc):
                raise

    def _node_port_urls(
        self, cluster: Any, node_port: int, on_status: Any = None,
    ) -> tuple[str | None, str | None]:
        """``(in_cluster_url, external_url)`` of the Service holding a fixed NodePort.

        Gateway-API proxies (Envoy, AI Gateway, agentgateway) create their
        data-plane Service through their controller, in its own namespace, so it
        is found by the pinned NodePort rather than by Helm release name. The
        in-cluster URL is the Service DNS name: for a NodePort Service the
        Gateway status reports node IPs (often public), not a usable address.
        """
        try:
            api_client = KubernetesService(self.db).load_kubeconfig(cluster)
            core_v1 = k8s_client.CoreV1Api(api_client)
            for _ in range(12):
                svcs = core_v1.list_service_for_all_namespaces(_request_timeout=10).items or []
                for s in svcs:
                    port = next((p for p in (s.spec.ports or []) if p.node_port == node_port), None)
                    if port is None:
                        continue
                    in_cluster = f"http://{s.metadata.name}.{s.metadata.namespace}:{port.port}"
                    node_ip = _get_node_ip(core_v1)
                    return in_cluster, (f"http://{node_ip}:{node_port}" if node_ip else None)
                time.sleep(5)
            self._emit(on_status, f"No Service holds NodePort {node_port}; no external URL")
        except Exception as exc:
            self._emit(on_status, f"Could not resolve the NodePort {node_port} URL: {exc}")
        return None, None

    def _resolve_service_external_url(
        self,
        cluster: Any,
        release: str,
        namespace: str,
        on_status: Any = None,
    ) -> str | None:
        """Resolve a routable external URL (NodePort or LoadBalancer) for a deployed proxy service."""
        try:
            k8s_svc = KubernetesService(self.db)
            api_client = k8s_svc.load_kubeconfig(cluster)
            core_v1 = k8s_client.CoreV1Api(api_client)

            # Look up the service by exact name, else by the Helm release label
            # (a name substring match would pick up another release's service).
            svc = None
            try:
                svc = core_v1.read_namespaced_service(name=release, namespace=namespace, _request_timeout=10)
            except ApiException:
                pass

            if not svc:
                svcs = core_v1.list_namespaced_service(
                    namespace=namespace,
                    label_selector=f"app.kubernetes.io/instance={release}",
                    _request_timeout=10,
                )
                items = svcs.items or []
                # Prefer an externally exposed service (e.g. the ingress-nginx
                # controller over its ClusterIP admission webhook).
                exposed = [i for i in items if i.spec.type in ("NodePort", "LoadBalancer")]
                svc = (exposed or items or [None])[0]

            if not svc:
                self._emit(on_status, f"Could not find K8s Service for release '{release}' to resolve external URL")
                return None

            ports = svc.spec.ports or []
            if not ports:
                return None

            # The proxy listener port first (NGINX proxies a TCP stream on it next
            # to its unused http/https ports), then http/proxy/web names or port 80.
            chosen_port = next((p for p in ports if p.port == PROXY_LISTEN_PORT), None)
            if chosen_port is None:
                chosen_port = next(
                    (p for p in ports if (p.name or "").lower() in ("http", "proxy", "web") or p.port == 80),
                    ports[0],
                )

            ext_url = _resolve_external_url(core_v1, svc, chosen_port)
            if ext_url:
                self._emit(on_status, f"Resolved external URL: {ext_url}")
            return ext_url

        except Exception as exc:
            logger.warning("Failed to resolve external URL for service %s/%s: %s", namespace, release, exc)
            self._emit(on_status, f"Warning: failed to resolve external URL: {exc}")
            return None

    # ------------------------------------------------------------------
    # Envoy Gateway data-plane resources (Helm chart only ships controller)
    # ------------------------------------------------------------------

    def _post_install_envoy(
        self,
        deploy: ProxyDeployment,
        target: BenchmarkTarget,
        release: str,
        namespace: str,
        on_status: Any,
    ) -> tuple[str, str | None]:
        """Apply GatewayClass + Gateway + HTTPRoute, return reachable URLs.

        Returns:
            ``(proxy_url, external_url)``:
            - ``proxy_url``: URL of the Envoy data-plane Service address,
              suitable for in-cluster benchmarking.
            - ``external_url``: same address as a full ``http://`` URL when the
              target opts into ``tags["proxy_expose"] == "internal-nlb"`` (the
              address is then the externally/jumphost-reachable internal-NLB
              hostname); ``None`` for the default ClusterIP path, which is not
              reachable outside the cluster. The benchmark resolves its
              front-end endpoint from ``external_url`` and fail-closes when it
              is null, so this must be populated for the internal-NLB case.
        """
        cluster = self._get_cluster(target.cluster_id)
        manifest = _build_envoy_dataplane_manifest(release, namespace, target)
        self._emit(on_status, f"Applying Gateway API resources for envoy release {release}")

        # Internal NLBs on AWS take 2-4 minutes to provision; use a longer timeout
        # for that path.  Keep 120s for the default ClusterIP path (materializes in
        # seconds) so non-AWS deploys are not penalised.
        target_tags = target.tags if isinstance(target.tags, dict) else {}
        if target_tags.get("proxy_expose") == "internal-nlb":
            gateway_timeout_sec = 360
        else:
            gateway_timeout_sec = 120

        with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
            _kubectl_apply(kubeconfig_path, manifest, context=cluster.context)
            address = _wait_for_gateway_address(
                kubeconfig_path, namespace, release, timeout_sec=gateway_timeout_sec,
                context=cluster.context,
            )

        if not address:
            raise RuntimeError(
                f"Envoy Gateway '{release}' programmed but no data-plane "
                f"address materialized within {gateway_timeout_sec}s",
            )
        proxy_url = f"http://{address}:{PROXY_LISTEN_PORT}"
        self._emit(on_status, f"Envoy data-plane reachable at {proxy_url}")

        # external_url is the externally/jumphost-reachable front-end the
        # benchmark drives load through: the NLB hostname for internal-nlb, a
        # node IP on the fixed NodePort by default, none for clusterip (in-cluster
        # only, so the benchmark fail-closes for external agents).
        expose = target_tags.get("proxy_expose")
        if expose == "internal-nlb":
            external_url: str | None = f"http://{address}:{PROXY_LISTEN_PORT}"
        elif expose == "clusterip":
            external_url = None
        else:
            in_cluster_url, external_url = self._node_port_urls(cluster, PROXY_NODE_PORTS["envoy"], on_status)
            proxy_url = in_cluster_url or proxy_url
        return proxy_url, external_url

    def _pre_uninstall_envoy(
        self,
        deploy: ProxyDeployment,
        target: BenchmarkTarget,
        release: str,
        namespace: str,
        on_status: Any,
    ) -> None:
        """Delete Gateway API resources we created for an envoy deploy.

        The GatewayClass is this release's own (see ``_values_envoy``).
        """
        cluster = self._get_cluster(target.cluster_id)
        self._emit(on_status, f"Deleting Gateway API resources for envoy release {release}")
        with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
            _kubectl_delete(
                kubeconfig_path,
                f"httproute/{release}",
                _route_namespace(target),
                ignore_missing=True,
                context=cluster.context,
            )
            _kubectl_delete(
                kubeconfig_path,
                f"gateway/{release}",
                namespace,
                ignore_missing=True,
                context=cluster.context,
            )
            _kubectl_delete(
                kubeconfig_path,
                f"envoyproxy.gateway.envoyproxy.io/{release}",
                namespace,
                ignore_missing=True,
                context=cluster.context,
            )
            _kubectl_delete_cluster_scoped(
                kubeconfig_path, f"gatewayclass/{release}", ignore_missing=True, context=cluster.context,
            )

    # ------------------------------------------------------------------
    # F5 BNK 2.4 Endpoint Picker (f5-bnk-epp)
    # ------------------------------------------------------------------

    def _deploy_f5_epp(
        self, deploy: ProxyDeployment, target: BenchmarkTarget, cluster: Any,
        lock: EntityLock | None, on_status: Any,
    ) -> ProxyDeployment:
        """Route the target through BNK's F5 Endpoint Picker on an existing BNK Gateway.

        Applies, in the target's namespace: F5EPP + InferencePool selecting the target
        pods (+ an InferenceModelRewrite when the served name is an alias of the
        tokenizer's HF repo) and an HTTPRoute with its own hostname on the BNK
        Gateway. The benchmark reaches it on the Gateway VIP with that Host header.
        """
        context = cluster.context
        release = deploy.helm_release or _safe_release_name(deploy.proxy_type, target.name)
        self._write(deploy, lock, helm_release=release)
        pool_namespace = target.llm_namespace or "default"
        try:
            api_client = KubernetesService(self.db).load_kubeconfig(cluster)
            from services.proxy_discovery_service import ProxyDiscoveryService
            scan = ProxyDiscoveryService(self.db)._scan_f5_bnk(api_client, target)
            gateways = [g for g in (scan.details or {}).get("gateways", []) if g.get("vip") and g.get("listeners")]
            gw = next((g for g in gateways if g["name"] == (scan.details or {}).get("matched_gateway")), None) or (gateways or [None])[0]
            if not gw:
                raise RuntimeError("No F5 BNK Gateway with a VIP on this cluster to attach the route to")
            l0 = gw["listeners"][0]
            port = l0.get("port", 80)
            proto = str(l0.get("protocol") or "HTTP").upper()
            scheme = "https" if proto in ("HTTPS", "TLS") else "http"
            routing = self._discover_target_routing(cluster, target, pool_namespace, on_status)
            auto_patch_epp = bool((deploy.helm_values or {}).get("auto_patch_epp_namespaces"))
            pool_api_version = "inference.networking.k8s.io/v1"

            with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
                if _kubectl_get_json(kubeconfig_path, ["get", "crd", "f5-epps.inference.k8s.f5.com"], context=context) is None:
                    raise RuntimeError("F5EPP CRD not installed: the F5 Endpoint Picker needs BNK 2.4")
                cne = ((_kubectl_get_json(kubeconfig_path, ["get", "cneinstances", "-A"], context=context) or {}).get("items") or [None])[0]
                epp_namespaces = list(((cne or {}).get("spec") or {}).get("eppNamespaces") or [])
                if cne and "All" not in epp_namespaces and pool_namespace not in epp_namespaces:
                    if auto_patch_epp:
                        cne_meta = cne.get("metadata") or {}
                        patched_ns = [*epp_namespaces, pool_namespace]
                        patch_doc = json.dumps({"spec": {"eppNamespaces": patched_ns}})
                        subprocess.run(
                            [
                                "kubectl", "--kubeconfig", kubeconfig_path, *_context_args(context),
                                "-n", cne_meta.get("namespace", "f5-cne-system"),
                                "patch", "cneinstance", cne_meta.get("name", ""),
                                "--type=merge", "-p", patch_doc,
                            ],
                            capture_output=True, text=True, timeout=30, check=True,
                        )
                    else:
                        raise RuntimeError(
                            f"CNEInstance eppNamespaces does not include '{pool_namespace}', so BNK runs no F5 EPP there: "
                            "add it (or \"All\") via `bnkctl bnk heal --only epp-namespaces` or pass auto_patch_epp_namespaces=true",
                        )
                if _kubectl_get_json(kubeconfig_path, ["get", "crd", "inferencepools.inference.networking.k8s.io"], context=context) is not None:
                    self._emit(on_status, "[1/3] GIE InferencePool CRD (k8s.io/v1) present — reusing")
                elif _kubectl_get_json(kubeconfig_path, ["get", "crd", "inferencepools.inference.networking.x-k8s.io"], context=context) is not None:
                    pool_api_version = "inference.networking.x-k8s.io/v1alpha1"
                    self._emit(on_status, "[1/3] GIE InferencePool CRD (x-k8s.io/v1alpha1) present — reusing")
                else:
                    self._emit(on_status, f"[1/3] Applying GIE CRDs ({GIE_CRD_VERSION})")
                    _kubectl_apply_url(kubeconfig_path, GIE_CRD_MANIFEST_URL, context=context, force_conflicts=False)
                # The controller puts the CNEInstance registry pull secrets on the EPP pod.
                cne_ns = ((cne or {}).get("metadata") or {}).get("namespace", "f5-cne-system")
                for ref in (((cne or {}).get("spec") or {}).get("registry") or {}).get("imagePullSecrets") or []:
                    _copy_secret_if_absent(kubeconfig_path, ref.get("name", ""), cne_ns, pool_namespace, context=context)
                selector = ",".join(f"{k}={v}" for k, v in routing.match_labels.items())
                pods = _kubectl_get_json(kubeconfig_path, ["-n", pool_namespace, "get", "pods", "-l", selector], context=context)

            model = routing.served_model or target.llm_model
            names = _served_models_from_pods(pods)
            tokenizer = next((n for n in names if "/" in n), None) or (routing.hf_model if "/" in (routing.hf_model or "") else None)
            rewrite = tokenizer if tokenizer and tokenizer in names and model != tokenizer else None
            hostname = f"{release}.forge.local"
            manifest = _build_f5_epp_manifest(
                release, pool_namespace, routing.match_labels, routing.pod_port or _svc_port(target.llm_base_url),
                _block_size_from_pods(pods), tokenizer, model, rewrite, gw["name"], gw["namespace"], hostname,
                pool_api_version=pool_api_version,
            )
            with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
                self._emit(on_status, f"[2/3] Applying F5EPP + InferencePool + HTTPRoute ({hostname}) on Gateway {gw['namespace']}/{gw['name']}")
                _kubectl_apply(kubeconfig_path, manifest, context=context)
                self._emit(on_status, "[3/3] Waiting for the F5 EPP to become Available")
                if not _wait_f5_epp_available(kubeconfig_path, pool_namespace, f"{release}-epp", context=context):
                    raise RuntimeError(f"F5EPP {release}-epp not Available within 5 min (see kubectl get f5-epps -n {pool_namespace})")

            url = f"{scheme}://{gw['vip']}:{port}"
            sim_engine = _simulator_engine_from_pods(pods)
            info: dict[str, Any] = {
                "epp": f"F5 Endpoint Picker (F5EPP {release}-epp, InferencePool {release})",
                "model_server": sim_engine or ("llm-d inference simulator" if routing.simulator else "vLLM"),
                "tokens": (f"F5 tokenizer {tokenizer}" + (f" (requests for {model} rewritten to it)" if rewrite else ""))
                if tokenizer else f"F5 auto-discovery from the model server metrics ({model})",
                "kv_events": _f5_epp_kv_events(routing.kv_port),
                "host_header": hostname,
            }
            if sim_engine:
                info["simulator_engine"] = sim_engine
            if scheme == "https":
                info["tls"] = True
            self._write(
                deploy, lock, proxy_url=url, external_url=url, helm_release=release, routing_info=info,
                status=ProxyDeploymentStatus.READY, status_message="Deployed successfully",
                deployed_at=datetime.now(UTC),
            )
            self._emit(on_status, f"Deploy complete: {url} (Host: {hostname})")
            return deploy
        except Exception as exc:
            self._write(deploy, lock, status=ProxyDeploymentStatus.FAILED, status_message=f"Deploy failed: {exc}")
            self._emit(on_status, f"Deploy failed: {exc}")
            return deploy

    def _undeploy_f5_epp(
        self, deploy: ProxyDeployment, target: BenchmarkTarget, cluster: Any,
        lock: EntityLock | None, on_status: Any,
    ) -> ProxyDeployment:
        """Delete what _deploy_f5_epp applied; the BNK controller removes the EPP stack."""
        release = deploy.helm_release
        pool_namespace = target.llm_namespace or "default"
        self._write(deploy, lock, status=ProxyDeploymentStatus.UNINSTALLING, status_message="Removing F5 EPP route")
        try:
            if release:
                with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
                    for resource in (
                        f"httproute/{release}",
                        f"inferencemodelrewrite.inference.networking.x-k8s.io/{release}",
                        f"f5epp.inference.k8s.f5.com/{release}-epp",
                        f"inferencepool.inference.networking.k8s.io/{release}",
                        f"inferencepool.inference.networking.x-k8s.io/{release}",
                    ):
                        _kubectl_delete(kubeconfig_path, resource, pool_namespace, ignore_missing=True, context=cluster.context)
            self._write(
                deploy, lock, status=ProxyDeploymentStatus.UNINSTALLED, status_message="Uninstalled successfully",
                proxy_url=None, external_url=None, routing_info=None, deployed_at=None,
            )
            self._emit(on_status, "Uninstall complete")
        except Exception as exc:
            self._write(deploy, lock, status=ProxyDeploymentStatus.FAILED, status_message=f"Uninstall error: {exc}")
        return deploy

    # ------------------------------------------------------------------
    # Multi-step proxy installs (envoy-ai-gateway)
    # ------------------------------------------------------------------

    def _deploy_multi_step(
        self,
        deploy: ProxyDeployment,
        target: BenchmarkTarget,
        cluster: Any,
        lock: EntityLock | None,
        on_status: Any,
    ) -> ProxyDeployment:
        """Deploy a proxy that needs base + CRDs + controller/EPP steps.

        All steps use ``helm upgrade --install`` semantics (idempotent) and the
        kubectl applies are server-side (also idempotent). The single
        ProxyDeployment row owns the PRIMARY release in ``helm_release``; the
        auxiliary releases (shared Envoy Gateway, AI Gateway CRDs) live in their
        own namespaces and are reversed in ``_undeploy_multi_step``.
        """
        context = cluster.context
        namespace = target.proxy_namespace or "perf-proxies"
        release = deploy.helm_release or _safe_release_name(deploy.proxy_type, target.name)

        # H4: Persist the release name BEFORE any install step. A multi-step
        # deploy applies per-target Gateway/HTTPRoute + InferencePool/EPP + RBAC
        # (incl. cluster-scoped *-epp-auth ClusterRole/ClusterRoleBinding) that
        # _undeploy_multi_step keys off ``helm_release``. If a later step fails
        # (e.g. _wait_for_gateway_address timeout) and the row still had
        # helm_release=None, undeploy would be a no-op and those resources would
        # leak. Persisting up front keeps undeploy able to reach them; every
        # apply is idempotent so a re-deploy stays safe.
        self._write(deploy, lock, helm_release=release)

        try:
            if deploy.proxy_type == "envoy-ai-gateway":
                proxy_url = self._deploy_envoy_ai_gateway(
                    deploy, target, cluster, release, namespace, context, on_status,
                )
                applied_values = self._build_values(deploy, target)
                routing_info = {"epp": f"Gateway API Inference Extension EPP {GIE_EPP_IMAGE.rsplit(':', 1)[-1]} (approximate prefix cache)"}
            elif deploy.proxy_type == "llm-d-router":
                # Rows created by earlier Forge versions carry the retired GIE chart.
                if deploy.helm_chart in _LEGACY_LLM_D_ROUTER_CHARTS:
                    self._write(deploy, lock, helm_chart=LLM_D_ROUTER_CHART, helm_version=LLM_D_ROUTER_VERSION)
                # llm-d-router re-derives values at install time (discovered KV-events
                # port + pod selector), so the per-type method returns the dict it
                # actually applied for the stored snapshot.
                proxy_url, applied_values, routing_info = self._deploy_llm_d_router(
                    deploy, target, cluster, release, namespace, context, on_status,
                )
            else:  # pragma: no cover — guarded by _MULTI_STEP_PROXY_TYPES
                raise BadRequestError(f"Unknown multi-step proxy type: {deploy.proxy_type}")

            # Reachable from the external load generator on the fixed NodePort.
            in_cluster_url, external_url = self._node_port_urls(
                cluster, PROXY_NODE_PORTS[deploy.proxy_type], on_status,
            )
            proxy_url = in_cluster_url or proxy_url
            self._write(
                deploy,
                lock,
                proxy_url=proxy_url,
                external_url=external_url,
                helm_release=release,
                helm_values=applied_values,
                routing_info=routing_info,
                status=ProxyDeploymentStatus.READY,
                status_message="Deployed successfully",
                deployed_at=datetime.now(UTC),
            )
            self._emit(on_status, f"Deploy complete: {proxy_url}")
            return deploy

        except ValueError as exc:
            self._write(
                deploy, lock,
                status=ProxyDeploymentStatus.FAILED,
                status_message=f"Helm install error: {exc}",
            )
            self._emit(on_status, f"Deploy FAILED (user error): {exc}")
            raise
        except Exception as exc:
            self._write(
                deploy, lock,
                status=ProxyDeploymentStatus.FAILED,
                status_message=f"Helm install error: {exc}",
            )
            self._emit(on_status, f"Deploy FAILED: {exc}")
            raise

    def _release_exists(self, cluster_id: int, release: str, namespace: str, context: str | None) -> bool:
        """True if a helm release already exists (used to skip singleton control-plane installs).

        Distinguishes a genuine "release absent" (ReleaseNotFoundError) from a
        transient backend failure (API-server unreachable, auth expiry, helm
        timeout). A transient error must NOT be reported as "absent" — that would
        let _ensure_singleton_release re-run ``helm upgrade --install`` over a
        shared control plane someone else owns. Only not-found → False; any other
        error propagates so the deploy fails loudly instead of clobbering.
        """
        try:
            self.helm.get_release(cluster_id, release, namespace, context=context)
            return True
        except ReleaseNotFoundError:
            return False

    def _ensure_singleton_release(
        self,
        *,
        cluster_id: int,
        release: str,
        chart: str,
        namespace: str,
        values: dict,
        version: str,
        context: str | None,
        on_status: Any,
        label: str,
    ) -> None:
        """Install a cluster-wide singleton helm release only if it does not exist.

        Reusing (rather than re-installing) an existing control plane avoids helm
        ownership collisions with a release the user/operator already created, and
        preserves whatever configuration that control plane was installed with.
        """
        if self._release_exists(cluster_id, release, namespace, context):
            self._emit(on_status, f"{label}: '{release}' already present — reusing")
            return
        self._emit(on_status, f"{label}: installing '{release}' ({version})")
        self._install_with_repo(
            on_status,
            cluster_id=cluster_id,
            release_name=release,
            chart=chart,
            namespace=namespace,
            values=values,
            version=version,
            create_namespace=True,
            wait=True,
            timeout="5m",
            context=context,
            disable_openapi_validation=True,
        )

    def _deploy_envoy_ai_gateway(
        self,
        deploy: ProxyDeployment,
        target: BenchmarkTarget,
        cluster: Any,
        release: str,
        namespace: str,
        context: str | None,
        on_status: Any,
    ) -> str:
        """Install Envoy AI Gateway control plane + per-target prefix-cache data plane.

        Control plane (cluster-wide singletons, installed only if absent):
          1. Envoy Gateway base (with AI Gateway extension-manager wiring) — shared
             release ``eg`` in ``envoy-gateway-system``.
          2. AI Gateway CRDs.
          3. AI Gateway controller.

        Per-target data plane (one set per benchmark target):
          4. GIE CRDs (kubectl) so the InferencePool/InferenceObjective CRs validate.
          5. InferencePool + EPP (approximate prefix-cache scorer) selecting the
             target's vLLM pods.
          6. Gateway + HTTPRoute backing the InferencePool. Wait for the Gateway's
             data-plane address, then return its reachable URL.
        """
        # The control plane (Envoy Gateway base + AI Gateway CRDs + controller) is
        # a cluster-wide singleton. Install each component only if absent so repeat
        # deploys (and clusters where the operator pre-installed it) reuse the
        # existing control plane instead of colliding with its owned resources.
        self._ensure_singleton_release(
            cluster_id=target.cluster_id, release=ENVOY_GATEWAY_RELEASE,
            chart=ENVOY_GATEWAY_CHART, namespace=ENVOY_GATEWAY_NAMESPACE,
            values=_envoy_gateway_base_values(), version=ENVOY_GATEWAY_VERSION,
            context=context, on_status=on_status, label="[1/6] Envoy Gateway base",
        )
        self._ensure_singleton_release(
            cluster_id=target.cluster_id, release=AI_GATEWAY_CRDS_RELEASE,
            chart=AI_GATEWAY_CRDS_CHART, namespace=AI_GATEWAY_NAMESPACE,
            values={}, version=AI_GATEWAY_CRDS_VERSION,
            context=context, on_status=on_status, label="[2/6] AI Gateway CRDs",
        )
        self._ensure_singleton_release(
            cluster_id=target.cluster_id, release=AI_GATEWAY_CONTROLLER_RELEASE,
            chart=deploy.helm_chart or AI_GATEWAY_CONTROLLER_CHART,
            namespace=AI_GATEWAY_NAMESPACE, values=self._build_values(deploy, target),
            version=deploy.helm_version or AI_GATEWAY_CONTROLLER_VERSION,
            context=context, on_status=on_status, label="[3/6] AI Gateway controller",
        )

        # Per-target data plane: GIE CRDs + InferencePool/EPP + Gateway/HTTPRoute.
        pool_namespace = target.llm_namespace or "default"
        gw_namespace = target.proxy_namespace or "perf-proxies"
        # The pool selects pods, so it needs the Service's selector and the pod
        # port behind it (e.g. Service 80 -> vLLM 8000), not the Service port.
        routing = self._discover_target_routing(cluster, target, pool_namespace, on_status)
        epp_manifest = _build_inference_epp_manifest(
            release, pool_namespace, routing.match_labels, routing.pod_port or _svc_port(target.llm_base_url),
        )
        gateway_manifest = _build_gaie_gateway_manifest(release, gw_namespace, pool_namespace)

        with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
            # Apply GIE CRDs ONLY IF ABSENT and never force-overwrite — the CRD is
            # cluster-scoped and shared with F5 BNK's f5-epp (pinned to its own GIE
            # version). Re-applying/force could downgrade it and crashloop f5-epp.
            if _gie_crds_present(kubeconfig_path, context=context):
                self._emit(on_status, "[4/6] GIE InferencePool CRD already present — reusing (not touching shared CRD)")
            else:
                self._emit(on_status, f"[4/6] Applying GIE CRDs ({GIE_CRD_VERSION})")
                _kubectl_apply_url(kubeconfig_path, GIE_CRD_MANIFEST_URL, context=context, force_conflicts=False)

            self._emit(on_status, f"[5/6] Applying InferencePool + EPP (release={release})")
            _kubectl_apply(kubeconfig_path, epp_manifest, context=context)

            self._emit(on_status, f"[6/6] Applying Gateway + HTTPRoute for {release}")
            _kubectl_apply(kubeconfig_path, gateway_manifest, context=context)

            address = _wait_for_gateway_address(
                kubeconfig_path, gw_namespace, release, timeout_sec=120, context=context,
            )

        if not address:
            raise RuntimeError(
                f"AI Gateway '{release}' programmed but no data-plane "
                f"address materialized within 120s",
            )
        proxy_url = f"http://{address}:{PROXY_LISTEN_PORT}"
        self._emit(on_status, f"AI Gateway data-plane reachable at {proxy_url}")
        return proxy_url

    def _deploy_llm_d_router(
        self,
        deploy: ProxyDeployment,
        target: BenchmarkTarget,
        cluster: Any,
        release: str,
        namespace: str,
        context: str | None,
        on_status: Any,
    ) -> tuple[str, dict, dict]:
        """Install llm-d-router (precise prefix-cache) for a target.

        Uses **agentgateway** as the inference gateway (not Envoy AI Gateway), so it
        shares ZERO gateway infra with envoy-ai-gateway.

        Control plane (cluster-wide singletons, installed only if absent):
          1. agentgateway CRDs + controller (``inferenceExtension.enabled=true``) in
             ``agentgateway-system``. Provides the ``agentgateway`` GatewayClass and the
             InferencePool reconciler. The ``agentgateway.dev`` CRD group is isolated —
             installing it never touches the cluster-scoped core Gateway API / GIE CRDs
             that F5 BNK shares (BNK is pinned to the installed versions). We rely on
             whatever Gateway API version is already on the cluster.

        Per-target data plane:
          2. GIE InferencePool CRDs — applied ONLY IF ABSENT (never bumped, to protect
             BNK's shared CRD).
          3. Read the target's Service and pods (selector, pod port, served model, KV
             events, simulator) and probe its render endpoint, then helm-install the
             llm-d-router-gateway chart (EPP + InferencePool) into the model-server
             namespace.
          4. agentgateway Gateway + HTTPRoute backing the InferencePool, with an
             AgentgatewayParameters pinning the NodePort data-plane Service. Wait for
             the Gateway address, return its URL.

        Returns:
            (proxy_url, applied_values, routing_info) — the values actually applied and
            what the EPP routes on (shown on the proxy, read back by undeploy).
        """
        # 1. agentgateway control plane (cluster-wide singletons): its own CRDs +
        #    the controller with the GIE inference extension enabled. Both installed
        #    only if absent so repeat/other-target deploys reuse them.
        self._ensure_singleton_release(
            cluster_id=target.cluster_id, release=AGENTGATEWAY_CRDS_RELEASE,
            chart=AGENTGATEWAY_CRDS_CHART, namespace=AGENTGATEWAY_NAMESPACE,
            values={}, version=AGENTGATEWAY_VERSION,
            context=context, on_status=on_status, label="[1/4] agentgateway CRDs",
        )
        self._ensure_singleton_release(
            cluster_id=target.cluster_id, release=AGENTGATEWAY_RELEASE,
            chart=AGENTGATEWAY_CHART, namespace=AGENTGATEWAY_NAMESPACE,
            values={"inferenceExtension": {"enabled": True}}, version=AGENTGATEWAY_VERSION,
            context=context, on_status=on_status, label="[1/4] agentgateway controller",
        )

        pool_namespace = target.llm_namespace or "default"
        gw_namespace = target.proxy_namespace or "perf-proxies"
        svc_name = _svc_name(target.llm_base_url)
        svc_port = _svc_port(target.llm_base_url)

        routing = self._discover_target_routing(cluster, target, pool_namespace, on_status)
        target_port = routing.pod_port or svc_port
        model = routing.served_model or target.llm_model
        info: dict = {
            "epp": f"llm-d-router {LLM_D_ROUTER_VERSION} (precise prefix cache)",
            "model_server": "llm-d inference simulator" if routing.simulator else "vLLM",
        }

        with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
            # GIE InferencePool CRD: apply ONLY IF ABSENT. The CRD is cluster-scoped and
            # shared with F5 BNK (pinned to the installed version) — re-applying could
            # mutate it, so we never touch it when it's already present.
            if _gie_crds_present(kubeconfig_path, context=context):
                self._emit(on_status, "[2/4] GIE InferencePool CRD already present — reusing (not bumping shared CRD)")
            else:
                self._emit(on_status, f"[2/4] Applying GIE CRDs ({GIE_CRD_VERSION})")
                _kubectl_apply_url(kubeconfig_path, GIE_CRD_MANIFEST_URL, context=context, force_conflicts=False)
            render = _render_endpoint_available(
                kubeconfig_path, pool_namespace, svc_name, svc_port, model, context=context,
            )

        render_url = f"http://{svc_name}.{pool_namespace}:{svc_port}" if render else None
        info["tokens"] = (
            f"vLLM render ({render_url})" if render_url
            else "estimate (the model server has no /v1/chat/completions/render)"
        )

        # KV-cache events: the EPP connects to each model-server pod.
        kv_port = routing.kv_port or LLM_D_ROUTER_DEFAULT_KV_EVENTS_PORT
        if routing.kv_port:
            info["kv_events"] = f"per pod, EPP connects to :{kv_port}"
        else:
            info["kv_events"] = (
                f"per pod on default :{kv_port}; no KV-events port found on the target pods"
            )
        for key in ("tokens", "kv_events"):
            self._emit(on_status, f"[llm-d-router] {key.replace('_', ' ')}: {info[key]}")

        values = _build_llm_d_router_values(
            model_name=model,
            target_port=target_port,
            match_labels=routing.match_labels,
            kv_events_port=kv_port,
            render_url=render_url,
        )
        gateway_manifest = _build_agentgateway_manifest(release, gw_namespace, pool_namespace)
        chart = deploy.helm_chart or LLM_D_ROUTER_CHART
        version = deploy.helm_version or LLM_D_ROUTER_VERSION

        # 3. Install the router chart (EPP + InferencePool) as the per-target release,
        #    into the model-server namespace so the pool selector resolves locally and
        #    the HTTPRoute's InferencePool backendRef is in-ns.
        self._emit(on_status, f"[3/4] Installing {chart}:{version}: release={release} ns={pool_namespace}")
        self._install_with_repo(
            on_status,
            cluster_id=target.cluster_id,
            release_name=release,
            chart=chart,
            namespace=pool_namespace,
            values=values,
            version=version,
            create_namespace=True,
            wait=True,
            timeout="5m",
            context=context,
            disable_openapi_validation=True,
        )

        with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
            self._emit(on_status, f"[4/4] Applying Gateway + HTTPRoute for {release}")
            _kubectl_apply(kubeconfig_path, gateway_manifest, context=context)
            address = _wait_for_gateway_address(
                kubeconfig_path, gw_namespace, release, timeout_sec=120, context=context,
            )

        if not address:
            raise RuntimeError(
                f"llm-d-router Gateway '{release}' programmed but no data-plane "
                f"address materialized within 120s",
            )
        proxy_url = f"http://{address}:{PROXY_LISTEN_PORT}"
        self._emit(on_status, f"llm-d-router data-plane reachable at {proxy_url}")
        return proxy_url, values, info

    def _discover_target_routing(
        self,
        cluster: Any,
        target: BenchmarkTarget,
        pool_namespace: str,
        on_status: Any,
    ) -> "TargetRouting":
        """Discover how to route to the target's model-server pods.

        All read live from the cluster so the deploy needs no manual config:

          * pod selector ← the target Service's ``spec.selector`` (falls back to
            ``{"app": <svc-name>}`` if the Service has no selector / isn't found).
          * KV-events port ← the vLLM container's ``kv-events`` containerPort, else
            the port embedded in its ``--kv-events-config`` endpoint (None if absent).
          * HF model id ← the vLLM container's ``--model`` arg (the real HuggingFace
            repo id, e.g. ``Qwen/Qwen3-32B``). The target's ``llm_model`` is often the
            vLLM *served-model-name* (e.g. ``qwen3-32b``), which is NOT a valid HF repo
            and breaks the tokenizer — so we prefer the discovered ``--model`` value.
            None if not found (caller falls back to ``llm_model``).
          * pod port ← the target Service's ``targetPort`` for the URL's port (an
            InferencePool targets pods, so Service 80 -> vLLM 8000 needs 8000).
            None if not found (caller falls back to the URL's port).

          * served model ← ``--served-model-name``, else ``--model`` (what clients request).
          * simulator ← an llm-d inference simulator container (shown on the proxy card).
        """
        fallback_labels = {"app": _svc_name(target.llm_base_url)}
        svc_name = _svc_name(target.llm_base_url)
        try:
            with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
                ctx = getattr(cluster, "context", None)
                svc = _kubectl_get_json(
                    kubeconfig_path, ["-n", pool_namespace, "get", "service", svc_name],
                    context=ctx,
                )
                selector = ((svc or {}).get("spec") or {}).get("selector") or {}
                match_labels = {str(k): str(v) for k, v in selector.items()} or fallback_labels

                label_arg = ",".join(f"{k}={v}" for k, v in match_labels.items())
                pods = _kubectl_get_json(
                    kubeconfig_path,
                    ["-n", pool_namespace, "get", "pods", "-l", label_arg],
                    context=ctx,
                )
                kv_port = _kv_events_port_from_pods(pods)
                hf_model = _hf_model_from_pods(pods)
                pod_port = _pod_port_from_service(svc, _svc_port(target.llm_base_url), pods)
                simulator = _is_llm_d_simulator(pods)
                served_model = _served_model_from_pods(pods)
        except Exception as exc:  # discovery is best-effort — never fail the deploy on it
            self._emit(on_status, f"Target routing discovery failed ({exc}); using fallbacks")
            return TargetRouting(fallback_labels)

        return TargetRouting(match_labels, kv_port, hf_model, pod_port, served_model, simulator)

    def _undeploy_multi_step(
        self,
        deploy: ProxyDeployment,
        target: BenchmarkTarget,
        cluster: Any,
        lock: EntityLock | None,
        on_status: Any,
    ) -> ProxyDeployment:
        """Reverse a multi-step install: per-target data plane only.

        Shared infrastructure (Envoy Gateway base release ``eg``, AI Gateway CRDs
        ``aieg-crd``, AI Gateway controller ``aieg``, GatewayClass ``eg``, GIE CRDs)
        is a cluster-wide singleton and is NEVER uninstalled here — other deploys
        depend on it.
        """
        context = cluster.context
        release = deploy.helm_release
        self._emit(on_status, f"Uninstalling multi-step proxy: release={release}")
        self._write(
            deploy, lock,
            status=ProxyDeploymentStatus.UNINSTALLING,
            status_message="Helm uninstall in progress",
        )

        try:
            if deploy.proxy_type == "envoy-ai-gateway" and release:
                # Delete only the per-target data plane (Gateway/HTTPRoute +
                # InferencePool/EPP and its RBAC). The control plane singletons
                # (eg / aieg-crd / aieg) are preserved.
                pool_namespace = target.llm_namespace or "default"
                gw_namespace = target.proxy_namespace or "perf-proxies"
                with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
                    # Namespaced resources.
                    for resource, ns in (
                        (f"clienttrafficpolicy/{release}-long-streams", gw_namespace),
                        (f"backendtrafficpolicy/{release}-long-streams-backend", pool_namespace),
                        (f"httproute/{release}", pool_namespace),
                        (f"gateway/{release}", gw_namespace),
                        (f"envoyproxy.gateway.envoyproxy.io/{release}", gw_namespace),
                        (f"inferencepool.inference.networking.k8s.io/{release}", pool_namespace),
                        (f"inferenceobjective/{release}", pool_namespace),
                        (f"deployment/{release}-epp", pool_namespace),
                        (f"service/{release}-epp", pool_namespace),
                        (f"serviceaccount/{release}-epp", pool_namespace),
                        (f"configmap/{release}-epp-config", pool_namespace),
                        (f"role/{release}-epp-pod-read", pool_namespace),
                        (f"rolebinding/{release}-epp-pod-read", pool_namespace),
                    ):
                        _kubectl_delete(
                            kubeconfig_path, resource, ns,
                            ignore_missing=True, context=context,
                        )
                    # Cluster-scoped resources (no namespace; release-prefixed names).
                    for resource in (
                        f"clusterrole/{release}-epp-auth",
                        f"clusterrolebinding/{release}-epp-auth",
                    ):
                        _kubectl_delete_cluster_scoped(
                            kubeconfig_path, resource,
                            ignore_missing=True, context=context,
                        )

            elif deploy.proxy_type == "llm-d-router" and release:
                # Delete only the per-target agentgateway data plane we applied via
                # kubectl (HTTPRoute + Gateway + AgentgatewayParameters). The EPP +
                # InferencePool + RBAC are owned by the helm release (llm-d-router-gateway
                # chart) and removed by helm uninstall below. The shared agentgateway
                # control plane (agentgateway-crds / agentgateway) + GatewayClass + GIE
                # CRDs are cluster-wide singletons and preserved.
                pool_namespace = target.llm_namespace or "default"
                gw_namespace = target.proxy_namespace or "perf-proxies"
                with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
                    for resource, ns in (
                        (f"httproute/{release}", pool_namespace),
                        (f"gateway/{release}", gw_namespace),
                        (f"agentgatewayparameters.{AGENTGATEWAY_PARAMS_GROUP}/{release}", gw_namespace),
                    ):
                        _kubectl_delete(
                            kubeconfig_path, resource, ns,
                            ignore_missing=True, context=context,
                        )
                self._uninstall_release(
                    cluster_id=target.cluster_id,
                    release_name=release,
                    namespace=pool_namespace,
                    wait=True,
                    timeout="5m",
                    context=context,
                )

            self._write(
                deploy, lock,
                status=ProxyDeploymentStatus.UNINSTALLED,
                status_message="Uninstalled successfully",
                proxy_url=None,
                external_url=None,
                routing_info=None,
                deployed_at=None,
            )
            self._emit(on_status, "Uninstall complete")
            return deploy

        except Exception as exc:
            self._write(
                deploy, lock,
                status=ProxyDeploymentStatus.FAILED,
                status_message=f"Helm uninstall error: {exc}",
            )
            self._emit(on_status, f"Uninstall FAILED: {exc}")
            raise

    def _write(
        self,
        deploy: ProxyDeployment,
        lock: EntityLock | None,
        **fields,
    ) -> None:
        """Route a status/field write through the lock fence if held, else plain ORM.

        When lock is provided, uses set_locked_entity_fields so the write
        is rejected if the fence token no longer matches (another worker
        reclaimed the lock). When lock is None (legacy callers, unit tests
        without a lock), falls back to plain ORM attribute set + commit.
        """
        if lock is not None:
            # Expire ORM attributes we're about to overwrite so the fence-
            # protected UPDATE doesn't race against a pending ORM flush.
            db = self.db
            db.expire(deploy, list(fields.keys()))
            set_locked_entity_fields(db, deploy, lock, table="proxy_deployments", **fields)
        else:
            for k, v in fields.items():
                setattr(deploy, k, v)
            self.db.commit()

    def _get_cluster(self, cluster_id: int):
        from models import KubernetesCluster
        cluster = self.db.query(KubernetesCluster).filter(
            KubernetesCluster.id == cluster_id,
        ).first()
        if not cluster:
            raise NotFoundError("kubernetes_cluster", cluster_id)
        return cluster

    # ------------------------------------------------------------------
    # Values generation — one method per proxy type
    # ------------------------------------------------------------------

    def _build_values(self, deploy: ProxyDeployment, target: BenchmarkTarget) -> dict:
        """Build Helm values dict for the given proxy type.

        Merges the per-type template with any user-supplied ``helm_values``
        overrides stored on the ProxyDeployment row.
        """
        builder = {
            "envoy": self._values_envoy,
            "nginx": self._values_nginx,
            "haproxy": self._values_haproxy,
            "envoy-ai-gateway": self._values_envoy_ai_gateway,
            "llm-d-router": self._values_llm_d_router,
        }.get(deploy.proxy_type)

        if not builder:
            raise BadRequestError(f"Unknown proxy type: {deploy.proxy_type}")

        base = builder(deploy, target)

        # Merge user overrides (shallow — user values win)
        if deploy.helm_values:
            base = _deep_merge(base, deploy.helm_values)

        return base

    def _values_envoy(self, deploy: ProxyDeployment, target: BenchmarkTarget) -> dict:
        """Envoy Gateway Helm values.

        The upstream ``envoyproxy/gateway-helm`` chart ONLY deploys the
        controller — it has no values keys for ``Gateway`` or ``HTTPRoute``
        resources.  Those are applied separately in ``_post_install_envoy()``
        as raw Gateway API CRDs after Helm install completes.

        Each release gets its own controller name, so it reconciles only its own
        GatewayClass and leaves alone the shared ``eg`` controller that
        envoy-ai-gateway installs (and any other envoy target's).
        """
        release = deploy.helm_release or _safe_release_name(deploy.proxy_type, target.name)
        return {"config": {"envoyGateway": {"gateway": {"controllerName": _envoy_controller_name(release)}}}}

    def _values_nginx(self, deploy: ProxyDeployment, target: BenchmarkTarget) -> dict:
        """NGINX Ingress Controller Helm values.

        Configures a TCP proxy on ``PROXY_LISTEN_PORT`` forwarding to
        the target LLM service.
        """
        upstream = f"{_route_namespace(target)}/{_backend_svc_name(target)}:{_backend_svc_port(target)}"
        return {
            "controller": {
                "service": {
                    "type": "NodePort",
                    "nodePorts": {"tcp": {str(PROXY_LISTEN_PORT): PROXY_NODE_PORTS["nginx"]}},
                },
                "config": {
                    "proxy-connect-timeout": "60",
                    "proxy-read-timeout": "120",
                    "proxy-send-timeout": "120",
                },
            },
            "tcp": {
                str(PROXY_LISTEN_PORT): upstream,
            },
        }

    def _values_haproxy(self, deploy: ProxyDeployment, target: BenchmarkTarget) -> dict:
        """HAProxy Helm values.

        Configures a frontend/backend pair proxying to the LLM service.
        """
        backend_server = f"{_backend_svc_name(target)}.{_route_namespace(target)}.svc.cluster.local"
        backend_port = _backend_svc_port(target)
        return {
            "service": {
                "type": "NodePort",
                "ports": {
                    "http": PROXY_LISTEN_PORT,
                },
                "nodePorts": {
                    "http": PROXY_NODE_PORTS["haproxy"],
                },
            },
            "containerPorts": {
                "http": PROXY_LISTEN_PORT,
            },
            "config": (
                f"frontend llm_proxy\n"
                f"  bind *:{PROXY_LISTEN_PORT}\n"
                f"  default_backend llm_backend\n"
                f"\n"
                f"backend llm_backend\n"
                f"  server llm1 {backend_server}:{backend_port} check\n"
            ),
        }

    def _values_envoy_ai_gateway(self, deploy: ProxyDeployment, target: BenchmarkTarget) -> dict:
        """Envoy AI Gateway controller Helm values.

        The ``ai-gateway-helm`` chart deploys the controller; routing to the
        target's LLM endpoint is expressed through AIServiceBackend/AIGatewayRoute
        CRs (applied out of band per the inference-pool example), not chart values.
        The controller chart is installed with defaults here; callers can override
        anything via the row's ``helm_values``.
        """
        return {}

    def _values_llm_d_router(self, deploy: ProxyDeployment, target: BenchmarkTarget) -> dict:
        """InferencePool chart values for the precise (KV-events) llm-d scheduler.

        This is the SNAPSHOT form used by the generic ``_build_values`` path; the
        real deploy (``_deploy_llm_d_router``) re-derives the KV-events port and pod
        selector live from the cluster and applies those instead. Here we use the
        default port and a best-effort ``{"app": <svc>}`` selector.
        """
        return _build_llm_d_router_values(
            model_name=target.llm_model,
            target_port=_svc_port(target.llm_base_url),
            match_labels={"app": _svc_name(target.llm_base_url)},
            kv_events_port=LLM_D_ROUTER_DEFAULT_KV_EVENTS_PORT,
        )

    # ------------------------------------------------------------------
    # BNK manifest apply/delete — thin wrappers for ProxyMigrationService
    # ------------------------------------------------------------------

    def apply_bnk_manifest(
        self,
        cluster_id: int,
        combined_yaml: str,
        gw_name: str,
        gw_ns: str,
        *,
        on_status: Any = None,
        timeout_sec: int = 120,
    ) -> str | None:
        """Apply a combined BNK GatewayClass+Gateway+HTTPRoute YAML to the cluster.

        Reuses _kubectl_apply and _wait_for_gateway_address.  Returns the
        Gateway address (IP or hostname) once the data-plane is ready, or None
        if no address materialises within timeout_sec.

        Args:
            cluster_id: KubernetesCluster row ID.
            combined_yaml: Multi-doc YAML (``'\\n---\\n'.join(...)`` form).
            gw_name: Name of the Gateway resource (for polling its status).
            gw_ns: Namespace of the Gateway resource.
            on_status: Optional callback ``(msg: str) -> None``.
            timeout_sec: Seconds to wait for gateway address.

        Returns:
            Gateway address string, or None.
        """
        cluster = self._get_cluster(cluster_id)
        self._emit(on_status, f"Applying BNK manifest: gateway={gw_name} ns={gw_ns}")
        with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
            _kubectl_apply(kubeconfig_path, combined_yaml)
            self._emit(on_status, "kubectl apply succeeded — waiting for gateway address")
            address = _wait_for_gateway_address(
                kubeconfig_path, gw_ns, gw_name, timeout_sec=timeout_sec,
            )
        if address:
            self._emit(on_status, f"Gateway {gw_name} ready at {address}")
        else:
            self._emit(on_status, f"Gateway {gw_name} applied but no address within {timeout_sec}s")
        return address

    def delete_bnk_manifest(
        self,
        cluster_id: int,
        gw_name: str,
        gw_ns: str,
        route_name: str | None = None,
        route_ns: str | None = None,
        *,
        on_status: Any = None,
    ) -> None:
        """Delete a BNK Gateway (and optionally HTTPRoute) we applied.

        Reuses _kubectl_delete with ignore_missing=True so idempotent
        re-runs are safe.

        Args:
            cluster_id: KubernetesCluster row ID.
            gw_name: Name of the Gateway to delete.
            gw_ns: Namespace of the Gateway.
            route_name: Name of the HTTPRoute to delete (may differ from gw_name).
            route_ns: Namespace of the HTTPRoute.
            on_status: Optional status callback.
        """
        cluster = self._get_cluster(cluster_id)
        r_name = route_name or gw_name
        r_ns = route_ns or gw_ns
        self._emit(on_status, f"Deleting BNK manifest: gateway={gw_name} ns={gw_ns}")
        with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
            _kubectl_delete(kubeconfig_path, f"httproute/{r_name}", r_ns, ignore_missing=True)
            _kubectl_delete(kubeconfig_path, f"gateway/{gw_name}", gw_ns, ignore_missing=True)
        self._emit(on_status, f"BNK manifest for gateway {gw_name} deleted")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _get_deploy(self, proxy_id: int) -> ProxyDeployment:
        deploy = self.db.query(ProxyDeployment).filter(ProxyDeployment.id == proxy_id).first()
        if not deploy:
            raise NotFoundError("proxy_deployment", proxy_id)
        return deploy

    def _get_target(self, target_id: int) -> BenchmarkTarget:
        target = self.db.query(BenchmarkTarget).filter(BenchmarkTarget.id == target_id).first()
        if not target:
            raise NotFoundError("benchmark_target", target_id)
        if not target.cluster_id:
            raise BadRequestError("Target has no cluster_id — cannot deploy proxy")
        return target

    @staticmethod
    def _emit(callback: Any, msg: str) -> None:
        if callback:
            try:
                callback(msg)
            except Exception:
                pass
        logger.info(msg)


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------

def _svc_name(url: str) -> str:
    """Extract the K8s service name from a URL like ``http://svc-name.ns:8000``."""
    # Strip scheme
    host = url.split("//", 1)[-1]
    # Strip port
    host = host.split(":")[0]
    # Strip namespace suffix (if present as hostname.namespace)
    return host.split(".")[0]


def _svc_port(url: str) -> int:
    """Extract port from URL, defaulting to 8000 for LLM services."""
    try:
        host = url.split("//", 1)[-1]
        if ":" in host:
            return int(host.split(":")[-1].split("/")[0])
    except (ValueError, IndexError):
        pass
    return 8000


def _backend_svc_name(target: "BenchmarkTarget") -> str:  # type: ignore[name-defined]
    """Resolve the in-cluster upstream Service name for a proxy backend.

    Priority order:
    1. ``target.tags["upstream_service"]`` — explicit override (required when
       ``llm_base_url`` is a VIP IP such as the BNK VIP used by aiperf).
    2. Parse ``_svc_name(target.llm_base_url)`` — works when the URL host is a
       real K8s DNS name.  If the host is an IP literal, raises ``BadRequestError``
       rather than silently producing a bogus service name like ``"10"``.

    The ``isinstance`` guard is LOAD-BEARING: existing tests use bare ``MagicMock()``
    targets whose ``.tags`` attribute is itself a mock; without the guard,
    ``target.tags.get(...)`` returns a truthy child mock and every legacy test
    would flip to the opt-in branch.
    """
    tags = target.tags if isinstance(target.tags, dict) else {}
    override = tags.get("upstream_service")
    if override:
        return str(override)
    # No override — parse from llm_base_url but reject IP literals.
    # urlparse strips IPv6 brackets (e.g. "http://[::1]:8000" → "::1") so the
    # ipaddress guard works correctly; naive split(":")  would yield "[" for v6.
    # But urlparse().hostname is None for a scheme-less URL (e.g. bare
    # "10.0.10.108:8000" with no "//"), which would silently bypass the guard.
    # Retry with a synthetic "//" prefix so urlparse treats it as netloc —
    # this still strips IPv6 brackets correctly (confirmed: urlparse("//[::1]:8000").hostname == "::1").
    raw_host = urlparse(target.llm_base_url).hostname
    if not raw_host:
        raw_host = urlparse(f"//{target.llm_base_url}").hostname or ""
    try:
        ipaddress.ip_address(raw_host)
        raise BadRequestError(
            f"target '{target.name}' llm_base_url host '{raw_host}' is an IP literal; "
            f"set tags['upstream_service'] to the in-cluster vLLM Service name "
            f"(the proxy backendRef needs a Service name, not the VIP IP)"
        )
    except ValueError:
        pass  # Not an IP — treat as a DNS hostname; proceed with name parse.
    return _svc_name(target.llm_base_url)


def _backend_svc_port(target: "BenchmarkTarget") -> int:  # type: ignore[name-defined]
    """Resolve the upstream Service port for a proxy backend.

    Uses ``target.tags["upstream_port"]`` (int) when present, falling back to
    ``_svc_port(target.llm_base_url)`` otherwise.
    """
    tags = target.tags if isinstance(target.tags, dict) else {}
    override = tags.get("upstream_port")
    if override is not None:
        # Reject bool (int(True) == 1 would silently produce a bogus port) and
        # any non-numeric/free-form JSON value (list, dict, "grpc", ...) with a
        # clean BadRequestError instead of an uncaught ValueError/TypeError,
        # mirroring the IP-literal guard in _backend_svc_name.
        if isinstance(override, bool) or not isinstance(override, (int, str)):
            raise BadRequestError(
                f"target '{target.name}' tags['upstream_port'] value {override!r} "
                f"is not a valid port; set it to an integer or numeric string"
            )
        try:
            return int(override)
        except ValueError:
            raise BadRequestError(
                f"target '{target.name}' tags['upstream_port'] value {override!r} "
                f"is not a valid port; set it to an integer or numeric string"
            )
    return _svc_port(target.llm_base_url)


# ---------------------------------------------------------------------------
# Envoy Gateway API resource helpers
# ---------------------------------------------------------------------------

ENVOY_GATEWAY_CLASS_NAME = "eg"
ENVOY_GATEWAY_CONTROLLER = "gateway.envoyproxy.io/gatewayclass-controller"


def _envoy_controller_name(release: str) -> str:
    """Controller name of an ``envoy`` proxy's own Envoy Gateway install."""
    return f"gateway.envoyproxy.io/{release}"

# AWS LB Controller annotations that configure an internal NLB for the envoy data-plane Service.
# Applied to the EnvoyProxy CR (spec.provider.kubernetes.envoyService.annotations) when the
# target opts in via tags["proxy_expose"] == "internal-nlb".  Subnet auto-discovery works
# because awsbnkctl Slice-1 tags the data-path subnet with kubernetes.io/role/internal-elb.
AWS_INTERNAL_NLB_ANNOTATIONS: dict[str, str] = {
    "service.beta.kubernetes.io/aws-load-balancer-scheme": "internal",
    "service.beta.kubernetes.io/aws-load-balancer-nlb-target-type": "ip",
    "service.beta.kubernetes.io/aws-load-balancer-type": "external",
}


def _envoy_proxy_doc(
    release: str, namespace: str, expose_intent: str | None, node_port: int | None = None,
) -> dict:
    """EnvoyProxy that controls the data-plane Envoy Service type.

    When ``expose_intent == "internal-nlb"``:
      - ``envoyService.type`` is set to ``LoadBalancer``
      - ``envoyService.annotations`` carries the AWS LB Controller annotations that
        request an internal NLB (``AWS_INTERNAL_NLB_ANNOTATIONS``).  Confirmed
        propagating in Envoy Gateway v1.7.1 via ``KubernetesServiceSpec.Annotations``
        + controller ``Service()`` ``maps.Copy`` — no post-apply kubectl patch needed.

    With a ``node_port`` (the default for Forge's benchmark proxies):
      - ``envoyService.type`` is ``NodePort``, patched to the fixed ``node_port``
        (``PROXY_NODE_PORTS``) on the listener port, so the external load
        generator reaches it and the cluster firewall opens just that port.
        The ClusterIP still exists for in-cluster agents.

    Otherwise, or with ``expose_intent == "clusterip"``:
      - ``envoyService.type`` is ``ClusterIP`` (in-cluster benchmarking only).
      - No ``annotations`` key is emitted (avoids surprising empty-dict diffs on redeploy).

    On bare-metal clusters with no LoadBalancer provider, the default LB-type
    Envoy Service stays <pending> forever, so the Gateway never gets an address
    (``Programmed=False``, ``AddressNotAssigned``). A ClusterIP service resolves
    immediately — the Gateway reports its ClusterIP as the address, reachable for
    in-cluster benchmarking. Mirrors the working ``eg-proxy-config`` EnvoyProxy
    pattern on the target clusters.
    """
    if expose_intent == "internal-nlb":
        envoy_service: dict = {
            "type": "LoadBalancer",
            "annotations": dict(AWS_INTERNAL_NLB_ANNOTATIONS),
        }
    elif node_port and expose_intent != "clusterip":
        # Fixed NodePort on the listener port, so a load generator outside the
        # cluster (the awsbnkctl jumphost) reaches it through one opened port.
        # Strategic merge keys Service ports by ``port``. Envoy Gateway defaults the
        # policy to Local, which drops traffic sent to a node without an Envoy pod.
        envoy_service = {
            "type": "NodePort",
            "externalTrafficPolicy": "Cluster",
            "patch": {
                "type": "StrategicMerge",
                "value": {"spec": {"ports": [{"port": PROXY_LISTEN_PORT, "nodePort": node_port}]}},
            },
        }
    else:
        envoy_service = {"type": "ClusterIP"}

    return {
        "apiVersion": "gateway.envoyproxy.io/v1alpha1",
        "kind": "EnvoyProxy",
        "metadata": {
            "name": release,
            "namespace": namespace,
            "labels": {"app.kubernetes.io/managed-by": "bnk-forge"},
        },
        "spec": {
            "provider": {
                "type": "Kubernetes",
                "kubernetes": {"envoyService": envoy_service},
            },
        },
    }


def _gateway_infrastructure_ref(release: str) -> dict:
    """Gateway.spec.infrastructure that binds the Gateway to its ClusterIP EnvoyProxy."""
    return {
        "parametersRef": {
            "group": "gateway.envoyproxy.io",
            "kind": "EnvoyProxy",
            "name": release,
        },
    }


def _route_namespace(target: BenchmarkTarget) -> str:
    """Resolve the namespace the envoy HTTPRoute (and its backendRef) lives in.

    Priority order:
    1. ``target.tags["upstream_namespace"]`` — explicit override (required when
       ``llm_namespace`` is forge's ``"default"`` placeholder but the real vLLM
       Service lives elsewhere, e.g. ``awsbnkctl-scn-aiinference``). Putting the
       route in the wrong namespace makes its namespace-LESS backendRef resolve
       to ``default/<svc>`` → ``ResolvedRefs=BackendNotFound`` → Envoy 500.
    2. ``target.llm_namespace`` — the benchmark client's namespace.
    3. ``"default"`` — last-resort fallback.

    The ``isinstance`` guard is LOAD-BEARING: existing tests use bare
    ``MagicMock()`` targets whose ``.tags`` attribute is itself a mock; without
    the guard, ``target.tags.get(...)`` returns a truthy child mock and every
    legacy test would flip to the opt-in branch.

    Used by both ``_build_envoy_dataplane_manifest`` (create) and
    ``_pre_uninstall_envoy`` (delete) so the route is torn down from the same
    namespace it was created in.
    """
    tags = target.tags if isinstance(target.tags, dict) else {}
    return tags.get("upstream_namespace") or target.llm_namespace or "default"


def _build_envoy_dataplane_manifest(
    release: str, gateway_namespace: str, target: BenchmarkTarget,
) -> str:
    """Render GatewayClass + Gateway + HTTPRoute as a single multi-doc YAML.

    GatewayClass is cluster-scoped, named after the release and bound to that
    release's own controller (see ``_values_envoy``).  Gateway lives in the
    proxy namespace.  HTTPRoute lives in the route namespace
    resolved by ``_route_namespace`` — ``tags["upstream_namespace"]`` when
    provided, else the target's ``llm_namespace`` — so its namespace-LESS
    backendRef is local and avoids needing a ReferenceGrant.
    """
    route_namespace = _route_namespace(target)
    backend_name = _backend_svc_name(target)
    backend_port = _backend_svc_port(target)

    tags = target.tags if isinstance(target.tags, dict) else {}
    expose_intent: str | None = tags.get("proxy_expose")

    docs = [
        {
            "apiVersion": "gateway.networking.k8s.io/v1",
            "kind": "GatewayClass",
            "metadata": {"name": release},
            "spec": {"controllerName": _envoy_controller_name(release)},
        },
        _envoy_proxy_doc(release, gateway_namespace, expose_intent, node_port=PROXY_NODE_PORTS["envoy"]),
        {
            "apiVersion": "gateway.networking.k8s.io/v1",
            "kind": "Gateway",
            "metadata": {
                "name": release,
                "namespace": gateway_namespace,
                "labels": {"app.kubernetes.io/managed-by": "bnk-forge"},
            },
            "spec": {
                "gatewayClassName": release,
                "infrastructure": _gateway_infrastructure_ref(release),
                "listeners": [{
                    "name": "llm",
                    "port": PROXY_LISTEN_PORT,
                    "protocol": "HTTP",
                    "allowedRoutes": {
                        "namespaces": {"from": "All"},
                    },
                }],
            },
        },
        {
            "apiVersion": "gateway.networking.k8s.io/v1",
            "kind": "HTTPRoute",
            "metadata": {
                "name": release,
                "namespace": route_namespace,
                "labels": {"app.kubernetes.io/managed-by": "bnk-forge"},
            },
            "spec": {
                "parentRefs": [{
                    "name": release,
                    "namespace": gateway_namespace,
                }],
                "rules": [{
                    "matches": [{"path": {"type": "PathPrefix", "value": "/"}}],
                    "backendRefs": [{
                        "name": backend_name,
                        "port": backend_port,
                    }],
                }],
            },
        },
    ]
    return "\n---\n".join(yaml.safe_dump(d, default_flow_style=False) for d in docs)


def _envoy_gateway_base_values() -> dict:
    """Minimal Envoy Gateway values for AI Gateway + InferencePool integration.

    Inlined from ~/go/src/ai-gateway @ v0.6.0:
      manifests/envoy-gateway-values.yaml (base AI Gateway extension-manager hooks)
      + examples/inference-pool/envoy-gateway-values-addon.yaml (InferencePool
        backendResources). We merge both so a single shared ``eg`` release serves
        the envoy-ai-gateway control plane and its per-target InferencePool data plane.

    The extensionManager service FQDN must match the AI Gateway controller Service
    in ``envoy-ai-gateway-system``.
    """
    return {
        "config": {
            "envoyGateway": {
                "gateway": {
                    "controllerName": ENVOY_GATEWAY_CONTROLLER,
                },
                "logging": {"level": {"default": "info"}},
                "provider": {"type": "Kubernetes"},
                "extensionApis": {
                    "enableEnvoyPatchPolicy": True,
                    "enableBackend": True,
                },
                "extensionManager": {
                    "hooks": {
                        "xdsTranslator": {
                            "translation": {
                                "listener": {"includeAll": True},
                                "route": {"includeAll": True},
                                "cluster": {"includeAll": True},
                                "secret": {"includeAll": True},
                            },
                            "post": ["Translation", "Cluster", "Route"],
                        },
                    },
                    "service": {
                        "fqdn": {
                            "hostname": (
                                f"{AI_GATEWAY_CONTROLLER_DEPLOYMENT}"
                                f".{AI_GATEWAY_NAMESPACE}.svc.cluster.local"
                            ),
                            "port": 1063,
                        },
                    },
                    # InferencePool backend support (inference-pool addon).
                    "backendResources": [
                        {
                            "group": "inference.networking.k8s.io",
                            "kind": "InferencePool",
                            "version": "v1",
                        },
                    ],
                },
            },
        },
    }


def _build_inference_epp_manifest(
    release: str, pool_namespace: str, match_labels: dict[str, str], backend_port: int,
) -> str:
    """Render the per-target GAIE Endpoint Picker (EPP) data plane as multi-doc YAML.

    Mirrors ~/go/src/ai-gateway/examples/inference-pool/base.yaml, parameterized by
    the benchmark target. The EndpointPickerConfig keeps all three default scorers,
    including ``prefix-cache-scorer`` — this is what enables APPROXIMATE prefix-cache
    aware routing. Every resource is labeled ``app.kubernetes.io/managed-by: bnk-forge``.

    Cluster-scoped resources (ClusterRole/ClusterRoleBinding) are prefixed with the
    release name so concurrent per-target deploys never collide on a shared name.
    """
    managed_by = {"app.kubernetes.io/managed-by": "bnk-forge"}
    epp_name = f"{release}-epp"
    config_name = f"{release}-epp-config"

    epp_config = (
        "apiVersion: inference.networking.x-k8s.io/v1alpha1\n"
        "kind: EndpointPickerConfig\n"
        "plugins:\n"
        "- type: queue-scorer\n"
        "- type: kv-cache-utilization-scorer\n"
        "- type: prefix-cache-scorer\n"
        "schedulingProfiles:\n"
        "- name: default\n"
        "  plugins:\n"
        "  - pluginRef: queue-scorer\n"
        "  - pluginRef: kv-cache-utilization-scorer\n"
        "  - pluginRef: prefix-cache-scorer\n"
    )

    docs = [
        {
            "apiVersion": "inference.networking.k8s.io/v1",
            "kind": "InferencePool",
            "metadata": {"name": release, "namespace": pool_namespace, "labels": managed_by},
            "spec": {
                "targetPorts": [{"number": backend_port}],
                "selector": {"matchLabels": dict(match_labels)},
                "endpointPickerRef": {"name": epp_name, "port": {"number": EPP_GRPC_PORT}},
            },
        },
        {
            "apiVersion": "inference.networking.x-k8s.io/v1alpha2",
            "kind": "InferenceObjective",
            "metadata": {"name": release, "namespace": pool_namespace, "labels": managed_by},
            "spec": {"priority": 10, "poolRef": {"name": release}},
        },
        {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {"name": epp_name, "namespace": pool_namespace, "labels": managed_by},
        },
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": config_name, "namespace": pool_namespace, "labels": managed_by},
            "data": {"default-plugins.yaml": epp_config},
        },
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": epp_name,
                "namespace": pool_namespace,
                "labels": {**managed_by, "app": epp_name},
            },
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": {"app": epp_name}},
                "template": {
                    "metadata": {"labels": {**managed_by, "app": epp_name}},
                    "spec": {
                        "serviceAccountName": epp_name,
                        "terminationGracePeriodSeconds": 130,
                        "containers": [{
                            "name": "epp",
                            "image": GIE_EPP_IMAGE,
                            "imagePullPolicy": "IfNotPresent",
                            "args": [
                                "--pool-name", release,
                                "--pool-namespace", pool_namespace,
                                "--v", "4",
                                "--zap-encoder", "json",
                                "--grpc-port", str(EPP_GRPC_PORT),
                                "--grpc-health-port", str(EPP_HEALTH_PORT),
                                "--config-file", "/config/default-plugins.yaml",
                            ],
                            "ports": [
                                {"containerPort": EPP_GRPC_PORT, "name": "grpc"},
                                {"containerPort": EPP_HEALTH_PORT, "name": "grpc-health"},
                                {"containerPort": 9090, "name": "metrics"},
                            ],
                            "livenessProbe": {
                                "grpc": {"port": EPP_HEALTH_PORT, "service": "inference-extension"},
                                "initialDelaySeconds": 5,
                                "periodSeconds": 10,
                            },
                            "readinessProbe": {
                                "grpc": {"port": EPP_HEALTH_PORT, "service": "inference-extension"},
                                "initialDelaySeconds": 5,
                                "periodSeconds": 10,
                            },
                            "volumeMounts": [
                                {"name": "plugins-config-volume", "mountPath": "/config"},
                            ],
                        }],
                        "volumes": [{
                            "name": "plugins-config-volume",
                            "configMap": {"name": config_name},
                        }],
                    },
                },
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": epp_name, "namespace": pool_namespace, "labels": managed_by},
            "spec": {
                "selector": {"app": epp_name},
                "type": "ClusterIP",
                "ports": [{
                    "name": "grpc",
                    "protocol": "TCP",
                    "port": EPP_GRPC_PORT,
                    "targetPort": EPP_GRPC_PORT,
                    "appProtocol": "http2",
                }],
            },
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "Role",
            "metadata": {
                "name": f"{release}-epp-pod-read",
                "namespace": pool_namespace,
                "labels": managed_by,
            },
            "rules": [
                {
                    "apiGroups": ["inference.networking.x-k8s.io"],
                    "resources": ["inferenceobjectives", "inferencepools"],
                    "verbs": ["get", "watch", "list"],
                },
                {
                    "apiGroups": ["inference.networking.k8s.io"],
                    "resources": ["inferencepools"],
                    "verbs": ["get", "watch", "list"],
                },
                {
                    "apiGroups": [""],
                    "resources": ["pods"],
                    "verbs": ["get", "watch", "list"],
                },
            ],
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": {
                "name": f"{release}-epp-pod-read",
                "namespace": pool_namespace,
                "labels": managed_by,
            },
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "Role",
                "name": f"{release}-epp-pod-read",
            },
            "subjects": [{
                "kind": "ServiceAccount",
                "name": epp_name,
                "namespace": pool_namespace,
            }],
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRole",
            "metadata": {"name": f"{release}-epp-auth", "labels": managed_by},
            "rules": [
                {
                    "apiGroups": ["authentication.k8s.io"],
                    "resources": ["tokenreviews"],
                    "verbs": ["create"],
                },
                {
                    "apiGroups": ["authorization.k8s.io"],
                    "resources": ["subjectaccessreviews"],
                    "verbs": ["create"],
                },
            ],
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRoleBinding",
            "metadata": {"name": f"{release}-epp-auth", "labels": managed_by},
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "ClusterRole",
                "name": f"{release}-epp-auth",
            },
            "subjects": [{
                "kind": "ServiceAccount",
                "name": epp_name,
                "namespace": pool_namespace,
            }],
        },
    ]
    return "\n---\n".join(yaml.safe_dump(d, default_flow_style=False) for d in docs)


def _build_agentgateway_manifest(
    release: str, gateway_namespace: str, pool_namespace: str,
) -> str:
    """Render the agentgateway Gateway + HTTPRoute fronting a GAIE InferencePool.

    Three docs (no GatewayClass — the agentgateway chart owns the ``agentgateway``
    class; no EnvoyProxy / traffic policies — those are Envoy-specific):

      * ``AgentgatewayParameters`` forcing a ClusterIP data-plane Service. agentgateway
        defaults the Gateway Service to LoadBalancer, which stays pending (no address)
        on LB-less clusters; ClusterIP makes the controller report the ClusterIP as the
        Gateway address immediately. Referenced via the Gateway's parametersRef.
      * ``Gateway`` on GatewayClass ``agentgateway`` listening on PROXY_LISTEN_PORT.
      * ``HTTPRoute`` whose backendRef is the InferencePool (named after the release),
        with the request timeout disabled (``0s``) so long LLM generations aren't cut.
    """
    managed_by = {"app.kubernetes.io/managed-by": "bnk-forge"}
    docs = [
        {
            "apiVersion": AGENTGATEWAY_PARAMS_API_VERSION,
            "kind": AGENTGATEWAY_PARAMS_KIND,
            "metadata": {"name": release, "namespace": gateway_namespace, "labels": managed_by},
            # KubernetesResourceOverlay: strategic-merge ServiceSpec patch (ports keyed
            # by ``port``). NodePort with a fixed port so the awsbnkctl jumphost can
            # reach it through one opened port on any node; the ClusterIP is still the address.
            "spec": {"service": {"spec": {
                "type": "NodePort",
                "externalTrafficPolicy": "Cluster",
                "ports": [{"port": PROXY_LISTEN_PORT, "nodePort": PROXY_NODE_PORTS["llm-d-router"]}],
            }}},
        },
        {
            "apiVersion": "gateway.networking.k8s.io/v1",
            "kind": "Gateway",
            "metadata": {"name": release, "namespace": gateway_namespace, "labels": managed_by},
            "spec": {
                "gatewayClassName": AGENTGATEWAY_CLASS_NAME,
                "infrastructure": {
                    "parametersRef": {
                        "group": AGENTGATEWAY_PARAMS_GROUP,
                        "kind": AGENTGATEWAY_PARAMS_KIND,
                        "name": release,
                    },
                },
                "listeners": [{
                    "name": "llm",
                    "port": PROXY_LISTEN_PORT,
                    "protocol": "HTTP",
                    "allowedRoutes": {"namespaces": {"from": "All"}},
                }],
            },
        },
        {
            "apiVersion": "gateway.networking.k8s.io/v1",
            "kind": "HTTPRoute",
            "metadata": {"name": release, "namespace": pool_namespace, "labels": managed_by},
            "spec": {
                "parentRefs": [{"name": release, "namespace": gateway_namespace}],
                "rules": [{
                    "matches": [{"path": {"type": "PathPrefix", "value": "/"}}],
                    "backendRefs": [{
                        "group": "inference.networking.k8s.io",
                        "kind": "InferencePool",
                        "name": release,
                    }],
                    # 0s disables the timeout — long generations must not be cut off.
                    "timeouts": {"request": "0s"},
                }],
            },
        },
    ]
    return "\n---\n".join(yaml.safe_dump(d, default_flow_style=False) for d in docs)


def _build_gaie_gateway_manifest(
    release: str, gateway_namespace: str, pool_namespace: str,
) -> str:
    """Render Gateway + HTTPRoute fronting a GAIE InferencePool as multi-doc YAML.

    The HTTPRoute's backendRef targets the InferencePool (group
    ``inference.networking.k8s.io``, kind ``InferencePool``) created by the
    inferencepool chart — the EPP picks the endpoint per request. The InferencePool
    is named after the Helm release (the chart names the pool after the release).
    GatewayClass ``eg`` is shared with the plain-envoy flow.
    """
    docs = [
        {
            "apiVersion": "gateway.networking.k8s.io/v1",
            "kind": "GatewayClass",
            "metadata": {"name": ENVOY_GATEWAY_CLASS_NAME},
            "spec": {"controllerName": ENVOY_GATEWAY_CONTROLLER},
        },
        _envoy_proxy_doc(release, gateway_namespace, None, node_port=PROXY_NODE_PORTS["envoy-ai-gateway"]),
        {
            "apiVersion": "gateway.networking.k8s.io/v1",
            "kind": "Gateway",
            "metadata": {
                "name": release,
                "namespace": gateway_namespace,
                "labels": {"app.kubernetes.io/managed-by": "bnk-forge"},
            },
            "spec": {
                "gatewayClassName": ENVOY_GATEWAY_CLASS_NAME,
                "infrastructure": _gateway_infrastructure_ref(release),
                "listeners": [{
                    "name": "llm",
                    "port": PROXY_LISTEN_PORT,
                    "protocol": "HTTP",
                    "allowedRoutes": {"namespaces": {"from": "All"}},
                }],
            },
        },
        {
            "apiVersion": "gateway.networking.k8s.io/v1",
            "kind": "HTTPRoute",
            "metadata": {
                "name": release,
                "namespace": pool_namespace,
                "labels": {"app.kubernetes.io/managed-by": "bnk-forge"},
            },
            "spec": {
                "parentRefs": [{
                    "name": release,
                    "namespace": gateway_namespace,
                }],
                "rules": [{
                    "matches": [{"path": {"type": "PathPrefix", "value": "/"}}],
                    "backendRefs": [{
                        # No port: an InferencePool backendRef routes via the
                        # pool's own targetPorts + EPP, not a Service port. Matches
                        # the upstream inference-pool HTTPRoute example.
                        "group": "inference.networking.k8s.io",
                        "kind": "InferencePool",
                        "name": release,
                    }],
                }],
            },
        },
        # ClientTrafficPolicy — lift Envoy's default 5-min stream_idle_timeout that
        # otherwise kills long LLM streams under load with
        # "TransferEncodingError: Not enough data to satisfy transfer length header",
        # masking real results. Targets the Gateway (client side).
        {
            "apiVersion": "gateway.envoyproxy.io/v1alpha1",
            "kind": "ClientTrafficPolicy",
            "metadata": {
                "name": f"{release}-long-streams",
                "namespace": gateway_namespace,
                "labels": {"app.kubernetes.io/managed-by": "bnk-forge"},
            },
            "spec": {
                "targetRefs": [{
                    "group": "gateway.networking.k8s.io",
                    "kind": "Gateway",
                    "name": release,
                }],
                "timeout": {"http": {"streamIdleTimeout": "30m", "idleTimeout": "1h"}},
            },
        },
        # BackendTrafficPolicy — remove Envoy's per-route request/stream-duration
        # ceilings on the upstream side so they stop capping long generations; the
        # only cap is aiperf's own --request-timeout-seconds. Targets the HTTPRoute.
        {
            "apiVersion": "gateway.envoyproxy.io/v1alpha1",
            "kind": "BackendTrafficPolicy",
            "metadata": {
                "name": f"{release}-long-streams-backend",
                "namespace": pool_namespace,
                "labels": {"app.kubernetes.io/managed-by": "bnk-forge"},
            },
            "spec": {
                "targetRefs": [{
                    "group": "gateway.networking.k8s.io",
                    "kind": "HTTPRoute",
                    "name": release,
                }],
                "timeout": {"http": {"requestTimeout": "0s", "maxStreamDuration": "0s", "connectionIdleTimeout": "1h"}},
            },
        },
    ]
    return "\n---\n".join(yaml.safe_dump(d, default_flow_style=False) for d in docs)


# ---------------------------------------------------------------------------
# llm-d-router (precise prefix-cache) values + KV-events port discovery
# ---------------------------------------------------------------------------

def _precise_prefix_cache_config(
    model_name: str, render_url: str | None, kv_events_port: int,
) -> str:
    """Render the llm-d EndpointPickerConfig for precise prefix-cache routing.

    Mirrors llm-d-router v0.11.0 deploy/config/epp-precise-prefix-cache-config.yaml:
    token-producer -> precise-prefix-cache-producer -> prefix-cache-scorer.

    * ``render_url``: the model server's base URL; tokens come from its vLLM render
      endpoint. None = llm-d's estimate tokenizer (no model-server dependency).
    * ``kv_events_port``: the EPP connects to each discovered pod on it (vLLM
      ``--kv-events-config``).
    """
    token_producer: dict = {"type": "token-producer"}
    if render_url:
        token_producer["parameters"] = {"modelName": model_name, "vllm": {"url": render_url}}
    kv_events = {
        "topicFilter": "kv@",
        "concurrency": 4,
        "discoverPods": True,
        "podDiscoveryConfig": {"socketPort": kv_events_port},
    }
    sources = [{"pluginRef": "metrics-data-source", "extractors": [{"pluginRef": "core-metrics-extractor"}]}]
    # Per-pod subscriptions are driven by endpoint notifications.
    plugins = [token_producer, {"type": "endpoint-notification-source"}]
    sources.append({
        "pluginRef": "endpoint-notification-source",
        "extractors": [{"pluginRef": "precise-prefix-cache-producer"}],
    })
    plugins += [
        {"type": "metrics-data-source"},
        {"type": "core-metrics-extractor"},
        {"type": "single-profile-handler"},
        {"type": "decode-filter"},
        {
            "type": "precise-prefix-cache-producer",
            "parameters": {
                "tokenProcessorConfig": {"blockSizeTokens": LLM_D_ROUTER_KV_BLOCK_SIZE},
                "speculativeIndexing": True,
                "kvEventsConfig": kv_events,
            },
        },
        {"type": "prefix-cache-scorer", "parameters": {"prefixMatchInfoProducerName": "precise-prefix-cache-producer"}},
        {"type": "kv-cache-utilization-scorer"},
        {"type": "queue-scorer"},
        {"type": "max-score-picker"},
    ]
    cfg = {
        "apiVersion": "llm-d.ai/v1alpha1",
        "kind": "EndpointPickerConfig",
        "plugins": plugins,
        "dataLayer": {"sources": sources},
        "schedulingProfiles": [
            {
                "name": "default",
                "plugins": [
                    {"pluginRef": "decode-filter"},
                    {"pluginRef": "prefix-cache-scorer", "weight": 2.0},
                    {"pluginRef": "kv-cache-utilization-scorer", "weight": 1.0},
                    {"pluginRef": "queue-scorer", "weight": 1.0},
                    {"pluginRef": "max-score-picker"},
                ],
            },
        ],
    }
    return yaml.safe_dump(cfg, default_flow_style=False, sort_keys=False)


def _build_llm_d_router_values(
    *,
    model_name: str,
    target_port: int,
    match_labels: dict[str, str],
    kv_events_port: int,
    render_url: str | None = None,
) -> dict:
    """Build the llm-d-router-gateway chart values for precise prefix-cache routing.

    The InferencePool selects the target's model-server pods (``match_labels``,
    ``target_port``); the EPP runs the chart's llm-d-router image with the config
    from ``_precise_prefix_cache_config``. No gateway provider: Forge applies its own
    agentgateway Gateway + HTTPRoute.
    """
    epp: dict = {
        "pluginsConfigFile": "precise-prefix-cache-config.yaml",
        "pluginsCustomConfig": {
            "precise-prefix-cache-config.yaml": _precise_prefix_cache_config(
                model_name, render_url, kv_events_port,
            ),
        },
        "resources": LLM_D_ROUTER_EPP_RESOURCES,
    }
    return {
        "provider": {"name": "none"},
        "router": {
            "epp": epp,
            "modelServers": {
                "matchLabels": match_labels,
                "type": "vllm",
                "protocol": "http",
                "targetPorts": [{"number": target_port}],
            },
        },
    }


def _kubectl_get_json(
    kubeconfig_path: str, args: list[str], context: str | None = None,
) -> dict | None:
    """Run ``kubectl get ... -o json`` and parse it; None on any error/non-zero."""
    proc = subprocess.run(
        ["kubectl", "--kubeconfig", kubeconfig_path, *_context_args(context),
         *args, "-o", "json"],
        capture_output=True, text=True, timeout=30,
    )
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout)
    except (json.JSONDecodeError, ValueError):
        return None


def _container_cmdline(container: dict) -> str:
    """Join a container's command+args into one string for regex scanning.

    Model servers are often launched via ``/bin/sh -c '<one big script>'``, so the
    real flags live inside a single string element rather than as discrete tokens.
    """
    parts = (container.get("command") or []) + (container.get("args") or [])
    return " ".join(p for p in parts if isinstance(p, str))


def _port_from_kv_events_config(raw: str) -> int | None:
    """Extract the port from a vLLM ``--kv-events-config`` JSON value.

    The config's ``endpoint`` is a ZMQ URI like ``tcp://*:5557`` or
    ``tcp://host:5557``; return the trailing port, or None if unparseable.
    """
    try:
        cfg = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(cfg, dict):
        return None
    endpoint = cfg.get("endpoint") or ""
    match = re.search(r":(\d+)\s*$", str(endpoint))
    return int(match.group(1)) if match else None


def _kv_port_from_cmdline(text: str) -> int | None:
    """Extract the KV-events ZMQ port from a (possibly shell-wrapped) command line.

    Matches the PRIMARY ``endpoint`` of ``--kv-events-config`` — e.g.
    ``--kv-events-config "{...\\"endpoint\\":\\"tcp://*:20080\\",\\"replay_endpoint\\":...}"`` —
    and returns ``20080``. The ``(?<![\\w])`` guard skips ``replay_endpoint`` (its
    ``endpoint`` is preceded by ``_``). Returns None if no kv-events config present.
    """
    if "--kv-events-config" not in text:
        return None
    match = re.search(
        r'(?<![\w])endpoint\\?["\']?\s*:\s*\\?["\']?tcp://[^:\s\\"\']+:(\d+)', text,
    )
    return int(match.group(1)) if match else None


def _parse_kv_events_port(container: dict) -> int | None:
    """Find the KV-events ZMQ port a vLLM container publishes on.

    Preference order:
      1. a named containerPort (``kv-events`` / ``kv_events`` / ``zmq``),
      2. the port in a discrete ``--kv-events-config`` arg,
      3. the port in a shell-wrapped command line (``sh -c 'vllm serve ... --kv-events-config "{...}"'``).
    Returns None when none are present (KV-events not enabled on this pod).
    """
    for port in (container.get("ports") or []):
        name = str(port.get("name") or "").lower()
        if name in ("kv-events", "kv_events", "kvevents", "zmq") or (
            "kv" in name and "event" in name
        ):
            num = port.get("containerPort")
            if isinstance(num, int):
                return num

    args = container.get("args") or []
    for i, arg in enumerate(args):
        if not isinstance(arg, str):
            continue
        if arg == "--kv-events-config" and i + 1 < len(args):
            port = _port_from_kv_events_config(args[i + 1])
            if port is not None:
                return port
        if arg.startswith("--kv-events-config="):
            port = _port_from_kv_events_config(arg.split("=", 1)[1])
            if port is not None:
                return port
        if arg.startswith("--zmq-endpoint="):
            m = re.search(r"^tcp://(?:\*|0\.0\.0\.0):(\d+)\s*$", arg.split("=", 1)[1])
            if m:
                return int(m.group(1))
        if arg == "--zmq-kv-events-ports" and i + 1 < len(args) and str(args[i + 1]).isdigit():
            return int(args[i + 1])

    # Shell-wrapped form: scan the whole command line (excluding 127.0.0.1 loopback relay endpoints).
    cmdline = _container_cmdline(container)
    m_zmq = re.search(r"--zmq-endpoint[=\s]+tcp://(?:\*|0\.0\.0\.0):(\d+)", cmdline)
    if m_zmq:
        return int(m_zmq.group(1))
    m_dyn = re.search(r"--zmq-kv-events-ports[=\s]+(\d+)", cmdline)
    if m_dyn:
        return int(m_dyn.group(1))
    return _kv_port_from_cmdline(cmdline)


def _pod_port_from_service(svc_json: dict | None, svc_port: int, pods_json: dict | None) -> int | None:
    """The pod port behind ``svc_port`` on a ``kubectl get service -o json`` payload.

    A numeric ``targetPort`` is returned as is, a named one is looked up in the
    pods' containerPorts; an omitted ``targetPort`` equals the Service port.
    """
    ports = ((svc_json or {}).get("spec") or {}).get("ports") or []
    port = next((p for p in ports if p.get("port") == svc_port), None)
    if port is None:
        return None
    target = port.get("targetPort", svc_port)
    if isinstance(target, int):
        return target
    for pod in ((pods_json or {}).get("items") or []):
        for container in ((pod.get("spec") or {}).get("containers") or []):
            for cport in (container.get("ports") or []):
                if cport.get("name") == target:
                    return cport.get("containerPort")
    return None


def _kv_events_port_from_pods(pods_json: dict | None) -> int | None:
    """Scan a ``kubectl get pods -o json`` payload for a vLLM KV-events port.

    Inspects each pod's containers (preferring one named/imaged like vLLM) and
    returns the first KV-events port found, else None.
    """
    if not pods_json:
        return None
    for pod in (pods_json.get("items") or []):
        containers = ((pod.get("spec") or {}).get("containers") or [])
        # Prefer a vLLM-looking container, but fall back to scanning all.
        ordered = sorted(
            containers,
            key=lambda c: 0 if "vllm" in (str(c.get("name") or "") + str(c.get("image") or "")).lower() else 1,
        )
        for container in ordered:
            port = _parse_kv_events_port(container)
            if port is not None:
                return port
    return None


def _model_from_container(container: dict) -> str | None:
    """Extract the vLLM HF model id from a container spec.

    Handles every form seen in the wild:
      * discrete tokens ``["--model", "Qwen/Qwen3-32B"]``
      * a single shell string ``["python3 -m dynamo.vllm --model Qwen/Qwen3-32B ..."]``
      * the **positional** ``vllm serve <model>`` (model is NOT behind ``--model``),
        incl. shell-wrapped ``/bin/sh -c 'exec vllm serve Qwen/Qwen3-32B ...'``
    The ``(?:^|\\s)`` / ``[^-\\s]`` guards prevent matching ``--served-model-name`` or a
    flag where the positional model is expected.
    """
    tokens = (container.get("command") or []) + (container.get("args") or [])
    for idx, tok in enumerate(tokens):
        if not isinstance(tok, str):
            continue
        if tok == "--model" and idx + 1 < len(tokens) and isinstance(tokens[idx + 1], str):
            return tokens[idx + 1].strip().strip("'\"")
        match = re.search(r"(?:^|\s)--model[=\s]+(\S+)", tok)
        if match:
            return match.group(1).strip().strip("'\"")

    # Positional `vllm serve <model>` / `--model` inside a shell-wrapped command line.
    text = _container_cmdline(container)
    match = re.search(r"vllm\s+serve\s+([^-\s]\S*)", text)
    if match:
        return match.group(1).strip().strip("'\"")
    match = re.search(r"(?:^|\s)--model[=\s]+(\S+)", text)
    if match:
        return match.group(1).strip().strip("'\"")
    return None


def _served_model_from_container(container: dict) -> str | None:
    """Extract the vLLM ``--served-model-name`` from a container spec.

    This is the name clients put in the OpenAI ``model`` field — what benchmark
    REQUESTS must send — which can differ from ``--model`` (the HF repo the server
    loads / the tokenizer needs). Handles discrete tokens and shell-wrapped strings.
    Returns None if ``--served-model-name`` isn't set (vLLM then defaults the served
    name to ``--model``, so callers fall back to ``_model_from_container``).
    """
    tokens = (container.get("command") or []) + (container.get("args") or [])
    for idx, tok in enumerate(tokens):
        if not isinstance(tok, str):
            continue
        if tok == "--served-model-name" and idx + 1 < len(tokens) and isinstance(tokens[idx + 1], str):
            return tokens[idx + 1].strip().strip("'\"")
        match = re.search(r"(?:^|\s)--served-model-name[=\s]+(\S+)", tok)
        if match:
            return match.group(1).strip().strip("'\"")

    match = re.search(r"(?:^|\s)--served-model-name[=\s]+(\S+)", _container_cmdline(container))
    if match:
        return match.group(1).strip().strip("'\"")
    return None


def _hf_model_from_pods(pods_json: dict | None) -> str | None:
    """Scan a ``kubectl get pods -o json`` payload for the vLLM ``--model`` HF id.

    Prefers a vLLM-looking container, mirroring ``_kv_events_port_from_pods``.
    Returns None when no ``--model`` arg is present.
    """
    if not pods_json:
        return None
    for pod in (pods_json.get("items") or []):
        containers = ((pod.get("spec") or {}).get("containers") or [])
        ordered = sorted(
            containers,
            key=lambda c: 0 if "vllm" in (str(c.get("name") or "") + str(c.get("image") or "")).lower() else 1,
        )
        for container in ordered:
            model = _model_from_container(container)
            if model:
                return model
    return None


def _gie_crds_present(kubeconfig_path: str, context: str | None = None) -> bool:
    """True if the GIE InferencePool CRD is already installed on the cluster.

    Used to apply the GIE CRDs ONLY IF ABSENT — the CRD is cluster-scoped and shared
    with F5 BNK (pinned to the installed version), so we must never re-apply/bump it
    when it already exists.
    """
    proc = subprocess.run(
        ["kubectl", "--kubeconfig", kubeconfig_path, *_context_args(context),
         "get", "crd", "inferencepools.inference.networking.k8s.io"],
        capture_output=True, text=True, timeout=30,
    )
    return proc.returncode == 0


def _served_models_from_pods(pods_json: dict | None) -> list[str]:
    """Every name the model server answers to: all ``--served-model-name`` values, else ``--model``."""
    for pod in ((pods_json or {}).get("items") or []):
        for container in ((pod.get("spec") or {}).get("containers") or []):
            tokens = (container.get("command") or []) + (container.get("args") or [])
            for idx, tok in enumerate(tokens):
                if tok == "--served-model-name":
                    names = []
                    for nxt in tokens[idx + 1:]:
                        if not isinstance(nxt, str) or nxt.startswith("--"):
                            break
                        names.append(nxt)
                    return names
                if isinstance(tok, str) and tok.startswith("--served-model-name="):
                    return tok.split("=", 1)[1].split()
            model = _model_from_container(container)
            if model:
                return [model]
    return []


def _block_size_from_pods(pods_json: dict | None) -> int:
    """The model server's KV-cache block size (``--block-size``); vLLM's default is 16."""
    for pod in ((pods_json or {}).get("items") or []):
        for container in ((pod.get("spec") or {}).get("containers") or []):
            match = re.search(r"--block-size[=\s]+(\d+)", _container_cmdline(container))
            if match:
                return int(match.group(1))
    return 16


def _copy_secret_if_absent(kubeconfig_path: str, name: str, src_ns: str, dst_ns: str, context: str | None = None) -> None:
    """Copy Secret ``name`` from ``src_ns`` to ``dst_ns`` unless it already exists there."""
    if not name or _kubectl_get_json(kubeconfig_path, ["-n", dst_ns, "get", "secret", name], context=context) is not None:
        return
    src = _kubectl_get_json(kubeconfig_path, ["-n", src_ns, "get", "secret", name], context=context)
    if src is None:
        raise RuntimeError(f"pull secret {src_ns}/{name} not found to copy into {dst_ns}")
    copy = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": dst_ns},
            "type": src.get("type"), "data": src.get("data")}
    _kubectl_apply(kubeconfig_path, yaml.safe_dump(copy), context=context)


def _f5_epp_kv_events(kv_port: int | None) -> str:
    """How the F5 EPP gets KV-cache events: it connects to each pod on :20080 (replay :20081)."""
    if kv_port == F5_EPP_KV_EVENTS_PORT:
        return f"per pod, F5 EPP connects to :{F5_EPP_KV_EVENTS_PORT} (replay :{F5_EPP_KV_EVENTS_PORT + 1})"
    if kv_port:
        return (f"none (the model server publishes on :{kv_port}, the F5 EPP connects to "
                f":{F5_EPP_KV_EVENTS_PORT}; it tracks the cache speculatively)")
    return "none (no KV-events port on the model-server pods; the EPP tracks the cache speculatively)"


def _build_f5_epp_manifest(
    release: str, namespace: str, match_labels: dict[str, str], target_port: int, block_size: int,
    tokenizer: str | None, model: str, rewrite: str | None, gw_name: str, gw_namespace: str, hostname: str,
    pool_api_version: str = "inference.networking.k8s.io/v1", gw_section_name: str | None = None,
) -> str:
    """F5EPP + InferencePool (+ InferenceModelRewrite) + HTTPRoute on a BNK Gateway (BNK 2.4 how-to)."""
    managed_by = {"app.kubernetes.io/managed-by": "bnk-forge"}
    pool_group = pool_api_version.split("/", 1)[0]
    epp_spec: dict = {"poolRef": {"name": release}, "engine": "vllm", "blockSize": block_size}
    if tokenizer:
        epp_spec["tokenizer"] = {"name": tokenizer}
    if pool_group == "inference.networking.x-k8s.io":
        pool_spec: dict = {
            "selector": dict(match_labels),
            "targetPortNumber": target_port,
            "extensionRef": {"name": f"{release}-epp", "failureMode": "FailClose"},
        }
    else:
        pool_spec = {
            "selector": {"matchLabels": dict(match_labels)},
            "targetPorts": [{"number": target_port}],
            "endpointPickerRef": {"name": f"{release}-epp", "port": {"number": EPP_GRPC_PORT}, "failureMode": "FailClose"},
        }
    docs = [
        {"apiVersion": "inference.k8s.f5.com/v1alpha1", "kind": "F5EPP",
         "metadata": {"name": f"{release}-epp", "namespace": namespace, "labels": managed_by}, "spec": epp_spec},
        {"apiVersion": pool_api_version, "kind": "InferencePool",
         "metadata": {"name": release, "namespace": namespace, "labels": managed_by},
         "spec": pool_spec},
    ]
    if rewrite:
        # The F5 EPP looks the tokenizer up by the request's model: map the alias to the HF repo.
        docs.append({
            "apiVersion": "inference.networking.x-k8s.io/v1alpha2", "kind": "InferenceModelRewrite",
            "metadata": {"name": release, "namespace": namespace, "labels": managed_by},
            "spec": {"poolRef": {"group": pool_group, "kind": "InferencePool", "name": release},
                     "rules": [{"matches": [{"model": {"type": "Exact", "value": model}}], "targets": [{"modelRewrite": rewrite}]}]},
        })
    parent_ref: dict[str, Any] = {"name": gw_name, "namespace": gw_namespace}
    if gw_section_name:
        parent_ref["sectionName"] = gw_section_name
    docs.append({
        "apiVersion": "gateway.networking.k8s.io/v1", "kind": "HTTPRoute",
        "metadata": {"name": release, "namespace": namespace, "labels": managed_by},
        "spec": {"parentRefs": [parent_ref], "hostnames": [hostname],
                 "rules": [{"matches": [{"path": {"type": "PathPrefix", "value": "/"}}],
                            "backendRefs": [{"group": pool_group, "kind": "InferencePool",
                                             "name": release, "port": target_port}]}]},
    })
    return "\n---\n".join(yaml.safe_dump(d, sort_keys=False) for d in docs)


def _wait_f5_epp_available(
    kubeconfig_path: str, namespace: str, name: str, timeout_sec: int = 300, context: str | None = None,
) -> bool:
    """Poll the F5EPP until its Available condition is True."""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        obj = _kubectl_get_json(kubeconfig_path, ["-n", namespace, "get", "f5-epps", name], context=context) or {}
        conditions = (obj.get("status") or {}).get("conditions") or []
        if any(c.get("type") == "Available" and c.get("status") == "True" for c in conditions):
            return True
        time.sleep(5)
    return False


def _served_model_from_pods(pods_json: dict | None) -> str | None:
    """The model name clients request: ``--served-model-name``, else ``--model``."""
    for pod in ((pods_json or {}).get("items") or []):
        for container in ((pod.get("spec") or {}).get("containers") or []):
            model = _served_model_from_container(container) or _model_from_container(container)
            if model:
                return model
    return None


def _simulator_engine_from_pods(pods_json: dict | None) -> str | None:
    """Return 'llm-d-sim' or 'nvidia-dynamo-mocker' if pods run a GPU simulator, else None."""
    for pod in ((pods_json or {}).get("items") or []):
        labels = (pod.get("metadata") or {}).get("labels") or {}
        if labels.get("forge.f5.com/simulator-engine"):
            return str(labels["forge.f5.com/simulator-engine"])
        for container in ((pod.get("spec") or {}).get("containers") or []):
            img = str(container.get("image") or "")
            if LLM_D_SIM_IMAGE_NAME in img:
                return "llm-d-sim"
            if DYNAMO_MOCKER_IMAGE_NAME in img:
                return "nvidia-dynamo-mocker"
    return None


def _is_llm_d_simulator(pods_json: dict | None) -> bool:
    """True if the target's model-server pods run llm-d-inference-sim or nvidia-dynamo-mocker."""
    return _simulator_engine_from_pods(pods_json) is not None


def _render_endpoint_available(
    kubeconfig_path: str, namespace: str, service: str, port: int, model: str,
    context: str | None = None,
) -> bool:
    """True if the target Service answers vLLM's ``/v1/chat/completions/render``.

    Probed through the API server's Service proxy, so it works from outside the cluster.
    """
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": "hi"}]})
    proc = subprocess.run(
        ["kubectl", "--kubeconfig", kubeconfig_path, *_context_args(context), "create", "--raw",
         f"/api/v1/namespaces/{namespace}/services/http:{service}:{port}/proxy/v1/chat/completions/render",
         "-f", "-"],
        input=body, capture_output=True, text=True, timeout=30,
    )
    return proc.returncode == 0 and "token_ids" in proc.stdout


def _context_args(context: str | None) -> list[str]:
    """Return ``["--context", <ctx>]`` when a context is set, else ``[]``.

    Keeps ``context=None`` behavior byte-identical to the pre-context argv.
    The context is run through ``validate_cli_arg`` so a value that could be
    parsed as a flag (e.g. leading ``-``) is rejected before it reaches kubectl.
    """
    validate_cli_arg("context", context)
    return ["--context", context] if context else []


def _kubectl_apply(kubeconfig_path: str, manifest: str, context: str | None = None) -> None:
    """Apply a multi-doc YAML via `kubectl apply --server-side -f -`."""
    proc = subprocess.run(
        ["kubectl", "--kubeconfig", kubeconfig_path, *_context_args(context), "apply",
         "--server-side", "--force-conflicts", "-f", "-"],
        input=manifest,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"kubectl apply failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    logger.info("kubectl apply succeeded:\n%s", proc.stdout.strip())


def _kubectl_apply_url(
    kubeconfig_path: str, url: str, context: str | None = None, force_conflicts: bool = True,
) -> None:
    """Apply a manifest from a remote URL (used for the pinned GIE CRD release).

    ``force_conflicts`` defaults True (server-side apply takes ownership of fields).
    Pass False for cluster-scoped, cross-tenant resources like the shared GIE CRD so
    we never overwrite a version another consumer (f5-epp) installed.
    """
    force = ["--force-conflicts"] if force_conflicts else []
    proc = subprocess.run(
        ["kubectl", "--kubeconfig", kubeconfig_path, *_context_args(context), "apply",
         "--server-side", *force, "-f", url],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"kubectl apply -f {url} failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    logger.info("kubectl apply -f %s succeeded:\n%s", url, proc.stdout.strip())


def _kubectl_delete(
    kubeconfig_path: str,
    resource: str,
    namespace: str,
    ignore_missing: bool = False,
    context: str | None = None,
) -> None:
    """Delete a single resource by `kind/name`."""
    proc = subprocess.run(
        ["kubectl", "--kubeconfig", kubeconfig_path, *_context_args(context),
         "-n", namespace, "delete", resource,
         "--ignore-not-found" if ignore_missing else "--wait=true"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0 and not ignore_missing:
        raise RuntimeError(
            f"kubectl delete {resource} failed: {proc.stderr.strip()}"
        )
    logger.info("kubectl delete %s -n %s: %s", resource, namespace, proc.stdout.strip())


def _kubectl_delete_cluster_scoped(
    kubeconfig_path: str,
    resource: str,
    ignore_missing: bool = False,
    context: str | None = None,
) -> None:
    """Delete a cluster-scoped resource by `kind/name` (no namespace)."""
    proc = subprocess.run(
        ["kubectl", "--kubeconfig", kubeconfig_path, *_context_args(context),
         "delete", resource,
         "--ignore-not-found" if ignore_missing else "--wait=true"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0 and not ignore_missing:
        raise RuntimeError(
            f"kubectl delete {resource} failed: {proc.stderr.strip()}"
        )
    logger.info("kubectl delete %s: %s", resource, proc.stdout.strip())


def _wait_for_gateway_address(
    kubeconfig_path: str,
    namespace: str,
    name: str,
    timeout_sec: int = 120,
    poll_interval: float = 2.0,
    context: str | None = None,
) -> str | None:
    """Poll the Gateway's status until it reports a data-plane address.

    Envoy Gateway populates ``status.addresses[].value`` with the auto-created
    Service's IP once the data-plane Deployment is ready.  Returns None if no
    address materializes within the timeout.
    """
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        proc = subprocess.run(
            ["kubectl", "--kubeconfig", kubeconfig_path, *_context_args(context),
             "-n", namespace, "get", "gateway", name, "-o", "json"],
            capture_output=True, text=True, timeout=15,
        )
        if proc.returncode == 0:
            try:
                obj = json.loads(proc.stdout)
                addresses = (obj.get("status") or {}).get("addresses") or []
                if addresses and addresses[0].get("value"):
                    return addresses[0]["value"]
            except (json.JSONDecodeError, KeyError, IndexError):
                pass
        time.sleep(poll_interval)
    return None


def _deep_merge(base: dict, overrides: dict) -> dict:
    """Recursively merge *overrides* into *base*, returning a new dict."""
    result = base.copy()
    for key, val in overrides.items():
        if key in result and isinstance(result[key], dict) and isinstance(val, dict):
            result[key] = _deep_merge(result[key], val)
        else:
            result[key] = val
    return result


def proxy_request_settings(deploy: ProxyDeployment | None) -> dict:
    """Run settings a proxy needs on every request: the Host header of an f5-bnk-epp route.

    ``header`` is aiperf's flag (Forge agents); ``host_header`` is the awsbnkctl daemon's.
    """
    host = ((deploy.routing_info or {}) if deploy else {}).get("host_header")
    return {"header": [f"Host:{host}"], "host_header": host} if host else {}


def merge_proxy_request_settings(
    config: dict,
    deploy: ProxyDeployment | None,
    *,
    extra_headers: list[str] | None = None,
) -> dict:
    """Merge proxy Host header and optional extra headers (e.g. AIGateway virtual key) without clobbering."""
    merged = dict(config)
    existing_raw = merged.get("header") or []
    headers: list[str] = (
        [str(h) for h in existing_raw] if isinstance(existing_raw, list) else [str(existing_raw)]
    )
    seen_lower = {h.split(":", 1)[0].strip().lower() for h in headers if ":" in h}

    p_settings = proxy_request_settings(deploy)
    if p_settings.get("host_header"):
        merged["host_header"] = p_settings["host_header"]
        if "host" not in seen_lower:
            headers.append(f"Host:{p_settings['host_header']}")
            seen_lower.add("host")

    for hdr in extra_headers or []:
        if not hdr or ":" not in hdr:
            continue
        h_name = hdr.split(":", 1)[0].strip().lower()
        headers = [h for h in headers if h.split(":", 1)[0].strip().lower() != h_name]
        headers.append(hdr)
        seen_lower.add(h_name)

    if headers:
        merged["header"] = headers
    return merged


def router_tags(deploy: ProxyDeployment | None) -> dict:
    """How the proxy picks a pod, recorded on each run: its endpoint picker and KV-event feed."""
    info = (deploy.routing_info or {}) if deploy else {}
    out = {k: info[src] for k, src in (("router", "epp"), ("router_kv_events", "kv_events")) if info.get(src)}
    if info.get("simulator_engine"):
        out["simulator_engine"] = info["simulator_engine"]
    if info.get("tls"):
        out["tls"] = True
    return out


def model_server_tags(db: Any, target: BenchmarkTarget) -> dict:
    """What the target's model-server pods are, recorded on each benchmark run."""
    target_tags = target.tags if isinstance(getattr(target, "tags", None), dict) else {}
    base_tags: dict[str, Any] = {}
    if target_tags.get("is_simulated_gpu"):
        base_tags["is_simulated_gpu"] = True
    if target_tags.get("simulator_engine"):
        base_tags["simulator_engine"] = target_tags["simulator_engine"]
    try:
        from models import KubernetesCluster
        cluster = db.get(KubernetesCluster, target.cluster_id) if target.cluster_id else None
        if cluster is None:
            return base_tags
        core = k8s_client.CoreV1Api(KubernetesService(db).load_kubeconfig(cluster))
        namespace = target.llm_namespace or "default"
        svc = core.read_namespaced_service(_svc_name(target.llm_base_url), namespace, _request_timeout=10)
        selector = ",".join(f"{k}={v}" for k, v in (svc.spec.selector or {}).items())
        pods = [p for p in core.list_namespaced_pod(namespace, label_selector=selector, _request_timeout=10).items
                if p.status and p.status.phase == "Running"] if selector else []
    except Exception as exc:  # recording is informational only
        logger.debug("model server lookup for target %s failed: %s", target.id, exc)
        return base_tags
    if not pods:
        return base_tags
    images = [getattr(c, "image", None) or "" for c in (pods[0].spec.containers or [])]
    joined_img = " ".join(images)
    annotations = getattr(pods[0].metadata, "annotations", None) or {}
    pod_labels = getattr(pods[0].metadata, "labels", None) or {}
    if pod_labels.get("forge.f5.com/simulator-engine"):
        base_tags.setdefault("simulator_engine", pod_labels["forge.f5.com/simulator-engine"])
        base_tags.setdefault("is_simulated_gpu", True)
    if LLM_D_SIM_IMAGE_NAME in joined_img or pod_labels.get("forge.f5.com/simulator-engine") == "llm-d-sim":
        ms_name = "llm-d-inference-sim"
    elif DYNAMO_MOCKER_IMAGE_NAME in joined_img or pod_labels.get("forge.f5.com/simulator-engine") == "nvidia-dynamo-mocker":
        ms_name = "nvidia-dynamo-mocker"
        base_tags.setdefault("simulator_engine", "nvidia-dynamo-mocker")
        base_tags.setdefault("is_simulated_gpu", True)
    else:
        ms_name = (images[0] if images else "").rsplit("/", 1)[-1].split(":")[0]
    tags = {
        **base_tags,
        "model_server": ms_name,
        "model_server_replicas": len(pods),
    }
    for key in ("sim-profile", "sim-model"):
        if annotations.get(f"awsbnkctl.io/{key}"):
            tags[key.replace("-", "_")] = annotations[f"awsbnkctl.io/{key}"]
    return tags


def reset_model_server_prefix_cache(db: Session, target: BenchmarkTarget) -> dict[str, Any]:
    """Best-effort KV prefix-cache reset between A/B benchmark arms."""
    from models import KubernetesCluster

    cluster = db.get(KubernetesCluster, target.cluster_id) if target.cluster_id else None
    if cluster is None:
        return {"reset": False, "method": "skipped", "reason": "no_cluster"}
    namespace = target.llm_namespace or "default"
    svc_name = _svc_name(target.llm_base_url or "")
    svc_port = _svc_port(target.llm_base_url or "")
    try:
        api_client = KubernetesService(db).load_kubeconfig(cluster)
        core = k8s_client.CoreV1Api(api_client)
        svc = core.read_namespaced_service(svc_name, namespace, _request_timeout=10)
        selector = ",".join(f"{k}={v}" for k, v in (svc.spec.selector or {}).items())
        pods = (
            [
                p
                for p in core.list_namespaced_pod(namespace, label_selector=selector, _request_timeout=10).items
                if p.status and p.status.phase == "Running"
            ]
            if selector
            else []
        )
        reset_pods: list[str] = []
        for pod in pods:
            try:
                api_client.call_api(
                    f"/api/v1/namespaces/{namespace}/pods/{pod.metadata.name}:{svc_port}/proxy/reset_prefix_cache",
                    "POST",
                    response_type="str",
                    _request_timeout=5,
                )
                reset_pods.append(pod.metadata.name)
            except Exception:
                continue
        if reset_pods:
            return {"reset": True, "method": "http_endpoint", "pods": reset_pods}
        # Simulator fallback: patch Forge-managed simulator deployment annotation if in forge-benchmarks
        if namespace == SIMULATOR_NAMESPACE and svc_name == SIMULATOR_SERVICE:
            apps = k8s_client.AppsV1Api(api_client)
            dep = apps.patch_namespaced_deployment(
                SIMULATOR_DEPLOYMENT,
                SIMULATOR_NAMESPACE,
                {"spec": {"template": {"metadata": {"annotations": {"forge.f5.com/cache-reset-at": datetime.now(UTC).isoformat()}}}}},
                _request_timeout=10,
            )
            desired = int((dep.spec.replicas if dep and dep.spec else None) or len(pods) or 1)
            deadline = time.monotonic() + 45.0
            while time.monotonic() < deadline:
                time.sleep(2.0)
                cur = apps.read_namespaced_deployment(SIMULATOR_DEPLOYMENT, SIMULATOR_NAMESPACE, _request_timeout=10)
                st = cur.status
                if (
                    st
                    and (st.observed_generation or 0) >= (cur.metadata.generation or 0)
                    and (st.updated_replicas or 0) == desired
                    and (st.ready_replicas or 0) == desired
                    and (st.replicas or 0) == desired
                ):
                    time.sleep(2.0)
                    break
            return {"reset": True, "method": "pod_roll", "pods": [p.metadata.name for p in pods]}
    except Exception as exc:
        logger.debug("Prefix cache reset skipped for target %s: %s", target.id, exc)
        return {"reset": False, "method": "skipped", "reason": str(exc)[:200]}
    return {"reset": False, "method": "unsupported", "pods": []}


def build_simulator_manifests(
    *,
    simulator_engine: str = "llm-d-sim",
    replicas: int = 3,
    model: str = "Qwen/Qwen3-0.6B",
    image: str | None = None,
    image_pull_secrets: list[str] | None = None,
    kv_cache_size: int = 8192,
    block_size: int = 64,
    time_to_first_token_ms: int = 40,
    inter_token_latency_ms: int = 8,
    speedup_ratio: float = 1.0,
    hardware_profile: str | None = None,
    render_url: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Build OpenShift restricted-v2 compliant K8s manifests for llm-d-sim v1.1.0 or nvidia-dynamo-mocker 1.7.1."""
    if simulator_engine not in ("llm-d-sim", "nvidia-dynamo-mocker"):
        raise BadRequestError(f"Unsupported simulator_engine: {simulator_engine!r}")

    effective_image = (
        image
        or (DEFAULT_NVIDIA_DYNAMO_MOCKER_IMAGE if simulator_engine == "nvidia-dynamo-mocker" else DEFAULT_LLM_D_SIM_IMAGE)
    ).strip()

    labels = {
        "app": SIMULATOR_SERVICE,
        "app.kubernetes.io/name": SIMULATOR_SERVICE,
        "app.kubernetes.io/managed-by": "bnk-forge",
        "forge.f5.com/simulator-engine": simulator_engine,
    }
    downward_env = [
        {"name": "POD_IP", "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}}},
        {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
        {"name": "POD_NAMESPACE", "valueFrom": {"fieldRef": {"fieldPath": "metadata.namespace"}}},
        {"name": "HOME", "value": "/tmp"},
        {"name": "HF_HOME", "value": "/tmp/.cache"},
    ]
    container_sec_ctx = {
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }

    if simulator_engine == "nvidia-dynamo-mocker":
        dyn_env = [*downward_env, {"name": "DYN_FILE_KV", "value": "/tmp/dynamo-kv"}]
        mocker_cmd = [
            "python3", "-m", "dynamo.mocker",
            "--model-path", model,
            "--discovery-backend", "file",
            "--block-size", str(block_size),
            "--num-gpu-blocks-override", str(kv_cache_size),
            "--speedup-ratio", str(speedup_ratio),
            "--event-plane", "zmq",
            "--zmq-kv-events-ports", str(F5_EPP_KV_EVENTS_PORT),
        ]
        if hardware_profile:
            prof_path = (
                hardware_profile
                if "/" in hardware_profile
                else f"/workspace/components/src/dynamo/planner/tests/data/profiling_results/{hardware_profile}"
            )
            mocker_cmd.extend(["--planner-profile-data", prof_path])

        containers = [
            {
                "name": "dynamo-frontend",
                "image": effective_image,
                "imagePullPolicy": "IfNotPresent",
                "command": ["python3", "-m", "dynamo.frontend", "--http-port", "8000", "--discovery-backend", "file"],
                "env": dyn_env,
                "ports": [{"name": "http", "containerPort": 8000, "protocol": "TCP"}],
                "securityContext": container_sec_ctx,
                "resources": {"requests": {"cpu": "250m", "memory": "512Mi"}, "limits": {"cpu": "2", "memory": "2Gi"}},
                "volumeMounts": [
                    {"name": "dynamo-kv", "mountPath": "/tmp/dynamo-kv"},
                    {"name": "tmp", "mountPath": "/tmp"},
                ],
            },
            {
                "name": "dynamo-mocker",
                "image": effective_image,
                "imagePullPolicy": "IfNotPresent",
                "command": mocker_cmd,
                "env": dyn_env,
                "ports": [{"name": "kv-events", "containerPort": F5_EPP_KV_EVENTS_PORT, "protocol": "TCP"}],
                "securityContext": container_sec_ctx,
                "resources": {"requests": {"cpu": "250m", "memory": "512Mi"}, "limits": {"cpu": "2", "memory": "2Gi"}},
                "volumeMounts": [
                    {"name": "dynamo-kv", "mountPath": "/tmp/dynamo-kv"},
                    {"name": "tmp", "mountPath": "/tmp"},
                ],
            },
        ]
        volumes = [{"name": "dynamo-kv", "emptyDir": {}}, {"name": "tmp", "emptyDir": {}}]
    else:
        prefill_overhead_ms = max(5, time_to_first_token_ms // 2)
        sim_args = [
            f"--model={model}",
            "--port=8000",
            "--enable-kvcache=true",
            f"--kv-cache-size={kv_cache_size}",
            f"--block-size={block_size}",
            "--hash-seed=forge-kv-seed",
            "--max-model-len=16384",
            "--max-num-seqs=64",
            "--kv-event-flush-interval=50ms",
            f"--zmq-endpoint=tcp://*:{F5_EPP_KV_EVENTS_PORT}",
            f"--kv-events-replay-endpoint=tcp://*:{F5_EPP_KV_EVENTS_PORT + 1}",
            f"--prefill-overhead={prefill_overhead_ms}ms",
            "--prefill-time-per-token=2ms",
            f"--inter-token-latency={inter_token_latency_ms}ms",
        ]
        if render_url:
            sim_args.append(f"--render-url={render_url}")
        containers = [
            {
                "name": "llm-d-sim",
                "image": effective_image,
                "imagePullPolicy": "IfNotPresent",
                "args": sim_args,
                "env": downward_env,
                "ports": [
                    {"name": "http", "containerPort": 8000, "protocol": "TCP"},
                    {"name": "kv-events", "containerPort": F5_EPP_KV_EVENTS_PORT, "protocol": "TCP"},
                    {"name": "kv-replay", "containerPort": F5_EPP_KV_EVENTS_PORT + 1, "protocol": "TCP"},
                ],
                "securityContext": container_sec_ctx,
                "resources": {"requests": {"cpu": "200m", "memory": "256Mi"}, "limits": {"cpu": "2", "memory": "1Gi"}},
                "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}],
            }
        ]
        volumes = [{"name": "tmp", "emptyDir": {}}]

    pod_spec: dict[str, Any] = {
        "automountServiceAccountToken": False,
        "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
        "containers": containers,
        "volumes": volumes,
    }
    if image_pull_secrets:
        pod_spec["imagePullSecrets"] = [{"name": s} for s in image_pull_secrets]

    manifests = [
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": SIMULATOR_NAMESPACE, "labels": {"app.kubernetes.io/managed-by": "bnk-forge"}},
        },
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": SIMULATOR_DEPLOYMENT, "namespace": SIMULATOR_NAMESPACE, "labels": labels},
            "spec": {
                "replicas": replicas,
                "selector": {"matchLabels": {"app": SIMULATOR_SERVICE}},
                "template": {"metadata": {"labels": labels}, "spec": pod_spec},
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": SIMULATOR_SERVICE, "namespace": SIMULATOR_NAMESPACE, "labels": labels},
            "spec": {
                "type": "ClusterIP",
                "selector": {"app": SIMULATOR_SERVICE},
                "ports": [
                    {"name": "http", "port": 8000, "targetPort": 8000, "protocol": "TCP"},
                    {"name": "kv-events", "port": F5_EPP_KV_EVENTS_PORT, "targetPort": F5_EPP_KV_EVENTS_PORT, "protocol": "TCP"},
                ],
            },
        },
    ]
    return manifests, effective_image


def _discover_benchmark_crd_names(api_client: Any) -> set[str]:
    """Check benchmark-relevant CRDs via tiny /apis/<group>/<version> discovery (<4 KB vs ~50 MB CRD schemas)."""
    probes = (
        ("gateway.networking.k8s.io", "v1", "gateways", "gateways.gateway.networking.k8s.io"),
        ("inference.networking.k8s.io", "v1", "inferencepools", "inferencepools.inference.networking.k8s.io"),
        ("inference.networking.x-k8s.io", "v1alpha1", "inferencepools", "inferencepools.inference.networking.x-k8s.io"),
        ("inference.k8s.f5.com", "v1alpha1", "f5-epps", "f5-epps.inference.k8s.f5.com"),
        ("k8s.f5.com", "v1", "aigateways", "aigateways.k8s.f5.com"),
    )
    found: set[str] = set()
    for group, ver, plural, crd_name in probes:
        try:
            raw = api_client.call_api(
                f"/apis/{group}/{ver}",
                "GET",
                auth_settings=["BearerToken"],
                response_type="object",
                _return_http_data_only=True,
                _request_timeout=8,
            )
            resources = (raw.get("resources") or []) if isinstance(raw, dict) else []
            if any(isinstance(r, dict) and r.get("name") == plural for r in resources):
                found.add(crd_name)
        except Exception:
            continue
    return found


def _select_gateway_listener_for_namespace(
    listeners: list[Any], *, gw_namespace: str, route_namespace: str
) -> tuple[dict[str, Any] | None, bool]:
    """Choose the best Gateway listener for route_namespace, returning (listener, allows_namespace)."""
    valid = [item for item in (listeners or []) if isinstance(item, dict)]
    if not valid:
        return None, False

    def _allows_ns(listener: dict[str, Any]) -> bool:
        if gw_namespace == route_namespace:
            return True
        from_mode = (((listener.get("allowedRoutes") or {}).get("namespaces") or {}).get("from")) or "Same"
        return str(from_mode) == "All"

    def _rank(listener: dict[str, Any]) -> tuple[int, int]:
        proto = str(listener.get("protocol") or "HTTP").upper()
        allows = 0 if _allows_ns(listener) else 1
        is_https = 1 if proto in ("HTTPS", "TLS") else 0
        return (allows, is_https)

    chosen = min(valid, key=_rank)
    return chosen, _allows_ns(chosen)


def deploy_gpu_simulator(db: Session, cluster_id: int, req_data: dict[str, Any]) -> dict[str, Any]:
    """Deploy CPU-only KV-cache-aware GPU simulator + Target + Baseline & F5EPP ProxyDeployments."""
    from services.benchmark_agent_provision_service import apply_cluster_manifests

    cluster = KubernetesService(db).get_cluster(cluster_id)
    sim_engine = req_data.get("simulator_engine") or "llm-d-sim"
    replicas = int(req_data.get("replicas") or 3)
    model = str(req_data.get("model") or "Qwen/Qwen3-0.6B")
    block_size = int(req_data.get("block_size") or 16)
    speedup_ratio = float(req_data.get("speedup_ratio") or 1.0)
    hardware_profile = req_data.get("hardware_profile")

    manifests, effective_image = build_simulator_manifests(
        simulator_engine=sim_engine,
        replicas=replicas,
        model=model,
        image=req_data.get("image"),
        image_pull_secrets=req_data.get("image_pull_secrets"),
        kv_cache_size=int(req_data.get("kv_cache_size") or 8192),
        block_size=block_size,
        time_to_first_token_ms=int(req_data.get("time_to_first_token_ms") or 40),
        inter_token_latency_ms=int(req_data.get("inter_token_latency_ms") or 8),
        speedup_ratio=speedup_ratio,
        hardware_profile=hardware_profile,
        render_url=req_data.get("render_url"),
    )

    # Check if an F5 BNK Gateway is present on the cluster to wire baseline + F5EPP HTTPRoutes
    gw_info: dict[str, Any] | None = None
    has_f5_epp_crd = False
    pool_api_version = "inference.networking.k8s.io/v1"
    copied_pull_secrets: list[dict[str, Any]] = []
    try:
        api_client = KubernetesService(db).load_kubeconfig(cluster)
        custom = k8s_client.CustomObjectsApi(api_client)
        core = k8s_client.CoreV1Api(api_client)
        from services.proxy_discovery_service import _safe_list_all_custom, _safe_list_cluster_custom

        gcs = _safe_list_cluster_custom(custom, group="gateway.networking.k8s.io", version="v1", plural="gatewayclasses")
        f5_gc_names = {
            (gc.get("metadata") or {}).get("name")
            for gc in gcs
            if any(m in ((gc.get("spec") or {}).get("controllerName") or "").lower() for m in ("f5", "bigip", "bnk", "cne"))
        }
        gws = _safe_list_all_custom(custom, group="gateway.networking.k8s.io", version="v1", plural="gateways")
        candidates: list[tuple[int, dict[str, Any]]] = []
        for gw in gws:
            meta = gw.get("metadata") or {}
            spec = gw.get("spec") or {}
            if req_data.get("gateway_name") and meta.get("name") != req_data["gateway_name"]:
                continue
            if req_data.get("gateway_namespace") and meta.get("namespace") != req_data["gateway_namespace"]:
                continue
            if not req_data.get("gateway_name") and f5_gc_names and spec.get("gatewayClassName") not in f5_gc_names:
                continue
            addrs = ((gw.get("status") or {}).get("addresses") or []) or (spec.get("addresses") or [])
            vip = addrs[0].get("value") if addrs and isinstance(addrs[0], dict) else None
            gw_ns = str(meta.get("namespace") or "default")
            chosen_listener, allows_ns = _select_gateway_listener_for_namespace(
                spec.get("listeners") or [], gw_namespace=gw_ns, route_namespace=SIMULATOR_NAMESPACE
            )
            if vip and chosen_listener:
                proto = str(chosen_listener.get("protocol") or "HTTP").upper()
                candidates.append(
                    (
                        0 if allows_ns else 1,
                        {
                            "name": meta.get("name"),
                            "namespace": gw_ns,
                            "vip": vip,
                            "port": int(chosen_listener.get("port") or 80),
                            "scheme": "https" if proto in ("HTTPS", "TLS") else "http",
                            "section_name": chosen_listener.get("name"),
                        },
                    )
                )
        if candidates:
            candidates.sort(key=lambda item: item[0])
            gw_info = candidates[0][1]

        crd_names = _discover_benchmark_crd_names(api_client)
        has_f5_epp_crd = "f5-epps.inference.k8s.f5.com" in crd_names
        if "inferencepools.inference.networking.k8s.io" not in crd_names and "inferencepools.inference.networking.x-k8s.io" in crd_names:
            pool_api_version = "inference.networking.x-k8s.io/v1alpha1"

        if has_f5_epp_crd and req_data.get("deploy_f5_epp", True):
            cnes = _safe_list_all_custom(custom, group="k8s.f5.com", version="v1", plural="cneinstances")
            seen_secrets: set[str] = set()
            for cne in cnes:
                cne_ns = str(((cne.get("metadata") or {}).get("namespace")) or "f5-cne-system")
                pull_refs = (((cne.get("spec") or {}).get("registry") or {}).get("imagePullSecrets")) or []
                for ref in pull_refs:
                    sec_name = str((ref.get("name") if isinstance(ref, dict) else "") or "").strip()
                    if not sec_name or sec_name in seen_secrets:
                        continue
                    try:
                        existing_dst = core.read_namespaced_secret(sec_name, SIMULATOR_NAMESPACE, _request_timeout=8)
                        dst_labels = (existing_dst.metadata.labels or {}) if existing_dst and existing_dst.metadata else {}
                        if dst_labels.get("forge.f5.com/copied-pull-secret") != "true":
                            seen_secrets.add(sec_name)
                            continue
                    except Exception:
                        pass
                    try:
                        src_sec = core.read_namespaced_secret(sec_name, cne_ns, _request_timeout=8)
                        copied_pull_secrets.append(
                            {
                                "apiVersion": "v1",
                                "kind": "Secret",
                                "metadata": {
                                    "name": sec_name,
                                    "namespace": SIMULATOR_NAMESPACE,
                                    "labels": {
                                        "app.kubernetes.io/managed-by": "bnk-forge",
                                        "forge.f5.com/copied-pull-secret": "true",
                                    },
                                },
                                "type": src_sec.type,
                                "data": dict(src_sec.data or {}),
                            }
                        )
                        seen_secrets.add(sec_name)
                    except Exception:
                        continue
    except Exception as exc:
        logger.debug("Gateway/CRD inspection during simulator deploy on cluster %s: %s", cluster.id, exc)

    if copied_pull_secrets:
        manifests = [manifests[0], *copied_pull_secrets, *manifests[1:]]

    baseline_host = f"sim-baseline-c{cluster.id}.forge.local"
    epp_release = f"sim-epp-c{cluster.id}"
    epp_host = f"{epp_release}.forge.local"
    if gw_info:
        base_parent_ref: dict[str, Any] = {"name": gw_info["name"], "namespace": gw_info["namespace"]}
        if gw_info.get("section_name"):
            base_parent_ref["sectionName"] = gw_info["section_name"]
        manifests.append({
            "apiVersion": "gateway.networking.k8s.io/v1",
            "kind": "HTTPRoute",
            "metadata": {"name": f"sim-baseline-c{cluster.id}", "namespace": SIMULATOR_NAMESPACE, "labels": {"app.kubernetes.io/managed-by": "bnk-forge"}},
            "spec": {
                "parentRefs": [base_parent_ref],
                "hostnames": [baseline_host],
                "rules": [{
                    "matches": [{"path": {"type": "PathPrefix", "value": "/"}}],
                    "backendRefs": [{"kind": "Service", "name": SIMULATOR_SERVICE, "port": 8000}],
                }],
            },
        })
        if req_data.get("deploy_f5_epp", True) and has_f5_epp_crd:
            epp_docs = list(yaml.safe_load_all(_build_f5_epp_manifest(
                epp_release, SIMULATOR_NAMESPACE, {"app": SIMULATOR_SERVICE}, 8000,
                block_size, model if "/" in model else None, model, None,
                gw_info["name"], gw_info["namespace"], epp_host,
                pool_api_version=pool_api_version, gw_section_name=gw_info.get("section_name"),
            )))
            manifests.extend(d for d in epp_docs if isinstance(d, dict))

    apply_cluster_manifests(db, cluster, manifests, namespace=SIMULATOR_NAMESPACE)

    svc_url = f"http://{SIMULATOR_SERVICE}.{SIMULATOR_NAMESPACE}.svc.cluster.local:8000"
    target_name = f"gpu-sim-{cluster.name}"[:250]
    target = (
        db.query(BenchmarkTarget)
        .filter(BenchmarkTarget.cluster_id == cluster.id, BenchmarkTarget.llm_namespace == SIMULATOR_NAMESPACE)
        .first()
    )
    target_tags = {
        "is_simulated_gpu": True,
        "simulator_engine": sim_engine,
        "replicas": replicas,
        "speedup_ratio": speedup_ratio,
        "hardware_profile": hardware_profile,
        "upstream_service": SIMULATOR_SERVICE,
        "upstream_port": 8000,
    }
    if not target:
        target = BenchmarkTarget(
            name=target_name,
            description=f"Simulated GPU pool ({sim_engine}, {replicas} replicas) on {cluster.name}",
            cluster_id=cluster.id,
            llm_base_url=svc_url,
            llm_model=model,
            llm_namespace=SIMULATOR_NAMESPACE,
            llm_endpoint="/v1/chat/completions",
            proxy_namespace="perf-proxies",
            status="ready",
            tags=target_tags,
        )
        db.add(target)
        db.flush()
    else:
        target.llm_base_url = svc_url
        target.llm_model = model
        target.status = "ready"
        target.tags = {**(target.tags if isinstance(target.tags, dict) else {}), **target_tags}
        db.flush()

    def _upsert_proxy(ptype: str, purl: str, rinfo: dict[str, Any], rel: str | None = None) -> ProxyDeployment:
        row = (
            db.query(ProxyDeployment)
            .filter(ProxyDeployment.target_id == target.id, ProxyDeployment.proxy_type == ptype)
            .first()
        )
        if not row:
            row = ProxyDeployment(
                target_id=target.id,
                proxy_type=ptype,
                helm_release=rel,
                proxy_url=purl,
                external_url=purl,
                routing_info=rinfo,
                status=ProxyDeploymentStatus.READY,
                status_message="Configured by Forge GPU Simulator",
                deployed_at=datetime.now(UTC),
            )
            db.add(row)
            db.flush()
        else:
            row.proxy_url = purl
            row.external_url = purl
            row.helm_release = rel or row.helm_release
            row.routing_info = rinfo
            row.status = ProxyDeploymentStatus.READY
            row.deployed_at = datetime.now(UTC)
            db.flush()
        return row

    if gw_info:
        gw_url = f"{gw_info['scheme']}://{gw_info['vip']}:{gw_info['port']}"
        base_rinfo: dict[str, Any] = {
            "epp": "none (baseline round-robin Service)",
            "host_header": baseline_host,
            "simulator_engine": sim_engine,
            **({"tls": True} if gw_info["scheme"] == "https" else {}),
        }
        base_proxy = _upsert_proxy("f5-bnk", gw_url, base_rinfo, rel=f"sim-baseline-c{cluster.id}")
    else:
        base_proxy = _upsert_proxy(
            "f5-bnk",
            svc_url,
            {"epp": "none (direct ClusterIP baseline)", "simulator_engine": sim_engine},
        )

    epp_proxy = None
    if gw_info and req_data.get("deploy_f5_epp", True) and has_f5_epp_crd:
        gw_url = f"{gw_info['scheme']}://{gw_info['vip']}:{gw_info['port']}"
        epp_rinfo: dict[str, Any] = {
            "epp": f"F5 Endpoint Picker (F5EPP {epp_release}-epp, InferencePool {epp_release})",
            "host_header": epp_host,
            "kv_events": f"ZMQ :{F5_EPP_KV_EVENTS_PORT}",
            "simulator_engine": sim_engine,
            **({"tls": True} if gw_info["scheme"] == "https" else {}),
        }
        epp_proxy = _upsert_proxy("f5-bnk-epp", gw_url, epp_rinfo, rel=epp_release)

    db.commit()
    return {
        "cluster_id": cluster.id,
        "cluster_name": cluster.name,
        "namespace": SIMULATOR_NAMESPACE,
        "deployment_name": SIMULATOR_DEPLOYMENT,
        "service_name": SIMULATOR_SERVICE,
        "simulator_engine": sim_engine,
        "replicas": replicas,
        "model": model,
        "image": effective_image,
        "speedup_ratio": speedup_ratio if sim_engine == "nvidia-dynamo-mocker" else None,
        "hardware_profile": hardware_profile,
        "target_id": target.id,
        "baseline_proxy_id": base_proxy.id,
        "epp_proxy_id": epp_proxy.id if epp_proxy else None,
        "is_simulated_gpu": True,
        "status": "deployed",
        "message": f"Deployed {sim_engine} ({replicas} replicas) in {SIMULATOR_NAMESPACE} on {cluster.name}",
    }


def undeploy_gpu_simulator(db: Session, cluster_id: int) -> dict[str, Any]:
    """Remove the Forge GPU simulator + its HTTPRoutes / F5EPP / InferencePool from forge-benchmarks."""
    from services.benchmark_agent_provision_service import delete_cluster_manifests

    cluster = KubernetesService(db).get_cluster(cluster_id)
    epp_release = f"sim-epp-c{cluster.id}"
    manifests = [
        {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "HTTPRoute", "metadata": {"name": f"sim-baseline-c{cluster.id}", "namespace": SIMULATOR_NAMESPACE}},
        {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "HTTPRoute", "metadata": {"name": epp_release, "namespace": SIMULATOR_NAMESPACE}},
        {"apiVersion": "inference.k8s.f5.com/v1alpha1", "kind": "F5EPP", "metadata": {"name": f"{epp_release}-epp", "namespace": SIMULATOR_NAMESPACE}},
        {"apiVersion": "inference.networking.k8s.io/v1", "kind": "InferencePool", "metadata": {"name": epp_release, "namespace": SIMULATOR_NAMESPACE}},
        {"apiVersion": "v1", "kind": "Service", "metadata": {"name": SIMULATOR_SERVICE, "namespace": SIMULATOR_NAMESPACE}},
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": SIMULATOR_DEPLOYMENT, "namespace": SIMULATOR_NAMESPACE}},
    ]
    delete_cluster_manifests(db, cluster, manifests, namespace=SIMULATOR_NAMESPACE)
    try:
        api_client = KubernetesService(db).load_kubeconfig(cluster)
        core = k8s_client.CoreV1Api(api_client)
        copied = core.list_namespaced_secret(
            SIMULATOR_NAMESPACE, label_selector="forge.f5.com/copied-pull-secret=true", _request_timeout=8
        )
        for sec in copied.items or []:
            core.delete_namespaced_secret(sec.metadata.name, SIMULATOR_NAMESPACE, _request_timeout=8)
    except Exception:
        pass

    targets = (
        db.query(BenchmarkTarget)
        .filter(BenchmarkTarget.cluster_id == cluster.id, BenchmarkTarget.llm_namespace == SIMULATOR_NAMESPACE)
        .all()
    )
    for t in targets:
        db.query(ProxyDeployment).filter(ProxyDeployment.target_id == t.id).delete(synchronize_session=False)
        db.delete(t)
    db.commit()

    return {
        "cluster_id": cluster.id,
        "cluster_name": cluster.name,
        "namespace": SIMULATOR_NAMESPACE,
        "deployment_name": SIMULATOR_DEPLOYMENT,
        "service_name": SIMULATOR_SERVICE,
        "simulator_engine": "llm-d-sim",
        "replicas": 0,
        "is_simulated_gpu": True,
        "status": "undeployed",
        "message": f"Removed GPU simulator from {cluster.name}/{SIMULATOR_NAMESPACE}",
    }


def get_cluster_benchmark_readiness(db: Session, cluster_id: int) -> dict[str, Any]:
    """Inspect a cluster's BNK 2.4.3 F5EPP + AI Inference CRDs, GPU capacity, simulator, and in-cluster agent."""
    from models.benchmark import BenchmarkAgent
    from models.enums import BenchmarkAgentStatus
    from services.benchmark_agent_provision_service import INCLUSTER_AGENT_DEPLOYMENT, INCLUSTER_AGENT_NAMESPACE
    from services.proxy_discovery_service import _safe_list_all_custom

    cluster = KubernetesService(db).get_cluster(cluster_id)
    agent_row = db.query(BenchmarkAgent).filter(BenchmarkAgent.name == f"incluster-cluster-{cluster.id}").first()
    agent_connected = bool(agent_row and agent_row.status in (BenchmarkAgentStatus.CONNECTED, BenchmarkAgentStatus.RUNNING))
    agent_deployed = bool(agent_row and agent_row.provision_status == "incluster")

    has_gw = False
    pool_groups: list[str] = []
    has_f5_epp_crd = False
    has_aigw_crd = False
    f5_epps: list[dict] = []
    pools: list[dict] = []
    aigws: list[dict] = []
    gpu_cap = 0
    sim_deployed = False
    sim_engine: str | None = None

    sim_target = (
        db.query(BenchmarkTarget)
        .filter(BenchmarkTarget.cluster_id == cluster.id, BenchmarkTarget.llm_namespace == SIMULATOR_NAMESPACE)
        .first()
    )
    if sim_target and isinstance(sim_target.tags, dict):
        sim_engine = sim_target.tags.get("simulator_engine")

    try:
        api_client = KubernetesService(db).load_kubeconfig(cluster)
        custom = k8s_client.CustomObjectsApi(api_client)
        core = k8s_client.CoreV1Api(api_client)
        apps = k8s_client.AppsV1Api(api_client)

        crd_names = _discover_benchmark_crd_names(api_client)
        has_gw = "gateways.gateway.networking.k8s.io" in crd_names
        if "inferencepools.inference.networking.k8s.io" in crd_names:
            pool_groups.append("inference.networking.k8s.io/v1")
        if "inferencepools.inference.networking.x-k8s.io" in crd_names:
            pool_groups.append("inference.networking.x-k8s.io/v1alpha1")
        has_f5_epp_crd = "f5-epps.inference.k8s.f5.com" in crd_names
        has_aigw_crd = "aigateways.k8s.f5.com" in crd_names

        if has_f5_epp_crd:
            for item in _safe_list_all_custom(custom, group="inference.k8s.f5.com", version="v1alpha1", plural="f5-epps"):
                meta = item.get("metadata") or {}
                conds = (item.get("status") or {}).get("conditions") or []
                avail = any(c.get("type") == "Available" and c.get("status") == "True" for c in conds)
                f5_epps.append({"name": meta.get("name"), "namespace": meta.get("namespace"), "available": avail})

        for grp_ver in pool_groups:
            grp, ver = grp_ver.split("/", 1)
            for item in _safe_list_all_custom(custom, group=grp, version=ver, plural="inferencepools"):
                meta = item.get("metadata") or {}
                pools.append({"name": meta.get("name"), "namespace": meta.get("namespace"), "api_version": grp_ver})

        if has_aigw_crd:
            for item in _safe_list_all_custom(custom, group="k8s.f5.com", version="v1", plural="aigateways"):
                meta = item.get("metadata") or {}
                aigws.append({"name": meta.get("name"), "namespace": meta.get("namespace")})

        for node in core.list_node(_request_timeout=10).items or []:
            cap = (node.status.capacity or {}) if node.status else {}
            raw_gpu = cap.get("nvidia.com/gpu") or "0"
            if str(raw_gpu).isdigit():
                gpu_cap += int(raw_gpu)

        for dep in apps.list_namespaced_deployment(INCLUSTER_AGENT_NAMESPACE, _request_timeout=10).items or []:
            dname = dep.metadata.name
            if dname == SIMULATOR_DEPLOYMENT:
                sim_deployed = True
                sim_engine = (dep.metadata.labels or {}).get("forge.f5.com/simulator-engine") or sim_engine or "llm-d-sim"
            elif dname == INCLUSTER_AGENT_DEPLOYMENT:
                agent_deployed = True
    except Exception as exc:
        logger.debug("Cluster benchmark readiness live scan skipped/partial for cluster %s: %s", cluster.id, exc)

    epp_ready = bool(has_f5_epp_crd and pool_groups and (gpu_cap > 0 or sim_deployed))
    if not agent_deployed and not agent_connected:
        rec = "Deploy In-Cluster Benchmark Agent (zero SSH required)"
    elif gpu_cap == 0 and not sim_deployed:
        rec = "Deploy 1-Click CPU-Only GPU Simulator (llm-d-sim v1.1.0 or nvidia-dynamo-mocker 1.7.1)"
    elif has_f5_epp_crd and not f5_epps:
        rec = "Deploy F5EPP + InferencePool route or run BNK 2.4.3 F5EPP Prefix-Cache A/B blueprint"
    else:
        rec = "Ready to run BNK 2.4.3 F5EPP A/B benchmark blueprint"

    return {
        "cluster_id": cluster.id,
        "cluster_name": cluster.name,
        "project_id": cluster.project_id,
        "bnk_version": getattr(cluster, "bnk_version", None),
        "has_gateway_api": has_gw,
        "has_inference_pool_crd": bool(pool_groups),
        "inference_pool_api_groups": pool_groups,
        "has_f5_epp_crd": has_f5_epp_crd,
        "has_aigateway_crd": has_aigw_crd,
        "f5_epps": f5_epps,
        "inference_pools": pools,
        "ai_gateways": aigws,
        "gpu_capacity": gpu_cap,
        "simulator_deployed": sim_deployed,
        "simulator_engine": sim_engine,
        "supported_simulator_engines": ["llm-d-sim", "nvidia-dynamo-mocker"],
        "incluster_agent_deployed": agent_deployed,
        "incluster_agent_connected": agent_connected,
        "epp_ready": epp_ready,
        "recommended_action": rec,
    }
