"""
Project Module Management Routes — Module CRUD, Status, Variables, Dependencies.

Thin HTTP handlers delegating to ProjectModuleService.

Execution (init/plan/apply/destroy) -> routes/project_execution.py
Deployment history & state          -> routes/project_deployments.py
Variable mappings & templates       -> routes/project_variable_mappings.py
"""

import re
from contextvars import ContextVar

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from core.errors import BadRequestError, NotFoundError, ValidationError, handle_route_errors
from database import get_db
from models import User
from routes.auth import (
    require_module_owner,
    require_module_read_access,
    require_project_owner,
    require_project_read_access,
    require_viewer,
)
from services.project_module_service import ProjectModuleService
from services.secret_containment import path_matches_sensitive_nested
from utils.security import is_sensitive_key

router = APIRouter(prefix="/api/project-modules", tags=["project-modules"])

_DANGEROUS_SHELL_CHARS = (";", "|", "&", "`", "$", "(", ")")
_VAR_KEY_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_HTTP_SCHEMA_AWARE_VALIDATION: ContextVar[bool] = ContextVar(
    "_HTTP_SCHEMA_AWARE_VALIDATION", default=False
)


def validate_module_override_shell_safety(
    v: dict | None,
    *,
    sensitive_top_names: set[str] | None = None,
    sensitive_nested_paths: set[tuple[str, ...]] | None = None,
    raise_app_validation_error: bool = True,
) -> None:
    """Validate non-sensitive module override values against shell metacharacters.

    - Top-level keys are validated as Terraform identifiers (``^[a-z_][a-z0-9_]*$``).
    - Nested object properties and map keys may use arbitrary non-empty strings
      (e.g. ``BindUser``, ``repo.f5.com``).
    - Sensitive fields (identified by schema, blueprint provenance, scoped secret
      history, or key heuristics) are exempt from shell-metacharacter checks so
      valid passwords/tokens are never rejected.
    """
    if not v:
        return
    top_sens = set(sensitive_top_names or set())
    nested_sens = set(sensitive_nested_paths or set())

    def _fail(field: str, msg: str) -> None:
        if raise_app_validation_error:
            raise ValidationError(field, msg)
        raise ValueError(msg)

    def _walk(cur_path: tuple[str, ...], val: object, parent_sensitive: bool) -> None:
        key_name = cur_path[-1]
        is_top = len(cur_path) == 1
        field_sens = (
            parent_sensitive
            or (is_top and key_name in top_sens)
            or path_matches_sensitive_nested(cur_path, nested_sens)
            or is_sensitive_key(key_name)
        )
        if isinstance(val, dict):
            for nk, nv in val.items():
                if not isinstance(nk, str) or not nk or "\x00" in nk or len(nk) > 512:
                    _fail(key_name, "Invalid nested object/map key")
                _walk((*cur_path, nk), nv, field_sens)
            return
        if isinstance(val, list):
            for idx, item in enumerate(val):
                _walk((*cur_path, str(idx)), item, field_sens)
            return
        if field_sens or val is None or isinstance(val, (bool, int, float)):
            return
        value_str = str(val)
        if any(char in value_str for char in _DANGEROUS_SHELL_CHARS):
            _fail(key_name, f"Variable '{key_name}' contains potentially dangerous shell characters")

    for top_key, top_val in v.items():
        if not isinstance(top_key, str) or not _VAR_KEY_RE.match(top_key):
            _fail(
                str(top_key),
                f'Invalid variable name "{top_key}". Must be lowercase, start with letter/underscore',
            )
        _walk((top_key,), top_val, False)


def _validate_module_variable_overrides(v: dict | None) -> dict | None:
    """Pydantic validator: validate top-level variable names and standalone fallback checks."""
    if not v:
        return v
    for key, val in v.items():
        if not isinstance(key, str) or not _VAR_KEY_RE.match(key):
            raise ValueError(f'Invalid variable name "{key}". Must be lowercase, start with letter/underscore')
        if isinstance(val, dict):
            for nk in val.keys():
                if not isinstance(nk, str) or not nk or "\x00" in nk:
                    raise ValueError("Invalid nested object/map key")

    # Standalone schema instantiation (outside HTTP request lifecycle) lacks DB/schema
    # context, so run heuristic-only shell checks; HTTP requests defer to the
    # schema/provenance-aware check in the route handler.
    if not _HTTP_SCHEMA_AWARE_VALIDATION.get():
        validate_module_override_shell_safety(v, raise_app_validation_error=False)
    return v


# ============================================================================
# Pydantic Schemas
# ============================================================================


class AddModuleRequest(BaseModel):
    """Schema for adding a module to a project"""

    module_library_id: int = Field(..., gt=0, description="ID of module from library")
    path_in_project: str = Field(
        ..., min_length=1, max_length=1000, description="Path where module will be created (e.g., 'infra/vpc')"
    )
    variable_overrides: dict | None = Field(default_factory=dict)
    deployment_order: int = Field(default=0, ge=0, le=9999)

    @field_validator("path_in_project")
    @classmethod
    def validate_path(cls, v):
        """Validate path doesn't contain dangerous characters"""
        if ".." in v or v.startswith("/"):
            raise ValueError('Path cannot contain ".." or start with "/"')
        if not re.match(r"^[a-zA-Z0-9/_-]+$", v):
            raise ValueError("Path can only contain alphanumeric, /, _, and - characters")
        return v

    @field_validator("variable_overrides")
    @classmethod
    def validate_variables(cls, v):
        """Validate variable names and non-secret values."""
        return _validate_module_variable_overrides(v)


class UpdateModuleRequest(BaseModel):
    """Schema for updating module configuration"""

    variable_overrides: dict | None = None
    deployment_order: int | None = None
    enabled: bool | None = None

    @field_validator("variable_overrides")
    @classmethod
    def validate_variables(cls, v):
        """Validate variable names and non-secret values consistently with AddModuleRequest."""
        return _validate_module_variable_overrides(v)


class ValidateVariablesRequest(BaseModel):
    """Schema for validating variable values"""

    module_library_id: int = Field(..., gt=0)
    variables: dict = Field(..., description="Variable name -> value mapping")

    @field_validator("variables")
    @classmethod
    def validate_variable_names(cls, v):
        for key in v.keys():
            if not re.match(r"^[a-z_][a-z0-9_]*$", key):
                raise ValueError(f'Invalid variable name "{key}". Must be lowercase, start with letter/underscore')
        return v


class SetDependenciesRequest(BaseModel):
    """Schema for setting module dependencies"""

    dependencies: list[int] = Field(default_factory=list, description="List of module IDs this module depends on")

    @field_validator("dependencies")
    @classmethod
    def validate_dependencies(cls, v):
        if len(v) != len(set(v)):
            raise ValueError("Dependencies list contains duplicates")
        return v


class ModuleStateTransitionEntry(BaseModel):
    """One row of a module's state-transition audit log (Phase 2)."""

    id: int
    from_status: str
    to_status: str
    task_id: int | None = None
    fence_token: int | None = None
    reason: str | None = None
    at: object  # datetime — Pydantic v2 serializes via model_config below

    model_config = {"from_attributes": True}


class ModuleStateHistoryResponse(BaseModel):
    """Response schema for GET /api/project-modules/{module_id}/state-history."""

    module_id: int
    count: int
    transitions: list[ModuleStateTransitionEntry]


# ============================================================================
# Variable Validation
# ============================================================================


@router.post("/validate-variables", dependencies=[Depends(require_viewer)])
def validate_variables(request: ValidateVariablesRequest, db: Session = Depends(get_db)):
    """Validate variable values against module schema"""
    svc = ProjectModuleService(db)
    return svc.validate_variables(request.module_library_id, request.variables)


# ============================================================================
# Module CRUD
# ============================================================================


@router.get("/project/{project_id}", dependencies=[Depends(require_project_read_access)])
def list_project_modules(project_id: int, db: Session = Depends(get_db)):
    """List all modules added to a project"""
    svc = ProjectModuleService(db)
    return svc.list_modules(project_id)


@router.post("/project/{project_id}/add")
@router.post("/{project_id}/add", include_in_schema=False)  # alias for /api/project-modules/{id}/add callers
@handle_route_errors("add module to project")
def add_module_to_project(
    project_id: int,
    request: AddModuleRequest,
    user: User = Depends(require_project_owner),
    db: Session = Depends(get_db),
):
    """Add a module from the library to a project"""
    from models import ModuleLibrary
    from services.secret_containment import collect_add_module_effective_sensitivity

    svc = ProjectModuleService(db)
    lib_mod = db.query(ModuleLibrary).filter(ModuleLibrary.id == request.module_library_id).first()
    eff_top, eff_nested = collect_add_module_effective_sensitivity(
        db,
        project_id,
        lib_mod,
        request.path_in_project,
    )
    validate_module_override_shell_safety(
        request.variable_overrides,
        sensitive_top_names=eff_top,
        sensitive_nested_paths=eff_nested,
    )
    result = svc.add_module(
        project_id=project_id,
        module_library_id=request.module_library_id,
        path_in_project=request.path_in_project,
        variable_overrides=request.variable_overrides,
        deployment_order=request.deployment_order,
    )
    db.commit()
    return result


@router.put("/{module_id}")
@handle_route_errors("update project module")
def update_project_module(
    module_id: int,
    request: UpdateModuleRequest,
    user: User = Depends(require_module_owner),
    db: Session = Depends(get_db),
):
    """Update module configuration"""
    from services.secret_containment import collect_module_effective_sensitivity

    svc = ProjectModuleService(db)
    if request.variable_overrides is not None:
        mod_obj = svc.get_module(module_id)
        eff_top, eff_nested = collect_module_effective_sensitivity(db, mod_obj)
        validate_module_override_shell_safety(
            request.variable_overrides,
            sensitive_top_names=eff_top,
            sensitive_nested_paths=eff_nested,
        )
    result = svc.update_module(
        module_id=module_id,
        variable_overrides=request.variable_overrides,
        deployment_order=request.deployment_order,
        enabled=request.enabled,
    )
    db.commit()
    return result


class ChangeModuleVersionRequest(BaseModel):
    """Schema for re-pinning a project module to a different catalog version (D-033)."""

    target_version: str = Field(..., min_length=1, max_length=100, description="Catalog version to pin, e.g. '1.20.0'")


@router.post("/{module_id}/change-version")
@handle_route_errors("change project module version")
def change_project_module_version(
    module_id: int,
    request: ChangeModuleVersionRequest,
    user: User = Depends(require_module_owner),
    db: Session = Depends(get_db),
):
    """Re-pin a project module to a different catalog version of its module path.

    Explicit operator action (D-033): the new version's manifest takes effect on
    the module's next plan/apply/destroy — nothing is re-deployed by this call.
    """
    svc = ProjectModuleService(db)
    result = svc.change_module_version(module_id, request.target_version)
    db.commit()
    return result


@router.delete("/{module_id}")
@handle_route_errors("remove module from project")
def remove_module_from_project(
    module_id: int, user: User = Depends(require_module_owner), db: Session = Depends(get_db)
):
    """Remove a module from a project"""
    svc = ProjectModuleService(db)
    result = svc.remove_module(module_id)
    db.commit()
    return result


# ============================================================================
# Status & Variables
# ============================================================================


@router.get("/{module_id}/status", dependencies=[Depends(require_module_read_access)])
def get_module_status(module_id: int, db: Session = Depends(get_db)):
    """Get current status of a module"""
    svc = ProjectModuleService(db)
    return svc.get_module_status(module_id)


@router.get(
    "/{module_id}/state-history",
    dependencies=[Depends(require_module_read_access)],
    response_model=ModuleStateHistoryResponse,
)
@handle_route_errors("get module state history")
def get_module_state_history(
    module_id: int,
    limit: int = 50,
    db: Session = Depends(get_db),
):
    """Return the audit log of status transitions for a module.

    Phase 2 of the locking RFC. Each row records `from_status -> to_status`
    plus the task_id, fence_token (if under-lock), reason, and timestamp.
    Use this when a module appears stuck or has misbehaved — the timeline
    shows exactly when each state was set, by which task, and why.
    """
    if limit < 1 or limit > 500:
        raise BadRequestError("limit must be between 1 and 500")
    from models import ModuleStateTransition, ProjectModule

    if db.query(ProjectModule).filter(ProjectModule.id == module_id).first() is None:
        raise NotFoundError("project module", module_id)

    rows = (
        db.query(ModuleStateTransition)
        .filter(ModuleStateTransition.module_id == module_id)
        .order_by(ModuleStateTransition.at.desc())
        .limit(limit)
        .all()
    )
    return ModuleStateHistoryResponse(
        module_id=module_id,
        count=len(rows),
        transitions=[
            ModuleStateTransitionEntry(
                id=r.id,
                from_status=r.from_status,
                to_status=r.to_status,
                task_id=r.task_id,
                fence_token=r.fence_token,
                reason=r.reason,
                at=r.at,
            )
            for r in rows
        ],
    )


@router.get("/{module_id}/variables", dependencies=[Depends(require_module_read_access)])
def get_module_variables(module_id: int, db: Session = Depends(get_db)):
    """Get variables for a project module"""
    svc = ProjectModuleService(db)
    return svc.get_module_variables(module_id)


class UpdateModuleVariablesRequest(BaseModel):
    variables: dict | None = None
    variable_overrides: dict | None = None


@router.put("/{module_id}/variables")
@handle_route_errors("update module variables")
def update_module_variables(
    module_id: int,
    request: UpdateModuleVariablesRequest,
    user: User = Depends(require_module_owner),
    db: Session = Depends(get_db),
):
    """Update variables for a project module"""
    from services.secret_containment import collect_module_effective_sensitivity

    svc = ProjectModuleService(db)
    payload = request.variables if request.variables is not None else (request.variable_overrides or {})
    mod_obj = svc.get_module(module_id)
    eff_top, eff_nested = collect_module_effective_sensitivity(db, mod_obj)
    validate_module_override_shell_safety(
        payload,
        sensitive_top_names=eff_top,
        sensitive_nested_paths=eff_nested,
    )
    result = svc.update_module_variables(module_id, payload)
    db.commit()
    return result


# ============================================================================
# Dependency Management
# ============================================================================


@router.put("/{module_id}/dependencies")
@handle_route_errors("set module dependencies")
def set_module_dependencies(
    module_id: int,
    request: SetDependenciesRequest,
    user: User = Depends(require_module_owner),
    db: Session = Depends(get_db),
):
    """Set dependencies for a module"""
    svc = ProjectModuleService(db)
    result = svc.set_dependencies(module_id, request.dependencies)
    db.commit()
    return result


@router.get("/{module_id}/dependencies", dependencies=[Depends(require_module_read_access)])
def get_module_dependencies(module_id: int, db: Session = Depends(get_db)):
    """Get dependencies for a module and their current status"""
    svc = ProjectModuleService(db)
    return svc.get_dependencies(module_id)


@router.get("/{module_id}/dependents", dependencies=[Depends(require_module_read_access)])
def get_module_dependents(module_id: int, db: Session = Depends(get_db)):
    """Get all modules that depend on this module"""
    svc = ProjectModuleService(db)
    return svc.get_dependents(module_id)


@router.post("/project/{project_id}/calculate-order")
@handle_route_errors("calculate deployment order")
def calculate_module_deployment_order(
    project_id: int, user: User = Depends(require_project_owner), db: Session = Depends(get_db)
):
    """Auto-calculate deployment order for all modules based on dependencies"""
    svc = ProjectModuleService(db)
    result = svc.calculate_deployment_order(project_id)
    db.commit()
    return result


@router.get("/project/{project_id}/dependency-graph", dependencies=[Depends(require_project_read_access)])
def get_project_dependency_graph(project_id: int, db: Session = Depends(get_db)):
    """Get dependency graph structure for visualization"""
    svc = ProjectModuleService(db)
    return svc.get_dependency_graph(project_id)


# ============================================================================
# Re-run (SSH modules only)
# ============================================================================


@router.post("/{module_id}/rerun")
@handle_route_errors("rerun module")
def rerun_module(module_id: int, user: User = Depends(require_module_owner), db: Session = Depends(get_db)):
    """Reset an SSH module and re-run it (init + apply).

    Only available for SSH engine modules that have already been applied/deployed.
    Resets the module to not_initialized, clears outputs, and dispatches
    init with auto_apply=True.
    """
    svc = ProjectModuleService(db)
    module = svc.get_module(module_id)
    if not module:
        raise NotFoundError("module", module_id)

    # Only allow rerun for SSH modules
    engine_type = module.library_module.engine_type if module.library_module else None
    if engine_type != "ssh":
        raise BadRequestError("Rerun is only available for SSH modules", code="RERUN_NOT_SUPPORTED")

    # Only allow rerun for completed modules
    if module.status in ("initializing", "planning", "applying", "destroying"):
        raise BadRequestError(f"Cannot rerun: module is currently {module.status}", code="OPERATION_IN_PROGRESS")

    # Validate BEFORE any mutation. Everything below nulls outputs/plan_output
    # and commits, so a rejection at dispatch time would already have destroyed
    # an applied module's outputs on a request that never ran.
    if not module.enabled:
        raise BadRequestError("Module is disabled — enable it before rerunning", code="MODULE_DISABLED")

    from utils.catalog_lifecycle import assert_module_catalog_active

    assert_module_catalog_active(module)
    from services.credential_preflight import assert_module_credentials

    assert_module_credentials(module)  # PKG-E-R2-04: before outputs are cleared or tasks dispatched
    if module.stack_instance is not None:
        from services.release_lock_service import (
            assert_stack_cluster_release_aligned,
            ensure_stack_release_lock,
        )

        ensure_stack_release_lock(db, module.stack_instance)
        assert_stack_cluster_release_aligned(db, module.stack_instance)
    # Reset module state
    module.status = "not_initialized"
    module.deployment_error = None
    module.stage_detail = None
    module.outputs = None
    module.plan_output = None

    # If this module belongs to a stack that failed, resume the deploy chain.
    # Without this, should_chain in _update_stack_status_if_needed would see
    # stack.status == FAILED and skip triggering the next module.
    if module.stack_instance_id:
        from models import StackInstance, StackInstanceStatus

        stack = db.query(StackInstance).filter(StackInstance.id == module.stack_instance_id).first()
        if stack:
            if stack.status == StackInstanceStatus.FAILED:
                stack.status = StackInstanceStatus.DEPLOYING
                stack.error_message = None
                stack.completed_at = None
            from services.stack_verification_service import reconcile_stack_verification

            reconcile_stack_verification(db, stack)

    db.commit()

    # Dispatch init with auto_apply=True
    from datetime import UTC, datetime

    from models import Task as TaskModel
    from services.execution.task_dispatch import dispatch_init

    task = TaskModel(
        task_type="init",
        status="queued",
        command="ssh-engine: init",
        project_id=module.project_id,
        module_id=module.id,
        created_at=datetime.now(UTC),
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    celery_result = dispatch_init(task.id, module, auto_apply=True)
    task.celery_task_id = celery_result.id
    module.status = "initializing"
    db.commit()

    return {"status": "rerunning", "task_id": task.id, "module_id": module_id}
