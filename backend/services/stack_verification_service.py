"""Honest non-collapsed verification lifecycle service (Package C / GAP C1, D-017, D-029, D-031)."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from models import KubernetesCluster, ProjectModule, StackInstance
from models.enums import ModuleStatus, StackInstanceStatus
from services.release_lock_service import get_declared_variable_names, unwrap_output_value

logger = logging.getLogger(__name__)

ALLOWED_LICENSE_STATES: frozenset[str] = frozenset(
    {"active", "licensed", "verification complete"}
)
ALLOWED_HEAL_STATUSES: frozenset[str] = frozenset(
    {"healthy", "healed", "degraded", "unreachable", "unknown"}
)
BNK_LIFECYCLE_ROLES: frozenset[str] = frozenset(
    {"bnk_prereqs", "cne_install", "ready_gate", "license_gate"}
)

_FORBIDDEN_SUMMARY_KEY_TOKENS: tuple[str, ...] = (
    "jwt",
    "token",
    "secret",
    "password",
    "kubeconfig",
    "private_key",
    "client_key",
    "client-key-data",
    "client-certificate-data",
    "certificate_authority",
    "certificate-authority-data",
    "raw_cwc_response",
    "authfile",
)
_SAFE_SUMMARY_KEYS: frozenset[str] = frozenset(
    {
        "license_spec_sha256",
        "jwt_invalidated_at",
    }
)
_JWT_EMBEDDED_RE = re.compile(r"eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}")


def _as_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if s.isdigit():
            return int(s)
    return None


def _is_kubeconfig_mapping(data: dict[str, Any]) -> bool:
    if "clusters" in data and "users" in data:
        return True
    lowered_keys = {str(k).lower() for k in data.keys()}
    if lowered_keys & {"client-key-data", "client-certificate-data", "certificate-authority-data"}:
        return True
    users = data.get("users")
    if isinstance(users, list):
        for entry in users:
            if isinstance(entry, dict) and isinstance(entry.get("user"), dict):
                user_keys = {str(k).lower() for k in entry["user"].keys()}
                if user_keys & {"token", "client-key-data", "client-certificate-data", "password"}:
                    return True
    return False


def _collect_declared_output_names(lib_module: Any) -> set[str]:
    if lib_module is None:
        return set()
    names: set[str] = set()
    out_meta = getattr(lib_module, "outputs_metadata", None)
    if isinstance(out_meta, list):
        for item in out_meta:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                names.add(item["name"])
    elif isinstance(out_meta, dict):
        for k, v in out_meta.items():
            if isinstance(v, list) and k in {"outputs", "required", "optional"}:
                for item in v:
                    if isinstance(item, dict) and isinstance(item.get("name"), str):
                        names.add(item["name"])
            elif isinstance(k, str):
                names.add(k)

    pack = getattr(lib_module, "pack_manifest", None)
    if isinstance(pack, dict):
        p_outs = pack.get("outputs")
        if isinstance(p_outs, list):
            for item in p_outs:
                if isinstance(item, dict) and isinstance(item.get("name"), str):
                    names.add(item["name"])
        elif isinstance(p_outs, dict):
            names.update(str(k) for k in p_outs.keys())
    return names


def classify_stack_module_role(module: ProjectModule) -> str:
    """Classify a ProjectModule into verification-gate, non-proof, or infrastructure role."""
    lib = getattr(module, "library_module", None)
    declared = _collect_declared_output_names(lib)
    raw_outputs = module.outputs if isinstance(module.outputs, dict) else {}
    all_outputs = declared | set(raw_outputs.keys())

    slug = " ".join(
        str(part or "").lower()
        for part in (
            getattr(lib, "path", None) if lib else None,
            getattr(lib, "name", None) if lib else None,
            getattr(module, "path_in_project", None),
        )
    )

    if (
        "traffic_receipt" in all_outputs
        or "traffic_verified" in all_outputs
        or any(tok in slug for tok in ("traffic-verify", "traffic_verify", "traffic-verification", "traffic-gate"))
    ):
        return "traffic_gate"

    if (
        "license_receipt" in all_outputs
        or "license_verified" in all_outputs
        or any(tok in slug for tok in ("license-activation-gate", "license-gate", "license_gate"))
    ):
        return "license_gate"

    if "readiness_receipt" in all_outputs or any(
        tok in slug for tok in ("cneinstance-ready-gate", "ready-gate", "ready_gate", "readiness-gate")
    ):
        return "ready_gate"

    if "heal_status" in all_outputs or "heal_applied" in all_outputs or "tmm-heal" in slug:
        return "tmm_heal"

    if "license_applied" in all_outputs or "license-apply" in slug:
        return "license_apply"

    declared_vars = get_declared_variable_names(lib)

    if (
        "prerequisites_ready" in all_outputs
        or "resolved_tag" in all_outputs
        or "locked_resolved_tag" in declared_vars
        or any(tok in slug for tok in ("bnk-prereq", "install-bnk-prereqs"))
        or ("bnk" in slug and "prereq" in slug)
    ):
        return "bnk_prereqs"

    if (
        "cneinstance_uid" in all_outputs
        or "cneinstance_generation" in all_outputs
        or "reconciliation_revision" in all_outputs
        or "resolved_bnk_tag" in declared_vars
        or any(
            tok in slug
            for tok in ("cneinstall", "bnk/cneinstance", "bnk-cneinstance", "cne-install", "cne-direct")
        )
    ):
        return "cne_install"

    return "infrastructure"


def _parse_receipt(raw: Any) -> dict[str, Any] | None:
    val = unwrap_output_value(raw)
    if isinstance(val, dict):
        return dict(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return None
    return None


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except Exception:
        return None


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def sanitize_verification_summary(value: Any) -> Any:
    """Recursively scrub secrets, embedded JWTs, PEMs, or YAML/JSON kubeconfigs from verification_summary."""
    if isinstance(value, dict):
        if _is_kubeconfig_mapping(value):
            return "[REDACTED]"
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            key_low = key_str.lower()
            if key_low not in _SAFE_SUMMARY_KEYS and any(
                tok in key_low for tok in _FORBIDDEN_SUMMARY_KEY_TOKENS
            ):
                continue
            out[key_str] = sanitize_verification_summary(v)
        return out
    if isinstance(value, list):
        return [sanitize_verification_summary(item) for item in value]
    if isinstance(value, str):
        stripped = value.strip()
        low = stripped.lower()
        if (
            "-----BEGIN " in stripped
            or ("apiVersion:" in stripped and "clusters:" in stripped and "users:" in stripped)
            or any(
                tok in low
                for tok in (
                    "client-key-data",
                    "client-certificate-data",
                    "certificate-authority-data",
                )
            )
        ):
            return "[REDACTED]"
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict) and _is_kubeconfig_mapping(parsed):
                    return "[REDACTED]"
            except Exception:
                pass
        if _JWT_EMBEDDED_RE.fullmatch(stripped):
            return "[REDACTED]"
        if _JWT_EMBEDDED_RE.search(value):
            return _JWT_EMBEDDED_RE.sub("[REDACTED]", value)
        return value
    return value


def compute_contiguous_verification_stage(
    *,
    infrastructure_created: bool,
    bnk_ready: bool,
    licensed: bool,
    traffic_verified: bool,
) -> str:
    stage = "unverified"
    if infrastructure_created:
        stage = "infrastructure_created"
        if bnk_ready:
            stage = "bnk_ready"
            if licensed:
                stage = "licensed"
                if traffic_verified:
                    stage = "traffic_verified"
    return stage


def _has_valid_cwc_expiry(
    expiry_date: Any,
    expiry_days: Any,
    *,
    verified_at: datetime | None = None,
    now: datetime | None = None,
) -> tuple[bool, bool]:
    """Return (has_valid_expiry, is_explicitly_expired), checking date and day bounds independently."""
    ref_now = now or datetime.now(UTC)
    has_any = False

    if isinstance(expiry_date, str) and expiry_date.strip():
        has_any = True
        parsed = _parse_iso(expiry_date.strip())
        if parsed is None or parsed < ref_now:
            return False, True
    elif expiry_date is not None and not isinstance(expiry_date, str):
        return False, True

    if expiry_days is not None:
        if isinstance(expiry_days, bool):
            return False, True
        try:
            days_int = int(expiry_days)
        except (ValueError, TypeError):
            return False, True
        has_any = True
        if days_int < 0:
            return False, True
        if verified_at is not None:
            try:
                day_deadline = verified_at + timedelta(days=days_int)
            except OverflowError:
                # Far-future positive day counts exceed Python datetime/timedelta bounds;
                # treat the day window as not elapsed while keeping expiry_date checks intact.
                day_deadline = None
            if day_deadline is not None and day_deadline < ref_now:
                return False, True

    return has_any, False


def evaluate_cwc_status_payload(
    payload: dict[str, Any] | None,
    *,
    is_receipt: bool = False,
    response_kind: str | None = None,
) -> dict[str, Any]:
    """Evaluate a CWC /status, mutation, or /receipt payload per D-017.

    ``response_kind`` distinguishes:
      - ``"status"``: authoritative ``GET /status`` payload
      - ``"mutation"``: ``POST /reactivate`` or renew payload; only sets ``verified=True``
        when post-call ``GET /status`` proof (``license_state_post``) is present
      - ``"receipt"``: ``POST /receipt`` acknowledgement; NEVER sets ``verified=True``
    """
    kind = "receipt" if (is_receipt or response_kind == "receipt") else (response_kind or "mutation")

    if kind == "receipt":
        if not isinstance(payload, dict) or payload.get("success") is False:
            err_state = str((payload or {}).get("license_state") or "").strip()
            return {
                "verified": False,
                "receipt_accepted": False,
                "response_kind": "receipt",
                "source": "cwc_receipt",
                "license_state": err_state or None,
                "failed": True,
            }
        raw_only_empty = not {
            k: v for k, v in payload.items() if k not in {"success", "operator_dispatch"}
        } or payload.get("raw") == ""
        if raw_only_empty:
            return {
                "verified": False,
                "receipt_accepted": False,
                "response_kind": "receipt",
                "source": "cwc_receipt",
                "failed": True,
            }
        embedded_state = str(
            payload.get("license_state")
            or ((payload.get("LicenseStatus") or {}).get("State") if isinstance(payload.get("LicenseStatus"), dict) else "")
            or ""
        ).strip()
        if embedded_state and ("fail" in embedded_state.lower() or "reject" in embedded_state.lower()):
            return {
                "verified": False,
                "receipt_accepted": False,
                "response_kind": "receipt",
                "source": "cwc_receipt",
                "license_state": embedded_state,
                "failed": True,
            }
        return {
            "verified": False,
            "receipt_accepted": True,
            "response_kind": "receipt",
            "source": "cwc_receipt",
            "license_state": embedded_state or None,
            "failed": False,
        }

    if not isinstance(payload, dict) or payload.get("success") is False:
        err_state = str((payload or {}).get("license_state_post") or (payload or {}).get("license_state") or "").strip()
        return {
            "verified": False,
            "response_kind": kind,
            "source": f"cwc_{kind}",
            "license_state": err_state or None,
            "failed": bool((payload or {}).get("error_message") or "fail" in err_state.lower()),
        }

    if kind == "mutation":
        post_state_raw = payload.get("license_state_post")
        if not isinstance(post_state_raw, str) or not post_state_raw.strip():
            raw_state = str(payload.get("license_state") or "").strip()
            return {
                "verified": False,
                "response_kind": "mutation",
                "source": "cwc_mutation",
                "pending_status_check": True,
                "license_state": raw_state or None,
                "failed": bool("fail" in raw_state.lower()),
            }
        state = post_state_raw.strip()
        asset_id = str(payload.get("digital_asset_id_post") or "").strip()
        expiry_date = payload.get("license_expiry_date")
        expiry_days = payload.get("license_expiry_days")
    else:
        normalized = payload
        if "license_state" not in payload and "license_state_post" not in payload and any(
            k in payload for k in ("Status", "InitialRegistrationStatus", "SwitchLicenseStatus", "LicenseStatus")
        ):
            from services.qkview_service import _normalize_cwc_status

            normalized = {**payload, **_normalize_cwc_status(payload)}
        state = str(normalized.get("license_state") or normalized.get("license_state_post") or "").strip()
        asset_id = str(normalized.get("digital_asset_id") or normalized.get("digital_asset_id_post") or "").strip()
        expiry_date = normalized.get("license_expiry_date")
        expiry_days = normalized.get("license_expiry_days")

    has_expiry, is_expired = _has_valid_cwc_expiry(expiry_date, expiry_days)
    state_ok = state.lower() in ALLOWED_LICENSE_STATES
    proof_ok = state_ok and not is_expired and (bool(asset_id) or has_expiry)

    parsed_days: int | None = None
    if expiry_days is not None and not isinstance(expiry_days, bool):
        try:
            parsed_days = int(expiry_days)
        except (ValueError, TypeError):
            parsed_days = None

    return {
        "verified": proof_ok,
        "response_kind": kind,
        "source": "cwc_status",
        "license_state": state or None,
        "digital_asset_id": asset_id or None,
        "license_expiry_date": str(expiry_date).strip() if isinstance(expiry_date, str) and expiry_date.strip() else None,
        "license_expiry_days": parsed_days,
        "failed": bool(not proof_ok and ("fail" in state.lower() or is_expired)),
    }


def _evaluate_scan_readiness(scan: dict[str, Any] | None) -> tuple[bool, bool, dict[str, Any]]:
    """Return (bnk_ready_verified, is_degraded, sanitized_details) from a cluster scan envelope."""
    if not isinstance(scan, dict):
        return False, False, {}

    meta = scan.get("scan_metadata") if isinstance(scan.get("scan_metadata"), dict) else {}
    if meta.get("auth_status") in {"insufficient_rbac", "unreachable", "unauthorized"}:
        return False, True, {"auth_status": meta.get("auth_status")}

    eks_r = scan.get("eks_readiness") if isinstance(scan.get("eks_readiness"), dict) else {}
    bnk = scan.get("bnk_install") if isinstance(scan.get("bnk_install"), dict) else {}

    # Explicit eks_readiness controller + TMM health signals
    ctrl_flag = eks_r.get("controller_pods_healthy")
    if ctrl_flag is None:
        ctrl_flag = eks_r.get("controller_healthy")
    if ctrl_flag is None and isinstance(eks_r.get("controller"), dict):
        ec = eks_r["controller"]
        ctrl_flag = bool(int(ec.get("pods") or 0) > 0 and int(ec.get("running") or 0) == int(ec.get("pods") or 0))

    tmm_flag = eks_r.get("tmm_pods_healthy")
    if tmm_flag is None:
        tmm_flag = eks_r.get("tmm_healthy")
    if tmm_flag is None and isinstance(eks_r.get("tmm"), dict):
        et = eks_r["tmm"]
        tmm_flag = bool(int(et.get("pods") or 0) > 0 and int(et.get("running") or 0) == int(et.get("pods") or 0))

    if ctrl_flag is True and tmm_flag is True:
        if eks_r.get("ready") is False or eks_r.get("fargate_nodes"):
            return False, True, {"source": "cluster_scan", "eks_ready": False}
        return True, False, {"source": "cluster_scan", "controller_healthy": True, "tmm_healthy": True}
    if ctrl_flag is False or tmm_flag is False:
        return False, True, {"source": "cluster_scan", "controller_healthy": bool(ctrl_flag), "tmm_healthy": bool(tmm_flag)}

    if bnk.get("status") == "installed":
        ctrl = bnk.get("controller") if isinstance(bnk.get("controller"), dict) else {}
        tmm = bnk.get("tmm") if isinstance(bnk.get("tmm"), dict) else {}
        ctrl_pods = int(ctrl.get("pods") or 0)
        ctrl_run = int(ctrl.get("running") or 0)
        tmm_pods = int(tmm.get("pods") or 0)
        tmm_run = int(tmm.get("running") or 0)
        containers = tmm.get("containers") if isinstance(tmm.get("containers"), dict) else {}
        c_total = int(containers.get("total") or 0)
        c_ready = int(containers.get("ready") or 0)
        containers_ok = (c_ready == c_total) if c_total > 0 else True
        eks_blockers = bool(
            eks_r.get("applicable")
            and (eks_r.get("ready") is False or eks_r.get("fargate_nodes") or eks_r.get("bottlerocket_nodes"))
        )
        if ctrl_pods > 0 and ctrl_run == ctrl_pods and tmm_pods > 0 and tmm_run == tmm_pods and containers_ok and not eks_blockers:
            return (
                True,
                False,
                {
                    "source": "cluster_scan",
                    "controller_running": ctrl_run,
                    "tmm_running": tmm_run,
                },
            )
        if ctrl_pods > 0 or tmm_pods > 0:
            return False, True, {"source": "cluster_scan", "health": bnk.get("health") or "degraded"}

    if bnk.get("health") == "degraded" or eks_r.get("ready") is False:
        return False, True, {"source": "cluster_scan", "degraded": True}

    return False, False, {}


def _load_cluster_scan(db: Session, cluster: KubernetesCluster) -> tuple[dict[str, Any] | None, datetime | None]:
    from core.cache import cache

    scan_dt = _ensure_utc(cluster.last_synced_at)
    try:
        cached = cache.get(f"cluster_scan:{cluster.id}")
        if isinstance(cached, dict):
            scanned_at = ((cached.get("scan_metadata") or {}).get("scanned_at")) if isinstance(cached.get("scan_metadata"), dict) else None
            return cached, _parse_iso(scanned_at) or scan_dt
    except Exception:
        pass

    meta = cluster.meta_data if isinstance(cluster.meta_data, dict) else {}
    persisted = meta.get("verification_scan_summary")
    if isinstance(persisted, dict):
        return persisted, _parse_iso(persisted.get("scanned_at")) or scan_dt
    return None, scan_dt


def bind_cluster_to_module_stack(
    db: Session | None,
    cluster: KubernetesCluster | None,
    module: ProjectModule | None,
    *,
    claim_source_module: bool = False,
) -> None:
    """Persist deterministic module/stack provenance on KubernetesCluster.meta_data."""
    if cluster is None or module is None:
        return
    meta = dict(cluster.meta_data) if isinstance(cluster.meta_data, dict) else {}
    changed = False

    if claim_source_module and module.id is not None and meta.get("source_module_id") is None:
        meta["source_module_id"] = int(module.id)
        changed = True

    sid = _as_int(getattr(module, "stack_instance_id", None))
    if sid is not None:
        src_mid = _as_int(meta.get("source_module_id"))
        if meta.get("source_stack_instance_id") is None and (
            claim_source_module or (module.id is not None and src_mid == int(module.id))
        ):
            meta["source_stack_instance_id"] = sid
            changed = True
        raw_assoc = meta.get("associated_stack_instance_ids")
        assoc: list[int] = []
        if isinstance(raw_assoc, list):
            for item in raw_assoc:
                parsed_id = _as_int(item)
                if parsed_id is not None and parsed_id not in assoc:
                    assoc.append(parsed_id)
        src_sid = _as_int(meta.get("source_stack_instance_id"))
        if src_sid is not None and src_sid not in assoc:
            assoc.append(src_sid)
        if sid not in assoc:
            assoc.append(sid)
        if raw_assoc != assoc:
            meta["associated_stack_instance_ids"] = assoc
            changed = True

    if changed:
        cluster.meta_data = meta
        flag_modified(cluster, "meta_data")
        if isinstance(db, Session):
            db.flush()


def _iter_reference_dicts(
    stack_variables: dict[str, Any] | None,
    enabled_modules: list[ProjectModule],
) -> list[dict[str, Any]]:
    dicts: list[dict[str, Any]] = []
    if isinstance(stack_variables, dict):
        dicts.append(stack_variables)
        for v in stack_variables.values():
            if isinstance(v, dict):
                dicts.append(v)
    for m in enabled_modules:
        if isinstance(m.variable_overrides, dict):
            dicts.append(m.variable_overrides)
        if isinstance(m.variables, dict):
            dicts.append(m.variables)
        if isinstance(m.outputs, dict):
            dicts.append({k: unwrap_output_value(v) for k, v in m.outputs.items()})
    return dicts


def resolve_stack_linked_cluster(
    db: Session,
    *,
    project_id: int | None,
    stack_id: int | None = None,
    stack_variables: dict[str, Any] | None = None,
    modules: list[ProjectModule] | None = None,
) -> KubernetesCluster | None:
    """Resolve a stack's linked KubernetesCluster strictly via deterministic provenance or reference."""
    if project_id is None:
        return None
    clusters = (
        db.query(KubernetesCluster)
        .filter(KubernetesCluster.project_id == project_id)
        .order_by(KubernetesCluster.id.asc())
        .all()
    )
    if not clusters:
        return None

    if modules is None and stack_id is not None:
        modules = (
            db.query(ProjectModule)
            .filter(ProjectModule.stack_instance_id == stack_id)
            .order_by(ProjectModule.deployment_order.asc(), ProjectModule.id.asc())
            .all()
        )
    enabled_modules = [m for m in (modules or []) if getattr(m, "enabled", True)]
    enabled_mod_ids = {int(m.id) for m in enabled_modules if getattr(m, "id", None) is not None}

    # (a) Deterministic provenance in cluster.meta_data
    prov_matches: dict[int, KubernetesCluster] = {}
    for c in clusters:
        if c.id is None:
            continue
        cmeta = c.meta_data if isinstance(c.meta_data, dict) else {}
        src_sid = _as_int(cmeta.get("source_stack_instance_id"))
        raw_assoc = cmeta.get("associated_stack_instance_ids")
        assoc_sids = (
            {pid for x in raw_assoc if (pid := _as_int(x)) is not None}
            if isinstance(raw_assoc, list)
            else set()
        )
        src_mid = _as_int(cmeta.get("source_module_id"))
        if (stack_id is not None and (src_sid == stack_id or stack_id in assoc_sids)) or (
            src_mid is not None and src_mid in enabled_mod_ids
        ):
            prov_matches[int(c.id)] = c

    if len(prov_matches) == 1:
        return next(iter(prov_matches.values()))
    if len(prov_matches) > 1:
        return None

    # (b) Explicit module/stack cluster_id, kubernetes_cluster_id, eks_cluster_name, or cluster_name
    by_id = {int(c.id): c for c in clusters if c.id is not None}
    ref_matches: dict[int, KubernetesCluster] = {}
    for ref_dict in _iter_reference_dicts(stack_variables, enabled_modules):
        for id_key in ("kubernetes_cluster_id", "cluster_id"):
            cid = _as_int(ref_dict.get(id_key))
            if cid is not None and cid in by_id:
                ref_matches[cid] = by_id[cid]
        for name_key in ("eks_cluster_name", "cluster_name"):
            cname = ref_dict.get(name_key)
            if isinstance(cname, str) and cname.strip():
                name_hits = [c for c in clusters if c.name == cname.strip() and c.id is not None]
                if len(name_hits) == 1:
                    ref_matches[int(name_hits[0].id)] = name_hits[0]

    if len(ref_matches) == 1:
        return next(iter(ref_matches.values()))
    return None


def find_stacks_linked_to_cluster(db: Session, cluster: KubernetesCluster | None) -> list[StackInstance]:
    """Return non-destroyed StackInstance rows deterministically linked to ``cluster``."""
    if cluster is None or cluster.project_id is None or cluster.id is None:
        return []
    stacks = (
        db.query(StackInstance)
        .filter(
            StackInstance.project_id == cluster.project_id,
            StackInstance.status != StackInstanceStatus.DESTROYED,
        )
        .order_by(StackInstance.id.asc())
        .all()
    )
    linked: list[StackInstance] = []
    for stack in stacks:
        resolved = resolve_stack_linked_cluster(
            db,
            project_id=stack.project_id,
            stack_id=stack.id,
            stack_variables=stack.variables if isinstance(stack.variables, dict) else None,
        )
        if resolved is not None and resolved.id == cluster.id:
            linked.append(stack)
    return linked


def compute_modules_verification_state(
    db: Session,
    *,
    project_id: int,
    modules: list[ProjectModule],
    stack_id: int | None = None,
    stack_variables: dict[str, Any] | None = None,
    prior_summary: dict[str, Any] | None = None,
    release_lock_revision: str | None = None,
    is_destroying_or_destroyed: bool = False,
) -> dict[str, Any]:
    """Compute honest verification flags, per-stage statuses, and sanitized summary."""
    prior = dict(prior_summary) if isinstance(prior_summary, dict) else {}
    preserved_meta = {
        k: prior[k]
        for k in (
            "release_lock_generation",
            "release_lock_revision",
            "release_refresh_revision",
            "refreshed_against_cluster_release_id",
            "config_invalidated_at",
            "jwt_invalidated_at",
        )
        if k in prior
    }
    if release_lock_revision:
        preserved_meta["release_lock_revision"] = release_lock_revision

    enabled_modules = [m for m in modules if getattr(m, "enabled", True)]
    module_roles = [classify_stack_module_role(m) for m in enabled_modules]
    has_bnk_role = any(role in BNK_LIFECYCLE_ROLES for role in module_roles)
    traffic_gates = [m for m, r in zip(enabled_modules, module_roles, strict=False) if r == "traffic_gate"]

    if is_destroying_or_destroyed:
        preserved_meta.pop("config_invalidated_at", None)
        preserved_meta.pop("jwt_invalidated_at", None)
        summary = sanitize_verification_summary(
            {
                **preserved_meta,
                "verification_stage": "unverified",
                "stages": {
                    "infrastructure_created": {"status": "pending"},
                    "bnk_ready": {"status": "pending" if (has_bnk_role or not enabled_modules) else "not_applicable"},
                    "licensed": {"status": "pending" if (has_bnk_role or not enabled_modules) else "not_applicable"},
                    "traffic_verified": {"status": "pending" if traffic_gates else "not_applicable"},
                },
                "updated_at": datetime.now(UTC).isoformat(),
            }
        )
        return {
            "infrastructure_created": False,
            "bnk_ready": False,
            "licensed": False,
            "traffic_verified": False,
            "verification_stage": "unverified",
            "verification_summary": summary,
        }

    gate_roles = {"ready_gate", "license_gate", "traffic_gate"}
    infra_modules = [m for m, r in zip(enabled_modules, module_roles, strict=False) if r not in gate_roles]
    ready_gates = [m for m, r in zip(enabled_modules, module_roles, strict=False) if r == "ready_gate"]
    license_gates = [m for m, r in zip(enabled_modules, module_roles, strict=False) if r == "license_gate"]
    cne_modules = [m for m, r in zip(enabled_modules, module_roles, strict=False) if r == "cne_install"]

    linked_cluster = resolve_stack_linked_cluster(
        db,
        project_id=project_id,
        stack_id=stack_id,
        stack_variables=stack_variables,
        modules=enabled_modules,
    )

    # 1. infrastructure_created
    if infra_modules:
        applied_infra = [m for m in infra_modules if m.status == ModuleStatus.APPLIED]
        failed_infra = [m for m in infra_modules if "failed" in str(m.status or "").lower()]
        infrastructure_created = len(applied_infra) == len(infra_modules) and len(failed_infra) == 0
        infra_stage_status = "failed" if failed_infra else ("verified" if infrastructure_created else "pending")
        infra_stage_info: dict[str, Any] = {
            "status": infra_stage_status,
            "applied_modules": len(applied_infra),
            "total_modules": len(infra_modules),
            "failed_modules": len(failed_infra),
        }
    elif enabled_modules:
        applied_any = [m for m in enabled_modules if m.status == ModuleStatus.APPLIED]
        failed_any = [m for m in enabled_modules if "failed" in str(m.status or "").lower()]
        infrastructure_created = bool(applied_any or linked_cluster is not None) and not (not applied_any and failed_any)
        infra_stage_info = {
            "status": "verified" if infrastructure_created else ("failed" if failed_any else "pending"),
            "applied_modules": len(applied_any),
            "total_modules": len(enabled_modules),
            "failed_modules": len(failed_any),
        }
    else:
        infrastructure_created = False
        infra_stage_info = {"status": "pending", "applied_modules": 0, "total_modules": 0, "failed_modules": 0}

    # Upstream revision & non-proof signals (tmm-heal, license-apply, cneinstall)
    expected_cne_rev: str | None = None
    expected_cne_uid: str | None = None
    cne_deployed_at: datetime | None = None
    expected_license_sha256: str | None = None
    license_apply_deployed_at: datetime | None = None
    heal_status: str | None = None
    heal_applied: bool | None = None

    for m in infra_modules:
        if m.status != ModuleStatus.APPLIED or not isinstance(m.outputs, dict):
            continue
        unwrapped = {k: unwrap_output_value(v) for k, v in m.outputs.items()}
        role = classify_stack_module_role(m)
        m_dt = _ensure_utc(m.last_deployed_at)
        if role == "cne_install" or ("reconciliation_revision" in unwrapped and role == "infrastructure"):
            rev = str(unwrapped.get("reconciliation_revision") or "").strip()
            if rev:
                expected_cne_rev = rev
            uid = str(unwrapped.get("cneinstance_uid") or "").strip()
            if uid:
                expected_cne_uid = uid
            if m_dt and (cne_deployed_at is None or m_dt > cne_deployed_at):
                cne_deployed_at = m_dt
        if role == "license_apply":
            lsha = str(unwrapped.get("license_spec_sha256") or "").strip()
            if lsha:
                expected_license_sha256 = lsha
            if m_dt and (license_apply_deployed_at is None or m_dt > license_apply_deployed_at):
                license_apply_deployed_at = m_dt
        if role == "tmm_heal":
            raw_hs = str(unwrapped.get("heal_status") or "").strip().lower()
            if raw_hs in ALLOWED_HEAL_STATUSES:
                heal_status = raw_hs
            elif raw_hs:
                heal_status = "unknown"
            if isinstance(unwrapped.get("heal_applied"), bool):
                heal_applied = unwrapped["heal_applied"]

    config_inv_dt = _parse_iso(prior.get("config_invalidated_at"))
    jwt_inv_dt = _parse_iso(prior.get("jwt_invalidated_at"))

    def _gate_superseded_by_config_or_upstream(gate_mod: ProjectModule, extra_upstream_dt: datetime | None = None) -> bool:
        g_dt = _ensure_utc(gate_mod.last_deployed_at)
        if config_inv_dt is not None and (g_dt is None or g_dt <= config_inv_dt):
            return True
        if cne_deployed_at is not None and g_dt is not None and g_dt < cne_deployed_at:
            return True
        if extra_upstream_dt is not None and g_dt is not None and g_dt < extra_upstream_dt:
            return True
        return False

    # 2. bnk_ready
    raw_bnk_ready = False
    effective_reconciliation_revision = expected_cne_rev
    bnk_stage_info: dict[str, Any] = {
        "status": "pending" if has_bnk_role else "not_applicable",
        "source": "none",
    }
    if heal_status:
        bnk_stage_info["heal_status"] = heal_status

    if not has_bnk_role:
        if heal_status in {"degraded", "unreachable"}:
            bnk_stage_info["status"] = "degraded"
    elif ready_gates:
        failed_rg = [m for m in ready_gates if "failed" in str(m.status or "").lower()]
        applied_rg = [m for m in ready_gates if m.status == ModuleStatus.APPLIED]
        if failed_rg:
            bnk_stage_info["status"] = "failed"
        elif len(applied_rg) < len(ready_gates):
            bnk_stage_info["status"] = "degraded" if heal_status in {"degraded", "unreachable"} else "pending"
        else:
            all_rg_ok = True
            any_stale = False
            latest_receipt_meta: dict[str, Any] = {}
            for rg in applied_rg:
                unwrapped_rg = {k: unwrap_output_value(v) for k, v in (rg.outputs or {}).items()} if isinstance(rg.outputs, dict) else {}
                receipt = _parse_receipt(unwrapped_rg.get("readiness_receipt"))
                if _gate_superseded_by_config_or_upstream(rg):
                    all_rg_ok = False
                    any_stale = True
                    continue
                if unwrapped_rg.get("bnk_ready") is False or not isinstance(receipt, dict):
                    all_rg_ok = False
                    continue
                r_rev = str(receipt.get("reconciliation_revision") or unwrapped_rg.get("reconciliation_revision") or "").strip()
                gen = receipt.get("generation")
                obs_gen = receipt.get("observed_generation")
                gen_ok = True
                if isinstance(gen, int) and isinstance(obs_gen, int) and obs_gen < gen:
                    gen_ok = False
                uid_ok = not (
                    expected_cne_uid
                    and receipt.get("resource_uid")
                    and str(receipt.get("resource_uid")).strip() != expected_cne_uid
                )
                if expected_cne_rev and r_rev != expected_cne_rev:
                    all_rg_ok = False
                    any_stale = True
                    continue
                if receipt.get("stage") == "bnk_ready" and receipt.get("verified") is True and bool(r_rev) and gen_ok and uid_ok:
                    if not effective_reconciliation_revision:
                        effective_reconciliation_revision = r_rev
                    latest_receipt_meta = {
                        "source": "readiness_receipt",
                        "reconciliation_revision": r_rev,
                        "resource_uid": receipt.get("resource_uid"),
                        "generation": gen,
                        "observed_generation": obs_gen,
                        "namespace": receipt.get("namespace"),
                        "name": receipt.get("name"),
                    }
                else:
                    all_rg_ok = False

            if all_rg_ok:
                raw_bnk_ready = True
                bnk_stage_info.update({"status": "verified", **latest_receipt_meta})
            else:
                bnk_stage_info["status"] = (
                    "degraded"
                    if heal_status in {"degraded", "unreachable"}
                    else ("pending" if any_stale else "failed")
                )
    else:
        has_applied_cne = bool(cne_modules) and all(m.status == ModuleStatus.APPLIED for m in cne_modules)
        if has_applied_cne and infrastructure_created and linked_cluster is not None:
            scan_data, scan_dt = _load_cluster_scan(db, linked_cluster)
            scan_fresh = config_inv_dt is None or (scan_dt is not None and scan_dt >= config_inv_dt)
            if scan_fresh and scan_data is not None:
                scan_ok, scan_degraded, scan_details = _evaluate_scan_readiness(scan_data)
                if scan_ok:
                    raw_bnk_ready = True
                    bnk_stage_info.update({"status": "verified", **scan_details})
                elif scan_degraded or heal_status in {"degraded", "unreachable"}:
                    bnk_stage_info.update({"status": "degraded", **scan_details})
            elif heal_status in {"degraded", "unreachable"}:
                bnk_stage_info["status"] = "degraded"
        elif heal_status in {"degraded", "unreachable"}:
            bnk_stage_info["status"] = "degraded"

    bnk_ready = bool(raw_bnk_ready and infrastructure_created)

    # 3. licensed
    raw_licensed = False
    license_stage_info: dict[str, Any] = {
        "status": "pending" if has_bnk_role else "not_applicable",
        "source": "none",
    }

    def _check_cluster_cwc() -> tuple[bool, bool, dict[str, Any]]:
        if linked_cluster is None or not isinstance(linked_cluster.meta_data, dict):
            return False, False, {}
        cwc_meta = linked_cluster.meta_data.get("cwc_license_verification")
        if not isinstance(cwc_meta, dict):
            return False, False, {}
        ver_dt = _parse_iso(cwc_meta.get("verified_at"))
        if config_inv_dt is not None and (ver_dt is None or ver_dt <= config_inv_dt):
            return False, False, {}
        if jwt_inv_dt is not None and (ver_dt is None or ver_dt <= jwt_inv_dt):
            return False, False, {"invalidated_reason": "jwt_token_rotated"}
        if cwc_meta.get("verified") is True:
            exp_date = cwc_meta.get("license_expiry_date")
            exp_days = cwc_meta.get("license_expiry_days")
            has_exp, is_exp = _has_valid_cwc_expiry(
                exp_date,
                exp_days,
                verified_at=ver_dt,
            )
            if is_exp or (not has_exp and not cwc_meta.get("digital_asset_id")):
                return (
                    False,
                    bool(is_exp),
                    {
                        "license_state": cwc_meta.get("license_state"),
                        **({"expired": True} if is_exp else {}),
                    },
                )
            return (
                True,
                False,
                {
                    "source": cwc_meta.get("source") or "cwc_status",
                    "license_state": cwc_meta.get("license_state"),
                    "digital_asset_id": cwc_meta.get("digital_asset_id"),
                    "license_expiry_date": exp_date,
                },
            )
        return False, bool(cwc_meta.get("failed")), {"license_state": cwc_meta.get("license_state")}

    if not has_bnk_role:
        pass
    elif license_gates:
        failed_lg = [m for m in license_gates if "failed" in str(m.status or "").lower()]
        applied_lg = [m for m in license_gates if m.status == ModuleStatus.APPLIED]
        if failed_lg:
            license_stage_info["status"] = "failed"
        elif len(applied_lg) < len(license_gates):
            license_stage_info["status"] = "pending"
        else:
            all_lg_ok = True
            lg_stale = False
            lg_jwt_stale_only = False
            lg_meta: dict[str, Any] = {}
            for lg in applied_lg:
                unwrapped_lg = {k: unwrap_output_value(v) for k, v in (lg.outputs or {}).items()} if isinstance(lg.outputs, dict) else {}
                receipt = _parse_receipt(unwrapped_lg.get("license_receipt"))
                if _gate_superseded_by_config_or_upstream(lg, extra_upstream_dt=license_apply_deployed_at):
                    all_lg_ok = False
                    lg_stale = True
                    continue
                if unwrapped_lg.get("license_verified") is False or not isinstance(receipt, dict):
                    all_lg_ok = False
                    continue
                r_rev = str(receipt.get("reconciliation_revision") or "").strip()
                r_sha = str(receipt.get("license_spec_sha256") or unwrapped_lg.get("license_spec_sha256") or "").strip()
                gate_expected_sha = expected_license_sha256 or str(unwrapped_lg.get("license_spec_sha256") or "").strip()
                if effective_reconciliation_revision and r_rev != effective_reconciliation_revision:
                    all_lg_ok = False
                    lg_stale = True
                    continue
                if gate_expected_sha and r_sha != gate_expected_sha:
                    all_lg_ok = False
                    lg_stale = True
                    continue
                gen = receipt.get("generation")
                obs_gen = receipt.get("observed_generation")
                gen_ok = not (isinstance(gen, int) and isinstance(obs_gen, int) and obs_gen < gen)
                if (
                    receipt.get("stage") == "licensed"
                    and receipt.get("verified") is True
                    and bool(r_rev)
                    and bool(r_sha)
                    and gen_ok
                ):
                    g_dt = _ensure_utc(lg.last_deployed_at)
                    if jwt_inv_dt is not None and (g_dt is None or g_dt <= jwt_inv_dt):
                        all_lg_ok = False
                        lg_jwt_stale_only = True
                        continue
                    lg_meta = {
                        "source": "license_receipt",
                        "reconciliation_revision": r_rev,
                        "resource_uid": receipt.get("resource_uid"),
                        "generation": gen,
                        "observed_generation": obs_gen,
                        "license_spec_sha256": r_sha,
                    }
                else:
                    all_lg_ok = False

            if all_lg_ok:
                raw_licensed = True
                license_stage_info.update({"status": "verified", **lg_meta})
                if bnk_ready:
                    preserved_meta.pop("jwt_invalidated_at", None)
            elif lg_jwt_stale_only and not lg_stale:
                license_stage_info.update({"status": "pending", "invalidated_reason": "jwt_token_rotated"})
            else:
                license_stage_info["status"] = "pending" if lg_stale else "failed"
    else:
        cwc_ok, cwc_failed, cwc_details = _check_cluster_cwc()
        if cwc_ok and bnk_ready:
            raw_licensed = True
            license_stage_info.update({"status": "verified", **cwc_details})
            preserved_meta.pop("jwt_invalidated_at", None)
        elif cwc_ok and not bnk_ready:
            license_stage_info.update({"status": "pending", "awaiting_stage": "bnk_ready"})
        else:
            license_stage_info.update({"status": "failed" if cwc_failed else "pending", **cwc_details})

    licensed = bool(raw_licensed and bnk_ready)

    # 4. traffic_verified
    raw_traffic_verified = False
    if not traffic_gates:
        traffic_stage_info: dict[str, Any] = {"status": "not_applicable", "source": "none"}
    else:
        traffic_stage_info = {"status": "pending", "source": "none"}
        failed_tg = [m for m in traffic_gates if "failed" in str(m.status or "").lower()]
        applied_tg = [m for m in traffic_gates if m.status == ModuleStatus.APPLIED]
        if failed_tg:
            traffic_stage_info["status"] = "failed"
        elif len(applied_tg) < len(traffic_gates):
            traffic_stage_info["status"] = "pending"
        else:
            all_tg_ok = True
            tg_stale = False
            tg_meta: dict[str, Any] = {}
            for tg in applied_tg:
                unwrapped_tg = {k: unwrap_output_value(v) for k, v in (tg.outputs or {}).items()} if isinstance(tg.outputs, dict) else {}
                receipt = _parse_receipt(unwrapped_tg.get("traffic_receipt"))
                if _gate_superseded_by_config_or_upstream(tg):
                    all_tg_ok = False
                    tg_stale = True
                    continue
                if unwrapped_tg.get("traffic_verified") is False or not isinstance(receipt, dict):
                    all_tg_ok = False
                    continue
                r_rev = str(receipt.get("reconciliation_revision") or "").strip()
                if effective_reconciliation_revision and r_rev != effective_reconciliation_revision:
                    all_tg_ok = False
                    tg_stale = True
                    continue
                r_vip = str(receipt.get("allocated_vip") or "").strip()
                out_vip = str(unwrapped_tg.get("allocated_vip") or "").strip()
                vip = r_vip or out_vip
                vip_consistent = not (r_vip and out_vip and r_vip != out_vip)
                http_status = receipt.get("http_status")
                if (
                    receipt.get("stage") == "traffic_verified"
                    and receipt.get("verified") is True
                    and http_status == 200
                    and bool(vip)
                    and vip_consistent
                    and bool(r_rev)
                ):
                    tg_meta = {
                        "source": "traffic_receipt",
                        "allocated_vip": vip,
                        "http_status": 200,
                        "gateway_generation": receipt.get("gateway_generation"),
                        "httproute_generation": receipt.get("httproute_generation"),
                        "reconciliation_revision": r_rev,
                        "created": receipt.get("created") if isinstance(receipt.get("created"), list) else [],
                        "reused": receipt.get("reused") if isinstance(receipt.get("reused"), list) else [],
                    }
                else:
                    all_tg_ok = False

            if all_tg_ok:
                raw_traffic_verified = True
                traffic_stage_info.update({"status": "verified", **tg_meta})
            else:
                traffic_stage_info["status"] = "pending" if tg_stale else "failed"

    traffic_verified = bool(
        raw_traffic_verified
        and (licensed if license_stage_info.get("status") != "not_applicable" else bnk_ready)
    )

    # Clear config_invalidated_at once all applicable stages have caught up
    if (
        infrastructure_created
        and (bnk_ready or bnk_stage_info.get("status") == "not_applicable")
        and (licensed or not license_gates)
        and (traffic_verified or not traffic_gates)
    ):
        preserved_meta.pop("config_invalidated_at", None)

    verification_stage = compute_contiguous_verification_stage(
        infrastructure_created=infrastructure_created,
        bnk_ready=bnk_ready,
        licensed=licensed,
        traffic_verified=traffic_verified,
    )

    summary_dict: dict[str, Any] = {
        **preserved_meta,
        "verification_stage": verification_stage,
        "reconciliation_revision": effective_reconciliation_revision,
        "heal_status": heal_status,
        "heal_applied": heal_applied,
        "license_spec_sha256": license_stage_info.get("license_spec_sha256") or expected_license_sha256,
        "allocated_vip": traffic_stage_info.get("allocated_vip"),
        "stages": {
            "infrastructure_created": infra_stage_info,
            "bnk_ready": bnk_stage_info,
            "licensed": license_stage_info,
            "traffic_verified": traffic_stage_info,
        },
        "updated_at": datetime.now(UTC).isoformat(),
    }
    sanitized = sanitize_verification_summary(summary_dict)

    return {
        "infrastructure_created": infrastructure_created,
        "bnk_ready": bnk_ready,
        "licensed": licensed,
        "traffic_verified": traffic_verified,
        "verification_stage": verification_stage,
        "verification_summary": sanitized,
    }


def compute_stack_verification_snapshot(
    db: Session,
    stack: StackInstance,
    *,
    modules: list[ProjectModule] | None = None,
    is_destroying_or_destroyed: bool | None = None,
) -> dict[str, Any]:
    """Pure read-only verification snapshot for a StackInstance (zero ORM mutations or flushes)."""
    if modules is None:
        modules = (
            db.query(ProjectModule)
            .filter(ProjectModule.stack_instance_id == stack.id)
            .order_by(ProjectModule.deployment_order.asc(), ProjectModule.id.asc())
            .all()
        )
    if is_destroying_or_destroyed is None:
        is_destroying_or_destroyed = stack.status in (
            StackInstanceStatus.DESTROYING,
            StackInstanceStatus.DESTROYED,
        ) or (bool(modules) and all(m.status == ModuleStatus.DESTROYED for m in modules))

    return compute_modules_verification_state(
        db,
        project_id=stack.project_id,
        modules=modules,
        stack_id=stack.id,
        stack_variables=stack.variables if isinstance(stack.variables, dict) else None,
        prior_summary=stack.verification_summary if isinstance(stack.verification_summary, dict) else None,
        release_lock_revision=stack.release_lock_revision,
        is_destroying_or_destroyed=is_destroying_or_destroyed,
    )


def _aggregate_stage_status(stage_statuses: list[str]) -> str:
    applicable = [s for s in stage_statuses if s != "not_applicable"]
    if not applicable:
        return "not_applicable"
    if any(s == "failed" for s in applicable):
        return "failed"
    if any(s == "degraded" for s in applicable):
        return "degraded"
    if all(s == "verified" for s in applicable):
        return "verified"
    return "pending"


def compute_multi_stack_run_verification_snapshot(
    db: Session,
    *,
    project_id: int,
    run_modules: list[ProjectModule],
    action: str | None = None,
) -> dict[str, Any]:
    """Pure read-only conjunction of verification snapshots across all participating stacks."""
    stack_ids = sorted({int(m.stack_instance_id) for m in run_modules if m.stack_instance_id is not None})
    target_stacks = [s for sid in stack_ids if (s := db.get(StackInstance, sid)) is not None]

    if not target_stacks:
        if action == "destroy":
            return compute_modules_verification_state(
                db,
                project_id=project_id,
                modules=run_modules,
                is_destroying_or_destroyed=True,
            )
        all_proj_modules = (
            db.query(ProjectModule)
            .filter(ProjectModule.project_id == project_id)
            .order_by(ProjectModule.deployment_order.asc(), ProjectModule.id.asc())
            .all()
        )
        return compute_modules_verification_state(
            db,
            project_id=project_id,
            modules=all_proj_modules or run_modules,
        )

    is_destroy = action == "destroy"
    stack_snapshots: list[tuple[StackInstance, dict[str, Any]]] = [
        (stack, compute_stack_verification_snapshot(db, stack, is_destroying_or_destroyed=True if is_destroy else None))
        for stack in target_stacks
    ]

    per_stack_map: dict[str, Any] = {}
    for stack, snap in stack_snapshots:
        snap_sum = snap["verification_summary"] if isinstance(snap.get("verification_summary"), dict) else {}
        per_stack_map[str(stack.id)] = {
            "stack_id": stack.id,
            "stack_name": stack.name,
            "infrastructure_created": snap["infrastructure_created"],
            "bnk_ready": snap["bnk_ready"],
            "licensed": snap["licensed"],
            "traffic_verified": snap["traffic_verified"],
            "verification_stage": snap["verification_stage"],
            "allocated_vip": snap_sum.get("allocated_vip"),
            "reconciliation_revision": snap_sum.get("reconciliation_revision"),
            "stages": snap_sum.get("stages"),
        }

    if is_destroy:
        summary = sanitize_verification_summary(
            {
                "verification_stage": "unverified",
                "stages": {
                    "infrastructure_created": {"status": "pending"},
                    "bnk_ready": {"status": "pending"},
                    "licensed": {"status": "pending"},
                    "traffic_verified": {"status": "not_applicable"},
                },
                "stacks": per_stack_map,
                "updated_at": datetime.now(UTC).isoformat(),
            }
        )
        return {
            "infrastructure_created": False,
            "bnk_ready": False,
            "licensed": False,
            "traffic_verified": False,
            "verification_stage": "unverified",
            "verification_summary": summary,
        }

    snaps = [snap for _, snap in stack_snapshots]
    infrastructure_created = bool(snaps) and all(s["infrastructure_created"] for s in snaps)

    def _stage_stat(snap: dict[str, Any], stage_key: str) -> str:
        stages = (snap.get("verification_summary") or {}).get("stages") or {}
        return str((stages.get(stage_key) or {}).get("status") or "pending")

    bnk_applicable = [s for s in snaps if _stage_stat(s, "bnk_ready") != "not_applicable"]
    lic_applicable = [s for s in snaps if _stage_stat(s, "licensed") != "not_applicable"]
    traf_applicable = [s for s in snaps if _stage_stat(s, "traffic_verified") != "not_applicable"]

    bnk_ready = bool(infrastructure_created and bnk_applicable and all(s["bnk_ready"] for s in bnk_applicable))
    licensed = bool(bnk_ready and lic_applicable and all(s["licensed"] for s in lic_applicable))
    upstream_for_traffic = licensed if lic_applicable else bnk_ready
    traffic_verified = bool(upstream_for_traffic and traf_applicable and all(s["traffic_verified"] for s in traf_applicable))

    verification_stage = compute_contiguous_verification_stage(
        infrastructure_created=infrastructure_created,
        bnk_ready=bnk_ready,
        licensed=licensed,
        traffic_verified=traffic_verified,
    )

    if len(snaps) == 1:
        base_summary = dict(snaps[0]["verification_summary"])
        base_summary["verification_stage"] = verification_stage
        base_summary["stacks"] = per_stack_map
        sanitized_summary = sanitize_verification_summary(base_summary)
    else:
        sanitized_summary = sanitize_verification_summary(
            {
                "verification_stage": verification_stage,
                "stages": {
                    "infrastructure_created": {
                        "status": _aggregate_stage_status([_stage_stat(s, "infrastructure_created") for s in snaps])
                    },
                    "bnk_ready": {
                        "status": _aggregate_stage_status([_stage_stat(s, "bnk_ready") for s in snaps])
                    },
                    "licensed": {
                        "status": _aggregate_stage_status([_stage_stat(s, "licensed") for s in snaps])
                    },
                    "traffic_verified": {
                        "status": _aggregate_stage_status([_stage_stat(s, "traffic_verified") for s in snaps])
                    },
                },
                "stacks": per_stack_map,
                "updated_at": datetime.now(UTC).isoformat(),
            }
        )

    return {
        "infrastructure_created": infrastructure_created,
        "bnk_ready": bnk_ready,
        "licensed": licensed,
        "traffic_verified": traffic_verified,
        "verification_stage": verification_stage,
        "verification_summary": sanitized_summary,
    }


def reconcile_stack_verification(
    db: Session,
    stack: StackInstance,
    *,
    modules: list[ProjectModule] | None = None,
    is_destroying_or_destroyed: bool | None = None,
) -> dict[str, Any]:
    """Recompute and persist verification flags + sanitized summary on StackInstance."""
    if modules is None:
        modules = (
            db.query(ProjectModule)
            .filter(ProjectModule.stack_instance_id == stack.id)
            .order_by(ProjectModule.deployment_order.asc(), ProjectModule.id.asc())
            .all()
        )
    state = compute_stack_verification_snapshot(
        db,
        stack,
        modules=modules,
        is_destroying_or_destroyed=is_destroying_or_destroyed,
    )
    stack.infrastructure_created = state["infrastructure_created"]
    stack.bnk_ready = state["bnk_ready"]
    stack.licensed = state["licensed"]
    stack.traffic_verified = state["traffic_verified"]
    stack.verification_stage = state["verification_stage"]
    stack.verification_summary = state["verification_summary"]

    if stack.bnk_ready and stack.deployable_release_id is not None:
        linked_cluster = resolve_stack_linked_cluster(
            db,
            project_id=stack.project_id,
            stack_id=stack.id,
            stack_variables=stack.variables if isinstance(stack.variables, dict) else None,
            modules=modules,
        )
        if linked_cluster is not None:
            linked_cluster.deployable_release_id = stack.deployable_release_id
            if isinstance(stack.verification_summary, dict) and "refreshed_against_cluster_release_id" in stack.verification_summary:
                cleaned_sum = dict(stack.verification_summary)
                cleaned_sum.pop("refreshed_against_cluster_release_id", None)
                stack.verification_summary = cleaned_sum

    flag_modified(stack, "verification_summary")
    db.flush()
    return state


def reset_stack_verification_on_destroy(db: Session, stack: StackInstance) -> None:
    """Reset all 4 verification flags to False and stage to 'unverified'."""
    reconcile_stack_verification(db, stack, modules=list(stack.modules or []), is_destroying_or_destroyed=True)


def invalidate_stack_verification_for_lock_refresh(db: Session, stack: StackInstance) -> None:
    """Reset bnk_ready, licensed, and traffic_verified after an explicit release lock refresh."""
    summary = dict(stack.verification_summary) if isinstance(stack.verification_summary, dict) else {}
    summary["config_invalidated_at"] = datetime.now(UTC).isoformat()
    stack.verification_summary = summary
    flag_modified(stack, "verification_summary")
    reconcile_stack_verification(db, stack)


def invalidate_stack_verification_for_config_change(
    db: Session,
    stack: StackInstance,
    *,
    changed_module: ProjectModule | None = None,
) -> None:
    """Invalidate superseded verification flags when stack/module/project config changes."""
    now_iso = datetime.now(UTC).isoformat()
    summary = dict(stack.verification_summary) if isinstance(stack.verification_summary, dict) else {}

    if changed_module is not None:
        role = classify_stack_module_role(changed_module)
        if role == "traffic_gate":
            if changed_module.status == ModuleStatus.APPLIED:
                changed_module.status = ModuleStatus.INITIALIZED
                changed_module.outputs = None
            reconcile_stack_verification(db, stack)
            return
        if role in {"license_gate", "license_apply"}:
            summary["jwt_invalidated_at"] = now_iso
            stack.verification_summary = summary
            flag_modified(stack, "verification_summary")
            reconcile_stack_verification(db, stack)
            return
        if role == "ready_gate":
            if changed_module.status == ModuleStatus.APPLIED:
                changed_module.status = ModuleStatus.INITIALIZED
                changed_module.outputs = None
            reconcile_stack_verification(db, stack)
            return

    summary["config_invalidated_at"] = now_iso
    stack.verification_summary = summary
    flag_modified(stack, "verification_summary")
    reconcile_stack_verification(db, stack)


def invalidate_project_stacks_for_config_change(db: Session, project_id: int) -> None:
    stacks = (
        db.query(StackInstance)
        .filter(
            StackInstance.project_id == project_id,
            StackInstance.status != StackInstanceStatus.DESTROYED,
        )
        .all()
    )
    for stack in stacks:
        invalidate_stack_verification_for_config_change(db, stack)


def invalidate_project_license_verification(db: Session | None, project_id: int | None) -> None:
    """Invalidate licensed=False (stage status 'pending') across project stacks when jwt_token rotates/deletes."""
    if not isinstance(db, Session) or not isinstance(project_id, int):
        return
    now_iso = datetime.now(UTC).isoformat()

    clusters = db.query(KubernetesCluster).filter(KubernetesCluster.project_id == project_id).all()
    for cluster in clusters:
        if isinstance(cluster.meta_data, dict) and "cwc_license_verification" in cluster.meta_data:
            meta = dict(cluster.meta_data)
            meta.pop("cwc_license_verification", None)
            cluster.meta_data = meta
            flag_modified(cluster, "meta_data")
        try:
            from core.cache import cache

            cache.delete(f"license:status:{cluster.id}")
            cache.delete(f"cwc:status:{cluster.id}")
        except Exception:
            pass

    stacks = (
        db.query(StackInstance)
        .filter(
            StackInstance.project_id == project_id,
            StackInstance.status != StackInstanceStatus.DESTROYED,
        )
        .all()
    )
    for stack in stacks:
        mods = list(stack.modules or [])
        if not mods and stack.id is not None:
            mods = db.query(ProjectModule).filter(ProjectModule.stack_instance_id == stack.id).all()
        has_applied_license_mod = any(
            m.status == ModuleStatus.APPLIED and classify_stack_module_role(m) in {"license_gate", "license_apply"}
            for m in mods
        )
        if stack.licensed or has_applied_license_mod:
            summary = dict(stack.verification_summary) if isinstance(stack.verification_summary, dict) else {}
            summary["jwt_invalidated_at"] = now_iso
            stack.verification_summary = summary
            flag_modified(stack, "verification_summary")
        stack.licensed = False
        reconcile_stack_verification(db, stack, modules=mods)


def sync_cluster_verification_to_stacks(
    db: Session | None,
    cluster_id: int | None,
    *,
    cwc_payload: dict[str, Any] | None = None,
    is_receipt: bool = False,
    response_kind: str | None = None,
    scan_result: dict[str, Any] | None = None,
) -> None:
    """Propagate authoritative cluster scan or D-017 CWC license verification to linked StackInstances."""
    if not isinstance(db, Session) or not isinstance(cluster_id, int):
        return

    cluster = db.get(KubernetesCluster, cluster_id)
    if cluster is None or cluster.project_id is None:
        return

    meta = dict(cluster.meta_data) if isinstance(cluster.meta_data, dict) else {}
    now_iso = datetime.now(UTC).isoformat()

    if cwc_payload is not None:
        evaluated = evaluate_cwc_status_payload(
            cwc_payload,
            is_receipt=is_receipt,
            response_kind=response_kind,
        )
        sanitized_eval = sanitize_verification_summary(
            {
                **evaluated,
                "verified_at": now_iso,
            }
        )
        if evaluated.get("response_kind") == "receipt":
            meta["cwc_receipt_status"] = sanitized_eval
            existing_cwc = meta.get("cwc_license_verification")
            if not (isinstance(existing_cwc, dict) and existing_cwc.get("verified") is True):
                meta["cwc_license_verification"] = sanitized_eval
        else:
            meta["cwc_license_verification"] = sanitized_eval
        cluster.meta_data = meta
        flag_modified(cluster, "meta_data")

    if isinstance(scan_result, dict):
        scan_meta = scan_result.get("scan_metadata") if isinstance(scan_result.get("scan_metadata"), dict) else {}
        if scan_meta.get("auth_status") not in {"unreachable", "unauthorized"}:
            meta["verification_scan_summary"] = sanitize_verification_summary(
                {
                    "scanned_at": scan_meta.get("scanned_at") or now_iso,
                    "scan_metadata": {"auth_status": scan_meta.get("auth_status")},
                    "bnk_install": scan_result.get("bnk_install"),
                    "eks_readiness": scan_result.get("eks_readiness"),
                }
            )
            cluster.meta_data = meta
            flag_modified(cluster, "meta_data")

    for stack in find_stacks_linked_to_cluster(db, cluster):
        reconcile_stack_verification(db, stack)
    db.flush()
