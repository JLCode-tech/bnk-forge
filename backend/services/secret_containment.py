"""Secret containment, encrypted routing, runtime hydration, and read redaction.

Centralizes sensitive-field classification across:
  - Known secret variable names (jwt_token, cne_pull_secret, cloud secret keys, etc.)
  - Blueprint input schemas (sensitive: true, secret, source: project_secret / credential_template)
  - Module variables_schema and inputs_metadata (sensitive: true, format: "password",
    writeOnly: true, type: "secret"), including nested object properties and
    module-scoped variable dicts.

Ensures plaintext secret values are:
  1. Routed into Fernet-encrypted ``ProjectSecret`` rows with deterministic scoping
     (project-level vs module-scoped vs nested JSON paths) so distinct modules or
     nested structures never silently clobber or leak across scopes.
  2. Stripped from ordinary JSON columns (``Project.project_variables``,
     ``ProjectModule.variables``, ``ProjectModule.variable_overrides``,
     ``StackInstance.variables``).
  3. Re-hydrated into execution memory at plan/apply/retry time via ``SecretsService``
     and ``variable_assembler.py``.
  4. Redacted defense-in-depth on every read/export surface even when legacy DB rows
     still contain unmigrated plaintext values.
"""

from __future__ import annotations

import hashlib
import json
import logging
from copy import deepcopy
from typing import Any

from sqlalchemy.orm import Session

from core.encryption import decrypt_value, encrypt_value
from models import ModuleLibrary, ProjectModule, ProjectSecret
from utils.security import is_sensitive_input, is_sensitive_key

logger = logging.getLogger(__name__)

REDACTED_VALUE = "[REDACTED]"
INHERIT_FROM_TEMPLATE_SENTINEL = "__inherited_from_template__"

# Prefix conventions for scoped ProjectSecret.name (max 255 chars on column)
_NESTED_PREFIX = "__nested__:"
_MODULE_PREFIX = "module:"
_JSON_ENVELOPE_KEY = "__forge_secret_json_v1__"


def _is_ignorable_secret_placeholder(value: Any) -> bool:
    """Return True if *value* is empty, a template sentinel, or already redacted."""
    if value is None:
        return True
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped == INHERIT_FROM_TEMPLATE_SENTINEL or stripped == REDACTED_VALUE:
            return True
        # Unresolved ${...} template placeholder is not a concrete secret value.
        if stripped.startswith("${") and stripped.endswith("}"):
            return True
    return False


def encode_secret_value(value: Any) -> str:
    """Encode an arbitrary scalar/JSON secret value for ProjectSecret storage."""
    if isinstance(value, str):
        return value
    return json.dumps({_JSON_ENVELOPE_KEY: True, "value": value}, sort_keys=True)


def decode_secret_value(raw: str) -> Any:
    """Decode a stored ProjectSecret string, restoring non-string JSON values if wrapped."""
    if not isinstance(raw, str):
        return raw
    if raw.startswith("{") and _JSON_ENVELOPE_KEY in raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get(_JSON_ENVELOPE_KEY) is True and "value" in parsed:
                return parsed["value"]
        except Exception:
            return raw
    return raw


def build_scoped_secret_identity(
    var_path: tuple[str, ...],
    *,
    module_scope: str | None = None,
) -> tuple[str, str | None, str]:
    """Return ``(secret_name, target_module_path, target_variable_name)`` for a secret path.

    - Project-level flat var ``("jwt_token",)`` -> ``("jwt_token", None, "jwt_token")``
    - Project-level nested var ``("auth", "password")`` ->
      ``("__nested__:auth.password", None, "auth.password")``
    - Module-scoped flat var ``("db_password",)`` on ``"infra/db"`` ->
      ``("module:infra/db:db_password", "infra/db", "db_password")``
    - Module-scoped nested var ``("auth", "password")`` on ``"infra/db"`` ->
      ``("module:infra/db:__nested__:auth.password", "infra/db", "auth.password")``
    """
    dotted_var = ".".join(var_path)
    is_nested = len(var_path) > 1

    if not module_scope:
        name = f"{_NESTED_PREFIX}{dotted_var}" if is_nested else dotted_var
        return _bound_secret_name(name), None, dotted_var

    clean_scope = module_scope.strip().strip("/")
    suffix = f"{_NESTED_PREFIX}{dotted_var}" if is_nested else dotted_var
    name = f"{_MODULE_PREFIX}{clean_scope}:{suffix}"
    return _bound_secret_name(name), clean_scope, dotted_var


def _bound_secret_name(name: str) -> str:
    """Keep ProjectSecret.name within String(255) deterministically."""
    if len(name) <= 245:
        return name
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
    return f"{name[:220]}#{digest}"


def is_nested_secret_record(secret: ProjectSecret) -> bool:
    """Return True when *secret* represents a nested dotted variable path."""
    name = secret.name or ""
    return name.startswith(_NESTED_PREFIX) or f":{_NESTED_PREFIX}" in name


def _collect_json_schema_nested_paths(
    prop_schema: dict[str, Any],
    prefix: tuple[str, ...],
    nested_paths: set[tuple[str, ...]],
) -> None:
    """Recursively inspect JSON-Schema object properties for nested sensitive fields."""
    if not isinstance(prop_schema, dict):
        return

    properties = prop_schema.get("properties")
    if isinstance(properties, dict):
        for child_name, child_schema in properties.items():
            if not isinstance(child_name, str) or not isinstance(child_schema, dict):
                continue
            child_path = (*prefix, child_name)
            child_with_name = {"name": child_name, **child_schema}
            if is_sensitive_input(child_with_name):
                nested_paths.add(child_path)
            _collect_json_schema_nested_paths(child_schema, child_path, nested_paths)

    items = prop_schema.get("items")
    if isinstance(items, dict):
        _collect_json_schema_nested_paths(items, prefix, nested_paths)


def collect_sensitive_schema_info(
    *,
    variables_schema: list[dict[str, Any]] | None = None,
    inputs_metadata: dict[str, Any] | None = None,
    blueprint_manifest: dict[str, Any] | None = None,
    template_prerequisites: list[dict[str, Any]] | None = None,
) -> tuple[set[str], set[tuple[str, ...]]]:
    """Collect ``(sensitive_top_names, sensitive_nested_paths)`` from available schemas."""
    top_names: set[str] = set()
    nested_paths: set[tuple[str, ...]] = set()

    for item in variables_schema or []:
        if not isinstance(item, dict):
            continue
        vname = item.get("name")
        if not isinstance(vname, str) or not vname:
            continue
        if is_sensitive_input(item):
            top_names.add(vname)
        _collect_json_schema_nested_paths(item, (vname,), nested_paths)
        schema_block = item.get("schema")
        if isinstance(schema_block, dict):
            if is_sensitive_input({"name": vname, **schema_block}):
                top_names.add(vname)
            _collect_json_schema_nested_paths(schema_block, (vname,), nested_paths)

    if isinstance(inputs_metadata, dict):
        for group in ("required", "optional"):
            for item in inputs_metadata.get(group) or []:
                if not isinstance(item, dict):
                    continue
                vname = item.get("name")
                if not isinstance(vname, str) or not vname:
                    continue
                if is_sensitive_input(item):
                    top_names.add(vname)
                _collect_json_schema_nested_paths(item, (vname,), nested_paths)

    if isinstance(blueprint_manifest, dict):
        bp_inputs = blueprint_manifest.get("inputs")
        if isinstance(bp_inputs, dict):
            for group in ("required", "optional"):
                for item in bp_inputs.get(group) or []:
                    if not isinstance(item, dict):
                        continue
                    vname = item.get("name")
                    if isinstance(vname, str) and vname and is_sensitive_input(item):
                        top_names.add(vname)
                    if isinstance(vname, str) and vname:
                        _collect_json_schema_nested_paths(item, (vname,), nested_paths)
        elif isinstance(bp_inputs, list):
            for item in bp_inputs:
                if isinstance(item, dict) and isinstance(item.get("name"), str) and is_sensitive_input(item):
                    top_names.add(item["name"])

        for prereq in blueprint_manifest.get("prerequisites") or []:
            if isinstance(prereq, dict) and prereq.get("type") == "project_secret":
                pname = prereq.get("name")
                if isinstance(pname, str) and pname:
                    top_names.add(pname)

    for prereq in template_prerequisites or []:
        if isinstance(prereq, dict) and prereq.get("type") == "project_secret":
            pname = prereq.get("name")
            if isinstance(pname, str) and pname:
                top_names.add(pname)

    return top_names, nested_paths


def upsert_encrypted_project_secret(
    db: Session,
    *,
    project_id: int,
    name: str,
    raw_value: Any,
    target_module_path: str | None = None,
    target_variable_name: str | None = None,
    description: str | None = None,
) -> ProjectSecret:
    """Idempotently create, reactivate, or update an encrypted value ProjectSecret."""
    encoded = encode_secret_value(raw_value)
    encrypted = encrypt_value(encoded)

    existing = (
        db.query(ProjectSecret)
        .filter(
            ProjectSecret.project_id == project_id,
            ProjectSecret.name == name,
        )
        .first()
    )

    if existing is not None:
        # Preserve file secrets when a file secret of the same global name already exists
        # unless an explicit string/value update is provided.
        existing.is_active = True
        existing.secret_type = "value"
        existing.value_encrypted = encrypted
        existing.file_content_encrypted = None
        existing.filename = None
        existing.file_size = None
        existing.mime_type = None
        existing.target_module_path = target_module_path
        existing.target_variable_name = target_variable_name
        if description is not None:
            existing.description = description
        db.flush()
        return existing

    secret = ProjectSecret(
        project_id=project_id,
        name=name,
        secret_type="value",
        value_encrypted=encrypted,
        target_module_path=target_module_path,
        target_variable_name=target_variable_name,
        description=description or "Managed encrypted variable secret",
        is_active=True,
    )
    db.add(secret)
    db.flush()
    return secret


def _project_global_secret_matches(db: Session, project_id: int, var_name: str, candidate_value: Any) -> bool:
    """Return True if an active global ProjectSecret for *var_name* already holds *candidate_value*."""
    existing = (
        db.query(ProjectSecret)
        .filter(
            ProjectSecret.project_id == project_id,
            ProjectSecret.name == var_name,
            ProjectSecret.target_module_path.is_(None),
            ProjectSecret.is_active.is_(True),
            ProjectSecret.secret_type == "value",
        )
        .first()
    )
    if existing is None or not existing.value_encrypted:
        return False
    try:
        current = decode_secret_value(decrypt_value(existing.value_encrypted))
        return current == candidate_value
    except Exception:
        return False


def _looks_like_module_scoped_map(
    key: str,
    value: Any,
    known_module_paths: set[str] | None = None,
) -> bool:
    """Return True if top-level entry ``key: value`` is a module-scoped variable dict (e.g. ``'bnk/flo': {...}``)."""
    if not isinstance(value, dict):
        return False
    if known_module_paths and key in known_module_paths:
        return True
    return "/" in key


def extract_and_persist_secrets(
    db: Session,
    *,
    project_id: int,
    variables: dict[str, Any] | None,
    module_scope: str | None = None,
    sensitive_top_names: set[str] | None = None,
    sensitive_nested_paths: set[tuple[str, ...]] | None = None,
    module_schemas_by_path: dict[str, tuple[set[str], set[tuple[str, ...]]]] | None = None,
    dedupe_against_project_global: bool = False,
    persist: bool = True,
) -> tuple[dict[str, Any], list[tuple[str, str | None, str]]]:
    """Route sensitive values in *variables* to ``ProjectSecret`` and return stripped dict.

    Returns ``(sanitized_variables, persisted_refs)`` where ``persisted_refs`` is a list
    of ``(secret_name, target_module_path, target_variable_name)`` tuples that were
    detected (and persisted when ``persist=True``).
    """
    if not variables or not isinstance(variables, dict):
        return ({} if isinstance(variables, dict) else {}), []

    top_sensitive = set(sensitive_top_names or set())
    nested_sensitive = set(sensitive_nested_paths or set())
    known_module_paths = set((module_schemas_by_path or {}).keys())
    persisted_refs: list[tuple[str, str | None, str]] = []

    def _process_dict(
        mapping: dict[str, Any],
        prefix: tuple[str, ...],
        active_scope: str | None,
        scope_top: set[str],
        scope_nested: set[tuple[str, ...]],
    ) -> dict[str, Any]:
        cleaned: dict[str, Any] = {}
        for k, v in mapping.items():
            if not isinstance(k, str):
                cleaned[k] = v
                continue

            # At root without a module_scope, detect {"module/path": {...}} sub-dicts.
            if not prefix and not active_scope and _looks_like_module_scoped_map(k, v, known_module_paths):
                mod_top, mod_nested = (module_schemas_by_path or {}).get(k, (set(), set()))
                sub_cleaned = _process_dict(
                    v,
                    (),
                    k,
                    top_sensitive | mod_top,
                    nested_sensitive | mod_nested,
                )
                cleaned[k] = sub_cleaned
                continue

            cur_path = (*prefix, k)
            is_top = len(cur_path) == 1
            field_is_sensitive = (
                (is_top and k in scope_top)
                or (cur_path in scope_nested)
                or is_sensitive_key(k)
            )

            if field_is_sensitive and not isinstance(v, dict):
                if not _is_ignorable_secret_placeholder(v):
                    sec_name, target_mod, target_var = build_scoped_secret_identity(
                        cur_path, module_scope=active_scope
                    )
                    should_write = True
                    if (
                        dedupe_against_project_global
                        and active_scope is not None
                        and is_top
                        and _project_global_secret_matches(db, project_id, k, v)
                    ):
                        should_write = False
                    if persist and should_write:
                        upsert_encrypted_project_secret(
                            db,
                            project_id=project_id,
                            name=sec_name,
                            raw_value=v,
                            target_module_path=target_mod,
                            target_variable_name=target_var,
                        )
                    persisted_refs.append((sec_name, target_mod, target_var))
                # Strip plaintext (and REDACTED_VALUE round-trip markers) from JSON storage.
                continue

            if isinstance(v, dict):
                if field_is_sensitive:
                    # Entire dict was explicitly marked sensitive in schema (e.g. map of secrets).
                    if not _is_ignorable_secret_placeholder(v):
                        sec_name, target_mod, target_var = build_scoped_secret_identity(
                            cur_path, module_scope=active_scope
                        )
                        if persist:
                            upsert_encrypted_project_secret(
                                db,
                                project_id=project_id,
                                name=sec_name,
                                raw_value=v,
                                target_module_path=target_mod,
                                target_variable_name=target_var,
                            )
                        persisted_refs.append((sec_name, target_mod, target_var))
                    continue

                nested_cleaned = _process_dict(v, cur_path, active_scope, scope_top, scope_nested)
                cleaned[k] = nested_cleaned
                continue

            if isinstance(v, list):
                cleaned_list: list[Any] = []
                for idx, item in enumerate(v):
                    if isinstance(item, dict):
                        cleaned_list.append(
                            _process_dict(item, (*cur_path, str(idx)), active_scope, scope_top, scope_nested)
                        )
                    else:
                        cleaned_list.append(item)
                cleaned[k] = cleaned_list
                continue

            cleaned[k] = v

        return cleaned

    sanitized = _process_dict(variables, (), module_scope, top_sensitive, nested_sensitive)
    return sanitized, persisted_refs


def set_nested_path(target: dict[str, Any], dotted_path: str, value: Any) -> None:
    """Hydrate a dotted variable path (e.g. ``auth_config.password``) into *target*."""
    parts = [p for p in dotted_path.split(".") if p]
    if not parts:
        return
    cursor: Any = target
    for idx, part in enumerate(parts[:-1]):
        next_part = parts[idx + 1]
        if isinstance(cursor, list):
            if part.isdigit() and int(part) < len(cursor) and isinstance(cursor[int(part)], (dict, list)):
                cursor = cursor[int(part)]
                continue
            return
        if part not in cursor or not isinstance(cursor[part], (dict, list)):
            cursor[part] = [] if next_part.isdigit() else {}
        elif isinstance(cursor[part], dict):
            cursor[part] = dict(cursor[part])
        cursor = cursor[part]

    leaf = parts[-1]
    if isinstance(cursor, list) and leaf.isdigit():
        idx_int = int(leaf)
        while len(cursor) <= idx_int:
            cursor.append(None)
        cursor[idx_int] = value
    elif isinstance(cursor, dict):
        cursor[leaf] = value


def merge_hydrated_secrets(target: dict[str, Any], secrets_map: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge hydrated secret values (including nested dicts) into *target*."""
    for key, val in secrets_map.items():
        existing = target.get(key)
        if isinstance(existing, dict) and isinstance(val, dict):
            copied = dict(existing)
            merge_hydrated_secrets(copied, val)
            target[key] = copied
        else:
            target[key] = deepcopy(val)
    return target


def module_target_specificity(
    target_module_path: str | None,
    *,
    module_path: str | None = None,
    path_in_project: str | None = None,
) -> int:
    """Return match specificity for a ProjectSecret against a module execution context.

    Returns:
      - ``0`` if ``target_module_path`` does NOT match this module at all
      - ``1`` for global/unscoped secrets (``target_module_path is None``)
      - ``2`` for canonical library module path match (e.g. ``"bnk/flo"``)
      - ``3`` for exact ``path_in_project`` match (e.g. ``"imported-blueprint/1/bnk/flo"``)
    """
    if not target_module_path:
        return 1

    norm_target = target_module_path.strip().strip("/")
    norm_pip = (path_in_project or "").strip().strip("/")
    norm_mp = (module_path or "").strip().strip("/")

    if norm_pip and norm_target == norm_pip:
        return 3
    if norm_mp and norm_target == norm_mp:
        return 2
    # Handle stack-{id}/<module_path> or imported-blueprint/{id}/<module_path> suffix matching
    # ONLY when target_module_path is a canonical 2-segment library path (no prefix) and
    # module_path was omitted by caller.
    if not norm_mp and norm_pip:
        for prefix in ("stack-", "imported-blueprint/"):
            if norm_pip.startswith(prefix):
                parts = norm_pip.split("/")
                suffix = "/".join(parts[1:]) if norm_pip.startswith("stack-") else "/".join(parts[2:])
                if suffix and norm_target == suffix:
                    return 2
    return 0


def active_secret_presence_for_project(
    db: Session,
    project_id: int,
    *,
    module_path: str | None = None,
    path_in_project: str | None = None,
    allowed_global_top_names: set[str] | None = None,
) -> tuple[set[str], set[tuple[str, ...]]]:
    """Return ``(top_var_names, nested_var_paths)`` satisfied by active ``ProjectSecret`` rows."""
    rows = (
        db.query(ProjectSecret)
        .filter(
            ProjectSecret.project_id == project_id,
            ProjectSecret.is_active.is_(True),
        )
        .all()
    )
    top_vars: set[str] = set()
    nested_vars: set[tuple[str, ...]] = set()
    include_all_scopes = module_path is None and path_in_project is None

    for row in rows:
        var_key = row.target_variable_name or row.name
        if not var_key:
            continue

        if not include_all_scopes:
            spec = module_target_specificity(
                row.target_module_path,
                module_path=module_path,
                path_in_project=path_in_project,
            )
            is_global_bnk = var_key in {"cne_pull_secret", "jwt_token"} and not row.target_module_path
            if spec == 0 and not is_global_bnk:
                continue
            if spec == 1 and allowed_global_top_names is not None:
                root_key = var_key.split(".", 1)[0]
                if root_key not in allowed_global_top_names:
                    continue

        if is_nested_secret_record(row) and "." in var_key:
            parts = tuple(p for p in var_key.split(".") if p)
            if parts:
                nested_vars.add(parts)
                top_vars.add(parts[0])
        else:
            top_vars.add(var_key)

    return top_vars, nested_vars


def redact_variables_dict(
    variables: dict[str, Any] | None,
    *,
    sensitive_top_names: set[str] | None = None,
    sensitive_nested_paths: set[tuple[str, ...]] | None = None,
    module_schemas_by_path: dict[str, tuple[set[str], set[tuple[str, ...]]]] | None = None,
    present_secret_top_names: set[str] | None = None,
    present_secret_nested_paths: set[tuple[str, ...]] | None = None,
    inject_present_secrets: bool = False,
) -> dict[str, Any]:
    """Return a deep-copied dict with all sensitive values replaced by ``[REDACTED]``.

    When ``inject_present_secrets=True``, variables whose values were stripped from
    JSON storage into ``ProjectSecret`` are surfaced as ``"[REDACTED]"`` so read
    consumers see truthful presence without exposing plaintext.
    """
    top_sensitive = set(sensitive_top_names or set())
    nested_sensitive = set(sensitive_nested_paths or set())
    known_module_paths = set((module_schemas_by_path or {}).keys())

    def _redact_mapping(
        mapping: dict[str, Any],
        prefix: tuple[str, ...],
        in_module_scope: bool,
        scope_top: set[str],
        scope_nested: set[tuple[str, ...]],
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in mapping.items():
            if not isinstance(k, str):
                out[k] = deepcopy(v)
                continue

            if not prefix and not in_module_scope and _looks_like_module_scoped_map(k, v, known_module_paths):
                mod_top, mod_nested = (module_schemas_by_path or {}).get(k, (set(), set()))
                out[k] = _redact_mapping(
                    v,
                    (),
                    True,
                    top_sensitive | mod_top,
                    nested_sensitive | mod_nested,
                )
                continue

            cur_path = (*prefix, k)
            is_top = len(cur_path) == 1
            field_is_sensitive = (
                (is_top and k in scope_top)
                or (cur_path in scope_nested)
                or is_sensitive_key(k)
            )

            if field_is_sensitive and not isinstance(v, dict):
                out[k] = REDACTED_VALUE if v not in (None, "") else v
                continue

            if isinstance(v, dict):
                if field_is_sensitive:
                    out[k] = REDACTED_VALUE if v else {}
                else:
                    out[k] = _redact_mapping(v, cur_path, in_module_scope, scope_top, scope_nested)
                continue

            if isinstance(v, list):
                out[k] = [
                    _redact_mapping(item, (*cur_path, str(idx)), in_module_scope, scope_top, scope_nested)
                    if isinstance(item, dict)
                    else deepcopy(item)
                    for idx, item in enumerate(v)
                ]
                continue

            out[k] = deepcopy(v)

        return out

    result = _redact_mapping(variables or {}, (), False, top_sensitive, nested_sensitive)

    if inject_present_secrets:
        for sec_name in sorted(present_secret_top_names or set()):
            if "." not in sec_name and not sec_name.startswith((_MODULE_PREFIX, _NESTED_PREFIX)):
                result.setdefault(sec_name, REDACTED_VALUE)
        for nested_path in sorted(present_secret_nested_paths or set()):
            dotted = ".".join(nested_path)
            set_nested_path(result, dotted, REDACTED_VALUE)

    return result


def collect_project_module_schemas(
    db: Session,
    project_id: int,
) -> tuple[set[str], set[tuple[str, ...]], dict[str, tuple[set[str], set[tuple[str, ...]]]]]:
    """Gather aggregated sensitive schema definitions across all modules in a project."""
    modules = db.query(ProjectModule).filter(ProjectModule.project_id == project_id).all()
    all_top: set[str] = set()
    all_nested: set[tuple[str, ...]] = set()
    by_path: dict[str, tuple[set[str], set[tuple[str, ...]]]] = {}

    for pm in modules:
        lib: ModuleLibrary | None = pm.library_module
        if lib is None and pm.module_library_id:
            lib = db.query(ModuleLibrary).filter(ModuleLibrary.id == pm.module_library_id).first()
        if lib is None:
            continue
        top, nested = collect_sensitive_schema_info(
            variables_schema=lib.variables_schema,
            inputs_metadata=lib.inputs_metadata,
        )
        all_top |= top
        all_nested |= nested
        if lib.path:
            by_path[lib.path] = (top, nested)
        if pm.path_in_project:
            by_path[pm.path_in_project] = (top, nested)

    return all_top, all_nested, by_path
