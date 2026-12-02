"""Transactional operator activation of catalog modules and removed identities."""

from sqlalchemy.orm import Session

from core.cache import invalidate_cache
from core.errors import BadRequestError, NotFoundError
from models import ModuleLibrary, ModuleSource
from schemas.catalog_lifecycle import ModuleActivationRequest
from services.module_version_query import recompute_is_latest
from utils.catalog_lifecycle import module_identity, set_operator_removed


def activate_module(db: Session, body: ModuleActivationRequest, *, module_id: int | None = None,
                    source_id: int | None = None) -> dict:
    anchor = db.get(ModuleLibrary, module_id) if module_id is not None else None
    if module_id is not None and anchor is None:
        raise NotFoundError("module", module_id)
    if anchor is not None:
        source_id = anchor.module_source_id
    source = db.get(ModuleSource, source_id) if source_id is not None else None
    if source_id is not None and source is None:
        raise NotFoundError("module_source", source_id)
    target = anchor
    if body.path is not None:
        if source_id is None:
            raise BadRequestError("Path/version activation requires a catalog source")
        identity = (source_id, body.path, body.version)
        target = db.query(ModuleLibrary).filter(ModuleLibrary.module_source_id == source_id,
                   ModuleLibrary.path == body.path, ModuleLibrary.version == body.version).first()
    elif anchor is not None:
        identity = module_identity(anchor)
    else:
        raise BadRequestError("Source activation requires path and version")
    if target is not None and body.is_active and (target.validation_error or target.execution_engine is None):
        raise BadRequestError("Cannot activate an invalid catalog module", code="MODULE_INVALID")
    set_operator_removed(db, "module", identity, removed=not body.is_active)
    if target is not None:
        target.is_active = body.is_active
        if source_id is not None:
            recompute_is_latest(db, source_id, target.path)
    db.flush()
    if source is not None:
        source.module_count = db.query(ModuleLibrary.path).filter(ModuleLibrary.module_source_id == source_id,
                                ModuleLibrary.is_active).distinct().count()
    invalidate_cache("module_library:*")
    return {"success": True, "is_active": body.is_active}
