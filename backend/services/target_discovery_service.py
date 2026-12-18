"""
Target Discovery Service — auto-discover LLM services on a K8s cluster
and create BenchmarkTarget + ProxyDeployment records.

Phase 5b: One-click cluster scan that finds:
  1. LLM inference services (vLLM, TGI, LiteLLM, Ollama, Triton, etc.)
  2. Auto-creates BenchmarkTarget records for each discovered LLM service
  3. Then runs proxy discovery on each new target (via ProxyDiscoveryService)

Detection heuristics (ordered by confidence):
  - Known labels/names: vllm, tgi, text-generation, litellm, ollama, triton
  - Known ports: 8000 (vLLM), 8080 (TGI/generic), 11434 (Ollama), 8001 (Triton)
  - Container image patterns: vllm/vllm, ghcr.io/huggingface/text-generation-inference
  - GPU resource requests (nvidia.com/gpu) on backing pods
"""

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from kubernetes import client as k8s_client
from kubernetes.client.rest import ApiException
from sqlalchemy.orm import Session

from core.errors import NotFoundError
from models.benchmark import BenchmarkTarget
from services.kubernetes import KubernetesService
from services.proxy_deploy_service import _model_from_container, _served_model_from_container

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Heuristics for identifying LLM inference services
# ---------------------------------------------------------------------------

# Service/deployment name substrings that indicate an LLM inference server
LLM_NAME_PATTERNS = frozenset({
    "vllm", "sglang", "nim", "tgi", "text-generation", "litellm", "ollama",
    "triton", "inference", "llm", "genai", "chat",
})

# Known inference server ports (service.spec.ports[].port)
LLM_PORTS = frozenset({8000, 8080, 11434, 8001, 5000, 3000})

# Container image substrings that indicate LLM inference
LLM_IMAGE_PATTERNS = frozenset({
    "vllm/vllm", "vllm-openai",
    "lmsysorg/sglang", "sglang",
    "nvcr.io/nim/",
    "text-generation-inference", "huggingface/tgi",
    "litellm/litellm",
    "ollama/ollama",
    "nvcr.io/nvidia/tritonserver",
    "ghcr.io/huggingface",
    "llm-d-inference-sim",
    "dynamo-planner",
})

# Namespaces to skip (infrastructure, not user workloads; forge-benchmarks stays scannable for GPU simulators)
SKIP_NAMESPACES = frozenset({
    "kube-system", "kube-public", "kube-node-lease",
    "cert-manager", "ingress-nginx", "metallb-system",
    "monitoring", "prometheus", "grafana",
    "envoy-gateway-system", "envoy-ai-gateway-system", "agentgateway-system",
    "haproxy-controller",
    "f5-bnk", "f5-cne-system", "f5-cne-core", "f5-operator", "f5-utils",
    "local-path-storage", "calico-system", "tigera-operator",
})

# Default LLM endpoint (OpenAI-compatible chat completions)
DEFAULT_LLM_ENDPOINT = "/v1/chat/completions"


# ---------------------------------------------------------------------------
# Discovery result
# ---------------------------------------------------------------------------

class DiscoveredLLMService:
    """An LLM service found during cluster scan."""

    __slots__ = (
        "service_name", "namespace", "base_url", "port",
        "confidence", "reason", "model_hint",
        "gpu_count", "image", "labels", "endpoint", "tags",
    )

    def __init__(
        self,
        service_name: str,
        namespace: str,
        base_url: str,
        port: int,
        *,
        confidence: str = "low",  # high | medium | low
        reason: str = "",
        model_hint: str | None = None,
        gpu_count: int = 0,
        image: str | None = None,
        labels: dict[str, str] | None = None,
        endpoint: str = DEFAULT_LLM_ENDPOINT,
        tags: dict[str, Any] | None = None,
    ):
        self.service_name = service_name
        self.namespace = namespace
        self.base_url = base_url
        self.port = port
        self.confidence = confidence
        self.reason = reason
        self.model_hint = model_hint
        self.gpu_count = gpu_count
        self.image = image
        self.labels = labels or {}
        self.endpoint = endpoint or DEFAULT_LLM_ENDPOINT
        self.tags = tags or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "service_name": self.service_name,
            "namespace": self.namespace,
            "base_url": self.base_url,
            "port": self.port,
            "confidence": self.confidence,
            "reason": self.reason,
            "model_hint": self.model_hint,
            "gpu_count": self.gpu_count,
            "image": self.image,
            "endpoint": self.endpoint,
            "tags": self.tags,
        }


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class TargetDiscoveryService:
    """Scan a K8s cluster for LLM services and auto-create BenchmarkTargets."""

    def __init__(self, db: Session):
        self.db = db
        self.k8s = KubernetesService(db)

    def discover_targets(
        self,
        cluster_id: int,
        *,
        auto_create: bool = True,
        run_proxy_discovery: bool = True,
        selected_urls: list[str] | None = None,
    ) -> dict[str, Any]:
        """Scan a cluster for LLM services and optionally create targets + discover proxies.

        Args:
            cluster_id: ID of the registered KubernetesCluster.
            auto_create: If True, create BenchmarkTarget records for discovered LLMs.
            run_proxy_discovery: If True, also run proxy discovery on each new target.
            selected_urls: If provided, only create targets for services matching these base_urls.

        Returns:
            Dict with discovered services, created targets, and proxy discovery results.
        """
        from models.kubernetes import KubernetesCluster

        cluster = self.db.query(KubernetesCluster).filter(
            KubernetesCluster.id == cluster_id,
        ).first()
        if not cluster:
            raise NotFoundError("kubernetes_cluster", cluster_id)

        api_client = self.k8s.load_kubeconfig(cluster)

        # 1. Scan for LLM services across all namespaces + F5 BNK AIGateway CRDs
        discovered = self._scan_all_namespaces(api_client)
        discovered.extend(self._discover_bnk_aigateways(api_client))

        # 2. Enrich with GPU info from backing pods
        self._enrich_with_pod_info(api_client, discovered)

        # 3. De-duplicate (same service found via multiple heuristics)
        discovered = self._deduplicate(discovered)

        # Sort by confidence (high first), then by name
        confidence_order = {"high": 0, "medium": 1, "low": 2}
        discovered.sort(key=lambda d: (confidence_order.get(d.confidence, 3), d.namespace, d.service_name))

        result: dict[str, Any] = {
            "cluster_id": cluster_id,
            "cluster_name": cluster.name,
            "discovered_services": [d.to_dict() for d in discovered],
            "discovered_count": len(discovered),
            "created_targets": [],
            "proxy_results": [],
        }

        # 4. Auto-create BenchmarkTarget records (optionally filtered by selected URLs)
        if auto_create and discovered:
            to_create = discovered
            if selected_urls is not None:
                selected_set = set(selected_urls)
                to_create = [d for d in discovered if d.base_url in selected_set]

            created_targets = self._create_targets(cluster_id, cluster.name, to_create)
            result["created_targets"] = [
                {"id": t.id, "name": t.name, "llm_base_url": t.llm_base_url, "status": "new"}
                for t in created_targets
            ]

            # 5. Run proxy discovery on each new target
            if run_proxy_discovery and created_targets:
                from services.proxy_discovery_service import ProxyDiscoveryService
                proxy_svc = ProxyDiscoveryService(self.db)
                for target in created_targets:
                    try:
                        proxy_results = proxy_svc.discover_all(target, auto_create=True)
                        found_count = sum(1 for r in proxy_results if r["found"])
                        result["proxy_results"].append({
                            "target_id": target.id,
                            "target_name": target.name,
                            "discovered_proxies": found_count,
                            "total_scanned": len(proxy_results),
                        })
                    except Exception as exc:
                        logger.warning(
                            "Proxy discovery failed for target %s: %s",
                            target.name, exc,
                        )
                        result["proxy_results"].append({
                            "target_id": target.id,
                            "target_name": target.name,
                            "error": str(exc),
                        })

            # Do not auto-insert BenchmarkConfig rows on cluster scan (keeps Saved Profiles clean)
            result["created_configs"] = []

        return result

    # ------------------------------------------------------------------
    # Namespace scanner
    # ------------------------------------------------------------------

    def _scan_all_namespaces(
        self,
        api_client: k8s_client.ApiClient,
    ) -> list[DiscoveredLLMService]:
        """Scan all non-system namespaces for LLM services in parallel."""
        core = k8s_client.CoreV1Api(api_client)

        # Get all namespaces, filter out system ones
        try:
            ns_list = core.list_namespace(_request_timeout=10)
            namespaces = [
                ns.metadata.name for ns in ns_list.items
                if ns.metadata.name not in SKIP_NAMESPACES
            ]
        except ApiException as e:
            logger.error("Failed to list namespaces: %s", e.reason)
            return []

        if not namespaces:
            return []

        # Scan each namespace in parallel
        discovered: list[DiscoveredLLMService] = []

        with ThreadPoolExecutor(max_workers=min(len(namespaces), 10)) as executor:
            futures = {
                executor.submit(self._scan_namespace, api_client, ns): ns
                for ns in namespaces
            }
            for future in as_completed(futures):
                ns = futures[future]
                try:
                    results = future.result()
                    discovered.extend(results)
                except Exception as exc:
                    logger.debug("Failed to scan namespace %s: %s", ns, exc)

        return discovered

    def _discover_bnk_aigateways(
        self,
        api_client: k8s_client.ApiClient,
    ) -> list[DiscoveredLLMService]:
        """Discover F5 BNK AIGateway (k8s.f5.com/v1) + AppPolicy / AIModel targets."""
        from services.proxy_deploy_service import _select_gateway_listener_for_namespace

        custom = k8s_client.CustomObjectsApi(api_client)
        found: list[DiscoveredLLMService] = []
        try:
            aigws_resp = custom.list_cluster_custom_object("k8s.f5.com", "v1", "aigateways", _request_timeout=10)
        except Exception:
            return []
        items = aigws_resp.get("items") if isinstance(aigws_resp, dict) else None
        if not isinstance(items, list) or not items:
            return []

        def _safe_items(group: str, version: str, plural: str) -> list[dict]:
            try:
                resp = custom.list_cluster_custom_object(group, version, plural, _request_timeout=10)
                raw = resp.get("items") if isinstance(resp, dict) else None
                return [x for x in raw if isinstance(x, dict)] if isinstance(raw, list) else []
            except Exception:
                return []

        gateways = _safe_items("gateway.networking.k8s.io", "v1", "gateways")
        aimodels = _safe_items("k8s.f5.com", "v1", "aimodels")
        aitenants = _safe_items("k8s.f5.com", "v1", "aitenants")
        apppolicies = _safe_items("gateway.k8s.f5.com", "v1", "apppolicies")

        gw_index: dict[tuple[str, str], dict] = {}
        for gw in gateways:
            meta = gw.get("metadata") or {}
            if meta.get("name"):
                gw_index[(meta.get("namespace", "default"), meta["name"])] = gw

        has_virtual_keys = any(bool((t.get("spec") or {}).get("virtualKeys")) for t in aitenants)
        vk_secret_ref: dict[str, str] | None = None
        for tenant in aitenants:
            t_ns = (tenant.get("metadata") or {}).get("namespace", "default")
            for vk_entry in ((tenant.get("spec") or {}).get("virtualKeys") or []):
                if not isinstance(vk_entry, dict):
                    continue
                sec_ref = vk_entry.get("secretRef") or vk_entry.get("valueFrom", {}).get("secretKeyRef")
                if isinstance(sec_ref, dict) and sec_ref.get("name"):
                    vk_secret_ref = {
                        "name": str(sec_ref["name"]),
                        "namespace": str(sec_ref.get("namespace") or t_ns),
                        "key": str(sec_ref.get("key") or "api-key"),
                    }
                    break
            if vk_secret_ref:
                break

        default_model = None
        for m in aimodels:
            mspec = m.get("spec") or {}
            default_model = mspec.get("modelName") or mspec.get("model") or (m.get("metadata") or {}).get("name")
            if default_model:
                break

        for aigw in items:
            if not isinstance(aigw, dict):
                continue
            meta = aigw.get("metadata") or {}
            spec = aigw.get("spec") or {}
            ns = meta.get("namespace", "default")
            name = meta.get("name", "aigateway")

            # Resolve attached Gateway via spec.gatewayRef, AppPolicy targetRef, or Gateway in same/default namespace
            matched_gw = None
            gw_ref = spec.get("gatewayRef")
            if isinstance(gw_ref, dict) and gw_ref.get("name"):
                matched_gw = gw_index.get((gw_ref.get("namespace", ns), gw_ref["name"]))
            if not matched_gw:
                for pol in apppolicies:
                    pspec = pol.get("spec") or {}
                    pns = (pol.get("metadata") or {}).get("namespace", ns)
                    tref = pspec.get("targetRef") or {}
                    if tref.get("kind") == "Gateway" and tref.get("name"):
                        matched_gw = gw_index.get((tref.get("namespace", pns), tref["name"]))
                        if matched_gw:
                            break
            if not matched_gw and gateways:
                matched_gw = gw_index.get((ns, name)) or gateways[0]
            if not matched_gw:
                continue

            gw_spec = matched_gw.get("spec") or {}
            gw_meta = matched_gw.get("metadata") or {}
            addrs = ((matched_gw.get("status") or {}).get("addresses") or []) or (gw_spec.get("addresses") or [])
            vip = addrs[0].get("value") if addrs and isinstance(addrs[0], dict) else None
            if not vip:
                continue
            listeners = gw_spec.get("listeners") or []
            chosen_l, _ = _select_gateway_listener_for_namespace(
                listeners, gw_namespace=str(gw_meta.get("namespace") or ns), route_namespace=ns
            )
            l0 = chosen_l or (listeners[0] if listeners and isinstance(listeners[0], dict) else {})
            port = int(l0.get("port") or 80)
            proto = str(l0.get("protocol") or "HTTP").upper()
            scheme = "https" if proto in ("HTTPS", "TLS") or port in (443, 8443) else "http"
            base_url = f"{scheme}://{vip}:{port}"

            tags: dict[str, Any] = {
                "aigateway": True,
                "aigateway_name": name,
                "gateway_name": gw_meta.get("name"),
                "gateway_namespace": gw_meta.get("namespace", ns),
                "virtual_key_required": has_virtual_keys,
                "tls": scheme == "https",
            }
            if vk_secret_ref:
                tags["virtual_key_secret"] = vk_secret_ref

            found.append(
                DiscoveredLLMService(
                    service_name=f"aigateway-{name}",
                    namespace=ns,
                    base_url=base_url,
                    port=port,
                    confidence="high",
                    reason=f"F5 BNK AIGateway CRD '{ns}/{name}' on Gateway VIP {vip}",
                    model_hint=spec.get("defaultModel") or default_model or "gpt-4o-mini",
                    endpoint=DEFAULT_LLM_ENDPOINT,
                    tags=tags,
                )
            )
        return found

    def _model_from_service_pods(
        self,
        core: k8s_client.CoreV1Api,
        namespace: str,
        selector: dict | None,
    ) -> str | None:
        """Extract the request model name from the backing vLLM pods.

        Benchmark requests put this in the OpenAI ``model`` field, so it must be the
        vLLM ``--served-model-name`` when set; otherwise vLLM defaults the served name
        to ``--model`` (incl. the positional ``vllm serve <model>`` / shell-wrapped
        forms), so we fall back to that. Reuses the proxy-deploy parsers. Returns None
        if the Service has no selector, no pods, or no model arg.
        """
        if not selector:
            return None
        label_selector = ",".join(f"{k}={v}" for k, v in selector.items())
        try:
            pods = core.list_namespaced_pod(
                namespace=namespace, label_selector=label_selector, _request_timeout=10,
            )
        except ApiException:
            return None
        for pod in (pods.items or []):
            containers = (pod.spec.containers if pod.spec else None) or []
            # Prefer an inference container (vLLM, NIM, SGLang, TGI), then scan the rest.
            ordered = sorted(
                containers,
                key=lambda c: 0
                if any(k in ((c.name or "") + (c.image or "")).lower() for k in ("vllm", "nim", "sglang", "tgi"))
                else 1,
            )
            for c in ordered:
                spec = {"command": c.command or [], "args": c.args or []}
                model = _served_model_from_container(spec) or _model_from_container(spec)
                if model:
                    return model
                # Check --model-path (SGLang) and standard inference env vars (NIM, TGI, vLLM)
                raw_tokens = [*(c.command or []), *(c.args or [])]
                for idx, tok in enumerate(raw_tokens):
                    if tok.startswith("--model-path="):
                        val = tok.split("=", 1)[1].strip()
                        if val:
                            return val
                    if tok == "--model-path" and idx + 1 < len(raw_tokens):
                        val = str(raw_tokens[idx + 1]).strip()
                        if val and not val.startswith("-"):
                            return val
                env_map = {
                    str(e.name): str(e.value).strip()
                    for e in (c.env or [])
                    if getattr(e, "name", None) and getattr(e, "value", None)
                }
                for env_key in ("SERVED_MODEL_NAME", "NIM_MODEL_NAME", "MODEL_ID", "VLLM_MODEL", "MODEL_NAME"):
                    if env_map.get(env_key):
                        return env_map[env_key]
        return None

    def _probe_service_models_via_apiserver(
        self,
        api_client: k8s_client.ApiClient,
        namespace: str,
        service_name: str,
        port: int,
        scheme: str = "http",
    ) -> str | None:
        """Probe OpenAI /v1/models through the K8s API service proxy for exact served model ID."""
        svc_qual = f"https:{service_name}:{port}" if scheme == "https" else f"{service_name}:{port}"
        path = f"/api/v1/namespaces/{namespace}/services/{svc_qual}/proxy/v1/models"
        try:
            raw = api_client.call_api(
                path,
                "GET",
                auth_settings=["BearerToken"],
                response_type="object",
                _return_http_data_only=True,
                _request_timeout=4,
            )
            items = (raw.get("data") if isinstance(raw, dict) else None) or []
            for entry in items:
                if isinstance(entry, dict) and entry.get("id"):
                    return str(entry["id"]).strip()
        except Exception:
            return None
        return None

    def _scan_namespace(
        self,
        api_client: k8s_client.ApiClient,
        namespace: str,
    ) -> list[DiscoveredLLMService]:
        """Scan a single namespace for LLM inference services."""
        core = k8s_client.CoreV1Api(api_client)
        found: list[DiscoveredLLMService] = []

        try:
            svcs = core.list_namespaced_service(
                namespace=namespace, _request_timeout=10,
            )
        except ApiException:
            return []

        for svc in svcs.items:
            name = svc.metadata.name or ""
            labels = svc.metadata.labels or {}
            ports = svc.spec.ports or []

            if not ports:
                continue

            # Skip Kubernetes internal services
            if name in ("kubernetes", "kube-dns"):
                continue

            # Score the service
            confidence = "low"
            reasons: list[str] = []

            # Check 1: Name matches known LLM patterns (HIGH confidence)
            name_lower = name.lower()
            for pattern in LLM_NAME_PATTERNS:
                if pattern in name_lower:
                    confidence = "high"
                    reasons.append(f"name contains '{pattern}'")
                    break

            # Check 2: Labels match known LLM patterns
            all_labels_str = " ".join(f"{k}={v}" for k, v in labels.items()).lower()
            for pattern in LLM_NAME_PATTERNS:
                if pattern in all_labels_str:
                    if confidence != "high":
                        confidence = "high"
                    reasons.append(f"label contains '{pattern}'")
                    break

            # Check 3: Service port matches known inference ports
            svc_ports = {p.port for p in ports}
            known_ports = svc_ports & LLM_PORTS
            if known_ports:
                if confidence == "low":
                    confidence = "medium"
                reasons.append(f"port(s) {sorted(known_ports)} match inference defaults")

            # Only include if we have at least some signal
            if not reasons:
                continue

            chosen_port_obj = _pick_http_service_port(ports)
            port = int(chosen_port_obj.port)
            scheme = _infer_service_scheme(chosen_port_obj)
            base_url = f"{scheme}://{name}.{namespace}:{port}"

            # Model id for OpenAI requests: prefer the backing vLLM pod's
            # --served-model-name (falling back to --model / positional), e.g.
            # Qwen/Qwen3-32B. Service labels/annotations (e.g. model=qwen3-32b) are
            # short aliases the model server won't accept, so they're only a fallback.
            model_hint = (
                self._model_from_service_pods(core, namespace, svc.spec.selector)
                or self._probe_service_models_via_apiserver(api_client, namespace, name, port, scheme)
                or labels.get("model")
                or labels.get("llm-model")
                or (svc.metadata.annotations or {}).get("model")
                or None
            )

            found.append(DiscoveredLLMService(
                service_name=name,
                namespace=namespace,
                base_url=base_url,
                port=port,
                confidence=confidence,
                reason="; ".join(reasons),
                model_hint=model_hint,
                labels=labels,
            ))

        return found

    # ------------------------------------------------------------------
    # Pod enrichment (GPU detection, image matching)
    # ------------------------------------------------------------------

    def _enrich_with_pod_info(
        self,
        api_client: k8s_client.ApiClient,
        discovered: list[DiscoveredLLMService],
    ) -> None:
        """Enrich discovered services with backing pod info (GPU, images)."""
        if not discovered:
            return

        core = k8s_client.CoreV1Api(api_client)

        # Group by namespace for efficient pod listing
        by_namespace: dict[str, list[DiscoveredLLMService]] = {}
        for svc in discovered:
            by_namespace.setdefault(svc.namespace, []).append(svc)

        for namespace, services in by_namespace.items():
            try:
                pods = core.list_namespaced_pod(
                    namespace=namespace, _request_timeout=10,
                )
            except ApiException:
                continue

            for svc in services:
                # Find pods that match this service (by label selector or name prefix)
                matching_pods = [
                    p for p in pods.items
                    if p.metadata.name.startswith(svc.service_name)
                    or _pod_matches_service(p, svc.service_name, svc.labels)
                ]

                for pod in matching_pods:
                    for container in (pod.spec.containers or []):
                        image = container.image or ""

                        # Check image against known LLM patterns
                        for img_pattern in LLM_IMAGE_PATTERNS:
                            if img_pattern in image.lower():
                                svc.image = image
                                if svc.confidence != "high":
                                    svc.confidence = "high"
                                    svc.reason += f"; image matches '{img_pattern}'"
                                break

                        # Check for GPU requests
                        resources = container.resources
                        if resources and resources.requests:
                            gpu = resources.requests.get("nvidia.com/gpu")
                            if gpu:
                                svc.gpu_count = max(svc.gpu_count, int(gpu))
                                if svc.confidence == "low":
                                    svc.confidence = "medium"
                                    svc.reason += "; pod requests nvidia.com/gpu"

                    # Only check first matching pod (optimization)
                    if matching_pods:
                        break

    # ------------------------------------------------------------------
    # De-duplication
    # ------------------------------------------------------------------

    def _deduplicate(
        self,
        discovered: list[DiscoveredLLMService],
    ) -> list[DiscoveredLLMService]:
        """Remove duplicates by (namespace, service_name), keeping highest confidence."""
        seen: dict[tuple[str, str], DiscoveredLLMService] = {}
        confidence_rank = {"high": 3, "medium": 2, "low": 1}

        for svc in discovered:
            key = (svc.namespace, svc.service_name)
            existing = seen.get(key)
            if existing is None or confidence_rank.get(svc.confidence, 0) > confidence_rank.get(existing.confidence, 0):
                seen[key] = svc

        return list(seen.values())

    # ------------------------------------------------------------------
    # Create BenchmarkTarget records
    # ------------------------------------------------------------------

    def _create_targets(
        self,
        cluster_id: int,
        cluster_name: str,
        discovered: list[DiscoveredLLMService],
    ) -> list[BenchmarkTarget]:
        """Create BenchmarkTarget records for discovered LLM services.

        Skips services that already have a matching target (same cluster + base_url).
        """
        from services.benchmark_target_service import BenchmarkTargetService
        target_svc = BenchmarkTargetService(self.db)

        # Get existing targets for this cluster to avoid duplicates
        existing_targets, _ = target_svc.list_targets(cluster_id=cluster_id)
        existing_urls = {t.llm_base_url for t in existing_targets}
        existing_names = {t.name for t in existing_targets}

        created: list[BenchmarkTarget] = []

        for svc in discovered:
            # Skip if a target already points to this URL
            if svc.base_url in existing_urls:
                logger.debug("Skipping %s — target already exists for %s", svc.service_name, svc.base_url)
                continue

            # Generate a unique name
            base_name = f"{svc.service_name}-{svc.namespace}"
            name = base_name
            counter = 1
            while name in existing_names:
                name = f"{base_name}-{counter}"
                counter += 1

            # Determine model name — use hint or default
            model = svc.model_hint or f"auto-discovered/{svc.service_name}"

            # Build description with discovery info
            desc_parts = ["Auto-discovered from cluster scan"]
            if svc.confidence:
                desc_parts.append(f"confidence={svc.confidence}")
            if svc.gpu_count > 0:
                desc_parts.append(f"GPUs={svc.gpu_count}")
            if svc.image:
                desc_parts.append(f"image={svc.image}")

            try:
                target = target_svc.create_target({
                    "name": name,
                    "description": "; ".join(desc_parts),
                    "cluster_id": cluster_id,
                    "llm_base_url": svc.base_url,
                    "llm_model": model,
                    "llm_namespace": svc.namespace,
                    "llm_endpoint": svc.endpoint or DEFAULT_LLM_ENDPOINT,
                    "proxy_namespace": "perf-proxies",
                    "tags": {
                        "auto_discovered": True,
                        "confidence": svc.confidence,
                        "reason": svc.reason,
                        **(svc.tags or {}),
                    },
                })
                created.append(target)
                existing_names.add(name)
                existing_urls.add(svc.base_url)
                logger.info(
                    "Auto-created target: name=%s url=%s confidence=%s",
                    name, svc.base_url, svc.confidence,
                )
            except Exception as exc:
                logger.warning("Failed to create target for %s: %s", svc.service_name, exc)

        return created

# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


_NON_HTTP_AUX_PORTS = frozenset({4222, 5557, 9002, 9003, 9090, 9100, 20080, 20081})
_NON_HTTP_PORT_NAME_TOKENS = ("metric", "prom", "zmq", "kv", "grpc", "admin", "nats", "health")
_PREFERRED_HTTP_PORT_NAMES = ("http", "https", "api", "openai", "vllm", "inference", "web")


def _pick_http_service_port(ports: list[Any]) -> Any:
    """Choose the HTTP/HTTPS inference port instead of blindly picking ports[0] (metrics/ZMQ)."""

    def _rank(p: Any) -> tuple[int, int, int]:
        pname = str(getattr(p, "name", "") or "").lower()
        pnum = int(getattr(p, "port", 0) or 0)
        is_aux = 1 if (pnum in _NON_HTTP_AUX_PORTS or any(tok in pname for tok in _NON_HTTP_PORT_NAME_TOKENS)) else 0
        named_http = 0 if any(pname == pref or pname.startswith(f"{pref}-") for pref in _PREFERRED_HTTP_PORT_NAMES) else 1
        known_llm = 0 if pnum in LLM_PORTS else (1 if pnum in (80, 443, 8443) else 2)
        return (is_aux, named_http, known_llm)

    return min(ports, key=_rank)


def _infer_service_scheme(port_obj: Any) -> str:
    """Use https:// when port is 443/8443 or named/annotated as HTTPS/TLS."""
    pnum = int(getattr(port_obj, "port", 0) or 0)
    pname = str(getattr(port_obj, "name", "") or "").lower()
    app_proto = str(getattr(port_obj, "app_protocol", "") or "").lower()
    if pnum in (443, 8443) or pname.startswith(("https", "tls")) or app_proto in ("https", "tls"):
        return "https"
    return "http"


def _pod_matches_service(pod, service_name: str, svc_labels: dict[str, str]) -> bool:
    """Check if a pod likely belongs to a service (by label overlap or name prefix)."""
    pod_labels = pod.metadata.labels or {}

    # Match by common label keys
    for key in ("app", "app.kubernetes.io/name", "app.kubernetes.io/instance"):
        svc_val = svc_labels.get(key, "").lower()
        pod_val = pod_labels.get(key, "").lower()
        if svc_val and pod_val and svc_val == pod_val:
            return True

    # Match by pod name containing service name
    pod_name = (pod.metadata.name or "").lower()
    if service_name.lower() in pod_name:
        return True

    return False
