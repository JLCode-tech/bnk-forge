import logging
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.orm.attributes import flag_modified

from core.cache import cache, invalidate_cache
from core.errors import get_or_404, handle_route_errors
from database import get_db
from models import ModuleLibrary, Project, ProjectModule, User
from models.enums import ModuleStatus
from routes.auth import (
    check_project_read_access,
    require_project_owner,
    require_project_read_access,
)
from schemas.projects import (
    ProjectVariablesMutationResponse,
    ProjectVariablesResponse,
    ProjectVariablesUpdate,
    SuccessResponse,
    VariableDefaultsResponse,
    VariableDefaultsUpdate,
)
from services.project_module_service import _module_variables_from_library
from services.secret_containment import (
    MANAGED_SECRET_DESCRIPTION,
    REDACTED_VALUE,
    active_secret_presence_for_project,
    collect_project_module_schemas,
    extract_and_persist_secrets,
    redact_variables_dict,
)
from utils.security import is_sensitive_input, is_sensitive_key

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/projects", tags=["project-variables"])


def _sensitive_output_names(lib: ModuleLibrary | None) -> set[str]:
    names: set[str] = set()
    if not lib or not lib.outputs_metadata:
        return names
    if isinstance(lib.outputs_metadata, list):
        for item in lib.outputs_metadata:
            if isinstance(item, dict) and isinstance(item.get("name"), str) and is_sensitive_input(item):
                names.add(item["name"])
    elif isinstance(lib.outputs_metadata, dict):
        for key, item in lib.outputs_metadata.items():
            if isinstance(key, str) and isinstance(item, dict) and is_sensitive_input({"name": key, **item}):
                names.add(key)
    return names


# ============================================================
# Variable Defaults Endpoints
# ============================================================


@router.get(
    "/{project_id}/variable-defaults",
    dependencies=[Depends(require_project_read_access)],
    response_model=VariableDefaultsResponse,
)
@handle_route_errors("get variable defaults")
def get_variable_defaults(project_id: int, db: Session = Depends(get_db)):
    """
    Get variable defaults for a project.
    Returns both the common defaults and any project-specific overrides.
    """
    project = get_or_404(db, Project, id=project_id)

    common_defaults = {
        "vpc_cidr": "10.0.0.0/16",
        "cidr": "10.0.0.0/16",
        "cidr_block": "10.0.0.0/16",
        "public_subnet_cidr": "10.0.1.0/24",
        "private_subnet_cidr": "10.0.2.0/24",
        "private_external_subnet_a_cidr": "10.0.10.0/24",
        "private_external_subnet_b_cidr": "10.0.11.0/24",
        "private_internal_subnet_a_cidr": "10.0.20.0/24",
        "private_internal_subnet_b_cidr": "10.0.21.0/24",
        "name": project.name.lower().replace(" ", "-"),
        "cluster_name": f"{project.name.lower().replace(' ', '-')}-cluster",
        "instance_name": f"{project.name.lower().replace(' ', '-')}-instance",
        "instance_type": "t3.medium",
        "instance_count": 1,
        "min_size": 1,
        "max_size": 3,
        "desired_capacity": 2,
        "enabled": True,
        "enable_dns_hostnames": True,
        "enable_dns_support": True,
        "enable_nat_gateway": True,
        "single_nat_gateway": True,
        "availability_zones": ["a", "b"],
        "azs": ["a", "b"],
    }

    raw_custom = {}
    if isinstance(project.project_variables, dict):
        raw_custom = project.project_variables.get("variable_defaults", {}) or {}

    proj_top, proj_nested, mod_schemas = collect_project_module_schemas(db, project_id)
    present_top, present_nested = active_secret_presence_for_project(
        db, project_id, project_global_only=True
    )
    redacted_custom = redact_variables_dict(
        raw_custom,
        sensitive_top_names=proj_top,
        sensitive_nested_paths=proj_nested,
        module_schemas_by_path=mod_schemas,
        present_secret_top_names=present_top,
        present_secret_nested_paths=present_nested,
        inject_present_secrets=bool(raw_custom or present_top or present_nested),
    )

    return {
        "project_id": project_id,
        "project_name": project.name,
        "common_defaults": common_defaults,
        "custom_defaults": redacted_custom,
        "effective_defaults": {**common_defaults, **redacted_custom},
    }


@router.put("/{project_id}/variable-defaults")
@handle_route_errors("update variable defaults")
def update_variable_defaults(
    project_id: int,
    body: VariableDefaultsUpdate,
    user: User = Depends(require_project_owner),
    db: Session = Depends(get_db),
):
    """
    Update variable defaults for a project.
    This allows users to customize default values for infrastructure variables.
    """
    defaults = body.defaults
    project = get_or_404(db, Project, id=project_id)

    proj_top, proj_nested, mod_schemas = collect_project_module_schemas(db, project_id)
    current_pv = dict(project.project_variables) if isinstance(project.project_variables, dict) else {}

    # Migrate any legacy plaintext defaults FIRST before processing '[REDACTED]' round-trips
    existing_defs = current_pv.get("variable_defaults")
    if isinstance(existing_defs, dict) and existing_defs:
        extract_and_persist_secrets(
            db,
            validate_special_credentials=False,
            project_id=project_id,
            variables=existing_defs,
            sensitive_top_names=proj_top,
            sensitive_nested_paths=proj_nested,
            module_schemas_by_path=mod_schemas,
        )

    sanitized_defaults, persisted_refs = extract_and_persist_secrets(
        db,
        project_id=project_id,
        variables=defaults,
        sensitive_top_names=proj_top,
        sensitive_nested_paths=proj_nested,
        module_schemas_by_path=mod_schemas,
        clear_empty_secrets=True,
        validate_redacted_placeholders=True,
        sync_omitted_managed_secrets=True,
    )

    current_pv["variable_defaults"] = sanitized_defaults
    project.project_variables = current_pv
    flag_modified(project, "project_variables")

    db.commit()
    db.refresh(project)

    cache.delete(f"project:variables:{project_id}")
    invalidate_cache("projects:*")

    logger.info(
        "Updated variable defaults for project %s: %d total (%d routed to encrypted storage)",
        project.name,
        len(defaults),
        len(persisted_refs),
    )

    return {
        "success": True,
        "message": f"Variable defaults updated for project '{project.name}'",
        "defaults_count": len(defaults),
        "has_sensitive": bool(persisted_refs),
    }


@router.delete("/{project_id}/variable-defaults", response_model=SuccessResponse)
@handle_route_errors("reset variable defaults")
def reset_variable_defaults(
    project_id: int,
    user: User = Depends(require_project_owner),
    db: Session = Depends(get_db),
):
    """
    Reset variable defaults to common defaults (remove all project-specific overrides).
    """
    project = get_or_404(db, Project, id=project_id)
    from models import ProjectSecret

    deactivated_any = False
    managed_globals = (
        db.query(ProjectSecret)
        .filter(
            ProjectSecret.project_id == project_id,
            ProjectSecret.target_module_path.is_(None),
            ProjectSecret.is_active.is_(True),
            ProjectSecret.description == MANAGED_SECRET_DESCRIPTION,
        )
        .all()
    )
    for sec in managed_globals:
        sec.is_active = False
        deactivated_any = True

    pv_changed = False
    if isinstance(project.project_variables, dict) and "variable_defaults" in project.project_variables:
        updated_pv = dict(project.project_variables)
        del updated_pv["variable_defaults"]
        project.project_variables = updated_pv
        flag_modified(project, "project_variables")
        pv_changed = True

    if pv_changed or deactivated_any:
        db.commit()
        db.refresh(project)

        cache.delete(f"project:variables:{project_id}")
        invalidate_cache("projects:*")

        logger.info("Reset variable defaults for project %s", project.name)

    return {
        "success": True,
        "message": f"Variable defaults reset to common defaults for project '{project.name}'",
    }


# ============================================================
# Project Variables
# ============================================================


@router.get(
    "/{project_id}/variables",
    dependencies=[Depends(require_project_read_access)],
    response_model=ProjectVariablesResponse,
)
@handle_route_errors("get project variables")
def get_project_variables(project_id: int, db: Session = Depends(get_db)):
    """
    Get project variables - key-value pairs that are injected into all module deployments.

    These are project-wide variables like cluster_name, vpc_id, etc. that modules need.
    The platform will auto-wire some of these from deployed module outputs.

    PERF-013: Results cached for 60s to reduce database queries.
    """
    cache_key = f"project:variables:{project_id}"
    cached = cache.get(cache_key)
    if cached:
        return cached

    project = get_or_404(db, Project, id=project_id)

    raw_stored_vars: dict[str, Any] = {}
    if isinstance(project.project_variables, dict):
        if "variable_defaults" in project.project_variables and isinstance(
            project.project_variables.get("variable_defaults"), dict
        ):
            raw_stored_vars = project.project_variables.get("variable_defaults", {})
        else:
            raw_stored_vars = project.project_variables

    proj_top, proj_nested, mod_schemas = collect_project_module_schemas(db, project_id)
    global_present_top, global_present_nested = active_secret_presence_for_project(
        db, project_id, project_global_only=True
    )
    present_top, present_nested = active_secret_presence_for_project(db, project_id)
    stored_vars = redact_variables_dict(
        raw_stored_vars,
        sensitive_top_names=proj_top,
        sensitive_nested_paths=proj_nested,
        module_schemas_by_path=mod_schemas,
        present_secret_top_names=global_present_top,
        present_secret_nested_paths=global_present_nested,
        inject_present_secrets=True,
    )

    discovered_vars: dict[str, Any] = {}
    all_modules = (
        db.query(ProjectModule)
        .options(
            joinedload(ProjectModule.library_module).load_only(
                ModuleLibrary.id,
                ModuleLibrary.name,
                ModuleLibrary.path,
                ModuleLibrary.variables_schema,
                ModuleLibrary.inputs_metadata,
                ModuleLibrary.outputs_metadata,
            )
        )
        .filter(ProjectModule.project_id == project_id)
        .order_by(ProjectModule.deployment_order)
        .all()
    )

    deployed_modules = [pm for pm in all_modules if pm.status == ModuleStatus.APPLIED]
    for pm in deployed_modules:
        if not pm.outputs or not pm.library_module:
            continue

        module_name = pm.library_module.name
        module_path = pm.library_module.path
        sens_outputs = _sensitive_output_names(pm.library_module)

        for output_name, output_value in pm.outputs.items():
            if output_name in discovered_vars:
                continue

            out_is_sensitive = output_name in sens_outputs or is_sensitive_key(output_name)
            if out_is_sensitive:
                safe_val = REDACTED_VALUE if output_value not in (None, "") else output_value
                discovered_vars[output_name] = {
                    "value": safe_val,
                    "display_value": safe_val,
                    "type": "string",
                    "source": module_path,
                    "source_module": module_name,
                    "auto_discovered": True,
                    "is_truncated": False,
                    "sensitive": True,
                    "is_set": output_value not in (None, ""),
                }
                continue

            if isinstance(output_value, dict):
                safe_val = redact_variables_dict(output_value)
            else:
                safe_val = output_value

            value_type = "string"
            if isinstance(safe_val, bool):
                value_type = "bool"
            elif isinstance(safe_val, (int, float)):
                value_type = "number"
            elif isinstance(safe_val, list):
                value_type = "list"
            elif isinstance(safe_val, dict):
                value_type = "object"

            is_truncated = isinstance(safe_val, (dict, list)) and len(str(safe_val)) > 500
            discovered_vars[output_name] = {
                "value": safe_val,
                "display_value": str(safe_val)[:100] + "..." if is_truncated else safe_val,
                "type": value_type,
                "source": module_path,
                "source_module": module_name,
                "auto_discovered": True,
                "is_truncated": is_truncated,
                "sensitive": False,
                "is_set": safe_val not in (None, ""),
            }

    configurable_vars: dict[str, Any] = {}
    var_usage: dict[str, list[str]] = {}
    modules_config: dict[str, Any] = {}
    discovered_var_names = set(discovered_vars.keys())

    for pm in all_modules:
        if not pm.library_module:
            continue
        schema_defs = _module_variables_from_library(pm.library_module)
        if not schema_defs:
            continue

        module_name = pm.library_module.name
        module_path = pm.library_module.path
        mod_present_top, _ = active_secret_presence_for_project(
            db,
            project_id,
            module_path=module_path,
            path_in_project=pm.path_in_project,
        )
        module_vars = []

        for var_def in schema_defs:
            var_name = var_def.get("name")
            if not var_name:
                continue

            is_auto_wired = var_name in discovered_var_names
            var_sensitive = bool(is_sensitive_input(var_def))
            raw_default = var_def.get("default")
            safe_default = (
                REDACTED_VALUE
                if var_sensitive and raw_default not in (None, "")
                else raw_default
            )
            is_set = bool(
                var_name in mod_present_top
                or (var_name in stored_vars and stored_vars[var_name] not in (None, ""))
            )

            var_usage.setdefault(var_name, []).append(module_name)

            var_info = {
                "type": var_def.get("type", "string"),
                "description": var_def.get("description", ""),
                "default": safe_default,
                "required": var_def.get("required", False),
                "sensitive": var_sensitive,
                "has_sensitive": var_sensitive,
                "is_set": is_set,
                "is_auto_wired": is_auto_wired,
            }

            module_vars.append({"name": var_name, **var_info})

            if var_name not in configurable_vars:
                configurable_vars[var_name] = {
                    **var_info,
                    "used_by": [],
                    "defined_in": module_name,
                }
            elif is_set:
                configurable_vars[var_name]["is_set"] = True

        if module_vars:
            modules_config[module_name] = {
                "path": module_path,
                "status": pm.status,
                "deployment_order": pm.deployment_order,
                "has_sensitive": any(v["sensitive"] for v in module_vars),
                "variables": module_vars,
            }

    for var_name, var_info in configurable_vars.items():
        var_info["used_by"] = var_usage.get(var_name, [])
        var_info["modules_count"] = len(var_info["used_by"])

        if var_name in stored_vars:
            cur_val = stored_vars[var_name]
            var_info["current_value"] = (
                REDACTED_VALUE if var_info["sensitive"] and cur_val not in (None, "") else cur_val
            )
            var_info["value_source"] = "user"
            var_info["is_set"] = cur_val not in (None, "")
        elif var_info["sensitive"] and var_info.get("is_set"):
            var_info["current_value"] = REDACTED_VALUE
            var_info["value_source"] = "secret"
        elif var_name in discovered_vars:
            disc_val = discovered_vars[var_name]["value"]
            var_info["current_value"] = (
                REDACTED_VALUE if var_info["sensitive"] and disc_val not in (None, "") else disc_val
            )
            var_info["value_source"] = "discovered"
        elif var_info["default"] is not None:
            var_info["current_value"] = var_info["default"]
            var_info["value_source"] = "default"
        else:
            var_info["current_value"] = None
            var_info["value_source"] = "unset"

    effective_vars = redact_variables_dict(
        {
            **{k: v["value"] for k, v in discovered_vars.items()},
            **stored_vars,
        },
        sensitive_top_names=proj_top,
        sensitive_nested_paths=proj_nested,
        module_schemas_by_path=mod_schemas,
        present_secret_top_names=present_top,
        present_secret_nested_paths=present_nested,
        inject_present_secrets=True,
    )

    result = {
        "project_id": project_id,
        "project_name": project.name,
        "variables": stored_vars,
        "discovered": discovered_vars,
        "configurable": configurable_vars,
        "modules": modules_config,
        "effective": effective_vars,
    }

    cache.set(cache_key, result, ttl_seconds=60)
    return result


@router.put("/{project_id}/variables", response_model=ProjectVariablesMutationResponse)
@handle_route_errors("update project variables")
def update_project_variables(
    project_id: int,
    body: ProjectVariablesUpdate,
    user: User = Depends(require_project_owner),
    db: Session = Depends(get_db),
):
    """
    Update project variables.

    These variables are injected into all module deployments.
    """
    variables = body.variables
    project = get_or_404(db, Project, id=project_id)

    proj_top, proj_nested, mod_schemas = collect_project_module_schemas(db, project_id)

    # Migrate any legacy plaintext variables FIRST before processing '[REDACTED]' round-trips
    if isinstance(project.project_variables, dict) and project.project_variables:
        legacy_source = (
            project.project_variables.get("variable_defaults")
            if isinstance(project.project_variables.get("variable_defaults"), dict)
            else project.project_variables
        )
        extract_and_persist_secrets(
            db,
            validate_special_credentials=False,
            project_id=project_id,
            variables=legacy_source,
            sensitive_top_names=proj_top,
            sensitive_nested_paths=proj_nested,
            module_schemas_by_path=mod_schemas,
        )

    sanitized_vars, _ = extract_and_persist_secrets(
        db,
        project_id=project_id,
        variables=variables,
        sensitive_top_names=proj_top,
        sensitive_nested_paths=proj_nested,
        module_schemas_by_path=mod_schemas,
        clear_empty_secrets=True,
        validate_redacted_placeholders=True,
        sync_omitted_managed_secrets=True,
    )

    project.project_variables = sanitized_vars
    flag_modified(project, "project_variables")

    from services.stack_verification_service import invalidate_project_stacks_for_config_change

    invalidate_project_stacks_for_config_change(db, project_id)

    db.commit()
    db.refresh(project)

    cache.delete(f"project:variables:{project_id}")
    invalidate_cache("projects:*")

    present_top, present_nested = active_secret_presence_for_project(
        db, project_id, project_global_only=True
    )
    redacted_response_vars = redact_variables_dict(
        sanitized_vars,
        sensitive_top_names=proj_top,
        sensitive_nested_paths=proj_nested,
        module_schemas_by_path=mod_schemas,
        present_secret_top_names=present_top,
        present_secret_nested_paths=present_nested,
        inject_present_secrets=True,
    )

    logger.info("Updated project variables for project %s: %s", project.name, sorted(variables.keys()))

    return {
        "success": True,
        "message": "Project variables updated",
        "variables_count": len(variables),
        "variables": redacted_response_vars,
    }


def export_tfvars(
    project_id: int,
    db: Session,
    *,
    user: User | None = None,
) -> dict[str, Any]:
    """Export redacted tfvars representation for a project.

    Never emits raw secrets even if legacy DB rows still contain plaintext values.
    """
    project = get_or_404(db, Project, id=project_id)
    if user is not None:
        check_project_read_access(user, project)

    proj_top, proj_nested, mod_schemas = collect_project_module_schemas(db, project_id)
    present_top, present_nested = active_secret_presence_for_project(db, project_id)

    raw_vars: dict[str, Any] = {}
    if isinstance(project.project_variables, dict):
        if "variable_defaults" in project.project_variables and isinstance(
            project.project_variables.get("variable_defaults"), dict
        ):
            raw_vars.update(project.project_variables["variable_defaults"])
        else:
            raw_vars.update(project.project_variables)

    for pm in (
        db.query(ProjectModule)
        .filter(ProjectModule.project_id == project_id)
        .order_by(ProjectModule.deployment_order)
        .all()
    ):
        for mapping in (pm.variables, pm.variable_overrides):
            if isinstance(mapping, dict):
                raw_vars.update(mapping)

    return redact_variables_dict(
        raw_vars,
        sensitive_top_names=proj_top,
        sensitive_nested_paths=proj_nested,
        module_schemas_by_path=mod_schemas,
        present_secret_top_names=present_top,
        present_secret_nested_paths=present_nested,
        inject_present_secrets=True,
    )
