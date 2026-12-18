"""
Pydantic schemas for the Benchmark domain (Phase 2: LLM Inference Load Testing).

⚠️  TERMINOLOGY: This is a load-testing dashboard, NOT an AI evaluation harness.
  - BenchmarkRun   = one load test execution through one proxy
  - BenchmarkConfig = a saved RunConfig (base_url, model, proxy, phases)
  - BenchmarkAgent  = a test client MACHINE (registered via curl)

Covers:
  - Result ingestion (POST /api/benchmarks/results — from aiperf CLI)
  - Config CRUD (RunConfig presets)
  - Run lifecycle
  - Agent registration
  - Comparison and summary
"""

import ipaddress
import os
import re
from datetime import datetime
from typing import ClassVar, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._:-]{0,253}[A-Za-z0-9])?$")
_DEPLOYABLE_PROXY_TYPES: frozenset[str] = frozenset(
    {"f5-bnk", "f5-bnk-epp", "f5-aigateway", "direct", "external"}
)
_BLOCKED_TARGET_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "host.docker.internal",
        "gateway.docker.internal",
        "metadata.google.internal",
        "metadata",
        "docker-socket-proxy",
        "bnk-forge",
        "bnk-forge-backend",
        "bnk-forge-frontend",
        "redis",
        "postgres",
        "celery-worker",
        "kubernetes.default",
        "kubernetes.default.svc",
        "kubernetes.default.svc.cluster.local",
    }
)
_DEFAULT_BLOCKED_CIDRS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.100.100.200/32"),
    ipaddress.ip_network("172.17.0.0/16"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)


def _validate_safe_host(value: str | None) -> str | None:
    if value is None:
        return None
    v = value.strip()
    if not v:
        raise ValueError("Host value must not be empty")
    if len(v) > 255 or any(ch.isspace() for ch in v):
        raise ValueError(f"Invalid host value: {value!r}")
    try:
        ipaddress.ip_address(v)
        return v
    except ValueError:
        pass
    if not _SAFE_HOST_RE.match(v) or ".." in v:
        raise ValueError(f"Invalid hostname or IP address: {value!r}")
    return v


def _validate_tool_aiperf(value: str | None) -> str | None:
    if value is None:
        return None
    if value != "aiperf":
        raise ValueError(f"Unsupported benchmark tool {value!r}; only 'aiperf' is supported.")
    return value


def validate_benchmark_target_url(url: str) -> str:
    """Validate benchmark/proxy/trace target URLs against SSRF to loopback, IMDS, and Forge internals."""
    if not url or not isinstance(url, str):
        raise ValueError("Target URL must be a non-empty string")
    raw = url.strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise ValueError("Target URL must not contain whitespace or control characters")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Target URL scheme must be http or https (got {parsed.scheme!r})")
    if parsed.username or parsed.password or "@" in (parsed.netloc or ""):
        raise ValueError("Target URL must not contain userinfo credentials")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("Target URL must include a valid hostname or IP")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Target URL has an invalid port: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"Target URL port must be between 1 and 65535 (got {port})")

    if (
        host in _BLOCKED_TARGET_HOSTNAMES
        or host.endswith(".localhost")
        or host.endswith(".docker.internal")
        or host.startswith("bnk-forge-")
        or host.startswith("bnk-forge.")
    ):
        raise ValueError(f"Target URL host {host!r} is forbidden (loopback/internal service)")

    ext_url = os.environ.get("FORGE_EXTERNAL_URL", "").strip()
    if ext_url:
        ext_parsed = urlparse(ext_url)
        ext_host = (ext_parsed.hostname or "").strip().lower()
        ext_port = ext_parsed.port or (443 if ext_parsed.scheme == "https" else 80)
        eff_port = port or (443 if parsed.scheme == "https" else 80)
        if ext_host and host == ext_host and eff_port == ext_port:
            raise ValueError("Target URL must not point to Forge's own external endpoint")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return raw

    if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        raise ValueError(f"Target URL IP {host!r} is forbidden (loopback/link-local/metadata)")

    extra_cidrs: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = list(_DEFAULT_BLOCKED_CIDRS)
    for env_name in ("ARTIFACT_NETWORK_SUBNET", "SOCKET_PROXY_NETWORK_SUBNET", "FORGE_SSRF_BLOCKED_CIDRS"):
        raw_cidrs = os.environ.get(env_name, "")
        for item in raw_cidrs.split(","):
            cidr = item.strip()
            if not cidr:
                continue
            try:
                extra_cidrs.append(ipaddress.ip_network(cidr, strict=False))
            except ValueError:
                continue

    for net in extra_cidrs:
        if ip.version == net.version and ip in net:
            raise ValueError(f"Target URL IP {host!r} falls within forbidden network {net}")

    return raw


def _validate_config_json_urls(v: dict | None) -> dict | None:
    if v is None:
        return None
    for key in ("url", "base_url", "trace_url"):
        val = v.get(key)
        if isinstance(val, str) and val.strip():
            validate_benchmark_target_url(val)
    return v

# =============================================================================
# Result Ingestion — what aiperf CLI pushes via ForgeCollector.push_result()
# =============================================================================


class BenchmarkResultPush(BaseModel):
    """Schema for POST /api/benchmarks/results.

    This is the full BenchmarkResult JSON from the aiperf CLI.
    We accept any valid JSON and extract key fields for denormalization.
    The full result is stored as-is in result_json.
    """

    # Identity
    result_id: str
    result_version: str = "1.0"

    # Labels — we extract proxy, model, base_url from here
    labels: dict  # {"proxy": "envoy", "run_label": "...", "base_url": "...", "model": "...", "endpoint": "..."}
    tags: dict = Field(default_factory=dict)

    # Timing
    run_start: str
    run_end: str
    duration_seconds: float
    duration_minutes: float

    # Config used
    config: dict  # Full RunConfig as dict

    # Proxy detection
    proxy_detection: dict | None = None

    # Summary
    total_requests: int
    successful: int
    failed: int
    success_rate_pct: float
    total_input_tokens: int
    total_output_tokens: int
    avg_input_tokens: float
    avg_output_tokens: float

    # Aggregates
    latency: dict  # LatencyStats as dict
    throughput: dict  # ThroughputStats as dict

    # Per-phase breakdown
    phases: dict  # {phase_name: PhaseResult}

    # Raw timeline (optional — can be very large)
    timeline: list | None = None

    # Agent metadata
    agent_name: str | None = None
    agent_hostname: str | None = None

    # Linkage (optional) — associate this run with a registered target/config/proxy.
    # The benchmark_runs table already has these FK columns; backward compatible.
    target_id: int | None = None
    config_id: int | None = None
    proxy_deployment_id: int | None = None


class BenchmarkResultPushResponse(BaseModel):
    """Response from POST /api/benchmarks/results."""

    id: int
    run_id: int  # alias for id — what ForgeCollector expects
    proxy: str
    model: str
    status: str
    target_id: int | None = None
    config_id: int | None = None
    proxy_deployment_id: int | None = None


# =============================================================================
# Config Schemas — saved RunConfig presets
# =============================================================================


class BenchmarkConfigCreate(BaseModel):
    """Create a saved RunConfig preset."""

    name: str = Field(..., min_length=1, max_length=255)
    description: str | None = None
    tool: str = Field(default="aiperf", description="Benchmark tool: aiperf")
    project_id: int | None = None
    cluster_id: int | None = None
    tags: dict | None = None
    config_json: dict = Field(..., description="Full RunConfig as JSON")

    @field_validator("tool")
    @classmethod
    def check_tool(cls, v: str) -> str:
        return _validate_tool_aiperf(v) or "aiperf"

    @field_validator("config_json")
    @classmethod
    def check_config_urls(cls, v: dict) -> dict:
        return _validate_config_json_urls(v) or {}


class BenchmarkConfigUpdate(BaseModel):
    """Update a saved RunConfig preset."""

    name: str | None = None
    description: str | None = None
    tool: str | None = None
    project_id: int | None = None
    cluster_id: int | None = None
    tags: dict | None = None
    config_json: dict | None = None

    @field_validator("tool")
    @classmethod
    def check_tool(cls, v: str | None) -> str | None:
        return _validate_tool_aiperf(v)

    @field_validator("config_json")
    @classmethod
    def check_config_urls(cls, v: dict | None) -> dict | None:
        return _validate_config_json_urls(v)


class BenchmarkConfigResponse(BaseModel):
    """Response for a saved RunConfig preset."""

    id: int
    name: str
    description: str | None
    tool: str
    project_id: int | None = None
    project_name: str | None = None
    cluster_id: int | None = None
    cluster_name: str | None = None
    tags: dict | None = None
    config_json: dict
    created_by: str | None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


# =============================================================================
# Run Schemas
# =============================================================================


class BenchmarkRunCreate(BaseModel):
    """Create a benchmark run (typically triggered from UI to send to an agent)."""

    config_id: int | None = None  # FK to saved config
    agent_id: int | None = None  # FK to agent to run on
    tool: str = Field(default="aiperf")
    proxy: str = Field(default="nodeport")
    model: str = Field(...)
    base_url: str = Field(...)
    run_label: str | None = None
    tags: dict | None = None
    config_snapshot: dict | None = None  # RunConfig JSON if not using saved config

    @field_validator("tool")
    @classmethod
    def check_tool(cls, v: str) -> str:
        return _validate_tool_aiperf(v) or "aiperf"

    @field_validator("base_url")
    @classmethod
    def check_base_url(cls, v: str) -> str:
        return validate_benchmark_target_url(v)


class BenchmarkRunResponse(BaseModel):
    """Response for a benchmark run (list view)."""

    id: int
    tool: str
    proxy: str
    model: str
    base_url: str
    run_label: str | None
    tags: dict | None
    config_id: int | None
    agent_id: int | None
    target_id: int | None
    cluster_id: int | None = None
    cluster_name: str | None = None
    project_id: int | None = None
    project_name: str | None = None
    proxy_deployment_id: int | None
    scenario_key: str | None = None
    variant_label: str | None = None
    status: str
    error_message: str | None
    is_baseline: bool = False
    is_simulated_gpu: bool = False
    kv_cache_hit_rate_delta: float | None = None
    epp_picker_verification: dict | None = None
    # Baseline reference for this run's (target_id, scenario_key, config_id, proxy, variant_label) context —
    # populated only when a different run holds the baseline. Frontend badge logic
    # (isRegression in benchmark-utils.tsx) diffs against these.
    baseline_latency_p99: float | None = None
    baseline_overall_rps: float | None = None

    # Denormalized metrics
    duration_seconds: float | None
    total_requests: int | None
    successful_requests: int | None
    failed_requests: int | None
    success_rate_pct: float | None
    latency_p50: float | None
    latency_p99: float | None
    overall_rps: float | None
    peak_rps: float | None
    tokens_per_sec: float | None
    total_output_tokens: int | None

    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BenchmarkRunDetailResponse(BenchmarkRunResponse):
    """Detailed run response including full result JSON and config."""

    result_json: dict | None = None
    config_snapshot: dict | None = None
    config: BenchmarkConfigResponse | None = None
    agent: "BenchmarkAgentResponse | None" = None


class BenchmarkRunListResponse(BaseModel):
    """Paginated list of benchmark runs."""

    runs: list[BenchmarkRunResponse]
    total: int
    limit: int
    offset: int


# =============================================================================
# Agent Schemas — test client machines
# =============================================================================


class BenchmarkAgentRegister(BaseModel):
    """Schema for POST /api/benchmarks/agents — agent self-registration."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(..., min_length=1, max_length=255)
    hostname: str | None = None
    ip_address: str | None = None
    host_ip: str | None = None
    project_id: int | None = None
    infra: str | None = None
    tags: dict | None = None
    capabilities: dict | None = None  # {"engines": ["burst"], "platform": "Linux", "python": "3.11"}


class BenchmarkAgentUpdate(BaseModel):
    """Schema for PATCH /api/benchmarks/agents/{agent_id} — agent update."""

    model_config = ConfigDict(extra="ignore")

    name: str | None = Field(None, min_length=1, max_length=255, pattern=r"^[A-Za-z0-9._-]+$")
    hostname: str | None = None
    ip_address: str | None = None
    host_ip: str | None = None
    project_id: int | None = None
    connected_projects: list[str] | None = None
    infra: str | None = None
    tags: dict | None = None
    capabilities: dict | None = None

    @field_validator("host_ip", "ip_address", "hostname")
    @classmethod
    def check_host_fields(cls, v: str | None) -> str | None:
        return _validate_safe_host(v)


class BenchmarkAgentResponse(BaseModel):
    """Response for a registered test client agent."""

    id: int
    name: str
    hostname: str | None
    ip_address: str | None
    host_ip: str | None = None
    project_id: int | None = None
    project_name: str | None = None
    cluster_id: int | None = None
    cluster_name: str | None = None
    connected_projects: list[str] | None = None
    infra: str | None = None
    managed: bool | None = False
    ssh_credential_id: int | None = None
    provision_status: str | None = None
    provision_message: str | None = None
    readiness: dict | None = None
    tags: dict | None
    capabilities: dict | None
    status: str
    last_heartbeat: datetime | None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BenchmarkAgentTokenResponse(BaseModel):
    """Response for POST /api/benchmarks/agents/{agent_id}/token."""

    agent_id: int
    agent_name: str
    token: str
    expires_at: datetime
    cloud_credentials: dict[str, str] | None = None


class BenchmarkAgentCheckResponse(BaseModel):
    """Response for POST /api/benchmarks/agents/{agent_id}/check."""

    agent_id: int
    name: str
    status: str
    ws_connected: bool
    ip_address: str | None = None
    host_reachable: bool | None = None
    last_heartbeat: datetime | None = None
    message: str


class BenchmarkAgentConnectResponse(BaseModel):
    """Response for POST /api/benchmarks/agents/{agent_id}/connect."""

    agent_id: int
    name: str
    status: str
    success: bool
    method: str  # "websocket" | "ssh" | "builtin" | "none"
    message: str
    error: str | None = None


# =============================================================================
# Comparison Schemas — proxy-vs-proxy side-by-side
# =============================================================================


class BenchmarkCompareRequest(BaseModel):
    """Request to compare multiple runs side-by-side."""

    run_ids: list[int] = Field(..., min_length=2, max_length=10)


class BenchmarkCompareRunMetrics(BaseModel):
    """Per-run metrics in a comparison."""

    run_id: int
    proxy: str
    model: str
    tool: str
    run_label: str | None
    config_id: int | None = None
    scenario_key: str | None = None
    variant_label: str | None = None
    status: str
    total_requests: int | None
    success_rate_pct: float | None
    latency_p50: float | None
    latency_p99: float | None
    overall_rps: float | None
    peak_rps: float | None
    tokens_per_sec: float | None
    duration_seconds: float | None
    total_output_tokens: int | None = None
    total_input_tokens: int | None = None
    # aiperf tail-latency + service-level metrics (latencies in ms) — run_point_metrics()
    ttft_avg: float | None = None
    ttft_p50: float | None = None
    ttft_p90: float | None = None
    ttft_p99: float | None = None
    itl_avg: float | None = None
    itl_p50: float | None = None
    itl_p99: float | None = None
    tst_avg: float | None = None
    osl_avg: float | None = None
    isl_avg: float | None = None
    per_user_throughput_avg: float | None = None
    per_user_throughput_p50: float | None = None
    goodput: float | None = None
    good_request_pct: float | None = None
    error_rate_pct: float | None = None
    requested_osl: float | None = None
    effective_concurrency: float | None = None
    # What the router did, from the model-server pods (result_json.model_server).
    cache_hit_pct: float | None = None
    kv_cache_hit_rate_delta: float | None = None
    is_simulated_gpu: bool = False
    load_spread: float | None = None
    max_share_pct: float | None = None
    preemptions: float | None = None
    ttft_p10: float | None = None
    ttft_p25: float | None = None
    pods: list[dict] | None = None
    # Model server, router and workload, for the comparison header.
    tags: dict | None = None
    config_snapshot: dict | None = None


class BenchmarkCompareResponse(BaseModel):
    """Response for proxy-vs-proxy comparison."""

    runs: list[BenchmarkCompareRunMetrics]
    winners: dict  # {"latency_p50": run_id, "overall_rps": run_id, ...}
    # True when the compared runs don't share the same config_id/scenario_key —
    # frontend shows a "comparing mismatched configs" warning instead of silently
    # implying an apples-to-apples comparison.
    context_mismatch: bool = False
    # True when the runs were served differently (simulator vs real model, replica count).
    server_mismatch: bool = False


# =============================================================================
# Trends Schemas — time-series + baseline for a (target, proxy, scenario/config)
# =============================================================================


class BenchmarkTrendPoint(BaseModel):
    """One time-series point for the Trends view."""

    id: int
    run_label: str | None
    created_at: datetime
    is_baseline: bool
    latency_p50: float | None
    latency_p99: float | None
    overall_rps: float | None
    peak_rps: float | None
    success_rate_pct: float | None
    tokens_per_sec: float | None
    total_output_tokens: int | None

    model_config = ConfigDict(from_attributes=True)


class BenchmarkTrendsResponse(BaseModel):
    """Time-ordered (oldest-first) completed-run metrics for a target/proxy/scenario/config
    context, plus the current baseline run id (included in points even if outside limit)."""

    points: list[BenchmarkTrendPoint]
    baseline_run_id: int | None


# =============================================================================
# Summary Schema — dashboard overview
# =============================================================================


class BenchmarkSummaryResponse(BaseModel):
    """Dashboard summary of benchmark activity."""

    total_runs: int
    completed_runs: int
    failed_runs: int
    running_count: int
    avg_latency_p50: float | None  # seconds, across completed runs
    avg_rps: float | None
    avg_success_rate: float | None
    last_run_at: datetime | None
    runs_last_7d: int
    runs_by_proxy: list[dict]  # [{"proxy": "envoy", "count": 5, "avg_p50": 0.12}]
    runs_by_tool: list[dict]  # [{"tool": "aiperf", "count": 10}]


# =============================================================================
# Benchmark Target Schemas (Phase 4b) — K8s cluster + LLM endpoint
# =============================================================================


class BenchmarkTargetCreate(BaseModel):
    """Create a benchmark target."""

    name: str = Field(..., min_length=1, max_length=255)
    description: str | None = None
    cluster_id: int = Field(..., description="FK to kubernetes_clusters.id")
    llm_base_url: str = Field(..., min_length=1, max_length=500)
    llm_model: str = Field(..., min_length=1, max_length=255)
    llm_namespace: str = Field(default="default", max_length=255)
    llm_endpoint: str = Field(default="/v1/chat/completions", max_length=255)
    proxy_namespace: str = Field(default="perf-proxies", max_length=255)
    tags: dict | None = None

    @field_validator("llm_base_url")
    @classmethod
    def check_llm_base_url(cls, v: str) -> str:
        return validate_benchmark_target_url(v)


class BenchmarkTargetUpdate(BaseModel):
    """Update a benchmark target."""

    name: str | None = None
    description: str | None = None
    cluster_id: int | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_namespace: str | None = None
    llm_endpoint: str | None = None
    proxy_namespace: str | None = None
    tags: dict | None = None

    @field_validator("llm_base_url")
    @classmethod
    def check_llm_base_url(cls, v: str | None) -> str | None:
        return validate_benchmark_target_url(v) if v is not None else None


class ProxyDeploymentResponse(BaseModel):
    """Response for a proxy deployment."""

    id: int
    target_id: int
    proxy_type: str
    helm_release: str | None
    helm_chart: str | None
    helm_version: str | None
    helm_values: dict | None
    proxy_url: str | None
    external_url: str | None
    routing_info: dict | None = None
    status: str
    status_message: str | None
    celery_task_id: str | None = None
    deployed_at: datetime | None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)

    @field_validator("routing_info", "helm_values", mode="before")
    @classmethod
    def sanitize_routing_info(cls, v: object) -> dict | None:
        if not isinstance(v, dict):
            return None
        return {
            k: val
            for k, val in v.items()
            if not str(k).endswith("_encrypted") and k not in ("auth_header", "virtual_key")
        }


class ValidationStep(BaseModel):
    """Structured step in the 3-step target/proxy validation preflight."""

    step: int
    title: str
    status: Literal["ok", "warn", "error", "skipped"]
    latency_ms: float | None = None
    detail: str
    remediation: str | None = None


class BenchmarkTargetResponse(BaseModel):
    """Response for a benchmark target."""

    id: int
    name: str
    description: str | None
    cluster_id: int
    cluster_name: str | None = None
    project_id: int | None = None
    project_name: str | None = None
    llm_base_url: str
    llm_model: str
    llm_namespace: str
    llm_endpoint: str
    proxy_namespace: str
    status: str
    last_validated: datetime | None
    validation_msg: str | None
    steps: list[ValidationStep] = Field(default_factory=list)
    detected_models: list[str] = Field(default_factory=list)
    tags: dict | None
    proxy_count: int = 0
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)

    @field_validator("tags", mode="before")
    @classmethod
    def sanitize_target_tags(cls, v: object) -> dict | None:
        if not isinstance(v, dict):
            return None
        return {
            k: val
            for k, val in v.items()
            if not str(k).endswith("_encrypted") and k not in ("auth_header", "virtual_key")
        }


class TargetModelsResponse(BaseModel):
    """Discovered model identifiers for a benchmark target (pod args + /v1/models)."""

    target_id: int
    configured_model: str
    detected_models: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)


class ProxyValidateResponse(BaseModel):
    """Structured 3-step validation preflight response for a proxy route."""

    proxy_id: int
    target_id: int
    proxy_type: str
    status: str
    message: str
    steps: list[ValidationStep] = Field(default_factory=list)
    detected_models: list[str] = Field(default_factory=list)


class BenchmarkTargetDetailResponse(BenchmarkTargetResponse):
    """Detailed target response including proxy deployments."""

    proxy_deployments: list[ProxyDeploymentResponse] = []


class BenchmarkTargetListResponse(BaseModel):
    """List of benchmark targets."""

    targets: list[BenchmarkTargetResponse]
    total: int


# =============================================================================
# Proxy Deployment Schemas (Phase 4b)
# =============================================================================


class F5EppPickerWeights(BaseModel):
    """Valid linear-weighted-picker weights for F5 EPP (prefill_weight is explicitly forbidden)."""

    model_config = ConfigDict(extra="forbid")

    prefix_weight: float | None = Field(default=None, ge=0.0, le=100.0, description="Defaults to 4.0")
    queue_weight: float | None = Field(default=None, ge=0.0, le=100.0, description="Defaults to 2.0")
    kv_weight: float | None = Field(default=None, ge=0.0, le=100.0, description="Defaults to 2.0")

    @model_validator(mode="before")
    @classmethod
    def reject_prefill_weight(cls, data: object) -> object:
        if isinstance(data, dict) and "prefill_weight" in data:
            raise ValueError(
                "prefill_weight is not supported by F5 EPP v0.12.x linear-weighted-picker; "
                "use prefix_weight, queue_weight, and kv_weight"
            )
        return data

    @model_validator(mode="after")
    def apply_weight_defaults(self) -> "F5EppPickerWeights":
        if self.prefix_weight is None:
            self.prefix_weight = 4.0
        if self.queue_weight is None:
            self.queue_weight = 2.0
        if self.kv_weight is None:
            self.kv_weight = 2.0
        return self


class F5EppConfigUpdateRequest(BaseModel):
    """Switch F5EPP picker (hcl-picker vs linear-weighted-picker) and optional weights."""

    model_config = ConfigDict(extra="forbid")

    picker_type: Literal["hcl-picker", "linear-weighted-picker"] | None = Field(
        default=None,
        description="Endpoint picker plugin: 'hcl-picker' or 'linear-weighted-picker' (defaults to 'linear-weighted-picker')",
    )
    weights: F5EppPickerWeights | None = Field(
        default=None,
        description="Optional weights for linear-weighted-picker (prefix_weight, queue_weight, kv_weight)",
    )
    preserve_plugins: bool | None = Field(
        default=None,
        description="Preserve non-picker plugins in spec.eppConfig.config.plugins (defaults to True)",
    )

    @model_validator(mode="after")
    def apply_defaults(self) -> "F5EppConfigUpdateRequest":
        if self.picker_type is None:
            self.picker_type = "linear-weighted-picker"
        if self.preserve_plugins is None:
            self.preserve_plugins = True
        return self


class F5EppConfigResponse(BaseModel):
    """Current F5EPP configuration, rollout conditions, and active picker state."""

    proxy_id: int
    target_id: int
    epp_name: str
    namespace: str
    engine: str
    nats_url: str | None = None
    config_source: str = "Generated"
    picker_type: str = "hcl-picker"
    picker_weights: dict[str, float] | None = None
    conditions: dict[str, str] = Field(default_factory=dict)
    pool_name: str | None = None
    pool_selector_role: str | None = None
    rolled_back: bool = False
    message: str


class F5EppMetricsResponse(BaseModel):
    """Live F5EPP :9090/metrics picker execution counters."""

    proxy_id: int
    target_id: int
    epp_name: str
    namespace: str
    reachable: bool
    linear_weighted_picks: float = 0.0
    hcl_picks: float = 0.0
    hcl_pick_paths: dict[str, float] = Field(default_factory=dict)
    verified_active_picker: str | None = None
    detail: str


class ProxyDeployRequest(BaseModel):
    """Request to wire a Native F5 route, Direct K8s Service baseline, or External Proxy."""

    proxy_type: str = Field(
        ...,
        description="Deployable/wireable proxy type: f5-bnk|f5-bnk-epp|f5-aigateway|direct|external",
    )
    helm_values: dict | None = None
    helm_chart: str | None = None
    helm_version: str | None = None
    gateway_name: str | None = None
    gateway_namespace: str | None = None
    hostname: str | None = None
    auto_patch_epp_namespaces: bool | None = Field(default=None, description="Defaults to True")
    engine: Literal["vllm", "dynamo"] | None = None
    nats_url: str | None = None
    picker_type: Literal["hcl-picker", "linear-weighted-picker"] | None = None
    picker_weights: F5EppPickerWeights | None = None
    aigateway_name: str | None = None
    virtual_key: str | None = None
    virtual_key_secret: dict | None = None
    proxy_url: str | None = None
    external_url: str | None = None
    service_name: str | None = None
    service_namespace: str | None = None
    service_port: int | None = Field(default=None, ge=1, le=65535)
    external_type: str | None = None
    custom_label: str | None = None
    host_header: str | None = None
    auth_header: str | None = None
    bnk_version_target: str | None = Field(default=None, max_length=64, description="Defaults to 'auto'")

    @model_validator(mode="after")
    def apply_proxy_defaults(self) -> "ProxyDeployRequest":
        if self.auto_patch_epp_namespaces is None:
            self.auto_patch_epp_namespaces = True
        if not self.bnk_version_target:
            self.bnk_version_target = "auto"
        return self

    @field_validator("proxy_type")
    @classmethod
    def check_deployable_proxy_type(cls, v: str) -> str:
        if v not in _DEPLOYABLE_PROXY_TYPES:
            raise ValueError(
                f"Proxy type {v!r} is not deployable via Forge; attach existing 3rd-party proxies with "
                f"proxy_type='external' (or auto-discover them). Allowed: {sorted(_DEPLOYABLE_PROXY_TYPES)}"
            )
        return v

    @field_validator("proxy_url", "external_url")
    @classmethod
    def check_optional_urls(cls, v: str | None) -> str | None:
        return validate_benchmark_target_url(v) if v is not None else None

    @field_validator("hostname", "host_header")
    @classmethod
    def check_optional_hosts(cls, v: str | None) -> str | None:
        return _validate_safe_host(v) if v is not None else None


class ProxyDeploymentUpdate(BaseModel):
    """Update a proxy deployment (e.g. change Helm values, URLs)."""

    helm_values: dict | None = None
    proxy_url: str | None = None
    external_url: str | None = None
    routing_info: dict | None = None
    status: str | None = None
    status_message: str | None = None

    @field_validator("proxy_url", "external_url")
    @classmethod
    def check_urls(cls, v: str | None) -> str | None:
        return validate_benchmark_target_url(v) if v is not None else None


# =============================================================================
# Run Orchestration (Phase 4d)
# =============================================================================

_FORBIDDEN_OVERRIDE_KEYS_DEFAULT: frozenset[str] = frozenset(
    {"trace_url", "input_file", "artifact_dir", "output_artifact_dir", "public_dataset", "scenario"}
)
_OVERRIDE_CAPS: dict[str, tuple[float, float]] = {
    "concurrency": (1, 500),
    "request_rate": (0.01, 500),
    "benchmark_duration": (1, 1800),
    "workers_max": (1, 32),
    "request_count": (1, 50000),
}


def reject_internal_override_keys(
    v: dict | None,
    forbidden: frozenset[str] = _FORBIDDEN_OVERRIDE_KEYS_DEFAULT,
) -> dict | None:
    """Overrides may tune aiperf, not pick what the agent fetches or exhaust agent resources."""
    if v is None:
        return v
    bad = (forbidden & v.keys()) | {k for k in v if k.startswith("_")}
    if bad:
        raise ValueError(
            f"Override key(s) not permitted: {sorted(bad)}. "
            "Dataset/filesystem/internal keys and any key starting with '_' are reserved for "
            "server-side use and cannot be supplied by callers."
        )
    for key, (low, high) in _OVERRIDE_CAPS.items():
        if key in v and v[key] is not None:
            val = v[key]
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not (low <= float(val) <= high):
                raise ValueError(f"Override {key!r}={val!r} out of bounds ({low}..{high})")
    return v


class TriggerRunRequest(BaseModel):
    """Request to trigger a benchmark run against a deployed proxy.

    The backend builds the full RunConfig from the proxy's target info
    (base_url, model, endpoint) combined with the config preset.
    """

    config_id: int | None = Field(default=None, description="Saved BenchmarkConfig ID to use as base")
    agent_id: int | None = Field(default=None, description="Agent to run on. None = first connected agent.")
    run_label: str | None = None
    tags: dict | None = None
    bnk_version_target: str | None = Field(default=None, max_length=64, description="Defaults to 'auto'")
    # Inline overrides (used when no config_id)
    total_requests: int | None = Field(default=None, description="Override total requests count")
    max_tokens: int | None = Field(default=None, description="Override max output tokens per request")
    timeout: int | None = Field(default=None, description="Override HTTP request timeout (seconds)")
    overrides: dict | None = Field(
        default=None,
        description="aiperf settings applied over the saved config (e.g. {'concurrency': 64}). "
        "url/model/endpoint always come from the target/proxy.",
    )

    @field_validator("overrides")
    @classmethod
    def no_internal_keys(cls, v: dict | None) -> dict | None:
        return reject_internal_override_keys(v)


class TriggerRunResponse(BaseModel):
    """Response from triggering a benchmark run."""

    run_id: int
    agent_id: int
    proxy_id: int
    target_id: int
    status: str
    message: str


# =============================================================================
# Scenario Run Orchestration (Phase 6) — scenario → run-group + child runs
# =============================================================================


class ScenarioCatalogItem(BaseModel):
    """Catalog metadata for one benchmark scenario preset."""

    key: str
    name: str
    description: str
    trace_driven: bool
    child_run_count: int = Field(description="Number of child runs this scenario expands into")
    tags: list[str] = Field(default_factory=list)
    # Sweep presets: which aiperf setting the steps set, and the default steps.
    sweep_param: str | None = None
    default_steps: list[float] = Field(default_factory=list)
    step_warmup_s: int | None = None
    step_duration_floor_s: int | None = None
    step_min_requests: int | None = None


class ScenarioCatalogResponse(BaseModel):
    """Response from GET /api/benchmarks/scenarios."""

    scenarios: list[ScenarioCatalogItem]
    total: int


class ScenarioRunRequest(BaseModel):
    """Request to run a SCENARIO against a deployed proxy.

    The backend expands ``scenario_key`` into a parent run-group plus N child runs
    (one per concurrency point and/or phase) and dispatches each child to a connected
    agent over the existing WebSocket protocol.
    """

    scenario_key: str = Field(..., description="Scenario preset key, e.g. 'prefix-cache'")
    agent_id: int | None = Field(default=None, description="Agent to run on. None = first connected agent.")
    run_label: str | None = None
    tags: dict | None = None
    bnk_version_target: str | None = Field(default=None, max_length=64, description="Defaults to 'auto'")
    overrides: dict | None = Field(
        default=None,
        description="Per-child aiperf flag overrides applied to every child config (e.g. {'model': '...'}).",
    )
    steps: list[float] | None = Field(
        default=None,
        min_length=1,
        max_length=12,
        description="Load steps for a sweep preset (e.g. request rates in req/s); replaces its default steps.",
    )

    # Keys that callers must never be allowed to override — they control which
    # dataset/endpoint the agent fetches and must be set exclusively by the
    # server-side preset, not user-supplied input (SSRF defence).
    _FORBIDDEN_OVERRIDE_KEYS: ClassVar[frozenset[str]] = _FORBIDDEN_OVERRIDE_KEYS_DEFAULT

    @field_validator("overrides")
    @classmethod
    def no_internal_keys(cls, v: dict | None) -> dict | None:
        return reject_internal_override_keys(v, cls._FORBIDDEN_OVERRIDE_KEYS)


class RunGroupChildSummary(BaseModel):
    """Compact child-run summary within a run-group response."""

    id: int
    variant_label: str | None
    status: str
    concurrency: int | None = None
    request_rate: float | None = None
    latency_p50: float | None = None
    latency_p99: float | None = None
    overall_rps: float | None = None
    tokens_per_sec: float | None = None
    # What the router did and what it bought (ms; see run_point_metrics).
    cache_hit_pct: float | None = None
    kv_cache_hit_rate_delta: float | None = None
    is_simulated_gpu: bool = False
    ttft_avg: float | None = None
    ttft_p50: float | None = None
    ttft_p99: float | None = None
    error_rate_pct: float | None = None


class RunGroupSummary(BaseModel):
    """Compact run-group summary (list view)."""

    id: int
    scenario_key: str
    scenario_name: str | None
    run_label: str | None
    status: str
    target_id: int | None
    cluster_id: int | None = None
    cluster_name: str | None = None
    project_id: int | None = None
    project_name: str | None = None
    kv_cache_hit_rate_delta: float | None = None
    proxy: str | None
    model: str | None
    total_runs: int
    completed_runs: int
    failed_runs: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class RunGroupResponse(RunGroupSummary):
    """Full run-group response: group + child runs + aggregate metrics."""

    agent_id: int | None
    base_url: str | None
    tags: dict | None
    error_message: str | None
    aggregate_json: dict | None
    avg_latency_p50: float | None
    avg_latency_p99: float | None
    peak_rps: float | None
    total_output_tokens: int | None
    started_at: datetime | None
    completed_at: datetime | None
    updated_at: datetime
    runs: list[RunGroupChildSummary] = Field(default_factory=list)


class RunGroupListResponse(BaseModel):
    """Response from GET /api/benchmarks/run-groups."""

    groups: list[RunGroupSummary]
    total: int


class RunGroupCurvesRequest(BaseModel):
    """Sweeps to plot against each other (one line per group)."""

    group_ids: list[int] = Field(..., min_length=1, max_length=8)


class CurvePoint(BaseModel):
    """One load point of a sweep (a completed child run); latencies in ms except latency_p50/p99 (s)."""

    run_id: int
    variant_label: str | None
    concurrency: float | None = None
    request_rate: float | None = None
    benchmark_duration: float | None = None
    total_requests: int | None = None
    latency_p50: float | None = None
    latency_p99: float | None = None
    overall_rps: float | None = None
    tokens_per_sec: float | None = None
    success_rate_pct: float | None = None
    ttft_p50: float | None = None
    ttft_p99: float | None = None
    itl_p50: float | None = None
    itl_p99: float | None = None
    per_user_throughput_p50: float | None = None
    goodput: float | None = None
    good_request_pct: float | None = None
    error_rate_pct: float | None = None
    osl_avg: float | None = None
    requested_osl: float | None = None
    effective_concurrency: float | None = None


class CurveGroup(RunGroupSummary):
    points: list[CurvePoint]
    load_axis: str = "concurrency"
    # Goodput targets the sweep ran with, e.g. {"time_to_first_token": 2000} (ms).
    goodput_targets: dict[str, float] = Field(default_factory=dict)


class RunGroupCurvesResponse(BaseModel):
    """Load curves for several sweeps, aligned by variant label."""

    groups: list[CurveGroup]
    # Why the curves may not be comparable (different scenario, model or target).
    mismatch_reasons: list[str] = Field(default_factory=list)


class ScenarioRunResponse(BaseModel):
    """Response from triggering a scenario run."""

    run_group_id: int
    scenario_key: str
    agent_id: int
    proxy_id: int
    target_id: int
    status: str
    total_runs: int
    dispatched_runs: int
    message: str


# =============================================================================
# Proxy Discovery Schemas (Phase 5)
# =============================================================================


class ProxyDiscoveryResultItem(BaseModel):
    """Discovery result for a single proxy type."""

    proxy_type: str
    found: bool
    proxy_url: str | None = None
    external_url: str | None = None
    namespace: str | None = None
    details: dict = Field(default_factory=dict)
    error: str | None = None


class ProxyDiscoveryResponse(BaseModel):
    """Response from POST /api/benchmarks/targets/{id}/discover-proxies."""

    target_id: int
    target_name: str
    cluster_id: int
    results: list[ProxyDiscoveryResultItem]
    discovered_count: int = Field(description="Number of proxy types found on cluster")
    total_scanned: int = Field(description="Total proxy types scanned")


class ProxyTaskStatusResponse(BaseModel):
    """Response from GET /api/benchmarks/targets/{target_id}/proxies/{proxy_id}/task-status."""

    proxy_id: int
    status: str
    status_message: str | None = None
    proxy_url: str | None = None
    celery_task_id: str | None = None
    celery_state: str | None = None


# =============================================================================
# Target Discovery Schemas (Phase 5b) — auto-discover LLM services on cluster
# =============================================================================


class DiscoverTargetsRequest(BaseModel):
    """Request to scan a cluster for LLM services."""

    cluster_id: int = Field(..., description="K8s cluster to scan")
    auto_create: bool = Field(default=False, description="If True, auto-create targets for all discovered services")
    selected_services: list[str] | None = Field(
        default=None,
        description="List of service base_urls to create targets for. If None and auto_create=True, creates all.",
    )


class DiscoveredLLMServiceItem(BaseModel):
    """An LLM service found during cluster scan."""

    service_name: str
    namespace: str
    base_url: str
    port: int
    confidence: str = Field(description="Detection confidence: high | medium | low")
    reason: str = Field(description="Why we think this is an LLM service")
    model_hint: str | None = None
    gpu_count: int = 0
    image: str | None = None
    endpoint: str = "/v1/chat/completions"
    tags: dict = Field(default_factory=dict)


class CreatedTargetItem(BaseModel):
    """A BenchmarkTarget auto-created from discovery."""

    id: int
    name: str
    llm_base_url: str
    status: str


class TargetProxyDiscoveryResult(BaseModel):
    """Proxy discovery result for a single auto-created target."""

    target_id: int
    target_name: str
    discovered_proxies: int = 0
    total_scanned: int = 0
    error: str | None = None


class CreatedConfigItem(BaseModel):
    """A BenchmarkConfig auto-created from discovery."""

    name: str
    target_name: str
    proxy_type: str


class DiscoverTargetsResponse(BaseModel):
    """Response from POST /api/benchmarks/discover-targets."""

    cluster_id: int
    cluster_name: str
    discovered_services: list[DiscoveredLLMServiceItem]
    discovered_count: int = Field(description="Number of LLM services found")
    created_targets: list[CreatedTargetItem] = Field(default_factory=list)
    proxy_results: list[TargetProxyDiscoveryResult] = Field(default_factory=list)
    created_configs: list[CreatedConfigItem] = Field(default_factory=list)


# =============================================================================
# Forge-managed remote benchmark agent hosts (Slice 1) — SSH-host registration
# =============================================================================


class BenchmarkAgentHostCreate(BaseModel):
    """Create a Forge-managed remote benchmark agent host.

    The host will be registered with provision_status='unprovisioned'.
    SSH provisioning happens in a later slice.
    """

    # Charset is restricted to safe identifier chars: the name is interpolated
    # into a shell command (nohup fallback re-parses /etc/forge/agent.env via
    # `$(cat ... | xargs)`), so spaces / shell metacharacters must never reach it.
    name: str = Field(..., min_length=1, max_length=255, pattern=r"^[A-Za-z0-9._-]+$")
    project_id: int = Field(..., description="FK to projects.id — host is scoped to this project")
    host_ip: str | None = Field(
        default=None, max_length=255, description="Host IP address or hostname (optional for outbound agents)"
    )
    ssh_credential_id: int | None = Field(
        default=None, description="FK to ssh_credentials.id — credential for SSH access (optional for outbound agents)"
    )
    ssh_port: int = Field(default=22, ge=1, le=65535)
    agent_mode: str | None = Field(
        default=None,
        description="Connection mode: 'outbound' (agent connects via WS) or 'ssh' (Forge SSHs to host)",
    )
    jumphost_chain: list[dict] | None = Field(
        default=None,
        description="Optional jumphost chain: [{'ssh_credential_id': N}, ...]",
    )
    connected_project_ids: list[int] | None = Field(
        default=None, description="Optional additional projects this agent is connected to (e.g. on-prem shared)"
    )
    infra: str | None = Field(default=None, description="Optional infra type: aws | azure | gke | on-prem | generic")
    agent_type: str | None = Field(
        default="aiperf", description="Agent type: aiperf | inferencex | cloud-jumphost | generic"
    )
    heartbeat_interval: int | None = Field(default=15, description="Heartbeat interval in seconds")
    setup_mode: str | None = Field(default="systemd", description="Deployment setup mode: systemd | cli | managed")
    tags: dict | None = Field(default=None, description="Optional custom tags")
    capabilities: dict | None = Field(default=None, description="Optional custom capabilities")

    @field_validator("host_ip")
    @classmethod
    def check_host_ip(cls, v: str | None) -> str | None:
        return _validate_safe_host(v)


class BenchmarkAgentHostResponse(BaseModel):
    """Response for a Forge-managed remote benchmark agent host."""

    id: int
    name: str
    hostname: str | None
    ip_address: str | None
    tags: dict | None
    capabilities: dict | None
    status: str
    last_heartbeat: datetime | None

    # Project-scoped SSH-host fields
    project_id: int | None
    project_name: str | None = None
    connected_projects: list[str] | None = None
    infra: str | None = None
    host_ip: str | None
    ssh_credential_id: int | None
    ssh_port: int | None
    jumphost_chain: list | None
    provision_status: str | None
    provision_message: str | None
    readiness: dict | None
    managed: bool

    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


# =============================================================================
# Agent Host Scan (Slice 2) — SSH suitability probe
# =============================================================================


class AgentHostScanRequest(BaseModel):
    """Optional body for POST /api/benchmarks/agent-hosts/{id}/scan."""

    target_ids: list[int] | None = Field(
        default=None,
        description=(
            "BenchmarkTarget IDs to probe for network reachability from the host. "
            "When omitted, all active project targets are probed (up to 20)."
        ),
    )


class AgentHostScanResponse(BaseModel):
    """Response from POST /api/benchmarks/agent-hosts/{id}/scan."""

    host_id: int
    message: str
    celery_task_id: str


# =============================================================================
# Agent Host Provision (Slice 3) — SSH install + systemd
# =============================================================================


class AgentHostProvisionResponse(BaseModel):
    """Response from POST /api/benchmarks/agent-hosts/{id}/provision."""

    host_id: int
    message: str
    celery_task_id: str


# =============================================================================
# Agent Host Candidates (Slice 5) — aggregated project host picker
# =============================================================================


class AgentHostCandidate(BaseModel):
    """A pre-fillable candidate host from an existing Forge resource."""

    label: str = Field(description="Human-readable display name")
    host_ip: str = Field(description="IP address to SSH to")
    ssh_credential_id: int | None = Field(
        default=None,
        description="Matching SSHCredential ID, or null if not yet imported",
    )
    ssh_port: int = Field(default=22)
    jumphost_chain: list[dict] | None = Field(default=None)
    source: str = Field(description="bare_metal | cluster_bastion | ssh_credential | aws_jumphost")
    source_ref: str | None = Field(default=None, description="ID or slug of the originating record")
    # SSH credential health — surfaced for ssh_credential sources
    last_test_status: str | None = Field(default=None)
    # AWS-specific: key not yet imported as an SSHCredential
    needs_credential_import: bool = Field(default=False)
    infra_key_path: str | None = Field(default=None, description="Durable PEM path for import")
    module_id: int | None = Field(default=None, description="ProjectModule ID for AWS jumphost import")


class AgentHostCandidatesResponse(BaseModel):
    """Response from GET /api/benchmarks/agent-host-candidates."""

    candidates: list[AgentHostCandidate]
    project_id: int


class ImportAwsJumphostRequest(BaseModel):
    """Request body for POST /api/benchmarks/agent-host-candidates/import-aws-jumphost."""

    project_id: int = Field(..., description="FK to projects.id")
    module_id: int = Field(..., description="ProjectModule whose infra key to import")


# =============================================================================
# v4.11.0 In-Cluster Benchmark Agent, Readiness, GPU Simulator & Blueprints
# =============================================================================


class InClusterAgentDeployRequest(BaseModel):
    """Deploy a zero-SSH in-cluster benchmark agent Deployment into forge-benchmarks."""

    image: str | None = Field(default=None, description="Override benchmark agent container image")
    image_pull_secret: str | None = Field(default=None, description="Optional single imagePullSecret name")
    image_pull_secrets: list[str] | None = Field(default=None, description="Optional imagePullSecret names")
    multus_network: str | None = Field(
        default=None,
        description="Optional Multus network attachment (e.g. 'f5-utils/ext-vlan') for TMM VIP access",
    )
    forge_url: str | None = Field(default=None, description="Optional override for FORGE_EXTERNAL_URL")


class InClusterAgentResponse(BaseModel):
    """Response from deploying or undeploying an in-cluster benchmark agent."""

    agent_id: int | None = None
    agent_name: str
    cluster_id: int
    cluster_name: str
    namespace: str = "forge-benchmarks"
    deployment_name: str = "f5-benchmark-agent"
    image: str | None = None
    status: str
    openshift_compatible: bool = True
    multus_network: str | None = None
    message: str


class ClusterBenchmarkReadinessResponse(BaseModel):
    """F5 BNK + F5EPP + AI Inference benchmark readiness snapshot for a cluster."""

    cluster_id: int
    cluster_name: str
    project_id: int | None = None
    bnk_version: str | None = None
    bnk_version_source: str | None = None
    available_bnk_versions: list[str] = Field(default_factory=list)
    has_gateway_api: bool = False
    has_inference_pool_crd: bool = False
    inference_pool_api_groups: list[str] = Field(default_factory=list)
    has_f5_epp_crd: bool = False
    has_aigateway_crd: bool = False
    f5_epps: list[dict] = Field(default_factory=list)
    inference_pools: list[dict] = Field(default_factory=list)
    ai_gateways: list[dict] = Field(default_factory=list)
    gpu_capacity: int = 0
    simulator_deployed: bool = False
    simulator_orphaned: bool = False
    simulator_engine: str | None = None
    simulator_model: str | None = None
    simulator_model_preset: str | None = None
    default_simulator_preset: str = "large"
    default_simulator_model: str = "Qwen/Qwen2.5-72B-Instruct"
    supported_simulator_engines: list[str] = Field(
        default_factory=lambda: ["llm-d-sim", "nvidia-dynamo-mocker"]
    )
    incluster_agent_deployed: bool = False
    incluster_agent_connected: bool = False
    external_agents_connected: int = 0
    epp_ready: bool = False
    recommended_action: str


SimulatorEngineType = Literal["llm-d-sim", "nvidia-dynamo-mocker"]
SimulatorModelTier = Literal["nano", "small", "medium", "large", "frontier", "custom"]


class SimulatorEngineCatalogItem(BaseModel):
    """Supported CPU-only GPU simulator engine metadata."""

    key: SimulatorEngineType
    name: str
    default_image: str
    mode: str
    description: str
    supports_hardware_profile: bool = False
    is_default: bool = False


class SimulatorModelPresetItem(BaseModel):
    """Calibrated ungated HuggingFace model size tier preset for realistic prefill & KV pressure."""

    key: SimulatorModelTier
    label: str
    params_label: str
    model: str
    alternate_models: list[str] = Field(default_factory=list)
    gated: bool = False
    prefill_overhead_ms: int
    prefill_per_token_ms: float
    inter_token_latency_ms: int
    time_to_first_token_ms: int
    kv_cache_size: int
    block_size: int = 64
    default_hardware_profile: str
    description: str
    is_default: bool = False


class SimulatorHardwareProfileItem(BaseModel):
    """Selectable GPU hardware timing profile for NVIDIA Dynamo Mocker."""

    key: str
    gpu_family: Literal["A100", "H100", "H200", "B200"]
    profile_id: str
    label: str
    is_default: bool = False


class SimulatorPresetsResponse(BaseModel):
    """Catalog of selectable Simulator Engines, Small-to-Frontier Model Presets, and GPU Hardware Profiles."""

    default_engine: SimulatorEngineType = "llm-d-sim"
    default_preset: SimulatorModelTier = "large"
    default_model: str = "Qwen/Qwen2.5-72B-Instruct"
    engines: list[SimulatorEngineCatalogItem]
    model_presets: list[SimulatorModelPresetItem]
    hardware_profiles: list[SimulatorHardwareProfileItem]


class SimulatorDeployRequest(BaseModel):
    """Deploy 1-click CPU-only KV-cache-aware GPU simulator (llm-d-sim or nvidia-dynamo-mocker)."""

    simulator_engine: SimulatorEngineType = Field(
        default="llm-d-sim",
        description="Simulator engine: 'llm-d-sim' or 'nvidia-dynamo-mocker' (ZMQ mode)",
    )
    model_preset: SimulatorModelTier | None = Field(
        default=None,
        description="Model size preset: 'nano' (0.6B), 'small' (7B), 'medium' (32B), 'large' (72B default), 'frontier' (235B MoE), or 'custom'",
    )
    replicas: int = Field(default=3, ge=1, le=16)
    model: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="HuggingFace model ID (defaults to preset model, e.g. 'Qwen/Qwen2.5-72B-Instruct' for 'large')",
    )
    hf_token_secret_id: str | int | None = Field(
        default=None,
        description="Optional K8s Secret name (key HF_TOKEN) in cluster/namespace for gated custom HuggingFace models",
    )
    image: str | None = Field(default=None, description="Override simulator image (air-gapped registries)")
    image_pull_secret: str | None = Field(default=None, description="Optional single imagePullSecret name")
    image_pull_secrets: list[str] | None = Field(default=None, description="Optional imagePullSecret names")
    gateway_name: str | None = Field(default=None, description="Existing Gateway name to attach HTTPRoutes to")
    gateway_namespace: str | None = Field(default=None, description="Existing Gateway namespace")
    deploy_f5_epp: bool = Field(default=True, description="Also deploy F5EPP + InferencePool + EPP HTTPRoute")
    auto_patch_epp_namespaces: bool = Field(
        default=True,
        description="Automatically add forge-benchmarks to BNK CNEInstance.spec.eppNamespaces when missing",
    )
    kv_cache_size: int | None = Field(default=None, ge=64, le=1048576, description="Override KV-cache block capacity")
    block_size: int = Field(default=64, ge=8, le=256)
    prefill_overhead_ms: int | None = Field(default=None, ge=1, le=10000)
    prefill_per_token_ms: float | None = Field(default=None, gt=0.0, le=500.0)
    time_to_first_token_ms: int | None = Field(default=None, ge=1, le=10000)
    inter_token_latency_ms: int | None = Field(default=None, ge=1, le=2000)
    speedup_ratio: float = Field(default=1.0, gt=0.0, le=100.0, description="Dynamo mocker speedup ratio")
    hardware_profile: str | None = Field(
        default=None,
        max_length=512,
        description="Optional Dynamo GPU hardware profile ('A100', 'H100', 'H200', 'B200', or full profile ID)",
    )
    render_url: str | None = Field(
        default=None,
        max_length=500,
        description="Optional tokenizer render URL for exact HF block-hash parity on llm-d-sim",
    )

    @field_validator("render_url")
    @classmethod
    def check_render_url(cls, v: str | None) -> str | None:
        return validate_benchmark_target_url(v) if v is not None else None


class SimulatorDeployResponse(BaseModel):
    """Response from deploying or undeploying the CPU-only GPU simulator."""

    cluster_id: int
    cluster_name: str
    namespace: str = "forge-benchmarks"
    deployment_name: str = "forge-vllm-sim"
    service_name: str = "forge-vllm-sim"
    simulator_engine: str = "llm-d-sim"
    model_preset: str | None = None
    replicas: int = 0
    model: str | None = None
    image: str | None = None
    kv_cache_size: int | None = None
    prefill_overhead_ms: int | None = None
    prefill_per_token_ms: float | None = None
    inter_token_latency_ms: int | None = None
    speedup_ratio: float | None = None
    hardware_profile: str | None = None
    target_id: int | None = None
    baseline_proxy_id: int | None = None
    epp_proxy_id: int | None = None
    is_simulated_gpu: bool = True
    status: str
    message: str


class BenchmarkBlueprintItem(BaseModel):
    """Curated or user-saved benchmark blueprint profile."""

    key: str
    name: str
    description: str
    category: str
    scenario_key: str | None = None
    config_id: int | None = None
    source: str = "builtin"
    recommended_ab: bool = False
    requires_epp: bool = False
    requires_virtual_key: bool = False
    picker_ab: bool = False
    min_bnk_version: str | None = None
    tags: list[str] = Field(default_factory=list)
    default_overrides: dict = Field(default_factory=dict)


class BenchmarkBlueprintListResponse(BaseModel):
    """Response from GET /api/benchmarks/blueprints."""

    blueprints: list[BenchmarkBlueprintItem]
    total: int


class RunBlueprintRequest(BaseModel):
    """Execute a curated or saved blueprint (single-arm or paired F5EPP vs Baseline A/B)."""

    blueprint_key: str = Field(..., min_length=1, max_length=255)
    target_id: int | None = Field(
        default=None,
        description="Target ID to benchmark (optional when cluster_id + auto_deploy_simulator=True)",
    )
    cluster_id: int | None = Field(
        default=None,
        description="Cluster ID when auto-provisioning simulator + target",
    )
    proxy_id: int | None = None
    baseline_proxy_id: int | None = None
    epp_proxy_id: int | None = None
    ab_compare: bool = False
    reset_prefix_cache: bool = True
    virtual_key: str | None = Field(default=None, description="Optional AIGateway virtual key (Bearer token)")
    agent_id: int | None = None
    auto_deploy_incluster_agent: bool = False
    forge_url: str | None = Field(default=None, description="Optional control-plane URL override when auto-deploying agent")
    auto_deploy_simulator: bool = False
    simulator_engine: SimulatorEngineType | None = Field(
        default=None,
        description="Simulator engine ('llm-d-sim' or 'nvidia-dynamo-mocker') when auto-deploying or tagging",
    )
    simulator_model_preset: SimulatorModelTier | None = Field(
        default=None,
        description="Optional simulator model size preset ('nano'|'small'|'medium'|'large'|'frontier'|'custom') when auto_deploy_simulator=true",
    )
    simulator_model: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Optional simulator HuggingFace model ID override when auto_deploy_simulator=true",
    )
    hf_token_secret_id: str | int | None = Field(default=None)
    kv_cache_size: int | None = Field(default=None, ge=64, le=1048576)
    prefill_overhead_ms: int | None = Field(default=None, ge=1, le=10000)
    prefill_per_token_ms: float | None = Field(default=None, gt=0.0, le=500.0)
    inter_token_latency_ms: int | None = Field(default=None, ge=1, le=2000)
    speedup_ratio: float | None = Field(default=None, gt=0.0, le=100.0)
    hardware_profile: str | None = Field(default=None, max_length=512)
    bnk_version_target: str | None = Field(
        default=None,
        max_length=64,
        description="Target BNK version capability selector (defaults to 'auto', or explicit e.g. '2.4.3', '2.4.1', '2.3.0', '2.5.0')",
    )
    picker_weights: F5EppPickerWeights | None = Field(
        default=None,
        description="Optional linear-weighted-picker weights when running f5-bnk-epp-picker-ab",
    )
    restore_hcl_after: bool | None = Field(
        default=None,
        description="Restore hcl-picker (spec.eppConfig=null) after f5-bnk-epp-picker-ab finishes (defaults to True)",
    )
    run_label: str | None = None
    overrides: dict | None = None

    @model_validator(mode="after")
    def apply_blueprint_defaults(self) -> "RunBlueprintRequest":
        if not self.bnk_version_target:
            self.bnk_version_target = "auto"
        if self.restore_hcl_after is None:
            self.restore_hcl_after = True
        return self

    @field_validator("overrides")
    @classmethod
    def no_internal_keys(cls, v: dict | None) -> dict | None:
        return reject_internal_override_keys(v)


class RunBlueprintResponse(BaseModel):
    """Response from POST /api/benchmarks/run-blueprint."""

    blueprint_key: str
    ab_compare: bool
    target_id: int
    agent_id: int
    resolved_bnk_version: str | None = None
    bnk_version_source: str | None = None
    simulator_engine: str | None = None
    run_group_ids: list[int] = Field(default_factory=list)
    run_ids: list[int] = Field(default_factory=list)
    baseline_proxy_id: int | None = None
    candidate_proxy_id: int | None = None
    prefix_cache_reset: dict | None = None
    status: str
    message: str


# Spec-aligned aliases
DeployF5EppRequest = ProxyDeployRequest
DeployGpuSimulatorRequest = SimulatorDeployRequest
RunBenchmarkBlueprintRequest = RunBlueprintRequest
