"""
BNK Licensing routes — CWC license management.

Operator-first, legacy-fallback pattern (same as QKView routes):
  1. Try dispatching through the connected operator pod (mTLS via aiohttp)
  2. Fall back to legacy ephemeral curl pod approach via kubeconfig

Endpoints:
  GET  /api/licensing/{cluster_id}/status     — License + telemetry status
  GET  /api/licensing/{cluster_id}/report     — Telemetry report
  POST /api/licensing/{cluster_id}/activate   — Reactivate/switch license (raw JWT)
  POST /api/licensing/{cluster_id}/renew      — Full renewal: CPCL cleanup → CWC restart → activate
  POST /api/licensing/{cluster_id}/receipt    — Send signed manifest to CWC
  GET  /api/licensing/{cluster_id}/cwc-status — Full CWC connectivity check
"""

import asyncio
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from kubernetes import client as k8s_client
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from database import get_db, release_db_session, thread_db_scope
from models import KubernetesCluster, User
from routes.auth import (
    is_cluster_mutable,
    require_cluster_owner,
    require_cluster_read_access,
)
from services.kubernetes_service import KubernetesService
from services.operator_registry import (
    get_operator_for_cluster,
    operator_connections,
)
from services.qkview_service import (
    QKViewError,
    invalidate_license_status,
)
from services.qkview_service import (
    activate_license as legacy_activate_license,
)
from services.qkview_service import (
    check_cwc_available as legacy_check_cwc_available,
)
from services.qkview_service import (
    check_setup_status as legacy_check_cwc_api_setup_status,
)
from services.qkview_service import (
    ensure_valid_jwks as legacy_ensure_valid_jwks,
)
from services.qkview_service import (
    get_license_report as legacy_get_license_report,
)
from services.qkview_service import (
    get_license_status as legacy_get_license_status,
)
from services.qkview_service import (
    post_license_receipt as legacy_post_license_receipt,
)
from services.qkview_service import (
    renew_license as legacy_renew_license,
)
from services.qkview_service import (
    setup_cwc_api_certs as legacy_setup_cwc_api_certs,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/licensing", tags=["licensing"])


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class LicenseActivateRequest(BaseModel):
    """
    License activation request.

    The jwt field contains raw JWT object data (NOT JSON-wrapped).
    Per F5 docs, /reactivate expects raw JWT data sent with -d <JWT>.
    """

    jwt: str = Field(..., description="Raw JWT string for license activation")


class LicenseReceiptRequest(BaseModel):
    """
    License receipt request.

    The manifest field contains the raw signed manifest string from
    the F5 telemetry server. Per F5 docs, /receipt expects raw manifest
    data without curly brackets or quotes.
    """

    manifest: str = Field(..., description="Raw manifest string from F5 telemetry server")


class LicenseRenewRequest(BaseModel):
    """
    License renewal request.

    Default: Clean license switch via CWC /reactivate API.
    force=True: Nuclear renewal (CPCL cleanup + CWC restart + reactivate).
    """

    jwt: str = Field(..., description="Raw JWT string for the new/renewed license")
    force: bool = Field(
        False,
        description=(
            "If true, perform nuclear renewal: delete all CPCL state secrets, "
            "restart CWC pod, then reactivate. Use only when CWC is unresponsive. "
            "Default (false) uses the clean API-based switch."
        ),
    )


class LicenseActionResponse(BaseModel):
    """Response for license mutation endpoints (activate/receipt)."""

    model_config = ConfigDict(extra="allow")

    success: bool
    operator_dispatch: bool | None = None


class LicenseReportResponse(BaseModel):
    """Response for GET /api/licensing/{cluster_id}/report."""

    model_config = ConfigDict(extra="allow")

    success: bool
    raw: str | None = None
    operator_dispatch: bool | None = None


class LicenseStatusResponse(BaseModel):
    """Response for GET /api/licensing/{cluster_id}/status."""

    model_config = ConfigDict(extra="allow")

    success: bool
    operator_dispatch: bool | None = None


class CWCStatusResponse(BaseModel):
    """Response for GET /api/licensing/{cluster_id}/cwc-status."""

    model_config = ConfigDict(extra="allow")

    cwc_service_found: bool
    cwc_reachable: bool
    certs_mounted: bool
    setup_complete: bool
    cert_manager_available: bool
    message: str | None = None
    operator_dispatch: bool | None = None
    success: bool | None = None
    server_cert_exists: bool | None = None
    client_cert_exists: bool | None = None


class CWCAPISetupStatusResponse(BaseModel):
    """Response for GET /api/licensing/{cluster_id}/cwc-setup-status."""

    setup_complete: bool
    cert_manager_available: bool
    server_cert_exists: bool
    client_cert_exists: bool
    message: str
    certs_mounted: bool | None = None
    operator_dispatch: bool | None = None


class CWCAPISetupResponse(BaseModel):
    """Response for POST /api/licensing/{cluster_id}/cwc-setup."""

    model_config = ConfigDict(extra="allow")

    success: bool
    message: str | None = None
    steps: list[dict[str, object]] | None = None
    operator_dispatch: bool | None = None


# ---------------------------------------------------------------------------
# Operator dispatch helper
# ---------------------------------------------------------------------------


def _lookup_connected_operator_id(db: Session, cluster_id: int) -> str | None:
    with thread_db_scope(db) as worker_db:
        operator = get_operator_for_cluster(worker_db, cluster_id)
        if not operator:
            return None
        operator_id = str(operator.operator_id)
    return operator_id if operator_connections.is_connected(operator_id) else None


async def _try_operator_dispatch(
    db: Session,
    cluster_id: int,
    action: str,
    payload: dict | None = None,
    timeout: float = 60.0,
    release_before_io: bool = False,
) -> dict | None:
    """
    Try to dispatch a CWC command via the connected operator.

    Returns the result dict if an operator is available and the command succeeds.
    Returns None if no operator is connected (caller should fall back to legacy).
    """
    if release_before_io:
        release_db_session(db)
    operator_id = await asyncio.to_thread(_lookup_connected_operator_id, db, cluster_id)
    if not operator_id:
        return None

    try:
        result = await operator_connections.send_command(
            operator_id=operator_id,
            command={"action": action, "payload": payload or {}},
            timeout=timeout,
        )
        return result
    except (ConnectionError, TimeoutError) as e:
        logger.warning(
            f"Operator dispatch failed for {action} on cluster {cluster_id}: {e}. Falling back to legacy CWC path."
        )
        return None


def _strip_verified_at(val: object) -> object:
    if isinstance(val, dict):
        return {k: _strip_verified_at(v) for k, v in val.items() if k != "verified_at"}
    return val


def _sync_license_status_if_changed(db: Session, cluster_id: int, cwc_payload: dict) -> None:
    """Sync verification summary onto cluster/stacks, skipping DB write when unchanged."""
    from models import KubernetesCluster
    from services.stack_verification_service import (
        evaluate_cwc_status_payload,
        find_stacks_linked_to_cluster,
        sanitize_verification_summary,
        sync_cluster_verification_to_stacks,
    )

    if not isinstance(db, Session):
        return
    cluster = db.get(KubernetesCluster, cluster_id)
    if cluster is None or cluster.project_id is None:
        release_db_session(db)
        return
    existing_cwc = (
        cluster.meta_data.get("cwc_license_verification")
        if isinstance(cluster.meta_data, dict)
        else None
    )
    candidate = sanitize_verification_summary(
        evaluate_cwc_status_payload(cwc_payload, response_kind="status")
    )
    if isinstance(existing_cwc, dict) and _strip_verified_at(existing_cwc) == _strip_verified_at(candidate):
        linked = find_stacks_linked_to_cluster(db, cluster)
        expected_licensed = bool(candidate.get("verified"))
        if all(bool(getattr(s, "licensed", False)) == expected_licensed for s in linked):
            release_db_session(db)
            return
    sync_cluster_verification_to_stacks(db, cluster_id, cwc_payload=cwc_payload, response_kind="status")
    db.commit()
    release_db_session(db)


def _parse_expiry_days(expiry_str: object) -> int | None:
    if not isinstance(expiry_str, str) or not expiry_str.strip():
        return None
    try:
        dt = datetime.fromisoformat(expiry_str.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int((dt - datetime.now(UTC)).total_seconds() // 86400)
    except ValueError:
        return None


def _resolve_passive_license_fallback(
    cluster_obj: KubernetesCluster | None,
    k8s_service: KubernetesService | None,
) -> dict | None:
    """Read License CR status (f5-utils / f5-cne-core) or cached DB verification without creating pods."""
    if cluster_obj is None:
        return None

    # 1. Try reading cluster License CRs passively (zero pod creation, zero Secret reads)
    if k8s_service is not None:
        try:
            from services.qkview_service import _detect_cwc_namespace

            api_client = k8s_service.load_kubeconfig(cluster_obj)
            try:
                preferred_ns = _detect_cwc_namespace(api_client)
            except Exception:
                preferred_ns = "f5-utils"
            co_api = k8s_client.CustomObjectsApi(api_client)
            candidates: list[tuple[int, str, str, str, dict]] = []
            for group, version, plural in (
                ("k8s.f5net.com", "v1", "licenses"),
                ("license.k8s.f5net.com", "v1", "licenses"),
            ):
                try:
                    cr_list = co_api.list_cluster_custom_object(
                        group, version, plural, _request_timeout=(3, 6)
                    )
                except Exception:
                    continue
                for item in (cr_list or {}).get("items", []) or []:
                    if not isinstance(item, dict):
                        continue
                    status = item.get("status")
                    if not isinstance(status, dict):
                        continue
                    state = str(status.get("state") or "").strip()
                    if not state:
                        continue
                    meta = item.get("metadata") or {}
                    cr_ns = str(meta.get("namespace") or "")
                    cr_name = str(meta.get("name") or "bnk-license")
                    exp_str = str(status.get("licenseExpiryDate") or "")
                    ns_prio = 2 if cr_ns == preferred_ns else (1 if cr_ns in ("f5-utils", "f5-cne-core") else 0)
                    candidates.append((ns_prio, exp_str, cr_ns, cr_name, status))

            if candidates:
                candidates.sort(key=lambda row: (row[1], row[0]), reverse=True)
                _, exp_str, cr_ns, cr_name, status = candidates[0]
                expiry_date = exp_str or None
                desc = str(status.get("stateDescription") or "License verification complete").strip()
                return {
                    "success": True,
                    "installed": True,
                    "client_pod_running": False,
                    "passive_source": "license_cr",
                    "license_state": str(status.get("state") or "Active").strip(),
                    "entitlement_type": status.get("entitlementType"),
                    "digital_asset_id": status.get("digitalAssetID") or status.get("digitalAssetId"),
                    "license_expiry_date": expiry_date,
                    "license_expiry_days": _parse_expiry_days(expiry_date),
                    "cluster_name": cluster_obj.name,
                    "telemetry_state": "Passive (License CR)",
                    "telemetry_message": f"{desc} ({cr_ns}/{cr_name})",
                }
        except Exception as cr_err:
            logger.debug("Passive License CR lookup skipped for cluster %s: %s", cluster_obj.id, cr_err)

    # 2. Fall back to last verified CWC license summary stored on the cluster record
    meta_data = getattr(cluster_obj, "meta_data", None)
    meta_lic = meta_data.get("cwc_license_verification") if isinstance(meta_data, dict) else None
    if isinstance(meta_lic, dict) and (meta_lic.get("verified") or meta_lic.get("license_state")):
        expiry_date = meta_lic.get("license_expiry_date")
        expiry_days = _parse_expiry_days(expiry_date)
        if expiry_days is None and isinstance(meta_lic.get("license_expiry_days"), int):
            expiry_days = meta_lic["license_expiry_days"]
        return {
            "success": True,
            "installed": True,
            "client_pod_running": False,
            "passive_source": "cached_db",
            "license_state": str(
                meta_lic.get("license_state") or ("Active" if meta_lic.get("verified") else "Unknown")
            ),
            "entitlement_type": meta_lic.get("entitlement_type"),
            "digital_asset_id": meta_lic.get("digital_asset_id"),
            "license_expiry_date": expiry_date,
            "license_expiry_days": expiry_days,
            "cluster_name": cluster_obj.name,
            "telemetry_state": "Cached (Last Verified)",
            "telemetry_message": "Last verified CWC license state — click Refresh for live mTLS check",
        }

    return None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get(
    "/{cluster_id}/status",
    response_model=LicenseStatusResponse,
)
async def get_license_status_endpoint(
    cluster_id: int,
    force: bool = False,
    create_client_pod: bool = False,
    user: User = Depends(require_cluster_read_access),
    db: Session = Depends(get_db),
):
    """Get CWC license and telemetry status for a cluster."""
    from core.cache import cache

    def _check_can_mutate() -> bool:
        if not isinstance(user, User):
            return False
        with thread_db_scope(db) as worker_db:
            cluster_obj = worker_db.get(KubernetesCluster, cluster_id)
            return bool(cluster_obj is not None and is_cluster_mutable(user, cluster_obj, worker_db))

    release_db_session(db)
    can_mutate = await asyncio.to_thread(_check_can_mutate)
    allow_create_pod = (create_client_pod or force) and can_mutate
    cache_key = f"license:status:{cluster_id}"
    if not force:
        cached = cache.get(cache_key)
        if cached is not None and not (allow_create_pod and cached.get("client_pod_running") is False):
            return cached

    def _sync_in_thread(payload: dict) -> None:
        with thread_db_scope(db) as worker_db:
            _sync_license_status_if_changed(worker_db, cluster_id, payload)

    # Try operator path
    result = await _try_operator_dispatch(
        db,
        cluster_id,
        "cwc_license_status",
        release_before_io=True,
    )
    if result is not None:
        if not result.get("success"):
            raise HTTPException(
                status_code=502,
                detail=result.get("error_message", "Failed to get license status"),
            )
        response = {**result, "operator_dispatch": True}
        cache.set(cache_key, response, ttl_seconds=120)
        await asyncio.to_thread(_sync_in_thread, response)
        return response

    def _legacy_status_worker() -> dict:
        with thread_db_scope(db) as worker_db:
            cluster_obj = worker_db.get(KubernetesCluster, cluster_id) if isinstance(user, User) else None
            k8s_service = KubernetesService(worker_db)
            try:
                resp = legacy_get_license_status(
                    k8s_service,
                    cluster_id,
                    force=force,
                    allow_create_pod=allow_create_pod,
                )
                if not resp.get("success") and resp.get("installed") is not False:
                    fallback = _resolve_passive_license_fallback(cluster_obj, k8s_service)
                    if fallback is not None:
                        cache.set(cache_key, fallback, ttl_seconds=60)
                        return fallback
                if resp.get("success") or resp.get("installed") is False:
                    _sync_license_status_if_changed(worker_db, cluster_id, resp)
                return resp
            except Exception as e:
                fallback = _resolve_passive_license_fallback(cluster_obj, k8s_service)
                if fallback is not None:
                    cache.set(cache_key, fallback, ttl_seconds=60)
                    return fallback
                if isinstance(e, QKViewError):
                    raise HTTPException(
                        status_code=e.status_code or 502,
                        detail=str(e),
                    ) from e
                raise

    return await asyncio.to_thread(_legacy_status_worker)


@router.get(
    "/{cluster_id}/report",
    response_model=LicenseReportResponse,
    dependencies=[Depends(require_cluster_read_access)],
)
async def get_license_report_endpoint(
    cluster_id: int,
    force: bool = False,
    db: Session = Depends(get_db),
):
    """
    Get CWC telemetry report for a cluster.

    The report is only available when CWC telemetry state is
    "Config Report Ready to Download".
    """
    from core.cache import cache

    release_db_session(db)
    cache_key = f"license:report:{cluster_id}"
    if not force:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    result = await _try_operator_dispatch(
        db,
        cluster_id,
        "cwc_license_report",
        timeout=30.0,
        release_before_io=True,
    )
    if result is not None:
        if not result.get("success"):
            raise HTTPException(
                status_code=502,
                detail=result.get("error_message", "Failed to get license report"),
            )
        response = {**result, "operator_dispatch": True}
        cache.set(cache_key, response, ttl_seconds=60)
        return response

    def _legacy_report_worker() -> dict:
        with thread_db_scope(db) as worker_db:
            k8s_service = KubernetesService(worker_db)
            return legacy_get_license_report(k8s_service, cluster_id, force=force)

    try:
        return await asyncio.to_thread(_legacy_report_worker)
    except QKViewError as e:
        raise HTTPException(
            status_code=e.status_code or 502,
            detail=str(e),
        ) from e


@router.post(
    "/{cluster_id}/activate",
    response_model=LicenseActionResponse,
    dependencies=[Depends(require_cluster_owner)],
)
async def activate_license_endpoint(
    cluster_id: int,
    request: LicenseActivateRequest,
    db: Session = Depends(get_db),
):
    """
    Reactivate/switch CWC license on a cluster.

    Per F5 docs, this sends raw JWT data to the CWC /reactivate endpoint.
    Use this to activate an evaluation license, switch from eval to paid,
    or update an existing license.
    """
    from core.cache import cache
    from services.stack_verification_service import sync_cluster_verification_to_stacks

    def _sync_verification(cwc_payload: dict, response_kind: str) -> None:
        with thread_db_scope(db) as worker_db:
            sync_cluster_verification_to_stacks(
                worker_db, cluster_id, cwc_payload=cwc_payload, response_kind=response_kind
            )
            worker_db.commit()

    release_db_session(db)
    result = await _try_operator_dispatch(
        db,
        cluster_id,
        "cwc_license_activate",
        payload={"jwt": request.jwt},
    )
    if result is not None:
        if not result.get("success"):
            await asyncio.to_thread(_sync_verification, result, "mutation")
            raise HTTPException(
                status_code=502,
                detail=result.get("error_message", "Failed to activate license"),
            )
        invalidate_license_status(cluster_id)
        cache.delete(f"license:report:{cluster_id}")
        status_res = await _try_operator_dispatch(db, cluster_id, "cwc_license_status")
        if isinstance(status_res, dict) and status_res.get("success"):
            await asyncio.to_thread(_sync_verification, status_res, "status")
        else:
            await asyncio.to_thread(_sync_verification, result, "mutation")
        return {**result, "operator_dispatch": True}

    def _legacy_activate_worker() -> dict:
        with thread_db_scope(db) as worker_db:
            k8s_service = KubernetesService(worker_db)
            res = legacy_activate_license(k8s_service, cluster_id, request.jwt)
            worker_db.commit()
            return res

    try:
        result = await asyncio.to_thread(_legacy_activate_worker)
    except QKViewError as e:
        raise HTTPException(
            status_code=e.status_code or 502,
            detail=str(e),
        ) from e
    if not result.get("success"):
        raise HTTPException(
            status_code=502,
            detail=result.get("error_message", "License activation failed"),
        )
    invalidate_license_status(cluster_id)
    cache.delete(f"license:report:{cluster_id}")
    return result


@router.post(
    "/{cluster_id}/renew",
    response_model=LicenseActionResponse,
    dependencies=[Depends(require_cluster_owner)],
)
async def renew_license_endpoint(
    cluster_id: int,
    request: LicenseRenewRequest,
    db: Session = Depends(get_db),
):
    """
    Renew or switch a BNK license.
    """
    from core.cache import cache
    from services.stack_verification_service import sync_cluster_verification_to_stacks

    def _sync_verification(cwc_payload: dict, response_kind: str) -> None:
        with thread_db_scope(db) as worker_db:
            sync_cluster_verification_to_stacks(
                worker_db, cluster_id, cwc_payload=cwc_payload, response_kind=response_kind
            )
            worker_db.commit()

    release_db_session(db)
    action = "cwc_license_force_renew" if request.force else "cwc_license_renew"
    timeout = 180.0 if request.force else 60.0
    result = await _try_operator_dispatch(
        db,
        cluster_id,
        action,
        payload={"jwt": request.jwt, "force": request.force},
        timeout=timeout,
    )
    if result is not None:
        if not result.get("success"):
            await asyncio.to_thread(_sync_verification, result, "mutation")
            raise HTTPException(
                status_code=502,
                detail=result.get("error_message", "Failed to renew license"),
            )
        invalidate_license_status(cluster_id)
        cache.delete(f"license:report:{cluster_id}")
        status_res = await _try_operator_dispatch(db, cluster_id, "cwc_license_status")
        if isinstance(status_res, dict) and status_res.get("success"):
            await asyncio.to_thread(_sync_verification, status_res, "status")
        else:
            await asyncio.to_thread(_sync_verification, result, "mutation")
        return {**result, "operator_dispatch": True}

    def _legacy_renew_worker() -> dict:
        with thread_db_scope(db) as worker_db:
            k8s_service = KubernetesService(worker_db)
            res = legacy_renew_license(k8s_service, cluster_id, request.jwt, force=request.force)
            worker_db.commit()
            return res

    try:
        result = await asyncio.to_thread(_legacy_renew_worker)
    except QKViewError as e:
        raise HTTPException(
            status_code=e.status_code or 502,
            detail=str(e),
        ) from e
    if not result.get("success"):
        raise HTTPException(
            status_code=502,
            detail=result.get("error_message", "License renewal failed"),
        )
    invalidate_license_status(cluster_id)
    cache.delete(f"license:report:{cluster_id}")
    return result


@router.post(
    "/{cluster_id}/receipt",
    response_model=LicenseActionResponse,
    dependencies=[Depends(require_cluster_owner)],
)
async def post_license_receipt_endpoint(
    cluster_id: int,
    request: LicenseReceiptRequest,
    db: Session = Depends(get_db),
):
    """
    Send a signed manifest (receipt) back to CWC.
    """
    from core.cache import cache
    from services.stack_verification_service import sync_cluster_verification_to_stacks

    def _sync_receipt(cwc_payload: dict) -> None:
        with thread_db_scope(db) as worker_db:
            sync_cluster_verification_to_stacks(
                worker_db, cluster_id, cwc_payload=cwc_payload, is_receipt=True, response_kind="receipt"
            )
            worker_db.commit()

    release_db_session(db)
    result = await _try_operator_dispatch(
        db,
        cluster_id,
        "cwc_license_receipt",
        payload={"manifest": request.manifest},
    )
    if result is not None:
        await asyncio.to_thread(_sync_receipt, result)
        if not result.get("success"):
            raise HTTPException(
                status_code=502,
                detail=result.get("error_message", "Failed to post license receipt"),
            )
        cache.delete(f"license:report:{cluster_id}")
        return {**result, "operator_dispatch": True}

    def _legacy_receipt_worker() -> dict:
        with thread_db_scope(db) as worker_db:
            k8s_service = KubernetesService(worker_db)
            res = legacy_post_license_receipt(k8s_service, cluster_id, request.manifest)
            worker_db.commit()
            return res

    try:
        result = await asyncio.to_thread(_legacy_receipt_worker)
    except QKViewError as e:
        raise HTTPException(
            status_code=e.status_code or 502,
            detail=str(e),
        ) from e
    if not result.get("success"):
        raise HTTPException(
            status_code=502,
            detail=result.get("error_message", "License receipt failed"),
        )
    cache.delete(f"license:report:{cluster_id}")
    return result


@router.post(
    "/{cluster_id}/validate-jwks",
    response_model=LicenseActionResponse,
    dependencies=[Depends(require_cluster_owner)],
)
def validate_jwks_endpoint(
    cluster_id: int,
    db: Session = Depends(get_db),
):
    """
    Validate and fix the JWKS ConfigMap (cpcl-key-cm) on a cluster.
    """
    try:
        k8s_service = KubernetesService(db)
        cluster = k8s_service.get_cluster(cluster_id)
        api_client = k8s_service.load_kubeconfig(cluster)
        result = legacy_ensure_valid_jwks(api_client)
        return {"success": True, **result}
    except QKViewError as e:
        raise HTTPException(
            status_code=e.status_code or 502,
            detail=str(e),
        ) from e


@router.get(
    "/{cluster_id}/cwc-setup-status",
    response_model=CWCAPISetupStatusResponse,
    dependencies=[Depends(require_cluster_read_access)],
)
async def get_cwc_setup_status_endpoint(
    cluster_id: int,
    db: Session = Depends(get_db),
):
    """Check whether shared CWC API mTLS setup has been completed."""
    release_db_session(db)
    result = await _try_operator_dispatch(db, cluster_id, "cwc_check_status")
    if result is not None:
        return {
            "setup_complete": result.get("setup_complete", False),
            "cert_manager_available": result.get("cert_manager_available", False),
            "server_cert_exists": result.get("server_cert_exists", False),
            "client_cert_exists": result.get("client_cert_exists", False),
            "certs_mounted": result.get("certs_mounted", False),
            "message": (
                "CWC API mTLS setup is complete" if result.get("setup_complete") else "CWC API mTLS setup is required"
            ),
            "operator_dispatch": True,
        }

    def _legacy_setup_status_worker() -> dict:
        with thread_db_scope(db) as worker_db:
            k8s_service = KubernetesService(worker_db)
            return legacy_check_cwc_api_setup_status(k8s_service, cluster_id)

    try:
        return await asyncio.to_thread(_legacy_setup_status_worker)
    except Exception as e:
        return {
            "setup_complete": False,
            "cert_manager_available": False,
            "server_cert_exists": False,
            "client_cert_exists": False,
            "certs_mounted": False,
            "message": str(e),
        }


@router.post(
    "/{cluster_id}/cwc-setup",
    response_model=CWCAPISetupResponse,
    dependencies=[Depends(require_cluster_owner)],
)
async def run_cwc_setup_endpoint(
    cluster_id: int,
    db: Session = Depends(get_db),
):
    """Run one-time cert-manager setup for the shared CWC REST API mTLS certs."""
    release_db_session(db)
    result = await _try_operator_dispatch(
        db,
        cluster_id,
        "cwc_setup_certs",
        timeout=120.0,
    )
    if result is not None:
        if not result.get("success"):
            raise HTTPException(
                status_code=502,
                detail=result.get("error_message", "CWC cert setup failed via operator"),
            )
        invalidate_license_status(cluster_id)
        return {**result, "operator_dispatch": True}

    def _legacy_run_setup_worker() -> dict:
        with thread_db_scope(db) as worker_db:
            k8s_service = KubernetesService(worker_db)
            return legacy_setup_cwc_api_certs(k8s_service, cluster_id)

    return await asyncio.to_thread(_legacy_run_setup_worker)


@router.get(
    "/{cluster_id}/cwc-status",
    response_model=CWCStatusResponse,
    dependencies=[Depends(require_cluster_read_access)],
)
async def get_cwc_status_endpoint(
    cluster_id: int,
    force: bool = False,
    db: Session = Depends(get_db),
):
    """
    Full CWC connectivity and certificate status check.
    """
    from core.cache import cache

    release_db_session(db)
    cache_key = f"cwc:status:{cluster_id}"
    if not force:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    result = await _try_operator_dispatch(
        db,
        cluster_id,
        "cwc_check_status",
        timeout=30.0,
    )
    if result is not None:
        response = {**result, "operator_dispatch": True}
        if result.get("success"):
            cache.set(cache_key, response, ttl_seconds=120)
        return response

    def _legacy_cwc_status():
        with thread_db_scope(db) as worker_db:
            k8s_service = KubernetesService(worker_db)
            available = legacy_check_cwc_available(k8s_service, cluster_id)
            cwc_found = available.get("available", False)

            cert_manager_ok = False
            api_client = None
            try:
                cluster = k8s_service.get_cluster(cluster_id)
                api_client = k8s_service.load_kubeconfig(cluster)
                from services.qkview_service import _check_cert_manager_available

                cert_manager_ok = _check_cert_manager_available(api_client)
            except Exception:
                pass

            cwc_license_certs_ok = False
            avail_msg = available.get("message", "")
            is_read_only = bool(available.get("read_only")) or "403" in avail_msg or "forbidden" in avail_msg.lower()
            cwc_service_found = cwc_found or "No CWC mTLS certificates found" in avail_msg
            if (
                api_client is not None
                and not is_read_only
                and (cwc_service_found or "not found in any namespace" not in avail_msg)
            ):
                try:
                    from services.qkview_service import (
                        CWC_LICENSE_CERTS_SECRET,
                        _detect_cwc_namespace,
                        _secret_exists,
                    )

                    cwc_ns = _detect_cwc_namespace(api_client)
                    cwc_license_certs_ok = _secret_exists(api_client, CWC_LICENSE_CERTS_SECRET, cwc_ns)
                except Exception:
                    pass

            resp = {
                "cwc_service_found": cwc_service_found,
                "cwc_reachable": cwc_found,
                "certs_mounted": cwc_found or cwc_license_certs_ok,
                "setup_complete": cwc_found,
                "cert_manager_available": cert_manager_ok,
                "message": avail_msg,
            }

            status_ok = True
            if cwc_found:
                try:
                    status_payload = legacy_get_license_status(k8s_service, cluster_id, force=force)
                    resp["status"] = status_payload
                    if status_payload.get("client_pod_running") is False or status_payload.get("read_only") is True:
                        resp["cwc_reachable"] = False
                except Exception as status_err:
                    status_ok = False
                    logger.debug("Could not fetch CWC /status payload: %s", status_err)

            return resp, cwc_service_found, status_ok

    try:
        response, _cwc_found, status_ok = await asyncio.to_thread(_legacy_cwc_status)
        if status_ok:
            cache.set(cache_key, response, ttl_seconds=120)
        return response
    except QKViewError as e:
        return {
            "cwc_service_found": False,
            "cwc_reachable": False,
            "certs_mounted": False,
            "setup_complete": False,
            "cert_manager_available": False,
            "message": str(e),
        }
