"""Persist operator opt-outs independently of deleted catalog rows.

ApplicationSetting already provides durable, transactional storage; these internal
keys are not system defaults and therefore are never overwritten by startup seed.
"""

import hashlib
import json

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session

from models import ApplicationSetting
from services.git_auth_service import GitAuthService


def source_identity(source) -> tuple[str, str]:
    url = GitAuthService.strip_url_credentials(source.url or "").strip().rstrip("/").removesuffix(".git")
    ref = (source.git_ref or source.branch or "main").strip().removeprefix("refs/heads/").removeprefix("refs/tags/")
    return url, ref


def lock_catalog_identity(db: Session, identity: str) -> None:
    """Serialize check-then-write on PostgreSQL, including rows not yet present."""
    if db.get_bind().dialect.name == "postgresql":
        key = int.from_bytes(hashlib.sha256(identity.encode()).digest()[:8], "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def _key(kind: str, identity: tuple) -> str:
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return f"catalog.operator_removed.{kind}.{digest}"


def operator_removed(db: Session, kind: str, identity: tuple) -> bool:
    return db.query(ApplicationSetting.id).filter(ApplicationSetting.key == _key(kind, identity)).first() is not None


def set_operator_removed(db: Session, kind: str, identity: tuple, removed: bool = True) -> None:
    key = _key(kind, identity)
    lock_catalog_identity(db, key)
    row = db.query(ApplicationSetting).filter(ApplicationSetting.key == key).first()
    if removed and row is None:
        try:
            with db.begin_nested():
                db.add(ApplicationSetting(key=key, value="true", category="catalog_lifecycle", is_encrypted=False))
                db.flush()
        except IntegrityError:
            if not operator_removed(db, kind, identity):
                raise
    elif not removed and row is not None:
        db.delete(row)
    db.flush()


def blueprint_identity(release) -> tuple:
    return (*source_identity(release.source), release.blueprint_id, release.blueprint_version)


def module_identity(module) -> tuple:
    return (module.module_source_id, module.path or module.source_path or "", module.version)


def inactive_deployable_reason(release) -> str | None:
    if release is None:
        return None
    if not release.is_active:
        return "BNK deployable release is inactive"
    if release.source is not None and not release.source.is_active:
        return "BNK release source is inactive"
    if release.bnk_release is not None and not release.bnk_release.is_active:
        return "BNK release is inactive"
    return None


def inactive_stack_reason(db: Session, stack, deployable_release_id: int | None = None) -> str | None:
    from models import BlueprintRelease, BnkDeployableRelease

    if deployable_release_id is None and getattr(stack, "deployable_release_id", None) is not None:
        deployable_release_id = stack.deployable_release_id
    if deployable_release_id is None:
        from models.bare_metal import BareMetalHost

        variables = stack.variables or {}
        for value in [variables, *variables.values()]:
            raw = value.get("bare_metal_host_id") if isinstance(value, dict) else None
            if raw is not None:
                try:
                    host = db.get(BareMetalHost, int(raw))
                except (ValueError, TypeError):
                    continue
                if host is not None:
                    reason = inactive_deployable_reason(host.version_profile)
                    if reason:
                        return reason
    if deployable_release_id is not None:
        deployable = db.get(BnkDeployableRelease, deployable_release_id)
        if deployable is None:
            return "BNK deployable release is inactive or missing"
        reason = inactive_deployable_reason(deployable)
        if reason:
            return reason
    if stack.template is not None and not stack.template.is_active:
        return "Stack template is inactive"
    if stack.blueprint_release_id is not None:
        release = db.get(BlueprintRelease, stack.blueprint_release_id)
        if release is None or not release.is_active:
            return "Blueprint release is inactive"
        if release.source is None or not release.source.is_active:
            return "Blueprint source is inactive"
    elif stack.template is None:
        return "Stack has no deployable template or blueprint release"
    return None


def allow_auto_apply(module) -> bool:
    """An init may finish after retirement; skip apply without an orphan task."""
    import logging

    from core.errors import BadRequestError

    try:
        assert_module_catalog_active(module)
    except BadRequestError as exc:
        logging.getLogger(__name__).warning("Auto-apply skipped for module %s: %s", module.id, exc)
        return False
    return True


def assert_module_catalog_active(module) -> None:
    """Gate execution, never destruction; history remains readable."""
    from core.errors import BadRequestError

    library = module.library_module
    if library is not None and (not library.is_active or (library.source is not None and not library.source.is_active)):
        raise BadRequestError("Module or module source is inactive", code="MODULE_CATALOG_INACTIVE")
    db = object_session(module)
    if db is not None and module.stack_instance is not None:
        reason = inactive_stack_reason(db, module.stack_instance)
        if reason:
            raise BadRequestError(reason, code="STACK_CATALOG_INACTIVE")


CURATION_POLICY_SETTING_KEY = "catalog.curation_policy"
DEFAULT_CURATED_BLUEPRINT_IDS: tuple[str, ...] = (
    "aws-eks-bnk-secure",
    "aws-eks-bnk-traffic",
    "aws-eks-existing-cluster",
    "aws-eks-existing-cluster-with-hp-nodes",
    "gcp-gke-foundation",
    "azure-aks-foundation",
    "openshift-bnk-existing-cluster",
)


def default_curation_policy() -> dict[str, object]:
    return {
        "curated_mode": True,
        "enabled_blueprint_ids": list(DEFAULT_CURATED_BLUEPRINT_IDS),
    }


def ensure_default_curation_policy(db: Session) -> dict[str, object]:
    row = db.query(ApplicationSetting).filter(ApplicationSetting.key == CURATION_POLICY_SETTING_KEY).first()
    if row is None:
        policy = default_curation_policy()
        db.add(
            ApplicationSetting(
                key=CURATION_POLICY_SETTING_KEY,
                value=json.dumps(policy),
                value_type="json",
                description="Curated catalog visibility policy for /stacks and /catalog",
                category="catalog_lifecycle",
                is_encrypted=False,
            )
        )
        db.flush()
        return policy
    return get_catalog_curation_policy(db)


def get_catalog_curation_policy(db: Session) -> dict[str, object]:
    row = db.query(ApplicationSetting).filter(ApplicationSetting.key == CURATION_POLICY_SETTING_KEY).first()
    if row is None or not row.value:
        return default_curation_policy()
    try:
        parsed = json.loads(row.value)
        if not isinstance(parsed, dict):
            return default_curation_policy()
        curated_mode = bool(parsed.get("curated_mode", True))
        raw_ids = parsed.get("enabled_blueprint_ids")
        if isinstance(raw_ids, list):
            enabled_ids = [str(x).strip() for x in raw_ids if str(x).strip()]
        else:
            enabled_ids = list(DEFAULT_CURATED_BLUEPRINT_IDS)
        return {
            "curated_mode": curated_mode,
            "enabled_blueprint_ids": enabled_ids,
        }
    except Exception:
        return default_curation_policy()


def save_catalog_curation_policy(
    db: Session,
    *,
    curated_mode: bool,
    enabled_blueprint_ids: list[str] | None = None,
) -> dict[str, object]:
    lock_catalog_identity(db, CURATION_POLICY_SETTING_KEY)
    current = get_catalog_curation_policy(db)
    next_ids = (
        list(dict.fromkeys(str(x).strip() for x in enabled_blueprint_ids if str(x).strip()))
        if enabled_blueprint_ids is not None
        else list(current["enabled_blueprint_ids"])  # type: ignore[arg-type]
    )
    policy = {"curated_mode": bool(curated_mode), "enabled_blueprint_ids": next_ids}
    row = db.query(ApplicationSetting).filter(ApplicationSetting.key == CURATION_POLICY_SETTING_KEY).first()
    serialized = json.dumps(policy)
    if row is None:
        db.add(
            ApplicationSetting(
                key=CURATION_POLICY_SETTING_KEY,
                value=serialized,
                value_type="json",
                description="Curated catalog visibility policy for /stacks and /catalog",
                category="catalog_lifecycle",
                is_encrypted=False,
            )
        )
    else:
        row.value = serialized
        row.value_type = "json"
        row.category = "catalog_lifecycle"
    db.flush()
    return policy


def effective_enabled_blueprint_ids(db: Session, policy: dict[str, object] | None = None) -> set[str]:
    from models import BlueprintRelease

    resolved = policy or get_catalog_curation_policy(db)
    enabled = set(resolved.get("enabled_blueprint_ids") or [])  # type: ignore[arg-type]
    if "openshift-bnk-existing-cluster" in enabled:
        has_active_ocp_bnk = (
            db.query(BlueprintRelease.id)
            .filter(
                BlueprintRelease.blueprint_id == "openshift-bnk-existing-cluster",
                BlueprintRelease.is_active == True,  # noqa: E712
                BlueprintRelease.release_state.in_(["imported", "approved"]),
            )
            .first()
            is not None
        )
        if not has_active_ocp_bnk:
            enabled.add("ocp-connection")
    return enabled
