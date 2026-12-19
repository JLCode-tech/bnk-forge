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

from core.errors import AppError, BadRequestError, NotFoundError
from models.benchmark import BenchmarkTarget, ProxyDeployment
from models.enums import BenchmarkTargetStatus, ProxyDeploymentStatus
from services.cluster_utils import kubeconfig_for_cluster
from services.entity_lock import EntityLock, set_locked_entity_fields
from services.helm_service import HelmService
from services.kubernetes_service import KubernetesService
from services.proxy_discovery_service import _resolve_external_url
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

EPP_GRPC_PORT = 9002
EPP_HEALTH_PORT = 9003
EPP_METRICS_PORT = 9090
PROXY_LISTEN_PORT = 10080

# CPU-only KV-cache-aware GPU simulator defaults:
#   1. "llm-d-sim" (default): ghcr.io/llm-d/llm-d-inference-sim:v1.1.0 (native ZMQ KV events)
#   2. "nvidia-dynamo-mocker": nvcr.io/nvidia/ai-dynamo/dynamo-planner:1.7.1 (ZMQ file-discovery mode)
DEFAULT_LLM_D_SIM_IMAGE = os.environ.get("LLM_D_SIM_IMAGE", "ghcr.io/llm-d/llm-d-inference-sim:v1.1.0")
DEFAULT_NVIDIA_DYNAMO_MOCKER_IMAGE = os.environ.get(
    "NVIDIA_DYNAMO_MOCKER_IMAGE", "nvcr.io/nvidia/ai-dynamo/dynamo-planner:1.7.1"
)
DYNAMO_MOCKER_IMAGE_NAME = "dynamo-planner"
LLM_D_SIM_IMAGE_NAME = "llm-d-inference-sim"
SIMULATOR_NAMESPACE = "forge-benchmarks"
SIMULATOR_DEPLOYMENT = "forge-vllm-sim"
SIMULATOR_SERVICE = "forge-vllm-sim"
F5_EPP_KV_EVENTS_PORT = 20080
F5_EPP_CRD_NAME = "f5-epps.inference.k8s.f5.com"
GIE_POOL_V1_CRD_NAME = "inferencepools.inference.networking.k8s.io"
GIE_POOL_X_CRD_NAME = "inferencepools.inference.networking.x-k8s.io"

# Bundled offline GIE InferencePool v1 CRD (zero runtime github.com dependency for air-gapped clusters).
_BUNDLED_GIE_INFERENCEPOOL_CRD_YAML = """apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: inferencepools.inference.networking.k8s.io
  annotations:
    api-approved.kubernetes.io: https://github.com/kubernetes-sigs/gateway-api-inference-extension
spec:
  group: inference.networking.k8s.io
  names:
    kind: InferencePool
    listKind: InferencePoolList
    plural: inferencepools
    singular: inferencepool
  scope: Namespaced
  versions:
    - name: v1
      served: true
      storage: true
      subresources:
        status: {}
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
"""


class TargetRouting(NamedTuple):
    """What the target's Service and pods say about routing to them (see _discover_target_routing)."""

    match_labels: dict[str, str]
    kv_port: int | None = None
    hf_model: str | None = None
    pod_port: int | None = None
    served_model: str | None = None
    simulator: bool = False


class ProxyDeployService:
    """Wire / undeploy Native F5 BNK routes, Direct K8s baselines, and External proxies."""

    def __init__(self, db: Session):
        self.db = db
        self.helm = HelmService(db)

    # ------------------------------------------------------------------
    # Public API (called by Celery tasks and synchronous instant arms)
    # ------------------------------------------------------------------

    def deploy(
        self,
        proxy_id: int,
        *,
        lock: EntityLock | None = None,
        on_status: Any = None,
    ) -> ProxyDeployment:
        """Deploy/wire a proxy route (`f5-bnk`, `f5-bnk-epp`, `f5-aigateway`, `direct`, `external`)."""
        deploy = self._get_deploy(proxy_id)
        target = self._get_target(deploy.target_id)
        cluster = self._get_cluster(target.cluster_id)

        self._emit(on_status, f"Starting wire/deploy: {deploy.proxy_type} → target '{target.name}'")
        self._write(deploy, lock, status=ProxyDeploymentStatus.DEPLOYING, status_message="Wiring route in progress")

        if deploy.proxy_type == "f5-bnk-epp":
            return self._deploy_f5_epp(deploy, target, cluster, lock, on_status)
        if deploy.proxy_type == "f5-bnk":
            return self._deploy_f5_bnk(deploy, target, cluster, lock, on_status)
        if deploy.proxy_type == "f5-aigateway":
            return self._deploy_f5_aigateway(deploy, target, cluster, lock, on_status)
        if deploy.proxy_type == "direct":
            return self._deploy_direct(deploy, target, lock, on_status)
        if deploy.proxy_type == "external":
            return self._deploy_external(deploy, target, cluster, lock, on_status)

        msg = (
            f"Proxy type '{deploy.proxy_type}' is no longer deployed via 3rd-party Helm charts; "
            "use Native F5 ('f5-bnk', 'f5-bnk-epp', 'f5-aigateway'), 'direct', or 'external'."
        )
        self._write(deploy, lock, status=ProxyDeploymentStatus.FAILED, status_message=msg)
        self._emit(on_status, msg)
        raise BadRequestError(msg, code="UNSUPPORTED_PROXY_DEPLOY")

    def undeploy(
        self,
        proxy_id: int,
        *,
        lock: EntityLock | None = None,
        on_status: Any = None,
    ) -> ProxyDeployment:
        """Remove Forge-managed K8s route resources or detach virtual/external proxy rows."""
        deploy = self._get_deploy(proxy_id)
        target = self._get_target(deploy.target_id)
        cluster = self._get_cluster(target.cluster_id)

        rinfo = deploy.routing_info if isinstance(deploy.routing_info, dict) else {}
        if deploy.status == ProxyDeploymentStatus.DISCOVERED or rinfo.get("is_external") or deploy.proxy_type in ("direct", "external", "nodeport"):
            self._write(
                deploy,
                lock,
                status=ProxyDeploymentStatus.UNINSTALLED,
                status_message="Detached proxy reference (cluster resources untouched)",
                proxy_url=None,
                external_url=None,
                deployed_at=None,
            )
            self._emit(on_status, "Detached proxy reference")
            return deploy

        if deploy.proxy_type == "f5-bnk-epp":
            return self._undeploy_f5_epp(deploy, target, cluster, lock, on_status)
        if deploy.proxy_type == "f5-bnk":
            return self._undeploy_f5_bnk(deploy, target, cluster, lock, on_status)
        if deploy.proxy_type == "f5-aigateway":
            return self._undeploy_f5_aigateway(deploy, target, cluster, lock, on_status)

        # Historical 3rd-party Helm release fallback cleanup
        release = deploy.helm_release
        if not release:
            self._write(
                deploy,
                lock,
                status=ProxyDeploymentStatus.UNINSTALLED,
                status_message="No Helm release to uninstall",
            )
            return deploy

        self._emit(on_status, f"Uninstalling legacy Helm release={release}")
        self._write(deploy, lock, status=ProxyDeploymentStatus.UNINSTALLING, status_message="Helm uninstall in progress")
        try:
            namespace = target.proxy_namespace or "perf-proxies"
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
            return deploy
        except Exception as exc:
            self._write(
                deploy,
                lock,
                status=ProxyDeploymentStatus.FAILED,
                status_message=f"Helm uninstall error: {exc}",
            )
            raise

    def _uninstall_release(self, **kwargs: Any) -> None:
        """``helm uninstall`` that treats an already-removed release as uninstalled."""
        try:
            self.helm.uninstall_release(**kwargs)
        except RuntimeError as exc:
            if "release: not found" not in str(exc):
                raise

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
    # Gateway selection helper (status.addresses + spec.addresses + listener namespace check)
    # ------------------------------------------------------------------

    def _find_bnk_gateway(
        self,
        api_client: Any,
        *,
        route_namespace: str,
        gateway_name: str | None = None,
        gateway_namespace: str | None = None,
        require_cross_ns: bool = True,
    ) -> dict[str, Any]:
        """Locate a BNK Gateway with a VIP (status or spec) and a listener compatible with route_namespace."""
        from services.proxy_discovery_service import _safe_list_all_custom, _safe_list_cluster_custom

        custom = k8s_client.CustomObjectsApi(api_client)
        gcs = _safe_list_cluster_custom(custom, group="gateway.networking.k8s.io", version="v1", plural="gatewayclasses")
        f5_gc_names = {
            (gc.get("metadata") or {}).get("name")
            for gc in gcs
            if any(m in ((gc.get("spec") or {}).get("controllerName") or "").lower() for m in ("f5", "bigip", "bnk", "cne"))
        }
        gws = _safe_list_all_custom(custom, group="gateway.networking.k8s.io", version="v1", plural="gateways")
        candidates: list[tuple[int, dict[str, Any]]] = []
        disallowed_details: list[str] = []

        for gw in gws:
            meta = gw.get("metadata") or {}
            spec = gw.get("spec") or {}
            name = str(meta.get("name") or "")
            gw_ns = str(meta.get("namespace") or "default")
            if gateway_name and name != gateway_name:
                continue
            if gateway_namespace and gw_ns != gateway_namespace:
                continue
            if not gateway_name and f5_gc_names and spec.get("gatewayClassName") not in f5_gc_names:
                continue
            addrs = ((gw.get("status") or {}).get("addresses") or []) or (spec.get("addresses") or [])
            vip = addrs[0].get("value") if addrs and isinstance(addrs[0], dict) else None
            if not vip:
                continue
            chosen_listener, allows_ns = _select_gateway_listener_for_namespace(
                spec.get("listeners") or [], gw_namespace=gw_ns, route_namespace=route_namespace
            )
            if not chosen_listener:
                continue
            if require_cross_ns and not allows_ns:
                disallowed_details.append(f"{gw_ns}/{name}")
                continue
            proto = str(chosen_listener.get("protocol") or "HTTP").upper()
            candidates.append(
                (
                    0 if gw_ns == route_namespace else 1,
                    {
                        "name": name,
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
            return candidates[0][1]

        if disallowed_details:
            raise RuntimeError(
                f"BNK Gateway(s) {', '.join(disallowed_details)} restrict allowedRoutes.namespaces.from='Same' "
                f"and cannot attach HTTPRoute in namespace '{route_namespace}'; allow 'All' namespaces on the "
                "Gateway listener or place the target in the Gateway namespace."
            )
        raise RuntimeError("No F5 BNK Gateway with a VIP on this cluster to attach the route to")

    # ------------------------------------------------------------------
    # 1. Native F5 BNK Baseline Route (f5-bnk)
    # ------------------------------------------------------------------

    def _deploy_f5_bnk(
        self,
        deploy: ProxyDeployment,
        target: BenchmarkTarget,
        cluster: Any,
        lock: EntityLock | None,
        on_status: Any,
    ) -> ProxyDeployment:
        """Create a baseline HTTPRoute ({release}.forge.local -> target Service) on a chosen BNK Gateway."""
        opts = deploy.helm_values if isinstance(deploy.helm_values, dict) else {}
        release = deploy.helm_release or _safe_release_name(deploy.proxy_type, target.name)
        self._write(deploy, lock, helm_release=release)
        route_ns = _route_namespace(target)
        applied_k8s = False
        try:
            svc_name = _backend_svc_name(target)
            svc_port = _backend_svc_port(target)
            api_client = KubernetesService(self.db).load_kubeconfig(cluster)
            gw = self._find_bnk_gateway(
                api_client,
                route_namespace=route_ns,
                gateway_name=opts.get("gateway_name"),
                gateway_namespace=opts.get("gateway_namespace"),
            )
            hostname = str(opts.get("hostname") or f"{release}.forge.local")
            parent_ref: dict[str, Any] = {"name": gw["name"], "namespace": gw["namespace"]}
            if gw.get("section_name"):
                parent_ref["sectionName"] = gw["section_name"]

            route_doc = {
                "apiVersion": "gateway.networking.k8s.io/v1",
                "kind": "HTTPRoute",
                "metadata": {
                    "name": release,
                    "namespace": route_ns,
                    "labels": {"app.kubernetes.io/managed-by": "bnk-forge"},
                },
                "spec": {
                    "parentRefs": [parent_ref],
                    "hostnames": [hostname],
                    "rules": [
                        {
                            "matches": [{"path": {"type": "PathPrefix", "value": "/"}}],
                            "backendRefs": [{"kind": "Service", "name": svc_name, "port": svc_port}],
                        }
                    ],
                },
            }
            manifest = yaml.safe_dump(route_doc, sort_keys=False)
            with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
                self._emit(
                    on_status,
                    f"Applying baseline HTTPRoute {route_ns}/{release} ({hostname}) -> {svc_name}:{svc_port} on Gateway {gw['namespace']}/{gw['name']}",
                )
                _kubectl_apply(kubeconfig_path, manifest, context=cluster.context)
                applied_k8s = True

            url = f"{gw['scheme']}://{gw['vip']}:{gw['port']}"
            info: dict[str, Any] = {
                "epp": "none (F5 BNK TMM baseline round-robin Service)",
                "host_header": hostname,
                "gateway_name": gw["name"],
                "gateway_namespace": gw["namespace"],
                "route_name": release,
                "route_namespace": route_ns,
            }
            if gw.get("section_name"):
                info["section_name"] = gw["section_name"]
            if gw["scheme"] == "https":
                info["tls"] = True

            self._write(
                deploy,
                lock,
                proxy_url=url,
                external_url=url,
                helm_release=release,
                routing_info=info,
                status=ProxyDeploymentStatus.READY,
                status_message="Wired F5 BNK baseline HTTPRoute",
                deployed_at=datetime.now(UTC),
            )
            self._emit(on_status, f"Wired F5 BNK baseline: {url} (Host: {hostname})")
            return deploy
        except Exception as exc:
            self._write(
                deploy,
                lock,
                helm_release=release if applied_k8s else None,
                status=ProxyDeploymentStatus.FAILED,
                status_message=f"Deploy failed: {exc}",
            )
            self._emit(on_status, f"Deploy failed: {exc}")
            return deploy

    def _undeploy_f5_bnk(
        self,
        deploy: ProxyDeployment,
        target: BenchmarkTarget,
        cluster: Any,
        lock: EntityLock | None,
        on_status: Any,
    ) -> ProxyDeployment:
        """Delete Forge-managed baseline HTTPRoute."""
        release = deploy.helm_release
        route_ns = ((deploy.routing_info or {}).get("route_namespace") if isinstance(deploy.routing_info, dict) else None) or _route_namespace(target)
        self._write(deploy, lock, status=ProxyDeploymentStatus.UNINSTALLING, status_message="Removing F5 BNK HTTPRoute")
        try:
            if release:
                with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
                    _kubectl_delete(kubeconfig_path, f"httproute/{release}", route_ns, ignore_missing=True, context=cluster.context)
            self._write(
                deploy,
                lock,
                status=ProxyDeploymentStatus.UNINSTALLED,
                status_message="Uninstalled successfully",
                proxy_url=None,
                external_url=None,
                routing_info=None,
                deployed_at=None,
            )
            self._emit(on_status, "Removed F5 BNK baseline HTTPRoute")
        except Exception as exc:
            self._write(deploy, lock, status=ProxyDeploymentStatus.FAILED, status_message=f"Uninstall error: {exc}")
        return deploy

    # ------------------------------------------------------------------
    # 2. Native F5 BNK Endpoint Picker (f5-bnk-epp)
    # ------------------------------------------------------------------

    def _deploy_f5_epp(
        self,
        deploy: ProxyDeployment,
        target: BenchmarkTarget,
        cluster: Any,
        lock: EntityLock | None,
        on_status: Any,
    ) -> ProxyDeployment:
        """Wire target through F5 Endpoint Picker (F5EPP + InferencePool + HTTPRoute) on a BNK Gateway."""
        from services.benchmark_agent_provision_service import apply_cluster_manifests

        opts = deploy.helm_values if isinstance(deploy.helm_values, dict) else {}
        release = deploy.helm_release or _safe_release_name(deploy.proxy_type, target.name)
        self._write(deploy, lock, helm_release=release)
        pool_namespace = target.llm_namespace or "default"
        applied_k8s = False
        try:
            engine = str(opts.get("engine") or "vllm").lower()
            if engine not in ("vllm", "dynamo"):
                raise RuntimeError(f"Unsupported F5EPP engine {engine!r}; must be 'vllm' or 'dynamo'")
            nats_url = str(opts.get("nats_url") or "").strip() or None
            if engine == "dynamo" and not nats_url:
                raise RuntimeError("F5EPP engine='dynamo' requires a non-empty nats_url (e.g. 'nats://nats.ns.svc:4222')")

            bnk_target = str(opts.get("bnk_version_target") or "auto")
            caps = resolve_bnk_version_capabilities(self.db, cluster, bnk_target)
            if not caps["supports_f5_epp"]:
                raise RuntimeError(
                    f"F5EPP requires F5 BNK 2.4+ (target/cluster resolved to BNK {caps['resolved_version'] or '<2.4'}). "
                    "Use 'f5-bnk' TMM Baseline or 'direct' instead."
                )
            picker_type = str(opts.get("picker_type") or "hcl-picker")
            picker_weights = opts.get("picker_weights") if isinstance(opts.get("picker_weights"), dict) else None
            if engine == "dynamo" and not caps["supports_dynamo_nats"]:
                raise RuntimeError(
                    f"F5EPP engine='dynamo' requires BNK 2.4.3+ (resolved BNK {caps['resolved_version']})."
                )
            if picker_type == "linear-weighted-picker" and not caps["supports_linear_picker"]:
                raise RuntimeError(
                    f"F5EPP linear-weighted-picker requires BNK 2.4.3+ (resolved BNK {caps['resolved_version']})."
                )

            api_client = KubernetesService(self.db).load_kubeconfig(cluster)
            gw = self._find_bnk_gateway(
                api_client,
                route_namespace=pool_namespace,
                gateway_name=opts.get("gateway_name"),
                gateway_namespace=opts.get("gateway_namespace"),
                require_cross_ns=True,
            )
            scheme = gw["scheme"]
            port = gw["port"]
            routing = self._discover_target_routing(cluster, target, pool_namespace, on_status, api_client=api_client)
            auto_patch_epp = bool(opts.get("auto_patch_epp_namespaces", True))
            pool_api_version = str(caps.get("preferred_pool_api") or "inference.networking.k8s.io/v1")

            crd_names = _discover_benchmark_crd_names(api_client)
            epp_crd = _read_crd_dict(api_client, F5_EPP_CRD_NAME)
            if epp_crd is None and F5_EPP_CRD_NAME not in crd_names:
                raise RuntimeError("F5EPP CRD not installed: the F5 Endpoint Picker requires F5 BNK 2.4+")
            epp_api_version = _negotiate_f5_epp_api_version(epp_crd) if caps.get("negotiate_crd_preferred_version") else "inference.k8s.f5.com/v1alpha1"

            _cne, cnes = _patch_cne_epp_namespaces(
                api_client,
                pool_namespace,
                preferred_namespace=gw["namespace"],
                auto_patch=auto_patch_epp,
            )
            pool_api_version = _ensure_gie_inferencepool_crd(
                self.db,
                cluster,
                api_client,
                preferred_pool_api=pool_api_version,
                crd_names=crd_names,
                on_status=lambda msg: self._emit(on_status, msg),
            )

            core = k8s_client.CoreV1Api(api_client)
            copied_secrets = _collect_cne_pull_secret_manifests(core, cnes, pool_namespace)
            if copied_secrets:
                apply_cluster_manifests(self.db, cluster, copied_secrets, namespace=pool_namespace)

            selector = ",".join(f"{k}={v}" for k, v in routing.match_labels.items())
            pods: dict[str, Any] | None = None
            try:
                pod_list = core.list_namespaced_pod(pool_namespace, label_selector=selector, _request_timeout=10)
                raw_pods = api_client.sanitize_for_serialization(pod_list)
                pods = raw_pods if isinstance(raw_pods, dict) else None
            except Exception:
                pods = None

            model = routing.served_model or target.llm_model
            names = _served_models_from_pods(pods)
            tokenizer = next((n for n in names if "/" in n), None) or (routing.hf_model if "/" in (routing.hf_model or "") else None)
            rewrite = tokenizer if tokenizer and tokenizer in names and model != tokenizer else None
            hostname = str(opts.get("hostname") or f"{release}.forge.local")
            manifest = _build_f5_epp_manifest(
                release,
                pool_namespace,
                routing.match_labels,
                routing.pod_port or _svc_port(target.llm_base_url),
                _block_size_from_pods(pods),
                tokenizer,
                model,
                rewrite,
                gw["name"],
                gw["namespace"],
                hostname,
                pool_api_version=pool_api_version,
                gw_section_name=gw.get("section_name"),
                engine=engine,
                nats_url=nats_url,
                picker_type=picker_type,
                picker_weights=picker_weights,
                epp_api_version=epp_api_version,
            )
            epp_docs = [d for d in yaml.safe_load_all(manifest) if isinstance(d, dict)]
            self._emit(
                on_status,
                f"[2/3] Applying F5EPP ({engine}) + InferencePool + HTTPRoute ({hostname}) on Gateway {gw['namespace']}/{gw['name']}",
            )
            apply_cluster_manifests(self.db, cluster, epp_docs, namespace=pool_namespace)
            applied_k8s = True
            self._emit(on_status, "[3/3] Waiting for F5 EPP to become Available")
            if not _wait_f5_epp_available(
                api_client,
                pool_namespace,
                f"{release}-epp",
                epp_version=epp_api_version.split("/", 1)[-1],
                timeout_sec=300,
            ):
                raise RuntimeError(f"F5EPP {release}-epp not Available within 5 min (see kubectl get f5-epps -n {pool_namespace})")

            url = f"{scheme}://{gw['vip']}:{port}"
            sim_engine = _simulator_engine_from_pods(pods)
            info: dict[str, Any] = {
                "epp": f"F5 Endpoint Picker (F5EPP {release}-epp, InferencePool {release})",
                "epp_name": f"{release}-epp",
                "epp_namespace": pool_namespace,
                "pool_name": release,
                "engine": engine,
                "nats_url": nats_url,
                "config_source": "Merged" if picker_type == "linear-weighted-picker" else "Generated",
                "picker_type": picker_type,
                "picker_weights": picker_weights if picker_type == "linear-weighted-picker" else None,
                "model_server": (
                    "dynamo-mocker (ZMQ mode)"
                    if sim_engine == "nvidia-dynamo-mocker"
                    else (sim_engine or ("llm-d inference simulator" if routing.simulator else ("Dynamo" if engine == "dynamo" else "vLLM")))
                ),
                "tokens": (f"F5 tokenizer {tokenizer}" + (f" (requests for {model} rewritten to it)" if rewrite else ""))
                if tokenizer
                else f"F5 auto-discovery from the model server metrics ({model})",
                "kv_events": f"Dynamo NATS ({nats_url})" if engine == "dynamo" else _f5_epp_kv_events(routing.kv_port),
                "host_header": hostname,
                "gateway_name": gw["name"],
                "gateway_namespace": gw["namespace"],
                "bnk_version": caps.get("resolved_version"),
            }
            if gw.get("section_name"):
                info["section_name"] = gw["section_name"]
            if sim_engine:
                info["simulator_engine"] = sim_engine
            if scheme == "https":
                info["tls"] = True

            self._write(
                deploy,
                lock,
                proxy_url=url,
                external_url=url,
                helm_release=release,
                routing_info=info,
                status=ProxyDeploymentStatus.READY,
                status_message="Deployed successfully",
                deployed_at=datetime.now(UTC),
            )
            self._emit(on_status, f"Deploy complete: {url} (Host: {hostname})")
            return deploy
        except Exception as exc:
            self._write(
                deploy,
                lock,
                helm_release=release if applied_k8s else None,
                status=ProxyDeploymentStatus.FAILED,
                status_message=f"Deploy failed: {exc}",
            )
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
    # 3. Native F5 AI Gateway (f5-aigateway)
    # ------------------------------------------------------------------

    def _deploy_f5_aigateway(
        self,
        deploy: ProxyDeployment,
        target: BenchmarkTarget,
        cluster: Any,
        lock: EntityLock | None,
        on_status: Any,
    ) -> ProxyDeployment:
        """Bind or wire F5 AI Gateway (aigateways.k8s.f5.com/v1) with encrypted Virtual Key metadata."""
        from core.encryption import encrypt_value
        from services.proxy_discovery_service import _safe_list_all_custom

        opts = deploy.helm_values if isinstance(deploy.helm_values, dict) else {}
        try:
            bnk_target = str(opts.get("bnk_version_target") or "auto")
            caps = resolve_bnk_version_capabilities(self.db, cluster, bnk_target)
            if not caps["supports_aigateway"]:
                raise RuntimeError(
                    f"F5 AI Gateway requires F5 BNK 2.4+ (target/cluster resolved to BNK {caps['resolved_version'] or '<2.4'})."
                )

            url = str(opts.get("proxy_url") or "").strip() or None
            aigw_name = str(opts.get("aigateway_name") or "").strip() or None
            aigw_ns = target.llm_namespace or "default"
            gw_name: str | None = opts.get("gateway_name")
            gw_ns: str | None = opts.get("gateway_namespace")

            if not url:
                api_client = KubernetesService(self.db).load_kubeconfig(cluster)
                custom = k8s_client.CustomObjectsApi(api_client)
                aigws = _safe_list_all_custom(custom, group="k8s.f5.com", version="v1", plural="aigateways")
                if not aigws:
                    raise RuntimeError("No F5 AIGateway CR (aigateways.k8s.f5.com/v1) found on this cluster")
                matched_aigw = None
                for item in aigws:
                    m = item.get("metadata") or {}
                    if aigw_name and m.get("name") == aigw_name:
                        matched_aigw = item
                        break
                    if not aigw_name and m.get("namespace") == target.llm_namespace:
                        matched_aigw = item
                        break
                matched_aigw = matched_aigw or aigws[0]
                aigw_meta = matched_aigw.get("metadata") or {}
                aigw_name = str(aigw_meta.get("name") or "")
                aigw_ns = str(aigw_meta.get("namespace") or "default")
                gw_ref = ((matched_aigw.get("spec") or {}).get("gatewayRef")) or {}
                if isinstance(gw_ref, dict) and gw_ref.get("name"):
                    gw_name = gw_name or str(gw_ref.get("name"))
                    gw_ns = gw_ns or str(gw_ref.get("namespace") or aigw_ns)
                gw = self._find_bnk_gateway(
                    api_client,
                    route_namespace=aigw_ns,
                    gateway_name=gw_name,
                    gateway_namespace=gw_ns,
                )
                scheme = gw["scheme"]
                url = f"{scheme}://{gw['vip']}:{gw['port']}"
                gw_name = gw["name"]
                gw_ns = gw["namespace"]
            else:
                scheme = "https" if url.startswith("https://") else "http"

            raw_vk = str(opts.get("virtual_key") or "").strip()
            raw_auth = str(opts.get("auth_header") or "").strip()
            pre_enc = opts.get("auth_header_encrypted")
            if raw_vk and not raw_auth:
                raw_auth = raw_vk if raw_vk.lower().startswith("bearer ") else f"Bearer {raw_vk}"

            vk_secret = opts.get("virtual_key_secret") if isinstance(opts.get("virtual_key_secret"), dict) else None
            info: dict[str, Any] = {
                "epp": f"F5 AI Gateway ({aigw_ns}/{aigw_name})" if aigw_name else "F5 AI Gateway",
                "aigateway_name": aigw_name,
                "aigateway_namespace": aigw_ns,
                "gateway_name": gw_name,
                "gateway_namespace": gw_ns,
                "virtual_key_configured": bool(raw_auth or pre_enc or vk_secret),
                "bnk_version": caps.get("resolved_version"),
            }
            if opts.get("host_header") or opts.get("hostname"):
                info["host_header"] = str(opts.get("host_header") or opts.get("hostname"))
            if vk_secret:
                info["virtual_key_secret"] = {
                    k: str(vk_secret[k]) for k in ("name", "namespace", "key") if vk_secret.get(k)
                }
            if raw_auth:
                info["auth_header_encrypted"] = encrypt_value(raw_auth)
                info["has_auth_header"] = True
            elif pre_enc:
                info["auth_header_encrypted"] = pre_enc
                info["has_auth_header"] = True
            if scheme == "https":
                info["tls"] = True

            safe_opts = {k: v for k, v in opts.items() if k not in ("virtual_key", "auth_header", "auth_header_encrypted")}
            self._write(
                deploy,
                lock,
                proxy_url=url,
                external_url=opts.get("external_url") or url,
                helm_values=safe_opts or None,
                routing_info=info,
                status=ProxyDeploymentStatus.READY,
                status_message="Bound F5 AI Gateway route",
                deployed_at=datetime.now(UTC),
            )
            self._emit(on_status, f"Bound F5 AI Gateway: {url}")
            return deploy
        except Exception as exc:
            safe_opts = {k: v for k, v in opts.items() if k not in ("virtual_key", "auth_header")}
            self._write(
                deploy,
                lock,
                helm_values=safe_opts or None,
                status=ProxyDeploymentStatus.FAILED,
                status_message=f"Deploy failed: {exc}",
            )
            self._emit(on_status, f"Deploy failed: {exc}")
            return deploy

    def _undeploy_f5_aigateway(
        self,
        deploy: ProxyDeployment,
        target: BenchmarkTarget,  # noqa: ARG002
        cluster: Any,  # noqa: ARG002
        lock: EntityLock | None,
        on_status: Any,
    ) -> ProxyDeployment:
        """Detach F5 AI Gateway binding without deleting shared customer AIGateway CRs."""
        self._write(
            deploy,
            lock,
            status=ProxyDeploymentStatus.UNINSTALLED,
            status_message="Detached F5 AI Gateway binding",
            proxy_url=None,
            external_url=None,
            routing_info=None,
            deployed_at=None,
        )
        self._emit(on_status, "Detached F5 AI Gateway binding")
        return deploy

    # ------------------------------------------------------------------
    # 4. Direct K8s Service Baseline (direct)
    # ------------------------------------------------------------------

    def _deploy_direct(
        self,
        deploy: ProxyDeployment,
        target: BenchmarkTarget,
        lock: EntityLock | None,
        on_status: Any,
    ) -> ProxyDeployment:
        """Register zero-Helm Direct K8s Service Baseline (`http://{svc}.{ns}.svc.cluster.local:{port}`)."""
        try:
            ns = _route_namespace(target)
            svc_name = _backend_svc_name(target)
            svc_port = _backend_svc_port(target)
            scheme = "https" if target.llm_base_url.startswith("https://") or svc_port in (443, 8443) else "http"
            direct_url = f"{scheme}://{svc_name}.{ns}.svc.cluster.local:{svc_port}"
        except BadRequestError:
            direct_url = target.llm_base_url
            scheme = "https" if direct_url.startswith("https://") else "http"

        info: dict[str, Any] = {
            "epp": "none (Direct K8s Service ClusterIP baseline)",
            "direct": True,
        }
        if scheme == "https":
            info["tls"] = True
        self._write(
            deploy,
            lock,
            helm_release=None,
            proxy_url=direct_url,
            external_url=None,
            routing_info=info,
            status=ProxyDeploymentStatus.READY,
            status_message="Direct K8s Service baseline ready",
            deployed_at=datetime.now(UTC),
        )
        self._emit(on_status, f"Direct K8s Service baseline ready: {direct_url}")
        return deploy

    # ------------------------------------------------------------------
    # 5. Attach Existing Proxy URL / K8s Service (external)
    # ------------------------------------------------------------------

    def _deploy_external(
        self,
        deploy: ProxyDeployment,
        target: BenchmarkTarget,
        cluster: Any,
        lock: EntityLock | None,
        on_status: Any,
    ) -> ProxyDeployment:
        """Attach an existing cluster Service or external proxy URL as a comparator arm."""
        from core.encryption import encrypt_value

        opts = deploy.helm_values if isinstance(deploy.helm_values, dict) else {}
        try:
            url = str(opts.get("proxy_url") or deploy.proxy_url or "").strip() or None
            ext_url = str(opts.get("external_url") or deploy.external_url or "").strip() or None
            svc_name = str(opts.get("service_name") or "").strip() or None
            svc_ns = str(opts.get("service_namespace") or target.proxy_namespace or target.llm_namespace or "default").strip()
            svc_port = opts.get("service_port")

            if not url and svc_name:
                port_int = int(svc_port) if svc_port else 80
                if not svc_port:
                    try:
                        api_client = KubernetesService(self.db).load_kubeconfig(cluster)
                        core = k8s_client.CoreV1Api(api_client)
                        svc_obj = core.read_namespaced_service(svc_name, svc_ns, _request_timeout=8)
                        ports = svc_obj.spec.ports or []
                        if ports:
                            port_int = int(ports[0].port)
                    except Exception:
                        port_int = 80
                scheme = "https" if port_int in (443, 8443) else "http"
                url = f"{scheme}://{svc_name}.{svc_ns}.svc.cluster.local:{port_int}"

            if not url and ext_url:
                url = ext_url
            if not url:
                raise RuntimeError("Attach Existing Proxy requires either proxy_url/external_url or service_name")

            ext_type = str(opts.get("external_type") or "custom").strip().lower()
            custom_label = str(opts.get("custom_label") or ext_type).strip()
            raw_vk = str(opts.get("virtual_key") or "").strip()
            raw_auth = str(opts.get("auth_header") or "").strip()
            pre_enc = opts.get("auth_header_encrypted")
            if raw_vk and not raw_auth:
                raw_auth = raw_vk if raw_vk.lower().startswith("bearer ") else f"Bearer {raw_vk}"
            vk_secret = opts.get("virtual_key_secret") if isinstance(opts.get("virtual_key_secret"), dict) else None

            info: dict[str, Any] = {
                "epp": f"External proxy ({custom_label})",
                "is_external": True,
                "external_type": ext_type,
                "custom_label": custom_label,
            }
            if svc_name:
                info["service_name"] = svc_name
                info["service_namespace"] = svc_ns
            if opts.get("host_header") or opts.get("hostname"):
                info["host_header"] = str(opts.get("host_header") or opts.get("hostname"))
            if vk_secret:
                info["virtual_key_secret"] = {
                    k: str(vk_secret[k]) for k in ("name", "namespace", "key") if vk_secret.get(k)
                }
            if raw_auth:
                info["auth_header_encrypted"] = encrypt_value(raw_auth)
                info["has_auth_header"] = True
            elif pre_enc:
                info["auth_header_encrypted"] = pre_enc
                info["has_auth_header"] = True
            if url.startswith("https://"):
                info["tls"] = True

            safe_opts = {k: v for k, v in opts.items() if k not in ("virtual_key", "auth_header", "auth_header_encrypted")}
            self._write(
                deploy,
                lock,
                helm_release=None,
                helm_values=safe_opts or None,
                proxy_url=url,
                external_url=ext_url or url,
                routing_info=info,
                status=ProxyDeploymentStatus.READY,
                status_message=f"Attached existing proxy ({custom_label})",
                deployed_at=datetime.now(UTC),
            )
            self._emit(on_status, f"Attached existing proxy ({custom_label}): {url}")
            return deploy
        except Exception as exc:
            safe_opts = {k: v for k, v in opts.items() if k not in ("virtual_key", "auth_header")}
            self._write(
                deploy,
                lock,
                helm_values=safe_opts or None,
                status=ProxyDeploymentStatus.FAILED,
                status_message=f"Attach failed: {exc}",
            )
            self._emit(on_status, f"Attach failed: {exc}")
            return deploy

    def _discover_target_routing(
        self,
        cluster: Any,
        target: BenchmarkTarget,
        pool_namespace: str,
        on_status: Any,
        *,
        api_client: Any = None,
    ) -> "TargetRouting":
        """Discover how to route to the target's model-server pods via K8s API."""
        fallback_labels = {"app": _svc_name(target.llm_base_url)}
        svc_name = _svc_name(target.llm_base_url)
        try:
            client = api_client or KubernetesService(self.db).load_kubeconfig(cluster)
            core = k8s_client.CoreV1Api(client)
            svc_obj = core.read_namespaced_service(svc_name, pool_namespace, _request_timeout=10)
            svc = client.sanitize_for_serialization(svc_obj)
            selector = ((svc if isinstance(svc, dict) else {}).get("spec") or {}).get("selector") or {}
            match_labels = {str(k): str(v) for k, v in selector.items()} or fallback_labels

            label_arg = ",".join(f"{k}={v}" for k, v in match_labels.items())
            pod_list = core.list_namespaced_pod(pool_namespace, label_selector=label_arg, _request_timeout=10)
            raw_pods = client.sanitize_for_serialization(pod_list)
            pods = raw_pods if isinstance(raw_pods, dict) else None
            kv_port = _kv_events_port_from_pods(pods)
            hf_model = _hf_model_from_pods(pods)
            pod_port = _pod_port_from_service(svc if isinstance(svc, dict) else None, _svc_port(target.llm_base_url), pods)
            simulator = _is_llm_d_simulator(pods)
            served_model = _served_model_from_pods(pods)
        except Exception as exc:  # discovery is best-effort — never fail the deploy on it
            self._emit(on_status, f"Target routing discovery failed ({exc}); using fallbacks")
            return TargetRouting(fallback_labels)

        return TargetRouting(match_labels, kv_port, hf_model, pod_port, served_model, simulator)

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


def _f5_epp_kv_events(kv_port: int | None) -> str:
    """How the F5 EPP gets KV-cache events: it connects to each pod on :20080 (replay :20081)."""
    if kv_port == F5_EPP_KV_EVENTS_PORT:
        return f"per pod, F5 EPP connects to :{F5_EPP_KV_EVENTS_PORT} (replay :{F5_EPP_KV_EVENTS_PORT + 1})"
    if kv_port:
        return (f"none (the model server publishes on :{kv_port}, the F5 EPP connects to "
                f":{F5_EPP_KV_EVENTS_PORT}; it tracks the cache speculatively)")
    return "none (no KV-events port on the model-server pods; the EPP tracks the cache speculatively)"


def _build_f5_epp_manifest(
    release: str,
    namespace: str,
    match_labels: dict[str, str],
    target_port: int,
    block_size: int,
    tokenizer: str | None,
    model: str,
    rewrite: str | None,
    gw_name: str,
    gw_namespace: str,
    hostname: str,
    pool_api_version: str = "inference.networking.k8s.io/v1",
    gw_section_name: str | None = None,
    engine: str = "vllm",
    nats_url: str | None = None,
    picker_type: str | None = None,
    picker_weights: dict[str, float] | None = None,
    epp_api_version: str = "inference.k8s.f5.com/v1alpha1",
) -> str:
    """F5EPP + InferencePool (+ InferenceModelRewrite) + HTTPRoute on a BNK Gateway."""
    managed_by = {"app.kubernetes.io/managed-by": "bnk-forge"}
    pool_group = pool_api_version.split("/", 1)[0]
    epp_spec: dict[str, Any] = {"poolRef": {"name": release}, "engine": engine, "blockSize": block_size}
    if engine == "dynamo" and nats_url:
        epp_spec["natsURL"] = nats_url
    if tokenizer:
        epp_spec["tokenizer"] = {"name": tokenizer}
    if picker_type == "linear-weighted-picker":
        plugin_entry: dict[str, Any] = {"name": "picker", "type": "linear-weighted-picker"}
        if picker_weights:
            plugin_entry["parameters"] = {
                k: float(picker_weights[k])
                for k in ("prefix_weight", "queue_weight", "kv_weight")
                if k in picker_weights and picker_weights[k] is not None
            }
        epp_spec["eppConfig"] = {"config": {"plugins": [plugin_entry]}}
    if pool_group == "inference.networking.x-k8s.io":
        pool_spec: dict[str, Any] = {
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
        {"apiVersion": epp_api_version, "kind": "F5EPP",
         "metadata": {"name": f"{release}-epp", "namespace": namespace, "labels": managed_by}, "spec": epp_spec},
        {"apiVersion": pool_api_version, "kind": "InferencePool",
         "metadata": {"name": release, "namespace": namespace, "labels": managed_by},
         "spec": pool_spec},
    ]
    if rewrite:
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


def resolve_proxy_auth_headers(
    db: Any,
    target: BenchmarkTarget | None,
    deploy: ProxyDeployment | None = None,
    *,
    explicit_virtual_key: str | None = None,
) -> dict[str, str]:
    """Resolve runtime Host & Authorization headers in-memory (decrypting stored auth or K8s Secret)."""
    import base64

    from core.encryption import decrypt_value_or_none

    headers: dict[str, str] = {}
    rinfo = (deploy.routing_info if (deploy and isinstance(deploy.routing_info, dict)) else {}) or {}
    ttags = (target.tags if (target and isinstance(target.tags, dict)) else {}) or {}

    host = rinfo.get("host_header") or ttags.get("host_header")
    if host:
        headers["Host"] = str(host)

    if explicit_virtual_key and str(explicit_virtual_key).strip():
        vk = str(explicit_virtual_key).strip()
        headers["Authorization"] = vk if vk.lower().startswith("bearer ") else f"Bearer {vk}"
        return headers

    enc = rinfo.get("auth_header_encrypted") or ttags.get("auth_header_encrypted")
    if isinstance(enc, str) and enc:
        dec = decrypt_value_or_none(enc)
        if dec:
            headers["Authorization"] = dec
            return headers

    sec_ref = rinfo.get("virtual_key_secret") or ttags.get("virtual_key_secret")
    if isinstance(sec_ref, dict) and sec_ref.get("name") and target and getattr(target, "cluster_id", None) and db is not None:
        try:
            from models import KubernetesCluster

            cluster = db.get(KubernetesCluster, target.cluster_id)
            if cluster is not None:
                api_client = KubernetesService(db).load_kubeconfig(cluster)
                core = k8s_client.CoreV1Api(api_client)
                sec_ns = str(sec_ref.get("namespace") or target.llm_namespace or "default")
                sec_obj = core.read_namespaced_secret(str(sec_ref["name"]), sec_ns, _request_timeout=6)
                data_map = sec_obj.data or {}
                key_name = str(sec_ref.get("key") or "api-key")
                b64_val = data_map.get(key_name) or (next(iter(data_map.values()), None) if data_map else None)
                if b64_val:
                    raw_val = base64.b64decode(b64_val).decode("utf-8").strip()
                    if raw_val:
                        headers["Authorization"] = raw_val if raw_val.lower().startswith("bearer ") else f"Bearer {raw_val}"
        except Exception as exc:
            logger.debug("Could not read virtual_key_secret for target %s: %s", getattr(target, "id", None), exc)
    return headers


def router_tags(deploy: ProxyDeployment | None) -> dict:
    """How the proxy picks a pod, recorded on each run: its endpoint picker, engine, and weights."""
    info = (deploy.routing_info or {}) if deploy else {}
    out = {k: info[src] for k, src in (("router", "epp"), ("router_kv_events", "kv_events")) if info.get(src)}
    if info.get("engine"):
        out["epp_engine"] = info["engine"]
    if info.get("picker_type"):
        out["epp_picker"] = info["picker_type"]
    if info.get("picker_weights") is not None:
        out["epp_picker_weights"] = info["picker_weights"]
    if info.get("config_source"):
        out["epp_config_source"] = info["config_source"]
    if info.get("pool_selector_role"):
        out["pool_selector_role"] = info["pool_selector_role"]
    if info.get("is_external"):
        out["is_external"] = True
        if info.get("custom_label"):
            out["custom_label"] = info["custom_label"]
    if info.get("simulator_engine"):
        out["simulator_engine"] = info["simulator_engine"]
        if info["simulator_engine"] == "nvidia-dynamo-mocker":
            out["simulator_mode"] = info.get("simulator_mode", "zmq")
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
        base_tags.setdefault("simulator_mode", "zmq")
        base_tags.setdefault("model_server_label", "dynamo-mocker (ZMQ mode)")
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


DEFAULT_SIMULATOR_PRESET = "large"
DEFAULT_SIMULATOR_MODEL = "Qwen/Qwen2.5-72B-Instruct"

SIMULATOR_MODEL_PRESETS: dict[str, dict[str, Any]] = {
    "nano": {
        "key": "nano",
        "label": "Nano Smoke-Test (0.6B)",
        "params_label": "0.6B",
        "model": "Qwen/Qwen3-0.6B",
        "alternate_models": [],
        "gated": False,
        "prefill_overhead_ms": 10,
        "prefill_per_token_ms": 1.0,
        "inter_token_latency_ms": 5,
        "time_to_first_token_ms": 20,
        "kv_cache_size": 16384,
        "block_size": 64,
        "default_hardware_profile": "H100_TP1P_TP1D",
        "description": "Fast smoke-test profile; minimal prefill cost (understates KV-cache routing impact).",
        "is_default": False,
    },
    "small": {
        "key": "small",
        "label": "Small (7B–8B)",
        "params_label": "7B",
        "model": "Qwen/Qwen2.5-7B-Instruct",
        "alternate_models": ["NousResearch/Meta-Llama-3.1-8B-Instruct"],
        "gated": False,
        "prefill_overhead_ms": 18,
        "prefill_per_token_ms": 0.6,
        "inter_token_latency_ms": 8,
        "time_to_first_token_ms": 36,
        "kv_cache_size": 16384,
        "block_size": 64,
        "default_hardware_profile": "H100_TP1P_TP1D",
        "description": "Single-GPU 7B–8B interactive chat/agent profile with high KV block capacity.",
        "is_default": False,
    },
    "medium": {
        "key": "medium",
        "label": "Medium (32B)",
        "params_label": "32B",
        "model": "Qwen/Qwen2.5-32B-Instruct",
        "alternate_models": ["Qwen/Qwen3-32B"],
        "gated": False,
        "prefill_overhead_ms": 35,
        "prefill_per_token_ms": 2.0,
        "inter_token_latency_ms": 14,
        "time_to_first_token_ms": 70,
        "kv_cache_size": 8192,
        "block_size": 64,
        "default_hardware_profile": "H100_TP2P_TP2D",
        "description": "Mid-size 32B reasoning/coding tier with moderate prefill cost and KV pressure.",
        "is_default": False,
    },
    "large": {
        "key": "large",
        "label": "Large (70B–72B) — Default",
        "params_label": "72B",
        "model": DEFAULT_SIMULATOR_MODEL,
        "alternate_models": ["NousResearch/Hermes-3-Llama-3.1-70B"],
        "gated": False,
        "prefill_overhead_ms": 65,
        "prefill_per_token_ms": 4.0,
        "inter_token_latency_ms": 22,
        "time_to_first_token_ms": 130,
        "kv_cache_size": 4096,
        "block_size": 64,
        "default_hardware_profile": "H200_TP4P_TP4D",
        "description": "Production 70B–72B enterprise baseline: realistic prefill compute & KV-cache eviction pressure.",
        "is_default": True,
    },
    "frontier": {
        "key": "frontier",
        "label": "Frontier MoE (235B+)",
        "params_label": "235B MoE",
        "model": "Qwen/Qwen3-235B-A22B",
        "alternate_models": ["deepseek-ai/DeepSeek-V3"],
        "gated": False,
        "prefill_overhead_ms": 95,
        "prefill_per_token_ms": 6.0,
        "inter_token_latency_ms": 28,
        "time_to_first_token_ms": 190,
        "kv_cache_size": 2048,
        "block_size": 64,
        "default_hardware_profile": "B200_TP8P_TP8D",
        "description": "Frontier MoE scale with steep prefill cost and tight per-replica KV block capacity.",
        "is_default": False,
    },
    "custom": {
        "key": "custom",
        "label": "Custom HuggingFace Model ID",
        "params_label": "Custom",
        "model": DEFAULT_SIMULATOR_MODEL,
        "alternate_models": [],
        "gated": False,
        "prefill_overhead_ms": 65,
        "prefill_per_token_ms": 4.0,
        "inter_token_latency_ms": 22,
        "time_to_first_token_ms": 130,
        "kv_cache_size": 4096,
        "block_size": 64,
        "default_hardware_profile": "H200_TP4P_TP4D",
        "description": "Supply any HuggingFace repo ID (and optional hf_token_secret_id for gated tokenizers).",
        "is_default": False,
    },
}

DYNAMO_HARDWARE_PROFILES: list[dict[str, Any]] = [
    {
        "key": "A100",
        "gpu_family": "A100",
        "profile_id": "A100_TP1P_TP1D",
        "label": "NVIDIA A100 SXM 80GB",
        "is_default": False,
    },
    {
        "key": "H100",
        "gpu_family": "H100",
        "profile_id": "H100_TP1P_TP1D",
        "label": "NVIDIA H100 SXM 80GB",
        "is_default": False,
    },
    {
        "key": "H200",
        "gpu_family": "H200",
        "profile_id": "H200_TP1P_TP1D",
        "label": "NVIDIA H200 SXM 141GB (Default)",
        "is_default": True,
    },
    {
        "key": "B200",
        "gpu_family": "B200",
        "profile_id": "B200_TP1P_TP1D",
        "label": "NVIDIA Blackwell B200 192GB",
        "is_default": False,
    },
]

_HARDWARE_SHORT_ALIASES: dict[str, str] = {
    item["key"].lower(): item["profile_id"] for item in DYNAMO_HARDWARE_PROFILES
}


def get_simulator_presets_catalog() -> dict[str, Any]:
    """Return selectable Simulator Engines, Small-to-Frontier Model Presets, and GPU Hardware Profiles."""
    return {
        "default_engine": "llm-d-sim",
        "default_preset": DEFAULT_SIMULATOR_PRESET,
        "default_model": DEFAULT_SIMULATOR_MODEL,
        "engines": [
            {
                "key": "llm-d-sim",
                "name": "llm-d Inference Simulator",
                "default_image": DEFAULT_LLM_D_SIM_IMAGE,
                "mode": "zmq",
                "description": "Lightweight Go KV-cache-aware simulator publishing native ZMQ KV events (:20080 / replay :20081).",
                "supports_hardware_profile": False,
                "is_default": True,
            },
            {
                "key": "nvidia-dynamo-mocker",
                "name": "NVIDIA Dynamo Mocker (ZMQ mode)",
                "default_image": DEFAULT_NVIDIA_DYNAMO_MOCKER_IMAGE,
                "mode": "zmq",
                "description": "NVIDIA Dynamo frontend + mocker engine simulating GPU hardware prefill/decode profiles with ZMQ KV events.",
                "supports_hardware_profile": True,
                "is_default": False,
            },
        ],
        "model_presets": [SIMULATOR_MODEL_PRESETS[k] for k in ("small", "medium", "large", "frontier", "nano", "custom")],
        "hardware_profiles": DYNAMO_HARDWARE_PROFILES,
    }


def _infer_preset_for_model(model: str | None) -> str | None:
    if not model:
        return None
    for k, preset in SIMULATOR_MODEL_PRESETS.items():
        if k == "custom":
            continue
        if model == preset["model"] or model in preset["alternate_models"]:
            return k
    return "custom"


def _format_go_duration_ms(ms_val: float | int) -> str:
    """Format millisecond float/int as an integer-unit Go time.ParseDuration string ('65ms', '600us')."""
    fval = float(ms_val)
    if abs(fval - round(fval)) < 1e-6:
        return f"{int(round(fval))}ms"
    return f"{max(1, int(round(fval * 1000)))}us"


def resolve_simulator_preset_config(req_data: dict[str, Any]) -> dict[str, Any]:
    """Resolve model_preset + explicit overrides into concrete simulator model, KV capacity, and timing."""
    raw_preset = req_data.get("model_preset")
    raw_model = str(req_data.get("model") or "").strip() or None

    if raw_preset:
        preset_key = str(raw_preset).strip().lower()
        if preset_key not in SIMULATOR_MODEL_PRESETS:
            raise BadRequestError(
                f"Unknown simulator model_preset {raw_preset!r}; choose from {sorted(SIMULATOR_MODEL_PRESETS)}"
            )
    elif raw_model:
        preset_key = _infer_preset_for_model(raw_model) or "custom"
    else:
        preset_key = DEFAULT_SIMULATOR_PRESET

    preset = SIMULATOR_MODEL_PRESETS[preset_key]
    if preset_key == "custom" and not raw_model:
        raise BadRequestError("model is required when model_preset='custom'")

    model = raw_model or str(preset["model"])
    kv_cache_size = int(req_data["kv_cache_size"]) if req_data.get("kv_cache_size") is not None else int(preset["kv_cache_size"])
    block_size = int(req_data["block_size"]) if req_data.get("block_size") is not None else int(preset["block_size"])

    if req_data.get("prefill_overhead_ms") is not None:
        prefill_overhead_ms = int(req_data["prefill_overhead_ms"])
    elif req_data.get("time_to_first_token_ms") is not None:
        prefill_overhead_ms = max(5, int(req_data["time_to_first_token_ms"]) // 2)
    else:
        prefill_overhead_ms = int(preset["prefill_overhead_ms"])

    prefill_per_token_ms = (
        float(req_data["prefill_per_token_ms"])
        if req_data.get("prefill_per_token_ms") is not None
        else float(preset["prefill_per_token_ms"])
    )
    inter_token_latency_ms = (
        int(req_data["inter_token_latency_ms"])
        if req_data.get("inter_token_latency_ms") is not None
        else int(preset["inter_token_latency_ms"])
    )
    time_to_first_token_ms = (
        int(req_data["time_to_first_token_ms"])
        if req_data.get("time_to_first_token_ms") is not None
        else int(preset["time_to_first_token_ms"])
    )

    raw_hw = str(req_data.get("hardware_profile") or "").strip() or None
    if raw_hw and raw_hw.lower() in _HARDWARE_SHORT_ALIASES:
        hardware_profile: str | None = _HARDWARE_SHORT_ALIASES[raw_hw.lower()]
    else:
        hardware_profile = raw_hw

    return {
        "model_preset": preset_key,
        "model": model,
        "kv_cache_size": kv_cache_size,
        "block_size": block_size,
        "prefill_overhead_ms": prefill_overhead_ms,
        "prefill_per_token_ms": prefill_per_token_ms,
        "inter_token_latency_ms": inter_token_latency_ms,
        "time_to_first_token_ms": time_to_first_token_ms,
        "hardware_profile": hardware_profile,
        "hf_token_secret_id": req_data.get("hf_token_secret_id"),
    }


def build_simulator_manifests(
    *,
    simulator_engine: str = "llm-d-sim",
    model_preset: str | None = None,
    replicas: int = 3,
    model: str | None = None,
    image: str | None = None,
    image_pull_secrets: list[str] | None = None,
    hf_token_secret_name: str | None = None,
    kv_cache_size: int | None = None,
    block_size: int | None = None,
    prefill_overhead_ms: int | None = None,
    prefill_per_token_ms: float | None = None,
    time_to_first_token_ms: int | None = None,
    inter_token_latency_ms: int | None = None,
    speedup_ratio: float = 1.0,
    hardware_profile: str | None = None,
    render_url: str | None = None,
    openshift: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """Build OpenShift restricted-v2 compliant K8s manifests for llm-d-sim or nvidia-dynamo-mocker."""
    if simulator_engine not in ("llm-d-sim", "nvidia-dynamo-mocker"):
        raise BadRequestError(f"Unsupported simulator_engine: {simulator_engine!r}")

    resolved = resolve_simulator_preset_config(
        {
            "model_preset": model_preset,
            "model": model,
            "kv_cache_size": kv_cache_size,
            "block_size": block_size,
            "prefill_overhead_ms": prefill_overhead_ms,
            "prefill_per_token_ms": prefill_per_token_ms,
            "time_to_first_token_ms": time_to_first_token_ms,
            "inter_token_latency_ms": inter_token_latency_ms,
            "hardware_profile": hardware_profile,
        }
    )
    eff_model = resolved["model"]
    eff_preset = resolved["model_preset"]
    eff_kv = resolved["kv_cache_size"]
    eff_block = resolved["block_size"]
    eff_prefill_overhead = resolved["prefill_overhead_ms"]
    eff_prefill_per_tok = resolved["prefill_per_token_ms"]
    eff_itl = resolved["inter_token_latency_ms"]
    eff_hw = resolved["hardware_profile"]

    effective_image = (
        image
        or (DEFAULT_NVIDIA_DYNAMO_MOCKER_IMAGE if simulator_engine == "nvidia-dynamo-mocker" else DEFAULT_LLM_D_SIM_IMAGE)
    ).strip()

    labels = {
        "app": SIMULATOR_SERVICE,
        "app.kubernetes.io/name": SIMULATOR_SERVICE,
        "app.kubernetes.io/managed-by": "bnk-forge",
        "forge.f5.com/simulator-engine": simulator_engine,
        "forge.f5.com/simulator-preset": eff_preset,
    }
    downward_env: list[dict[str, Any]] = [
        {"name": "POD_IP", "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}}},
        {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
        {"name": "POD_NAMESPACE", "valueFrom": {"fieldRef": {"fieldPath": "metadata.namespace"}}},
        {"name": "HOME", "value": "/tmp"},
        {"name": "HF_HOME", "value": "/tmp/.cache"},
    ]
    if hf_token_secret_name and re.match(r"^[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?$", hf_token_secret_name):
        for env_key in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
            downward_env.append(
                {
                    "name": env_key,
                    "valueFrom": {"secretKeyRef": {"name": hf_token_secret_name, "key": "HF_TOKEN", "optional": True}},
                }
            )
    container_sec_ctx = {
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }

    if simulator_engine == "nvidia-dynamo-mocker":
        dyn_env = [*downward_env, {"name": "DYN_FILE_KV", "value": "/tmp/dynamo-kv"}]
        mocker_cmd = [
            "python3", "-m", "dynamo.mocker",
            "--model-path", eff_model,
            "--discovery-backend", "file",
            "--block-size", str(eff_block),
            "--num-gpu-blocks-override", str(eff_kv),
            "--speedup-ratio", str(speedup_ratio),
            "--event-plane", "zmq",
            "--zmq-kv-events-ports", str(F5_EPP_KV_EVENTS_PORT),
        ]
        if eff_hw:
            prof_path = (
                eff_hw
                if "/" in eff_hw
                else f"/workspace/components/src/dynamo/planner/tests/data/profiling_results/{eff_hw}"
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
        sim_args = [
            f"--model={eff_model}",
            "--port=8000",
            "--enable-kvcache=true",
            f"--kv-cache-size={eff_kv}",
            f"--block-size={eff_block}",
            "--hash-seed=forge-kv-seed",
            "--max-model-len=16384",
            "--max-num-seqs=64",
            "--kv-event-flush-interval=50ms",
            f"--zmq-endpoint=tcp://*:{F5_EPP_KV_EVENTS_PORT}",
            f"--kv-events-replay-endpoint=tcp://*:{F5_EPP_KV_EVENTS_PORT + 1}",
            f"--prefill-overhead={_format_go_duration_ms(eff_prefill_overhead)}",
            f"--prefill-time-per-token={_format_go_duration_ms(eff_prefill_per_tok)}",
            f"--inter-token-latency={_format_go_duration_ms(eff_itl)}",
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

    pod_sec_ctx: dict[str, Any] = {
        "runAsNonRoot": True,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    if not openshift:
        pod_sec_ctx["runAsUser"] = 10001

    merged_pull_secrets: list[str] = []
    for raw_sec in image_pull_secrets or []:
        sec_clean = str(raw_sec or "").strip()
        if sec_clean and sec_clean not in merged_pull_secrets:
            if not re.match(r"^[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?$", sec_clean):
                raise BadRequestError(f"Invalid imagePullSecret name: {sec_clean!r}")
            merged_pull_secrets.append(sec_clean)

    pod_spec: dict[str, Any] = {
        "automountServiceAccountToken": False,
        "securityContext": pod_sec_ctx,
        "containers": containers,
        "volumes": volumes,
    }
    if merged_pull_secrets:
        pod_spec["imagePullSecrets"] = [{"name": s} for s in merged_pull_secrets]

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


def _read_crd_dict(api_client: Any, name: str) -> dict[str, Any] | None:
    """Read a CustomResourceDefinition via ApiextensionsV1Api, returning None on 404/unreachable."""
    try:
        ext = k8s_client.ApiextensionsV1Api(api_client)
        raw = api_client.sanitize_for_serialization(ext.read_custom_resource_definition(name, _request_timeout=10))
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def _negotiate_f5_epp_api_version(epp_crd: dict[str, Any] | None) -> str:
    """Pick the storage/served API version for f5-epps.inference.k8s.f5.com."""
    if not isinstance(epp_crd, dict):
        return "inference.k8s.f5.com/v1alpha1"
    versions = [v for v in ((epp_crd.get("spec") or {}).get("versions") or []) if isinstance(v, dict)]
    served = [str(v["name"]) for v in versions if v.get("served") and v.get("name")]
    storage = next((str(v["name"]) for v in versions if v.get("storage") and v.get("name")), None)
    chosen = storage or (served[0] if served else "v1alpha1")
    return f"inference.k8s.f5.com/{chosen}"


def _patch_cne_epp_namespaces(
    api_client: Any,
    pool_namespace: str,
    *,
    preferred_namespace: str | None = None,
    auto_patch: bool = True,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Ensure CNEInstance.spec.eppNamespaces includes pool_namespace via K8s API (matching Gateway namespace first)."""
    from services.proxy_discovery_service import _safe_list_all_custom

    custom = k8s_client.CustomObjectsApi(api_client)
    cnes = _safe_list_all_custom(custom, group="k8s.f5.com", version="v1", plural="cneinstances")
    cne = (
        next(
            (item for item in cnes if ((item.get("metadata") or {}).get("namespace")) == preferred_namespace),
            None,
        )
        or (cnes[0] if cnes else None)
    )
    if not cne:
        return None, cnes

    epp_namespaces = list((cne.get("spec") or {}).get("eppNamespaces") or [])
    if "All" in epp_namespaces or pool_namespace in epp_namespaces:
        return cne, cnes

    cne_meta = cne.get("metadata") or {}
    cne_ns = str(cne_meta.get("namespace") or preferred_namespace or "f5-cne-system")
    cne_name = str(cne_meta.get("name") or "")
    patched_ns = [*epp_namespaces, pool_namespace]
    patch_body = {"spec": {"eppNamespaces": patched_ns}}
    patch_hint = f"kubectl -n {cne_ns} patch cneinstance {cne_name} --type=merge -p '{json.dumps(patch_body)}'"
    if not auto_patch:
        raise AppError(
            code="CNE_EPP_NAMESPACE_MISSING",
            status_code=422,
            message=(
                f"CNEInstance {cne_ns}/{cne_name} spec.eppNamespaces does not include '{pool_namespace}'. "
                f"Enable auto_patch_epp_namespaces=true or run: {patch_hint}"
            ),
        )
    try:
        custom.patch_namespaced_custom_object(
            "k8s.f5.com",
            "v1",
            cne_ns,
            "cneinstances",
            cne_name,
            patch_body,
            _request_timeout=15,
        )
    except ApiException as exc:
        if exc.status == 403:
            raise AppError(
                code="CNE_PATCH_FORBIDDEN",
                status_code=403,
                message=(
                    f"Cluster credentials lack permission to patch CNEInstance {cne_ns}/{cne_name} "
                    f"spec.eppNamespaces for '{pool_namespace}'. Grant patch RBAC on cneinstances.k8s.f5.com "
                    f"or run: {patch_hint}"
                ),
            ) from exc
        raise RuntimeError(f"Failed to patch CNEInstance {cne_ns}/{cne_name} eppNamespaces (HTTP {exc.status})") from exc
    return cne, cnes


def _ensure_gie_inferencepool_crd(
    db: Session,
    cluster: Any,
    api_client: Any,
    *,
    preferred_pool_api: str = "inference.networking.k8s.io/v1",
    crd_names: set[str] | None = None,
    on_status: Any = None,
) -> str:
    """Ensure GIE InferencePool CRD is installed (reusing existing k8s.io/v1 or x-k8s.io CRD, else applying bundled v1)."""
    from services.benchmark_agent_provision_service import apply_cluster_manifests

    known = crd_names if crd_names is not None else _discover_benchmark_crd_names(api_client)
    v1_crd = _read_crd_dict(api_client, GIE_POOL_V1_CRD_NAME)
    x_crd = _read_crd_dict(api_client, GIE_POOL_X_CRD_NAME)
    has_v1 = v1_crd is not None or GIE_POOL_V1_CRD_NAME in known
    has_x = x_crd is not None or GIE_POOL_X_CRD_NAME in known

    def _pick_x_ver() -> str:
        x_vers = [
            str(v.get("name"))
            for v in (((x_crd or {}).get("spec") or {}).get("versions") or [])
            if isinstance(v, dict) and v.get("served") and v.get("name")
        ]
        chosen = "v1alpha2" if ("v1alpha2" in x_vers or not x_vers) else x_vers[0]
        return f"inference.networking.x-k8s.io/{chosen}"

    if preferred_pool_api.startswith("inference.networking.x-k8s.io") and has_x:
        chosen_api = _pick_x_ver()
        if on_status:
            on_status(f"[1/3] GIE InferencePool CRD ({chosen_api}) present — reusing")
        return chosen_api
    if has_v1:
        if on_status:
            on_status("[1/3] GIE InferencePool CRD (k8s.io/v1) present — reusing")
        return "inference.networking.k8s.io/v1"
    if has_x:
        chosen_api = _pick_x_ver()
        if on_status:
            on_status(f"[1/3] GIE InferencePool CRD ({chosen_api}) present — reusing")
        return chosen_api

    if on_status:
        on_status("[1/3] Applying bundled offline GIE InferencePool CRD (k8s.io/v1)")
    crd_docs = [d for d in yaml.safe_load_all(_BUNDLED_GIE_INFERENCEPOOL_CRD_YAML) if isinstance(d, dict)]
    try:
        apply_cluster_manifests(db, cluster, crd_docs)
    except Exception as exc:
        msg = str(exc)
        if "forbidden" in msg.lower() or " 403" in msg:
            raise AppError(
                code="CRD_INSTALL_FORBIDDEN",
                status_code=403,
                message=(
                    "Cluster credentials lack cluster-admin permission to install GIE InferencePool CRD "
                    "(inferencepools.inference.networking.k8s.io); pre-install gateway-api-inference-extension CRDs."
                ),
            ) from exc
        raise
    return "inference.networking.k8s.io/v1"


def _collect_cne_pull_secret_manifests(
    core_api: Any,
    cnes: list[dict[str, Any]],
    dst_namespace: str,
) -> list[dict[str, Any]]:
    """Collect imagePullSecrets referenced by CNEInstance(s) to copy into dst_namespace when absent."""
    copied: list[dict[str, Any]] = []
    seen_secrets: set[str] = set()
    for cne in cnes or []:
        cne_ns = str(((cne.get("metadata") or {}).get("namespace")) or "f5-cne-system")
        pull_refs = (((cne.get("spec") or {}).get("registry") or {}).get("imagePullSecrets")) or []
        for ref in pull_refs:
            sec_name = str((ref.get("name") if isinstance(ref, dict) else "") or "").strip()
            if not sec_name or sec_name in seen_secrets:
                continue
            try:
                existing_dst = core_api.read_namespaced_secret(sec_name, dst_namespace, _request_timeout=8)
                dst_labels = (existing_dst.metadata.labels or {}) if existing_dst and existing_dst.metadata else {}
                if dst_labels.get("forge.f5.com/copied-pull-secret") != "true":
                    seen_secrets.add(sec_name)
                    continue
            except Exception:
                pass
            try:
                src_sec = core_api.read_namespaced_secret(sec_name, cne_ns, _request_timeout=8)
                copied.append(
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "metadata": {
                            "name": sec_name,
                            "namespace": dst_namespace,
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
    return copied


def _wait_f5_epp_available(
    api_client: Any,
    namespace: str,
    name: str,
    *,
    epp_version: str = "v1alpha1",
    timeout_sec: int = 180,
    poll_interval: float = 3.0,
) -> bool:
    """Poll F5EPP via CustomObjectsApi until its Available condition is True."""
    custom = k8s_client.CustomObjectsApi(api_client)
    deadline = time.time() + max(timeout_sec, 1)
    while True:
        try:
            obj = custom.get_namespaced_custom_object(
                "inference.k8s.f5.com",
                epp_version,
                namespace,
                "f5-epps",
                name,
                _request_timeout=10,
            )
            conditions = ((obj if isinstance(obj, dict) else {}).get("status") or {}).get("conditions") or []
            if any(isinstance(c, dict) and c.get("type") == "Available" and c.get("status") == "True" for c in conditions):
                return True
        except Exception:
            pass
        if time.time() >= deadline:
            return False
        time.sleep(poll_interval)


def deploy_gpu_simulator(db: Session, cluster_id: int, req_data: dict[str, Any]) -> dict[str, Any]:
    """Deploy CPU-only KV-cache-aware GPU simulator + Target + Baseline & F5EPP ProxyDeployments."""
    from services.benchmark_agent_provision_service import apply_cluster_manifests, is_openshift_cluster

    cluster = KubernetesService(db).get_cluster(cluster_id)
    sim_engine = req_data.get("simulator_engine") or "llm-d-sim"
    replicas = int(req_data.get("replicas") or 3)
    resolved_sim = resolve_simulator_preset_config(req_data)
    model_preset = resolved_sim["model_preset"]
    model = resolved_sim["model"]
    kv_cache_size = resolved_sim["kv_cache_size"]
    block_size = resolved_sim["block_size"]
    prefill_overhead_ms = resolved_sim["prefill_overhead_ms"]
    prefill_per_token_ms = resolved_sim["prefill_per_token_ms"]
    inter_token_latency_ms = resolved_sim["inter_token_latency_ms"]
    speedup_ratio = float(req_data.get("speedup_ratio") or 1.0)
    hardware_profile = resolved_sim["hardware_profile"]
    hf_secret_raw = req_data.get("hf_token_secret_id")
    hf_secret_name = str(hf_secret_raw).strip() if isinstance(hf_secret_raw, str) and hf_secret_raw.strip() else None
    openshift = is_openshift_cluster(db, cluster)

    pull_secrets = [s for s in [req_data.get("image_pull_secret"), *(req_data.get("image_pull_secrets") or [])] if s]
    manifests, effective_image = build_simulator_manifests(
        simulator_engine=sim_engine,
        model_preset=model_preset,
        replicas=replicas,
        model=model,
        image=req_data.get("image"),
        image_pull_secrets=pull_secrets or None,
        hf_token_secret_name=hf_secret_name,
        kv_cache_size=kv_cache_size,
        block_size=block_size,
        prefill_overhead_ms=prefill_overhead_ms,
        prefill_per_token_ms=prefill_per_token_ms,
        inter_token_latency_ms=inter_token_latency_ms,
        speedup_ratio=speedup_ratio,
        hardware_profile=hardware_profile,
        render_url=req_data.get("render_url"),
        openshift=openshift,
    )

    api_client: Any = None
    gw_info: dict[str, Any] | None = None
    has_f5_epp_crd = False
    epp_api_version = "inference.k8s.f5.com/v1alpha1"
    pool_api_version = "inference.networking.k8s.io/v1"
    copied_pull_secrets: list[dict[str, Any]] = []
    try:
        api_client = KubernetesService(db).load_kubeconfig(cluster)
    except Exception as exc:
        logger.debug("Kubeconfig load skipped during simulator deploy on cluster %s: %s", cluster.id, exc)

    if api_client is not None:
        try:
            gw_info = ProxyDeployService(db)._find_bnk_gateway(
                api_client,
                route_namespace=SIMULATOR_NAMESPACE,
                gateway_name=req_data.get("gateway_name"),
                gateway_namespace=req_data.get("gateway_namespace"),
                require_cross_ns=True,
            )
        except RuntimeError as gw_exc:
            if "restrict allowedRoutes.namespaces.from='Same'" in str(gw_exc):
                raise AppError(code="GATEWAY_CROSS_NS_DISALLOWED", status_code=422, message=str(gw_exc)) from gw_exc
            if req_data.get("gateway_name"):
                raise BadRequestError(str(gw_exc)) from gw_exc
            gw_info = None
        except Exception as exc:
            logger.debug("Gateway inspection skipped on cluster %s: %s", cluster.id, exc)

        crd_names = _discover_benchmark_crd_names(api_client)
        epp_crd = _read_crd_dict(api_client, F5_EPP_CRD_NAME)
        has_f5_epp_crd = epp_crd is not None or F5_EPP_CRD_NAME in crd_names
        if epp_crd is not None:
            epp_api_version = _negotiate_f5_epp_api_version(epp_crd)

        if gw_info and has_f5_epp_crd and req_data.get("deploy_f5_epp", True):
            auto_patch_epp = True if req_data.get("auto_patch_epp_namespaces") is None else bool(req_data.get("auto_patch_epp_namespaces"))
            _cne, cnes = _patch_cne_epp_namespaces(
                api_client,
                SIMULATOR_NAMESPACE,
                preferred_namespace=gw_info["namespace"],
                auto_patch=auto_patch_epp,
            )
            pool_api_version = _ensure_gie_inferencepool_crd(
                db,
                cluster,
                api_client,
                crd_names=crd_names,
            )
            core = k8s_client.CoreV1Api(api_client)
            copied_pull_secrets = _collect_cne_pull_secret_manifests(core, cnes, SIMULATOR_NAMESPACE)

    if copied_pull_secrets:
        manifests = [manifests[0], *copied_pull_secrets, *manifests[1:]]

    baseline_host = f"sim-baseline-c{cluster.id}.forge.local"
    epp_release = f"sim-epp-c{cluster.id}"
    epp_host = f"{epp_release}.forge.local"
    will_deploy_epp = bool(gw_info and req_data.get("deploy_f5_epp", True) and has_f5_epp_crd)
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
        if will_deploy_epp:
            epp_docs = list(yaml.safe_load_all(_build_f5_epp_manifest(
                epp_release, SIMULATOR_NAMESPACE, {"app": SIMULATOR_SERVICE}, 8000,
                block_size, model if "/" in model else None, model, None,
                gw_info["name"], gw_info["namespace"], epp_host,
                pool_api_version=pool_api_version,
                gw_section_name=gw_info.get("section_name"),
                epp_api_version=epp_api_version,
            )))
            manifests.extend(d for d in epp_docs if isinstance(d, dict))

    apply_cluster_manifests(db, cluster, manifests, namespace=SIMULATOR_NAMESPACE)

    if will_deploy_epp and api_client is not None:
        wait_timeout = int(req_data.get("epp_wait_timeout_sec") or 180)
        if not _wait_f5_epp_available(
            api_client,
            SIMULATOR_NAMESPACE,
            f"{epp_release}-epp",
            epp_version=epp_api_version.split("/", 1)[-1],
            timeout_sec=wait_timeout,
        ):
            raise AppError(
                code="F5_EPP_NOT_AVAILABLE",
                status_code=504,
                message=f"F5EPP {epp_release}-epp did not become Available within {wait_timeout}s in {SIMULATOR_NAMESPACE}",
            )

    svc_url = f"http://{SIMULATOR_SERVICE}.{SIMULATOR_NAMESPACE}.svc.cluster.local:8000"
    target_name = f"gpu-sim-{cluster.name}"[:250]
    target = (
        db.query(BenchmarkTarget)
        .filter(BenchmarkTarget.cluster_id == cluster.id, BenchmarkTarget.llm_namespace == SIMULATOR_NAMESPACE)
        .first()
    )
    sim_label = "dynamo-mocker (ZMQ mode)" if sim_engine == "nvidia-dynamo-mocker" else sim_engine
    target_tags: dict[str, Any] = {
        "is_simulated_gpu": True,
        "simulator_engine": sim_engine,
        "simulator_mode": "zmq",
        "simulator_model_preset": model_preset,
        "simulator_image": effective_image,
        "model_server_label": sim_label,
        "replicas": replicas,
        "kv_cache_size": kv_cache_size,
        "prefill_overhead_ms": prefill_overhead_ms,
        "prefill_per_token_ms": prefill_per_token_ms,
        "inter_token_latency_ms": inter_token_latency_ms,
        "speedup_ratio": speedup_ratio,
        "hardware_profile": hardware_profile,
        "upstream_service": SIMULATOR_SERVICE,
        "upstream_port": 8000,
    }
    if not target:
        target = BenchmarkTarget(
            name=target_name,
            description=f"Simulated GPU pool ({sim_label}, {replicas} replicas) on {cluster.name}",
            cluster_id=cluster.id,
            llm_base_url=svc_url,
            llm_model=model,
            llm_namespace=SIMULATOR_NAMESPACE,
            llm_endpoint="/v1/chat/completions",
            proxy_namespace="perf-proxies",
            status=BenchmarkTargetStatus.ACTIVE.value,
            tags=target_tags,
        )
        db.add(target)
        db.flush()
    else:
        target.llm_base_url = svc_url
        target.llm_model = model
        target.status = BenchmarkTargetStatus.ACTIVE.value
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
            "simulator_mode": "zmq",
            "model_server": sim_label,
            **({"tls": True} if gw_info["scheme"] == "https" else {}),
        }
        base_proxy = _upsert_proxy("f5-bnk", gw_url, base_rinfo, rel=f"sim-baseline-c{cluster.id}")
    else:
        # Remove any historical mislabeled f5-bnk row that pointed directly at ClusterIP
        stale_fake_bnk = (
            db.query(ProxyDeployment)
            .filter(
                ProxyDeployment.target_id == target.id,
                ProxyDeployment.proxy_type == "f5-bnk",
                ProxyDeployment.proxy_url == svc_url,
            )
            .first()
        )
        if stale_fake_bnk is not None:
            db.delete(stale_fake_bnk)
            db.flush()
        base_proxy = _upsert_proxy(
            "direct",
            svc_url,
            {
                "epp": "none (direct ClusterIP baseline)",
                "direct": True,
                "simulator_engine": sim_engine,
                "simulator_mode": "zmq",
                "model_server": sim_label,
            },
        )

    epp_proxy = None
    if will_deploy_epp and gw_info:
        gw_url = f"{gw_info['scheme']}://{gw_info['vip']}:{gw_info['port']}"
        epp_rinfo: dict[str, Any] = {
            "epp": f"F5 Endpoint Picker (F5EPP {epp_release}-epp, InferencePool {epp_release})",
            "epp_name": f"{epp_release}-epp",
            "epp_namespace": SIMULATOR_NAMESPACE,
            "pool_name": epp_release,
            "engine": "vllm",
            "config_source": "Generated",
            "picker_type": "hcl-picker",
            "host_header": epp_host,
            "kv_events": f"ZMQ :{F5_EPP_KV_EVENTS_PORT}",
            "simulator_engine": sim_engine,
            "simulator_mode": "zmq",
            "model_server": sim_label,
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
        "model_preset": model_preset,
        "replicas": replicas,
        "model": model,
        "image": effective_image,
        "kv_cache_size": kv_cache_size,
        "prefill_overhead_ms": prefill_overhead_ms,
        "prefill_per_token_ms": prefill_per_token_ms,
        "inter_token_latency_ms": inter_token_latency_ms,
        "speedup_ratio": speedup_ratio if sim_engine == "nvidia-dynamo-mocker" else None,
        "hardware_profile": hardware_profile,
        "target_id": target.id,
        "baseline_proxy_id": base_proxy.id,
        "epp_proxy_id": epp_proxy.id if epp_proxy else None,
        "is_simulated_gpu": True,
        "status": "deployed",
        "message": f"Deployed {sim_label} ({model_preset}: {model}, {replicas} replicas) in {SIMULATOR_NAMESPACE} on {cluster.name}",
    }


def teardown_simulator_k8s_resources(db: Session, cluster_id: int) -> Any:
    """Delete K8s resources (HTTPRoutes, F5EPP, InferencePool, Service, Deployment, copied pull secrets) for a cluster simulator."""
    from services.benchmark_agent_provision_service import delete_cluster_manifests

    cluster = KubernetesService(db).get_cluster(cluster_id)
    epp_release = f"sim-epp-c{cluster.id}"
    manifests = [
        {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "HTTPRoute", "metadata": {"name": f"sim-baseline-c{cluster.id}", "namespace": SIMULATOR_NAMESPACE}},
        {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "HTTPRoute", "metadata": {"name": epp_release, "namespace": SIMULATOR_NAMESPACE}},
        {"apiVersion": "inference.k8s.f5.com/v1alpha1", "kind": "F5EPP", "metadata": {"name": f"{epp_release}-epp", "namespace": SIMULATOR_NAMESPACE}},
        {"apiVersion": "inference.networking.k8s.io/v1", "kind": "InferencePool", "metadata": {"name": epp_release, "namespace": SIMULATOR_NAMESPACE}},
        {"apiVersion": "inference.networking.x-k8s.io/v1alpha2", "kind": "InferencePool", "metadata": {"name": epp_release, "namespace": SIMULATOR_NAMESPACE}},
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
    return cluster


def undeploy_gpu_simulator(db: Session, cluster_id: int) -> dict[str, Any]:
    """Remove the Forge GPU simulator + its HTTPRoutes / F5EPP / InferencePool from forge-benchmarks."""
    cluster = teardown_simulator_k8s_resources(db, cluster_id)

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


_BNK_SEMVER_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+|x))?")


def _normalize_bnk_semver(raw: object) -> str | None:
    """Extract normalized BNK version string (e.g. 'BNK 2.4.3 GA' or '2.4.3-1234.5' -> '2.4.3')."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    m = _BNK_SEMVER_RE.search(raw.strip())
    if not m:
        return None
    major, minor, patch_part = m.group(1), m.group(2), m.group(3)
    if patch_part is None or patch_part == "x":
        return f"{major}.{minor}.0" if patch_part is None else f"{major}.{minor}.x"
    return f"{major}.{minor}.{patch_part}"


def _parse_bnk_version_tuple(ver: str | None) -> tuple[int, int, int] | None:
    if not ver:
        return None
    if ver == "2.4+":
        return (2, 4, 3)
    m = _BNK_SEMVER_RE.search(ver)
    if not m:
        return None
    p = m.group(3)
    patch_num = 0 if (p is None or p == "x") else int(p)
    return (int(m.group(1)), int(m.group(2)), patch_num)


def resolve_cluster_bnk_version(
    db: Session,
    cluster: Any | None,
    *,
    crd_names: set[str] | None = None,
    cne_items: list[dict[str, Any]] | None = None,
) -> tuple[str | None, str | None, list[str]]:
    """Resolve (bnk_version, bnk_version_source, available_bnk_versions) matching /bnk."""
    available: list[str] = []
    seen_avail: set[str] = set()

    def _add_avail(v: str | None) -> None:
        if v and v not in seen_avail:
            seen_avail.add(v)
            available.append(v)

    try:
        from models.bnk_deployable_release import BnkDeployableRelease
        from models.bnk_release import BnkRelease

        for drel in db.query(BnkDeployableRelease).filter(BnkDeployableRelease.is_active.is_(True)).all():
            _add_avail(_normalize_bnk_semver(getattr(drel, "bnk_manifest_version", None)))
        for grel in db.query(BnkRelease).filter(BnkRelease.is_active.is_(True)).all():
            _add_avail(_normalize_bnk_semver(getattr(grel, "manifest_version", None)) or _normalize_bnk_semver(getattr(grel, "ga_label", None)))
    except Exception:
        pass
    for fallback_ver in ("2.4.3", "2.4.1", "2.3.0"):
        _add_avail(fallback_ver)
    available.sort(key=lambda s: _parse_bnk_version_tuple(s) or (0, 0, 0), reverse=True)

    if cluster is None:
        return None, None, available

    # (a) Cached cluster scan (`last_scan_json` or `meta_data["last_scan"]` / `meta_data["bnk_info"]`) + live CNEInstance
    bnk_info: dict[str, Any] | None = None
    raw_scan_json = getattr(cluster, "last_scan_json", None)
    if isinstance(raw_scan_json, str) and raw_scan_json.strip():
        try:
            parsed_scan = json.loads(raw_scan_json)
            if isinstance(parsed_scan, dict):
                bnk_info = parsed_scan.get("bnk_install") if isinstance(parsed_scan.get("bnk_install"), dict) else parsed_scan
        except Exception:
            pass
    elif isinstance(raw_scan_json, dict):
        bnk_info = raw_scan_json.get("bnk_install") if isinstance(raw_scan_json.get("bnk_install"), dict) else raw_scan_json

    raw_meta = getattr(cluster, "meta_data", None)
    if bnk_info is None and isinstance(raw_meta, dict):
        if isinstance(raw_meta.get("bnk_info"), dict):
            bnk_info = raw_meta["bnk_info"]
        elif isinstance(raw_meta.get("last_scan"), dict) and isinstance(raw_meta["last_scan"].get("bnk_install"), dict):
            bnk_info = raw_meta["last_scan"]["bnk_install"]

    if isinstance(bnk_info, dict):
        cne_inst = bnk_info.get("cne_instance")
        if isinstance(cne_inst, dict):
            mv = _normalize_bnk_semver(cne_inst.get("manifest_version"))
            if mv:
                _add_avail(mv)
                return mv, "cluster_scan", available
        try:
            from services.bnk_upgrade_service import detect_current_bnk_version, get_known_version_info

            flo_ver = detect_current_bnk_version(bnk_info)
            if flo_ver:
                known = get_known_version_info(flo_ver, db=db)
                if known and known.get("label"):
                    ga_norm = _normalize_bnk_semver(known["label"])
                    if ga_norm:
                        _add_avail(ga_norm)
                        return ga_norm, "cluster_scan", available
        except Exception:
            pass

    if cne_items:
        for cne in cne_items:
            mv = _normalize_bnk_semver(((cne.get("spec") or {}).get("manifestVersion")) if isinstance(cne, dict) else None)
            if mv:
                _add_avail(mv)
                return mv, "live_cne_instance", available

    # (b) BnkDeployableRelease (`deployable_release_id`) / BnkRelease (`running_release_id`)
    try:
        from models.bnk_deployable_release import BnkDeployableRelease
        from models.bnk_release import BnkRelease

        dep_id = getattr(cluster, "deployable_release_id", None)
        if isinstance(dep_id, int):
            drel = db.get(BnkDeployableRelease, dep_id)
            if drel is not None:
                mv = _normalize_bnk_semver(drel.bnk_manifest_version)
                if mv:
                    _add_avail(mv)
                    return mv, "deployable_release", available

        run_rel_id = getattr(cluster, "running_release_id", None)
        if isinstance(run_rel_id, int):
            grel = db.get(BnkRelease, run_rel_id)
            if grel is not None:
                mv = _normalize_bnk_semver(grel.manifest_version) or _normalize_bnk_semver(grel.ga_label)
                if mv:
                    _add_avail(mv)
                    return mv, "running_release", available
    except Exception:
        pass

    # Explicit string attribute fallback (e.g. test fixtures setting cluster.bnk_version = "2.4.3")
    explicit_attr = getattr(cluster, "bnk_version", None)
    if isinstance(explicit_attr, str) and explicit_attr.strip():
        mv = _normalize_bnk_semver(explicit_attr) or explicit_attr.strip()
        _add_avail(mv)
        return mv, "cluster_attr", available

    # (c) Live CRD fallback (`f5-epps` or `aigateways` -> `2.4+`)
    if crd_names and ("f5-epps.inference.k8s.f5.com" in crd_names or "aigateways.k8s.f5.com" in crd_names):
        return "2.4+", "crd_fallback", available

    return None, None, available


def resolve_bnk_version_capabilities(
    db: Session,
    cluster: Any | None,
    bnk_version_target: str = "auto",
    *,
    crd_names: set[str] | None = None,
) -> dict[str, Any]:
    """Resolve target BNK version ('auto' or explicit) into capability gates."""
    detected_ver, detected_src, available = resolve_cluster_bnk_version(db, cluster, crd_names=crd_names)
    req = (bnk_version_target or "auto").strip()
    if not req or req.lower() == "auto":
        resolved = detected_ver
        source = f"auto_{detected_src}" if detected_src else "auto_default"
    else:
        # Allow BnkDeployableRelease.name lookup (e.g. 'bnk-2.4.3') or semver ('2.4.3', '2.3.x', '2.5.x')
        resolved = _normalize_bnk_semver(req)
        if not resolved:
            try:
                from models.bnk_deployable_release import BnkDeployableRelease

                row = db.query(BnkDeployableRelease).filter(BnkDeployableRelease.name == req).first()
                if row is not None:
                    resolved = _normalize_bnk_semver(row.bnk_manifest_version)
            except Exception:
                pass
        if not resolved:
            raise AppError(
                code="INVALID_BNK_VERSION_TARGET",
                message=f"Unrecognized bnk_version_target '{bnk_version_target}'; expected 'auto' or a BNK version like '2.4.3', '2.4.1', '2.3.x', '2.5.x'.",
                status_code=422,
            )
        source = "explicit"

    ver_tuple = _parse_bnk_version_tuple(resolved)
    if ver_tuple is None:
        # Unscanned cluster on "auto": default permissive 2.4.3+ capability surface unless CRDs/explicit <2.4 say otherwise
        return {
            "resolved_version": None,
            "version_source": source,
            "available_versions": available,
            "tmm_baseline_only": False,
            "supports_f5_epp": True,
            "supports_aigateway": True,
            "supports_dynamo_nats": True,
            "supports_linear_picker": True,
            "preferred_pool_api": "inference.networking.k8s.io/v1",
            "negotiate_crd_preferred_version": False,
        }

    major, minor, patch = ver_tuple
    if (major, minor) < (2, 4):
        return {
            "resolved_version": resolved,
            "version_source": source,
            "available_versions": available,
            "tmm_baseline_only": True,
            "supports_f5_epp": False,
            "supports_aigateway": False,
            "supports_dynamo_nats": False,
            "supports_linear_picker": False,
            "preferred_pool_api": None,
            "negotiate_crd_preferred_version": False,
        }
    if (major, minor) == (2, 4) and patch <= 1:
        return {
            "resolved_version": resolved,
            "version_source": source,
            "available_versions": available,
            "tmm_baseline_only": False,
            "supports_f5_epp": True,
            "supports_aigateway": True,
            "supports_dynamo_nats": False,
            "supports_linear_picker": False,
            "preferred_pool_api": "inference.networking.x-k8s.io/v1alpha2",
            "negotiate_crd_preferred_version": False,
        }
    return {
        "resolved_version": resolved,
        "version_source": source,
        "available_versions": available,
        "tmm_baseline_only": False,
        "supports_f5_epp": True,
        "supports_aigateway": True,
        "supports_dynamo_nats": True,
        "supports_linear_picker": True,
        "preferred_pool_api": "inference.networking.k8s.io/v1",
        "negotiate_crd_preferred_version": (major, minor) >= (2, 5),
    }


def enforce_bnk_capability(
    caps: dict[str, Any],
    *,
    requires_epp: bool = False,
    requires_aigateway: bool = False,
    requires_picker_ab: bool = False,
) -> None:
    """Raise HTTP 422 AppError when requested blueprint/feature exceeds target BNK capabilities."""
    ver_label = caps.get("resolved_version") or "unknown"
    if requires_epp and not caps.get("supports_f5_epp", True):
        raise AppError(
            code="BNK_VERSION_UNSUPPORTED",
            message=(
                f"F5EPP requires F5 BNK 2.4+ (target version resolved to BNK {ver_label}). "
                "Select a TMM Baseline blueprint or upgrade/target BNK 2.4+."
            ),
            status_code=422,
        )
    if requires_aigateway and not caps.get("supports_aigateway", True):
        raise AppError(
            code="BNK_VERSION_UNSUPPORTED",
            message=(
                f"F5 AI Gateway requires F5 BNK 2.4+ (target version resolved to BNK {ver_label}). "
                "Select a TMM Baseline blueprint or upgrade/target BNK 2.4+."
            ),
            status_code=422,
        )
    if requires_picker_ab and not caps.get("supports_linear_picker", True):
        raise AppError(
            code="BNK_VERSION_UNSUPPORTED",
            message=(
                f"F5EPP linear-weighted-picker A/B requires F5 BNK 2.4.3+ (target version resolved to BNK {ver_label}; "
                "BNK 2.4.0–2.4.1 supports hcl-picker only)."
            ),
            status_code=422,
        )


def get_cluster_benchmark_readiness(db: Session, cluster_id: int) -> dict[str, Any]:
    """Inspect a cluster's F5 BNK F5EPP + AI Inference CRDs, BNK version, GPU capacity, simulator, and load agent."""
    from models.benchmark import BenchmarkAgent
    from models.enums import BenchmarkAgentStatus
    from services.benchmark_agent_provision_service import INCLUSTER_AGENT_DEPLOYMENT, INCLUSTER_AGENT_NAMESPACE
    from services.proxy_discovery_service import _safe_list_all_custom

    cluster = KubernetesService(db).get_cluster(cluster_id)
    agent_row = db.query(BenchmarkAgent).filter(BenchmarkAgent.name == f"incluster-cluster-{cluster.id}").first()
    agent_connected = bool(agent_row and agent_row.status in (BenchmarkAgentStatus.CONNECTED, BenchmarkAgentStatus.RUNNING))
    agent_deployed = bool(agent_row and agent_row.provision_status == "incluster")

    external_agents_connected = 0
    for ext_agent in (
        db.query(BenchmarkAgent)
        .filter(BenchmarkAgent.status.in_((BenchmarkAgentStatus.CONNECTED, BenchmarkAgentStatus.RUNNING)))
        .all()
    ):
        ext_tags = ext_agent.tags if isinstance(ext_agent.tags, dict) else {}
        is_builtin = bool(
            ext_agent.name == "forge-local"
            or ext_tags.get("_forge_builtin")
            or (not ext_agent.managed and ext_tags.get("builtin") is True)
        )
        is_incluster = bool(
            ext_agent.provision_status == "incluster"
            or ext_tags.get("agent_mode") == "incluster"
            or ext_agent.name.startswith("incluster-cluster-")
        )
        if is_builtin or is_incluster:
            continue
        ext_cid = ext_agent.cluster_id
        if ext_cid is not None and ext_cid != cluster.id:
            continue
        if ext_cid is None and ext_agent.project_id is not None and ext_agent.project_id != cluster.project_id:
            continue
        external_agents_connected += 1

    has_gw = False
    pool_groups: list[str] = []
    has_f5_epp_crd = False
    has_aigw_crd = False
    f5_epps: list[dict] = []
    pools: list[dict] = []
    aigws: list[dict] = []
    cne_items: list[dict] = []
    crd_names: set[str] = set()
    gpu_cap = 0
    sim_k8s_found = False
    sim_deployed = False
    sim_orphaned = False
    sim_engine: str | None = None
    sim_model: str | None = None
    sim_preset: str | None = None

    sim_target = (
        db.query(BenchmarkTarget)
        .filter(
            BenchmarkTarget.cluster_id == cluster.id,
            BenchmarkTarget.llm_namespace == SIMULATOR_NAMESPACE,
            BenchmarkTarget.status != BenchmarkTargetStatus.INACTIVE.value,
        )
        .first()
    )
    if sim_target:
        sim_model = sim_target.llm_model
        if isinstance(sim_target.tags, dict):
            sim_engine = sim_target.tags.get("simulator_engine")
            sim_preset = sim_target.tags.get("simulator_model_preset") or _infer_preset_for_model(sim_model)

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
            pool_groups.append("inference.networking.x-k8s.io/v1alpha2")
        has_f5_epp_crd = "f5-epps.inference.k8s.f5.com" in crd_names
        has_aigw_crd = "aigateways.k8s.f5.com" in crd_names
        cne_items = _safe_list_all_custom(custom, group="k8s.f5.com", version="v1", plural="cneinstances")

        if has_f5_epp_crd:
            for item in _safe_list_all_custom(custom, group="inference.k8s.f5.com", version="v1alpha1", plural="f5-epps"):
                meta = item.get("metadata") or {}
                conds = (item.get("status") or {}).get("conditions") or []
                avail = any(c.get("type") == "Available" and c.get("status") == "True" for c in conds)
                f5_epps.append({"name": meta.get("name"), "namespace": meta.get("namespace"), "available": avail})

        for grp_ver in pool_groups:
            grp, ver = grp_ver.split("/", 1)
            items = _safe_list_all_custom(custom, group=grp, version=ver, plural="inferencepools")
            if not items and grp == "inference.networking.x-k8s.io":
                items = _safe_list_all_custom(custom, group=grp, version="v1alpha1", plural="inferencepools")
            for item in items:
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
                sim_k8s_found = True
                if sim_target is not None:
                    sim_engine = (dep.metadata.labels or {}).get("forge.f5.com/simulator-engine") or sim_engine or "llm-d-sim"
            elif dname == INCLUSTER_AGENT_DEPLOYMENT:
                agent_deployed = True
    except Exception as exc:
        logger.debug("Cluster benchmark readiness live scan skipped/partial for cluster %s: %s", cluster.id, exc)

    sim_deployed = bool(sim_k8s_found and sim_target is not None)
    sim_orphaned = bool(sim_k8s_found and sim_target is None)

    bnk_ver, bnk_src, avail_vers = resolve_cluster_bnk_version(
        db, cluster, crd_names=crd_names, cne_items=cne_items
    )

    epp_ready = bool(has_f5_epp_crd and pool_groups and (gpu_cap > 0 or sim_deployed))
    if not agent_deployed and not agent_connected and external_agents_connected == 0:
        rec = "Deploy In-Cluster Benchmark Agent (zero SSH required)"
    elif gpu_cap == 0 and not sim_deployed:
        rec = "Deploy 1-Click CPU-Only GPU Simulator (llm-d-sim or nvidia-dynamo-mocker)"
    elif has_f5_epp_crd and not f5_epps:
        rec = "Wire F5EPP + InferencePool route or run F5 BNK EPP Prefix-Cache A/B blueprint"
    else:
        rec = "Ready to run F5 BNK EPP A/B benchmark blueprint"

    return {
        "cluster_id": cluster.id,
        "cluster_name": cluster.name,
        "project_id": cluster.project_id,
        "bnk_version": bnk_ver,
        "bnk_version_source": bnk_src,
        "available_bnk_versions": avail_vers,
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
        "simulator_orphaned": sim_orphaned,
        "simulator_engine": sim_engine,
        "simulator_model": sim_model,
        "simulator_model_preset": sim_preset,
        "default_simulator_preset": DEFAULT_SIMULATOR_PRESET,
        "default_simulator_model": DEFAULT_SIMULATOR_MODEL,
        "supported_simulator_engines": ["llm-d-sim", "nvidia-dynamo-mocker"],
        "incluster_agent_deployed": agent_deployed,
        "incluster_agent_connected": agent_connected,
        "external_agents_connected": external_agents_connected,
        "epp_ready": epp_ready,
        "recommended_action": rec,
    }


# ---------------------------------------------------------------------------
# Track 4: F5EPP Dynamo Mode, Picker Switching, 4-Gate Rollout & :9090/metrics
# ---------------------------------------------------------------------------


def parse_epp_pool_yaml_picker(pool_yaml: str | None) -> tuple[str, dict[str, float] | None]:
    """Parse ConfigMap `<epp>-config` `data['pool.yaml']` for active picker & weights."""
    if not pool_yaml or not isinstance(pool_yaml, str):
        return "hcl-picker", None
    try:
        parsed = yaml.safe_load(pool_yaml)
        plugins = ((parsed.get("plugins") if isinstance(parsed, dict) else None) or [])
        for pl in plugins:
            if not isinstance(pl, dict):
                continue
            ptype = str(pl.get("type") or "")
            if ptype in ("linear-weighted-picker", "hcl-picker") or pl.get("name") == "picker":
                eff_type = ptype or "hcl-picker"
                if eff_type == "linear-weighted-picker":
                    params = pl.get("parameters") if isinstance(pl.get("parameters"), dict) else {}
                    weights = {
                        "prefix_weight": float(params.get("prefix_weight", 4.0)),
                        "queue_weight": float(params.get("queue_weight", 2.0)),
                        "kv_weight": float(params.get("kv_weight", 2.0)),
                    }
                    return "linear-weighted-picker", weights
                return eff_type, None
    except Exception:
        pass
    if "linear-weighted-picker" in pool_yaml:
        return "linear-weighted-picker", {"prefix_weight": 4.0, "queue_weight": 2.0, "kv_weight": 2.0}
    return "hcl-picker", None


def inspect_f5_epp_state(
    api_client: Any,
    namespace: str,
    epp_name: str,
) -> dict[str, Any] | None:
    """Read live F5EPP CR + `<epp>-config` ConfigMap (`pool.yaml`) to extract engine, NATS, picker, and conditions."""
    try:
        custom = k8s_client.CustomObjectsApi(api_client)
        core = k8s_client.CoreV1Api(api_client)
        epp_obj = custom.get_namespaced_custom_object(
            group="inference.k8s.f5.com",
            version="v1alpha1",
            namespace=namespace,
            plural="f5-epps",
            name=epp_name,
            _request_timeout=8,
        )
    except Exception:
        return None
    if not isinstance(epp_obj, dict):
        return None

    spec = epp_obj.get("spec") if isinstance(epp_obj.get("spec"), dict) else {}
    status = epp_obj.get("status") if isinstance(epp_obj.get("status"), dict) else {}
    resolved = status.get("resolved") if isinstance(status.get("resolved"), dict) else {}
    conds_list = status.get("conditions") if isinstance(status.get("conditions"), list) else []
    conditions = {
        str(c.get("type")): str(c.get("status"))
        for c in conds_list
        if isinstance(c, dict) and c.get("type")
    }
    config_source = str(resolved.get("configSource") or ("Merged" if spec.get("eppConfig") else "Generated"))
    engine = str(spec.get("engine") or "vllm")
    nats_url = str(spec.get("natsURL") or "").strip() or None
    pool_name = str(((spec.get("poolRef") or {}).get("name")) or "") or None

    pool_yaml: str | None = None
    try:
        cm = core.read_namespaced_config_map(f"{epp_name}-config", namespace, _request_timeout=6)
        pool_yaml = (cm.data or {}).get("pool.yaml") if cm else None
    except Exception:
        pool_yaml = None

    picker_type, picker_weights = parse_epp_pool_yaml_picker(pool_yaml)
    if pool_yaml is None and isinstance(spec.get("eppConfig"), dict):
        plugins = (((spec["eppConfig"].get("config") or {}).get("plugins")) or [])
        for pl in plugins:
            if isinstance(pl, dict) and pl.get("name") == "picker":
                picker_type = str(pl.get("type") or "hcl-picker")
                if picker_type == "linear-weighted-picker":
                    p = pl.get("parameters") if isinstance(pl.get("parameters"), dict) else {}
                    picker_weights = {
                        "prefix_weight": float(p.get("prefix_weight", 4.0)),
                        "queue_weight": float(p.get("queue_weight", 2.0)),
                        "kv_weight": float(p.get("kv_weight", 2.0)),
                    }
    return {
        "epp_name": epp_name,
        "namespace": namespace,
        "engine": engine,
        "nats_url": nats_url,
        "pool_name": pool_name,
        "config_source": config_source,
        "picker_type": picker_type,
        "picker_weights": picker_weights,
        "conditions": conditions,
        "epp_config": spec.get("eppConfig"),
        "pool_yaml": pool_yaml,
        "generation": (epp_obj.get("metadata") or {}).get("generation") if isinstance(epp_obj.get("metadata"), dict) else None,
        "observed_generation": status.get("observedGeneration"),
    }


def _verify_nats_url_reachable_in_cluster(core: Any, default_ns: str, nats_url: str | None) -> None:
    """Validate that a Dynamo NATS URL is non-empty and its in-cluster Service resolves."""
    if not nats_url or not str(nats_url).strip():
        raise AppError(
            code="DYNAMO_NATS_REQUIRED",
            message="F5EPP engine='dynamo' requires a non-empty spec.natsURL (e.g. 'nats://nats.ns.svc:4222').",
            status_code=422,
        )
    parsed = urlparse(nats_url if "://" in nats_url else f"nats://{nats_url}")
    host = (parsed.hostname or "").strip()
    if not host:
        raise AppError(
            code="DYNAMO_NATS_INVALID",
            message=f"Invalid spec.natsURL {nats_url!r}: missing hostname.",
            status_code=422,
        )
    parts = host.split(".")
    if len(parts) == 1 or host.endswith(".svc") or host.endswith(".svc.cluster.local") or len(parts) == 2:
        svc_name = parts[0]
        svc_ns = parts[1] if len(parts) >= 2 and parts[1] != "svc" else default_ns
        try:
            svc = core.read_namespaced_service(svc_name, svc_ns, _request_timeout=6)
            if svc is None:
                raise RuntimeError("Service not found")
        except ApiException as exc:
            if exc.status == 404:
                raise AppError(
                    code="DYNAMO_NATS_UNREACHABLE",
                    message=f"Dynamo NATS Service '{svc_ns}/{svc_name}' referenced by spec.natsURL ({nats_url}) was not found.",
                    status_code=422,
                ) from exc
        except AppError:
            raise
        except Exception:
            pass


def _resolve_epp_identity(target: BenchmarkTarget, deploy: ProxyDeployment) -> tuple[str, str]:
    rinfo = deploy.routing_info if isinstance(deploy.routing_info, dict) else {}
    ns = str(rinfo.get("epp_namespace") or target.llm_namespace or "default")
    epp_name = str(rinfo.get("epp_name") or (f"{deploy.helm_release}-epp" if deploy.helm_release else ""))
    if not epp_name:
        raise BadRequestError(
            f"Proxy deployment {deploy.id} has no F5EPP name recorded in routing_info or helm_release",
            code="MISSING_EPP_NAME",
        )
    return ns, epp_name


def _watch_epp_rollout_and_conditions(
    api_client: Any,
    namespace: str,
    epp_name: str,
    *,
    timeout_sec: float = 180.0,
    poll_interval: float = 1.0,
    min_epp_generation: int | None = None,
    expected_picker: str | None = None,
) -> tuple[bool, str | None, dict[str, Any]]:
    """4-Gate Rollout Watch: Deployment rollout (0 CrashLoopBackOff), F5EPP 4 conditions, ConfigMap & new pod log."""
    apps = k8s_client.AppsV1Api(api_client)
    core = k8s_client.CoreV1Api(api_client)
    deadline = time.monotonic() + timeout_sec
    last_state: dict[str, Any] = {}

    while time.monotonic() < deadline:
        # Check pods belonging to EPP deployment for CrashLoopBackOff / parser failures
        try:
            pods_resp = core.list_namespaced_pod(namespace, _request_timeout=8)
            epp_pods = [
                p
                for p in (pods_resp.items or [])
                if p.metadata and p.metadata.name and p.metadata.name.startswith(f"{epp_name}-")
                and not getattr(p.metadata, "deletion_timestamp", None)
            ]
            for pod in epp_pods:
                c_statuses = (pod.status.container_statuses or []) if pod.status else []
                for cs in c_statuses:
                    waiting_reason = getattr(getattr(cs.state, "waiting", None), "reason", None) if cs.state else None
                    restart_cnt = int(getattr(cs, "restart_count", 0) or 0)
                    if waiting_reason in ("CrashLoopBackOff", "Error", "CreateContainerConfigError") or restart_cnt > 0:
                        log_err = ""
                        for prev in (True, False):
                            try:
                                raw_log = core.read_namespaced_pod_log(
                                    pod.metadata.name,
                                    namespace,
                                    previous=prev,
                                    tail_lines=80,
                                    _request_timeout=6,
                                )
                                if raw_log and ("Failed to parse" in raw_log or "unknown field" in raw_log or "error" in raw_log.lower()):
                                    for line in raw_log.splitlines():
                                        if "Failed to parse" in line or "unknown field" in line:
                                            log_err = line.strip()
                                            break
                                    log_err = log_err or raw_log.strip().splitlines()[-1]
                                    break
                            except Exception:
                                continue
                        return (
                            False,
                            log_err or f"Pod {pod.metadata.name} entered {waiting_reason or 'crash-loop'}",
                            last_state,
                        )
        except Exception:
            pass

        dep_ready = False
        try:
            dep = apps.read_namespaced_deployment(epp_name, namespace, _request_timeout=8)
            desired = int((dep.spec.replicas if dep and dep.spec else None) or 1)
            st = dep.status
            if (
                st
                and (st.observed_generation or 0) >= (dep.metadata.generation or 0)
                and (st.updated_replicas or 0) == desired
                and (st.available_replicas or 0) == desired
                and (st.replicas or 0) == desired
            ):
                dep_ready = True
        except ApiException as exc:
            if exc.status == 404:
                dep_ready = True
        except Exception:
            pass

        state = inspect_f5_epp_state(api_client, namespace, epp_name)
        if state:
            last_state = state
            conds = state.get("conditions") or {}
            required_conds = ("Accepted", "ResolvedRefs", "Programmed", "Available")
            conds_ok = all(conds.get(k) == "True" for k in required_conds if k in conds) and conds.get("Available") == "True"
            obs_gen = state.get("observed_generation")
            gen_ok = min_epp_generation is None or obs_gen is None or int(obs_gen) >= int(min_epp_generation)
            picker_ok = expected_picker is None or state.get("picker_type") == expected_picker
            if dep_ready and conds_ok and gen_ok and picker_ok:
                # Gate 4: read newest Running pod log line for extra verification
                try:
                    pods_resp = core.list_namespaced_pod(namespace, _request_timeout=6)
                    running_pods = sorted(
                        [
                            p
                            for p in (pods_resp.items or [])
                            if p.metadata
                            and p.metadata.name
                            and p.metadata.name.startswith(f"{epp_name}-")
                            and not getattr(p.metadata, "deletion_timestamp", None)
                            and p.status
                            and p.status.phase == "Running"
                        ],
                        key=lambda p: getattr(p.metadata, "creation_timestamp", None) or "",
                        reverse=True,
                    )
                    if running_pods:
                        pod_log = core.read_namespaced_pod_log(
                            running_pods[0].metadata.name, namespace, tail_lines=100, _request_timeout=6
                        )
                        if pod_log:
                            last_state["startup_log_verified"] = (
                                state["picker_type"] in pod_log
                            )
                except Exception:
                    pass
                return True, None, last_state

        if timeout_sec <= 0:
            break
        time.sleep(poll_interval)

    return False, f"Timed out waiting for F5EPP {namespace}/{epp_name} rollout and conditions", last_state


def patch_f5_epp_picker(
    db: Session,
    target: BenchmarkTarget,
    deploy: ProxyDeployment,
    *,
    picker_type: str,
    weights: dict[str, float] | None = None,
    preserve_plugins: bool = True,
    rollout_timeout_sec: float = 180.0,
) -> dict[str, Any]:
    """Safely switch F5EPP picker (`hcl-picker` vs `linear-weighted-picker`) with 4-gate rollout & auto-rollback."""
    if deploy.proxy_type != "f5-bnk-epp":
        raise BadRequestError(
            f"Picker configuration is only supported on 'f5-bnk-epp' routes (got {deploy.proxy_type!r})",
            code="INVALID_PROXY_TYPE",
        )
    if weights and "prefill_weight" in weights:
        raise AppError(
            code="UNSUPPORTED_EPP_WEIGHT",
            message="prefill_weight is not supported by F5 EPP v0.12.x linear-weighted-picker; use prefix_weight, queue_weight, and kv_weight",
            status_code=422,
        )

    from models import KubernetesCluster

    cluster = db.get(KubernetesCluster, target.cluster_id)
    if not cluster:
        raise NotFoundError("kubernetes_cluster", target.cluster_id)
    namespace, epp_name = _resolve_epp_identity(target, deploy)

    api_client = KubernetesService(db).load_kubeconfig(cluster)
    custom = k8s_client.CustomObjectsApi(api_client)
    core = k8s_client.CoreV1Api(api_client)

    current = inspect_f5_epp_state(api_client, namespace, epp_name)
    if not current:
        raise NotFoundError("f5epp", f"{namespace}/{epp_name}")

    engine = current["engine"]
    nats_url = current["nats_url"]
    existing_epp_cfg = current.get("epp_config")

    # Save backup snapshot in routing_info before mutating
    rinfo = dict(deploy.routing_info) if isinstance(deploy.routing_info, dict) else {}
    if "epp_config_backup" not in rinfo:
        rinfo["epp_config_backup"] = existing_epp_cfg

    existing_plugins: list[dict[str, Any]] = []
    if preserve_plugins and isinstance(existing_epp_cfg, dict):
        raw_plugins = ((existing_epp_cfg.get("config") or {}).get("plugins")) or []
        existing_plugins = [
            dict(p)
            for p in raw_plugins
            if isinstance(p, dict) and p.get("name") != "picker" and p.get("type") not in ("hcl-picker", "linear-weighted-picker")
        ]

    if engine == "dynamo":
        _verify_nats_url_reachable_in_cluster(core, namespace, nats_url)
        if any(p.get("type") == "zmq-wire" for p in existing_plugins):
            raise AppError(
                code="DYNAMO_ZMQ_WIRE_FORBIDDEN",
                message="zmq-wire plugin cannot be used when F5EPP spec.engine == 'dynamo' (Dynamo uses dynamo-wire over NATS).",
                status_code=422,
            )

    if picker_type == "hcl-picker":
        if existing_plugins:
            patch_body: dict[str, Any] = {"spec": {"eppConfig": {"config": {"plugins": existing_plugins}}}}
        else:
            patch_body = {"spec": {"eppConfig": None}}
    else:
        picker_plugin: dict[str, Any] = {"name": "picker", "type": "linear-weighted-picker"}
        if weights:
            picker_plugin["parameters"] = {
                "prefix_weight": float(weights.get("prefix_weight", 4.0)),
                "queue_weight": float(weights.get("queue_weight", 2.0)),
                "kv_weight": float(weights.get("kv_weight", 2.0)),
            }
        patch_body = {"spec": {"eppConfig": {"config": {"plugins": [*existing_plugins, picker_plugin]}}}}

    # Gate 1: Server dry-run, then apply merge patch (CustomObjectsApi auto-selects application/merge-patch+json for dict bodies)
    custom.patch_namespaced_custom_object(
        group="inference.k8s.f5.com",
        version="v1alpha1",
        namespace=namespace,
        plural="f5-epps",
        name=epp_name,
        body=patch_body,
        dry_run="All",
        _request_timeout=15,
    )
    patched_epp = custom.patch_namespaced_custom_object(
        group="inference.k8s.f5.com",
        version="v1alpha1",
        namespace=namespace,
        plural="f5-epps",
        name=epp_name,
        body=patch_body,
        _request_timeout=15,
    )
    patched_gen = (
        ((patched_epp.get("metadata") or {}).get("generation"))
        if isinstance(patched_epp, dict) and isinstance(patched_epp.get("metadata"), dict)
        else None
    )

    # Gates 2-4: Rollout watch + CrashLoop parser check + F5EPP 4 conditions + ConfigMap/pod log
    ok, err_detail, final_state = _watch_epp_rollout_and_conditions(
        api_client,
        namespace,
        epp_name,
        timeout_sec=rollout_timeout_sec,
        min_epp_generation=patched_gen if isinstance(patched_gen, int) else None,
        expected_picker=picker_type,
    )
    if not ok:
        # Automatic rollback to backup / null!
        rollback_cfg = rinfo.get("epp_config_backup")
        try:
            custom.patch_namespaced_custom_object(
                group="inference.k8s.f5.com",
                version="v1alpha1",
                namespace=namespace,
                plural="f5-epps",
                name=epp_name,
                body={"spec": {"eppConfig": rollback_cfg}},
                _request_timeout=15,
            )
        except Exception as rb_exc:
            logger.warning("Auto-rollback of F5EPP %s/%s failed: %s", namespace, epp_name, rb_exc)
        raise AppError(
            code="EPP_ROLLOUT_FAILED_ROLLED_BACK",
            message=f"F5EPP rollout failed and was automatically rolled back: {err_detail}",
            status_code=422,
            details={"rolled_back": True, "epp_name": epp_name, "parser_error": err_detail},
        )

    eff_picker = str(final_state.get("picker_type") or picker_type)
    eff_weights = final_state.get("picker_weights")
    eff_source = str(final_state.get("config_source") or ("Generated" if patch_body["spec"]["eppConfig"] is None else "Merged"))

    rinfo.update(
        {
            "epp_name": epp_name,
            "epp_namespace": namespace,
            "engine": engine,
            "nats_url": nats_url,
            "pool_name": final_state.get("pool_name") or rinfo.get("pool_name"),
            "config_source": eff_source,
            "picker_type": eff_picker,
            "picker_weights": eff_weights,
        }
    )
    deploy.routing_info = rinfo
    deploy.updated_at = datetime.now(UTC)
    db.flush()

    return {
        "proxy_id": deploy.id,
        "target_id": target.id,
        "epp_name": epp_name,
        "namespace": namespace,
        "engine": engine,
        "nats_url": nats_url,
        "config_source": eff_source,
        "picker_type": eff_picker,
        "picker_weights": eff_weights,
        "conditions": final_state.get("conditions") or {},
        "pool_name": final_state.get("pool_name") or rinfo.get("pool_name"),
        "pool_selector_role": rinfo.get("pool_selector_role"),
        "rolled_back": False,
        "message": f"F5EPP {epp_name} active picker verified as {eff_picker} (configSource={eff_source})",
    }


def reset_f5_epp_picker(
    db: Session,
    target: BenchmarkTarget,
    deploy: ProxyDeployment,
    *,
    rollout_timeout_sec: float = 180.0,
) -> dict[str, Any]:
    """Reset F5EPP picker override back to Generated (`hcl-picker`) with 4-gate rollout verification."""
    res = patch_f5_epp_picker(
        db,
        target,
        deploy,
        picker_type="hcl-picker",
        weights=None,
        preserve_plugins=True,
        rollout_timeout_sec=rollout_timeout_sec,
    )
    rinfo = dict(deploy.routing_info) if isinstance(deploy.routing_info, dict) else {}
    rinfo.pop("epp_config_backup", None)
    deploy.routing_info = rinfo
    db.flush()
    return res


def parse_epp_prometheus_metrics(metrics_text: str) -> dict[str, Any]:
    """Extract linear-weighted-picker vs hcl-picker counters from F5EPP :9090/metrics exposition."""
    linear_picks = 0.0
    hcl_picks = 0.0
    hcl_paths: dict[str, float] = {}

    for raw_line in (metrics_text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("inference_extension_plugin_duration_seconds_count") and "linear-weighted-picker" in line:
            parts = line.split()
            if len(parts) >= 2:
                try:
                    linear_picks += float(parts[-1])
                except ValueError:
                    pass
        elif line.startswith("epp_hcl_pick_path_total"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    val = float(parts[-1])
                    hcl_picks += val
                    m_path = re.search(r'path="([^"]+)"', line)
                    key = m_path.group(1) if m_path else "total"
                    hcl_paths[key] = hcl_paths.get(key, 0.0) + val
                except ValueError:
                    pass

    verified: str | None = None
    if linear_picks > 0 and hcl_picks == 0:
        verified = "linear-weighted-picker"
    elif hcl_picks > 0 and linear_picks == 0:
        verified = "hcl-picker"
    elif linear_picks > 0 and hcl_picks > 0:
        verified = "linear-weighted-picker" if linear_picks >= hcl_picks else "hcl-picker"
    return {
        "linear_weighted_picks": linear_picks,
        "hcl_picks": hcl_picks,
        "hcl_pick_paths": hcl_paths,
        "verified_active_picker": verified,
    }


def scrape_f5_epp_metrics(
    db: Session,
    target: BenchmarkTarget,
    deploy: ProxyDeployment,
) -> dict[str, Any]:
    """Query `http://<epp-svc>:9090/metrics` via K8s API Service proxy and parse picker counters."""
    if deploy.proxy_type != "f5-bnk-epp":
        raise BadRequestError(
            f"EPP :9090/metrics is only available for 'f5-bnk-epp' proxies (got {deploy.proxy_type!r})",
            code="INVALID_PROXY_TYPE",
        )
    from models import KubernetesCluster

    cluster = db.get(KubernetesCluster, target.cluster_id)
    if not cluster:
        raise NotFoundError("kubernetes_cluster", target.cluster_id)
    namespace, epp_name = _resolve_epp_identity(target, deploy)

    try:
        api_client = KubernetesService(db).load_kubeconfig(cluster)
        raw = api_client.call_api(
            f"/api/v1/namespaces/{namespace}/services/http:{epp_name}:{EPP_METRICS_PORT}/proxy/metrics",
            "GET",
            auth_settings=["BearerToken"],
            response_type="str",
            _return_http_data_only=True,
            _request_timeout=8,
        )
        parsed = parse_epp_prometheus_metrics(str(raw or ""))
        return {
            "proxy_id": deploy.id,
            "target_id": target.id,
            "epp_name": epp_name,
            "namespace": namespace,
            "reachable": True,
            **parsed,
            "detail": (
                f"Scraped {namespace}/{epp_name}:{EPP_METRICS_PORT}/metrics — "
                f"linear_weighted_picks={parsed['linear_weighted_picks']:.0f}, hcl_picks={parsed['hcl_picks']:.0f}"
            ),
        }
    except Exception as exc:
        return {
            "proxy_id": deploy.id,
            "target_id": target.id,
            "epp_name": epp_name,
            "namespace": namespace,
            "reachable": False,
            "linear_weighted_picks": 0.0,
            "hcl_picks": 0.0,
            "hcl_pick_paths": {},
            "verified_active_picker": None,
            "detail": f"Could not scrape {namespace}/{epp_name}:{EPP_METRICS_PORT}/metrics: {exc}",
        }
