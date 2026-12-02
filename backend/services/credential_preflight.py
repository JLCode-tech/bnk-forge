"""DB-aware structural preflight for the special BNK credentials (GAP E1 / PKG-E-05).

Resolves ``jwt_token`` / ``cne_pull_secret`` the way execution does (active value
AND file ProjectSecrets, ``target_variable_name`` bindings and module-scoped
overrides, most specific wins; then stack variables; then the FAR system default)
and validates them with :mod:`services.credential_normalization` before any Task
row is created. Shared by stack deploy, ``apply-all`` and single-module
init/plan/apply/deploy/retry. Structural only: never contacts CWC/FAR and never
records a licensed state. Destroy is intentionally not gated.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from core.errors import BadRequestError
from services.credential_normalization import (
    SPECIAL_CREDENTIAL_NAMES,
    CredentialFormatError,
    normalize_special_credential_upload,
    validate_credential,
)

UNRESOLVABLE = "unresolvable"


def resolve_special_secret(
    db: Session, project_id: int, name: str, *, module=None, stack_variables: dict | None = None
) -> tuple[str | None, str | None]:
    """Return ``(value, source)`` for ``name``; ``(None, None)`` when nothing resolves."""
    from services.defaults_service import get_default
    from services.secret_containment import TEMPLATE_REF_SECRET_TYPE
    from services.secrets_service import SecretsService

    svc = SecretsService(db)
    lib = getattr(module, "library_module", None)
    module_path = getattr(lib, "path", None) if module is not None else None
    path_in_project = getattr(module, "path_in_project", None)
    matched = svc._select_secrets_for_module(project_id, module_path=module_path, path_in_project=path_in_project)
    # PKG-E-R2-04: mirror SecretsService.get_secrets_for_execution exactly — forward pass, value
    # secrets keyed by var_key override file secrets, unresolvable rows fail closed.
    resolved: tuple[Any, str] | None = None
    explicit_value = False
    for _spec, secret in matched:
        var_key = (secret.target_variable_name or secret.name or "").strip()
        try:
            if secret.secret_type == "file":
                file_key = var_key if var_key in SPECIAL_CREDENTIAL_NAMES else (secret.name or "").strip()
                if file_key != name or explicit_value:
                    continue
                content = svc._resolve_file_secret_for_execution(project_id, secret)
                try:
                    value: Any = normalize_special_credential_upload(name, secret.filename, content)
                except CredentialFormatError:
                    value = content.decode("utf-8", errors="replace")
            elif secret.secret_type in ("value", TEMPLATE_REF_SECRET_TYPE) and var_key == name:
                explicit_value = True
                value = svc._resolve_value_secret_for_execution(
                    project_id, secret, module_path=module_path, path_in_project=path_in_project
                )
            else:
                continue
        except Exception:
            resolved = (None, UNRESOLVABLE)
            continue
        resolved = (value, "project")
    if resolved is not None and (resolved[1] == UNRESOLVABLE or (isinstance(resolved[0], str) and resolved[0].strip())):
        return resolved

    for scope in (stack_variables or {}, *[v for v in (stack_variables or {}).values() if isinstance(v, dict)]):
        candidate = scope.get(name)
        if isinstance(candidate, str) and candidate.strip():
            return candidate, "stack_variable"
    if name == "cne_pull_secret":
        fallback = get_default(db, "bnk.far_pull_secret_default")
        if isinstance(fallback, str) and fallback.strip():
            return fallback, "system_default"
    return None, None


def module_special_names(lib) -> tuple[set[str], set[str]]:
    """``(required, declared)`` special credential names for a library module."""
    if lib is None:
        return set(), set()
    required: set[str] = set()
    declared: set[str] = set()
    for var in getattr(lib, "variables_schema", None) or []:
        if isinstance(var, dict) and var.get("name") in SPECIAL_CREDENTIAL_NAMES:
            declared.add(var["name"])
            if var.get("required") and var.get("default") in (None, ""):
                required.add(var["name"])
    inputs = getattr(lib, "inputs_metadata", None) or {}
    for item in (inputs.get("required") or []) if isinstance(inputs, dict) else []:
        if isinstance(item, dict) and item.get("name") in SPECIAL_CREDENTIAL_NAMES:
            required.add(item["name"])
    manifest = getattr(lib, "pack_manifest", None) or {}
    for entry in (manifest.get("secret_files") or []) if isinstance(manifest, dict) else []:
        if isinstance(entry, dict) and entry.get("secret_name") in SPECIAL_CREDENTIAL_NAMES and entry.get("required", True):
            required.add(entry["secret_name"])
    return required, declared | required


def special_credential_problems(
    db: Session, project_id: int, modules, *, required=(), stack_variables: dict | None = None
) -> list[dict]:
    """Missing-required or structurally invalid special credentials across ``modules``."""
    problems: dict[str, dict] = {}
    enabled = [m for m in modules or [] if getattr(m, "enabled", True)]
    checks: list[tuple[Any, str, bool]] = []
    declared_anywhere: set[str] = set()
    for module in enabled:
        mod_required, declared = module_special_names(getattr(module, "library_module", None))
        declared_anywhere |= declared
        checks += [(module, name, name in mod_required or name in required) for name in sorted(declared)]
    # PKG-E-R2-04: stack-level requirements apply to the modules declaring them; unscoped only if none do.
    checks += [(None, name, True) for name in sorted(set(required) - declared_anywhere)]
    for module, name, must in checks:
        if name in problems:
            continue
        value, source = resolve_special_secret(db, project_id, name, module=module, stack_variables=stack_variables)
        if source is None:
            if must:
                problems[name] = {"name": name, "source": None, "validation_error": "Secret value is missing"}
            continue
        if source == UNRESOLVABLE:
            problems[name] = {"name": name, "source": source, "validation_error": "Secret could not be resolved"}
            continue
        ok, error = validate_credential(name, value)
        if not ok:
            problems[name] = {"name": name, "source": source, "validation_error": error}
    return list(problems.values())


def raise_for_problems(problems: list[dict]) -> None:
    if problems:
        raise BadRequestError(
            "Required credential preflight failed: "
            + "; ".join(f"{p['name']}: {p['validation_error']}" for p in problems),
            code="INVALID_SECRETS",
            details={"invalid_secrets": problems},
        )


def assert_module_credentials(module) -> None:
    """Fail closed before any Task row is created for ``module`` (init/plan/apply/deploy/retry)."""
    from sqlalchemy.orm import object_session

    db = object_session(module)
    if db is None:
        return
    stack = getattr(module, "stack_instance", None)
    raise_for_problems(
        special_credential_problems(
            db, module.project_id, [module], stack_variables=getattr(stack, "variables", None)
        )
    )
