"""
Dedicated Security Plane & NVIDIA DOCA Argus Runtime Containment API (v4.9.0).

Provides real-data-backed L2–L7 security posture across user-readable clusters
without blocking on offline/unreachable clusters, plus an authenticated
4-step closed-loop NVIDIA DOCA Argus runtime containment webhook and status API.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Body, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core.cache import cache
from core.errors import ForbiddenError, NotFoundError, handle_route_errors
from database import get_db, release_db_session
from models import (
    BnkClusterConfig,
    Dpu,
    EgressConfiguration,
    FirewallPolicy,
    KubernetesCluster,
    SnatPool,
    User,
)
from routes.auth import (
    ROLE_ADMIN,
    check_cluster_mutable,
    effective_role,
    is_cluster_mutable,
    is_cluster_readable,
    require_operator,
    require_viewer,
)
from services.bnk.a2a_discovery import discover_a2a_agents
from services.bnk.fetch import fetch_all_bnk_data
from services.bnk.topology import analyze_topology
from services.dpf import detect_dpf
from services.kubernetes._resources import resolve_resource_type
from services.kubernetes_service import KubernetesService
from services.llm_observability_service import LlmObservabilityService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/security", tags=["security"])

_ARGUS_REDIS_KEY = "security:argus:state:v1"
_ARGUS_TTL_SECONDS = 86400
_POSTURE_CACHE_TTL_SEC = 20
_CLUSTER_INSPECT_TIMEOUT_SEC = 5.0
_MAX_TIMELINE_EVENTS = 50
_MAX_RECENT_DECISIONS = 60

_ARGUS_LOCK = threading.Lock()
_ARGUS_MEM_STATE: dict[str, Any] = {
    "expires_mono": 0.0,
    "quarantines": {},
    "timeline": [],
}

_SECRET_KEY_RE = re.compile(
    r"(authorization|bearer|token|secret|password|passwd|api[-_]?key|virtual[-_]?key|private[-_]?key|cookie)",
    re.IGNORECASE,
)
_SECRET_VAL_RE = re.compile(
    r"(Bearer\s+[A-Za-z0-9._~+/=-]+|f5vk_[A-Za-z0-9_-]+|bnk_[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]{10,}|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_COST_KEYS = frozenset(
    {
        "cost",
        "cost_usd",
        "cost_no_cache_usd",
        "cost_usd_micros",
        "cost_no_cache_usd_micros",
        "total_cost",
    }
)

DataplaneMode = Literal["dpu_bf3_zerotrust", "dpu_bf3_trusted", "multus_dpdk", "standard"]
SecurityVerdict = Literal[
    "403_TOOL_RBAC",
    "403_EGRESS_DLP",
    "429_LOOP_GUARD",
    "401_UNAUTH",
    "ARGUS_QUARANTINE",
    "200_GOVERNED",
]
ArgusSeverity = Literal["critical", "high", "warning"]


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------


class SecurityPostureSummary(BaseModel):
    protected_agents_count: int = 0
    active_guardrails_count: int = 0
    blocked_calls_24h: int = 0
    loop_throttles_24h: int = 0
    isolated_clusters_count: int = 0
    active_argus_quarantines: int = 0


class ClusterSecurityPosture(BaseModel):
    id: int
    name: str
    provider: str
    reachable: bool
    dataplane_mode: DataplaneMode
    multus_nads: int = 0
    multus_nad_names: list[str] = Field(default_factory=list)
    vlans_count: int = 0
    fw_policies: int = 0
    net_policies: int = 0
    irules: int = 0
    persistence_profiles: int = 0
    mcp_persistence_profiles: int = 0
    ddos_enabled: bool = False
    egress_snat_count: int = 0
    discovered_agents_count: int = 0


class SecurityDecisionEvent(BaseModel):
    id: str
    timestamp: str
    cluster_id: int | None = None
    cluster_name: str
    verdict: SecurityVerdict
    http_status: int
    layer: str
    caller_identity: str
    target: str
    session_id: str
    raw_payload: dict[str, Any] = Field(default_factory=dict)


class SecurityPostureResponse(BaseModel):
    summary: SecurityPostureSummary
    clusters: list[ClusterSecurityPosture]
    recent_decisions: list[SecurityDecisionEvent]
    updated_at: str


class ArgusContainmentStep(BaseModel):
    key: Literal["step1_detect", "step2_correlate", "step3_quarantine", "step4_sever"]
    title: str
    detail: str
    status: Literal["completed", "pending", "simulated"] = "completed"
    timestamp: str


class ArgusQuarantineRecord(BaseModel):
    event_id: str
    timestamp: str
    cluster_id: int | None = None
    cluster_name: str
    namespace: str
    pod_name: str
    node_name: str
    dpu_id: str
    detection_type: str
    severity: ArgusSeverity
    process_cmd: str
    pool_name: str
    active_sessions_reset: int = 0
    simulation: bool = False
    triggered_by: str
    steps: list[ArgusContainmentStep]


class ArgusStatusResponse(BaseModel):
    integration_status: Literal["healthy", "quarantine_active"]
    posture: Literal["nominal", "containment_active"]
    webhook_endpoint: str = "POST /api/security/argus/events"
    webhook_auth: str = "Bearer <operator-or-admin-jwt | bnk_api_token>"
    ttl_seconds: int = _ARGUS_TTL_SECONDS
    active_quarantines_count: int = 0
    quarantined_workloads: list[ArgusQuarantineRecord] = Field(default_factory=list)
    timeline_events: list[ArgusQuarantineRecord] = Field(default_factory=list)
    updated_at: str


class ArgusAlertRequest(BaseModel):
    cluster_id: int | None = None
    cluster_name: str | None = Field(default=None, max_length=255)
    namespace: str = Field(default="default", max_length=253)
    pod_name: str = Field(..., min_length=1, max_length=253)
    node_name: str | None = Field(default=None, max_length=253)
    dpu_id: str | None = Field(default=None, max_length=128)
    detection_type: str = Field(..., min_length=1, max_length=255)
    severity: ArgusSeverity = "critical"
    process_cmd: str | None = Field(default=None, max_length=512)
    pool_name: str | None = Field(default=None, max_length=253)
    active_sessions_reset: int = Field(default=0, ge=0, le=1_000_000)
    simulation: bool = False


class ArgusResetRequest(BaseModel):
    cluster_id: int | None = None
    pod_name: str | None = None


# ---------------------------------------------------------------------------
# Redaction & State Helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _scrub_str(val: str) -> str:
    return _SECRET_VAL_RE.sub("[REDACTED]", val)


def _redact_payload(obj: Any, _depth: int = 0) -> Any:
    if _depth > 6:
        return "[TRUNCATED]"
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            k_str = str(k)
            if k_str.lower() in _COST_KEYS:
                continue
            if _SECRET_KEY_RE.search(k_str):
                out[k_str] = "[REDACTED]"
            else:
                out[k_str] = _redact_payload(v, _depth + 1)
        return out
    if isinstance(obj, list):
        return [_redact_payload(item, _depth + 1) for item in obj[:50]]
    if isinstance(obj, str):
        return _scrub_str(obj)
    return obj


def _load_argus_state() -> dict[str, Any]:
    raw = cache.get(_ARGUS_REDIS_KEY)
    if isinstance(raw, dict) and isinstance(raw.get("quarantines"), dict):
        return {
            "quarantines": dict(raw.get("quarantines") or {}),
            "timeline": list(raw.get("timeline") or []),
        }
    now_mono = time.monotonic()
    with _ARGUS_LOCK:
        if _ARGUS_MEM_STATE["expires_mono"] > now_mono:
            return copy.deepcopy(
                {
                    "quarantines": _ARGUS_MEM_STATE["quarantines"],
                    "timeline": _ARGUS_MEM_STATE["timeline"],
                }
            )
        _ARGUS_MEM_STATE["quarantines"] = {}
        _ARGUS_MEM_STATE["timeline"] = []
        return {"quarantines": {}, "timeline": []}


def _save_argus_state(state: dict[str, Any]) -> None:
    payload = {
        "quarantines": state.get("quarantines") or {},
        "timeline": (state.get("timeline") or [])[:_MAX_TIMELINE_EVENTS],
        "updated_at": _now_iso(),
    }
    with _ARGUS_LOCK:
        _ARGUS_MEM_STATE["expires_mono"] = time.monotonic() + _ARGUS_TTL_SECONDS
        _ARGUS_MEM_STATE["quarantines"] = copy.deepcopy(payload["quarantines"])
        _ARGUS_MEM_STATE["timeline"] = copy.deepcopy(payload["timeline"])
    cache.set(_ARGUS_REDIS_KEY, payload, ttl_seconds=_ARGUS_TTL_SECONDS)
    cache.delete_pattern("security:posture:*")


def _is_global_admin(user: User) -> bool:
    return effective_role(user) == ROLE_ADMIN and getattr(user, "request_project_ids", None) is None


def _filter_argus_for_clusters(
    state: dict[str, Any],
    readable_cluster_ids: set[int],
    is_global_admin: bool,
    filter_cluster_id: int | None = None,
) -> tuple[list[ArgusQuarantineRecord], list[ArgusQuarantineRecord]]:
    def _visible(item: dict[str, Any]) -> bool:
        cid = item.get("cluster_id")
        if filter_cluster_id is not None and cid != filter_cluster_id:
            return False
        if cid is None:
            return is_global_admin
        if is_global_admin:
            return True
        return int(cid) in readable_cluster_ids

    quarantines = [
        ArgusQuarantineRecord.model_validate(v)
        for v in (state.get("quarantines") or {}).values()
        if isinstance(v, dict) and _visible(v)
    ]
    quarantines.sort(key=lambda r: r.timestamp, reverse=True)

    timeline = [
        ArgusQuarantineRecord.model_validate(v)
        for v in (state.get("timeline") or [])
        if isinstance(v, dict) and _visible(v)
    ]
    timeline.sort(key=lambda r: r.timestamp, reverse=True)
    return quarantines, timeline[:_MAX_TIMELINE_EVENTS]


# ---------------------------------------------------------------------------
# Cluster Posture & Observability Collection
# ---------------------------------------------------------------------------


def _is_mcp_persistence(res: dict[str, Any]) -> bool:
    raw = json.dumps(res.get("spec") or {}, default=str).upper()
    name = str((res.get("metadata") or {}).get("name") or "").upper()
    return "MODEL_CONTEXT_PROTOCOL" in raw or "MCP" in raw or "MCP" in name


def _is_cluster_reachable_fast(cluster_snap: dict[str, Any]) -> tuple[bool, bool]:
    """Return (is_reachable, has_definitive_snapshot) without blocking."""
    cid = cluster_snap["id"]
    reach_snap = cache.get(f"reachability:state:cluster:{cid}")
    if isinstance(reach_snap, dict) and reach_snap.get("state"):
        state_val = str(reach_snap.get("state")).lower()
        return state_val != "unreachable", True

    conn_status = str(cluster_snap.get("connectivity_status") or "").lower()
    if conn_status == "unreachable":
        return False, True

    api_srv = str(cluster_snap.get("api_server") or "").strip()
    if not cluster_snap.get("has_kubeconfig"):
        return conn_status in ("connected", "reachable", "partial"), True
    if api_srv:
        host = (urlparse(api_srv).hostname or "").lower()
        if host.endswith(".invalid") or host in ("example.invalid", "invalid"):
            return False, True

    return True, False


def _detect_dataplane_mode(
    cluster_snap: dict[str, Any],
    dpf_detected: bool,
    dpf_zero_trust: bool,
    nodes_map: dict[str, Any],
    multus_nads_count: int,
    bnk_data: dict[str, Any] | None,
) -> DataplaneMode:
    if dpf_zero_trust or cluster_snap.get("has_bnk_dpu_config") or cluster_snap.get("dpu_count", 0) > 0:
        return "dpu_bf3_zerotrust"
    if dpf_detected:
        return "dpu_bf3_trusted"

    profile = str(cluster_snap.get("detected_platform_profile") or "").lower()
    if "zerotrust" in profile or "zero-trust" in profile or "dpf" in profile:
        return "dpu_bf3_zerotrust"
    if "dpu" in profile or "bf3" in profile or "bluefield" in profile:
        return "dpu_bf3_trusted"

    for node in (nodes_map or {}).values():
        labels = (node or {}).get("labels") or {}
        label_keys = " ".join(f"{k}={v}".lower() for k, v in labels.items())
        if "dpu.nvidia.com" in label_keys or "dpf.nvidia.com" in label_keys:
            return "dpu_bf3_zerotrust"
        if "bluefield" in label_keys or "doca" in label_keys or "pci-15b3" in label_keys:
            return "dpu_bf3_trusted"

    caps = cluster_snap.get("platform_capabilities") or {}
    prereqs = [str(p).lower() for p in (cluster_snap.get("enabled_prerequisites") or [])]
    has_multus_cap = bool(
        multus_nads_count > 0
        or "multus" in prereqs
        or (isinstance(caps, dict) and (caps.get("multus") or caps.get("sriov") or caps.get("dpdk")))
    )
    if not has_multus_cap and isinstance(bnk_data, dict):
        tmm_pods = ((bnk_data.get("classified_pods") or {}).get("tmm")) or []
        for pod in tmm_pods:
            ann = (pod.get("annotations") or {}) if isinstance(pod, dict) else {}
            if any("multus" in str(k).lower() or "cncf.io/networks" in str(k).lower() for k in ann):
                has_multus_cap = True
                break

    if has_multus_cap:
        return "multus_dpdk"
    return "standard"


def _fetch_optional_crd_list(k8s_service: KubernetesService, api_client: Any, cid: int, rt_key: str) -> list[dict]:
    cache_key = f"security:crd:{cid}:{rt_key}"
    cached = cache.get(cache_key)
    if isinstance(cached, list):
        return cached
    try:
        rt = resolve_resource_type(k8s_service.db, cid, rt_key)
        items = [i for i in k8s_service._fetch_from_k8s(api_client, rt, None, None) if isinstance(i, dict)]
        cache.set(cache_key, items, ttl_seconds=60)
        return items
    except Exception:
        cache.set(cache_key, [], ttl_seconds=30)
        return []


def _inspect_single_cluster(cluster_snap: dict[str, Any]) -> tuple[ClusterSecurityPosture, int]:
    """Inspect a single cluster's L2–L7 security posture; returns (posture, guardrail_contribution)."""
    cid = cluster_snap["id"]
    provider = (
        cluster_snap.get("cloud_provider")
        or cluster_snap.get("detected_platform_provider")
        or ("bare-metal" if cluster_snap.get("dpu_count", 0) > 0 else "kubernetes")
    )
    reachable, definitive = _is_cluster_reachable_fast(cluster_snap)

    cached_bnk = cache.get(f"bnk:data:{cid}:all:True") or cache.get(f"bnk:data:{cid}:all:False")
    cached_dpf = cache.get(f"dpf:detect:{cid}")
    bnk_data: dict[str, Any] | None = cached_bnk if isinstance(cached_bnk, dict) else None
    dpf_info: dict[str, Any] | None = cached_dpf if isinstance(cached_dpf, dict) else None
    ddos_items: list[dict] = []
    nad_items: list[dict] = []

    if reachable and cluster_snap.get("has_kubeconfig"):
        from database import SessionLocal

        try:
            with SessionLocal() as thread_db:
                k8s_svc = KubernetesService(thread_db)
                if not definitive:
                    conn = k8s_svc.test_connection(cid)
                    if not isinstance(conn, dict) or not conn.get("success"):
                        reachable = False
                if reachable:
                    if bnk_data is None:
                        try:
                            bnk_data = fetch_all_bnk_data(k8s_svc, cid, include_nodes=True)
                        except Exception:
                            bnk_data = None
                    if dpf_info is None:
                        try:
                            dpf_info = detect_dpf(k8s_svc, cid)
                        except Exception:
                            dpf_info = None
                    try:
                        cluster_obj = k8s_svc.get_cluster(cid)
                        api_client = k8s_svc.load_kubeconfig(cluster_obj)
                        ddos_items = _fetch_optional_crd_list(k8s_svc, api_client, cid, "f5bigddosglobal")
                        nad_items = _fetch_optional_crd_list(
                            k8s_svc, api_client, cid, "networkattachmentdefinition"
                        )
                    except Exception:
                        pass
        except Exception as exc:
            logger.debug("Security posture live K8s inspect skipped for cluster %s: %s", cid, exc)
            if not definitive:
                reachable = False

    resources = (bnk_data or {}).get("resources") or {}
    nodes_map = (bnk_data or {}).get("nodes") or {}

    f5_fw = len(resources.get("f5bigfwpolicy") or [])
    sec_pol = len(resources.get("secpolicy") or []) + len(resources.get("bnksecpolicy") or [])
    fw_total = (f5_fw + sec_pol) or int(cluster_snap.get("db_fw_count") or 0)

    net_pol = len(resources.get("netpolicy") or []) + len(resources.get("bnknetpolicy") or [])
    irules = len(resources.get("f5bigcneirule") or [])

    pers_list = [p for p in (resources.get("f5bigpersistenceprofile") or []) if isinstance(p, dict)]
    pers_total = len(pers_list)
    mcp_pers = sum(1 for p in pers_list if _is_mcp_persistence(p))

    ddos_count = len(ddos_items)
    ddos_enabled = ddos_count > 0

    nad_names = sorted(
        {
            str((n.get("metadata") or {}).get("name") or "")
            for n in nad_items
            if isinstance(n, dict) and (n.get("metadata") or {}).get("name")
        }
    )
    for inf in resources.get("infra") or []:
        if isinstance(inf, dict):
            for na in (inf.get("spec") or {}).get("networkAttachments") or []:
                na_name = str((na or {}).get("name") or "") if isinstance(na, dict) else ""
                if na_name and na_name not in nad_names:
                    nad_names.append(na_name)

    spk_vlans = len(resources.get("f5spkvlan") or [])
    infra_vlans = sum(
        len((inf.get("spec") or {}).get("vlans") or [])
        for inf in (resources.get("infra") or [])
        if isinstance(inf, dict)
    )
    vlans_count = (spk_vlans + infra_vlans) or int(cluster_snap.get("db_vlan_count") or 0)

    egress_gw = len(resources.get("egressgateway") or []) + len(resources.get("f5spkegress") or [])
    snat_pools = len(resources.get("f5spksnatpool") or [])
    gs_egress = sum(
        len((gs.get("spec") or {}).get("egressConfigs") or []) + len((gs.get("spec") or {}).get("snatPools") or [])
        for gs in (resources.get("gatewaysettings") or [])
        if isinstance(gs, dict)
    )
    egress_snat_count = (egress_gw + snat_pools + gs_egress) or int(cluster_snap.get("db_egress_snat_count") or 0)

    discovered_agents = 0
    if isinstance(bnk_data, dict) and resources:
        try:
            topo = analyze_topology(bnk_data)
            gw_list = topo.get("gateways", []) if isinstance(topo, dict) else (topo if isinstance(topo, list) else [])
            discovered_agents = len(discover_a2a_agents(bnk_data, gw_list, probe=False))
        except Exception:
            discovered_agents = 0

    dpf_detected = bool((dpf_info or {}).get("detected"))
    dpf_zero_trust = bool(
        dpf_detected and (((dpf_info or {}).get("dpuclusters") or 0) > 0 or ((dpf_info or {}).get("operator") or {}).get("configured"))
    )
    dp_mode = _detect_dataplane_mode(
        cluster_snap=cluster_snap,
        dpf_detected=dpf_detected,
        dpf_zero_trust=dpf_zero_trust,
        nodes_map=nodes_map,
        multus_nads_count=len(nad_names),
        bnk_data=bnk_data,
    )

    guardrail_total = fw_total + net_pol + irules + mcp_pers + ddos_count

    return (
        ClusterSecurityPosture(
            id=cid,
            name=cluster_snap["name"],
            provider=provider,
            reachable=reachable,
            dataplane_mode=dp_mode,
            multus_nads=len(nad_names),
            multus_nad_names=nad_names,
            vlans_count=vlans_count,
            fw_policies=fw_total,
            net_policies=net_pol,
            irules=irules,
            persistence_profiles=pers_total,
            mcp_persistence_profiles=mcp_pers,
            ddos_enabled=ddos_enabled,
            egress_snat_count=egress_snat_count,
            discovered_agents_count=discovered_agents,
        ),
        guardrail_total,
    )


def _parse_json_safe(raw: str) -> dict[str, Any]:
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"body": parsed}
    except Exception:
        return {"raw": raw[:1000]}


def _classify_log_row(row: dict[str, Any]) -> SecurityDecisionEvent | None:
    status_str = str(row.get("status") or "").strip()
    try:
        http_status = int(status_str)
    except ValueError:
        return None

    req_dict = _parse_json_safe(str(row.get("req_body") or ""))
    resp_dict = _parse_json_safe(str(row.get("resp_body") or ""))
    msg = str(row.get("message") or "")
    combined_lower = f"{msg} {json.dumps(req_dict, default=str)} {json.dumps(resp_dict, default=str)}".lower()

    if http_status == 401:
        verdict: SecurityVerdict = "401_UNAUTH"
        layer = "L7 Inbound Auth · Virtual Key / JWT"
    elif http_status == 403:
        if any(tok in combined_lower for tok in ("dlp", "egress", "outbound", "snat", "pii", "exfil")):
            verdict = "403_EGRESS_DLP"
            layer = "L7 Governed Egress · OAuth & DLP"
        else:
            verdict = "403_TOOL_RBAC"
            layer = "L7 MCP JSON-RPC · Tool RBAC"
    elif http_status == 429:
        verdict = "429_LOOP_GUARD"
        layer = "L4–L7 Multi-ENI dSSM · Loop Guard"
    elif 200 <= http_status < 300:
        verdict = "200_GOVERNED"
        layer = "L7 Governed AI & MCP Plane"
    else:
        return None

    caller = str(
        req_dict.get("principal_id")
        or req_dict.get("tenant")
        or req_dict.get("org_id")
        or "governed-client"
    )
    if caller == "governed-client" and msg.startswith("[") and "]" in msg:
        caller = msg[1 : msg.index("]")]

    target = str(row.get("model") or req_dict.get("model") or resp_dict.get("served_model") or "ai-gateway")
    session_id = str(req_dict.get("request_id") or f"obs-{row.get('ts_ns') or int(time.time() * 1000)}")
    ts = str(row.get("ts") or _now_iso())
    cid = row.get("cluster_id")
    cname = str(row.get("cluster_name") or (f"cluster-{cid}" if cid else "fleet"))

    redacted = _redact_payload(
        {
            "message": msg,
            "http_status": http_status,
            "latency_ms": row.get("latency_ms"),
            "request": req_dict,
            "response": resp_dict,
        }
    )

    return SecurityDecisionEvent(
        id=f"obs-{cid}-{session_id}-{http_status}",
        timestamp=ts,
        cluster_id=int(cid) if cid is not None else None,
        cluster_name=cname,
        verdict=verdict,
        http_status=http_status,
        layer=layer,
        caller_identity=_scrub_str(caller),
        target=_scrub_str(target),
        session_id=_scrub_str(session_id),
        raw_payload=redacted if isinstance(redacted, dict) else {},
    )


def _collect_observability_security(
    reachable_clusters: list[ClusterSecurityPosture],
) -> tuple[int, int, list[SecurityDecisionEvent]]:
    if not reachable_clusters:
        return 0, 0, []

    svc = LlmObservabilityService()
    blocked_24h = 0
    throttled_24h = 0
    seen_ids: set[str] = set()
    events: list[SecurityDecisionEvent] = []

    def _pull_cluster(cl: ClusterSecurityPosture) -> tuple[int, int, list[SecurityDecisionEvent]]:
        c_blocked = 0
        c_throttled = 0
        c_events: list[SecurityDecisionEvent] = []
        c_seen: set[str] = set()

        for st_code in ("401", "403", "429"):
            try:
                res = svc.logs(cl.id, "24h", status=st_code, limit=100)
            except Exception:
                res = {"available": False}
            if not isinstance(res, dict) or not res.get("available"):
                continue
            rows = res.get("rows") or []
            if st_code in ("401", "403"):
                c_blocked += len(rows)
            elif st_code == "429":
                c_throttled += len(rows)
            for r in rows[:20]:
                if isinstance(r, dict):
                    r.setdefault("cluster_id", cl.id)
                    r.setdefault("cluster_name", cl.name)
                    ev = _classify_log_row(r)
                    if ev and ev.id not in c_seen:
                        c_seen.add(ev.id)
                        c_events.append(ev)

        try:
            gov_res = svc.logs(cl.id, "24h", status="200", limit=15)
        except Exception:
            gov_res = {"available": False}
        if isinstance(gov_res, dict) and gov_res.get("available"):
            for r in (gov_res.get("rows") or [])[:15]:
                if isinstance(r, dict):
                    r.setdefault("cluster_id", cl.id)
                    r.setdefault("cluster_name", cl.name)
                    ev = _classify_log_row(r)
                    if ev and ev.id not in c_seen:
                        c_seen.add(ev.id)
                        c_events.append(ev)

        return c_blocked, c_throttled, c_events

    with ThreadPoolExecutor(max_workers=min(len(reachable_clusters), 4), thread_name_prefix="sec-obs-") as ex:
        futs = [ex.submit(_pull_cluster, cl) for cl in reachable_clusters]
        done, not_done = wait(futs, timeout=_CLUSTER_INSPECT_TIMEOUT_SEC)
        for fut in not_done:
            fut.cancel()
        for fut in done:
            try:
                cb, ct, cev = fut.result()
                blocked_24h += cb
                throttled_24h += ct
                for ev in cev:
                    if ev.id not in seen_ids:
                        seen_ids.add(ev.id)
                        events.append(ev)
            except Exception:
                continue

    events.sort(key=lambda e: e.timestamp, reverse=True)
    return blocked_24h, throttled_24h, events[:_MAX_RECENT_DECISIONS]


def _argus_record_to_decision(rec: ArgusQuarantineRecord) -> SecurityDecisionEvent:
    return SecurityDecisionEvent(
        id=f"argus-{rec.event_id}",
        timestamp=rec.timestamp,
        cluster_id=rec.cluster_id,
        cluster_name=rec.cluster_name,
        verdict="ARGUS_QUARANTINE",
        http_status=503,
        layer="DPU Runtime · DOCA Argus + BNK TCP RST",
        caller_identity=f"{rec.namespace}/{rec.pod_name}",
        target=rec.pool_name,
        session_id=rec.event_id,
        raw_payload=_redact_payload(
            {
                "detector": "NVIDIA DOCA Argus (BlueField-3 ARM Out-of-Band)",
                "detection_type": rec.detection_type,
                "severity": rec.severity,
                "dpu_id": rec.dpu_id,
                "node_name": rec.node_name,
                "process_cmd": rec.process_cmd,
                "pool_quarantined": rec.pool_name,
                "active_sessions_reset": rec.active_sessions_reset,
                "simulation": rec.simulation,
                "containment_steps": [s.model_dump() for s in rec.steps],
            }
        ),
    )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/posture", response_model=SecurityPostureResponse)
@handle_route_errors("get fleet security posture")
async def get_security_posture(
    cluster_id: int | None = Query(default=None, description="Optional cluster ID filter"),
    user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
) -> SecurityPostureResponse:
    """Return L2–L7 security posture, DPU trust mode, and redacted enforcement decisions."""
    all_clusters = db.query(KubernetesCluster).order_by(KubernetesCluster.id).all()
    readable = [c for c in all_clusters if is_cluster_readable(user, c, db)]

    if cluster_id is not None:
        matched = next((c for c in readable if c.id == cluster_id), None)
        if matched is None:
            exists = db.query(KubernetesCluster).filter(KubernetesCluster.id == cluster_id).first()
            if not exists:
                raise NotFoundError("cluster", cluster_id)
            raise ForbiddenError("You do not have permission to view this cluster")
        readable = [matched]

    cids = [c.id for c in readable]
    readable_id_set = set(cids)
    is_global_admin = _is_global_admin(user)

    dpu_counts: dict[int, int] = {}
    dpu_vlans: dict[int, int] = {}
    bnk_cfg_ids: set[int] = set()
    fw_counts: dict[int, int] = {}
    egress_counts: dict[int, int] = {}

    if cids:
        for dpu in db.query(Dpu).filter(Dpu.kubernetes_cluster_id.in_(cids)).all():
            if dpu.kubernetes_cluster_id:
                dpu_counts[dpu.kubernetes_cluster_id] = dpu_counts.get(dpu.kubernetes_cluster_id, 0) + 1
                v_cnt = int(bool(dpu.external_vlan_id)) + int(bool(dpu.internal_vlan_id)) + len(
                    dpu.extra_vlan_interfaces or []
                )
                dpu_vlans[dpu.kubernetes_cluster_id] = max(dpu_vlans.get(dpu.kubernetes_cluster_id, 0), v_cnt)
        for cfg in db.query(BnkClusterConfig).filter(BnkClusterConfig.cluster_id.in_(cids)).all():
            bnk_cfg_ids.add(cfg.cluster_id)
        for fw in db.query(FirewallPolicy).filter(FirewallPolicy.cluster_id.in_(cids)).all():
            fw_counts[fw.cluster_id] = fw_counts.get(fw.cluster_id, 0) + 1
        for eg in db.query(EgressConfiguration).filter(EgressConfiguration.cluster_id.in_(cids)).all():
            egress_counts[eg.cluster_id] = egress_counts.get(eg.cluster_id, 0) + 1
        for sp in db.query(SnatPool).filter(SnatPool.cluster_id.in_(cids)).all():
            egress_counts[sp.cluster_id] = egress_counts.get(sp.cluster_id, 0) + 1

    cluster_snaps = [
        {
            "id": c.id,
            "name": c.name,
            "cloud_provider": c.cloud_provider,
            "detected_platform_provider": c.detected_platform_provider,
            "detected_platform_profile": c.detected_platform_profile,
            "platform_capabilities": c.platform_capabilities,
            "enabled_prerequisites": c.enabled_prerequisites,
            "connectivity_status": c.connectivity_status,
            "api_server": c.api_server,
            "has_kubeconfig": bool(c.kubeconfig_encrypted),
            "dpu_count": dpu_counts.get(c.id, 0),
            "has_bnk_dpu_config": c.id in bnk_cfg_ids,
            "db_vlan_count": dpu_vlans.get(c.id, 0),
            "db_fw_count": fw_counts.get(c.id, 0),
            "db_egress_snat_count": egress_counts.get(c.id, 0),
        }
        for c in readable
    ]
    release_db_session(db)

    scope_sig = ",".join(str(cid) for cid in cids) or "empty"
    posture_cache_key = f"security:posture:{scope_sig}"

    def _compute_base() -> dict[str, Any]:
        cached_base = cache.get(posture_cache_key)
        if isinstance(cached_base, dict) and "clusters" in cached_base:
            return cached_base

        clusters_out: list[ClusterSecurityPosture] = []
        total_guardrails = 0
        if cluster_snaps:
            with ThreadPoolExecutor(
                max_workers=min(len(cluster_snaps), 6), thread_name_prefix="sec-posture-"
            ) as ex:
                fut_map = {ex.submit(_inspect_single_cluster, snap): snap for snap in cluster_snaps}
                done, not_done = wait(fut_map.keys(), timeout=_CLUSTER_INSPECT_TIMEOUT_SEC)
                for fut in not_done:
                    fut.cancel()
                results_by_id: dict[int, tuple[ClusterSecurityPosture, int]] = {}
                for fut, snap in fut_map.items():
                    if fut in done:
                        try:
                            results_by_id[snap["id"]] = fut.result()
                            continue
                        except Exception:
                            pass
                    results_by_id[snap["id"]] = (
                        ClusterSecurityPosture(
                            id=snap["id"],
                            name=snap["name"],
                            provider=snap.get("cloud_provider") or "kubernetes",
                            reachable=False,
                            dataplane_mode="standard",
                        ),
                        0,
                    )
                for snap in cluster_snaps:
                    cp, gr = results_by_id[snap["id"]]
                    clusters_out.append(cp)
                    total_guardrails += gr

        reachable_list = [c for c in clusters_out if c.reachable]
        blocked_24h, throttled_24h, obs_decisions = _collect_observability_security(reachable_list)

        base_payload = {
            "clusters": [c.model_dump() for c in clusters_out],
            "protected_agents_count": sum(c.discovered_agents_count for c in clusters_out),
            "active_guardrails_count": total_guardrails,
            "isolated_clusters_count": sum(
                1
                for c in clusters_out
                if c.dataplane_mode in ("dpu_bf3_zerotrust", "dpu_bf3_trusted", "multus_dpdk")
            ),
            "blocked_calls_24h": blocked_24h,
            "loop_throttles_24h": throttled_24h,
            "obs_decisions": [d.model_dump() for d in obs_decisions],
        }
        cache.set(posture_cache_key, base_payload, ttl_seconds=_POSTURE_CACHE_TTL_SEC)
        return base_payload

    base = await asyncio.to_thread(_compute_base)
    argus_state = _load_argus_state()
    quarantines, _ = _filter_argus_for_clusters(
        argus_state,
        readable_id_set,
        is_global_admin,
        filter_cluster_id=cluster_id,
    )

    argus_decisions = [_argus_record_to_decision(q) for q in quarantines]
    obs_decisions = [SecurityDecisionEvent.model_validate(d) for d in (base.get("obs_decisions") or [])]
    combined_decisions = (argus_decisions + obs_decisions)[:_MAX_RECENT_DECISIONS]

    return SecurityPostureResponse(
        summary=SecurityPostureSummary(
            protected_agents_count=int(base.get("protected_agents_count") or 0),
            active_guardrails_count=int(base.get("active_guardrails_count") or 0),
            blocked_calls_24h=int(base.get("blocked_calls_24h") or 0),
            loop_throttles_24h=int(base.get("loop_throttles_24h") or 0),
            isolated_clusters_count=int(base.get("isolated_clusters_count") or 0),
            active_argus_quarantines=len(quarantines),
        ),
        clusters=[ClusterSecurityPosture.model_validate(c) for c in (base.get("clusters") or [])],
        recent_decisions=combined_decisions,
        updated_at=_now_iso(),
    )


@router.get("/argus/status", response_model=ArgusStatusResponse)
@handle_route_errors("get DOCA Argus containment status")
async def get_argus_status(
    cluster_id: int | None = Query(default=None),
    user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
) -> ArgusStatusResponse:
    """Return NVIDIA DOCA Argus runtime integration status, active quarantines, and timeline."""
    all_clusters = db.query(KubernetesCluster).all()
    readable_ids = {c.id for c in all_clusters if is_cluster_readable(user, c, db)}
    is_global_admin = _is_global_admin(user)
    release_db_session(db)

    state = _load_argus_state()
    quarantines, timeline = _filter_argus_for_clusters(
        state,
        readable_ids,
        is_global_admin,
        filter_cluster_id=cluster_id,
    )
    active = len(quarantines) > 0
    return ArgusStatusResponse(
        integration_status="quarantine_active" if active else "healthy",
        posture="containment_active" if active else "nominal",
        active_quarantines_count=len(quarantines),
        quarantined_workloads=quarantines,
        timeline_events=timeline,
        updated_at=_now_iso(),
    )


@router.post("/argus/events", response_model=ArgusQuarantineRecord)
@handle_route_errors("record DOCA Argus containment event")
async def ingest_argus_event(
    req: ArgusAlertRequest,
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
) -> ArgusQuarantineRecord:
    """Ingest an NVIDIA DOCA Argus out-of-band DPU alert and record 4-step containment state."""
    is_global_admin = _is_global_admin(user)
    if req.cluster_id is not None:
        cluster = db.query(KubernetesCluster).filter(KubernetesCluster.id == req.cluster_id).first()
        if not cluster:
            raise NotFoundError("cluster", req.cluster_id)
        check_cluster_mutable(user, cluster, db)
        resolved_cluster_name = cluster.name
    else:
        if not is_global_admin:
            release_db_session(db)
            raise ForbiddenError(
                "Platform Admin required for cluster-unscoped DOCA Argus events; specify a mutable cluster_id"
            )
        resolved_cluster_name = _scrub_str((req.cluster_name or "").strip()) or "platform-dpu-fabric"
    release_db_session(db)

    ts = _now_iso()
    event_id = f"argus-{uuid.uuid4().hex[:10]}"
    ns = (req.namespace or "default").strip() or "default"
    pod = req.pod_name.strip()
    node = (req.node_name or "bf3-worker-01").strip()
    dpu = (req.dpu_id or "bf3-dpu-0000:03:00").strip()
    pool = (req.pool_name or f"{ns}-mcp-agent-pool").strip()
    proc = _scrub_str((req.process_cmd or "/bin/sh -c unexpected-child-spawn").strip())

    if req.simulation:
        sessions_reset = req.active_sessions_reset if req.active_sessions_reset > 0 else 3
        steps = [
            ArgusContainmentStep(
                key="step1_detect",
                title="1. DOCA Argus Out-of-Band Detect on BlueField-3 ARM",
                detail=(
                    f"[Dry-Run Simulation] NVIDIA DOCA Argus on {dpu} ({node}) modeled "
                    f"{req.detection_type} in {ns}/{pod} ({proc}) at 0 host CPU overhead."
                ),
                status="simulated",
                timestamp=ts,
            ),
            ArgusContainmentStep(
                key="step2_correlate",
                title="2. BNK Forge Signal Correlation",
                detail=(
                    f"[Dry-Run Simulation] Correlated alert for {ns}/{pod} on {resolved_cluster_name} "
                    f"to candidate Gateway VIP & backend pool '{pool}'."
                ),
                status="simulated",
                timestamp=ts,
            ),
            ArgusContainmentStep(
                key="step3_quarantine",
                title="3. F5 BNK TMM Pool Quarantine & Egress Block",
                detail=(
                    f"[Dry-Run Simulation] Modeled isolation of {ns}/{pod} from '{pool}' and outbound "
                    f"egress quarantine (safe dry-run; no live TMM pool modified)."
                ),
                status="simulated",
                timestamp=ts,
            ),
            ArgusContainmentStep(
                key="step4_sever",
                title="4. Active TCP RST Session Severing",
                detail=(
                    f"[Dry-Run Simulation] Modeled L4 TCP RST across {sessions_reset} session(s) for "
                    f"{pod} while peer pods continue 100% (no live sockets severed)."
                ),
                status="simulated",
                timestamp=ts,
            ),
        ]
    else:
        sessions_reset = req.active_sessions_reset
        steps = [
            ArgusContainmentStep(
                key="step1_detect",
                title="1. DOCA Argus Out-of-Band Detect on BlueField-3 ARM",
                detail=(
                    f"Recorded NVIDIA DOCA Argus telemetry from {dpu} ({node}) for {req.detection_type} "
                    f"in {ns}/{pod} ({proc})."
                ),
                status="completed",
                timestamp=ts,
            ),
            ArgusContainmentStep(
                key="step2_correlate",
                title="2. BNK Forge Signal Correlation",
                detail=(
                    f"Correlated runtime alert for {ns}/{pod} on {resolved_cluster_name} "
                    f"to candidate backend pool '{pool}'."
                ),
                status="completed",
                timestamp=ts,
            ),
            ArgusContainmentStep(
                key="step3_quarantine",
                title="3. F5 BNK TMM Pool Quarantine & Egress Block",
                detail=(
                    f"Containment directive recorded for '{pool}'; apply F5BigFwPolicy / SecPolicy or "
                    f"pool drain on {resolved_cluster_name} to enforce live TMM isolation."
                ),
                status="pending",
                timestamp=ts,
            ),
            ArgusContainmentStep(
                key="step4_sever",
                title="4. Active TCP RST Session Severing",
                detail=(
                    f"L4 TCP RST severing ({sessions_reset} reported session(s)) pending live TMM "
                    f"pool quarantine enforcement on {resolved_cluster_name}."
                ),
                status="pending",
                timestamp=ts,
            ),
        ]

    record = ArgusQuarantineRecord(
        event_id=event_id,
        timestamp=ts,
        cluster_id=req.cluster_id,
        cluster_name=resolved_cluster_name,
        namespace=ns,
        pod_name=pod,
        node_name=node,
        dpu_id=dpu,
        detection_type=_scrub_str(req.detection_type.strip()),
        severity=req.severity,
        process_cmd=proc,
        pool_name=pool,
        active_sessions_reset=sessions_reset,
        simulation=req.simulation,
        triggered_by=user.username,
        steps=steps,
    )

    state = _load_argus_state()
    q_key = f"{req.cluster_id or 0}:{ns}/{pod}"
    rec_dump = record.model_dump()
    state.setdefault("quarantines", {})[q_key] = rec_dump
    timeline = [rec_dump] + list(state.get("timeline") or [])
    state["timeline"] = timeline[:_MAX_TIMELINE_EVENTS]
    _save_argus_state(state)

    return record


@router.post("/argus/reset", response_model=ArgusStatusResponse)
@handle_route_errors("reset DOCA Argus containment state")
async def reset_argus_state(
    req: ArgusResetRequest | None = Body(default=None),
    user: User = Depends(require_operator),
    db: Session = Depends(get_db),
) -> ArgusStatusResponse:
    """Clear active quarantined workloads within mutable scope and restore nominal posture."""
    all_clusters = db.query(KubernetesCluster).all()
    readable_ids = {c.id for c in all_clusters if is_cluster_readable(user, c, db)}
    mutable_ids = {c.id for c in all_clusters if is_cluster_mutable(user, c, db)}
    is_global_admin = _is_global_admin(user)

    if req and req.cluster_id is not None:
        cluster = db.query(KubernetesCluster).filter(KubernetesCluster.id == req.cluster_id).first()
        if not cluster:
            raise NotFoundError("cluster", req.cluster_id)
        check_cluster_mutable(user, cluster, db)
    elif not is_global_admin and not mutable_ids:
        release_db_session(db)
        raise ForbiddenError("No mutable clusters in scope to reset DOCA Argus state")
    release_db_session(db)

    state = _load_argus_state()
    quarantines: dict[str, Any] = dict(state.get("quarantines") or {})

    if req is None or (req.cluster_id is None and not req.pod_name):
        if is_global_admin:
            state["quarantines"] = {}
            state["timeline"] = []
        else:
            state["quarantines"] = {
                k: v
                for k, v in quarantines.items()
                if isinstance(v, dict)
                and (v.get("cluster_id") is None or int(v["cluster_id"]) not in mutable_ids)
            }
            state["timeline"] = [
                v
                for v in (state.get("timeline") or [])
                if isinstance(v, dict)
                and (v.get("cluster_id") is None or int(v["cluster_id"]) not in mutable_ids)
            ]
    else:
        kept: dict[str, Any] = {}
        for k, v in quarantines.items():
            if not isinstance(v, dict):
                continue
            match_cluster = req.cluster_id is None or v.get("cluster_id") == req.cluster_id
            match_pod = not req.pod_name or v.get("pod_name") == req.pod_name
            can_touch = is_global_admin or (
                v.get("cluster_id") is not None and int(v["cluster_id"]) in mutable_ids
            )
            if match_cluster and match_pod and can_touch:
                continue
            kept[k] = v
        state["quarantines"] = kept
        if not kept and is_global_admin and req.cluster_id is None and not req.pod_name:
            state["timeline"] = []

    _save_argus_state(state)

    rem_quarantines, rem_timeline = _filter_argus_for_clusters(state, readable_ids, is_global_admin)
    active = len(rem_quarantines) > 0
    return ArgusStatusResponse(
        integration_status="quarantine_active" if active else "healthy",
        posture="containment_active" if active else "nominal",
        active_quarantines_count=len(rem_quarantines),
        quarantined_workloads=rem_quarantines,
        timeline_events=rem_timeline,
        updated_at=_now_iso(),
    )
