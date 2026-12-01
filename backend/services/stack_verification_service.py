"""Honest non-collapsed verification lifecycle service (Package C / GAP C1, D-017, D-029, D-031)."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from models import KubernetesCluster, ProjectModule, StackInstance
from models.enums import ModuleStatus, StackInstanceStatus
from services.release_lock_service import unwrap_output_value

logger = logging.getLogger(__name__)

ALLOWED_LICENSE_STATES: frozenset[str] = frozenset(
    {"active", "licensed", "verification complete"}
)
ALLOWED_HEAL_STATUSES: frozenset[str] = frozenset(
    {"healthy", "healed", "degraded", "unreachable", "unknown"}
)

_FORBIDDEN_SUMMARY_KEY_TOKENS: tuple[str, ...] = (
    "jwt",
    "token",
    "secret",
    "password",
    "kubeconfig",
    "private_key",
    "client_key",
    "certificate_authority",
    "raw_cwc_response",
    "authfile",
)
_SAFE_SUMMARY_KEYS: frozenset[str] = frozenset(
    {
        "license_spec_sha256",
        "jwt_invalidated_at",
    }
)
_JWT_SHAPE_RE = re.compile(r"^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")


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

    if "prerequisites_ready" in all_outputs or any(
        tok in slug for tok in ("bnk-prereq", "install-bnk-prereqs")
    ):
        return "bnk_prereqs"

    if (
        "cneinstance_uid" in all_outputs
        or "cneinstance_generation" in all_outputs
        or any(tok in slug for tok in ("cneinstall", "bnk/cneinstance", "bnk-cneinstance"))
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
    """Recursively scrub secrets, JWTs, PEMs, or kubeconfigs from verification_summary."""
    if isinstance(value, dict):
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
        if (
            _JWT_SHAPE_RE.match(stripped)
            or "-----BEGIN " in stripped
            or ("apiVersion:" in stripped and "clusters:" in stripped and "users:" in stripped)
        ):
            return "[REDACTED]"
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


def _has_valid_cwc_expiry(expiry_date: Any, expiry_days: Any) -> tuple[bool, bool]:
    """Return (has_valid_expiry, is_explicitly_expired)."""
    if expiry_days is not None:
        try:
            days_int = int(expiry_days)
            if days_int < 0:
                return False, True
            return True, False
        except (ValueError, TypeError):
            pass
    if isinstance(expiry_date, str) and expiry_date.strip():
        parsed = _parse_iso(expiry_date.strip())
        if parsed is not None:
            if parsed < datetime.now(UTC):
                return False, True
            return True, False
        # Non-empty vendor date format (e.g. "2027-12-31" or "Dec 31, 2027")
        return True, False
    return False, False


def evaluate_cwc_status_payload(payload: dict[str, Any] | None, *, is_receipt: bool = False) -> dict[str, Any]:
    """Evaluate a CWC /status, activate_license, or post_license_receipt payload per D-017."""
    if not isinstance(payload, dict) or payload.get("success") is False:
        err_state = str((payload or {}).get("license_state_post") or (payload or {}).get("license_state") or "")
        return {
            "verified": False,
            "source": "cwc_receipt" if is_receipt else "cwc_status",
            "license_state": err_state or None,
            "failed": bool((payload or {}).get("error_message") or "fail" in err_state.lower()),
        }

    if is_receipt:
        raw_only_empty = not {
            k: v for k, v in payload.items() if k not in {"success", "operator_dispatch"}
        } or payload.get("raw") == ""
        if raw_only_empty:
            return {"verified": False, "source": "cwc_receipt", "failed": True}
        embedded_state = str(
            payload.get("license_state")
            or ((payload.get("LicenseStatus") or {}).get("State") if isinstance(payload.get("LicenseStatus"), dict) else "")
            or ""
        ).strip()
        if embedded_state and embedded_state.lower() not in ALLOWED_LICENSE_STATES and "accept" not in embedded_state.lower():
            if "fail" in embedded_state.lower() or "reject" in embedded_state.lower():
                return {"verified": False, "source": "cwc_receipt", "license_state": embedded_state, "failed": True}
        return {
            "verified": True,
            "source": "cwc_receipt",
            "license_state": embedded_state or "Verification Complete",
            "receipt_accepted": True,
            "failed": False,
        }

    # Normalize raw Status/InitialRegistrationStatus if un-normalized payload was returned (e.g. operator_dispatch)
    normalized = payload
    if "license_state" not in payload and "license_state_post" not in payload and any(
        k in payload for k in ("Status", "InitialRegistrationStatus", "SwitchLicenseStatus", "LicenseStatus")
    ):
        from services.qkview_service import _normalize_cwc_status

        normalized = {**payload, **_normalize_cwc_status(payload)}

    state = str(normalized.get("license_state_post") or normalized.get("license_state") or "").strip()
    asset_id = str(normalized.get("digital_asset_id_post") or normalized.get("digital_asset_id") or "").strip()
    expiry_date = normalized.get("license_expiry_date")
    expiry_days = normalized.get("license_expiry_days")

    has_expiry, is_expired = _has_valid_cwc_expiry(expiry_date, expiry_days)
    state_ok = state.lower() in ALLOWED_LICENSE_STATES
    proof_ok = state_ok and not is_expired and (bool(asset_id) or has_expiry)

    return {
        "verified": proof_ok,
        "source": "cwc_status",
        "license_state": state or None,
        "digital_asset_id": asset_id or None,
        "license_expiry_date": str(expiry_date).strip() if isinstance(expiry_date, str) and expiry_date.strip() else None,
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


def compute_modules_verification_state(
    db: Session,
    *,
    project_id: int,
    modules: list[ProjectModule],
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
            "config_invalidated_at",
            "jwt_invalidated_at",
        )
        if k in prior
    }
    if release_lock_revision:
        preserved_meta["release_lock_revision"] = release_lock_revision

    enabled_modules = [m for m in modules if getattr(m, "enabled", True)]
    traffic_gates = [m for m in enabled_modules if classify_stack_module_role(m) == "traffic_gate"]

    if is_destroying_or_destroyed:
        preserved_meta.pop("config_invalidated_at", None)
        preserved_meta.pop("jwt_invalidated_at", None)
        summary = sanitize_verification_summary(
            {
                **preserved_meta,
                "verification_stage": "unverified",
                "stages": {
                    "infrastructure_created": {"status": "pending"},
                    "bnk_ready": {"status": "pending"},
                    "licensed": {"status": "pending"},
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
    infra_modules = [m for m in enabled_modules if classify_stack_module_role(m) not in gate_roles]
    ready_gates = [m for m in enabled_modules if classify_stack_module_role(m) == "ready_gate"]
    license_gates = [m for m in enabled_modules if classify_stack_module_role(m) == "license_gate"]

    clusters = (
        db.query(KubernetesCluster)
        .filter(KubernetesCluster.project_id == project_id)
        .order_by(KubernetesCluster.id.asc())
        .all()
    )
    linked_cluster = clusters[0] if len(clusters) == 1 else None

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
    bnk_ready = False
    effective_reconciliation_revision = expected_cne_rev
    bnk_stage_info: dict[str, Any] = {"status": "pending", "source": "none"}
    if heal_status:
        bnk_stage_info["heal_status"] = heal_status

    if ready_gates:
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
                bnk_ready = True
                bnk_stage_info.update({"status": "verified", **latest_receipt_meta})
            else:
                bnk_stage_info["status"] = (
                    "degraded"
                    if heal_status in {"degraded", "unreachable"}
                    else ("pending" if any_stale else "failed")
                )
    else:
        if linked_cluster is not None:
            scan_data, scan_dt = _load_cluster_scan(db, linked_cluster)
            scan_fresh = config_inv_dt is None or (scan_dt is not None and scan_dt >= config_inv_dt)
            if scan_fresh and scan_data is not None:
                scan_ok, scan_degraded, scan_details = _evaluate_scan_readiness(scan_data)
                if scan_ok and (infrastructure_created or not infra_modules):
                    bnk_ready = True
                    bnk_stage_info.update({"status": "verified", **scan_details})
                elif scan_degraded or heal_status in {"degraded", "unreachable"}:
                    bnk_stage_info.update({"status": "degraded", **scan_details})
            elif heal_status in {"degraded", "unreachable"}:
                bnk_stage_info["status"] = "degraded"
        elif heal_status in {"degraded", "unreachable"}:
            bnk_stage_info["status"] = "degraded"

    # 3. licensed
    licensed = False
    license_stage_info: dict[str, Any] = {"status": "pending", "source": "none"}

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
            return (
                True,
                False,
                {
                    "source": cwc_meta.get("source") or "cwc_status",
                    "license_state": cwc_meta.get("license_state"),
                    "digital_asset_id": cwc_meta.get("digital_asset_id"),
                    "license_expiry_date": cwc_meta.get("license_expiry_date"),
                },
            )
        return False, bool(cwc_meta.get("failed")), {"license_state": cwc_meta.get("license_state")}

    if license_gates:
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
                licensed = True
                license_stage_info.update({"status": "verified", **lg_meta})
                preserved_meta.pop("jwt_invalidated_at", None)
            elif lg_jwt_stale_only and not lg_stale:
                cwc_ok, cwc_failed, cwc_details = _check_cluster_cwc()
                if cwc_ok:
                    licensed = True
                    license_stage_info.update({"status": "verified", **cwc_details})
                    preserved_meta.pop("jwt_invalidated_at", None)
                else:
                    license_stage_info.update(
                        {"status": "failed" if cwc_failed else "pending", "invalidated_reason": "jwt_token_rotated"}
                    )
            else:
                license_stage_info["status"] = "pending" if lg_stale else "failed"
    else:
        cwc_ok, cwc_failed, cwc_details = _check_cluster_cwc()
        if cwc_ok:
            licensed = True
            license_stage_info.update({"status": "verified", **cwc_details})
            preserved_meta.pop("jwt_invalidated_at", None)
        else:
            license_stage_info.update({"status": "failed" if cwc_failed else "pending", **cwc_details})

    # 4. traffic_verified
    traffic_verified = False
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
                traffic_verified = True
                traffic_stage_info.update({"status": "verified", **tg_meta})
            else:
                traffic_stage_info["status"] = "pending" if tg_stale else "failed"

    # Clear config_invalidated_at once all applicable stages have caught up
    if infrastructure_created and bnk_ready and (licensed or not license_gates) and (traffic_verified or not traffic_gates):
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
    if is_destroying_or_destroyed is None:
        is_destroying_or_destroyed = stack.status in (
            StackInstanceStatus.DESTROYING,
            StackInstanceStatus.DESTROYED,
        ) or (bool(modules) and all(m.status == ModuleStatus.DESTROYED for m in modules))

    state = compute_modules_verification_state(
        db,
        project_id=stack.project_id,
        modules=modules,
        prior_summary=stack.verification_summary if isinstance(stack.verification_summary, dict) else None,
        release_lock_revision=stack.release_lock_revision,
        is_destroying_or_destroyed=is_destroying_or_destroyed,
    )
    stack.infrastructure_created = state["infrastructure_created"]
    stack.bnk_ready = state["bnk_ready"]
    stack.licensed = state["licensed"]
    stack.traffic_verified = state["traffic_verified"]
    stack.verification_stage = state["verification_stage"]
    stack.verification_summary = state["verification_summary"]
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
        evaluated = evaluate_cwc_status_payload(cwc_payload, is_receipt=is_receipt)
        meta["cwc_license_verification"] = sanitize_verification_summary(
            {
                **evaluated,
                "verified_at": now_iso,
            }
        )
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

    stacks = (
        db.query(StackInstance)
        .filter(
            StackInstance.project_id == cluster.project_id,
            StackInstance.status != StackInstanceStatus.DESTROYED,
        )
        .all()
    )
    for stack in stacks:
        reconcile_stack_verification(db, stack)
    db.flush()
