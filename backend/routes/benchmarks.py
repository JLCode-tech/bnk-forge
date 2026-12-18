"""
Benchmark API routes (Phase 2 + Phase 4b: LLM Inference Load Testing Dashboard).

Provides:
  - POST /api/benchmarks/results   — receive BenchmarkResult push from aiperf CLI
  - CRUD for runs, configs, agents
  - Comparison and summary endpoints
  - WebSocket for agent connections
  - CRUD for benchmark targets and proxy deployments (Phase 4b)

⚠️  TERMINOLOGY: BenchmarkRun = load test, BenchmarkAgent = test client machine,
    BenchmarkTarget = K8s cluster + LLM endpoint, ProxyDeployment = proxy on a target.
"""

import asyncio
import ipaddress
import json
import logging
import os
import socket
import threading
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from fastapi import APIRouter, Body, Depends, Query, Request, Response, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from core.auth_context import effective_role
from core.config import settings
from core.errors import AppError, BadRequestError, ConflictError, ForbiddenError, NotFoundError, handle_route_errors
from database import get_db
from models.benchmark import BenchmarkAgent
from models.enums import BenchmarkAgentStatus, BenchmarkRunStatus, ProxyDeploymentStatus
from models.kubernetes import KubernetesCluster
from models.project import Project
from models.system import User
from routes.auth import check_cluster_mutable, check_project_mutable, get_current_user, require_operator, require_viewer
from schemas.benchmarks import (
    AgentHostCandidatesResponse,
    AgentHostProvisionResponse,
    AgentHostScanRequest,
    AgentHostScanResponse,
    BenchmarkAgentCheckResponse,
    BenchmarkAgentConnectResponse,
    BenchmarkAgentHostCreate,
    BenchmarkAgentHostResponse,
    BenchmarkAgentRegister,
    BenchmarkAgentResponse,
    BenchmarkAgentTokenResponse,
    BenchmarkAgentUpdate,
    BenchmarkBlueprintListResponse,
    BenchmarkCompareRequest,
    BenchmarkCompareResponse,
    BenchmarkConfigCreate,
    BenchmarkConfigResponse,
    BenchmarkConfigUpdate,
    BenchmarkResultPush,
    BenchmarkResultPushResponse,
    BenchmarkRunCreate,
    BenchmarkRunDetailResponse,
    BenchmarkRunListResponse,
    BenchmarkRunResponse,
    BenchmarkSummaryResponse,
    BenchmarkTargetCreate,
    BenchmarkTargetDetailResponse,
    BenchmarkTargetListResponse,
    BenchmarkTargetResponse,
    BenchmarkTargetUpdate,
    BenchmarkTrendsResponse,
    ClusterBenchmarkReadinessResponse,
    DiscoverTargetsRequest,
    DiscoverTargetsResponse,
    F5EppConfigResponse,
    F5EppConfigUpdateRequest,
    F5EppMetricsResponse,
    ImportAwsJumphostRequest,
    InClusterAgentDeployRequest,
    InClusterAgentResponse,
    ProxyDeploymentResponse,
    ProxyDeploymentUpdate,
    ProxyDeployRequest,
    ProxyDiscoveryResponse,
    ProxyTaskStatusResponse,
    ProxyValidateResponse,
    RunBlueprintRequest,
    RunBlueprintResponse,
    RunGroupCurvesRequest,
    RunGroupCurvesResponse,
    RunGroupListResponse,
    RunGroupResponse,
    ScenarioCatalogResponse,
    ScenarioRunRequest,
    ScenarioRunResponse,
    SimulatorDeployRequest,
    SimulatorDeployResponse,
    SimulatorPresetsResponse,
    TargetModelsResponse,
    TriggerRunRequest,
    TriggerRunResponse,
)
from services.benchmark_service import BenchmarkService, validate_ab_proxy_pair
from services.benchmark_target_service import BenchmarkTargetService, is_cluster_private_or_internal_url
from services.proxy_deploy_service import (
    enforce_bnk_capability,
    merge_proxy_request_settings,
    model_server_tags,
    patch_f5_epp_picker,
    reset_f5_epp_picker,
    reset_model_server_prefix_cache,
    resolve_bnk_version_capabilities,
    resolve_proxy_auth_headers,
    router_tags,
    scrape_f5_epp_metrics,
)

logger = logging.getLogger(__name__)

router = APIRouter()
ws_router = APIRouter()


# ============================================================================
# Agent auth helpers — flag-gated (BENCHMARK_AGENT_AUTH_REQUIRED)
# ============================================================================

# Roles whose tokens may write to the agent-facing endpoints. `agent` is the
# claim _mint_agent_token and the bootstrap token carry; operator/admin keeps
# the documented human curl flow (`curl -X POST .../results/aiperf` with a user
# token) working. A viewer token authenticates a person but grants no write
# intent, so it is rejected here even though it decodes cleanly.
_AGENT_WRITE_ROLES = frozenset({"agent", "operator", "admin"})


def _require_agent_bearer(request: Request) -> dict:
    """Gate the agent-facing mutating endpoints (register / ingest).

    Requires a valid bearer token whose role may write here (#148, the F6 half
    of #41). Previously any valid token was accepted -- a viewer's included --
    and, because BENCHMARK_AGENT_AUTH_REQUIRED defaulted to False, on a default
    deployment no token was required at all.

    Returns the decoded payload so callers can bind on its claims. When the flag
    is OFF this returns {} without checking, preserving the open curl flow for
    trusted networks that opt out explicitly.
    """
    if not settings.BENCHMARK_AGENT_AUTH_REQUIRED:
        return {}
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise BadRequestError("Bearer token required", code="AGENT_AUTH_REQUIRED")
    token = auth_header.split(" ", 1)[1]
    from core.errors import UnauthorizedError
    from services.auth_service import decode_token

    try:
        payload = decode_token(token)
    except UnauthorizedError as exc:
        raise BadRequestError(str(exc), code="AGENT_AUTH_INVALID")
    role = str(payload.get("role") or "")
    if role not in _AGENT_WRITE_ROLES:
        raise BadRequestError(
            f"Token role '{role or 'none'}' may not write to agent endpoints",
            code="AGENT_AUTH_FORBIDDEN",
        )
    # bonnyr-f5 #186 r2: a human (operator/admin) token owed a password change
    # must not write here either -- this path skipped the gate entirely (a
    # must-change admin could create an agent). Agent tokens carry no User row,
    # and this endpoint is role-based by design, so only gate a token that
    # resolves to a REAL user: if that user owes a password change, refuse.
    if role != "agent":
        from core.errors import ForbiddenError
        from services.auth_service import enforce_password_change, token_user_state

        agent_user = token_user_state(token)
        # token_user_state's contract: the caller refuses on None -- fail CLOSED.
        # A non-agent role that resolves to no live User (deleted/disabled row, or
        # a signed token whose subject never existed) must be rejected here, not
        # waved through. Without this else the gate is skipped for exactly that
        # case (proven fail-open: a nonexistent user's admin JWT -> 201).
        if agent_user is None:
            raise BadRequestError(
                "Token does not resolve to an active user",
                code="AGENT_AUTH_INVALID",
            )
        try:
            enforce_password_change(request.url.path, agent_user)
        except ForbiddenError as exc:
            raise BadRequestError(str(exc), code="AGENT_AUTH_PASSWORD_CHANGE_REQUIRED")
    return payload


def _token_agent(payload: dict, db: Session) -> BenchmarkAgent | None:
    """The agent an agent-bound token (role=agent + agent_id) belongs to, or None.

    A bound token whose agent row is gone is refused, so deleting the agent
    revokes every token minted for it. Checks token_version for per-agent
    revocation and created_by for active minter offboarding.
    Returns None for human tokens and the claimless bootstrap token.
    """
    if payload.get("role") != "agent" or payload.get("agent_id") is None:
        return None
    try:
        token_agent_id = int(payload["agent_id"])
    except (TypeError, ValueError):
        raise BadRequestError("Token carries a non-numeric agent_id claim", code="AGENT_AUTH_INVALID")
    agent = db.query(BenchmarkAgent).filter(BenchmarkAgent.id == token_agent_id).first()
    if agent is None:
        raise BadRequestError("Token's agent is no longer registered", code="AGENT_AUTH_INVALID")

    # M1: Per-agent token revocation via token_version
    token_ver = payload.get("token_version")
    if token_ver is not None and token_ver != agent.token_version:
        raise BadRequestError("Agent token has been revoked", code="AGENT_AUTH_REVOKED")

    # M1: Tie to minting identity; offboarding minter invalidates the token
    created_by = payload.get("created_by")
    if created_by is not None:
        minter = db.query(User).filter(User.id == created_by).first()
        if not minter or not minter.is_active:
            raise BadRequestError("Agent token minter is no longer active", code="AGENT_AUTH_REVOKED")

    return agent


def _bind_agent_name(bound: BenchmarkAgent | None, agent_name: str | None) -> str | None:
    """Bind an agent-token write to its own agent name: refuse another agent's name, default to its own (foreign keys like target_id remain cluster-scoped)."""
    if bound is None:
        return agent_name
    if agent_name is not None and agent_name != bound.name:
        raise BadRequestError(f"Token is bound to agent '{bound.name}'", code="AGENT_AUTH_FORBIDDEN")
    return str(bound.name)


def _agent_exists(agent_id: int) -> bool:
    """True if a BenchmarkAgent row with this id exists. Fails closed on a DB error."""
    from database import get_db_context

    try:
        with get_db_context() as db:
            return db.query(BenchmarkAgent.id).filter(BenchmarkAgent.id == agent_id).first() is not None
    except Exception:
        return False


def _agent_token_active(agent_id: int, payload: dict) -> bool:
    """True if the agent exists, token_version matches, and minter is active."""
    if not _agent_exists(agent_id):
        return False
    token_ver = payload.get("token_version")
    created_by = payload.get("created_by")
    if token_ver is None and created_by is None:
        return True
    from database import get_db_context

    try:
        with get_db_context() as db:
            agent = db.query(BenchmarkAgent).filter(BenchmarkAgent.id == agent_id).first()
            if agent is None:
                return False
            if token_ver is not None and token_ver != agent.token_version:
                return False
            if created_by is not None:
                minter = db.query(User).filter(User.id == created_by).first()
                if not minter or not minter.is_active:
                    return False
            return True
    except Exception:
        return False


# ============================================================================
# Result Ingestion — called by aiperf CLI or user curl
# ============================================================================


@router.post("/api/benchmarks/results", response_model=BenchmarkResultPushResponse, status_code=201)
@handle_route_errors("ingest benchmark result")
def ingest_benchmark_result(request: Request, data: BenchmarkResultPush, db: Session = Depends(get_db)):
    """Receive a BenchmarkResult JSON push in Forge's canonical format.

    This is the primary data ingestion endpoint. The CLI sends the complete
    BenchmarkResult JSON after a run completes. We extract key fields for
    denormalization and store the full result as-is.
    """
    claims = _require_agent_bearer(request)
    bound = _token_agent(claims, db)
    result_data = data.model_dump()
    name = _bind_agent_name(bound, result_data.get("agent_name"))
    result_data["agent_name"] = _bootstrap_agent_name(claims, db, name)
    svc = BenchmarkService(db)
    run = svc.ingest_result(result_data)
    db.commit()
    return {
        "id": run.id,
        "run_id": run.id,
        "proxy": run.proxy,
        "model": run.model,
        "status": run.status,
        "target_id": run.target_id,
        "config_id": run.config_id,
        "proxy_deployment_id": run.proxy_deployment_id,
    }


@router.post("/api/benchmarks/results/aiperf", response_model=BenchmarkResultPushResponse, status_code=201)
@handle_route_errors("ingest raw aiperf result")
def ingest_aiperf_result(
    request: Request,
    raw: dict = Body(...),
    proxy: str = Query("nodeport"),
    model: str | None = Query(None),
    url: str | None = Query(None),
    agent_name: str | None = Query(None),
    run_label: str | None = Query(None),
    target_id: int | None = Query(None),
    config_id: int | None = Query(None),
    proxy_deployment_id: int | None = Query(None),
    dataset_name: str | None = Query(None),
    tags: str | None = Query(None, description="JSON object of run tags, e.g. the simulated model profile"),
    db: Session = Depends(get_db),
):
    """Ingest a raw aiperf profile_export_aiperf.json file directly.

    Users can push results with a single curl command:
        curl -X POST "https://forge/api/benchmarks/results/aiperf?proxy=nodeport&agent_name=my-agent" \\
          -H "Content-Type: application/json" \\
          -H "Authorization: Bearer <token>" \\
          -d @profile_export_aiperf.json

    The server detects the aiperf export format (has `benchmark_id`,
    `request_latency`, `request_throughput` keys) and transforms it into
    Forge's canonical schema before ingestion.

    Optional query params:
      proxy               — proxy type label (default: nodeport)
      model               — override model name (auto-detected from aiperf config if absent)
      url                 — base URL of the LLM endpoint
      agent_name          — associate with a registered agent
      run_label           — human-readable label
      target_id           — link to a BenchmarkTarget row
      config_id           — link to a BenchmarkConfig row
      proxy_deployment_id — link to a ProxyDeployment row
      dataset_name        — dataset label (stored in result_json)
      tags                — JSON object stored as the run's tags
    """
    claims = _require_agent_bearer(request)
    bound = _token_agent(claims, db)
    agent_name = _bootstrap_agent_name(claims, db, _bind_agent_name(bound, agent_name))
    svc = BenchmarkService(db)
    run = svc.ingest_aiperf_result(
        raw,
        proxy=proxy,
        model=model,
        url=url,
        agent_name=agent_name,
        run_label=run_label,
        target_id=target_id,
        config_id=config_id,
        proxy_deployment_id=proxy_deployment_id,
        dataset_name=dataset_name,
        tags=_parse_tags_param(tags),
    )
    db.commit()
    return {
        "id": run.id,
        "run_id": run.id,
        "proxy": run.proxy,
        "model": run.model,
        "status": run.status,
        "target_id": run.target_id,
        "config_id": run.config_id,
        "proxy_deployment_id": run.proxy_deployment_id,
    }


# ============================================================================
# Config Endpoints — saved RunConfig presets
# ============================================================================


def _parse_scope_id(raw: str | int | None, field: str) -> int | None:
    """Parse optional project_id / cluster_id query param accepting an int or 'all'."""
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw
    s = str(raw).strip()
    if not s or s.lower() == "all":
        return None
    try:
        return int(s)
    except ValueError as exc:
        raise BadRequestError(f"Invalid {field} {raw!r}; expected integer ID or 'all'", code="INVALID_QUERY_PARAM") from exc


@router.get(
    "/api/benchmarks/configs", response_model=list[BenchmarkConfigResponse], dependencies=[Depends(require_viewer)]
)
@handle_route_errors("list benchmark configs")
def list_benchmark_configs(
    tool: str | None = Query(None),
    project_id: str | None = Query(None, description="Project ID or 'all'"),
    cluster_id: str | None = Query(None, description="Cluster ID or 'all'"),
    db: Session = Depends(get_db),
):
    """List all saved benchmark configurations."""
    svc = BenchmarkService(db)
    return svc.list_configs(
        tool=tool,
        project_id=_parse_scope_id(project_id, "project_id"),
        cluster_id=_parse_scope_id(cluster_id, "cluster_id"),
    )


@router.get(
    "/api/benchmarks/configs/{config_id}",
    response_model=BenchmarkConfigResponse,
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("get benchmark config")
def get_benchmark_config(config_id: int, db: Session = Depends(get_db)):
    """Get a saved benchmark configuration by ID.

    The config_json field contains the full RunConfig JSON.
    Use it to build aiperf profile CLI commands.
    """
    svc = BenchmarkService(db)
    return svc.get_config(config_id)


@router.post(
    "/api/benchmarks/configs",
    response_model=BenchmarkConfigResponse,
    status_code=201,
    dependencies=[Depends(require_operator)],
)
@handle_route_errors("create benchmark config")
def create_benchmark_config(data: BenchmarkConfigCreate, db: Session = Depends(get_db)):
    """Create a new saved benchmark configuration."""
    svc = BenchmarkService(db)
    result = svc.create_config(data.model_dump())
    db.commit()
    return result


@router.put(
    "/api/benchmarks/configs/{config_id}",
    response_model=BenchmarkConfigResponse,
    dependencies=[Depends(require_operator)],
)
@handle_route_errors("update benchmark config")
def update_benchmark_config(config_id: int, data: BenchmarkConfigUpdate, db: Session = Depends(get_db)):
    """Update a saved benchmark configuration."""
    svc = BenchmarkService(db)
    result = svc.update_config(config_id, data.model_dump(exclude_unset=True))
    db.commit()
    return result


@router.delete("/api/benchmarks/configs/{config_id}", status_code=204, dependencies=[Depends(require_operator)])
@handle_route_errors("delete benchmark config")
def delete_benchmark_config(config_id: int, db: Session = Depends(get_db)):
    """Delete a saved benchmark configuration."""
    svc = BenchmarkService(db)
    svc.delete_config(config_id)
    db.commit()


# ============================================================================
# Run Endpoints
# ============================================================================


@router.get("/api/benchmarks/runs", response_model=BenchmarkRunListResponse, dependencies=[Depends(require_viewer)])
@handle_route_errors("list benchmark runs")
def list_benchmark_runs(
    proxy: str | None = Query(None),
    tool: str | None = Query(None),
    model: str | None = Query(None),
    status: str | None = Query(None),
    cluster_id: str | None = Query(None, description="Cluster ID or 'all'"),
    project_id: str | None = Query(None, description="Project ID or 'all'"),
    q: str | None = Query(None, max_length=200, description="Search run label, model or proxy"),
    sort: str = Query("created_at", description="Sort column; unknown values sort by created_at"),
    order: str = Query("desc", pattern="^(asc|desc)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """List benchmark runs with optional filters."""
    svc = BenchmarkService(db)
    runs, total = svc.list_runs(
        proxy=proxy,
        tool=tool,
        model=model,
        status=status,
        cluster_id=_parse_scope_id(cluster_id, "cluster_id"),
        project_id=_parse_scope_id(project_id, "project_id"),
        q=q,
        sort=sort,
        order=order,
        limit=limit,
        offset=offset,
    )
    return {"runs": runs, "total": total, "limit": limit, "offset": offset}


@router.get(
    "/api/benchmarks/runs/{run_id}", response_model=BenchmarkRunDetailResponse, dependencies=[Depends(require_viewer)]
)
@handle_route_errors("get benchmark run")
def get_benchmark_run(run_id: int, db: Session = Depends(get_db)):
    """Get a benchmark run by ID with full result JSON."""
    svc = BenchmarkService(db)
    return svc.get_run(run_id, with_details=True)


@router.post(
    "/api/benchmarks/runs",
    response_model=BenchmarkRunResponse,
    status_code=201,
    dependencies=[Depends(require_operator)],
)
@handle_route_errors("create benchmark run")
def create_benchmark_run(data: BenchmarkRunCreate, db: Session = Depends(get_db)):
    """Create a new benchmark run (typically triggered from UI to send to an agent)."""
    svc = BenchmarkService(db)
    payload = data.model_dump()
    if payload.get("agent_id"):
        agent = svc.get_agent(payload["agent_id"])
        cluster_id = None
        if payload.get("target_id"):
            tgt = BenchmarkTargetService(db).get_target(payload["target_id"])
            cluster_id = tgt.cluster_id
        _guard_non_cluster_agent_for_url(agent, payload["base_url"], cluster_id)
    elif is_cluster_private_or_internal_url(payload.get("base_url"), None):
        # Block implicit fallback to forge-local on .svc.cluster.local URLs
        raise AppError(
            code="FORGE_LOCAL_CLUSTER_URL_UNREACHABLE",
            message=(
                f"Cannot dispatch cluster-internal endpoint '{payload['base_url']}' without an In-Cluster Load Agent; "
                "deploy or select the cluster's In-Cluster Load Agent."
            ),
            status_code=422,
        )
    result = svc.create_run(payload)
    db.commit()
    return result


@router.post(
    "/api/benchmarks/runs/{run_id}/cancel",
    response_model=BenchmarkRunResponse,
    dependencies=[Depends(require_operator)],
)
@handle_route_errors("cancel benchmark run")
def cancel_benchmark_run(run_id: int, db: Session = Depends(get_db)):
    """Cancel a benchmark run.

    Standalone run: cancel it and stop its aiperf on the owning agent.
    Group child: cancel-the-whole-group — every non-terminal sibling is cancelled
    and the group is finalized CANCELLED. The cancel command goes to whichever
    agent is running the group's live child (which may be a different run id than
    the one passed), so the in-flight aiperf is actually stopped. We do NOT
    dispatch the next pending child — the sweep is being torn down.
    """
    svc = BenchmarkService(db)
    target = svc.get_run(run_id)
    group_id = target.run_group_id

    # Capture the live child BEFORE cancellation flips statuses, so we know which
    # agent's aiperf to terminate even when a pending (not the running) child was
    # the one cancelled.
    if group_id:
        running_child = svc.find_running_group_child(group_id)
        cancel_agent_id = running_child.agent_id if running_child else None
        cancel_run_id = running_child.id if running_child else None
    else:
        cancel_agent_id = target.agent_id
        cancel_run_id = run_id

    result = svc.cancel_run(run_id)
    db.commit()

    # Marking DB rows cancelled is not enough — the agent's aiperf process keeps
    # running (orphaned load). Tell the owning agent to terminate it. Best-effort:
    # a disconnected agent self-terminates on reconnect; a never-dispatched
    # (pending-only) run has nothing to kill.
    if cancel_agent_id and cancel_run_id:
        dispatch_to_agent(cancel_agent_id, {"type": "cancel", "run_id": cancel_run_id})
    return result


@router.delete("/api/benchmarks/runs/{run_id}", status_code=204, dependencies=[Depends(require_operator)])
@handle_route_errors("delete benchmark run")
def delete_benchmark_run(run_id: int, db: Session = Depends(get_db)):
    """Delete a benchmark run and its result data."""
    svc = BenchmarkService(db)
    svc.delete_run(run_id)
    db.commit()


@router.post(
    "/api/benchmarks/runs/{run_id}/baseline",
    response_model=BenchmarkRunResponse,
    dependencies=[Depends(require_operator)],
)
@handle_route_errors("set benchmark run baseline")
def set_benchmark_run_baseline(run_id: int, db: Session = Depends(get_db)):
    """Mark a completed run as the baseline for its (target, scenario/config) context.

    Clears any previous baseline in that same context — one baseline per context.
    """
    svc = BenchmarkService(db)
    result = svc.set_baseline(run_id)
    db.commit()
    return result


@router.delete(
    "/api/benchmarks/runs/{run_id}/baseline",
    response_model=BenchmarkRunResponse,
    dependencies=[Depends(require_operator)],
)
@handle_route_errors("unset benchmark run baseline")
def unset_benchmark_run_baseline(run_id: int, db: Session = Depends(get_db)):
    """Clear the baseline flag on a run."""
    svc = BenchmarkService(db)
    result = svc.unset_baseline(run_id)
    db.commit()
    return result


# ============================================================================
# Agent Endpoints — test client machine registration
# ============================================================================


@router.post("/api/benchmarks/agents", response_model=BenchmarkAgentResponse, status_code=201)
@handle_route_errors("register benchmark agent")
def register_benchmark_agent(request: Request, data: BenchmarkAgentRegister, db: Session = Depends(get_db)):
    """Register a test client agent.

    Called via curl or script. If an agent with the same name
    already exists, it updates its info and marks it as connected.
    """
    claims = _require_agent_bearer(request) or _optional_bearer_claims(request)
    # An agent-bound token may only re-register (upsert by name) its own agent.
    _bind_agent_name(_token_agent(claims, db), data.name)
    bootstrap = _is_bootstrap_token(claims)
    builtin_row = _is_builtin_agent(db.query(BenchmarkAgent).filter(BenchmarkAgent.name == data.name).first())
    if bootstrap:
        _check_bootstrap_register(db, data.name)
    elif builtin_row and settings.BENCHMARK_AGENT_AUTH_REQUIRED:
        # Only the bootstrap token may re-register the built-in agent. With agent
        # auth off every caller (the built-in agent included) is anonymous, so the
        # row is kept marked instead.
        raise ConflictError("benchmark_agent", f"Agent '{data.name}' is the built-in agent")
    payload = data.model_dump()
    payload["tags"] = _server_owned_builtin_tags(payload.get("tags"), builtin=bootstrap or builtin_row)
    svc = BenchmarkService(db)
    result = svc.register_agent(payload)
    db.commit()
    return result


def require_viewer_or_agent(request: Request, db: Session = Depends(get_db)):
    """FastAPI dependency: allow caller if it carries the agent bootstrap token, else require viewer."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
        if token:
            try:
                from services.auth_service import decode_token

                payload = decode_token(token)
                if _is_bootstrap_token(payload):
                    return payload
            except Exception:
                pass
    return require_viewer(get_current_user(request, db))


@router.get(
    "/api/benchmarks/agents",
    response_model=list[BenchmarkAgentResponse],
    dependencies=[Depends(require_viewer_or_agent)],
)
@handle_route_errors("list benchmark agents")
def list_benchmark_agents(
    project_id: str | None = Query(None, description="Project ID or 'all'"),
    cluster_id: str | None = Query(None, description="Cluster ID or 'all'"),
    db: Session = Depends(get_db),
):
    """List all registered test client agents."""
    svc = BenchmarkService(db)
    return svc.list_agents(
        project_id=_parse_scope_id(project_id, "project_id"),
        cluster_id=_parse_scope_id(cluster_id, "cluster_id"),
    )


@router.get(
    "/api/benchmarks/agents/{agent_id}",
    response_model=BenchmarkAgentResponse,
    dependencies=[Depends(require_viewer_or_agent)],
)
@handle_route_errors("get benchmark agent")
def get_benchmark_agent(agent_id: int, db: Session = Depends(get_db)):
    """Get a registered test client agent by ID."""
    svc = BenchmarkService(db)
    return svc.get_agent(agent_id)


@router.post("/api/benchmarks/agents/{agent_id}/token", response_model=BenchmarkAgentTokenResponse)
@handle_route_errors("mint benchmark agent token")
def mint_benchmark_agent_token(
    agent_id: int,
    request: Request,
    response: Response,
    expires_in_days: int = Query(365, ge=1, le=3650, description="Token lifetime in days (1-3650, default 365)"),
    db: Session = Depends(get_db),
):
    """Mint an agent-bound bearer token for a registered benchmark agent.

    External agents (awsbnkctl, customer hosts) register with an operator token,
    then need a token that carries the ``agent_id`` claim the agent WebSocket
    requires under BENCHMARK_AGENT_AUTH_REQUIRED. SSH-provisioned hosts get the
    same token written to /etc/forge/agent.env; this route hands it to agents
    Forge does not provision. Project-scoped agents need operator role plus
    project ownership; unscoped agents (project_id NULL, every self-registered
    agent) need admin. Each token records the minting user and agent token_version;
    calling rotate bumps the token_version and immediately revokes all prior tokens.
    """
    from services.auth_service import mint_agent_token

    svc = BenchmarkService(db)
    agent = svc.get_agent(agent_id)

    # Allow bootstrap agent token (e.g. forge-agent-runner supervisor in Docker Compose)
    auth_header = request.headers.get("Authorization", "")
    is_bootstrap_agent = False
    if auth_header.startswith("Bearer "):
        token_str = auth_header.split(" ", 1)[1]
        try:
            from services.auth_service import decode_token

            payload = decode_token(token_str)
            if payload.get("role") == "agent" and payload.get("sub") == "forge-builtin-agent":
                if not _is_builtin_agent(agent):
                    raise ForbiddenError("Bootstrap agent token may only mint tokens for the built-in agent")
                is_bootstrap_agent = True
        except ForbiddenError:
            raise
        except Exception:
            pass

    user = None
    if not is_bootstrap_agent:
        user = require_operator(get_current_user(request, db))
        if agent.project_id:
            _check_project_access(agent.project_id, user, db)
        elif effective_role(user) != "admin":
            raise ForbiddenError("Minting a token for an unscoped agent requires admin")

    token, expires_at = mint_agent_token(
        agent.id,
        expires_delta=timedelta(days=expires_in_days),
        created_by=user.id if user else None,
        token_version=agent.token_version,
    )
    response.headers["Cache-Control"] = "no-store"

    return BenchmarkAgentTokenResponse(
        agent_id=agent.id,
        agent_name=agent.name,
        token=token,
        expires_at=expires_at,
        cloud_credentials=None,
    )


@router.post("/api/benchmarks/agents/{agent_id}/token/rotate", response_model=BenchmarkAgentTokenResponse)
@handle_route_errors("rotate benchmark agent token")
def rotate_benchmark_agent_token(
    agent_id: int,
    response: Response,
    expires_in_days: int = Query(365, ge=1, le=3650, description="Token lifetime in days (1-3650, default 365)"),
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Rotate an agent's token: bumps token_version, revokes earlier tokens, and force-closes live WS."""
    from services.auth_service import mint_agent_token

    svc = BenchmarkService(db)
    agent = svc.get_agent(agent_id)
    if agent.project_id:
        _check_project_access(agent.project_id, user, db)
    elif effective_role(user) != "admin":
        raise ForbiddenError("Rotating a token for an unscoped agent requires admin")

    agent.token_version += 1
    db.commit()
    close_agent_connection(agent.id)

    token, expires_at = mint_agent_token(
        agent.id,
        expires_delta=timedelta(days=expires_in_days),
        created_by=user.id,
        token_version=agent.token_version,
    )
    response.headers["Cache-Control"] = "no-store"
    return BenchmarkAgentTokenResponse(agent_id=agent.id, agent_name=agent.name, token=token, expires_at=expires_at)


@router.delete("/api/benchmarks/agents/{agent_id}/token", status_code=204)
@handle_route_errors("revoke benchmark agent tokens")
def revoke_benchmark_agent_token(
    agent_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Revoke all tokens for an agent without deleting the agent: bumps token_version and drops live WS."""
    svc = BenchmarkService(db)
    agent = svc.get_agent(agent_id)
    if agent.project_id:
        _check_project_access(agent.project_id, user, db)
    elif effective_role(user) != "admin":
        raise ForbiddenError("Revoking tokens for an unscoped agent requires admin")

    agent.token_version += 1
    db.commit()
    close_agent_connection(agent.id)


@router.post("/api/benchmarks/agents/{agent_id}/check", response_model=BenchmarkAgentCheckResponse)
@handle_route_errors("check benchmark agent connection")
def check_benchmark_agent_connection(
    agent_id: int,
    user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    """Check live connection status and network reachability for an agent."""
    svc = BenchmarkService(db)
    agent = svc.get_agent(agent_id)
    ws_connected = _is_agent_ws_connected(agent.id)

    # Viewers get a strictly read-only status probe without mutating DB rows
    can_mutate = getattr(user, "role", None) != "viewer"
    if can_mutate:
        if ws_connected and agent.status == BenchmarkAgentStatus.DISCONNECTED:
            agent = svc.update_agent_status(agent.id, BenchmarkAgentStatus.CONNECTED)
        elif not ws_connected and agent.status in (BenchmarkAgentStatus.CONNECTED, BenchmarkAgentStatus.RUNNING):
            agent = svc.update_agent_status(agent.id, BenchmarkAgentStatus.DISCONNECTED)

    tags = agent.tags if isinstance(agent.tags, dict) else {}
    is_ssh_managed = (
        bool(getattr(agent, "managed", False))
        and getattr(agent, "provision_status", None) != "self_managed"
        and bool(getattr(agent, "ssh_credential_id", None))
        and tags.get("agent_mode") != "outbound"
        and tags.get("managed_by") not in ("awsbnkctl", "azrbnkctl", "gkebnkctl")
        and not agent.name.lower().startswith(("awsbnkctl", "azrbnkctl", "gkebnkctl"))
    )

    ip = agent.ip_address or agent.host_ip
    host_reachable: bool | None = None
    if is_ssh_managed and ip and not ws_connected:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1.5)
            port = getattr(agent, "ssh_port", None) or 22
            res = sock.connect_ex((ip, port))
            # 0 = connection succeeded, 111 = ECONNREFUSED (port closed but IP responds)
            host_reachable = res in (0, 111)
            sock.close()
        except Exception:
            host_reachable = False
    elif ws_connected:
        host_reachable = True

    if ws_connected:
        msg = "Agent WebSocket connection is active."
    elif not is_ssh_managed:
        msg = "Self-managed agent is disconnected. Start the agent daemon on the host to connect to Forge."
    else:
        msg = "Agent is disconnected. Start the agent daemon on the host to connect to Forge."

    return BenchmarkAgentCheckResponse(
        agent_id=agent.id,
        name=agent.name,
        status=agent.status,
        ws_connected=ws_connected,
        ip_address=ip,
        host_reachable=host_reachable,
        last_heartbeat=agent.last_heartbeat,
        message=msg,
    )


@router.post("/api/benchmarks/agents/{agent_id}/connect", response_model=BenchmarkAgentConnectResponse)
@handle_route_errors("connect benchmark agent")
def connect_benchmark_agent(
    agent_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Attempt to trigger or start the benchmark agent daemon on the remote host."""
    svc = BenchmarkService(db)
    agent = svc.get_agent(agent_id)
    proj_id = getattr(agent, "project_id", None)
    if isinstance(proj_id, int):
        _check_project_access(proj_id, user, db)
    elif proj_id is None and isinstance(getattr(user, "role", None), str) and effective_role(user) != "admin":
        raise ForbiddenError("Connecting an unscoped agent requires admin")
    ws_connected = _is_agent_ws_connected(agent.id)

    # 1. Already connected via WebSocket
    if ws_connected:
        if agent.status == BenchmarkAgentStatus.DISCONNECTED:
            svc.update_agent_status(agent.id, BenchmarkAgentStatus.CONNECTED)
        return BenchmarkAgentConnectResponse(
            agent_id=agent.id,
            name=agent.name,
            status=BenchmarkAgentStatus.CONNECTED,
            success=True,
            method="websocket",
            message="Agent is already connected and active via WebSocket.",
        )

    # 2. CLI-managed outbound agent (*bnkctl: awsbnkctl, azrbnkctl, gkebnkctl)
    tags = agent.tags if isinstance(agent.tags, dict) else {}
    managed_by = str(tags.get("managed_by") or "").lower()
    cli_attr = str(tags.get("cli") or "").lower()

    cli_tool = None
    for tool in ("awsbnkctl", "azrbnkctl", "gkebnkctl"):
        if managed_by == tool or cli_attr == tool or agent.name.lower().startswith(tool):
            cli_tool = tool
            break

    if cli_tool:
        return BenchmarkAgentConnectResponse(
            agent_id=agent.id,
            name=agent.name,
            status=BenchmarkAgentStatus.DISCONNECTED
            if hasattr(BenchmarkAgentStatus, "DISCONNECTED")
            else "disconnected",
            success=False,
            method=cli_tool,
            error=f"Agent is managed by {cli_tool} and must connect outbound to Forge via WebSocket.",
            message=f"{cli_tool} benchmark daemon must be started via {cli_tool} CLI or host service.",
        )

    # 3. Persistent runner container on Forge host (forge-local / builtin runner)
    is_local_runner = agent.name == "forge-local" or bool(tags.get("_forge_builtin"))
    if is_local_runner:
        restarted = False
        import urllib.request

        raw_proxy = (
            str(getattr(settings, "DOCKER_PROXY_URL", "") or os.environ.get("DOCKER_PROXY_URL") or os.environ.get("DOCKER_HOST") or "")
            .strip()
            .rstrip("/")
        )
        if raw_proxy.startswith("tcp://"):
            raw_proxy = "http://" + raw_proxy[len("tcp://"):]
        proxy_candidates: list[str] = []
        for cand in (raw_proxy, "http://docker-socket-proxy:2375"):
            if cand and cand.startswith(("http://", "https://")) and cand not in proxy_candidates:
                proxy_candidates.append(cand)

        for proxy_base in proxy_candidates:
            try:
                req = urllib.request.Request(
                    f"{proxy_base}/containers/bnk-forge-agent/restart",
                    data=b"",
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=4) as resp:
                    if resp.status in (200, 204):
                        restarted = True
                        break
            except Exception:
                continue

        if restarted:
            import time

            for _ in range(5):
                time.sleep(0.6)
                if _is_agent_ws_connected(agent.id):
                    svc.update_agent_status(agent.id, BenchmarkAgentStatus.CONNECTED)
                    return BenchmarkAgentConnectResponse(
                        agent_id=agent.id,
                        name=agent.name,
                        status=BenchmarkAgentStatus.CONNECTED,
                        success=True,
                        method="agent-runner",
                        message="Agent connected to Forge WebSocket via persistent runner daemon.",
                    )

            return BenchmarkAgentConnectResponse(
                agent_id=agent.id,
                name=agent.name,
                status="connecting",
                success=True,
                method="agent-runner",
                message="Agent daemon connection initiated. Establishing WebSocket connection.",
            )

    # 3. SSH-capable host — ONLY use the explicitly bound ssh_credential_id (never guess global credentials)
    from models.ssh_credential import SSHCredential
    from services.bare_metal.ssh_provision import build_ssh_session_from_credential
    from services.benchmark_agent_provision_service import build_safe_nohup_agent_cmd

    cred = None
    cred_id = getattr(agent, "ssh_credential_id", None)
    if cred_id:
        cred = db.query(SSHCredential).filter_by(id=cred_id).first()

    if cred:
        target_host = (
            agent.host_ip
            or (agent.ip_address if agent.ip_address not in ("127.0.0.1", "localhost") else None)
            or cred.host
        )
        target_port = agent.ssh_port or cred.port or 22
        jumphost_chain = getattr(agent, "jumphost_chain", None)

        try:
            with build_ssh_session_from_credential(db, cred.id, target_host, target_port, jumphost_chain) as ssh:
                # 1. Try systemctl restart forge-agent
                res = ssh.execute(
                    "sudo systemctl restart forge-agent || sudo systemctl start forge-agent 2>&1", timeout=15
                )
                if res.exit_code == 0:
                    import time

                    time.sleep(1.0)
                    now_connected = _is_agent_ws_connected(agent.id)
                    if now_connected:
                        svc.update_agent_status(agent.id, BenchmarkAgentStatus.CONNECTED)
                    return BenchmarkAgentConnectResponse(
                        agent_id=agent.id,
                        name=agent.name,
                        status=BenchmarkAgentStatus.CONNECTED if now_connected else "connecting",
                        success=True,
                        method="ssh",
                        message=(
                            "Agent daemon service restarted via SSH and connected!"
                            if now_connected
                            else "Agent daemon service restarted via SSH. Waiting for WebSocket connection."
                        ),
                    )

                # 2. Shell-safe nohup fallback (parses /etc/forge/agent.env in Python without xargs)
                nohup_cmd = f"test -f /opt/forge/forge_agent.py && {build_safe_nohup_agent_cmd()} echo ok"
                res2 = ssh.execute(nohup_cmd, timeout=15)
                if res2.exit_code == 0 and "ok" in res2.stdout:
                    import time

                    time.sleep(1.0)
                    now_connected = _is_agent_ws_connected(agent.id)
                    if now_connected:
                        svc.update_agent_status(agent.id, BenchmarkAgentStatus.CONNECTED)
                    return BenchmarkAgentConnectResponse(
                        agent_id=agent.id,
                        name=agent.name,
                        status=BenchmarkAgentStatus.CONNECTED if now_connected else "connecting",
                        success=True,
                        method="ssh",
                        message=(
                            "Agent process started via SSH and connected!"
                            if now_connected
                            else "Agent process launched via nohup over SSH. Waiting for WebSocket connection."
                        ),
                    )

                return BenchmarkAgentConnectResponse(
                    agent_id=agent.id,
                    name=agent.name,
                    status="failed",
                    success=False,
                    method="ssh",
                    error=f"SSH command failed (exit {res.exit_code}): {res.stderr or res.stdout}".strip(),
                    message="Host reached via SSH, but daemon service could not be started.",
                )
        except Exception as exc:
            err_msg = str(exc)
            logger.warning("Agent %d SSH connect failed: %s", agent.id, err_msg)
            return BenchmarkAgentConnectResponse(
                agent_id=agent.id,
                name=agent.name,
                status="failed",
                success=False,
                method="ssh",
                error=f"SSH to {target_host}:{target_port} failed: {err_msg}",
                message=(
                    f"Could not connect to host over SSH ({err_msg}). "
                    "If the host is in a private cloud VPC, run the command on your workstation."
                ),
            )

    return BenchmarkAgentConnectResponse(
        agent_id=agent.id,
        name=agent.name,
        status="unsupported",
        success=False,
        method="none",
        error="No SSH credentials configured in Forge for this agent host.",
        message="No SSH credentials found to run commands remotely on this host. Run the command below manually on the host.",
    )


@router.patch("/api/benchmarks/agents/{agent_id}", response_model=BenchmarkAgentResponse)
@handle_route_errors("update benchmark agent")
def update_benchmark_agent(
    agent_id: int,
    body: BenchmarkAgentUpdate,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Update a benchmark agent's settings (name, projects, tags, capabilities).

    Mutation route: requires operator role and, for project-scoped (managed)
    agents, project ownership.
    """
    svc = BenchmarkService(db)
    agent = svc.get_agent(agent_id)
    if agent.project_id:
        _check_project_access(agent.project_id, user, db)
    if body.project_id is not None and body.project_id != agent.project_id:
        _check_project_access(body.project_id, user, db)

    updated = svc.update_agent(agent_id, body.model_dump(exclude_unset=True))
    db.commit()
    db.refresh(updated)
    return updated


@router.delete("/api/benchmarks/agents/{agent_id}", status_code=204)
@handle_route_errors("deregister benchmark agent")
def delete_benchmark_agent(
    agent_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Deregister a test client agent.

    Mutation route: requires operator role and, for project-scoped (managed)
    agents, project ownership — same pattern as delete_agent_host. Global /
    self-registered agents (project_id NULL) have no owner, so admin role
    is required (matching the mint gate).
    """
    svc = BenchmarkService(db)
    agent = svc.get_agent(agent_id)
    if agent.project_id:
        _check_project_access(agent.project_id, user, db)
    elif effective_role(user) != "admin":
        raise ForbiddenError("Deleting an unscoped agent requires admin")
    svc.delete_agent(agent_id)
    db.commit()
    close_agent_connection(agent_id)


# ============================================================================
# Forge-managed remote benchmark agent hosts (Slice 1) — SSH-host registration
#
# RBAC decision: mirrors other project-scoped mutation routes.
#   - POST / DELETE: require_operator + project ownership check
#     (same pattern as bare_metal_deployments, discovery routes).
#   - GET list / GET detail: require_viewer (read-only, viewer can see).
#   The project ownership check is inlined here since project_id lives in
#   the request body (POST) or on the host row (DELETE), not in the path.
# ============================================================================


def derive_forge_external_url(request: Request | None) -> str | None:
    """Derive a non-loopback Forge base URL from incoming Request Origin / X-Forwarded-* / Host headers."""
    if request is None:
        return None

    def _valid_external_base(raw_url: str) -> str | None:
        try:
            parsed = urlparse(raw_url)
        except Exception:
            return None
        if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
            return None
        host_lower = parsed.hostname.lower()
        if host_lower in ("localhost", "testserver", "0.0.0.0", "::1"):
            return None
        try:
            ip = ipaddress.ip_address(host_lower)
            if ip.is_loopback or ip.is_unspecified:
                return None
        except ValueError:
            pass
        return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")

    origin = str(request.headers.get("origin") or "").strip()
    if origin:
        from_origin = _valid_external_base(origin)
        if from_origin:
            return from_origin

    proto = str(request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",", 1)[0].strip().lower()
    if proto not in ("http", "https"):
        proto = "https"
    fwd_host = str(request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc or "").split(",", 1)[0].strip()
    if not fwd_host:
        return None
    return _valid_external_base(f"{proto}://{fwd_host}")


def _check_project_access(project_id: int, user: User, db: Session) -> Project:
    """Raise NotFoundError/ForbiddenError if the user cannot mutate the project."""
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise NotFoundError("project", project_id)
    if effective_role(user) == "admin":
        return project
    if getattr(project, "is_protected", False):
        raise ForbiddenError("Protected flagship workspace — Platform Admin required")
    if project.user_id is not None and project.user_id != user.id:
        raise ForbiddenError(
            f"Project '{project.name}' belongs to another user — select a workspace you own or ask a Platform Admin"
        )
    if project.user_id is not None:
        check_project_mutable(user, project)
    return project


def _check_benchmark_cluster_mutable(cluster_id: int, user: User, db: Session) -> None:
    """Enforce cluster mutability for benchmark target & proxy deployments."""
    cluster = db.query(KubernetesCluster).filter(KubernetesCluster.id == cluster_id).first()
    if not cluster:
        raise NotFoundError("cluster", cluster_id)
    check_cluster_mutable(user, cluster, db)


@router.post("/api/benchmarks/agent-hosts", response_model=BenchmarkAgentHostResponse, status_code=201)
@handle_route_errors("create benchmark agent host")
def create_agent_host(
    data: BenchmarkAgentHostCreate,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Register a remote server as a Forge-managed benchmark agent host.

    Creates a BenchmarkAgent row with managed=True and provision_status='unprovisioned'.
    SSH provisioning (install forge_agent.py + deps) is handled in a later slice.
    """
    _check_project_access(data.project_id, user, db)

    # Uniqueness: BenchmarkAgent.name has a unique constraint
    existing = db.query(BenchmarkAgent).filter_by(name=data.name).first()
    if existing:
        raise BadRequestError(f"Agent host with name '{data.name}' already exists", code="AGENT_HOST_EXISTS")

    agent_type = getattr(data, "agent_type", None) or "aiperf"
    heartbeat = getattr(data, "heartbeat_interval", None) or 15
    setup_mode = getattr(data, "setup_mode", None) or "systemd"

    capabilities = dict(data.capabilities or {})
    capabilities.setdefault("engines", [agent_type])
    capabilities.setdefault("heartbeat_interval", heartbeat)

    tags = dict(data.tags or {})
    tags.setdefault("type", agent_type)
    tags.setdefault("setup", setup_mode)
    tags.setdefault("heartbeat", f"{heartbeat}s")

    primary_proj = db.query(Project).filter(Project.id == data.project_id).first()
    if data.infra:
        tags["infra"] = data.infra
    elif primary_proj and primary_proj.cloud_provider:
        tags.setdefault("cloud", primary_proj.cloud_provider)

    connected_names: list[str] = []
    if primary_proj:
        connected_names.append(primary_proj.name)
    if data.connected_project_ids:
        for cpid in data.connected_project_ids:
            if cpid != data.project_id:
                p = db.query(Project).filter(Project.id == cpid).first()
                if p and p.name not in connected_names:
                    connected_names.append(p.name)
    if connected_names:
        tags["connected_projects"] = connected_names

    agent_mode = getattr(data, "agent_mode", None)
    if agent_mode == "outbound":
        is_outbound = True
    elif agent_mode == "ssh":
        is_outbound = False
    else:
        is_outbound = bool(agent_type == "cloud-jumphost" or not data.ssh_credential_id)

    tags["agent_mode"] = "outbound" if is_outbound else "ssh"

    agent = BenchmarkAgent(
        name=data.name,
        managed=not is_outbound,
        project_id=data.project_id,
        host_ip=data.host_ip,
        ip_address=data.host_ip,
        hostname=data.name,
        ssh_credential_id=data.ssh_credential_id,
        ssh_port=data.ssh_port,
        jumphost_chain=data.jumphost_chain,
        capabilities=capabilities,
        tags=tags,
        provision_status="self_managed" if is_outbound else "unprovisioned",
        provision_message="Self-managed outbound agent awaiting WebSocket connection" if is_outbound else None,
    )
    db.add(agent)
    db.commit()
    db.refresh(agent)
    return agent


@router.get(
    "/api/benchmarks/agent-hosts",
    response_model=list[BenchmarkAgentHostResponse],
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("list benchmark agent hosts")
def list_agent_hosts(
    project_id: int | None = Query(None, description="Filter by project. Required for non-admin users."),
    db: Session = Depends(get_db),
):
    """List Forge-managed or registered remote benchmark agent hosts, filtered by project."""
    query = db.query(BenchmarkAgent).filter(
        (BenchmarkAgent.managed.is_(True))
        | (BenchmarkAgent.provision_status == "self_managed")
        | (BenchmarkAgent.project_id.isnot(None))
    )
    if project_id is not None:
        query = query.filter(BenchmarkAgent.project_id == project_id)
    return query.order_by(BenchmarkAgent.created_at.desc()).all()


@router.get(
    "/api/benchmarks/agent-hosts/{host_id}",
    response_model=BenchmarkAgentHostResponse,
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("get benchmark agent host")
def get_agent_host(host_id: int, db: Session = Depends(get_db)):
    """Get a Forge-managed remote benchmark agent host by ID."""
    agent = (
        db.query(BenchmarkAgent)
        .filter(
            BenchmarkAgent.id == host_id,
            (BenchmarkAgent.managed.is_(True))
            | (BenchmarkAgent.provision_status == "self_managed")
            | (BenchmarkAgent.project_id.isnot(None)),
        )
        .first()
    )
    if not agent:
        raise NotFoundError("agent host", host_id)
    return agent


@router.delete("/api/benchmarks/agent-hosts/{host_id}", status_code=204)
@handle_route_errors("delete benchmark agent host")
def delete_agent_host(
    host_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Remove a Forge-managed remote benchmark agent host registration.

    Best-effort SSH cleanup is dispatched to Celery (never opened in the request
    thread) so an unreachable host can't stall the HTTP DELETE. The row is
    deleted immediately; the async task disables the forge-agent service.
    """
    agent = (
        db.query(BenchmarkAgent)
        .filter(
            BenchmarkAgent.id == host_id,
            (BenchmarkAgent.managed.is_(True))
            | (BenchmarkAgent.provision_status == "self_managed")
            | (BenchmarkAgent.project_id.isnot(None)),
        )
        .first()
    )
    if not agent:
        raise NotFoundError("agent host", host_id)
    if agent.project_id:
        _check_project_access(agent.project_id, user, db)

    # Capture connection params before the row is gone, then dispatch the
    # best-effort service teardown to Celery so a dead host never blocks delete.
    needs_cleanup = bool(agent.provision_status == "provisioned" and agent.host_ip and agent.ssh_credential_id)
    cleanup_args = (
        (agent.ssh_credential_id, agent.host_ip, agent.ssh_port, agent.jumphost_chain) if needs_cleanup else None
    )

    db.delete(agent)
    db.commit()
    close_agent_connection(host_id)

    if cleanup_args is not None:
        from tasks.benchmark_agent_tasks import cleanup_benchmark_agent_host

        cleanup_benchmark_agent_host.delay(*cleanup_args)
        logger.info("Dispatched forge-agent cleanup for removed host %d (%s)", host_id, cleanup_args[1])


@router.post(
    "/api/benchmarks/agent-hosts/{host_id}/scan",
    response_model=AgentHostScanResponse,
    status_code=202,
)
@handle_route_errors("scan benchmark agent host")
def scan_agent_host(
    host_id: int,
    data: AgentHostScanRequest | None = None,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Dispatch an SSH suitability scan for a Forge-managed benchmark agent host.

    Returns 202 Accepted immediately. The Celery task:
      1. SSH-connects to the host.
      2. Probes OS / CPU / memory / tool presence.
      3. Tests network reachability to the project's BenchmarkTargets.
      4. Writes a 'readiness' JSON + provision_status back to the DB row.

    Poll GET /api/benchmarks/agent-hosts/{id} for results.
    """
    agent = db.query(BenchmarkAgent).filter(BenchmarkAgent.id == host_id).first()
    if not agent:
        raise NotFoundError("agent host", host_id)
    if agent.project_id:
        _check_project_access(agent.project_id, user, db)

    tags = agent.tags if isinstance(agent.tags, dict) else {}
    is_outbound = (
        agent.provision_status == "self_managed"
        or tags.get("agent_mode") == "outbound"
        or tags.get("managed_by") in ("awsbnkctl", "azrbnkctl", "gkebnkctl")
    )
    if is_outbound:
        raise BadRequestError(
            f"Agent host '{agent.name}' is an outbound self-managed agent and cannot be scanned via SSH",
            code="AGENT_NOT_SSH_MANAGED",
        )
    if not agent.managed or not agent.ssh_credential_id:
        raise NotFoundError("agent host", host_id)

    target_ids = data.target_ids if data else None

    from tasks.benchmark_agent_tasks import scan_benchmark_agent_host

    task = scan_benchmark_agent_host.delay(host_id, target_ids)

    return AgentHostScanResponse(
        host_id=host_id,
        message="SSH scan dispatched — poll GET /api/benchmarks/agent-hosts/{id} for readiness",
        celery_task_id=task.id,
    )


@router.post(
    "/api/benchmarks/agent-hosts/{host_id}/provision",
    response_model=AgentHostProvisionResponse,
    status_code=202,
)
@handle_route_errors("provision benchmark agent host")
def provision_agent_host(
    host_id: int,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Dispatch SSH provisioning for a Forge-managed benchmark agent host.

    Returns 202 Accepted immediately. The Celery task:
      1. Waits for SSH availability.
      2. Installs build-essential, python3 venv, aiperf, websockets, requests.
      3. Uploads forge_agent.py to /opt/forge/forge_agent.py.
      4. Mints a 365-day per-agent JWT token.
      5. Writes /etc/forge/agent.env (EnvironmentFile, mode 600).
      6. Installs and starts the forge-agent.service systemd unit
         (falls back to nohup when systemctl is absent).

    Prerequisite: FORGE_EXTERNAL_URL must be set in Forge's config — it is the
    address the remote host uses to dial back to Forge. The host must already
    have Python 3.10+ available.

    Poll GET /api/benchmarks/agent-hosts/{id} for provision_status / provision_message.
    """
    agent = db.query(BenchmarkAgent).filter(BenchmarkAgent.id == host_id).first()
    if not agent:
        raise NotFoundError("agent host", host_id)
    if agent.project_id:
        _check_project_access(agent.project_id, user, db)

    tags = agent.tags if isinstance(agent.tags, dict) else {}
    is_outbound = (
        agent.provision_status == "self_managed"
        or tags.get("agent_mode") == "outbound"
        or tags.get("managed_by") in ("awsbnkctl", "azrbnkctl", "gkebnkctl")
    )
    if is_outbound:
        raise BadRequestError(
            f"Agent host '{agent.name}' is an outbound self-managed agent and cannot be provisioned via SSH",
            code="AGENT_NOT_SSH_MANAGED",
        )
    if not agent.managed or not agent.ssh_credential_id:
        raise NotFoundError("agent host", host_id)

    if not settings.FORGE_EXTERNAL_URL:
        derived_url = derive_forge_external_url(request)
        if derived_url:
            agent.tags = {**tags, "_derived_forge_url": derived_url}
            db.commit()

    from tasks.benchmark_agent_tasks import provision_benchmark_agent_host

    task = provision_benchmark_agent_host.delay(host_id)

    return AgentHostProvisionResponse(
        host_id=host_id,
        message="SSH provisioning dispatched — poll GET /api/benchmarks/agent-hosts/{id} for progress",
        celery_task_id=task.id,
    )


# ============================================================================
# Agent Host Candidates (Slice 5) — project-sourced host/jumphost picker
# ============================================================================


@router.get(
    "/api/benchmarks/agent-host-candidates",
    response_model=AgentHostCandidatesResponse,
)
@handle_route_errors("list agent host candidates")
def list_agent_host_candidates(
    project_id: int = Query(..., description="Project to gather candidates for"),
    user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    """Aggregate host/jumphost candidates from Forge-tracked resources.

    Returns bare-metal hosts, cluster bastions, global SSH credentials,
    and AWS deployment jumphosts for the given project. Each candidate
    carries enough info to pre-fill the RegisterRemoteHostDialog form.
    """
    _check_project_access(project_id, user, db)
    from services.agent_host_candidates_service import AgentHostCandidatesService

    candidates = AgentHostCandidatesService(db).list_candidates(project_id)
    return AgentHostCandidatesResponse(candidates=candidates, project_id=project_id)


@router.post(
    "/api/benchmarks/agent-host-candidates/import-aws-jumphost",
    response_model=dict,
    status_code=201,
)
@handle_route_errors("import AWS jumphost credential")
def import_aws_jumphost(
    data: ImportAwsJumphostRequest,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Import an AWS deployment's jumphost/bastion as an SSHCredential.

    Reads the durable PEM written by infrastructure_access_service + the
    bastion address from jumphost_ssh_command, and creates (or returns an
    existing) SSHCredential so the host can be registered.

    Returns: {"ssh_credential_id": <id>}
    """
    _check_project_access(data.project_id, user, db)
    from services.agent_host_candidates_service import AgentHostCandidatesService

    cred_id = AgentHostCandidatesService(db).import_aws_jumphost(data.project_id, data.module_id)
    db.commit()
    return {"ssh_credential_id": cred_id}


# ============================================================================
# Comparison & Summary
# ============================================================================


@router.post("/api/benchmarks/compare", response_model=BenchmarkCompareResponse, dependencies=[Depends(require_viewer)])
@handle_route_errors("compare benchmark runs")
def compare_benchmark_runs(data: BenchmarkCompareRequest, db: Session = Depends(get_db)):
    """Compare multiple benchmark runs side-by-side (proxy comparison)."""
    svc = BenchmarkService(db)
    return svc.compare_runs(data.run_ids)


@router.get("/api/benchmarks/summary", response_model=BenchmarkSummaryResponse, dependencies=[Depends(require_viewer)])
@handle_route_errors("get benchmark summary")
def get_benchmark_summary(
    cluster_id: str | None = Query(None, description="Cluster ID or 'all'"),
    project_id: str | None = Query(None, description="Project ID or 'all'"),
    db: Session = Depends(get_db),
):
    """Get dashboard summary of benchmark activity."""
    svc = BenchmarkService(db)
    return svc.get_summary(
        cluster_id=_parse_scope_id(cluster_id, "cluster_id"),
        project_id=_parse_scope_id(project_id, "project_id"),
    )


@router.get("/api/benchmarks/trends", response_model=BenchmarkTrendsResponse, dependencies=[Depends(require_viewer)])
@handle_route_errors("get benchmark trends")
def get_benchmark_trends(
    target_id: int | None = Query(None),
    proxy: str | None = Query(None),
    scenario_key: str | None = Query(None),
    config_id: int | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """Time-ordered completed-run metrics for a target/proxy/scenario/config context,
    with the current baseline (if any) always included."""
    svc = BenchmarkService(db)
    return svc.get_trends(target_id=target_id, proxy=proxy, scenario_key=scenario_key, config_id=config_id, limit=limit)


# ============================================================================
# Benchmark Target Endpoints (Phase 4b)
# ============================================================================


@router.get(
    "/api/benchmarks/targets", response_model=BenchmarkTargetListResponse, dependencies=[Depends(require_viewer)]
)
@handle_route_errors("list benchmark targets")
def list_benchmark_targets(
    status: str | None = Query(None),
    cluster_id: str | None = Query(None, description="Cluster ID or 'all'"),
    project_id: str | None = Query(None, description="Project ID or 'all'"),
    name: str | None = Query(None, description="Exact match filter by target name"),
    db: Session = Depends(get_db),
):
    """List all benchmark targets."""
    svc = BenchmarkTargetService(db)
    targets, total = svc.list_targets(
        status=status,
        cluster_id=_parse_scope_id(cluster_id, "cluster_id"),
        project_id=_parse_scope_id(project_id, "project_id"),
        name=name,
    )
    return {"targets": targets, "total": total}


@router.get(
    "/api/benchmarks/targets/{target_id}",
    response_model=BenchmarkTargetDetailResponse,
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("get benchmark target")
def get_benchmark_target(target_id: int, db: Session = Depends(get_db)):
    """Get a benchmark target by ID with proxy deployments."""
    svc = BenchmarkTargetService(db)
    return svc.get_target(target_id, with_details=True)


@router.post(
    "/api/benchmarks/targets",
    response_model=BenchmarkTargetResponse,
    status_code=201,
)
@handle_route_errors("create benchmark target")
def create_benchmark_target(
    data: BenchmarkTargetCreate,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Create a new benchmark target."""
    _check_benchmark_cluster_mutable(data.cluster_id, user, db)
    svc = BenchmarkTargetService(db)
    result = svc.create_target(data.model_dump())
    db.commit()
    return result


@router.put(
    "/api/benchmarks/targets/{target_id}",
    response_model=BenchmarkTargetResponse,
)
@handle_route_errors("update benchmark target")
def update_benchmark_target(
    target_id: int,
    data: BenchmarkTargetUpdate,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Update a benchmark target."""
    svc = BenchmarkTargetService(db)
    existing = svc.get_target(target_id)
    _check_benchmark_cluster_mutable(existing.cluster_id, user, db)
    updates = data.model_dump(exclude_unset=True)
    if "cluster_id" in updates and updates["cluster_id"] is not None and updates["cluster_id"] != existing.cluster_id:
        _check_benchmark_cluster_mutable(updates["cluster_id"], user, db)
    result = svc.update_target(target_id, updates)
    db.commit()
    return result


@router.delete("/api/benchmarks/targets/{target_id}", status_code=204)
@handle_route_errors("delete benchmark target")
def delete_benchmark_target(
    target_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Delete a benchmark target (cascades to proxy deployments)."""
    svc = BenchmarkTargetService(db)
    existing = svc.get_target(target_id)
    _check_benchmark_cluster_mutable(existing.cluster_id, user, db)
    svc.delete_target(target_id)
    db.commit()


_target_check_waiters: dict[str, tuple[threading.Event, dict]] = {}
_target_check_lock = threading.Lock()
_TARGET_CHECK_RELAY_PREFIX = "bnk-forge:ws-relay:target-check:"
_ACTIVE_AGENT_STATUSES: tuple[str, ...] = (BenchmarkAgentStatus.CONNECTED, BenchmarkAgentStatus.RUNNING)


def _agent_cluster_id(agent: BenchmarkAgent | None) -> int | None:
    if not agent:
        return None
    cid = getattr(agent, "cluster_id", None)
    if isinstance(cid, int):
        return cid
    tags = agent.tags if isinstance(agent.tags, dict) else {}
    raw = tags.get("cluster_id")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return None


def _is_forge_local_agent(agent: BenchmarkAgent | None) -> bool:
    if not agent:
        return False
    if _is_builtin_agent(agent):
        return True
    tags = agent.tags if isinstance(agent.tags, dict) else {}
    return bool(not agent.managed and (agent.name == "forge-local" or tags.get("builtin") is True))


def _guard_non_cluster_agent_for_url(agent: BenchmarkAgent, url: str, cluster_id: int | None) -> None:
    """Reject routing cluster-internal DNS (.svc.cluster.local) or private cluster VIPs to forge-local."""
    if _is_forge_local_agent(agent) and _agent_cluster_id(agent) is None and is_cluster_private_or_internal_url(url, cluster_id):
        raise AppError(
            code="FORGE_LOCAL_CLUSTER_URL_UNREACHABLE",
            message=(
                f"Cannot dispatch cluster-internal endpoint '{url}' to built-in '{agent.name}' agent; "
                "deploy or select the cluster's In-Cluster Load Agent."
            ),
            status_code=422,
        )


def _select_online_agent_for_target(
    bench_svc: BenchmarkService,
    target,
    url: str,
    requested_agent_id: int | None,
) -> BenchmarkAgent:
    """Select an active agent (CONNECTED or RUNNING), blocking forge-local fallback on cluster-internal URLs."""
    cluster_id = getattr(target, "cluster_id", None)
    project_id = getattr(target, "project_id", None)
    if requested_agent_id:
        agent = bench_svc.get_agent(requested_agent_id)
        if agent.status not in _ACTIVE_AGENT_STATUSES:
            raise BadRequestError(
                f"Agent '{agent.name}' is not connected (status={agent.status})",
                code="AGENT_NOT_CONNECTED",
            )
        _guard_non_cluster_agent_for_url(agent, url, cluster_id)
        return agent

    agents = bench_svc.list_agents()
    online = [a for a in agents if a.status in _ACTIVE_AGENT_STATUSES]
    if not online:
        raise BadRequestError(
            "No connected benchmark agents. Deploy the In-Cluster Agent or connect an agent first.",
            code="NO_AGENT",
        )

    cluster_internal = is_cluster_private_or_internal_url(url, cluster_id)
    eligible = (
        [a for a in online if not (_is_forge_local_agent(a) and _agent_cluster_id(a) is None)]
        if cluster_internal
        else online
    )
    if not eligible:
        raise AppError(
            code="FORGE_LOCAL_CLUSTER_URL_UNREACHABLE",
            message=(
                f"Endpoint '{url}' is cluster-internal and cannot be reached from built-in 'forge-local'; "
                "deploy or connect an In-Cluster Load Agent on this cluster."
            ),
            status_code=422,
        )

    preferred = (
        next((a for a in eligible if cluster_id is not None and _agent_cluster_id(a) == cluster_id), None)
        or next((a for a in eligible if project_id is not None and a.project_id == project_id), None)
        or eligible[0]
    )
    return preferred


def _probe_target_via_connected_agent(
    db: Session,
    target,
    probe_url: str,
    *,
    headers: dict[str, str] | None = None,
) -> dict | None:
    """Probe /v1/models via a cluster-matched connected BenchmarkAgent (never forge-local on cluster URLs)."""
    bench_svc = BenchmarkService(db)
    agents = [a for a in bench_svc.list_agents() if _is_agent_ws_connected(a.id)]
    if not agents:
        return {"skipped": True}

    cluster_id = getattr(target, "cluster_id", None)
    project_id = getattr(target, "project_id", None)
    cluster_internal = is_cluster_private_or_internal_url(probe_url, cluster_id)

    preferred = next((a for a in agents if cluster_id is not None and _agent_cluster_id(a) == cluster_id), None)
    if not preferred and project_id is not None:
        preferred = next(
            (a for a in agents if a.project_id == project_id and not _is_forge_local_agent(a)),
            None,
        )
    if not preferred:
        if cluster_internal:
            return {"skipped": True}
        preferred = next((a for a in agents if not _is_forge_local_agent(a)), None) or agents[0]

    from services.ws_worker_relay import _sync_redis

    req_id = uuid.uuid4().hex
    evt = threading.Event()
    holder: dict = {}
    sync_r = _sync_redis()
    relay_key = f"{_TARGET_CHECK_RELAY_PREFIX}{req_id}"
    with _target_check_lock:
        _target_check_waiters[req_id] = (evt, holder)
    try:
        sent = dispatch_to_agent(
            preferred.id,
            {
                "type": "check_target",
                "request_id": req_id,
                "url": probe_url,
                "headers": headers or {},
            },
        )
        if not sent:
            return {"skipped": True}
        if sync_r is not None:
            try:
                popped = sync_r.blpop(relay_key, timeout=5)
                if popped and len(popped) == 2:
                    parsed = json.loads(popped[1])
                    if isinstance(parsed, dict):
                        return parsed
            except Exception:
                pass
        if evt.wait(timeout=5.0 if sync_r is None else 0.1):
            return holder
        return {"skipped": True}
    finally:
        with _target_check_lock:
            _target_check_waiters.pop(req_id, None)
        if sync_r is not None:
            try:
                sync_r.delete(relay_key)
            except Exception:
                pass


@router.post(
    "/api/benchmarks/targets/{target_id}/validate",
    response_model=BenchmarkTargetResponse,
    dependencies=[Depends(require_operator)],
)
@handle_route_errors("validate benchmark target")
def validate_benchmark_target(target_id: int, db: Session = Depends(get_db)):
    """Run structured 3-step validation preflight on a target (K8s Service, Gateway/EPP, Load Agent /v1/models)."""
    svc = BenchmarkTargetService(db)
    result = svc.validate_target(
        target_id,
        agent_probe_fn=lambda t, u, headers=None: _probe_target_via_connected_agent(db, t, u, headers=headers),
    )
    db.commit()
    return result


@router.get(
    "/api/benchmarks/targets/{target_id}/models",
    response_model=TargetModelsResponse,
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("discover benchmark target models")
def discover_benchmark_target_models(target_id: int, db: Session = Depends(get_db)):
    """Discover model identifiers served by a target (pod args + cluster-matched /v1/models)."""
    svc = BenchmarkTargetService(db)
    return svc.discover_target_models(
        target_id,
        agent_probe_fn=lambda t, u, headers=None: _probe_target_via_connected_agent(db, t, u, headers=headers),
    )


# ============================================================================
# Target Discovery (Phase 5b) — scan cluster for LLM services + auto-create targets
# ============================================================================


@router.post(
    "/api/benchmarks/discover-targets",
    response_model=DiscoverTargetsResponse,
    dependencies=[Depends(require_operator)],
)
@handle_route_errors("discover benchmark targets on cluster")
def discover_targets(data: DiscoverTargetsRequest, db: Session = Depends(get_db)):
    """Scan a K8s cluster for LLM inference services and auto-create benchmark targets.

    One-click cluster scan that:
    1. Discovers LLM services (vLLM, TGI, LiteLLM, Ollama, etc.) by name, labels, ports, images
    2. Auto-creates BenchmarkTarget records for each discovered service
    3. Runs proxy discovery on each new target (envoy, nginx, haproxy, f5-bnk, nodeport)

    Skips services that already have a matching BenchmarkTarget (same cluster + URL).
    """
    from services.target_discovery_service import TargetDiscoveryService

    svc = TargetDiscoveryService(db)
    result = svc.discover_targets(
        data.cluster_id,
        auto_create=data.auto_create,
        run_proxy_discovery=data.auto_create,
        selected_urls=data.selected_services,
    )
    db.commit()

    return result


# ============================================================================
# Proxy Discovery (Phase 5) — scan cluster for existing proxies
# ============================================================================


@router.post(
    "/api/benchmarks/targets/{target_id}/discover-proxies",
    response_model=ProxyDiscoveryResponse,
    dependencies=[Depends(require_operator)],
)
@handle_route_errors("discover proxies on cluster")
def discover_proxies(target_id: int, db: Session = Depends(get_db)):
    """Scan the target's K8s cluster for existing proxy deployments.

    Discovers envoy, nginx, haproxy, f5-bnk, and nodeport (direct LLM access)
    in parallel. Auto-creates ProxyDeployment records with status='discovered'
    for any proxies found on the cluster.

    This is the primary entry point for the discovery-first architecture:
    users create a target, then discover what's already running on the cluster.
    """
    from services.proxy_discovery_service import ProxyDiscoveryService

    target_svc = BenchmarkTargetService(db)
    target = target_svc.get_target(target_id)

    discovery = ProxyDiscoveryService(db)
    results = discovery.discover_all(target, auto_create=True)
    db.commit()

    discovered_count = sum(1 for r in results if r["found"])

    return ProxyDiscoveryResponse(
        target_id=target.id,
        target_name=target.name,
        cluster_id=target.cluster_id,
        results=results,
        discovered_count=discovered_count,
        total_scanned=len(results),
    )


# ============================================================================
# Proxy Deployment Endpoints (Phase 4b)
# ============================================================================


@router.get(
    "/api/benchmarks/targets/{target_id}/proxies",
    response_model=list[ProxyDeploymentResponse],
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("list proxy deployments")
def list_proxy_deployments(target_id: int, db: Session = Depends(get_db)):
    """List all proxy deployments for a target."""
    svc = BenchmarkTargetService(db)
    return svc.list_proxy_deployments(target_id)


@router.get(
    "/api/benchmarks/targets/{target_id}/proxies/{proxy_id}",
    response_model=ProxyDeploymentResponse,
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("get proxy deployment")
def get_proxy_deployment(target_id: int, proxy_id: int, db: Session = Depends(get_db)):
    """Get a proxy deployment by ID."""
    svc = BenchmarkTargetService(db)
    return svc.get_proxy_deployment(target_id, proxy_id)


@router.post(
    "/api/benchmarks/targets/{target_id}/proxies",
    response_model=ProxyDeploymentResponse,
    status_code=201,
)
@handle_route_errors("deploy proxy to target")
def deploy_proxy(
    target_id: int,
    data: ProxyDeployRequest,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Wire a Native F5 route (`f5-bnk`, `f5-bnk-epp`, `f5-aigateway`), `direct` baseline, or `external` proxy."""
    svc = BenchmarkTargetService(db)
    target = svc.get_target(target_id)
    _check_benchmark_cluster_mutable(target.cluster_id, user, db)

    # Pre-flight BNK capability check when bnk_version_target is specified
    caps = resolve_bnk_version_capabilities(db, target.cluster, data.bnk_version_target)
    enforce_bnk_capability(
        caps,
        requires_epp=(data.proxy_type == "f5-bnk-epp"),
        requires_aigateway=(data.proxy_type == "f5-aigateway"),
        requires_picker_ab=(data.picker_type == "linear-weighted-picker"),
    )
    if data.proxy_type == "f5-bnk-epp" and data.engine == "dynamo" and not caps.get("supports_dynamo_nats", True):
        raise AppError(
            code="BNK_VERSION_UNSUPPORTED",
            message=f"F5EPP engine='dynamo' requires F5 BNK 2.4.3+ (resolved BNK {caps.get('resolved_version')}).",
            status_code=422,
        )

    result = svc.deploy_proxy(target_id, data.model_dump())
    db.commit()

    # Zero-Helm comparator arms (`direct` and `external`) activate immediately without Celery round-trip
    if data.proxy_type in ("direct", "external"):
        from services.proxy_deploy_service import ProxyDeployService

        result = ProxyDeployService(db).deploy(result.id)
        db.commit()
        return result

    from tasks.proxy_deploy_tasks import deploy_proxy_task

    task = deploy_proxy_task.delay(result.id)
    result.celery_task_id = task.id
    db.commit()

    return result


@router.put(
    "/api/benchmarks/targets/{target_id}/proxies/{proxy_id}",
    response_model=ProxyDeploymentResponse,
)
@handle_route_errors("update proxy deployment")
def update_proxy_deployment(
    target_id: int,
    proxy_id: int,
    data: ProxyDeploymentUpdate,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Update a proxy deployment."""
    svc = BenchmarkTargetService(db)
    target = svc.get_target(target_id)
    _check_benchmark_cluster_mutable(target.cluster_id, user, db)
    result = svc.update_proxy_deployment(target_id, proxy_id, data.model_dump(exclude_unset=True))
    db.commit()
    return result


@router.delete(
    "/api/benchmarks/targets/{target_id}/proxies/{proxy_id}",
)
@handle_route_errors("undeploy proxy")
def delete_proxy_deployment(
    target_id: int,
    proxy_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Single-click proxy delete: immediate DB delete for virtual/discovered/failed-unwired rows; async K8s cleanup + delete for managed routes."""
    from fastapi.responses import JSONResponse

    svc = BenchmarkTargetService(db)
    target = svc.get_target(target_id)
    _check_benchmark_cluster_mutable(target.cluster_id, user, db)
    deploy = svc.get_proxy_deployment(target_id, proxy_id)

    rinfo = deploy.routing_info if isinstance(deploy.routing_info, dict) else {}
    immediate_delete = (
        deploy.status in (ProxyDeploymentStatus.DISCOVERED, ProxyDeploymentStatus.PENDING, ProxyDeploymentStatus.UNINSTALLED)
        or bool(rinfo.get("is_external"))
        or deploy.proxy_type in ("direct", "external", "nodeport", "f5-aigateway")
        or (deploy.status == ProxyDeploymentStatus.FAILED and not deploy.helm_release)
    )
    if immediate_delete:
        svc.delete_proxy_deployment(target_id, proxy_id)
        db.commit()
        return Response(status_code=204)

    from tasks.proxy_deploy_tasks import undeploy_proxy_task

    task = undeploy_proxy_task.delay(proxy_id)
    deploy.celery_task_id = task.id
    db.commit()
    return JSONResponse(
        status_code=202,
        content={"proxy_id": proxy_id, "celery_task_id": task.id, "status": "uninstalling"},
    )


@router.post(
    "/api/benchmarks/targets/{target_id}/proxies/{proxy_id}/validate",
    response_model=ProxyValidateResponse,
    dependencies=[Depends(require_operator)],
)
@handle_route_errors("validate proxy route")
def validate_proxy_deployment_route(target_id: int, proxy_id: int, db: Session = Depends(get_db)):
    """Run structured 3-step validation preflight on a specific proxy route."""
    svc = BenchmarkTargetService(db)
    return svc.validate_proxy(
        target_id,
        proxy_id,
        agent_probe_fn=lambda t, u, headers=None: _probe_target_via_connected_agent(db, t, u, headers=headers),
    )


@router.patch(
    "/api/benchmarks/targets/{target_id}/proxies/{proxy_id}/epp-config",
    response_model=F5EppConfigResponse,
)
@handle_route_errors("update F5EPP picker config")
def update_f5_epp_picker_config(
    target_id: int,
    proxy_id: int,
    data: F5EppConfigUpdateRequest,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Safely switch F5EPP picker (`hcl-picker` vs `linear-weighted-picker`) with 4-gate rollout & auto-rollback."""
    svc = BenchmarkTargetService(db)
    target = svc.get_target(target_id)
    _check_benchmark_cluster_mutable(target.cluster_id, user, db)
    deploy = svc.get_proxy_deployment(target_id, proxy_id)
    weights_dict = data.weights.model_dump() if data.weights is not None else None
    res = patch_f5_epp_picker(
        db,
        target,
        deploy,
        picker_type=data.picker_type or "linear-weighted-picker",
        weights=weights_dict,
        preserve_plugins=True if data.preserve_plugins is None else bool(data.preserve_plugins),
    )
    db.commit()
    return res


@router.post(
    "/api/benchmarks/targets/{target_id}/proxies/{proxy_id}/epp-config/reset",
    response_model=F5EppConfigResponse,
)
@handle_route_errors("reset F5EPP picker config")
def reset_f5_epp_picker_config(
    target_id: int,
    proxy_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Reset F5EPP picker override back to Generated (`hcl-picker`) with 4-gate rollout verification."""
    svc = BenchmarkTargetService(db)
    target = svc.get_target(target_id)
    _check_benchmark_cluster_mutable(target.cluster_id, user, db)
    deploy = svc.get_proxy_deployment(target_id, proxy_id)
    res = reset_f5_epp_picker(db, target, deploy)
    db.commit()
    return res


@router.get(
    "/api/benchmarks/targets/{target_id}/proxies/{proxy_id}/epp-metrics",
    response_model=F5EppMetricsResponse,
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("get F5EPP picker metrics")
def get_f5_epp_picker_metrics(target_id: int, proxy_id: int, db: Session = Depends(get_db)):
    """Scrape F5EPP `:9090/metrics` via K8s Service proxy and return active picker counters."""
    svc = BenchmarkTargetService(db)
    target = svc.get_target(target_id)
    deploy = svc.get_proxy_deployment(target_id, proxy_id)
    return scrape_f5_epp_metrics(db, target, deploy)


@router.post(
    "/api/benchmarks/targets/{target_id}/proxies/{proxy_id}/redeploy",
    response_model=ProxyDeploymentResponse,
)
@handle_route_errors("redeploy proxy")
def redeploy_proxy(
    target_id: int,
    proxy_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Redeploy a proxy after config change."""
    svc = BenchmarkTargetService(db)
    target = svc.get_target(target_id)
    _check_benchmark_cluster_mutable(target.cluster_id, user, db)
    result = svc.redeploy_proxy(target_id, proxy_id)
    db.commit()

    # Dispatch async Helm install
    from tasks.proxy_deploy_tasks import deploy_proxy_task

    task = deploy_proxy_task.delay(proxy_id)
    result.celery_task_id = task.id
    db.commit()

    return result


@router.get(
    "/api/benchmarks/targets/{target_id}/proxies/{proxy_id}/task-status",
    response_model=ProxyTaskStatusResponse,
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("get proxy deploy task status")
def get_proxy_task_status(target_id: int, proxy_id: int, db: Session = Depends(get_db)):
    """Poll the Celery task status for a proxy deploy/undeploy operation.

    Returns the ProxyDeployment with up-to-date status (the Celery task
    writes directly to the DB, so a simple DB read is sufficient).
    Also includes the Celery task state for richer progress info.
    """
    svc = BenchmarkTargetService(db)
    deploy = svc.get_proxy_deployment(target_id, proxy_id)

    response: dict = {
        "proxy_id": deploy.id,
        "status": deploy.status,
        "status_message": deploy.status_message,
        "proxy_url": deploy.proxy_url,
        "celery_task_id": deploy.celery_task_id,
        "celery_state": None,
    }

    # If there's a Celery task, also fetch its state
    if deploy.celery_task_id:
        from celery_app import celery_app as _celery

        async_result = _celery.AsyncResult(deploy.celery_task_id)
        response["celery_state"] = async_result.state  # PENDING, STARTED, SUCCESS, FAILURE

    return response


# ============================================================================
# Run Orchestration (Phase 4d) — trigger benchmark against a deployed proxy
# ============================================================================


def _capture_epp_metrics_pre(db: Session, target, deploy) -> dict | None:
    """Best-effort pre-run :9090/metrics snapshot on f5-bnk-epp routes."""
    if not deploy or getattr(deploy, "proxy_type", None) != "f5-bnk-epp":
        return None
    try:
        m = scrape_f5_epp_metrics(db, target, deploy)
        if m.get("reachable"):
            return {
                "linear_weighted_picks": float(m.get("linear_weighted_picks", 0.0)),
                "hcl_picks": float(m.get("hcl_picks", 0.0)),
            }
    except Exception:
        pass
    return None


def _build_runtime_run_config(db: Session, run) -> dict:
    """Inject decrypted Authorization header into in-flight agent run config without persisting plaintext."""
    from models.benchmark import BenchmarkTarget, ProxyDeployment

    cfg = dict(run.config_snapshot or {})
    tgt = db.get(BenchmarkTarget, run.target_id) if run.target_id else None
    dep = db.get(ProxyDeployment, run.proxy_deployment_id) if run.proxy_deployment_id else None
    auth_map = resolve_proxy_auth_headers(db, tgt, dep)
    if auth_map.get("Authorization"):
        cfg = merge_proxy_request_settings(cfg, dep, extra_headers=[f"Authorization:{auth_map['Authorization']}"])
    return cfg


def _stamp_post_run_epp_metrics(db: Session, run) -> None:
    """Compute pre/post :9090/metrics picker delta and stamp onto BenchmarkRun.metrics (`result_json`)."""
    from models.benchmark import BenchmarkTarget, ProxyDeployment

    if not run or run.proxy != "f5-bnk-epp" or not run.target_id or not run.proxy_deployment_id:
        return
    tgt = db.get(BenchmarkTarget, run.target_id)
    dep = db.get(ProxyDeployment, run.proxy_deployment_id)
    if not tgt or not dep or dep.proxy_type != "f5-bnk-epp":
        return
    post = scrape_f5_epp_metrics(db, tgt, dep)
    rtags = run.tags if isinstance(run.tags, dict) else {}
    pre = rtags.get("_epp_metrics_pre") if isinstance(rtags.get("_epp_metrics_pre"), dict) else {}
    rj = dict(run.result_json) if isinstance(run.result_json, dict) else {}
    if post.get("reachable"):
        lin_delta = max(0.0, float(post.get("linear_weighted_picks", 0.0)) - float(pre.get("linear_weighted_picks", 0.0)))
        hcl_delta = max(0.0, float(post.get("hcl_picks", 0.0)) - float(pre.get("hcl_picks", 0.0)))
        active_verified = (
            "linear-weighted-picker"
            if lin_delta > 0 and hcl_delta == 0
            else ("hcl-picker" if hcl_delta > 0 and lin_delta == 0 else post.get("verified_active_picker"))
        )
        rj["epp_picker_verification"] = {
            "reachable": True,
            "active_picker_verified": active_verified,
            "linear_picks_delta": lin_delta,
            "hcl_picks_delta": hcl_delta,
        }
    else:
        rj["epp_picker_verification"] = {
            "reachable": False,
            "active_picker_verified": None,
            "linear_picks_delta": 0.0,
            "hcl_picks_delta": 0.0,
            "detail": post.get("detail"),
        }
    run.result_json = rj  # type: ignore[assignment]


@router.post(
    "/api/benchmarks/targets/{target_id}/proxies/{proxy_id}/run",
    response_model=TriggerRunResponse,
    status_code=201,
    dependencies=[Depends(require_operator)],
)
@handle_route_errors("trigger benchmark run")
def trigger_benchmark_run(
    target_id: int,
    proxy_id: int,
    data: TriggerRunRequest,
    db: Session = Depends(get_db),
):
    """Trigger a benchmark run against a deployed proxy."""
    target_svc = BenchmarkTargetService(db)
    bench_svc = BenchmarkService(db)

    deploy = target_svc.get_proxy_deployment(target_id, proxy_id)
    if deploy.status not in (ProxyDeploymentStatus.READY, ProxyDeploymentStatus.DISCOVERED):
        raise BadRequestError(
            f"Proxy is not ready (status={deploy.status}). Deploy or discover it first.",
            code="PROXY_NOT_READY",
        )

    target = target_svc.get_target(target_id)
    base_url = deploy.external_url or deploy.proxy_url or target.llm_base_url

    caps = resolve_bnk_version_capabilities(db, target.cluster, data.bnk_version_target)
    enforce_bnk_capability(
        caps,
        requires_epp=(deploy.proxy_type == "f5-bnk-epp"),
        requires_aigateway=(deploy.proxy_type == "f5-aigateway"),
    )

    agent = _select_online_agent_for_target(bench_svc, target, base_url, data.agent_id)
    agent_id = agent.id

    defaults: dict = {
        "endpoint_type": "chat",
        "streaming": True,
        "request_timeout_seconds": 600,
        "concurrency": 50,
        "request_count": 250,
        "synthetic_input_tokens_mean": 500,
        "output_tokens_mean": 128,
        "extra_inputs": ["ignore_eos:true"],
        "ui": "none",
    }
    overrides = data.overrides or {}
    cleared = {k for k, v in overrides.items() if v is None}
    explicit: dict = {k: v for k, v in overrides.items() if v is not None}
    if data.timeout:
        explicit["request_timeout_seconds"] = data.timeout
    if data.total_requests:
        explicit["request_count"] = data.total_requests
    if data.max_tokens:
        explicit["output_tokens_mean"] = data.max_tokens
    identity: dict = {
        "url": base_url,
        "model": target.llm_model,
        "endpoint": target.llm_endpoint or "/v1/chat/completions",
        "_proxy_type": deploy.proxy_type,
        "_target_name": target.name,
    }
    saved: dict = {}
    if data.config_id:
        saved = bench_svc.get_config(data.config_id).config_json or {}
    saved = {k: v for k, v in saved.items() if k not in cleared}
    config_json = merge_proxy_request_settings({**defaults, **saved, **explicit, **identity}, deploy)
    chosen = {**saved, **explicit}
    if chosen.get("request_rate") or chosen.get("benchmark_duration"):
        for key in ("concurrency", "request_count"):
            if key not in chosen:
                config_json.pop(key, None)

    pre_epp = _capture_epp_metrics_pre(db, target, deploy)
    run_tags: dict = {
        **model_server_tags(db, target),
        **router_tags(deploy),
        "bnk_version": caps.get("resolved_version"),
        "bnk_version_source": caps.get("version_source"),
        **(data.tags or {}),
    }
    if pre_epp is not None:
        run_tags["_epp_metrics_pre"] = pre_epp

    run = bench_svc.create_run(
        {
            "config_id": data.config_id,
            "agent_id": agent_id,
            "target_id": target_id,
            "proxy_deployment_id": proxy_id,
            "tool": config_json.get("tool", "aiperf"),
            "proxy": deploy.proxy_type,
            "model": target.llm_model,
            "base_url": base_url,
            "run_label": data.run_label or f"{deploy.proxy_type}-{target.name}",
            "tags": run_tags,
            "config_snapshot": config_json,
            "status": BenchmarkRunStatus.PENDING,
        }
    )
    db.commit()

    runtime_cfg = _build_runtime_run_config(db, run)
    command = {
        "type": "run",
        "run_id": run.id,
        "config": runtime_cfg,
    }

    # Claim (PENDING→RUNNING) and persist BEFORE the blocking dispatch, as
    # run_benchmark_scenario does: a WS (re)connect drain during the send would
    # otherwise find the run PENDING and dispatch it a second time. If the send
    # fails the claim is released and the agent picks the run up on reconnect.
    _run_owner[run.id] = _DISPATCHING
    try:
        if bench_svc.claim_pending_run(run.id):
            db.commit()
            if not dispatch_to_agent(agent_id, command):
                bench_svc.release_claimed_run(run.id)
                db.commit()
    finally:
        if _run_owner.get(run.id) is _DISPATCHING:
            _run_owner.pop(run.id, None)
    db.refresh(run)

    if run.status == BenchmarkRunStatus.RUNNING:
        msg = f"Run #{run.id} dispatched to agent '{agent.name}'"
    else:
        msg = f"Run #{run.id} created but agent '{agent.name}' not connected via WS — run is pending"

    return TriggerRunResponse(
        run_id=run.id,
        agent_id=agent_id,
        proxy_id=proxy_id,
        target_id=target_id,
        status=run.status,
        message=msg,
    )


# ============================================================================
# Scenario Orchestration (Phase 6) — scenario → run-group + child runs
# ============================================================================


@router.get(
    "/api/benchmarks/scenarios",
    response_model=ScenarioCatalogResponse,
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("list benchmark scenarios")
def list_benchmark_scenarios():
    """List all available benchmark scenario presets and how many child runs each expands into."""
    from services.benchmark_scenarios import list_scenarios

    scenarios = list_scenarios()
    return ScenarioCatalogResponse(scenarios=scenarios, total=len(scenarios))


@router.get(
    "/api/benchmarks/run-groups/{group_id}",
    response_model=RunGroupResponse,
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("get benchmark run-group")
def get_benchmark_run_group(group_id: int, db: Session = Depends(get_db)):
    """Get a run-group with its child runs and aggregate metrics."""
    svc = BenchmarkService(db)
    group = svc.get_run_group(group_id)
    return _serialize_run_group(group)


@router.get("/api/benchmarks/run-groups", response_model=RunGroupListResponse, dependencies=[Depends(require_viewer)])
@handle_route_errors("list benchmark run-groups")
def list_benchmark_run_groups(
    scenario_key: str | None = Query(None),
    cluster_id: str | None = Query(None, description="Cluster ID or 'all'"),
    project_id: str | None = Query(None, description="Project ID or 'all'"),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """Run-groups (scenario sweeps), newest first."""
    groups, total = BenchmarkService(db).list_run_groups(
        scenario_key=scenario_key,
        cluster_id=_parse_scope_id(cluster_id, "cluster_id"),
        project_id=_parse_scope_id(project_id, "project_id"),
        limit=limit,
    )
    return {"groups": groups, "total": total}


@router.post(
    "/api/benchmarks/run-groups/curves", response_model=RunGroupCurvesResponse, dependencies=[Depends(require_viewer)]
)
@handle_route_errors("benchmark load curves")
def benchmark_run_group_curves(data: RunGroupCurvesRequest, db: Session = Depends(get_db)):
    """Load curves for several sweeps (latency / throughput / goodput per load point)."""
    return BenchmarkService(db).run_group_curves(data.group_ids)


@router.post(
    "/api/benchmarks/targets/{target_id}/proxies/{proxy_id}/run-scenario",
    response_model=ScenarioRunResponse,
    status_code=201,
    dependencies=[Depends(require_operator)],
)
@handle_route_errors("run benchmark scenario")
def run_benchmark_scenario(
    target_id: int,
    proxy_id: int,
    data: ScenarioRunRequest,
    db: Session = Depends(get_db),
):
    """Run a SCENARIO against a deployed proxy.

    Expands ``scenario_key`` into a parent run-group plus N child runs (one per
    concurrency point and/or phase), then dispatches each child run to a connected
    agent over the existing WebSocket protocol (one aiperf invocation per child).
    """
    target_svc = BenchmarkTargetService(db)
    bench_svc = BenchmarkService(db)

    # 1. Validate proxy is ready (or discovered — already on cluster)
    deploy = target_svc.get_proxy_deployment(target_id, proxy_id)
    if deploy.status not in (ProxyDeploymentStatus.READY, ProxyDeploymentStatus.DISCOVERED):
        raise BadRequestError(
            f"Proxy is not ready (status={deploy.status}). Deploy or discover it first.",
            code="PROXY_NOT_READY",
        )

    target = target_svc.get_target(target_id)
    base_url = deploy.external_url or deploy.proxy_url or target.llm_base_url

    caps = resolve_bnk_version_capabilities(db, target.cluster, data.bnk_version_target)
    enforce_bnk_capability(
        caps,
        requires_epp=(deploy.proxy_type == "f5-bnk-epp"),
        requires_aigateway=(deploy.proxy_type == "f5-aigateway"),
    )

    agent = _select_online_agent_for_target(bench_svc, target, base_url, data.agent_id)
    agent_id = agent.id

    pre_epp = _capture_epp_metrics_pre(db, target, deploy)
    grp_tags: dict = {
        **model_server_tags(db, target),
        **router_tags(deploy),
        "bnk_version": caps.get("resolved_version"),
        "bnk_version_source": caps.get("version_source"),
        **(data.tags or {}),
    }
    if pre_epp is not None:
        grp_tags["_epp_metrics_pre"] = pre_epp

    # 3. Expand scenario into a run-group + child runs
    group, runs = bench_svc.create_run_group_from_scenario(
        scenario_key=data.scenario_key,
        base_url=base_url,
        endpoint=target.llm_endpoint or "/v1/chat/completions",
        model=target.llm_model,
        target_id=target_id,
        proxy_id=proxy_id,
        proxy_type=deploy.proxy_type,
        agent_id=agent_id,
        run_label=data.run_label,
        tags=grp_tags,
        overrides=data.overrides,
        steps=data.steps,
    )
    db.commit()

    dispatched = 0
    if runs:
        first = runs[0]
        first_id = first.id
        first_config = _build_runtime_run_config(db, first)
        # Claim the first child ATOMICALLY (PENDING→RUNNING) and PERSIST the claim
        # BEFORE the blocking dispatch_to_agent round-trip (MAJOR-1). The group +
        # children were already committed PENDING above, so a WS (re)connect firing
        # during this dispatch window would otherwise find the child still PENDING,
        # win claim_pending_run, and send a SECOND {"type":"run"} for the same run.
        # Going through the same atomic claim (group-guarded) makes initial-dispatch
        # and connect-drain mutually exclusive on this row — the loser skips — and
        # leaves no window where the row is PENDING while a dispatch is in flight.
        _run_owner[first_id] = _DISPATCHING
        try:
            if bench_svc.claim_pending_run(first_id, group_id=group.id):
                db.commit()
                command = {"type": "run", "run_id": first_id, "config": first_config}
                if dispatch_to_agent(agent_id, command):
                    dispatched = 1
                else:
                    # Send failed after a winning claim — revert RUNNING→PENDING so a
                    # later reconnect-drain can re-dispatch it (mirrors the drain path).
                    bench_svc.release_claimed_run(first_id)
                    db.commit()
        finally:
            if _run_owner.get(first_id) is _DISPATCHING:
                _run_owner.pop(first_id, None)

    if dispatched:
        group.status = BenchmarkRunStatus.RUNNING
        group.started_at = datetime.now(UTC)
    db.commit()

    msg = (
        f"Scenario '{data.scenario_key}' run-group #{group.id}: {len(runs)} child runs "
        f"queued, running sequentially on agent '{agent.name}' (1 at a time)"
    )
    return ScenarioRunResponse(
        run_group_id=group.id,
        scenario_key=data.scenario_key,
        agent_id=agent_id,
        proxy_id=proxy_id,
        target_id=target_id,
        status=group.status,
        total_runs=len(runs),
        dispatched_runs=dispatched,
        message=msg,
    )


def _serialize_run_group(group) -> RunGroupResponse:
    """Build a RunGroupResponse from a BenchmarkRunGroup ORM row + its child runs."""
    return RunGroupResponse(
        id=group.id,
        scenario_key=group.scenario_key,
        scenario_name=group.scenario_name,
        run_label=group.run_label,
        status=group.status,
        target_id=group.target_id,
        cluster_id=group.cluster_id,
        cluster_name=group.cluster_name,
        project_id=group.project_id,
        project_name=group.project_name,
        kv_cache_hit_rate_delta=group.kv_cache_hit_rate_delta,
        proxy=group.proxy,
        model=group.model,
        total_runs=group.total_runs,
        completed_runs=group.completed_runs,
        failed_runs=group.failed_runs,
        created_at=group.created_at,
        agent_id=group.agent_id,
        base_url=group.base_url,
        tags=group.tags,
        error_message=group.error_message,
        aggregate_json=group.aggregate_json,
        avg_latency_p50=group.avg_latency_p50,
        avg_latency_p99=group.avg_latency_p99,
        peak_rps=group.peak_rps,
        total_output_tokens=group.total_output_tokens,
        started_at=group.started_at,
        completed_at=group.completed_at,
        updated_at=group.updated_at,
        runs=[
            {
                "id": r.id,
                "variant_label": r.variant_label,
                "status": r.status,
                "concurrency": (r.config_snapshot or {}).get("concurrency"),
                "request_rate": (r.config_snapshot or {}).get("request_rate"),
                "latency_p50": r.latency_p50,
                "latency_p99": r.latency_p99,
                "overall_rps": r.overall_rps,
                "tokens_per_sec": r.tokens_per_sec,
                "kv_cache_hit_rate_delta": r.kv_cache_hit_rate_delta,
                "is_simulated_gpu": r.is_simulated_gpu,
            }
            for r in group.runs
        ],
    )


# ============================================================================
# v4.11.0 In-Cluster Agent, Cluster Readiness, GPU Simulator & Blueprints
# ============================================================================


@router.post(
    "/api/benchmarks/clusters/{cluster_id}/incluster-agent",
    response_model=InClusterAgentResponse,
    status_code=201,
)
@handle_route_errors("deploy in-cluster benchmark agent")
def deploy_incluster_benchmark_agent(
    cluster_id: int,
    request: Request,
    data: InClusterAgentDeployRequest | None = None,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Deploy a zero-SSH OpenShift restricted-v2 compatible benchmark agent Deployment in forge-benchmarks."""
    _check_benchmark_cluster_mutable(cluster_id, user, db)
    from services.benchmark_agent_provision_service import BenchmarkAgentProvisionService

    req = data or InClusterAgentDeployRequest()
    pull_secrets = [s for s in [req.image_pull_secret, *(req.image_pull_secrets or [])] if s]
    return BenchmarkAgentProvisionService(db).deploy_incluster_agent(
        cluster_id,
        image=req.image,
        image_pull_secrets=pull_secrets or None,
        multus_network=req.multus_network,
        forge_url=req.forge_url or derive_forge_external_url(request),
    )


@router.delete(
    "/api/benchmarks/clusters/{cluster_id}/incluster-agent",
    response_model=InClusterAgentResponse,
)
@handle_route_errors("undeploy in-cluster benchmark agent")
def undeploy_incluster_benchmark_agent(
    cluster_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Remove the in-cluster benchmark agent Deployment/ConfigMap/Secret from forge-benchmarks."""
    _check_benchmark_cluster_mutable(cluster_id, user, db)
    from services.benchmark_agent_provision_service import BenchmarkAgentProvisionService

    return BenchmarkAgentProvisionService(db).undeploy_incluster_agent(cluster_id)


@router.get(
    "/api/benchmarks/clusters/{cluster_id}/readiness",
    response_model=ClusterBenchmarkReadinessResponse,
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("get cluster benchmark readiness")
def get_cluster_benchmark_readiness_route(cluster_id: int, db: Session = Depends(get_db)):
    """Inspect F5 BNK F5EPP + InferencePool + AIGateway CRDs, BNK version, GPU capacity, simulator, and load agent."""
    from services.proxy_deploy_service import get_cluster_benchmark_readiness

    return get_cluster_benchmark_readiness(db, cluster_id)


@router.get(
    "/api/benchmarks/simulator-presets",
    response_model=SimulatorPresetsResponse,
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("get simulator presets catalog")
def get_simulator_presets_route():
    """Return selectable CPU Simulator Engines, Small-to-Frontier Model Presets (Large 72B default), and GPU Hardware Profiles."""
    from services.proxy_deploy_service import get_simulator_presets_catalog

    return get_simulator_presets_catalog()


@router.post(
    "/api/benchmarks/clusters/{cluster_id}/simulator",
    response_model=SimulatorDeployResponse,
    status_code=201,
)
@handle_route_errors("deploy GPU simulator")
def deploy_cluster_gpu_simulator(
    cluster_id: int,
    data: SimulatorDeployRequest | None = None,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Deploy 1-click CPU-only KV-cache-aware GPU simulator (llm-d-sim or nvidia-dynamo-mocker, Large 72B default)."""
    _check_benchmark_cluster_mutable(cluster_id, user, db)
    from services.proxy_deploy_service import deploy_gpu_simulator

    req = data or SimulatorDeployRequest()
    return deploy_gpu_simulator(db, cluster_id, req.model_dump())


@router.delete(
    "/api/benchmarks/clusters/{cluster_id}/simulator",
    response_model=SimulatorDeployResponse,
)
@handle_route_errors("undeploy GPU simulator")
def undeploy_cluster_gpu_simulator(
    cluster_id: int,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Remove the Forge GPU simulator + its HTTPRoutes / F5EPP / InferencePool from forge-benchmarks."""
    _check_benchmark_cluster_mutable(cluster_id, user, db)
    from services.proxy_deploy_service import undeploy_gpu_simulator

    return undeploy_gpu_simulator(db, cluster_id)


@router.get(
    "/api/benchmarks/blueprints",
    response_model=BenchmarkBlueprintListResponse,
    dependencies=[Depends(require_viewer)],
)
@handle_route_errors("list benchmark blueprints")
def list_benchmark_blueprints(
    project_id: str | None = Query(None, description="Project ID or 'all'"),
    cluster_id: str | None = Query(None, description="Cluster ID or 'all'"),
    db: Session = Depends(get_db),
):
    """List curated version-aware F5 BNK / F5EPP / AI Gateway blueprints plus user-saved profiles."""
    from services.benchmark_scenarios import list_blueprints

    saved = BenchmarkService(db).list_configs(
        project_id=_parse_scope_id(project_id, "project_id"),
        cluster_id=_parse_scope_id(cluster_id, "cluster_id"),
    )
    bps = list_blueprints(saved)
    return {"blueprints": bps, "total": len(bps)}


@router.post(
    "/api/benchmarks/run-blueprint",
    response_model=RunBlueprintResponse,
    status_code=201,
)
@handle_route_errors("run benchmark blueprint")
def run_benchmark_blueprint(
    data: RunBlueprintRequest,
    request: Request,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
):
    """Run a curated or saved blueprint (single-arm, paired Baseline vs F5EPP A/B, or HCL vs Linear-Weighted Picker A/B)."""
    from models.benchmark import ProxyDeployment
    from services.benchmark_agent_provision_service import BenchmarkAgentProvisionService
    from services.benchmark_scenarios import LEGACY_SCENARIO_ALIASES, get_blueprint
    from services.proxy_deploy_service import deploy_gpu_simulator

    target_svc = BenchmarkTargetService(db)
    bench_svc = BenchmarkService(db)

    sim_engine_used = data.simulator_engine
    target_id = data.target_id
    if data.auto_deploy_simulator and data.cluster_id is not None:
        _check_benchmark_cluster_mutable(data.cluster_id, user, db)
        sim_res = deploy_gpu_simulator(
            db,
            data.cluster_id,
            {
                "simulator_engine": data.simulator_engine or "llm-d-sim",
                "model_preset": data.simulator_model_preset,
                "model": data.simulator_model,
                "hf_token_secret_id": data.hf_token_secret_id,
                "kv_cache_size": data.kv_cache_size,
                "prefill_overhead_ms": data.prefill_overhead_ms,
                "prefill_per_token_ms": data.prefill_per_token_ms,
                "inter_token_latency_ms": data.inter_token_latency_ms,
                "speedup_ratio": data.speedup_ratio or 1.0,
                "hardware_profile": data.hardware_profile,
            },
        )
        target_id = sim_res["target_id"]
        sim_engine_used = sim_res["simulator_engine"]

    if target_id is None:
        raise BadRequestError("target_id is required unless cluster_id + auto_deploy_simulator=true is set")

    target = target_svc.get_target(target_id, with_details=True)
    _check_benchmark_cluster_mutable(target.cluster_id, user, db)
    if not sim_engine_used and isinstance(target.tags, dict):
        sim_engine_used = target.tags.get("simulator_engine")

    saved_configs = bench_svc.list_configs()
    bp = get_blueprint(data.blueprint_key, saved_configs)
    if not bp:
        raise NotFoundError("benchmark_blueprint", data.blueprint_key)
    canonical_bp_key = LEGACY_SCENARIO_ALIASES.get(data.blueprint_key, data.blueprint_key)

    # Resolve BNK target version ("auto" or explicit) & enforce blueprint capability gates
    eff_bnk_target = data.bnk_version_target
    if (not eff_bnk_target or eff_bnk_target == "auto") and bp.get("source") == "saved_config" and bp.get("min_bnk_version"):
        eff_bnk_target = str(bp["min_bnk_version"])
    caps = resolve_bnk_version_capabilities(db, target.cluster, eff_bnk_target)
    enforce_bnk_capability(
        caps,
        requires_epp=bool(bp.get("requires_epp")),
        requires_aigateway=bool(bp.get("requires_virtual_key")),
        requires_picker_ab=bool(bp.get("picker_ab")),
    )

    ready_proxies = [
        p for p in (target.proxy_deployments or [])
        if p.status in (ProxyDeploymentStatus.READY, ProxyDeploymentStatus.DISCOVERED)
    ]

    if bp.get("requires_virtual_key") and not data.virtual_key:
        t_tags = target.tags if isinstance(target.tags, dict) else {}
        has_stored_auth = bool(
            t_tags.get("has_auth_header")
            or t_tags.get("virtual_key_secret")
            or any(
                isinstance(p.routing_info, dict)
                and (p.routing_info.get("has_auth_header") or p.routing_info.get("virtual_key_secret"))
                for p in ready_proxies
            )
        )
        if t_tags.get("virtual_key_required", True) and not has_stored_auth:
            raise BadRequestError(
                f"Blueprint '{canonical_bp_key}' requires a virtual_key (AITenant Bearer key)",
                code="VIRTUAL_KEY_REQUIRED",
            )

    if data.auto_deploy_incluster_agent and not data.agent_id:
        prov_svc = BenchmarkAgentProvisionService(db)
        prov_svc.deploy_incluster_agent(
            target.cluster_id,
            forge_url=data.forge_url or derive_forge_external_url(request),
        )
        prov_svc.wait_for_incluster_agent_ready(
            target.cluster_id,
            is_ws_connected=_is_agent_ws_connected,
        )

    probe_dispatch_url = (
        (ready_proxies[0].external_url or ready_proxies[0].proxy_url) if ready_proxies else None
    ) or target.llm_base_url
    agent = _select_online_agent_for_target(bench_svc, target, probe_dispatch_url, data.agent_id)
    agent_id = agent.id

    # Redact Authorization header in persisted config_snapshot; inject real key in _build_runtime_run_config
    explicit_vk = data.virtual_key.strip() if data.virtual_key else None
    redacted_extra = ["Authorization: Bearer [REDACTED]"] if explicit_vk else None
    bp_defaults = dict(bp.get("default_overrides") or {})
    if (
        "tokenizer" in bp_defaults
        and "/" in (target.llm_model or "")
        and not target.llm_model.startswith("auto-discovered/")
        and not target.llm_model.lower().startswith("meta-llama/")
    ):
        bp_defaults["tokenizer"] = target.llm_model
    merged_overrides = {**bp_defaults, **(data.overrides or {})}
    scenario_key = bp.get("scenario_key") or "baseline"
    base_tags: dict = {
        "blueprint_key": canonical_bp_key,
        "bnk_version": caps.get("resolved_version"),
        "bnk_version_source": caps.get("version_source"),
        **model_server_tags(db, target),
        **({"simulator_engine": sim_engine_used} if sim_engine_used else {}),
    }

    cache_reset_info = None
    if data.reset_prefix_cache:
        cache_reset_info = reset_model_server_prefix_cache(db, target)

    # ------------------------------------------------------------------
    # Sequential Picker A/B Mode: `f5-bnk-epp-picker-ab` (HCL vs Linear-Weighted)
    # ------------------------------------------------------------------
    if bp.get("picker_ab"):
        epp_deploy = (
            target_svc.get_proxy_deployment(target.id, data.epp_proxy_id or data.proxy_id)
            if (data.epp_proxy_id or data.proxy_id)
            else next((p for p in ready_proxies if p.proxy_type == "f5-bnk-epp"), None)
        )
        if not epp_deploy or epp_deploy.proxy_type != "f5-bnk-epp":
            raise BadRequestError(
                "Blueprint 'f5-bnk-epp-picker-ab' requires a ready 'f5-bnk-epp' route on the target",
                code="MISSING_EPP_PROXY",
            )
        base_url_epp = epp_deploy.external_url or epp_deploy.proxy_url or target.llm_base_url
        _guard_non_cluster_agent_for_url(agent, base_url_epp, target.cluster_id)

        # Ensure Arm A starts cleanly on hcl-picker (Generated) when live cluster is reachable
        try:
            reset_f5_epp_picker(db, target, epp_deploy)
        except AppError:
            raise
        except Exception as exc:
            logger.debug("Pre-arm HCL picker reset skipped/offline for proxy %d: %s", epp_deploy.id, exc)

        if data.reset_prefix_cache:
            cache_reset_info = reset_model_server_prefix_cache(db, target)

        weights_dict = (
            data.picker_weights.model_dump()
            if data.picker_weights is not None
            else {"prefix_weight": 4.0, "queue_weight": 2.0, "kv_weight": 2.0}
        )
        label_prefix = data.run_label or canonical_bp_key
        pre_epp_a = _capture_epp_metrics_pre(db, target, epp_deploy)
        arm_a_tags = {
            **base_tags,
            **router_tags(epp_deploy),
            "epp_picker": "hcl-picker",
            "epp_config_source": "Generated",
            "ab_arm": "hcl-picker",
            **({"_epp_metrics_pre": pre_epp_a} if pre_epp_a else {}),
        }
        arm_b_tags = {
            **base_tags,
            **router_tags(epp_deploy),
            "epp_picker": "linear-weighted-picker",
            "epp_picker_weights": weights_dict,
            "epp_config_source": "Merged",
            "ab_arm": "linear-weighted-picker",
            "_reset_prefix_cache": bool(data.reset_prefix_cache),
            "_switch_epp_picker": {"picker_type": "linear-weighted-picker", "weights": weights_dict},
            "_restore_hcl_after": True if data.restore_hcl_after is None else bool(data.restore_hcl_after),
        }

        group_a, runs_a = bench_svc.create_run_group_from_scenario(
            scenario_key=scenario_key,
            base_url=base_url_epp,
            endpoint=target.llm_endpoint or "/v1/chat/completions",
            model=target.llm_model,
            target_id=target.id,
            proxy_id=epp_deploy.id,
            proxy_type=epp_deploy.proxy_type,
            agent_id=agent_id,
            run_label=f"{label_prefix} [Arm A: HCL Picker (Generated)]",
            tags=arm_a_tags,
            overrides=merged_overrides,
            extra_headers=redacted_extra,
        )
        arm_b_tags["ab_baseline_group_id"] = group_a.id
        group_b, runs_b = bench_svc.create_run_group_from_scenario(
            scenario_key=scenario_key,
            base_url=base_url_epp,
            endpoint=target.llm_endpoint or "/v1/chat/completions",
            model=target.llm_model,
            target_id=target.id,
            proxy_id=epp_deploy.id,
            proxy_type=epp_deploy.proxy_type,
            agent_id=agent_id,
            run_label=f"{label_prefix} [Arm B: Linear-Weighted Picker]",
            tags=arm_b_tags,
            overrides=merged_overrides,
            extra_headers=redacted_extra,
        )
        group_a.tags = {**(group_a.tags or {}), "_next_ab_group_id": group_b.id}
        db.commit()

        if runs_a:
            first_a = runs_a[0]
            _run_owner[first_a.id] = _DISPATCHING
            try:
                if bench_svc.claim_pending_run(first_a.id, group_id=group_a.id):
                    db.commit()
                    rt_cfg_a = _build_runtime_run_config(db, first_a)
                    if explicit_vk:
                        rt_cfg_a = merge_proxy_request_settings(rt_cfg_a, epp_deploy, extra_headers=[f"Authorization: Bearer {explicit_vk}"])
                    if dispatch_to_agent(agent_id, {"type": "run", "run_id": first_a.id, "config": rt_cfg_a}):
                        group_a.status = BenchmarkRunStatus.RUNNING
                        group_a.started_at = datetime.now(UTC)
                        db.commit()
                    else:
                        bench_svc.release_claimed_run(first_a.id)
                        db.commit()
            finally:
                if _run_owner.get(first_a.id) is _DISPATCHING:
                    _run_owner.pop(first_a.id, None)

        return RunBlueprintResponse(
            blueprint_key=canonical_bp_key,
            ab_compare=True,
            target_id=target.id,
            agent_id=agent_id,
            resolved_bnk_version=caps.get("resolved_version"),
            bnk_version_source=caps.get("version_source"),
            simulator_engine=sim_engine_used,
            run_group_ids=[group_a.id, group_b.id],
            run_ids=[*(r.id for r in runs_a), *(r.id for r in runs_b)],
            baseline_proxy_id=epp_deploy.id,
            candidate_proxy_id=epp_deploy.id,
            prefix_cache_reset=cache_reset_info,
            status=group_a.status,
            message=(
                f"Sequential Picker A/B '{canonical_bp_key}' queued on {epp_deploy.proxy_type}: "
                f"Arm A (hcl-picker, group #{group_a.id}) -> rollout linear-weighted-picker + KV reset -> Arm B (group #{group_b.id})."
            ),
        )

    # ------------------------------------------------------------------
    # Paired Baseline vs EPP A/B Mode
    # ------------------------------------------------------------------
    if data.ab_compare:
        baseline_deploy = (
            target_svc.get_proxy_deployment(target.id, data.baseline_proxy_id)
            if data.baseline_proxy_id
            else next((p for p in ready_proxies if p.proxy_type in ("f5-bnk", "direct", "nodeport")), None)
        )
        epp_deploy = (
            target_svc.get_proxy_deployment(target.id, data.epp_proxy_id)
            if data.epp_proxy_id
            else next((p for p in ready_proxies if p.proxy_type in ("f5-bnk-epp", "envoy-ai-gateway", "llm-d-router")), None)
        )
        if not baseline_deploy or not epp_deploy:
            raise BadRequestError(
                "A/B comparison requires both a non-EPP baseline proxy (f5-bnk, direct, or nodeport) and an EPP proxy (f5-bnk-epp) on the target",
                code="MISSING_AB_PROXIES",
            )
        validate_ab_proxy_pair(baseline_deploy, epp_deploy)

        label_prefix = data.run_label or canonical_bp_key
        base_url_a = baseline_deploy.external_url or baseline_deploy.proxy_url or target.llm_base_url
        base_url_b = epp_deploy.external_url or epp_deploy.proxy_url or target.llm_base_url
        _guard_non_cluster_agent_for_url(agent, base_url_a, target.cluster_id)
        _guard_non_cluster_agent_for_url(agent, base_url_b, target.cluster_id)

        pre_epp_b = _capture_epp_metrics_pre(db, target, epp_deploy)

        group_a, runs_a = bench_svc.create_run_group_from_scenario(
            scenario_key=scenario_key,
            base_url=base_url_a,
            endpoint=target.llm_endpoint or "/v1/chat/completions",
            model=target.llm_model,
            target_id=target.id,
            proxy_id=baseline_deploy.id,
            proxy_type=baseline_deploy.proxy_type,
            agent_id=agent_id,
            run_label=f"{label_prefix} [Arm A: Baseline {baseline_deploy.proxy_type}]",
            tags={**base_tags, **router_tags(baseline_deploy), "ab_arm": "baseline"},
            overrides=merged_overrides,
            extra_headers=redacted_extra,
        )
        group_b, runs_b = bench_svc.create_run_group_from_scenario(
            scenario_key=scenario_key,
            base_url=base_url_b,
            endpoint=target.llm_endpoint or "/v1/chat/completions",
            model=target.llm_model,
            target_id=target.id,
            proxy_id=epp_deploy.id,
            proxy_type=epp_deploy.proxy_type,
            agent_id=agent_id,
            run_label=f"{label_prefix} [Arm B: Candidate {epp_deploy.proxy_type}]",
            tags={
                **base_tags,
                **router_tags(epp_deploy),
                "ab_arm": "candidate",
                "ab_baseline_group_id": group_a.id,
                "_reset_prefix_cache": bool(data.reset_prefix_cache),
                **({"_epp_metrics_pre": pre_epp_b} if pre_epp_b else {}),
            },
            overrides=merged_overrides,
            extra_headers=redacted_extra,
        )
        group_a.tags = {**(group_a.tags or {}), "_next_ab_group_id": group_b.id}
        db.commit()

        if runs_a:
            first_a = runs_a[0]
            _run_owner[first_a.id] = _DISPATCHING
            try:
                if bench_svc.claim_pending_run(first_a.id, group_id=group_a.id):
                    db.commit()
                    rt_cfg_a = _build_runtime_run_config(db, first_a)
                    if explicit_vk:
                        rt_cfg_a = merge_proxy_request_settings(rt_cfg_a, baseline_deploy, extra_headers=[f"Authorization: Bearer {explicit_vk}"])
                    if dispatch_to_agent(agent_id, {"type": "run", "run_id": first_a.id, "config": rt_cfg_a}):
                        group_a.status = BenchmarkRunStatus.RUNNING
                        group_a.started_at = datetime.now(UTC)
                        db.commit()
                    else:
                        bench_svc.release_claimed_run(first_a.id)
                        db.commit()
            finally:
                if _run_owner.get(first_a.id) is _DISPATCHING:
                    _run_owner.pop(first_a.id, None)

        return RunBlueprintResponse(
            blueprint_key=canonical_bp_key,
            ab_compare=True,
            target_id=target.id,
            agent_id=agent_id,
            resolved_bnk_version=caps.get("resolved_version"),
            bnk_version_source=caps.get("version_source"),
            simulator_engine=sim_engine_used,
            run_group_ids=[group_a.id, group_b.id],
            run_ids=[*(r.id for r in runs_a), *(r.id for r in runs_b)],
            baseline_proxy_id=baseline_deploy.id,
            candidate_proxy_id=epp_deploy.id,
            prefix_cache_reset=cache_reset_info,
            status=group_a.status,
            message=(
                f"Paired A/B blueprint '{canonical_bp_key}' queued: Arm A ({baseline_deploy.proxy_type}, group #{group_a.id}) "
                f"followed by KV-cache reset and Arm B ({epp_deploy.proxy_type}, group #{group_b.id})."
            ),
        )

    # Single-arm blueprint run
    chosen_proxy: ProxyDeployment | None = None
    if data.proxy_id:
        chosen_proxy = target_svc.get_proxy_deployment(target.id, data.proxy_id)
    elif bp.get("requires_epp"):
        chosen_proxy = next((p for p in ready_proxies if p.proxy_type == "f5-bnk-epp"), None) or (ready_proxies[0] if ready_proxies else None)
    elif bp.get("requires_virtual_key"):
        chosen_proxy = next((p for p in ready_proxies if p.proxy_type == "f5-aigateway"), None) or (ready_proxies[0] if ready_proxies else None)
    elif ready_proxies:
        chosen_proxy = ready_proxies[0]

    base_url = (
        (chosen_proxy.external_url or chosen_proxy.proxy_url) if chosen_proxy else None
    ) or target.llm_base_url
    _guard_non_cluster_agent_for_url(agent, base_url, target.cluster_id)
    proxy_type = chosen_proxy.proxy_type if chosen_proxy else "direct"
    pre_epp_single = _capture_epp_metrics_pre(db, target, chosen_proxy)

    group, runs = bench_svc.create_run_group_from_scenario(
        scenario_key=scenario_key,
        base_url=base_url,
        endpoint=target.llm_endpoint or "/v1/chat/completions",
        model=target.llm_model,
        target_id=target.id,
        proxy_id=chosen_proxy.id if chosen_proxy else None,
        proxy_type=proxy_type,
        agent_id=agent_id,
        run_label=data.run_label or canonical_bp_key,
        tags={
            **base_tags,
            **router_tags(chosen_proxy),
            **({"_epp_metrics_pre": pre_epp_single} if pre_epp_single else {}),
        },
        overrides=merged_overrides,
        extra_headers=redacted_extra,
    )
    db.commit()

    if runs:
        first = runs[0]
        _run_owner[first.id] = _DISPATCHING
        try:
            if bench_svc.claim_pending_run(first.id, group_id=group.id):
                db.commit()
                rt_cfg = _build_runtime_run_config(db, first)
                if explicit_vk:
                    rt_cfg = merge_proxy_request_settings(rt_cfg, chosen_proxy, extra_headers=[f"Authorization: Bearer {explicit_vk}"])
                if dispatch_to_agent(agent_id, {"type": "run", "run_id": first.id, "config": rt_cfg}):
                    group.status = BenchmarkRunStatus.RUNNING
                    group.started_at = datetime.now(UTC)
                    db.commit()
                else:
                    bench_svc.release_claimed_run(first.id)
                    db.commit()
        finally:
            if _run_owner.get(first.id) is _DISPATCHING:
                _run_owner.pop(first.id, None)

    return RunBlueprintResponse(
        blueprint_key=canonical_bp_key,
        ab_compare=False,
        target_id=target.id,
        agent_id=agent_id,
        resolved_bnk_version=caps.get("resolved_version"),
        bnk_version_source=caps.get("version_source"),
        simulator_engine=sim_engine_used,
        run_group_ids=[group.id],
        run_ids=[r.id for r in runs],
        candidate_proxy_id=chosen_proxy.id if chosen_proxy else None,
        prefix_cache_reset=cache_reset_info,
        status=group.status,
        message=f"Blueprint '{canonical_bp_key}' dispatched as run-group #{group.id} ({len(runs)} runs).",
    )


# ============================================================================
# WebSocket — Agent connections (test clients connect here)
# ============================================================================

# Active WebSocket connections per agent_id
_agent_ws_connections: dict[int, WebSocket] = {}
# The event loop that owns the agent WebSockets (uvicorn's main loop). Captured
# when an agent connects so SYNC route handlers can schedule sends ON THAT LOOP
# via run_coroutine_threadsafe — sending on a WS from a freshly-created loop is
# undefined and silently drops commands (the cause of stuck-pending runs).
_main_loop: asyncio.AbstractEventLoop | None = None
# run_id -> the WebSocket its "run" command was sent on, or _DISPATCHING while a
# sync route holds the claim and its send is still queued. A run reports back
# only on its own connection, so a RUNNING run whose connection is gone is failed
# (connection teardown, or the agent's next connect).
_DISPATCHING = object()
_run_owner: dict[int, object] = {}
# Close code sent to an agent connection replaced by a newer one for the same agent.
_WS_CLOSE_SUPERSEDED = 4409


def _status_for_heartbeat(reported_status: str | None) -> str:
    """Map an agent's self-reported heartbeat status to a connection status.

    A heartbeat is proof the agent is alive, so anything other than an explicit
    "running" collapses to "connected". This lets a stale "disconnected" (left by
    a prior connection's teardown racing a reconnect) self-heal on the next
    heartbeat instead of wedging dispatch with AGENT_NOT_CONNECTED while
    last_heartbeat keeps advancing.
    """
    return "running" if reported_status == "running" else "connected"


def _owns_agent_connection(agent_id: int, websocket: WebSocket) -> bool:
    """True if `websocket` is still the registered connection for `agent_id`.

    Guards teardown against an agent pod restart: the new connection overwrites
    _agent_ws_connections[agent_id] before the old handler's finally runs, so the
    old handler must not pop the new ws or flip a live agent to "disconnected".
    """
    return _agent_ws_connections.get(agent_id) is websocket


def _is_agent_ws_connected(agent_id: int) -> bool:
    """True if `agent_id` has an active WebSocket on this worker or any sibling worker."""
    if agent_id in _agent_ws_connections:
        return True
    from services.ws_worker_relay import get_agent_ws_owner

    return get_agent_ws_owner(agent_id) is not None


def _agent_owns_run(svc: "BenchmarkService", agent_id: int, run_id: int) -> bool:
    """Ownership guard (M2): only the agent a run was dispatched to may report it.

    Without this an authenticated-but-arbitrary peer could spoof results for any
    run_id. Returns False (and logs) on a missing run or an agent mismatch so the
    caller skips the mutation entirely.
    """
    try:
        run = svc.get_run(run_id)
    except Exception:
        logger.warning("Agent %d reported result for unknown run #%d — skipping", agent_id, run_id)
        return False
    if run.agent_id != agent_id:
        logger.warning(
            "Agent %d reported result for run #%d owned by agent %s — skipping (spoof guard)",
            agent_id,
            run_id,
            run.agent_id,
        )
        return False
    return True


_BOOTSTRAP_TOKEN_SUB = "forge-builtin-agent"


def _optional_bearer_claims(request: Request) -> dict:
    """Claims of a valid bearer token, or {}. With agent auth off the built-in agent
    still sends its bootstrap token; recognising it keeps its row marked, which the
    WS layer binds that token to."""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return {}
    from core.errors import UnauthorizedError
    from services.auth_service import decode_token

    try:
        return decode_token(auth_header.split(" ", 1)[1])
    except UnauthorizedError:
        return {}


def _is_bootstrap_token(payload: dict) -> bool:
    """True for the built-in agent's claimless bootstrap token (startup_steps).

    A user login token carries sub=<username> and the user's role (never
    "agent"), so a user named like the bootstrap subject does not pass.
    """
    return (
        payload.get("sub") == _BOOTSTRAP_TOKEN_SUB
        and payload.get("role") == "agent"
        and payload.get("agent_id") is None
    )


# Server-owned tag marking the agent row the bootstrap token registered. Clients
# cannot set it (forge_agent.py sends tags.builtin=true for EVERY agent it runs).
_BUILTIN_TAG = "_forge_builtin"
# The compose default AGENT_NAME of the built-in agent, for adopting its row
# registered before the marker existed.
_LEGACY_BUILTIN_NAME = "forge-local"


def _is_builtin_agent(agent: BenchmarkAgent | None) -> bool:
    """True for the unmanaged agent row the bootstrap token registered."""
    return bool(agent and not agent.managed and (agent.tags or {}).get(_BUILTIN_TAG) is True)


def _server_owned_builtin_tags(tags: dict | None, *, builtin: bool) -> dict | None:
    """Drop client-supplied built-in markers; set them only for the bootstrap token."""
    if tags is None and not builtin:
        return None
    owned = {k: v for k, v in (tags or {}).items() if k not in ("builtin", _BUILTIN_TAG)}
    if builtin:
        owned.update({"builtin": True, _BUILTIN_TAG: True})
    return owned


def _check_bootstrap_register(db: Session, name: str) -> None:
    """The bootstrap token may create a new agent or re-register the built-in one.

    Upserting another agent's row would let it connect and report as that agent.
    A pre-marker built-in row (legacy name, unmanaged) is adopted once, while no
    marked row exists.
    """
    existing = db.query(BenchmarkAgent).filter(BenchmarkAgent.name == name).first()
    if existing is None or _is_builtin_agent(existing):
        return
    if (
        existing.name == _LEGACY_BUILTIN_NAME
        and not existing.managed
        and not any(_is_builtin_agent(a) for a in db.query(BenchmarkAgent).filter(BenchmarkAgent.managed.is_(False)))
    ):
        if _is_agent_ws_connected(existing.id):
            # A live agent (an external one may use the legacy name) keeps its row.
            raise ConflictError("benchmark_agent", f"Agent '{name}' is connected; not adopting it")
        return
    raise BadRequestError(
        f"Bootstrap token may not re-register agent '{name}'",
        code="AGENT_AUTH_FORBIDDEN",
    )


def _bootstrap_agent_name(claims: dict, db: Session, agent_name: str | None) -> str | None:
    """The bootstrap token writes results only as the built-in agent (or no agent)."""
    if not _is_bootstrap_token(claims) or agent_name is None:
        return agent_name
    agent = db.query(BenchmarkAgent).filter(BenchmarkAgent.name == agent_name).first()
    if not _is_builtin_agent(agent):
        raise BadRequestError(
            f"Bootstrap token may not write results as agent '{agent_name}'",
            code="AGENT_AUTH_FORBIDDEN",
        )
    return agent_name


def _is_builtin_agent_id(agent_id: int) -> bool:
    from database import get_db_context

    with get_db_context() as db:
        return _is_builtin_agent(db.get(BenchmarkAgent, agent_id))


def _agent_ws_authorized(websocket: WebSocket, agent_id: int) -> int | None:
    """Validate the agent WS handshake JWT (M2 + agent-auth layer).

    Reads ``?token=<JWT>`` and verifies it with the same util the HTTP auth path
    uses (services.auth_service.decode_token).

    Two orthogonal layers are honored:
      - BENCHMARK_AGENT_AUTH_REQUIRED (agent-specific, second layer): when ON a
        token is mandatory, must be valid, and must carry an ``agent_id`` claim
        matching the path agent_id — rejection closes 4401. A token with no
        agent_id claim is rejected: it authenticates a caller but does not
        identify an agent.
      - REQUIRE_AUTH (global JWT, M2): when ON a valid token is required —
        rejection closes 4001. When OFF the connection is accepted (local
        no-auth deployments), mirroring AuthMiddleware.

    When the agent flag is OFF but a token is present it is validated anyway (so
    the built-in agent works in both modes), but an invalid token does not reject.

    Returns the WS close code to reject with, or ``None`` if authorized.
    """
    # Header extraction (m1): accept via Sec-WebSocket-Protocol or Authorization header,
    # falling back to query param ?token=
    from collections.abc import Mapping

    from core.config import settings

    token = None
    headers = websocket.headers if isinstance(getattr(websocket, "headers", None), Mapping) else {}
    proto = headers.get("sec-websocket-protocol")
    if proto and isinstance(proto, str):
        for part in proto.split(","):
            candidate = part.strip()
            if candidate and candidate.lower() not in ("bearer", "token", "access_token"):
                token = candidate
                break
    if not token and "authorization" in headers:
        auth_header = str(headers.get("authorization") or "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
    if not token and hasattr(websocket, "query_params"):
        token = websocket.query_params.get("token")

    # Layer 1 — agent-specific auth (close 4401)
    if settings.BENCHMARK_AGENT_AUTH_REQUIRED:
        if not token:
            logger.warning("Agent %d WS rejected: no token (agent auth required)", agent_id)
            return 4401
        from core.errors import UnauthorizedError
        from services.auth_service import decode_token

        try:
            payload = decode_token(token)
        except UnauthorizedError:
            logger.warning("Agent %d WS rejected: invalid token", agent_id)
            return 4401
        # Identity binding (#41 F5). A token WITHOUT an agent_id claim used to
        # skip this check entirely, so any valid token -- a viewer's included --
        # could connect as any agent_id and send heartbeat/progress or flip agent
        # status. Authentication is not identity: when agent auth is required the
        # claim is mandatory, not merely honoured when present.
        token_agent_id = payload.get("agent_id")
        if token_agent_id is None:
            # The built-in agent container connects with the claimless bootstrap
            # token (startup_steps). It may connect only as a built-in agent row.
            if _is_bootstrap_token(payload) and _is_builtin_agent_id(agent_id):
                return None
            logger.warning(
                "Agent %d WS rejected: token carries no agent_id claim (agent auth required)",
                agent_id,
            )
            return 4401
        try:
            claim_matches = int(token_agent_id) == agent_id
        except (TypeError, ValueError):
            logger.warning("Agent %d WS rejected: non-numeric agent_id claim %r", agent_id, token_agent_id)
            return 4401
        if not claim_matches:
            logger.warning("Agent %d WS rejected: token agent_id=%s does not match path", agent_id, token_agent_id)
            return 4401
        # Deleting the agent revokes its tokens. Check version and minter as well.
        if not _agent_token_active(agent_id, payload):
            logger.warning("Agent %d WS rejected: agent is not registered or token revoked", agent_id)
            return 4401
        return None

    # Agent flag OFF but token present — validate but never reject on failure.
    if token:
        try:
            from services.auth_service import decode_token

            decode_token(token)
        except Exception:
            logger.warning("Agent %d WS: invalid token provided (flag off, continuing anyway)", agent_id)

    # Layer 2 — global JWT auth (close 4001)
    if not settings.REQUIRE_AUTH:
        return None
    if not token:
        return 4001
    try:
        from services.auth_service import decode_token

        payload = decode_token(token)
    except Exception:
        return 4001
    # The claimless bootstrap token sits in a shared file; it connects only as the
    # built-in agent (as in layer 1), so it cannot supersede another agent.
    if _is_bootstrap_token(payload) and not _is_builtin_agent_id(agent_id):
        return 4001
    # #186 (bonnyr-f5 r4, INV-10): decode_token validates the signature/expiry
    # only, so this path waved a must-change human admin straight through.
    # (bonnyr-f5 #193 minor: the earlier claim that this was "the one
    # JWT-resolving entry point that skipped the gate" was wrong about the OTHER
    # branch of this same function — the BENCHMARK_AGENT_AUTH_REQUIRED path above
    # also resolves a JWT via decode_token and returns None without the
    # must-change gate. It is safe there only because it additionally requires an
    # agent_id claim, which no route mints for a human, so a must-change admin
    # gets 4401 rather than a pass — but it is not gate-free, so don't describe
    # this branch as unique.)
    # Agent tokens (role=agent) carry no User row and legitimately reach this
    # branch when agent auth is off, so gate ONLY a token that resolves to a real
    # user: refuse if that user owes a password change or no longer resolves
    # (deleted/disabled). Mirrors the POST /api/benchmarks/agents gate above.
    # An agent-bound token (agent_id claim) gets the same binding as Layer 1:
    # only its own agent, and only while that agent is registered.
    if payload.get("role") == "agent":
        token_agent_id = payload.get("agent_id")
        if token_agent_id is None:
            if _is_bootstrap_token(payload) and _is_builtin_agent_id(agent_id):
                return None
            logger.warning("Agent %d WS rejected: role=agent token missing agent_id claim", agent_id)
            return 4401
        try:
            claim_matches = int(token_agent_id) == agent_id
        except (TypeError, ValueError):
            claim_matches = False
        if not claim_matches or not _agent_token_active(agent_id, payload):
            logger.warning(
                "Agent %d WS rejected: token agent_id=%s is not valid/active for this agent",
                agent_id,
                token_agent_id,
            )
            # 4401, not 4001: the token itself is valid but no longer active for this
            # agent, so the agent must re-mint rather than reconnect.
            return 4401
    else:
        from services.auth_service import token_user_state

        ws_user = token_user_state(token)
        if ws_user is None or ws_user.must_change_password:
            logger.warning(
                "Agent %d WS rejected: token owes a password change or does not resolve to an active user",
                agent_id,
            )
            return 4001
    return None


@ws_router.websocket("/ws/benchmarks/agents/{agent_id}")
async def agent_websocket(websocket: WebSocket, agent_id: int):
    """WebSocket endpoint for test client agent connections.

    The agent connects here after registering via POST /api/benchmarks/agents.
    Forge can send commands (run, cancel, status, ping) down this connection.
    The agent sends heartbeats and progress updates back.

    Auth: the agent connects with ``?token=<JWT>``. The WS path is exempt from
    the HTTP AuthMiddleware, so this endpoint validates the token itself.
      - BENCHMARK_AGENT_AUTH_REQUIRED ON  → token + agent_id claim match (close 4401).
      - REQUIRE_AUTH ON (global JWT, M2)  → valid token required (close 4001).
    """
    # #193 (CR-2): _agent_ws_authorized is fully synchronous and calls
    # token_user_state, which opens a SYNC DB session. Run the whole helper off the
    # event loop so the handshake never blocks it (same intent as
    # core/auth_middleware.py's run_in_threadpool(token_user_state, ...)). The
    # helper only reads websocket.query_params and returns a close code — it awaits
    # nothing — so it is safe to run in a thread; the caller still does the async
    # websocket.close() below.
    from starlette.concurrency import run_in_threadpool

    close_code = await run_in_threadpool(_agent_ws_authorized, websocket, agent_id)
    if close_code is not None:
        await websocket.close(code=close_code)
        logger.warning("Agent %d WS rejected: missing/invalid token", agent_id)
        return

    await websocket.accept()
    global _main_loop
    _main_loop = asyncio.get_running_loop()
    previous = _agent_ws_connections.get(agent_id)
    _agent_ws_connections[agent_id] = websocket
    from services.ws_worker_relay import (
        register_agent_presence,
        touch_agent_presence,
        unregister_agent_presence,
    )

    register_agent_presence(agent_id)
    logger.info("Agent %d connected via WebSocket", agent_id)
    if previous is not None and previous is not websocket:
        # One live connection per agent: a second process on the same agent row
        # (or a half-open socket from before a restart) is closed.
        logger.warning("Agent %d: closing the connection this one supersedes", agent_id)
        try:
            await previous.close(code=_WS_CLOSE_SUPERSEDED)
        except Exception:
            pass

    # Mark agent as connected and check for pending runs to dispatch
    db = next(get_db())
    try:
        svc = BenchmarkService(db)
        svc.update_agent_status(agent_id, "connected")
        # A run still RUNNING for this agent was dispatched on a previous
        # connection (or before a backend restart) and can never report back on
        # this one; fail it so it does not block the queue. Runs whose dispatch
        # a route is still sending, or that were already sent on this connection
        # (while the superseded one was closing), are spared.
        in_flight = {rid for rid, owner in list(_run_owner.items()) if owner is _DISPATCHING or owner is websocket}
        interrupted = svc.fail_interrupted_runs_for_agent(agent_id, keep=in_flight)
        for rid in interrupted:
            _run_owner.pop(rid, None)
        if interrupted:
            logger.warning("Agent %d reconnected: failed interrupted runs %s", agent_id, interrupted)
        db.commit()

        await _drain_next_pending_run(svc, agent_id)
    except Exception as e:
        logger.warning("Error checking pending runs on agent connect: %s", e)
    finally:
        db.close()

    try:
        while True:
            raw = await websocket.receive_text()
            touch_agent_presence(agent_id)
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue

            msg_type = msg.get("type", "")

            if msg_type == "check_target_result":
                req_id = str(msg.get("request_id") or "")
                if req_id:
                    with _target_check_lock:
                        waiter = _target_check_waiters.get(req_id)
                        if waiter:
                            evt, holder = waiter
                            holder.update(msg)
                            evt.set()
                    from services.ws_worker_relay import _get_async_redis

                    async_r = _get_async_redis()
                    if async_r is not None:
                        relay_key = f"{_TARGET_CHECK_RELAY_PREFIX}{req_id}"
                        try:
                            await async_r.rpush(relay_key, json.dumps(msg))
                            await async_r.expire(relay_key, 15)
                        except Exception:
                            pass
                continue

            if msg_type == "heartbeat":
                def _do_heartbeat() -> None:
                    db = next(get_db())
                    try:
                        svc = BenchmarkService(db)
                        svc.update_agent_heartbeat(agent_id)
                        svc.update_agent_status(agent_id, _status_for_heartbeat(msg.get("status")))
                        db.commit()
                    except Exception:
                        pass
                    finally:
                        db.close()

                await run_in_threadpool(_do_heartbeat)

            elif msg_type == "progress":
                run_id = msg.get("run_id")
                if run_id:
                    def _check_progress_owned(rid: int) -> bool:
                        db = next(get_db())
                        try:
                            return _agent_owns_run(BenchmarkService(db), agent_id, rid)
                        finally:
                            db.close()

                    try:
                        owned = await run_in_threadpool(_check_progress_owned, int(run_id))
                    except (TypeError, ValueError):
                        owned = False
                    if owned:
                        await broadcast_run_update(int(run_id), msg)

            elif msg_type == "run_completed":
                run_id = msg.get("run_id")
                result_data = msg.get("result")
                preview = json.dumps(result_data)[:500] if result_data else "None"
                logger.info("run_completed payload preview for run #%s: %s", run_id, preview)

                def _ingest_completed() -> int | None:
                    db = next(get_db())
                    try:
                        svc = BenchmarkService(db)
                        svc.update_agent_status(agent_id, "connected")
                        owned = bool(run_id) and _agent_owns_run(svc, agent_id, int(run_id))
                        if owned:
                            _run_owner.pop(int(run_id), None)
                        if owned and result_data and svc.get_run(int(run_id)).status == BenchmarkRunStatus.RUNNING:
                            svc.complete_run_with_aiperf_result(int(run_id), result_data)
                            done = svc.get_run(int(run_id))
                            if done:
                                try:
                                    _stamp_post_run_epp_metrics(db, done)
                                except Exception as m_exc:
                                    logger.debug("Post-run EPP metrics stamp skipped for run #%d: %s", int(run_id), m_exc)
                            logger.info("Run #%d completed by agent %d — result ingested", int(run_id), agent_id)
                            db.commit()
                            return done.run_group_id if done else None
                        db.commit()
                        return -1
                    except Exception as e:
                        logger.error("Error ingesting run_completed for run #%s: %s", run_id, e)
                        db.rollback()
                        return -1
                    finally:
                        db.close()

                group_id_after = await run_in_threadpool(_ingest_completed)
                if group_id_after != -1:
                    db = next(get_db())
                    try:
                        svc = BenchmarkService(db)
                        if group_id_after:
                            await _dispatch_next_group_child(svc, agent_id, group_id_after)
                        else:
                            await _drain_next_pending_run(svc, agent_id)
                    finally:
                        db.close()
                if run_id:
                    await broadcast_run_update(int(run_id), msg)

            elif msg_type == "run_failed":
                run_id = msg.get("run_id")
                error_msg = msg.get("error", "Agent reported failure")

                def _mark_failed() -> int | None:
                    db = next(get_db())
                    try:
                        svc = BenchmarkService(db)
                        svc.update_agent_status(agent_id, "connected")
                        if run_id and _agent_owns_run(svc, agent_id, int(run_id)):
                            _run_owner.pop(int(run_id), None)
                            run = svc.get_run(int(run_id))
                            if run and run.status == BenchmarkRunStatus.RUNNING:
                                run.status = BenchmarkRunStatus.FAILED
                                run.error_message = str(error_msg)[:1000]
                                run.completed_at = datetime.now(UTC)
                                logger.warning("Run #%d failed by agent %d: %s", int(run_id), agent_id, error_msg)
                                if run.run_group_id:
                                    svc.maybe_finalize_run_group(run.run_group_id)
                                db.commit()
                                return run.run_group_id
                        db.commit()
                        return -1
                    except Exception as e:
                        logger.error("Error handling run_failed for run #%s: %s", run_id, e)
                        db.rollback()
                        return -1
                    finally:
                        db.close()

                failed_group_id = await run_in_threadpool(_mark_failed)
                if failed_group_id != -1:
                    db = next(get_db())
                    try:
                        svc = BenchmarkService(db)
                        if failed_group_id:
                            await _dispatch_next_group_child(svc, agent_id, failed_group_id)
                        else:
                            await _drain_next_pending_run(svc, agent_id)
                    finally:
                        db.close()
                if run_id:
                    await broadcast_run_update(int(run_id), msg)

    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.error("Agent WebSocket error for agent %d: %s", agent_id, e)
    finally:
        # Runs dispatched on THIS connection can no longer report back.
        orphaned = {rid for rid, owner in list(_run_owner.items()) if owner is websocket}
        for rid in orphaned:
            _run_owner.pop(rid, None)
        # Only mark the agent disconnected if THIS connection is still the
        # registered one (see _owns_agent_connection): an agent pod restart
        # replaces the registry entry before this old handler's finally runs, and
        # clobbering would pop the new ws from the dispatch registry / flip a live
        # agent to "disconnected".
        registered = _owns_agent_connection(agent_id, websocket)
        mark_db_disconnected = False
        if registered:
            _agent_ws_connections.pop(agent_id, None)
            mark_db_disconnected = unregister_agent_presence(agent_id)
        if mark_db_disconnected or orphaned:
            db = next(get_db())
            try:
                svc = BenchmarkService(db)
                if orphaned:
                    failed = svc.fail_interrupted_runs_for_agent(
                        agent_id,
                        only=orphaned,
                        reason="agent connection closed; run interrupted",
                    )
                    if failed:
                        logger.warning("Agent %d disconnected: failed interrupted runs %s", agent_id, failed)
                if mark_db_disconnected:
                    svc.update_agent_status(agent_id, "disconnected")
                db.commit()
            except Exception:
                pass
            finally:
                db.close()
        logger.info("Agent %d disconnected from WebSocket", agent_id)


async def _drain_next_pending_run(svc: "BenchmarkService", agent_id: int) -> None:
    """Claim and dispatch the agent's earliest pending run, if it has none running."""
    pending_run = svc.get_first_pending_run_for_agent(agent_id)
    if not pending_run:
        return
    group_id = pending_run.run_group_id
    if group_id:
        # Route grouped runs through the SAME gated dispatcher the terminal
        # WS handlers use (MAJOR-2). Its group-guarded atomic claim is the
        # single serialization point, so a connect-drain racing a
        # run_completed/run_failed handler can never leave two children of
        # one group RUNNING — the loser's claim fails the NOT-EXISTS guard.
        # It claims, sends, and reverts the claim on send failure.
        await _dispatch_next_group_child(svc, agent_id, group_id)
        # Reflect the group as RUNNING only once a child is actually running (NIT-D atomic flip).
        if svc.mark_run_group_running_if_pending(group_id):
            svc.db.commit()
    elif svc.claim_pending_run(pending_run.id):
        # Standalone (group-less) run: no siblings, single-row atomic claim.
        svc.db.commit()
        rt_cfg = _build_runtime_run_config(svc.db, pending_run)
        sent = await send_command_to_agent(
            agent_id, {"type": "run", "run_id": pending_run.id, "config": rt_cfg}
        )
        if sent:
            logger.info("Agent %d: dispatched pending run #%d", agent_id, pending_run.id)
        else:
            svc.release_claimed_run(pending_run.id)
            svc.db.commit()


async def _dispatch_next_group_child(svc: "BenchmarkService", agent_id: int, group_id: int) -> None:
    """Atomically claim and dispatch the next pending child of a run-group.

    Closes the gated-dispatch double-dispatch race (H1): two near-simultaneous
    terminal WS messages can both pick the same lowest-id PENDING child. We claim
    the child with a conditional UPDATE (PENDING→RUNNING) and only dispatch if this
    handler won the claim (rowcount == 1) — so aiperf is invoked exactly once. If
    the WS send fails after a winning claim, revert the child to PENDING so a later
    terminal event (or reconnect) can re-dispatch it; otherwise it would wedge as a
    RUNNING child no agent is executing.
    """
    nxt = svc.get_next_pending_group_run(group_id)
    if not nxt:
        # Group finished! Handle sequential Picker A/B restore or Arm A -> Arm B transition.
        from models.benchmark import BenchmarkRunGroup, BenchmarkTarget, ProxyDeployment

        done_group = svc.db.get(BenchmarkRunGroup, group_id)
        done_tags = (done_group.tags or {}) if done_group else {}
        if done_tags.get("_restore_hcl_after") and done_group and done_group.target_id and done_group.proxy_id:
            tgt_restore = svc.db.get(BenchmarkTarget, done_group.target_id)
            dep_restore = svc.db.get(ProxyDeployment, done_group.proxy_id)
            if tgt_restore and dep_restore and dep_restore.proxy_type == "f5-bnk-epp":
                try:
                    await run_in_threadpool(reset_f5_epp_picker, svc.db, tgt_restore, dep_restore)
                    svc.db.commit()
                except Exception as exc:
                    logger.warning("Post-benchmark HCL picker restore skipped for group %d: %s", group_id, exc)

        next_ab_id = done_tags.get("_next_ab_group_id")
        if next_ab_id:
            next_group = svc.db.get(BenchmarkRunGroup, int(next_ab_id))
            if next_group and next_group.status == BenchmarkRunStatus.PENDING:
                ng_tags = dict(next_group.tags or {})
                tgt = svc.db.get(BenchmarkTarget, next_group.target_id) if next_group.target_id else None
                dep = svc.db.get(ProxyDeployment, next_group.proxy_id) if next_group.proxy_id else None
                switch_spec = ng_tags.get("_switch_epp_picker")
                if isinstance(switch_spec, dict) and tgt and dep and dep.proxy_type == "f5-bnk-epp":
                    try:
                        await run_in_threadpool(
                            lambda: patch_f5_epp_picker(
                                svc.db,
                                tgt,
                                dep,
                                picker_type=str(switch_spec.get("picker_type") or "linear-weighted-picker"),
                                weights=switch_spec.get("weights"),
                            )
                        )
                        svc.db.commit()
                    except Exception as sw_exc:
                        logger.error("Failed to switch F5EPP picker before Arm B group %d: %s", next_group.id, sw_exc)
                        next_group.status = BenchmarkRunStatus.FAILED
                        next_group.error_message = f"Failed to switch F5EPP picker before Arm B: {sw_exc}"
                        next_group.completed_at = datetime.now(UTC)
                        for child in next_group.runs:
                            child.status = BenchmarkRunStatus.FAILED
                            child.error_message = next_group.error_message
                            child.completed_at = datetime.now(UTC)
                        svc.db.commit()
                        await _drain_next_pending_run(svc, agent_id)
                        return

                if ng_tags.get("_reset_prefix_cache") and tgt:
                    await run_in_threadpool(reset_model_server_prefix_cache, svc.db, tgt)

                if tgt and dep and dep.proxy_type == "f5-bnk-epp":
                    fresh_pre = await run_in_threadpool(_capture_epp_metrics_pre, svc.db, tgt, dep)
                    if fresh_pre:
                        for child in next_group.runs:
                            ctags = dict(child.tags or {})
                            ctags["_epp_metrics_pre"] = fresh_pre
                            child.tags = ctags
                        svc.db.commit()

                await _dispatch_next_group_child(svc, agent_id, next_group.id)
                if svc.mark_run_group_running_if_pending(next_group.id):
                    svc.db.commit()
                return
        await _drain_next_pending_run(svc, agent_id)
        return
    nxt_id = nxt.id
    nxt_config = _build_runtime_run_config(svc.db, nxt)
    # Capture fresh :9090/metrics baseline right before each child run on f5-bnk-epp
    if nxt.proxy == "f5-bnk-epp" and nxt.target_id and nxt.proxy_deployment_id:
        from models.benchmark import BenchmarkTarget, ProxyDeployment

        tgt_c = svc.db.get(BenchmarkTarget, nxt.target_id)
        dep_c = svc.db.get(ProxyDeployment, nxt.proxy_deployment_id)
        if tgt_c and dep_c:
            fresh_child_pre = await run_in_threadpool(_capture_epp_metrics_pre, svc.db, tgt_c, dep_c)
            if fresh_child_pre:
                ctags = dict(nxt.tags or {})
                ctags["_epp_metrics_pre"] = fresh_child_pre
                nxt.tags = ctags
                svc.db.commit()
    # Group-guarded atomic claim (MAJOR-2 / MAJOR-A): only claim if NO sibling of this group
    # is already RUNNING. This is the single serialization point shared with the
    # connect-drain (which routes through here for grouped runs), so two children
    # of one group can never both be RUNNING — even if the two paths pick different
    # sibling rows, the second claim fails the NOT-EXISTS guard and skips.
    if not svc.claim_pending_run(nxt_id, group_id=group_id):
        # Lost the race — a sibling is already claimed/RUNNING, or another handler
        # already claimed and dispatched this child.
        return
    # MINOR-B: Persist the claim BEFORE the awaited network send, freeing the connection/row lock.
    svc.db.commit()
    sent = await send_command_to_agent(agent_id, {"type": "run", "run_id": nxt_id, "config": nxt_config})
    if sent:
        logger.info("Gated dispatch: claimed+sent next run #%d of group %d", nxt_id, group_id)
    else:
        # Undo the claim so the child can be re-dispatched later.
        svc.release_claimed_run(nxt_id)
        svc.db.commit()
        logger.warning("Gated dispatch: send failed for run #%d, reverted to pending", nxt_id)


async def send_command_to_agent(agent_id: int, command: dict, *, _local_only: bool = False) -> bool:
    """Send a command to a connected agent (local WS or cross-worker Redis relay).

    A "run" command records its connection in _run_owner (before the await, so
    no other handler observes the run without an owner).
    """
    ws = _agent_ws_connections.get(agent_id)
    if not ws:
        if _local_only:
            return False
        from services.ws_worker_relay import relay_agent_command_async

        return await relay_agent_command_async(agent_id, command, timeout=_DISPATCH_TIMEOUT_S)
    run_id = command.get("run_id") if command.get("type") == "run" else None
    if run_id is not None:
        _run_owner[run_id] = ws
    try:
        await ws.send_text(json.dumps(command))
        from services.ws_worker_relay import touch_agent_presence

        touch_agent_presence(agent_id)
        return True
    except Exception:
        if run_id is not None and _run_owner.get(run_id) is ws:
            _run_owner.pop(run_id, None)
        return False


_DISPATCH_TIMEOUT_S = 15


class _DispatchAttempt:
    """Hand-off between dispatch_to_agent (worker thread) and its queued send."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.started = False
        self.abandoned = False


async def _send_unless_abandoned(agent_id: int, command: dict, attempt: _DispatchAttempt) -> bool:
    with attempt.lock:
        if attempt.abandoned:
            return False
        attempt.started = True
    return await send_command_to_agent(agent_id, command)


def dispatch_to_agent(agent_id: int, command: dict) -> bool:
    """Dispatch a command to an agent from a SYNC route handler, reliably.

    The agent's WebSocket lives in uvicorn's main event loop. Running
    ``send_command_to_agent`` in a freshly-created loop (the old approach) is
    undefined — it worked intermittently and otherwise dropped the command,
    leaving runs stuck in 'pending'. Schedule the send on the loop that owns the
    socket and wait for the result.

    On timeout: a send that has not started is abandoned (it will never write)
    and False lets the caller release its claim. A send already writing may
    still land, so True keeps the claim; the run's completion/failure or its
    connection's teardown settles it.
    """
    loop = _main_loop
    if loop is not None and loop.is_running():
        attempt = _DispatchAttempt()
        try:
            fut = asyncio.run_coroutine_threadsafe(_send_unless_abandoned(agent_id, command, attempt), loop)
            try:
                return bool(fut.result(timeout=_DISPATCH_TIMEOUT_S))
            except TimeoutError:
                with attempt.lock:
                    if not attempt.started:
                        attempt.abandoned = True
                        return False
                logger.warning(
                    "Agent %d: send of %s still in progress after timeout; keeping claim", agent_id, command.get("type")
                )
                return True
        except Exception:
            return False
    # No local loop captured yet on this worker — try synchronous cross-worker Redis relay.
    from services.ws_worker_relay import relay_agent_command_sync

    return relay_agent_command_sync(agent_id, command, timeout=_DISPATCH_TIMEOUT_S)


async def _close_agent_ws(ws: WebSocket) -> None:
    try:
        await ws.close(code=4401)
    except Exception:
        pass


def close_agent_connection(agent_id: int) -> None:
    """Drop an agent's live WebSocket (close 4401) from a SYNC route handler.

    Deleting an agent or rotating its token revokes earlier credentials; without
    this an already-open socket would keep working until it reconnected.
    Popping the entry denies the socket immediately, and scheduling the close
    without awaiting the 5s timeout avoids blocking route threads if the loop is busy.
    """
    from services.ws_worker_relay import publish_agent_close

    publish_agent_close(agent_id)
    ws = _agent_ws_connections.pop(agent_id, None)
    if ws is None:
        return
    loop = _main_loop
    if loop is not None and loop.is_running():
        try:
            asyncio.run_coroutine_threadsafe(_close_agent_ws(ws), loop)
        except Exception:
            logger.warning("Could not close WebSocket for agent %d", agent_id)


# ============================================================================
# WebSocket — Dashboard run progress watchers
# ============================================================================

_run_ws_connections: dict[int, set[WebSocket]] = {}


@ws_router.websocket("/ws/benchmarks/runs/{run_id}")
async def run_progress_ws(websocket: WebSocket, run_id: int):
    """WebSocket for dashboard clients watching a benchmark run's progress.

    Auth: ``?token=<JWT>``. The /ws/ path is exempt from the HTTP AuthMiddleware,
    so this endpoint validates the token itself (same gate as pod exec/logs).
    """
    from routes.k8s_websocket import _validate_ws_token

    if not await _validate_ws_token(websocket, websocket.query_params.get("token")):
        return
    await websocket.accept()
    if run_id not in _run_ws_connections:
        _run_ws_connections[run_id] = set()
    _run_ws_connections[run_id].add(websocket)

    try:
        while True:
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        pass
    finally:
        _run_ws_connections.get(run_id, set()).discard(websocket)
        if run_id in _run_ws_connections and not _run_ws_connections[run_id]:
            del _run_ws_connections[run_id]


async def broadcast_run_update(run_id: int, message: dict, *, _local_only: bool = False) -> None:
    """Broadcast an update to all dashboard clients watching a run (across all workers)."""
    if not _local_only:
        from services.ws_worker_relay import publish_run_update_cross_worker

        publish_run_update_cross_worker(run_id, message)
    connections = _run_ws_connections.get(run_id, set())
    if not connections:
        return
    payload = json.dumps(message)
    disconnected = set()
    for ws in connections:
        try:
            await ws.send_text(payload)
        except Exception:
            disconnected.add(ws)
    for ws in disconnected:
        connections.discard(ws)


def _parse_tags_param(raw: str | None) -> dict | None:
    """The ``tags`` query parameter: a JSON object of string values."""
    if not raw:
        return None
    try:
        tags = json.loads(raw)
    except ValueError as exc:
        raise BadRequestError("tags must be a JSON object", code="INVALID_TAGS") from exc
    if not isinstance(tags, dict):
        raise BadRequestError("tags must be a JSON object", code="INVALID_TAGS")
    return {str(k): str(v) for k, v in tags.items()}
