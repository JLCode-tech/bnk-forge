"""Persist operator opt-outs independently of deleted catalog rows.

ApplicationSetting already provides durable, transactional storage; these internal
keys are not system defaults and therefore are never overwritten by startup seed.
"""

import hashlib
import json

from sqlalchemy.orm import Session

from models import ApplicationSetting
from services.git_auth_service import GitAuthService


def source_identity(source) -> tuple[str, str]:
    url = GitAuthService.strip_url_credentials(source.url or "").strip().rstrip("/").removesuffix(".git")
    return url, (source.git_ref or source.branch or "main").strip()


def _key(kind: str, identity: tuple) -> str:
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return f"catalog.operator_removed.{kind}.{digest}"


def operator_removed(db: Session, kind: str, identity: tuple) -> bool:
    return db.query(ApplicationSetting.id).filter(ApplicationSetting.key == _key(kind, identity)).first() is not None


def set_operator_removed(db: Session, kind: str, identity: tuple, removed: bool = True) -> None:
    key = _key(kind, identity)
    row = db.query(ApplicationSetting).filter(ApplicationSetting.key == key).first()
    if removed and row is None:
        db.add(ApplicationSetting(key=key, value="true", category="catalog_lifecycle", is_encrypted=False))
    elif not removed and row is not None:
        db.delete(row)
    db.flush()


def blueprint_identity(release) -> tuple:
    return (*source_identity(release.source), release.blueprint_id, release.blueprint_version)


def module_identity(module) -> tuple:
    return (module.module_source_id, module.path or module.source_path or "", module.version)


def inactive_stack_reason(db: Session, stack, deployable_release_id: int | None = None) -> str | None:
    from models import BlueprintRelease, BnkDeployableRelease

    if deployable_release_id is not None:
        deployable = db.get(BnkDeployableRelease, deployable_release_id)
        if deployable is None or not deployable.is_active:
            return "BNK deployable release is inactive or missing"
        if deployable.source is not None and not deployable.source.is_active:
            return "BNK release source is inactive"
        if deployable.bnk_release is not None and not deployable.bnk_release.is_active:
            return "BNK release is inactive"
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
