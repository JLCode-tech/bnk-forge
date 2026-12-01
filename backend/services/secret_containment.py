"""Secret containment, encrypted routing, provenance, runtime hydration, and read redaction.

Centralizes sensitive-field classification across:
  - Known secret variable names (jwt_token, cne_pull_secret, cloud secret keys, etc.)
  - Blueprint input schemas & module input mappings (sensitive: true, secret,
    source: project_secret / credential_template, including renamed ${...} aliases)
  - Module variables_schema and inputs_metadata (sensitive: true, format: "password",
    writeOnly: true, type: "secret"), including nested object properties and
    nested array items (wildcard '*' index matching)
  - Durable Project.meta_data provenance & ProjectSecret target history

Ensures plaintext secret values are:
  1. Routed into Fernet-encrypted ``ProjectSecret`` rows with deterministic scoping
     (project-level, module-scoped, nested object, and indexed array paths).
  2. Stripped from ordinary JSON columns (``Project.project_variables``,
     ``ProjectModule.variables``, ``ProjectModule.variable_overrides``,
     ``StackInstance.variables``).
  3. Re-hydrated into execution memory at plan/apply/retry time via ``SecretsService``
     and ``variable_assembler.py`` (preserving live ``CloudCredentialTemplate``
     inheritance on rotation and failing closed on corrupt ciphertext).
  4. Redacted defense-in-depth on every read, snapshot, state, log, template, and
     export surface even when legacy DB rows still contain unmigrated plaintext.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
from copy import deepcopy
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from core.encryption import FERNET_KEY, decrypt_value, encrypt_value
from core.errors import BadRequestError, scrub_secrets
from models import (
    ModuleLibrary,
    Project,
    ProjectModule,
    ProjectSecret,
    StackInstance,
)
from utils.security import is_sensitive_input, is_sensitive_key

logger = logging.getLogger(__name__)

REDACTED_VALUE = "[REDACTED]"
INHERIT_FROM_TEMPLATE_SENTINEL = "__inherited_from_template__"
MANAGED_SECRET_DESCRIPTION = "Managed encrypted variable secret"
TEMPLATE_REF_SECRET_DESCRIPTION = "Inherited credential_template secret"
TEMPLATE_REF_SECRET_TYPE = "template_ref"

# Prefix conventions for scoped ProjectSecret.name (max 255 chars on column)
_NESTED_PREFIX = "__nested__:"
_MODULE_PREFIX = "module:"
_JSON_ENVELOPE_KEY = "__forge_secret_json_v1__"
_CRED_TEMPLATE_REF_KEY = "__forge_cred_template_ref_v1__"
_PROVENANCE_META_KEY = "sensitive_variable_provenance"
_INHERITED_TEMPLATE_META_KEY = "credential_template_inherited_vars"


class SecretResolutionError(RuntimeError):
    """Raised when an active ProjectSecret cannot be decrypted or resolved safely."""


def _is_ignorable_secret_placeholder(value: Any) -> bool:
    """Return True if *value* is empty, a template sentinel, or already redacted."""
    if value is None:
        return True
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped == INHERIT_FROM_TEMPLATE_SENTINEL or stripped == REDACTED_VALUE:
            return True
        if stripped.startswith("${") and stripped.endswith("}"):
            return True
    return False


def encode_secret_value(value: Any) -> str:
    """Encode an arbitrary scalar/JSON secret value for ProjectSecret storage.

    Escapes strings whose JSON content carries internal envelope keys so user-supplied
    secret strings can never collide with or forge internal control envelopes.
    """
    if isinstance(value, str):
        trimmed = value.lstrip()
        if trimmed.startswith("{") and (
            _JSON_ENVELOPE_KEY in trimmed or _CRED_TEMPLATE_REF_KEY in trimmed
        ):
            try:
                parsed = json.loads(trimmed)
                if isinstance(parsed, dict) and (
                    _JSON_ENVELOPE_KEY in parsed or _CRED_TEMPLATE_REF_KEY in parsed
                ):
                    return json.dumps({_JSON_ENVELOPE_KEY: True, "value": value}, sort_keys=True)
            except Exception:
                return value
        return value
    return json.dumps({_JSON_ENVELOPE_KEY: True, "value": value}, sort_keys=True)


def decode_secret_value(raw: str) -> Any:
    """Decode a stored ProjectSecret string, restoring wrapped JSON or escaped strings."""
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


def _normalize_template_ref_target(
    secret_name: str,
    target_variable_name: str | None = None,
    target_module_path: str | None = None,
) -> tuple[str, str]:
    eff_var = (target_variable_name or secret_name or "").strip()
    eff_mod = (target_module_path or "").strip().strip("/")
    return eff_var, eff_mod


def _compute_template_ref_mac(
    source_field: str,
    project_id: int,
    secret_name: str,
    target_variable_name: str | None = None,
    target_module_path: str | None = None,
) -> str:
    eff_var, eff_mod = _normalize_template_ref_target(
        secret_name, target_variable_name=target_variable_name, target_module_path=target_module_path
    )
    key_bytes = FERNET_KEY if isinstance(FERNET_KEY, bytes) else str(FERNET_KEY).encode("utf-8")
    msg = f"forge-cred-ref-v3:{project_id}:{secret_name}:{source_field}:{eff_var}:{eff_mod}".encode()
    return hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()


def encode_credential_template_ref(
    source_field: str,
    *,
    project_id: int | None = None,
    secret_name: str | None = None,
    target_variable_name: str | None = None,
    target_module_path: str | None = None,
) -> str:
    """Encode a dynamic reference to a CloudCredentialTemplate field."""
    payload: dict[str, Any] = {_CRED_TEMPLATE_REF_KEY: True, "source_field": source_field}
    if project_id is not None and secret_name is not None:
        eff_var, eff_mod = _normalize_template_ref_target(
            secret_name, target_variable_name=target_variable_name, target_module_path=target_module_path
        )
        payload["project_id"] = project_id
        payload["secret_name"] = secret_name
        payload["target_variable_name"] = eff_var
        payload["target_module_path"] = eff_mod
        payload["mac"] = _compute_template_ref_mac(
            source_field,
            project_id,
            secret_name,
            target_variable_name=eff_var,
            target_module_path=eff_mod,
        )
    return json.dumps(payload, sort_keys=True)


def extract_credential_template_ref(
    raw: Any,
    *,
    secret_type: str | None = None,
    project_id: int | None = None,
    secret_name: str | None = None,
    target_variable_name: str | None = None,
    target_module_path: str | None = None,
    require_authenticated: bool = False,
) -> str | None:
    """Return ``source_field`` when *raw* is a credential-template reference envelope.

    When ``require_authenticated=True`` (runtime resolution), enforces both out-of-band
    ``secret_type == 'template_ref'`` AND a valid HMAC binding
    ``(project_id, secret_name, source_field, target_variable_name, target_module_path)``.
    """
    if require_authenticated and secret_type != TEMPLATE_REF_SECRET_TYPE:
        return None
    if not isinstance(raw, str) or not raw.startswith("{") or _CRED_TEMPLATE_REF_KEY not in raw:
        return None
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or parsed.get(_CRED_TEMPLATE_REF_KEY) is not True:
            return None
        sf = parsed.get("source_field")
        if not isinstance(sf, str) or not sf.strip():
            return None
        clean_sf = sf.strip()
        if require_authenticated:
            if project_id is None or not secret_name:
                return None
            eff_var, eff_mod = _normalize_template_ref_target(
                secret_name, target_variable_name=target_variable_name, target_module_path=target_module_path
            )
            if (
                parsed.get("project_id") != project_id
                or parsed.get("secret_name") != secret_name
                or parsed.get("target_variable_name") != eff_var
                or parsed.get("target_module_path") != eff_mod
            ):
                return None
            mac = parsed.get("mac")
            if not isinstance(mac, str):
                return None
            expected = _compute_template_ref_mac(
                clean_sf,
                project_id,
                secret_name,
                target_variable_name=eff_var,
                target_module_path=eff_mod,
            )
            if not hmac.compare_digest(mac, expected):
                return None
        return clean_sf
    except Exception:
        return None


def build_scoped_secret_identity(
    var_path: tuple[str, ...],
    *,
    module_scope: str | None = None,
) -> tuple[str, str | None, str]:
    """Return ``(secret_name, target_module_path, target_variable_name)`` for a secret path."""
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


def path_matches_sensitive_nested(
    cur_path: tuple[str, ...],
    scope_nested: set[tuple[str, ...]],
) -> bool:
    """Return True if *cur_path* matches an exact or array-wildcard ('*') sensitive path."""
    if not scope_nested:
        return False
    if cur_path in scope_nested:
        return True
    wildcard_path = tuple("*" if seg.isdigit() else seg for seg in cur_path)
    return wildcard_path in scope_nested


def _collect_json_schema_nested_paths(
    prop_schema: dict[str, Any],
    prefix: tuple[str, ...],
    nested_paths: set[tuple[str, ...]],
) -> None:
    """Recursively inspect JSON-Schema object properties and array items for sensitive fields."""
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
        item_path = (*prefix, "*")
        # Check explicit sensitivity flags on array item schema without inheriting parent name heuristics
        item_without_parent_name = {"name": "", **items}
        if is_sensitive_input(item_without_parent_name) and not isinstance(items.get("properties"), dict):
            nested_paths.add(item_path)
        _collect_json_schema_nested_paths(items, item_path, nested_paths)


def collect_sensitive_output_names(lib: ModuleLibrary | None) -> set[str]:
    """Extract output names marked sensitive in a library module's ``outputs_metadata``."""
    names: set[str] = set()
    if not lib or not getattr(lib, "outputs_metadata", None):
        return names
    out_meta = lib.outputs_metadata
    if isinstance(out_meta, list):
        for item in out_meta:
            if isinstance(item, dict) and isinstance(item.get("name"), str) and is_sensitive_input(item):
                names.add(item["name"])
    elif isinstance(out_meta, dict):
        for key, item in out_meta.items():
            if isinstance(key, str) and isinstance(item, dict) and is_sensitive_input({"name": key, **item}):
                names.add(key)
    return names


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
                schema_block = item.get("schema")
                if isinstance(schema_block, dict):
                    _collect_json_schema_nested_paths(schema_block, (vname,), nested_paths)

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


def record_module_sensitive_provenance(
    db: Session,
    project_id: int,
    *,
    module_scope: str | None = None,
    sensitive_names: set[str] | None = None,
) -> None:
    """Persist non-secret sensitivity variable names onto ``Project.meta_data``."""
    if not sensitive_names:
        return
    clean_names = sorted({n.strip() for n in sensitive_names if isinstance(n, str) and n.strip()})
    if not clean_names:
        return

    project = db.query(Project).filter(Project.id == project_id).first()
    if project is None:
        return

    meta = dict(project.meta_data) if isinstance(project.meta_data, dict) else {}
    prov = dict(meta.get(_PROVENANCE_META_KEY)) if isinstance(meta.get(_PROVENANCE_META_KEY), dict) else {}

    if module_scope:
        clean_scope = module_scope.strip().strip("/")
        mods = dict(prov.get("modules")) if isinstance(prov.get("modules"), dict) else {}
        existing = set(mods.get(clean_scope) or [])
        merged = sorted(existing | set(clean_names))
        if merged != mods.get(clean_scope):
            mods[clean_scope] = merged
            prov["modules"] = mods
            meta[_PROVENANCE_META_KEY] = prov
            project.meta_data = meta
            flag_modified(project, "meta_data")
    else:
        existing_global = set(prov.get("global") or [])
        merged_global = sorted(existing_global | set(clean_names))
        if merged_global != prov.get("global"):
            prov["global"] = merged_global
            meta[_PROVENANCE_META_KEY] = prov
            project.meta_data = meta
            flag_modified(project, "meta_data")


def _blueprint_manifest_module_sensitive_names(
    manifest: dict[str, Any],
    *,
    module_path: str | None = None,
    path_in_project: str | None = None,
) -> tuple[set[str], set[tuple[str, ...]]]:
    """Derive sensitive input & alias names for a module from a blueprint manifest."""
    bp_top, bp_nested = collect_sensitive_schema_info(blueprint_manifest=manifest)
    extra_top = set(bp_top)

    norm_mp = (module_path or "").strip().strip("/")
    norm_pip = (path_in_project or "").strip().strip("/")

    for mod_def in manifest.get("modules") or []:
        if not isinstance(mod_def, dict):
            continue
        mod_ref = str(mod_def.get("module") or mod_def.get("path") or "").strip().strip("/")
        if norm_mp or norm_pip:
            matches = (
                (norm_mp and mod_ref == norm_mp)
                or (norm_pip and (norm_pip == mod_ref or norm_pip.endswith(f"/{mod_ref}")))
            )
            if not matches:
                continue
        mod_inputs = mod_def.get("inputs")
        if isinstance(mod_inputs, dict):
            for mk, mv in mod_inputs.items():
                if isinstance(mk, str) and isinstance(mv, str):
                    for sname in bp_top:
                        if f"${{{sname}}}" in mv or f"${{inputs.{sname}}}" in mv:
                            extra_top.add(mk)

    return extra_top, bp_nested


def _secret_rows_sensitivity_for_scope(
    db: Session,
    project_id: int,
    *,
    module_path: str | None = None,
    path_in_project: str | None = None,
) -> tuple[set[str], set[tuple[str, ...]]]:
    """Use existing ProjectSecret target identities (active or inactive) as sensitivity evidence."""
    rows = db.query(ProjectSecret).filter(ProjectSecret.project_id == project_id).all()
    if not isinstance(rows, list):
        return set(), set()

    top: set[str] = set()
    nested: set[tuple[str, ...]] = set()
    include_all = module_path is None and path_in_project is None

    for row in rows:
        if not isinstance(row, ProjectSecret):
            continue
        if not include_all:
            spec = module_target_specificity(
                row.target_module_path,
                module_path=module_path,
                path_in_project=path_in_project,
            )
            if spec == 0:
                continue
        var_key = row.target_variable_name or row.name
        if not var_key:
            continue
        if is_nested_secret_record(row) and "." in var_key:
            parts = tuple(p for p in var_key.split(".") if p)
            if parts:
                nested.add(parts)
                wildcard = tuple("*" if p.isdigit() else p for p in parts)
                nested.add(wildcard)
        elif not var_key.startswith((_MODULE_PREFIX, _NESTED_PREFIX)):
            top.add(var_key)

    return top, nested


def collect_module_effective_sensitivity(
    db: Session,
    module: ProjectModule,
) -> tuple[set[str], set[tuple[str, ...]]]:
    """Gather complete ``(sensitive_top_names, sensitive_nested_paths)`` for *module*.

    Combines library schema, ``Project.meta_data`` provenance, bound/matching
    ``StackInstance`` blueprint release & template manifests (including renamed
    ``${...}`` aliases), and ``ProjectSecret`` target history.
    """
    lib = module.library_module
    if lib is None and module.module_library_id:
        lib = db.query(ModuleLibrary).filter(ModuleLibrary.id == module.module_library_id).first()

    mod_path = lib.path if lib else None
    pip = module.path_in_project
    top, nested = collect_sensitive_schema_info(
        variables_schema=lib.variables_schema if lib else None,
        inputs_metadata=lib.inputs_metadata if lib else None,
    )

    project = module.project
    if project is None and isinstance(module.project_id, int):
        project = db.query(Project).filter(Project.id == module.project_id).first()

    if project is not None and isinstance(project.meta_data, dict):
        prov = project.meta_data.get(_PROVENANCE_META_KEY)
        if isinstance(prov, dict):
            for gname in prov.get("global") or []:
                if isinstance(gname, str) and gname:
                    top.add(gname)
            mods_prov = prov.get("modules")
            if isinstance(mods_prov, dict):
                for candidate_scope in (pip, mod_path):
                    if candidate_scope:
                        clean_cs = candidate_scope.strip().strip("/")
                        for mname in mods_prov.get(clean_cs) or []:
                            if isinstance(mname, str) and mname:
                                top.add(mname)

    if isinstance(module.project_id, int):
        stacks: list[StackInstance] = []
        if module.stack_instance_id:
            st = db.query(StackInstance).filter(StackInstance.id == module.stack_instance_id).first()
            if isinstance(st, StackInstance):
                stacks.append(st)
        elif pip and pip.startswith("imported-blueprint/"):
            all_st = db.query(StackInstance).filter(StackInstance.project_id == module.project_id).all()
            if isinstance(all_st, list):
                stacks.extend(s for s in all_st if isinstance(s, StackInstance))

        for st in stacks:
            rel = getattr(st, "blueprint_release", None)
            manifest = getattr(rel, "manifest", None) if rel is not None else None
            if isinstance(manifest, dict):
                bp_top, bp_nested = _blueprint_manifest_module_sensitive_names(
                    manifest, module_path=mod_path, path_in_project=pip
                )
                top |= bp_top
                nested |= bp_nested
            tpl = getattr(st, "template", None)
            prereqs = getattr(tpl, "prerequisites", None) if tpl is not None else None
            if isinstance(prereqs, list):
                t_top, t_nested = collect_sensitive_schema_info(template_prerequisites=prereqs)
                top |= t_top
                nested |= t_nested

        sec_top, sec_nested = _secret_rows_sensitivity_for_scope(
            db, module.project_id, module_path=mod_path, path_in_project=pip
        )
        top |= sec_top
        nested |= sec_nested

    return top, nested


def _strip_instance_module_prefix(path: str) -> str:
    """Strip ``imported-blueprint/<id>/`` or ``stack-<id>/`` prefix from a project module path."""
    clean = path.strip().strip("/")
    if clean.startswith("imported-blueprint/"):
        parts = clean.split("/")
        if len(parts) >= 3:
            return "/".join(parts[2:])
    elif clean.startswith("stack-"):
        parts = clean.split("/")
        if len(parts) >= 2:
            return "/".join(parts[1:])
    return clean


def collect_add_module_effective_sensitivity(
    db: Session,
    project_id: int,
    library_module: ModuleLibrary | None,
    path_in_project: str | None,
    *,
    extra_sensitive_var_names: set[str] | None = None,
) -> tuple[set[str], set[tuple[str, ...]]]:
    """Gather sensitivity strictly scoped to the module being added (never unrelated project-wide secrets)."""
    top, nested = collect_sensitive_schema_info(
        variables_schema=library_module.variables_schema if library_module else None,
        inputs_metadata=library_module.inputs_metadata if library_module else None,
    )
    if extra_sensitive_var_names:
        top |= set(extra_sensitive_var_names)

    mod_path = library_module.path if library_module else None
    pip = (path_in_project or "").strip().strip("/") or None

    project = db.query(Project).filter(Project.id == project_id).first()
    if project is not None and isinstance(project.meta_data, dict):
        prov = project.meta_data.get(_PROVENANCE_META_KEY)
        if isinstance(prov, dict):
            mods_prov = prov.get("modules")
            if isinstance(mods_prov, dict):
                for candidate_scope in (pip, mod_path):
                    if candidate_scope:
                        clean_cs = candidate_scope.strip().strip("/")
                        for mname in mods_prov.get(clean_cs) or []:
                            if isinstance(mname, str) and mname:
                                top.add(mname)

    if pip and pip.startswith("imported-blueprint/"):
        all_st = db.query(StackInstance).filter(StackInstance.project_id == project_id).all()
        if isinstance(all_st, list):
            for st in all_st:
                if not isinstance(st, StackInstance):
                    continue
                rel = getattr(st, "blueprint_release", None)
                manifest = getattr(rel, "manifest", None) if rel is not None else None
                if isinstance(manifest, dict):
                    bp_top, bp_nested = _blueprint_manifest_module_sensitive_names(
                        manifest, module_path=mod_path, path_in_project=pip
                    )
                    top |= bp_top
                    nested |= bp_nested

    # Only include ProjectSecret rows explicitly targeting this module path (spec >= 2),
    # never unscoped project-wide rows created for unrelated secrets.
    if mod_path or pip:
        rows = db.query(ProjectSecret).filter(ProjectSecret.project_id == project_id).all()
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, ProjectSecret) or not row.target_module_path:
                    continue
                spec = module_target_specificity(
                    row.target_module_path, module_path=mod_path, path_in_project=pip
                )
                if spec < 2:
                    continue
                var_key = row.target_variable_name or row.name
                if not var_key:
                    continue
                if is_nested_secret_record(row) and "." in var_key:
                    parts = tuple(p for p in var_key.split(".") if p)
                    if parts:
                        nested.add(parts)
                        nested.add(tuple("*" if p.isdigit() else p for p in parts))
                elif not var_key.startswith((_MODULE_PREFIX, _NESTED_PREFIX)):
                    top.add(var_key)

    return top, nested


def collect_catalog_module_sensitivity(
    db: Session,
    module_path: str | None,
) -> tuple[set[str], set[tuple[str, ...]], set[str]]:
    """Collect ``(sensitive_top, sensitive_nested, sensitive_outputs)`` across catalog versions of *module_path*."""
    if not module_path or not isinstance(module_path, str):
        return set(), set(), set()
    clean_path = module_path.strip().strip("/")
    if not clean_path:
        return set(), set(), set()
    stripped_path = _strip_instance_module_prefix(clean_path)
    candidates = {clean_path, stripped_path} - {""}

    rows = (
        db.query(ModuleLibrary)
        .filter((ModuleLibrary.path.in_(candidates)) | (ModuleLibrary.source_path.in_(candidates)))
        .all()
    )
    if not isinstance(rows, list):
        return set(), set(), set()

    top: set[str] = set()
    nested: set[tuple[str, ...]] = set()
    outs: set[str] = set()
    for lib in rows:
        if not isinstance(lib, ModuleLibrary):
            continue
        t, n = collect_sensitive_schema_info(
            variables_schema=lib.variables_schema,
            inputs_metadata=lib.inputs_metadata,
        )
        top |= t
        nested |= n
        outs |= collect_sensitive_output_names(lib)
    return top, nested, outs


def upsert_encrypted_project_secret(
    db: Session,
    *,
    project_id: int,
    name: str,
    raw_value: Any,
    target_module_path: str | None = None,
    target_variable_name: str | None = None,
    description: str | None = None,
    validate_special_credentials: bool = True,
) -> ProjectSecret:
    """Idempotently create, reactivate, or update an encrypted value ProjectSecret.

    ``validate_special_credentials=False`` is reserved for internal at-rest migration of
    legacy plaintext (remediation, pre-edit legacy moves): jwt_token / cne_pull_secret are
    canonicalized leniently so historical expired values are encrypted out of JSON rather
    than crashing; deploy preflight still fails closed on them.
    """
    if isinstance(raw_value, str) and raw_value.strip() == REDACTED_VALUE:
        raise BadRequestError("Cannot store redaction marker '[REDACTED]' as a secret value")

    from services.credential_normalization import (
        normalize_runtime_credential,
        normalize_special_credential,
        special_credential_name,
    )

    # PKG-E-04: every variable/module/stack secret write shares the fail-closed normalizer.
    special = special_credential_name(name, target_variable_name)
    if validate_special_credentials:
        raw_value = normalize_special_credential(special, raw_value)
    elif special is not None:
        raw_value = normalize_runtime_credential(special, raw_value)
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
        was_same_active = False
        if existing.is_active and existing.secret_type == "value" and existing.value_encrypted:
            try:
                was_same_active = decrypt_value(existing.value_encrypted) == encoded
            except Exception:
                was_same_active = False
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
        elif not existing.description or existing.description == TEMPLATE_REF_SECRET_DESCRIPTION:
            existing.description = MANAGED_SECRET_DESCRIPTION
        db.flush()
        if validate_special_credentials and special == "jwt_token" and not was_same_active:
            from services.stack_verification_service import invalidate_project_license_verification

            invalidate_project_license_verification(db, project_id)
        return existing

    secret = ProjectSecret(
        project_id=project_id,
        name=name,
        secret_type="value",
        value_encrypted=encrypted,
        target_module_path=target_module_path,
        target_variable_name=target_variable_name,
        description=description or MANAGED_SECRET_DESCRIPTION,
        is_active=True,
    )
    db.add(secret)
    db.flush()
    if validate_special_credentials and special == "jwt_token":
        from services.stack_verification_service import invalidate_project_license_verification

        invalidate_project_license_verification(db, project_id)
    return secret


def _inherited_template_binding_key(
    secret_name: str,
    target_variable_name: str | None = None,
    target_module_path: str | None = None,
) -> str:
    eff_var, eff_mod = _normalize_template_ref_target(
        secret_name, target_variable_name=target_variable_name, target_module_path=target_module_path
    )
    return f"{secret_name}|{eff_var}|{eff_mod}"


def _record_inherited_template_binding(
    db: Session,
    project_id: int,
    secret_name: str,
    source_field: str,
    *,
    target_variable_name: str | None = None,
    target_module_path: str | None = None,
) -> None:
    """Persist out-of-band provenance for an authorized credential_template ref on Project.meta_data."""
    project = db.query(Project).filter(Project.id == project_id).first()
    if project is None:
        return
    meta = dict(project.meta_data or {}) if isinstance(project.meta_data, dict) else {}
    bindings = dict(meta.get(_INHERITED_TEMPLATE_META_KEY) or {})
    bkey = _inherited_template_binding_key(
        secret_name, target_variable_name=target_variable_name, target_module_path=target_module_path
    )
    if bindings.get(bkey) == source_field:
        return
    bindings[bkey] = source_field
    meta[_INHERITED_TEMPLATE_META_KEY] = bindings
    project.meta_data = meta
    flag_modified(project, "meta_data")
    db.flush()


def is_authorized_template_ref_target(
    db: Session,
    project_id: int,
    secret: ProjectSecret,
    source_field: str,
    *,
    module_path: str | None = None,
    path_in_project: str | None = None,
) -> bool:
    """Verify *secret* is an authorized out-of-band credential_template reference for its target variable."""
    if secret.secret_type != TEMPLATE_REF_SECRET_TYPE:
        return False

    bkey = _inherited_template_binding_key(
        secret.name or "",
        target_variable_name=secret.target_variable_name,
        target_module_path=secret.target_module_path,
    )
    project = db.query(Project).filter(Project.id == project_id).first()
    if project is not None and isinstance(project.meta_data, dict):
        bindings = project.meta_data.get(_INHERITED_TEMPLATE_META_KEY)
        if isinstance(bindings, dict) and bindings.get(bkey) == source_field:
            return True

    # Also allow if the target module explicitly declares source == 'credential_template'
    var_name = secret.target_variable_name or secret.name
    for cand_path in (module_path, path_in_project, secret.target_module_path):
        if not cand_path:
            continue
        stripped = _strip_instance_module_prefix(cand_path)
        libs = (
            db.query(ModuleLibrary)
            .filter((ModuleLibrary.path.in_({cand_path, stripped})) | (ModuleLibrary.source_path.in_({cand_path, stripped})))
            .all()
        )
        if isinstance(libs, list):
            for lib in libs:
                if not isinstance(lib, ModuleLibrary):
                    continue
                for entry in lib.variables_schema or []:
                    if isinstance(entry, dict) and entry.get("name") == var_name and entry.get("source") == "credential_template":
                        return True
                im = lib.inputs_metadata
                if isinstance(im, dict):
                    for sec in ("required", "optional"):
                        for entry in im.get(sec) or []:
                            if isinstance(entry, dict) and entry.get("name") == var_name and entry.get("source") == "credential_template":
                                return True

    return False


def upsert_credential_template_ref_secret(
    db: Session,
    *,
    project_id: int,
    name: str,
    source_field: str,
    target_module_path: str | None = None,
    target_variable_name: str | None = None,
) -> ProjectSecret:
    """Store an out-of-band, HMAC-bound dynamic reference to a CloudCredentialTemplate field."""
    eff_var = (target_variable_name or name).strip()
    encrypted = encrypt_value(
        encode_credential_template_ref(
            source_field,
            project_id=project_id,
            secret_name=name,
            target_variable_name=eff_var,
            target_module_path=target_module_path,
        )
    )
    _record_inherited_template_binding(
        db,
        project_id,
        name,
        source_field,
        target_variable_name=eff_var,
        target_module_path=target_module_path,
    )
    existing = (
        db.query(ProjectSecret)
        .filter(
            ProjectSecret.project_id == project_id,
            ProjectSecret.name == name,
        )
        .first()
    )
    if existing is not None:
        existing.is_active = True
        existing.secret_type = TEMPLATE_REF_SECRET_TYPE
        existing.value_encrypted = encrypted
        existing.file_content_encrypted = None
        existing.filename = None
        existing.file_size = None
        existing.mime_type = None
        existing.target_module_path = target_module_path
        existing.target_variable_name = target_variable_name or name
        existing.description = TEMPLATE_REF_SECRET_DESCRIPTION
        db.flush()
        return existing

    secret = ProjectSecret(
        project_id=project_id,
        name=name,
        secret_type=TEMPLATE_REF_SECRET_TYPE,
        value_encrypted=encrypted,
        target_module_path=target_module_path,
        target_variable_name=target_variable_name or name,
        description=TEMPLATE_REF_SECRET_DESCRIPTION,
        is_active=True,
    )
    db.add(secret)
    db.flush()
    return secret


def deactivate_scoped_secret(
    db: Session,
    *,
    project_id: int,
    var_path: tuple[str, ...],
    module_scope: str | None = None,
) -> bool:
    """Soft-deactivate matching active ProjectSecret rows when a secret variable is cleared."""
    sec_name, target_mod, target_var = build_scoped_secret_identity(var_path, module_scope=module_scope)
    deactivated = False

    rows = (
        db.query(ProjectSecret)
        .filter(
            ProjectSecret.project_id == project_id,
            ProjectSecret.is_active.is_(True),
        )
        .all()
    )
    if not isinstance(rows, list):
        return False

    for row in rows:
        if not isinstance(row, ProjectSecret):
            continue
        if row.name == sec_name:
            row.is_active = False
            deactivated = True
        elif module_scope is None and row.target_module_path is None and row.target_variable_name == target_var:
            row.is_active = False
            deactivated = True
        elif (
            module_scope is not None
            and row.target_module_path == target_mod
            and row.target_variable_name == target_var
        ):
            row.is_active = False
            deactivated = True

    if deactivated:
        db.flush()
        from services.credential_normalization import special_credential_name

        if special_credential_name(sec_name, target_var) == "jwt_token":
            from services.stack_verification_service import invalidate_project_license_verification

            invalidate_project_license_verification(db, project_id)
    return deactivated


def _has_active_secret_for_path(
    db: Session,
    *,
    project_id: int,
    var_path: tuple[str, ...],
    module_scope: str | None = None,
) -> bool:
    """Return True if an active ProjectSecret satisfies *var_path* in *module_scope* (or project fallback)."""
    sec_name, target_mod, target_var = build_scoped_secret_identity(var_path, module_scope=module_scope)
    rows = (
        db.query(ProjectSecret)
        .filter(
            ProjectSecret.project_id == project_id,
            ProjectSecret.is_active.is_(True),
        )
        .all()
    )
    if not isinstance(rows, list):
        return False

    for row in rows:
        if not isinstance(row, ProjectSecret):
            continue
        if row.name == sec_name:
            return True
        row_var = row.target_variable_name or row.name
        if row_var == target_var:
            if row.target_module_path is None:
                return True
            if target_mod and module_target_specificity(
                row.target_module_path, module_path=target_mod, path_in_project=target_mod
            ) >= 2:
                return True
    return False


def _project_global_secret_matches(db: Session, project_id: int, var_name: str, candidate_value: Any) -> bool:
    """Return True only if an active global concrete value ProjectSecret for *var_name* holds *candidate_value*.

    Never dedupes an explicit concrete override against a ``template_ref`` row, so
    module- or stack-scoped credential overrides always survive global template inheritance.
    """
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
        raw_dec = decrypt_value(existing.value_encrypted)
        current = decode_secret_value(raw_dec)
        return current == candidate_value
    except Exception:
        return False


def _project_global_template_ref_matches(db: Session, project_id: int, var_name: str, source_field: str) -> bool:
    """Return True if an active global ``template_ref`` ProjectSecret for *var_name* already binds *source_field*."""
    existing = (
        db.query(ProjectSecret)
        .filter(
            ProjectSecret.project_id == project_id,
            ProjectSecret.name == var_name,
            ProjectSecret.target_module_path.is_(None),
            ProjectSecret.is_active.is_(True),
            ProjectSecret.secret_type == TEMPLATE_REF_SECRET_TYPE,
        )
        .first()
    )
    if existing is None or not existing.value_encrypted:
        return False
    try:
        raw_dec = decrypt_value(existing.value_encrypted)
        existing_sf = extract_credential_template_ref(
            raw_dec,
            secret_type=existing.secret_type,
            project_id=project_id,
            secret_name=existing.name,
            target_variable_name=existing.target_variable_name,
            target_module_path=existing.target_module_path,
            require_authenticated=True,
        )
        return existing_sf == source_field
    except Exception:
        return False


def _looks_like_module_scoped_map(
    key: str,
    value: Any,
    known_module_paths: set[str] | None = None,
) -> bool:
    """Return True if top-level entry ``key: value`` is a module-scoped variable dict."""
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
    clear_empty_secrets: bool = False,
    validate_redacted_placeholders: bool = False,
    sync_omitted_managed_secrets: bool = False,
    credential_template_inherited_fields: dict[str, str] | None = None,
    validate_special_credentials: bool = True,
) -> tuple[dict[str, Any], list[tuple[str, str | None, str]]]:
    """Route sensitive values in *variables* to ``ProjectSecret`` and return stripped dict."""
    if variables is None or not isinstance(variables, dict):
        return ({} if isinstance(variables, dict) else {}), []

    top_sensitive = set(sensitive_top_names or set())
    nested_sensitive = set(sensitive_nested_paths or set())
    known_module_paths = set((module_schemas_by_path or {}).keys())
    persisted_refs: list[tuple[str, str | None, str]] = []
    retained_secret_names: set[str] = set()
    inherited_map = credential_template_inherited_fields or {}

    def _handle_sensitive_leaf(
        cur_path: tuple[str, ...],
        val: Any,
        active_scope: str | None,
    ) -> None:
        sec_name, target_mod, target_var = build_scoped_secret_identity(
            cur_path, module_scope=active_scope
        )
        is_top = len(cur_path) == 1

        # 1. Explicit '[REDACTED]' round-trip marker
        if isinstance(val, str) and val.strip() == REDACTED_VALUE:
            if validate_redacted_placeholders and not _has_active_secret_for_path(
                db,
                project_id=project_id,
                var_path=cur_path,
                module_scope=active_scope,
            ):
                raise BadRequestError(
                    f"Redaction placeholder '[REDACTED]' cannot be submitted for unset secret '{target_var}'"
                )
            retained_secret_names.add(sec_name)
            return

        # 2. Explicit empty / null clear
        if val is None or (isinstance(val, str) and val.strip() == "") or (isinstance(val, dict) and not val):
            if persist and clear_empty_secrets:
                deactivate_scoped_secret(
                    db,
                    project_id=project_id,
                    var_path=cur_path,
                    module_scope=active_scope,
                )
            return

        # 3. Template sentinel / unresolved ${...} expression
        if _is_ignorable_secret_placeholder(val):
            return

        # 4. Dynamic credential_template inheritance reference (preserves live rotation!)
        if is_top and cur_path[0] in inherited_map:
            src_field = inherited_map[cur_path[0]]
            should_write_ref = True
            if (
                dedupe_against_project_global
                and active_scope is not None
                and _project_global_template_ref_matches(db, project_id, cur_path[0], src_field)
            ):
                should_write_ref = False
            if persist and should_write_ref:
                upsert_credential_template_ref_secret(
                    db,
                    project_id=project_id,
                    name=sec_name,
                    source_field=src_field,
                    target_module_path=target_mod,
                    target_variable_name=target_var,
                )
            retained_secret_names.add(sec_name)
            persisted_refs.append((sec_name, target_mod, target_var))
            return

        # 5. Concrete user/blueprint secret value
        should_write = True
        if (
            dedupe_against_project_global
            and active_scope is not None
            and is_top
            and _project_global_secret_matches(db, project_id, cur_path[0], val)
        ):
            should_write = False
        if persist and should_write:
            upsert_encrypted_project_secret(
                db,
                project_id=project_id,
                name=sec_name,
                raw_value=val,
                target_module_path=target_mod,
                target_variable_name=target_var,
                validate_special_credentials=validate_special_credentials,
            )
        retained_secret_names.add(sec_name)
        persisted_refs.append((sec_name, target_mod, target_var))

    def _process_list(
        items_list: list[Any],
        cur_path: tuple[str, ...],
        active_scope: str | None,
        scope_top: set[str],
        scope_nested: set[tuple[str, ...]],
    ) -> list[Any]:
        cleaned_list: list[Any] = []
        for idx, item in enumerate(items_list):
            elem_path = (*cur_path, str(idx))
            if isinstance(item, dict):
                cleaned_list.append(
                    _process_dict(item, elem_path, active_scope, scope_top, scope_nested)
                )
            elif isinstance(item, list):
                cleaned_list.append(
                    _process_list(item, elem_path, active_scope, scope_top, scope_nested)
                )
            elif path_matches_sensitive_nested(elem_path, scope_nested):
                _handle_sensitive_leaf(elem_path, item, active_scope)
            else:
                cleaned_list.append(item)
        return cleaned_list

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

            if not prefix and not active_scope and _looks_like_module_scoped_map(k, v, known_module_paths):
                mod_top, mod_nested = (module_schemas_by_path or {}).get(k, (set(), set()))
                cleaned[k] = _process_dict(
                    v,
                    (),
                    k,
                    top_sensitive | mod_top,
                    nested_sensitive | mod_nested,
                )
                continue

            cur_path = (*prefix, k)
            is_top = len(cur_path) == 1
            field_is_sensitive = (
                (is_top and k in scope_top)
                or path_matches_sensitive_nested(cur_path, scope_nested)
                or is_sensitive_key(k)
            )

            if field_is_sensitive and not isinstance(v, (dict, list)):
                _handle_sensitive_leaf(cur_path, v, active_scope)
                continue

            if isinstance(v, dict):
                if field_is_sensitive:
                    _handle_sensitive_leaf(cur_path, v, active_scope)
                    continue
                cleaned[k] = _process_dict(v, cur_path, active_scope, scope_top, scope_nested)
                continue

            if isinstance(v, list):
                if field_is_sensitive:
                    _handle_sensitive_leaf(cur_path, v, active_scope)
                    continue
                cleaned[k] = _process_list(v, cur_path, active_scope, scope_top, scope_nested)
                continue

            cleaned[k] = v

        return cleaned

    sanitized = _process_dict(variables, (), module_scope, top_sensitive, nested_sensitive)

    if persist and sync_omitted_managed_secrets:
        clean_scope = module_scope.strip().strip("/") if module_scope else None
        active_rows = (
            db.query(ProjectSecret)
            .filter(
                ProjectSecret.project_id == project_id,
                ProjectSecret.is_active.is_(True),
            )
            .all()
        )
        if isinstance(active_rows, list):
            for row in active_rows:
                if not isinstance(row, ProjectSecret):
                    continue
                if row.description != MANAGED_SECRET_DESCRIPTION:
                    continue
                if clean_scope is None and row.target_module_path is not None:
                    continue
                if clean_scope is not None and row.target_module_path != clean_scope:
                    continue
                if row.name not in retained_secret_names:
                    row.is_active = False
            db.flush()

    return sanitized, persisted_refs


def set_nested_path(target: dict[str, Any], dotted_path: str, value: Any) -> None:
    """Hydrate a dotted variable path (including numeric list indices) into *target*."""
    parts = [p for p in dotted_path.split(".") if p]
    if not parts:
        return
    cursor: Any = target
    for idx, part in enumerate(parts[:-1]):
        next_part = parts[idx + 1]
        if isinstance(cursor, list):
            if not part.isdigit():
                return
            idx_int = int(part)
            while len(cursor) <= idx_int:
                cursor.append(None)
            if cursor[idx_int] is None or not isinstance(cursor[idx_int], (dict, list)):
                cursor[idx_int] = [] if next_part.isdigit() else {}
            elif isinstance(cursor[idx_int], dict):
                cursor[idx_int] = dict(cursor[idx_int])
            cursor = cursor[idx_int]
            continue

        if part not in cursor or not isinstance(cursor[part], (dict, list)):
            cursor[part] = [] if next_part.isdigit() else {}
        elif isinstance(cursor[part], dict):
            cursor[part] = dict(cursor[part])
        elif isinstance(cursor[part], list):
            cursor[part] = list(cursor[part])
        cursor = cursor[part]

    leaf = parts[-1]
    if isinstance(cursor, list) and leaf.isdigit():
        idx_int = int(leaf)
        while len(cursor) <= idx_int:
            cursor.append(None)
        cursor[idx_int] = value
    elif isinstance(cursor, dict):
        cursor[leaf] = value


def _merge_hydrated_lists(existing_list: list[Any], secret_list: list[Any]) -> list[Any]:
    """Index-aware merge of hydrated secret list entries into non-secret sibling structures."""
    max_len = max(len(existing_list), len(secret_list))
    merged: list[Any] = []
    for idx in range(max_len):
        has_ex = idx < len(existing_list)
        has_sec = idx < len(secret_list)
        if has_ex and has_sec:
            ex_item = existing_list[idx]
            sec_item = secret_list[idx]
            if sec_item is None:
                merged.append(deepcopy(ex_item))
            elif isinstance(ex_item, dict) and isinstance(sec_item, dict):
                copied = deepcopy(ex_item)
                merge_hydrated_secrets(copied, sec_item)
                merged.append(copied)
            elif isinstance(ex_item, list) and isinstance(sec_item, list):
                merged.append(_merge_hydrated_lists(ex_item, sec_item))
            else:
                merged.append(deepcopy(sec_item))
        elif has_ex:
            merged.append(deepcopy(existing_list[idx]))
        else:
            merged.append(deepcopy(secret_list[idx]))
    return merged


def merge_hydrated_secrets(target: dict[str, Any], secrets_map: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge hydrated secret values (including nested dicts & indexed lists) into *target*."""
    for key, val in secrets_map.items():
        existing = target.get(key)
        if isinstance(existing, dict) and isinstance(val, dict):
            copied = deepcopy(existing)
            merge_hydrated_secrets(copied, val)
            target[key] = copied
        elif isinstance(existing, list) and isinstance(val, list):
            target[key] = _merge_hydrated_lists(existing, val)
        else:
            target[key] = deepcopy(val)
    return target


def module_target_specificity(
    target_module_path: str | None,
    *,
    module_path: str | None = None,
    path_in_project: str | None = None,
) -> int:
    """Return match specificity for a ProjectSecret against a module execution context."""
    if not target_module_path:
        return 1

    norm_target = target_module_path.strip().strip("/")
    norm_pip = (path_in_project or "").strip().strip("/")
    norm_mp = (module_path or "").strip().strip("/")

    if norm_pip and norm_target == norm_pip:
        return 3
    if norm_mp and norm_target == norm_mp:
        return 2
    if not norm_mp and norm_pip:
        for prefix in ("stack-", "imported-blueprint/"):
            if norm_pip.startswith(prefix):
                parts = norm_pip.split("/")
                suffix = "/".join(parts[1:]) if norm_pip.startswith("stack-") else "/".join(parts[2:])
                if suffix and norm_target == suffix:
                    return 2
    return 0


def _is_secret_row_resolvable(db: Session, row: ProjectSecret) -> bool:
    """Return True only if *row* can be decrypted and resolved to non-empty secret material."""
    try:
        if row.secret_type == "file":
            if not row.file_content_encrypted:
                return False
            dec_file = decrypt_value(row.file_content_encrypted)
            return bool(dec_file)

        if row.secret_type not in ("value", TEMPLATE_REF_SECRET_TYPE):
            return False
        if not row.value_encrypted:
            return False
        raw = decrypt_value(row.value_encrypted)
        if row.secret_type == TEMPLATE_REF_SECRET_TYPE:
            src_field = extract_credential_template_ref(
                raw,
                secret_type=row.secret_type,
                project_id=row.project_id,
                secret_name=row.name,
                target_variable_name=row.target_variable_name,
                target_module_path=row.target_module_path,
                require_authenticated=True,
            )
            if src_field is None:
                return False
            if not is_authorized_template_ref_target(db, row.project_id, row, src_field):
                return False
            project = db.query(Project).filter(Project.id == row.project_id).first()
            tpl = getattr(project, "credential_template", None) if project is not None else None
            if tpl is None:
                return False
            from services.credential_template_service import CredentialTemplateService

            val, _ = CredentialTemplateService.resolve_source_field(tpl, src_field)
            return val is not None and (not isinstance(val, str) or bool(val.strip()))

        dec = decode_secret_value(raw)
        return dec is not None and (not isinstance(dec, str) or bool(dec.strip()))
    except Exception:
        return False


def active_secret_presence_for_project(
    db: Session,
    project_id: int,
    *,
    module_path: str | None = None,
    path_in_project: str | None = None,
    allowed_global_top_names: set[str] | None = None,
    project_global_only: bool = False,
) -> tuple[set[str], set[tuple[str, ...]]]:
    """Return ``(top_var_names, nested_var_paths)`` satisfied by active, resolvable ``ProjectSecret`` rows."""
    rows = (
        db.query(ProjectSecret)
        .filter(
            ProjectSecret.project_id == project_id,
            ProjectSecret.is_active.is_(True),
        )
        .all()
    )
    if not isinstance(rows, list):
        return set(), set()

    top_vars: set[str] = set()
    nested_vars: set[tuple[str, ...]] = set()
    include_all_scopes = module_path is None and path_in_project is None and not project_global_only

    for row in rows:
        if not isinstance(row, ProjectSecret):
            continue
        if project_global_only and row.target_module_path is not None:
            continue
        if not _is_secret_row_resolvable(db, row):
            continue
        var_key = row.target_variable_name or row.name
        if not var_key:
            continue

        if not include_all_scopes:
            spec = module_target_specificity(
                row.target_module_path,
                module_path=module_path,
                path_in_project=path_in_project,
            )
            is_global_bnk = (
                var_key in {"cne_pull_secret", "jwt_token"}
                and not (row.name or "").startswith(_MODULE_PREFIX)
            )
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
        elif not var_key.startswith((_MODULE_PREFIX, _NESTED_PREFIX)):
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
    """Return a deep-copied dict with all sensitive values replaced by ``[REDACTED]``."""
    top_sensitive = set(sensitive_top_names or set())
    nested_sensitive = set(sensitive_nested_paths or set())
    known_module_paths = set((module_schemas_by_path or {}).keys())

    def _redact_list(
        items_list: list[Any],
        cur_path: tuple[str, ...],
        in_module_scope: bool,
        scope_top: set[str],
        scope_nested: set[tuple[str, ...]],
    ) -> list[Any]:
        out_list: list[Any] = []
        for idx, item in enumerate(items_list):
            elem_path = (*cur_path, str(idx))
            if isinstance(item, dict):
                out_list.append(_redact_mapping(item, elem_path, in_module_scope, scope_top, scope_nested))
            elif isinstance(item, list):
                out_list.append(_redact_list(item, elem_path, in_module_scope, scope_top, scope_nested))
            elif path_matches_sensitive_nested(elem_path, scope_nested):
                out_list.append(REDACTED_VALUE if item not in (None, "") else item)
            else:
                out_list.append(deepcopy(item))
        return out_list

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
                or path_matches_sensitive_nested(cur_path, scope_nested)
                or is_sensitive_key(k)
            )

            if field_is_sensitive and not isinstance(v, (dict, list)):
                out[k] = REDACTED_VALUE if v not in (None, "") else v
                continue

            if isinstance(v, dict):
                if field_is_sensitive:
                    out[k] = REDACTED_VALUE if v else {}
                else:
                    out[k] = _redact_mapping(v, cur_path, in_module_scope, scope_top, scope_nested)
                continue

            if isinstance(v, list):
                if field_is_sensitive:
                    out[k] = REDACTED_VALUE if v else []
                else:
                    out[k] = _redact_list(v, cur_path, in_module_scope, scope_top, scope_nested)
                continue

            out[k] = deepcopy(v)

        return out

    result = _redact_mapping(variables or {}, (), False, top_sensitive, nested_sensitive)

    if inject_present_secrets:
        nested_roots = {np[0] for np in (present_secret_nested_paths or set()) if np}
        for sec_name in sorted(present_secret_top_names or set()):
            if (
                "." not in sec_name
                and sec_name not in nested_roots
                and not sec_name.startswith((_MODULE_PREFIX, _NESTED_PREFIX))
            ):
                result.setdefault(sec_name, REDACTED_VALUE)
        for nested_path in sorted(present_secret_nested_paths or set()):
            if "*" in nested_path:
                continue
            hydrated_marker: dict[str, Any] = {}
            set_nested_path(hydrated_marker, ".".join(nested_path), REDACTED_VALUE)
            merge_hydrated_secrets(result, hydrated_marker)

    return result


def collect_project_module_schemas(
    db: Session,
    project_id: int,
) -> tuple[set[str], set[tuple[str, ...]], dict[str, tuple[set[str], set[tuple[str, ...]]]]]:
    """Gather aggregated sensitive schema & provenance definitions across a project."""
    all_top: set[str] = set()
    all_nested: set[tuple[str, ...]] = set()
    by_path: dict[str, tuple[set[str], set[tuple[str, ...]]]] = {}

    project = db.query(Project).filter(Project.id == project_id).first()
    if project is not None and isinstance(project.meta_data, dict):
        prov = project.meta_data.get(_PROVENANCE_META_KEY)
        if isinstance(prov, dict):
            for gname in prov.get("global") or []:
                if isinstance(gname, str) and gname:
                    all_top.add(gname)
            mods_prov = prov.get("modules")
            if isinstance(mods_prov, dict):
                for mscope, mnames in mods_prov.items():
                    if isinstance(mscope, str) and isinstance(mnames, list):
                        clean_names = {n for n in mnames if isinstance(n, str) and n}
                        all_top |= clean_names
                        prev_t, prev_n = by_path.get(mscope, (set(), set()))
                        by_path[mscope] = (prev_t | clean_names, prev_n)

    stacks = db.query(StackInstance).filter(StackInstance.project_id == project_id).all()
    if isinstance(stacks, list):
        for st in stacks:
            if not isinstance(st, StackInstance):
                continue
            rel = getattr(st, "blueprint_release", None)
            manifest = getattr(rel, "manifest", None) if rel is not None else None
            tpl = getattr(st, "template", None)
            prereqs = getattr(tpl, "prerequisites", None) if tpl is not None else None
            st_top, st_nested = collect_sensitive_schema_info(
                blueprint_manifest=manifest if isinstance(manifest, dict) else None,
                template_prerequisites=prereqs if isinstance(prereqs, list) else None,
            )
            all_top |= st_top
            all_nested |= st_nested
            if isinstance(manifest, dict):
                bp_all_top, _ = _blueprint_manifest_module_sensitive_names(manifest)
                all_top |= bp_all_top

    modules = db.query(ProjectModule).filter(ProjectModule.project_id == project_id).all()
    if isinstance(modules, list):
        for pm in modules:
            if not isinstance(pm, ProjectModule):
                continue
            top, nested = collect_module_effective_sensitivity(db, pm)
            all_top |= top
            all_nested |= nested
            lib = pm.library_module
            if lib is not None and lib.path:
                prev_t, prev_n = by_path.get(lib.path, (set(), set()))
                by_path[lib.path] = (prev_t | top, prev_n | nested)
            if pm.path_in_project:
                prev_t, prev_n = by_path.get(pm.path_in_project, (set(), set()))
                by_path[pm.path_in_project] = (prev_t | top, prev_n | nested)

    sec_top, sec_nested = _secret_rows_sensitivity_for_scope(db, project_id)
    all_top |= sec_top
    all_nested |= sec_nested

    return all_top, all_nested, by_path


def redact_snapshot_config_data(
    db: Session,
    project_id: int | None,
    config_data: Any,
) -> Any:
    """Return a deep-copied, schema-redacted snapshot ``config_data`` dict without mutating ORM state."""
    if not isinstance(config_data, dict):
        return deepcopy(config_data)

    copied = deepcopy(config_data)
    mc = copied.get("module_config")
    if not isinstance(mc, dict):
        return copied

    proj_top: set[str] = set()
    proj_nested: set[tuple[str, ...]] = set()
    by_path: dict[str, tuple[set[str], set[tuple[str, ...]]]] = {}
    pm_outs_by_path: dict[str, set[str]] = {}
    if isinstance(project_id, int):
        proj_top, proj_nested, by_path = collect_project_module_schemas(db, project_id)
        pms = db.query(ProjectModule).filter(ProjectModule.project_id == project_id).all()
        if isinstance(pms, list):
            for pm in pms:
                if not isinstance(pm, ProjectModule):
                    continue
                pm_outs = collect_sensitive_output_names(pm.library_module)
                if not pm_outs:
                    continue
                if pm.path_in_project:
                    pm_outs_by_path[pm.path_in_project] = pm_outs_by_path.get(pm.path_in_project, set()) | pm_outs
                if pm.library_module and pm.library_module.path:
                    lp = pm.library_module.path
                    pm_outs_by_path[lp] = pm_outs_by_path.get(lp, set()) | pm_outs

    redacted_mc: dict[str, Any] = {}
    for mpath, mentry in mc.items():
        if not isinstance(mentry, dict):
            redacted_mc[mpath] = mentry
            continue
        p_top, p_nested = by_path.get(mpath, (set(), set()))
        cat_top, cat_nested, cat_outs = collect_catalog_module_sensitivity(db, mpath)
        sens_outs = cat_outs | pm_outs_by_path.get(mpath, set()) | pm_outs_by_path.get(
            _strip_instance_module_prefix(mpath) if isinstance(mpath, str) else "", set()
        )
        entry_copy = dict(mentry)
        if isinstance(entry_copy.get("variables"), dict):
            entry_copy["variables"] = redact_variables_dict(
                entry_copy["variables"],
                sensitive_top_names=proj_top | p_top | cat_top,
                sensitive_nested_paths=proj_nested | p_nested | cat_nested,
            )
        if isinstance(entry_copy.get("outputs"), dict):
            entry_copy["outputs"] = redact_variables_dict(
                entry_copy["outputs"],
                sensitive_top_names=sens_outs,
            )
        redacted_mc[mpath] = entry_copy

    copied["module_config"] = redacted_mc
    return copied


def _unwrap_tf_step_value(raw_val: Any) -> tuple[bool, int | str | None]:
    """Unwrap OpenTofu/Terraform v4 cty-typed step values (e.g. ``{"value": 0, "type": "number"}``)."""
    if isinstance(raw_val, dict):
        if "value" in raw_val:
            inner = raw_val["value"]
            if isinstance(inner, bool):
                return False, None
            if isinstance(inner, (int, str)):
                return True, inner
            if isinstance(inner, float) and inner.is_integer():
                return True, int(inner)
        return False, None
    if isinstance(raw_val, bool):
        return False, None
    if isinstance(raw_val, (int, str)):
        return True, raw_val
    return False, None


def _redact_tf_marked_subtree(val: Any) -> Any:
    """Recursively redact a Terraform state value or subtree identified by ``sensitive_attributes``."""
    if val in (None, ""):
        return val
    if isinstance(val, dict):
        return {k: _redact_tf_marked_subtree(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_redact_tf_marked_subtree(v) for v in val]
    return REDACTED_VALUE


def _apply_tf_sensitive_attr_mark(container: Any, path_steps: list[dict[str, Any]]) -> None:
    """Apply a single Terraform v4 ``sensitive_attributes`` path descriptor in place (with fail-safe fallback)."""
    if not path_steps or not isinstance(container, dict):
        return

    first_step = path_steps[0]
    top_attr_key: str | None = None
    if isinstance(first_step, dict):
        ok_first, unwrapped_first = _unwrap_tf_step_value(first_step.get("value"))
        if ok_first and isinstance(unwrapped_first, str) and unwrapped_first in container:
            top_attr_key = unwrapped_first

    cursor: Any = container
    parent_ref: Any = None
    parent_key: int | str | None = None

    for step in path_steps[:-1]:
        if not isinstance(step, dict):
            if top_attr_key is not None:
                container[top_attr_key] = _redact_tf_marked_subtree(container[top_attr_key])
            return
        stype = step.get("type")
        ok_val, sval = _unwrap_tf_step_value(step.get("value"))
        if not ok_val or sval is None:
            # Unhashable / cty-complex set index -> fail safe by redacting current subtree
            if parent_ref is not None and parent_key is not None:
                parent_ref[parent_key] = _redact_tf_marked_subtree(cursor)
            elif top_attr_key is not None:
                container[top_attr_key] = _redact_tf_marked_subtree(container[top_attr_key])
            return

        if stype == "get_attr" and isinstance(cursor, dict) and isinstance(sval, str) and sval in cursor:
            parent_ref, parent_key = cursor, sval
            cursor = cursor[sval]
        elif stype == "index" and isinstance(cursor, list) and isinstance(sval, int) and 0 <= sval < len(cursor):
            parent_ref, parent_key = cursor, sval
            cursor = cursor[sval]
        elif stype == "index" and isinstance(cursor, dict) and isinstance(sval, str) and sval in cursor:
            parent_ref, parent_key = cursor, sval
            cursor = cursor[sval]
        else:
            if top_attr_key is not None:
                container[top_attr_key] = _redact_tf_marked_subtree(container[top_attr_key])
            return

    last = path_steps[-1]
    if not isinstance(last, dict):
        if top_attr_key is not None:
            container[top_attr_key] = _redact_tf_marked_subtree(container[top_attr_key])
        return
    ltype = last.get("type")
    ok_last, lval = _unwrap_tf_step_value(last.get("value"))
    if not ok_last or lval is None:
        if parent_ref is not None and parent_key is not None:
            parent_ref[parent_key] = _redact_tf_marked_subtree(cursor)
        elif top_attr_key is not None:
            container[top_attr_key] = _redact_tf_marked_subtree(container[top_attr_key])
        return

    if ltype == "get_attr" and isinstance(cursor, dict) and isinstance(lval, str) and lval in cursor:
        cursor[lval] = _redact_tf_marked_subtree(cursor[lval])
    elif ltype == "index" and isinstance(cursor, list) and isinstance(lval, int) and 0 <= lval < len(cursor):
        cursor[lval] = _redact_tf_marked_subtree(cursor[lval])
    elif ltype == "index" and isinstance(cursor, dict) and isinstance(lval, str) and lval in cursor:
        cursor[lval] = _redact_tf_marked_subtree(cursor[lval])
    elif top_attr_key is not None:
        container[top_attr_key] = _redact_tf_marked_subtree(container[top_attr_key])


_SENSITIVE_TF_RESOURCE_ATTRS: dict[str, set[str]] = {
    "random_password": {"result", "bcrypt_hash"},
    "random_string": set(),
    "tls_private_key": {
        "private_key_pem",
        "private_key_openssh",
        "private_key_pem_pkcs8",
    },
    "kubernetes_secret": {"data", "binary_data"},
    "kubernetes_secret_v1": {"data", "binary_data"},
}


def redact_parsed_state_resource(
    resource: dict[str, Any],
    *,
    sensitive_var_names: set[str] | None = None,
) -> dict[str, Any]:
    """Return a deep-copied state resource dict with sensitive attributes redacted."""
    res_copy = deepcopy(resource)
    rtype = str(res_copy.get("type") or "")
    extra_top = set(sensitive_var_names or set()) | _SENSITIVE_TF_RESOURCE_ATTRS.get(rtype, set())

    instances = res_copy.get("instances")
    if isinstance(instances, list):
        clean_instances: list[Any] = []
        for inst in instances:
            if not isinstance(inst, dict):
                clean_instances.append(inst)
                continue
            inst_copy = dict(inst)
            sens_marks = inst_copy.pop("sensitive_attributes", None) or []
            for attr_field in ("attributes", "key_attributes"):
                attrs = inst_copy.get(attr_field)
                if isinstance(attrs, dict):
                    red_attrs = redact_variables_dict(attrs, sensitive_top_names=extra_top)
                    if isinstance(sens_marks, list):
                        for mark in sens_marks:
                            if isinstance(mark, list):
                                _apply_tf_sensitive_attr_mark(red_attrs, mark)
                            elif isinstance(mark, str) and mark in red_attrs and red_attrs[mark] not in (None, ""):
                                red_attrs[mark] = REDACTED_VALUE
                    inst_copy[attr_field] = red_attrs
            if inst_copy.get("private"):
                inst_copy["private"] = REDACTED_VALUE
            clean_instances.append(inst_copy)
        res_copy["instances"] = clean_instances

    return res_copy


def redact_parsed_state_outputs(
    outputs: Any,
    *,
    sensitive_output_names: set[str] | None = None,
) -> dict[str, Any]:
    """Redact parsed Terraform state ``outputs`` (or flat DB fallback outputs)."""
    if not isinstance(outputs, dict):
        return {}
    sens_names = set(sensitive_output_names or set())
    out_copy: dict[str, Any] = {}

    for out_name, out_data in outputs.items():
        name_is_sens = isinstance(out_name, str) and (out_name in sens_names or is_sensitive_key(out_name))
        if isinstance(out_data, dict) and ("value" in out_data or "sensitive" in out_data):
            entry = deepcopy(out_data)
            marked_sens = bool(entry.get("sensitive")) or name_is_sens
            raw_val = entry.get("value")
            if marked_sens:
                entry["sensitive"] = True
                entry["is_set"] = raw_val not in (None, "")
                entry["value"] = REDACTED_VALUE if raw_val not in (None, "") else raw_val
            elif isinstance(raw_val, dict):
                entry["value"] = redact_variables_dict(raw_val, sensitive_top_names=sens_names)
            out_copy[out_name] = entry
        else:
            if name_is_sens:
                out_copy[out_name] = REDACTED_VALUE if out_data not in (None, "") else out_data
            elif isinstance(out_data, dict):
                out_copy[out_name] = redact_variables_dict(out_data, sensitive_top_names=sens_names)
            else:
                out_copy[out_name] = deepcopy(out_data)

    return out_copy


def redact_parsed_state_data(
    state_data: dict[str, Any],
    *,
    sensitive_output_names: set[str] | None = None,
    sensitive_var_names: set[str] | None = None,
) -> dict[str, Any]:
    """Redact both ``resources`` and ``outputs`` of a parsed Terraform state payload."""
    copied = dict(state_data)
    if isinstance(copied.get("resources"), list):
        copied["resources"] = [
            redact_parsed_state_resource(r, sensitive_var_names=sensitive_var_names)
            if isinstance(r, dict)
            else deepcopy(r)
            for r in copied["resources"]
        ]
    if "outputs" in copied:
        copied["outputs"] = redact_parsed_state_outputs(
            copied.get("outputs"),
            sensitive_output_names=sensitive_output_names,
        )
    return copied


_COMMON_NON_SECRET_WORDS: frozenset[str] = frozenset(
    {
        "admin",
        "administrator",
        "root",
        "user",
        "operator",
        "viewer",
        "default",
        "password",
        "secret",
        "token",
        "local",
        "localhost",
        "true",
        "false",
        "null",
        "none",
        "production",
        "staging",
        "development",
        "kubernetes",
        "kube-system",
        "ubuntu",
        "centos",
        "debian",
        "alpine",
        "postgres",
        "postgresql",
        "redis",
        "azure",
        "aws",
        "gcp",
        "ibmcloud",
    }
)

_HEURISTIC_LOG_KEY_PATTERN = (
    r'(?:[a-z0-9_]*?(?:password|passwd|pwd|token|secret|api_key|apikey|access_key|private_key|passphrase|kubeconfig|credential)[a-z0-9_]*)'
)


def _redact_key_assignments_in_text(text: str, key_regex: str, *, ignore_case: bool = False) -> str:
    """Idempotently redact quoted (including internal whitespace) and unquoted ``key = value`` / ``key: value`` spans."""
    flags = re.IGNORECASE if ignore_case else 0
    dq_re = re.compile(rf'({key_regex})(\s*(?:=|:)\s*)"([^"\r\n]*)"', flags=flags)
    sq_re = re.compile(rf"({key_regex})(\s*(?:=|:)\s*)'([^'\r\n]*)'", flags=flags)
    uq_re = re.compile(
        rf'({key_regex})(\s*(?:=|:)\s*)(?!["\'])(\[REDACTED\]|\*\*\*REDACTED\*\*\*|[^\s,;&"\'}}\]]+)',
        flags=flags,
    )

    text = dq_re.sub(
        lambda m: m.group(0) if m.group(3) == "" else f'{m.group(1)}{m.group(2)}"{REDACTED_VALUE}"',
        text,
    )
    text = sq_re.sub(
        lambda m: m.group(0) if m.group(3) == "" else f"{m.group(1)}{m.group(2)}'{REDACTED_VALUE}'",
        text,
    )
    text = uq_re.sub(rf"\1\2{REDACTED_VALUE}", text)
    return text


def _is_safe_secret_literal_for_log_scrub(val: str) -> bool:
    """Return True if *val* is specific/long enough to scrub as a standalone secret without corrupting prose."""
    s = val.strip()
    if len(s) < 8 or s in (REDACTED_VALUE, "***REDACTED***"):
        return False
    if s.lower() in _COMMON_NON_SECRET_WORDS:
        return False
    if s.isdigit():
        return False
    if s.isalpha() and len(s) < 20 and (len(s) < 16 or s.islower() or s.isupper()):
        return False
    return True


def _add_secret_candidate_forms(candidates: set[str], value: Any) -> None:
    """Collect safe string, JSON-leaf, file-line, key/value RHS, and JSON-escaped forms of *value*."""
    if isinstance(value, str):
        s = value.strip()
        if _is_safe_secret_literal_for_log_scrub(s):
            candidates.add(s)
            escaped = json.dumps(s)[1:-1]
            if escaped != s and _is_safe_secret_literal_for_log_scrub(escaped):
                candidates.add(escaped)
        for raw_line in value.splitlines():
            ln = raw_line.strip()
            if not ln or ln.startswith("#") or ln.startswith("-----BEGIN") or ln.startswith("-----END"):
                continue
            if len(ln) >= 12 and _is_safe_secret_literal_for_log_scrub(ln):
                candidates.add(ln)
            kv_match = re.match(r"^[A-Za-z0-9_.\-\"']+\s*(?::|=)\s*(.+)$", ln)
            if kv_match:
                rhs = kv_match.group(1).strip()
                if len(rhs) >= 2 and rhs[0] == rhs[-1] and rhs[0] in ('"', "'"):
                    rhs = rhs[1:-1].strip()
                if _is_safe_secret_literal_for_log_scrub(rhs):
                    candidates.add(rhs)
                    escaped_rhs = json.dumps(rhs)[1:-1]
                    if escaped_rhs != rhs and _is_safe_secret_literal_for_log_scrub(escaped_rhs):
                        candidates.add(escaped_rhs)
    elif isinstance(value, dict):
        serialized = json.dumps(value, sort_keys=True)
        if _is_safe_secret_literal_for_log_scrub(serialized):
            candidates.add(serialized)
        for v in value.values():
            _add_secret_candidate_forms(candidates, v)
    elif isinstance(value, list):
        for item in value:
            _add_secret_candidate_forms(candidates, item)


def _replace_secret_literal_bounded(text: str, secret_str: str) -> str:
    """Replace *secret_str* in *text* honoring identifier boundaries so substrings inside words stay intact."""
    if not secret_str or secret_str not in text:
        return text
    left = r"(?<![A-Za-z0-9_])" if re.match(r"^[A-Za-z0-9_]", secret_str[0]) else ""
    right = r"(?![A-Za-z0-9_])" if re.match(r"^[A-Za-z0-9_]", secret_str[-1]) else ""
    return re.sub(f"{left}{re.escape(secret_str)}{right}", REDACTED_VALUE, text)


def _collect_known_project_secret_values(db: Session, project_id: int) -> list[str]:
    """Collect concrete secret strings (value, JSON-wrapped, file, and template secrets) for log scrubbing."""
    candidates: set[str] = set()
    rows = db.query(ProjectSecret).filter(ProjectSecret.project_id == project_id).all()
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, ProjectSecret):
                continue
            if row.secret_type == "value" and row.value_encrypted:
                try:
                    raw = decrypt_value(row.value_encrypted)
                    if extract_credential_template_ref(raw) is not None:
                        continue
                    dec = decode_secret_value(raw)
                    _add_secret_candidate_forms(candidates, dec)
                except Exception:
                    continue
            elif row.secret_type == "file" and row.file_content_encrypted:
                try:
                    dec_b64 = decrypt_value(row.file_content_encrypted)
                    if dec_b64:
                        raw_bytes = base64.b64decode(dec_b64)
                        file_text = raw_bytes.decode("utf-8", errors="ignore")
                        _add_secret_candidate_forms(candidates, file_text)
                        if len(dec_b64.strip()) >= 16:
                            candidates.add(dec_b64.strip())
                except Exception:
                    continue

    project = db.query(Project).filter(Project.id == project_id).first()
    if project is not None and getattr(project, "credential_template", None) is not None:
        from services.credential_template_service import CredentialTemplateService

        tpl = project.credential_template
        for sf in (
            "ibmcloud_api_key",
            "aws_secret_access_key",
            "aws_session_token",
            "azure_client_secret",
            "gcp_credentials",
        ):
            try:
                val, is_sec = CredentialTemplateService.resolve_source_field(tpl, sf)
                if is_sec:
                    _add_secret_candidate_forms(candidates, val)
            except Exception:
                continue

    # Sort longest-first so superstrings are scrubbed before substrings
    return sorted(candidates, key=len, reverse=True)


def redact_log_text_for_project(
    db: Session | None,
    project_id: int | None,
    text: str | None,
    *,
    include_known_values: bool = True,
    _project_cache: dict[int, tuple[set[str], list[str]]] | None = None,
) -> str | None:
    """Idempotently scrub secret patterns, schema-sensitive assignments, and known project secrets from logs/errors."""
    if not text or not isinstance(text, str):
        return text

    redacted = scrub_secrets(text)
    redacted = _redact_key_assignments_in_text(redacted, _HEURISTIC_LOG_KEY_PATTERN, ignore_case=True)

    if db is not None and isinstance(project_id, int):
        if _project_cache is not None and project_id in _project_cache:
            proj_top, known_vals = _project_cache[project_id]
        else:
            proj_top, _, _ = collect_project_module_schemas(db, project_id)
            known_vals = _collect_known_project_secret_values(db, project_id) if include_known_values else []
            if _project_cache is not None:
                _project_cache[project_id] = (proj_top, known_vals)

        for sname in sorted(proj_top):
            if not sname or not re.match(r"^[A-Za-z0-9_.-]+$", sname):
                continue
            key_expr = rf'(?:""{re.escape(sname)}""|"{re.escape(sname)}"|\'{re.escape(sname)}\'|\b{re.escape(sname)})'
            redacted = _redact_key_assignments_in_text(redacted, key_expr, ignore_case=False)

        if include_known_values:
            for secret_str in known_vals:
                redacted = _replace_secret_literal_bounded(redacted, secret_str)

    return redacted
