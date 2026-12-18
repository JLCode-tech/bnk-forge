"""Benchmark models for LLM inference load testing.

Phase 2: Forge Dashboard — stores benchmark results from aiperf CLI runs,
tracks test client agents, and provides proxy-vs-proxy comparison data.
Phase 4b: Benchmark Targets — K8s clusters + LLM endpoints that benchmarks run against,
with proxy deployments (envoy, nginx, haproxy, f5-bnk, f5-bnk-epp) managed via Helm/CRDs.

⚠️  TERMINOLOGY (see ai-perf DESIGN.md disambiguation section):
  - BenchmarkRun    = one load test execution through one proxy → stores BenchmarkResult JSON
  - BenchmarkConfig = a saved RunConfig (base_url, model, proxy, phases, etc.) — NOT "model provider"
  - BenchmarkAgent  = a test client MACHINE (registered via curl) — NOT an "AI model"
  - BenchmarkTarget = a K8s cluster + LLM endpoint that benchmarks are run against
  - ProxyDeployment = a proxy (envoy/nginx/etc.) deployed to a target cluster via Helm
"""

from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    select,
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from database import Base
from models.enums import (
    BenchmarkAgentStatus,
    BenchmarkRunStatus,
    BenchmarkTargetStatus,
    ProxyDeploymentStatus,
)


class BenchmarkRun(Base):
    """A single benchmark execution and its results.

    Each row = one run of aiperf/llm-bench through one proxy against one LLM endpoint.
    The result_json column stores the full BenchmarkResult from the CLI tool.
    Created either by POST /api/benchmarks/results (CLI push) or POST /api/benchmarks/runs (UI trigger).
    """

    __tablename__ = "benchmark_runs"

    id = Column(Integer, primary_key=True, index=True)

    # Which tool produced this result
    tool = Column(String(50), nullable=False, default="aiperf", index=True)  # aiperf

    # Labels (denormalized from result_json for quick querying/filtering)
    proxy = Column(String(50), nullable=False, default="nodeport", index=True)  # envoy|nginx|haproxy|f5-bnk|nodeport
    model = Column(String(255), nullable=False, index=True)  # vLLM model name
    base_url = Column(String(512), nullable=False)  # target endpoint URL
    run_label = Column(String(255), nullable=True)  # human-friendly label
    tags = Column(JSON, nullable=True)  # arbitrary metadata {"env": "prod", "cluster": "us-east-1"}

    # Link to saved config (if run was triggered from a preset)
    config_id = Column(Integer, ForeignKey("benchmark_configs.id", ondelete="SET NULL"), nullable=True, index=True)

    # Link to agent (if run was triggered remotely)
    agent_id = Column(Integer, ForeignKey("benchmark_agents.id", ondelete="SET NULL"), nullable=True, index=True)

    # Link to target/proxy (Phase 4b — optional, backward compatible)
    # target_id: index supplied by idx_benchmark_run_target in __table_args__ (avoid duplicate ix_*).
    target_id = Column(Integer, ForeignKey("benchmark_targets.id", ondelete="SET NULL"), nullable=True)
    proxy_deployment_id = Column(
        Integer, ForeignKey("proxy_deployments.id", ondelete="SET NULL"), nullable=True, index=True
    )

    # Persisted cluster/project scope so deleting a temporary BenchmarkTarget
    # (ON DELETE SET NULL) never erases cluster run counts or history.
    cluster_id = Column(
        Integer, ForeignKey("kubernetes_clusters.id", ondelete="SET NULL"), nullable=True, index=True
    )
    project_id = Column(
        Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True
    )

    # Link to parent run-group (Phase 6 — scenario expansion). A scenario expands into
    # one parent BenchmarkRunGroup + N child BenchmarkRuns (one per concurrency/phase).
    # Nullable + backward compatible: a standalone run has no group.
    # run_group_id: index supplied by idx_benchmark_run_group in __table_args__ (avoid duplicate ix_*).
    run_group_id = Column(Integer, ForeignKey("benchmark_run_groups.id", ondelete="CASCADE"), nullable=True)
    scenario_key = Column(String(100), nullable=True, index=True)  # e.g. "prefix-cache"
    variant_label = Column(String(100), nullable=True)  # e.g. "cfg1-c100", "warmup", "trace"

    # Baseline flag — marks the reference run for its (target_id, scenario_key, config_id, proxy, variant_label)
    # context. Only one baseline per context; enforced in BenchmarkService.set_baseline.
    is_baseline = Column(Boolean, nullable=False, default=False, server_default="false", index=True)

    # Status lifecycle
    status = Column(String(50), default=BenchmarkRunStatus.PENDING, nullable=False, index=True)
    error_message = Column(Text, nullable=True)

    # Config snapshot (full RunConfig JSON — preserved even if config is later edited/deleted)
    config_snapshot = Column(JSON, nullable=True)

    # Full result (populated on completion — the complete BenchmarkResult JSON from CLI)
    result_json = Column(JSON, nullable=True)

    # Denormalized result metrics (for quick querying without parsing result_json)
    duration_seconds = Column(Float, nullable=True)
    total_requests = Column(Integer, nullable=True)
    successful_requests = Column(Integer, nullable=True)
    failed_requests = Column(Integer, nullable=True)
    success_rate_pct = Column(Float, nullable=True)
    latency_p50 = Column(Float, nullable=True)  # seconds
    latency_p99 = Column(Float, nullable=True)  # seconds
    overall_rps = Column(Float, nullable=True)
    peak_rps = Column(Float, nullable=True)
    tokens_per_sec = Column(Float, nullable=True)  # gen_tokens_per_sec
    total_output_tokens = Column(Integer, nullable=True)

    # Timestamps
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    config = relationship("BenchmarkConfig", back_populates="runs")
    agent = relationship("BenchmarkAgent", back_populates="runs")
    target = relationship("BenchmarkTarget", back_populates="runs")
    proxy_deployment = relationship("ProxyDeployment", back_populates="runs")
    run_group = relationship("BenchmarkRunGroup", back_populates="runs")
    cluster = relationship("KubernetesCluster", foreign_keys=[cluster_id])
    project = relationship("Project", foreign_keys=[project_id])

    @property
    def cluster_name(self) -> str | None:
        """Name of the associated Kubernetes cluster (persisted or via target)."""
        try:
            if self.cluster is not None:
                return str(self.cluster.name)
            return self.target.cluster.name if (self.target and self.target.cluster) else None
        except Exception:
            return None

    @property
    def project_name(self) -> str | None:
        try:
            if self.project is not None:
                return str(self.project.name)
            proj = self.target.cluster.project if (self.target and self.target.cluster) else None
            return str(proj.name) if proj else None
        except Exception:
            return None

    @property
    def is_simulated_gpu(self) -> bool:
        t: dict[str, Any] = self.tags if isinstance(self.tags, dict) else {}
        if "is_simulated_gpu" in t:
            return bool(t["is_simulated_gpu"])
        return t.get("model_server") in ("llm-d-inference-sim", "nvidia-dynamo-mocker")

    @is_simulated_gpu.setter
    def is_simulated_gpu(self, value: bool) -> None:
        t: dict[str, Any] = dict(self.tags) if isinstance(self.tags, dict) else {}
        t["is_simulated_gpu"] = bool(value)
        self.tags = t  # type: ignore[assignment]

    @property
    def kv_cache_hit_rate_delta(self) -> float | None:
        rj: dict[str, Any] = self.result_json if isinstance(self.result_json, dict) else {}
        if rj.get("kv_cache_hit_rate_delta") is not None:
            return float(rj["kv_cache_hit_rate_delta"])
        totals = ((rj.get("model_server") or {}).get("totals")) or {}
        if totals.get("hit_pct") is not None:
            return float(totals["hit_pct"])
        t: dict[str, Any] = self.tags if isinstance(self.tags, dict) else {}
        if t.get("kv_cache_hit_rate_delta") is not None:
            return float(t["kv_cache_hit_rate_delta"])
        return None

    @kv_cache_hit_rate_delta.setter
    def kv_cache_hit_rate_delta(self, value: float | None) -> None:
        if value is None:
            return
        rj: dict[str, Any] = dict(self.result_json) if isinstance(self.result_json, dict) else {}
        rj["kv_cache_hit_rate_delta"] = float(value)
        self.result_json = rj  # type: ignore[assignment]

    @property
    def epp_picker_verification(self) -> dict | None:
        rj: dict[str, Any] = self.result_json if isinstance(self.result_json, dict) else {}
        val = rj.get("epp_picker_verification")
        return val if isinstance(val, dict) else None

    @property
    def metrics(self) -> dict | None:
        return self.result_json if isinstance(self.result_json, dict) else None

    @metrics.setter
    def metrics(self, value: dict | None) -> None:
        self.result_json = value  # type: ignore[assignment]

    __table_args__ = (
        Index("idx_benchmark_run_proxy_created", "proxy", "created_at"),
        Index("idx_benchmark_run_tool_proxy", "tool", "proxy"),
        Index("idx_benchmark_run_model", "model"),
        Index("idx_benchmark_run_status_created", "status", "created_at"),
        Index("idx_benchmark_run_target", "target_id"),
        Index("idx_benchmark_run_group", "run_group_id"),
    )


@event.listens_for(BenchmarkRun, "before_insert")
def _populate_benchmark_run_scope(_mapper: Any, connection: Any, run: BenchmarkRun) -> None:
    """Auto-populate cluster_id and project_id on BenchmarkRun before insert when omitted."""
    if run.cluster_id is None:
        if run.target is not None and getattr(run.target, "cluster_id", None) is not None:
            run.cluster_id = int(run.target.cluster_id)
        elif run.target_id is not None:
            row = connection.execute(
                select(BenchmarkTarget.__table__.c.cluster_id).where(BenchmarkTarget.__table__.c.id == run.target_id)
            ).first()
            if row and row[0] is not None:
                run.cluster_id = int(row[0])
        elif run.agent_id is not None:
            arow = connection.execute(
                select(BenchmarkAgent.__table__.c.name, BenchmarkAgent.__table__.c.tags).where(
                    BenchmarkAgent.__table__.c.id == run.agent_id
                )
            ).first()
            if arow:
                t = arow[1] if isinstance(arow[1], dict) else {}
                raw_cid = t.get("cluster_id")
                if isinstance(raw_cid, int) or (isinstance(raw_cid, str) and raw_cid.isdigit()):
                    run.cluster_id = int(raw_cid)
                elif isinstance(arow[0], str) and arow[0].startswith("incluster-cluster-"):
                    suffix = arow[0].removeprefix("incluster-cluster-")
                    if suffix.isdigit():
                        run.cluster_id = int(suffix)

    if run.project_id is None:
        if run.cluster_id is not None:
            from models.kubernetes import KubernetesCluster

            crow = connection.execute(
                select(KubernetesCluster.__table__.c.project_id).where(
                    KubernetesCluster.__table__.c.id == run.cluster_id
                )
            ).first()
            if crow and crow[0] is not None:
                run.project_id = int(crow[0])
            elif crow is None:
                run.cluster_id = None
        if run.project_id is None and run.agent_id is not None:
            prow = connection.execute(
                select(BenchmarkAgent.__table__.c.project_id).where(BenchmarkAgent.__table__.c.id == run.agent_id)
            ).first()
            if prow and prow[0] is not None:
                run.project_id = int(prow[0])


class BenchmarkRunGroup(Base):
    """A parent run-group produced by expanding a SCENARIO into N child runs.

    A user picks a SCENARIO (e.g. prefix-cache); the backend expands it into this
    parent group plus one child BenchmarkRun per concurrency point and/or phase.
    Each child run remains a single aiperf invocation. Aggregate metrics are rolled
    up here once all children reach a terminal state.
    """

    __tablename__ = "benchmark_run_groups"

    id = Column(Integer, primary_key=True, index=True)

    # Scenario identity
    # scenario_key: index supplied by idx_benchmark_run_group_scenario in __table_args__.
    scenario_key = Column(String(100), nullable=False)  # e.g. "prefix-cache"
    scenario_name = Column(String(255), nullable=True)  # human-friendly display name
    run_label = Column(String(255), nullable=True)

    # Target / proxy linkage (mirrors BenchmarkRun, nullable for backward compat)
    # target_id: index supplied by idx_benchmark_run_group_target in __table_args__.
    target_id = Column(Integer, ForeignKey("benchmark_targets.id", ondelete="SET NULL"), nullable=True)
    proxy_id = Column(Integer, ForeignKey("proxy_deployments.id", ondelete="SET NULL"), nullable=True, index=True)
    agent_id = Column(Integer, ForeignKey("benchmark_agents.id", ondelete="SET NULL"), nullable=True, index=True)

    proxy = Column(String(50), nullable=True, index=True)  # denormalized proxy type
    model = Column(String(255), nullable=True)
    base_url = Column(String(512), nullable=True)
    tags = Column(JSON, nullable=True)

    # Status lifecycle of the group (reuses BenchmarkRunStatus values)
    status = Column(String(50), default=BenchmarkRunStatus.PENDING, nullable=False, index=True)
    error_message = Column(Text, nullable=True)

    # Child counts
    total_runs = Column(Integer, nullable=False, default=0)
    completed_runs = Column(Integer, nullable=False, default=0)
    failed_runs = Column(Integer, nullable=False, default=0)

    # Aggregate metrics (nullable — populated when all children terminal)
    aggregate_json = Column(JSON, nullable=True)  # full per-variant rollup
    avg_latency_p50 = Column(Float, nullable=True)
    avg_latency_p99 = Column(Float, nullable=True)
    peak_rps = Column(Float, nullable=True)
    total_output_tokens = Column(Integer, nullable=True)

    # Timestamps
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    runs = relationship("BenchmarkRun", back_populates="run_group", order_by="BenchmarkRun.id")
    target = relationship("BenchmarkTarget")

    @property
    def cluster_id(self) -> int | None:
        try:
            return self.target.cluster_id if self.target else None
        except Exception:
            return None

    @property
    def cluster_name(self) -> str | None:
        """Name of the associated Kubernetes cluster (via target)."""
        try:
            return self.target.cluster.name if (self.target and self.target.cluster) else None
        except Exception:
            return None

    @property
    def project_id(self) -> int | None:
        try:
            return self.target.cluster.project_id if (self.target and self.target.cluster) else None
        except Exception:
            return None

    @property
    def project_name(self) -> str | None:
        try:
            proj = self.target.cluster.project if (self.target and self.target.cluster) else None
            return str(proj.name) if proj else None
        except Exception:
            return None

    @property
    def is_simulated_gpu(self) -> bool:
        t: dict[str, Any] = self.tags if isinstance(self.tags, dict) else {}
        if "is_simulated_gpu" in t:
            return bool(t["is_simulated_gpu"])
        return t.get("model_server") in ("llm-d-inference-sim", "nvidia-dynamo-mocker")

    @is_simulated_gpu.setter
    def is_simulated_gpu(self, value: bool) -> None:
        t: dict[str, Any] = dict(self.tags) if isinstance(self.tags, dict) else {}
        t["is_simulated_gpu"] = bool(value)
        self.tags = t  # type: ignore[assignment]

    @property
    def kv_cache_hit_rate_delta(self) -> float | None:
        agg: dict[str, Any] = self.aggregate_json if isinstance(self.aggregate_json, dict) else {}
        if agg.get("kv_cache_hit_rate_delta") is not None:
            return float(agg["kv_cache_hit_rate_delta"])
        t: dict[str, Any] = self.tags if isinstance(self.tags, dict) else {}
        if t.get("kv_cache_hit_rate_delta") is not None:
            return float(t["kv_cache_hit_rate_delta"])
        return None

    @kv_cache_hit_rate_delta.setter
    def kv_cache_hit_rate_delta(self, value: float | None) -> None:
        if value is None:
            return
        agg: dict[str, Any] = dict(self.aggregate_json) if isinstance(self.aggregate_json, dict) else {}
        agg["kv_cache_hit_rate_delta"] = float(value)
        self.aggregate_json = agg  # type: ignore[assignment]

    __table_args__ = (
        Index("idx_benchmark_run_group_scenario", "scenario_key"),
        Index("idx_benchmark_run_group_status_created", "status", "created_at"),
        Index("idx_benchmark_run_group_target", "target_id"),
    )


class BenchmarkConfig(Base):
    """A saved test configuration (reusable RunConfig preset).

    Stores a full RunConfig as JSON — base_url, model, proxy, burst phases, concurrency, etc.
    The aiperf CLI can pull this via GET /api/benchmarks/configs/{id}.

    ⚠️  This is NOT "model_provider + model_name". It's a load test configuration.
    """

    __tablename__ = "benchmark_configs"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False, unique=True, index=True)
    description = Column(Text, nullable=True)

    # Which benchmark tool this config is for
    tool = Column(String(50), nullable=False, default="aiperf")  # aiperf

    # The full RunConfig as JSON (base_url, model, proxy, phases, etc.)
    config_json = Column(JSON, nullable=False)

    @property
    def cluster_id(self) -> int | None:
        cfg: dict[str, Any] = self.config_json if isinstance(self.config_json, dict) else {}
        val = cfg.get("_cluster_id")
        return int(val) if isinstance(val, int) or (isinstance(val, str) and val.isdigit()) else None

    @cluster_id.setter
    def cluster_id(self, value: int | None) -> None:
        cfg: dict[str, Any] = dict(self.config_json) if isinstance(self.config_json, dict) else {}
        if value is None:
            cfg.pop("_cluster_id", None)
        else:
            cfg["_cluster_id"] = int(value)
        self.config_json = cfg  # type: ignore[assignment]

    @property
    def project_id(self) -> int | None:
        cfg: dict[str, Any] = self.config_json if isinstance(self.config_json, dict) else {}
        val = cfg.get("_project_id")
        return int(val) if isinstance(val, int) or (isinstance(val, str) and val.isdigit()) else None

    @project_id.setter
    def project_id(self, value: int | None) -> None:
        cfg: dict[str, Any] = dict(self.config_json) if isinstance(self.config_json, dict) else {}
        if value is None:
            cfg.pop("_project_id", None)
        else:
            cfg["_project_id"] = int(value)
        self.config_json = cfg  # type: ignore[assignment]

    @property
    def tags(self) -> dict | None:
        cfg: dict[str, Any] = self.config_json if isinstance(self.config_json, dict) else {}
        val = cfg.get("_tags")
        return dict(val) if isinstance(val, dict) else None

    @tags.setter
    def tags(self, value: dict | None) -> None:
        cfg: dict[str, Any] = dict(self.config_json) if isinstance(self.config_json, dict) else {}
        if value is None:
            cfg.pop("_tags", None)
        elif isinstance(value, dict):
            cfg["_tags"] = dict(value)
        self.config_json = cfg  # type: ignore[assignment]

    # Metadata
    created_by = Column(String(255), nullable=True)  # username who created it
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    runs = relationship("BenchmarkRun", back_populates="config")

    __table_args__ = (Index("idx_benchmark_config_tool", "tool"),)


class BenchmarkAgent(Base):
    """A registered test client MACHINE that can run benchmarks.

    Each row = one load-generator client (e.g. loadgen-01, loadgen-02).
    Registered via curl; optionally connects to Forge via WebSocket for live orchestration.

    Two kinds of agents share this table:
      - Built-in / self-registered agents: managed=False, project_id=NULL.
        These register themselves at startup and reconnect via WebSocket.
      - Forge-managed remote host agents: managed=True, project_id=<project>.
        Created via POST /api/benchmarks/agent-hosts; Forge SSH-provisions them.

    ⚠️  This is a PHYSICAL/VIRTUAL MACHINE, NOT an "AI model being evaluated".
    """

    __tablename__ = "benchmark_agents"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False, unique=True, index=True)  # "loadgen-01"
    hostname = Column(String(255), nullable=True)  # OS hostname
    ip_address = Column(
        String(45), nullable=True
    )  # IPv4 or IPv6 — the address the agent *advertises* (self-registered)
    tags = Column(JSON, nullable=True)  # {"datacenter": "us-east", "gpu": false}
    capabilities = Column(JSON, nullable=True)  # {"engines": ["burst"], "platform": "Linux", "python": "3.11"}

    # Status (managed by WebSocket connection lifecycle)
    status = Column(String(50), default=BenchmarkAgentStatus.DISCONNECTED, nullable=False, index=True)
    last_heartbeat = Column(DateTime(timezone=True), nullable=True)

    # ── Project-scoped SSH-host registration columns (Slice 1) ──────────────
    # project_id NULL  → global/built-in agent (legacy, no ownership)
    # project_id set   → managed remote host owned by a project
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)

    # The IP Forge will SSH to when provisioning/managing this host.
    # Distinct from ip_address, which is what the agent self-advertises after boot.
    host_ip = Column(String(45), nullable=True)

    ssh_credential_id = Column(Integer, ForeignKey("ssh_credentials.id", ondelete="SET NULL"), nullable=True)
    ssh_port = Column(Integer, nullable=True, default=22)

    # Jumphost chain — same shape as bare_metal: list of {"ssh_credential_id": N}
    jumphost_chain = Column(JSON, nullable=True)

    # Provision lifecycle: unprovisioned | provisioning | provisioned | failed
    provision_status = Column(String(50), nullable=True, default="unprovisioned")
    provision_message = Column(Text, nullable=True)

    # Runtime readiness snapshot (populated after successful provision)
    readiness = Column(JSON, nullable=True)

    @property
    def token_version(self) -> int:
        """Monotonic version for per-agent token revocation (stored in readiness JSON)."""
        if self.readiness and isinstance(self.readiness, dict):
            return int(self.readiness.get("_token_version", 1))
        return 1

    @token_version.setter
    def token_version(self, value: int) -> None:
        current = dict(self.readiness) if isinstance(self.readiness, dict) else {}
        current["_token_version"] = int(value)
        self.readiness = current  # type: ignore[assignment]

    # True = Forge-managed remote host; False = self-registered built-in agent
    managed = Column(Boolean, nullable=False, default=False)
    # ── end Slice 1 columns ─────────────────────────────────────────────────

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    runs = relationship("BenchmarkRun", back_populates="agent")
    project = relationship("Project", foreign_keys=[project_id])
    ssh_credential = relationship("SSHCredential", foreign_keys=[ssh_credential_id])

    @property
    def project_name(self) -> str | None:
        if self.project:
            return str(self.project.name)
        conns = self.connected_projects
        if conns and len(conns) == 1 and not conns[0].startswith("All Projects"):
            return conns[0]
        return None

    @property
    def infra(self) -> str:
        tags: dict[str, Any] = self.tags if isinstance(self.tags, dict) else {}
        if tags.get("infra"):
            return str(tags["infra"])
        if tags.get("cloud"):
            return str(tags["cloud"]).upper()

        if tags.get("builtin") or self.name == "forge-local":
            return "Built-in (Docker)"

        if self.project and self.project.cloud_provider:
            cp = str(self.project.cloud_provider).lower()
            if cp == "aws":
                return "AWS"
            elif cp in ("azure", "azr"):
                return "Azure"
            elif cp in ("gcp", "gke"):
                return "GKE"
            elif cp in ("on-prem", "onprem", "bare-metal", "baremetal", "metal"):
                return "On-Prem"
            return cp.upper()

        name_lower = self.name.lower()
        managed_by = str(tags.get("managed_by", "")).lower()
        if "aws" in name_lower or "aws" in managed_by:
            return "AWS"
        if "azr" in name_lower or "azr" in managed_by:
            return "Azure"
        if "gke" in name_lower or "gke" in managed_by:
            return "GKE"
        if "onprem" in name_lower or "metal" in name_lower or tags.get("type") == "bare_metal":
            return "On-Prem"

        return "Generic"

    @property
    def connected_projects(self) -> list[str]:
        tags: dict[str, Any] = self.tags if isinstance(self.tags, dict) else {}
        if tags.get("connected_projects") and isinstance(tags["connected_projects"], list):
            return [str(p) for p in tags["connected_projects"]]
        if self.project:
            return [str(self.project.name)]
        if tags.get("project_name"):
            return [str(tags["project_name"])]
        if tags.get("builtin") or self.name == "forge-local":
            return ["All Projects (Global)"]

        # Check if tags or name correlate with project
        managed_by = str(tags.get("managed_by", "")).lower()
        if "awsbnkctl" in managed_by or self.name.startswith("awsbnkctl"):
            return ["awsbnkctl-bnk-agentcore-demo"]
        if "azrbnkctl" in managed_by or self.name.startswith("azrbnkctl"):
            return ["azrbnkctl-bnk-agentfoundry-demo"]
        if "gkebnkctl" in managed_by or self.name.startswith("gkebnkctl"):
            return ["gkebnkctl-bnk-vertex-demo"]

        return []

    @property
    def cluster_id(self) -> int | None:
        t: dict[str, Any] = self.tags if isinstance(self.tags, dict) else {}
        cid = t.get("cluster_id")
        return int(cid) if isinstance(cid, int) or (isinstance(cid, str) and cid.isdigit()) else None

    @property
    def cluster_name(self) -> str | None:
        t: dict[str, Any] = self.tags if isinstance(self.tags, dict) else {}
        return str(t["cluster_name"]) if t.get("cluster_name") else None

    __table_args__ = (
        Index("idx_benchmark_agent_status", "status"),
        Index("idx_benchmark_agent_project", "project_id"),
    )


class BenchmarkTarget(Base):
    """A K8s cluster + LLM endpoint that benchmarks are run against.

    References an existing KubernetesCluster record and stores the LLM
    endpoint details (base URL, model, namespace). Proxy deployments
    (envoy, nginx, etc.) are children of this target.
    """

    __tablename__ = "benchmark_targets"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False, index=True)
    description = Column(Text, nullable=True)

    # Link to existing K8s cluster
    cluster_id = Column(Integer, ForeignKey("kubernetes_clusters.id", ondelete="CASCADE"), nullable=False, index=True)

    # LLM endpoint details (what the proxy will forward to)
    llm_base_url = Column(String(500), nullable=False)  # e.g. http://vllm-svc.default:8000
    llm_model = Column(String(255), nullable=False)  # e.g. openai/gpt-oss-120b
    llm_namespace = Column(String(255), nullable=False, default="default")
    llm_endpoint = Column(String(255), nullable=False, default="/v1/chat/completions")

    # Proxy routing
    proxy_namespace = Column(String(255), nullable=False, default="perf-proxies")

    # Status
    status = Column(String(50), default=BenchmarkTargetStatus.ACTIVE, nullable=False, index=True)
    last_validated = Column(DateTime(timezone=True), nullable=True)
    validation_msg = Column(Text, nullable=True)

    # Metadata
    tags = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    cluster = relationship("KubernetesCluster")
    proxy_deployments = relationship("ProxyDeployment", back_populates="target", cascade="all, delete-orphan")
    runs = relationship("BenchmarkRun", back_populates="target")

    @property
    def cluster_name(self) -> str | None:
        """Name of the associated Kubernetes cluster."""
        try:
            return self.cluster.name if self.cluster else None
        except Exception:
            return None

    @property
    def project_id(self) -> int | None:
        try:
            return self.cluster.project_id if self.cluster else None
        except Exception:
            return None

    @property
    def project_name(self) -> str | None:
        try:
            proj = self.cluster.project if self.cluster else None
            return str(proj.name) if proj else None
        except Exception:
            return None

    @property
    def proxy_count(self) -> int:
        """Number of proxy deployments for this target (used in list view)."""
        return len(self.proxy_deployments) if self.proxy_deployments else 0

    __table_args__ = (
        UniqueConstraint("cluster_id", "name", name="uq_benchmark_targets_cluster_name"),
        Index("idx_benchmark_target_cluster", "cluster_id"),
        Index("idx_benchmark_target_status", "status"),
    )


class ProxyDeployment(Base):
    """A proxy (envoy, nginx, haproxy, f5-bnk) deployed to a target cluster via Helm.

    Each row represents one proxy type deployed to one target. The proxy
    forwards LLM inference traffic from the test agent to the target's
    LLM endpoint.
    """

    __tablename__ = "proxy_deployments"

    id = Column(Integer, primary_key=True, index=True)
    target_id = Column(Integer, ForeignKey("benchmark_targets.id", ondelete="CASCADE"), nullable=False, index=True)
    proxy_type = Column(String(50), nullable=False)  # envoy|nginx|haproxy|f5-bnk

    # Helm release info
    helm_release = Column(String(255), nullable=True)  # e.g. perf-envoy-cluster1
    helm_chart = Column(String(255), nullable=True)  # e.g. envoy-gateway/gateway-helm
    helm_version = Column(String(50), nullable=True)  # Chart version
    helm_values = Column(JSON, nullable=True)  # Custom values.yaml overrides

    # Deployed endpoint (populated after successful deploy)
    proxy_url = Column(String(500), nullable=True)  # e.g. http://envoy-proxy.perf-proxies:10080
    external_url = Column(String(500), nullable=True)  # NodePort/LB URL for external agents
    routing_info = Column(JSON, nullable=True)  # What the proxy routes on (EPP, tokens, KV events), for display

    # Status
    status = Column(String(50), default=ProxyDeploymentStatus.PENDING, nullable=False, index=True)
    status_message = Column(Text, nullable=True)
    deployed_at = Column(DateTime(timezone=True), nullable=True)
    celery_task_id = Column(String(255), nullable=True)  # Celery task ID for async deploy/undeploy

    # Heartbeat + fencing-token lock columns (Phase 1.6 — EntityLockService)
    lock_fence_token = Column(BigInteger, nullable=False, server_default="0")
    holding_task_id = Column(BigInteger, nullable=True)
    heartbeat_at = Column(DateTime(timezone=True), nullable=True)
    lock_acquired_at = Column(DateTime(timezone=True), nullable=True)

    # Metadata
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    target = relationship("BenchmarkTarget", back_populates="proxy_deployments")
    runs = relationship("BenchmarkRun", back_populates="proxy_deployment")

    __table_args__ = (
        Index("idx_proxy_deployment_target_type", "target_id", "proxy_type", unique=True),
        Index("idx_proxy_deployment_status", "status"),
    )
