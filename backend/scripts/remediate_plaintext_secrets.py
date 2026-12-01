"""Idempotent audit and remediation helper for plaintext secrets across DB surfaces.

Scans:
  - ``Project.project_variables``
  - ``ProjectModule.variable_overrides`` & ``ProjectModule.variables``
  - ``StackInstance.variables`` & ``StackInstance.error_message``
  - ``ConfigSnapshot.config_data`` (inputs & ``outputs_metadata``-sensitive outputs)
  - ``StackTemplate.modules`` & ``StackTemplate.variable_templates`` (referenced & unreferenced)
  - Historical logs/errors (``Deployment.stdout`` / ``stderr``, ``DeploymentLog.message``,
    ``Task.logs`` / ``error``, ``ProjectModule.deployment_error``)

Safety guarantees:
  - Defaults to ``--dry-run`` (read-only; emits table/record/key metadata only, never values).
  - Conflict-safe (``--resolve-conflicts={keep-encrypted,quarantine,prefer-json}``, default
    ``keep-encrypted``): never silently overwrites rotated ``ProjectSecret`` values, never
    reactivates deactivated/deleted secrets, and never replaces ``file`` secrets with ``value`` rows.
  - Strictly idempotent: running ``--apply`` repeatedly produces zero duplicate rows and zero
    residual findings on subsequent ``--dry-run`` checks.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.attributes import flag_modified

from core.encryption import decrypt_value
from models import (
    ConfigSnapshot,
    Deployment,
    DeploymentLog,
    Project,
    ProjectModule,
    ProjectSecret,
    StackInstance,
    StackTemplate,
    Task,
)
from services.secret_containment import (
    REDACTED_VALUE,
    TEMPLATE_REF_SECRET_TYPE,
    _is_ignorable_secret_placeholder,
    _is_secret_row_resolvable,
    _looks_like_module_scoped_map,
    _project_global_secret_matches,
    build_scoped_secret_identity,
    collect_catalog_module_sensitivity,
    collect_module_effective_sensitivity,
    collect_project_module_schemas,
    collect_sensitive_schema_info,
    decode_secret_value,
    extract_and_persist_secrets,
    path_matches_sensitive_nested,
    redact_log_text_for_project,
    redact_snapshot_config_data,
    upsert_encrypted_project_secret,
)
from utils.security import is_sensitive_key

logger = logging.getLogger(__name__)

VALID_CONFLICT_POLICIES = ("keep-encrypted", "quarantine", "prefer-json")


def _classify_existing_secret_conflict(
    db: Session,
    existing: ProjectSecret,
    candidate_val: Any,
) -> str | None:
    """Return ``None`` if *existing* is a proven copy of *candidate_val*, else a safe conflict code."""
    if not existing.is_active:
        return "inactive_secret"
    if existing.secret_type == TEMPLATE_REF_SECRET_TYPE:
        if _is_secret_row_resolvable(db, existing):
            return "credential_template_ref"
        return "undecryptable_existing_secret"
    if existing.secret_type != "value":
        return "secret_type_mismatch"
    if not existing.value_encrypted:
        return "empty_existing_ciphertext"
    try:
        raw_dec = decrypt_value(existing.value_encrypted)
        current_val = decode_secret_value(raw_dec)
        if current_val == candidate_val:
            return None
        if current_val is None or (isinstance(current_val, str) and not current_val.strip()):
            return "empty_existing_ciphertext"
        return "value_mismatch"
    except Exception:
        return "undecryptable_existing_secret"


def _remediate_json_mapping(
    db: Session,
    *,
    project_id: int,
    table_name: str,
    record_id: int,
    column_name: str,
    variables: dict[str, Any],
    module_scope: str | None = None,
    sensitive_top_names: set[str] | None = None,
    sensitive_nested_paths: set[tuple[str, ...]] | None = None,
    module_schemas_by_path: dict[str, tuple[set[str], set[tuple[str, ...]]]] | None = None,
    dedupe_against_project_global: bool = False,
    persist: bool = False,
    resolve_conflicts: str = "keep-encrypted",
    conflicts_out: list[dict[str, Any]],
) -> tuple[dict[str, Any], set[str], int]:
    """Conflict-aware extraction & scrubbing for a single JSON column mapping.

    Returns ``(sanitized_dict, touched_secret_names, migrated_count)``.
    """
    top_sensitive = set(sensitive_top_names or set())
    nested_sensitive = set(sensitive_nested_paths or set())
    known_module_paths = set((module_schemas_by_path or {}).keys())
    touched_names: set[str] = set()
    migrated_count = 0

    def _handle_leaf(
        cur_path: tuple[str, ...],
        val: Any,
        active_scope: str | None,
    ) -> tuple[bool, Any]:
        """Return ``(keep_in_json, replacement_val)``."""
        nonlocal migrated_count

        if isinstance(val, str) and val.strip() == REDACTED_VALUE:
            return False, None
        if val is None or (isinstance(val, str) and val.strip() == "") or (isinstance(val, dict) and not val):
            return False, None
        if _is_ignorable_secret_placeholder(val):
            return False, None

        sec_name, target_mod, target_var = build_scoped_secret_identity(
            cur_path, module_scope=active_scope
        )
        existing = (
            db.query(ProjectSecret)
            .filter(
                ProjectSecret.project_id == project_id,
                ProjectSecret.name == sec_name,
            )
            .first()
        )

        if (
            existing is None
            and dedupe_against_project_global
            and active_scope is not None
            and len(cur_path) == 1
            and _project_global_secret_matches(db, project_id, cur_path[0], val)
        ):
            touched_names.add(cur_path[0])
            return False, None

        if existing is None:
            touched_names.add(sec_name)
            migrated_count += 1
            if persist:
                upsert_encrypted_project_secret(
                    db,
                    validate_special_credentials=False,
                    project_id=project_id,
                    name=sec_name,
                    raw_value=val,
                    target_module_path=target_mod,
                    target_variable_name=target_var,
                )
            return False, None

        conflict_code = _classify_existing_secret_conflict(db, existing, val)
        if conflict_code is None:
            # Proven identical copy of active encrypted secret: safe to scrub JSON without touching row
            touched_names.add(sec_name)
            return False, None

        # Conflict detected — record metadata without exposing either value
        touched_names.add(sec_name)
        if resolve_conflicts == "quarantine":
            conflicts_out.append(
                {
                    "table": table_name,
                    "record_id": record_id,
                    "project_id": project_id,
                    "column": column_name,
                    "secret_name": sec_name,
                    "conflict_type": conflict_code,
                    "resolution": "quarantined",
                }
            )
            return True, val

        if (
            resolve_conflicts == "prefer-json"
            and conflict_code in ("value_mismatch", "empty_existing_ciphertext", "undecryptable_existing_secret")
            and existing.is_active
            and existing.secret_type == "value"
        ):
            conflicts_out.append(
                {
                    "table": table_name,
                    "record_id": record_id,
                    "project_id": project_id,
                    "column": column_name,
                    "secret_name": sec_name,
                    "conflict_type": conflict_code,
                    "resolution": "overwritten_from_json",
                }
            )
            migrated_count += 1
            if persist:
                upsert_encrypted_project_secret(
                    db,
                    validate_special_credentials=False,
                    project_id=project_id,
                    name=sec_name,
                    raw_value=val,
                    target_module_path=target_mod,
                    target_variable_name=target_var,
                )
            return False, None

        # Under default "keep-encrypted", scrub JSON ONLY when the existing row is an
        # active, decryptable/resolvable value or template_ref secret. For inactive,
        # undecryptable, empty-ciphertext, or file-type conflicts, quarantine so the
        # effective or only readable copy is NEVER destroyed.
        if conflict_code in ("value_mismatch", "credential_template_ref"):
            conflicts_out.append(
                {
                    "table": table_name,
                    "record_id": record_id,
                    "project_id": project_id,
                    "column": column_name,
                    "secret_name": sec_name,
                    "conflict_type": conflict_code,
                    "resolution": "kept_existing_encrypted_scrubbed_json",
                }
            )
            return False, None

        conflicts_out.append(
            {
                "table": table_name,
                "record_id": record_id,
                "project_id": project_id,
                "column": column_name,
                "secret_name": sec_name,
                "conflict_type": conflict_code,
                "resolution": "quarantined",
            }
        )
        return True, val

    def _walk_list(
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
                cleaned_list.append(_walk_dict(item, elem_path, active_scope, scope_top, scope_nested))
            elif isinstance(item, list):
                cleaned_list.append(_walk_list(item, elem_path, active_scope, scope_top, scope_nested))
            elif path_matches_sensitive_nested(elem_path, scope_nested):
                keep, kept_val = _handle_leaf(elem_path, item, active_scope)
                if keep:
                    cleaned_list.append(kept_val)
            else:
                cleaned_list.append(item)
        return cleaned_list

    def _walk_dict(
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
                cleaned[k] = _walk_dict(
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
                keep, kept_val = _handle_leaf(cur_path, v, active_scope)
                if keep:
                    cleaned[k] = kept_val
                continue

            if isinstance(v, dict):
                if field_is_sensitive:
                    keep, kept_val = _handle_leaf(cur_path, v, active_scope)
                    if keep:
                        cleaned[k] = kept_val
                    continue
                cleaned[k] = _walk_dict(v, cur_path, active_scope, scope_top, scope_nested)
                continue

            if isinstance(v, list):
                if field_is_sensitive:
                    keep, kept_val = _handle_leaf(cur_path, v, active_scope)
                    if keep:
                        cleaned[k] = kept_val
                    continue
                cleaned[k] = _walk_list(v, cur_path, active_scope, scope_top, scope_nested)
                continue

            cleaned[k] = v
        return cleaned

    sanitized = _walk_dict(variables, (), module_scope, top_sensitive, nested_sensitive)
    return sanitized, touched_names, migrated_count


def remediate_plaintext_secrets(
    db: Session,
    *,
    dry_run: bool = True,
    project_id: int | None = None,
    resolve_conflicts: str = "keep-encrypted",
    scrub_logs: bool = True,
    scrub_known_values: bool = False,
) -> dict[str, Any]:
    """Audit (``dry_run=True``) or remediate (``dry_run=False``) plaintext secrets in *db*.

    Never logs or returns secret values — only table/record/column metadata,
    deterministic ``ProjectSecret`` target names, and conflict classifications.
    """
    if resolve_conflicts not in VALID_CONFLICT_POLICIES:
        raise ValueError(f"resolve_conflicts must be one of {VALID_CONFLICT_POLICIES}")

    persist = not dry_run
    proj_query = db.query(Project).order_by(Project.id.asc())
    if project_id is not None:
        proj_query = proj_query.filter(Project.id == project_id)
    projects = proj_query.all()

    findings: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    template_warnings: list[dict[str, Any]] = []
    log_redaction_cache: dict[int, tuple[set[str], list[str]]] = {}
    projects_with_findings: set[int] = set()
    secrets_migrated_count = 0
    columns_scrubbed_count = 0
    referenced_template_ids: set[int] = set()

    for project in projects:
        pid = project.id
        proj_top, proj_nested, mod_schemas = collect_project_module_schemas(db, pid)

        stacks = (
            db.query(StackInstance)
            .filter(StackInstance.project_id == pid)
            .order_by(StackInstance.id.asc())
            .all()
        )
        stack_extra_top: dict[int, set[str]] = {}
        stack_extra_nested: dict[int, set[tuple[str, ...]]] = {}
        for st in stacks:
            if st.template_id is not None:
                referenced_template_ids.add(st.template_id)
            rel = getattr(st, "blueprint_release", None)
            manifest = getattr(rel, "manifest", None) if rel is not None else None
            tpl = getattr(st, "template", None)
            prereqs = getattr(tpl, "prerequisites", None) if tpl is not None else None
            st_top, st_nested = collect_sensitive_schema_info(
                blueprint_manifest=manifest if isinstance(manifest, dict) else None,
                template_prerequisites=prereqs if isinstance(prereqs, list) else None,
            )
            stack_extra_top[st.id] = st_top
            stack_extra_nested[st.id] = st_nested
            proj_top |= st_top
            proj_nested |= st_nested

        # 1. Project.project_variables (process explicit keys before variable_defaults)
        if isinstance(project.project_variables, dict) and project.project_variables:
            pv = dict(project.project_variables)
            pv_names: set[str] = set()
            pv_changed = False

            other_keys = {k: v for k, v in pv.items() if k != "variable_defaults"}
            if other_keys:
                sanitized_other, names_other, mig_other = _remediate_json_mapping(
                    db,
                    project_id=pid,
                    table_name="projects",
                    record_id=pid,
                    column_name="project_variables",
                    variables=other_keys,
                    sensitive_top_names=proj_top,
                    sensitive_nested_paths=proj_nested,
                    module_schemas_by_path=mod_schemas,
                    persist=persist,
                    resolve_conflicts=resolve_conflicts,
                    conflicts_out=conflicts,
                )
                secrets_migrated_count += mig_other
                pv_names |= names_other
                if sanitized_other != other_keys:
                    new_pv: dict[str, Any] = {}
                    if "variable_defaults" in pv:
                        new_pv["variable_defaults"] = pv["variable_defaults"]
                    new_pv.update(sanitized_other)
                    pv = new_pv
                    pv_changed = True

            if isinstance(pv.get("variable_defaults"), dict):
                sanitized_defs, names_defs, mig_defs = _remediate_json_mapping(
                    db,
                    project_id=pid,
                    table_name="projects",
                    record_id=pid,
                    column_name="project_variables",
                    variables=pv["variable_defaults"],
                    sensitive_top_names=proj_top,
                    sensitive_nested_paths=proj_nested,
                    module_schemas_by_path=mod_schemas,
                    persist=persist,
                    resolve_conflicts=resolve_conflicts,
                    conflicts_out=conflicts,
                )
                secrets_migrated_count += mig_defs
                pv_names |= names_defs
                if sanitized_defs != pv["variable_defaults"]:
                    pv["variable_defaults"] = sanitized_defs
                    pv_changed = True

            if pv_changed or pv_names:
                projects_with_findings.add(pid)
                if pv_changed:
                    columns_scrubbed_count += 1
                findings.append(
                    {
                        "table": "projects",
                        "record_id": pid,
                        "project_id": pid,
                        "column": "project_variables",
                        "secret_names": sorted(pv_names),
                    }
                )
                if persist and pv_changed:
                    project.project_variables = pv
                    flag_modified(project, "project_variables")

        # 2. ProjectModule: process higher-precedence variable_overrides BEFORE base variables
        modules = (
            db.query(ProjectModule)
            .filter(ProjectModule.project_id == pid)
            .order_by(ProjectModule.id.asc())
            .all()
        )
        for pm in modules:
            mod_top, mod_nested = collect_module_effective_sensitivity(db, pm)
            effective_top = mod_top | proj_top
            effective_nested = mod_nested | proj_nested

            for col_name in ("variable_overrides", "variables"):
                raw_col = getattr(pm, col_name, None)
                if not isinstance(raw_col, dict) or not raw_col:
                    continue
                sanitized_col, col_names, col_mig = _remediate_json_mapping(
                    db,
                    project_id=pid,
                    table_name="project_modules",
                    record_id=pm.id,
                    column_name=col_name,
                    variables=raw_col,
                    module_scope=pm.path_in_project,
                    sensitive_top_names=effective_top,
                    sensitive_nested_paths=effective_nested,
                    dedupe_against_project_global=True,
                    persist=persist,
                    resolve_conflicts=resolve_conflicts,
                    conflicts_out=conflicts,
                )
                secrets_migrated_count += col_mig
                col_changed = sanitized_col != raw_col
                if col_changed or col_names:
                    projects_with_findings.add(pid)
                    if col_changed:
                        columns_scrubbed_count += 1
                    findings.append(
                        {
                            "table": "project_modules",
                            "record_id": pm.id,
                            "project_id": pid,
                            "column": col_name,
                            "secret_names": sorted(col_names),
                        }
                    )
                    if persist and col_changed:
                        setattr(pm, col_name, sanitized_col)
                        flag_modified(pm, col_name)

        # 3. StackInstance.variables
        for st in stacks:
            if not isinstance(st.variables, dict) or not st.variables:
                continue
            sanitized_st, st_names, st_mig = _remediate_json_mapping(
                db,
                project_id=pid,
                table_name="stack_instances",
                record_id=st.id,
                column_name="variables",
                variables=st.variables,
                sensitive_top_names=proj_top | stack_extra_top.get(st.id, set()),
                sensitive_nested_paths=proj_nested | stack_extra_nested.get(st.id, set()),
                module_schemas_by_path=mod_schemas,
                dedupe_against_project_global=True,
                persist=persist,
                resolve_conflicts=resolve_conflicts,
                conflicts_out=conflicts,
            )
            secrets_migrated_count += st_mig
            st_changed = sanitized_st != st.variables
            if st_changed or st_names:
                projects_with_findings.add(pid)
                if st_changed:
                    columns_scrubbed_count += 1
                findings.append(
                    {
                        "table": "stack_instances",
                        "record_id": st.id,
                        "project_id": pid,
                        "column": "variables",
                        "secret_names": sorted(st_names),
                    }
                )
                if persist and st_changed:
                    st.variables = sanitized_st
                    flag_modified(st, "variables")

        # 4. ConfigSnapshot.config_data (variables + outputs_metadata-sensitive outputs)
        snapshots = (
            db.query(ConfigSnapshot)
            .filter(ConfigSnapshot.project_id == pid)
            .order_by(ConfigSnapshot.id.asc())
            .all()
        )
        for snap in snapshots:
            exp = getattr(snap, "config_data", None)
            if not isinstance(exp, dict):
                continue
            redacted_exp = redact_snapshot_config_data(db, pid, exp)
            if redacted_exp != exp:
                projects_with_findings.add(pid)
                columns_scrubbed_count += 1
                findings.append(
                    {
                        "table": "config_snapshots",
                        "record_id": snap.id,
                        "project_id": pid,
                        "column": "config_data",
                        "secret_names": ["[REDACTED_SNAPSHOT_FIELDS]"],
                    }
                )
                if persist:
                    snap.config_data = redacted_exp
                    flag_modified(snap, "config_data")

        # 5. Historical logs & error columns per project (structured/assignment scrubs by default;
        # raw known-value substitution is opt-in via scrub_known_values=True to prevent oracle/prose mutation)
        if scrub_logs:
            for st in stacks:
                if st.error_message:
                    red_err = redact_log_text_for_project(
                        db,
                        pid,
                        st.error_message,
                        include_known_values=scrub_known_values,
                        _project_cache=log_redaction_cache,
                    )
                    if red_err != st.error_message:
                        projects_with_findings.add(pid)
                        columns_scrubbed_count += 1
                        findings.append(
                            {
                                "table": "stack_instances",
                                "record_id": st.id,
                                "project_id": pid,
                                "column": "error_message",
                                "secret_names": ["[REDACTED_LOG_CONTENT]"],
                            }
                        )
                        if persist:
                            st.error_message = red_err

            mod_ids = [pm.id for pm in modules]
            for pm in modules:
                if pm.deployment_error:
                    red_merr = redact_log_text_for_project(
                        db,
                        pid,
                        pm.deployment_error,
                        include_known_values=scrub_known_values,
                        _project_cache=log_redaction_cache,
                    )
                    if red_merr != pm.deployment_error:
                        projects_with_findings.add(pid)
                        columns_scrubbed_count += 1
                        findings.append(
                            {
                                "table": "project_modules",
                                "record_id": pm.id,
                                "project_id": pid,
                                "column": "deployment_error",
                                "secret_names": ["[REDACTED_LOG_CONTENT]"],
                            }
                        )
                        if persist:
                            pm.deployment_error = red_merr

            if mod_ids:
                deployments = (
                    db.query(Deployment)
                    .filter(Deployment.module_id.in_(mod_ids))
                    .order_by(Deployment.id.asc())
                    .all()
                )
                for dep in deployments:
                    for col in ("stdout", "stderr"):
                        raw_txt = getattr(dep, col, None)
                        if not raw_txt:
                            continue
                        red_txt = redact_log_text_for_project(
                            db,
                            pid,
                            raw_txt,
                            include_known_values=scrub_known_values,
                            _project_cache=log_redaction_cache,
                        )
                        if red_txt != raw_txt:
                            projects_with_findings.add(pid)
                            columns_scrubbed_count += 1
                            findings.append(
                                {
                                    "table": "deployments",
                                    "record_id": dep.id,
                                    "project_id": pid,
                                    "column": col,
                                    "secret_names": ["[REDACTED_LOG_CONTENT]"],
                                }
                            )
                            if persist:
                                setattr(dep, col, red_txt)

                dep_logs = (
                    db.query(DeploymentLog)
                    .filter(DeploymentLog.module_id.in_(mod_ids))
                    .order_by(DeploymentLog.id.asc())
                    .all()
                )
                for dlog in dep_logs:
                    if not dlog.message:
                        continue
                    red_msg = redact_log_text_for_project(
                        db,
                        pid,
                        dlog.message,
                        include_known_values=scrub_known_values,
                        _project_cache=log_redaction_cache,
                    )
                    if red_msg != dlog.message:
                        projects_with_findings.add(pid)
                        columns_scrubbed_count += 1
                        findings.append(
                            {
                                "table": "deployment_logs",
                                "record_id": dlog.id,
                                "project_id": pid,
                                "column": "message",
                                "secret_names": ["[REDACTED_LOG_CONTENT]"],
                            }
                        )
                        if persist:
                            dlog.message = red_msg

            tasks = (
                db.query(Task)
                .filter(Task.project_id == pid)
                .order_by(Task.id.asc())
                .all()
            )
            for t in tasks:
                for col in ("logs", "error"):
                    raw_txt = getattr(t, col, None)
                    if not raw_txt:
                        continue
                    red_txt = redact_log_text_for_project(
                        db,
                        pid,
                        raw_txt,
                        include_known_values=scrub_known_values,
                        _project_cache=log_redaction_cache,
                    )
                    if red_txt != raw_txt:
                        projects_with_findings.add(pid)
                        columns_scrubbed_count += 1
                        findings.append(
                            {
                                "table": "tasks",
                                "record_id": t.id,
                                "project_id": pid,
                                "column": col,
                                "secret_names": ["[REDACTED_LOG_CONTENT]"],
                            }
                        )
                        if persist:
                            setattr(t, col, red_txt)

    # 6. StackTemplate.modules & StackTemplate.variable_templates
    tpl_query = db.query(StackTemplate).order_by(StackTemplate.id.asc())
    if project_id is not None:
        templates = (
            tpl_query.filter(StackTemplate.id.in_(referenced_template_ids)).all()
            if referenced_template_ids
            else []
        )
    else:
        templates = tpl_query.all()

    for tpl in templates:
        prereq_top, prereq_nested = collect_sensitive_schema_info(
            template_prerequisites=tpl.prerequisites if isinstance(tpl.prerequisites, list) else None
        )
        all_tpl_top = set(prereq_top)
        all_tpl_nested = set(prereq_nested)

        if isinstance(tpl.modules, list) and tpl.modules:
            new_tpl_mods: list[Any] = []
            tpl_mod_refs: set[str] = set()
            tpl_mods_changed = False

            for mod_def in tpl.modules:
                if not isinstance(mod_def, dict):
                    new_tpl_mods.append(mod_def)
                    continue
                mod_path = mod_def.get("path") or mod_def.get("module")
                cat_top, cat_nested, _ = collect_catalog_module_sensitivity(
                    db, mod_path if isinstance(mod_path, str) else None
                )
                all_tpl_top |= cat_top
                all_tpl_nested |= cat_nested

                raw_mvars = mod_def.get("variables")
                if isinstance(raw_mvars, dict) and raw_mvars:
                    clean_mvars, mrefs = extract_and_persist_secrets(
                        db,
                        validate_special_credentials=False,
                        project_id=0,
                        variables=raw_mvars,
                        sensitive_top_names=prereq_top | cat_top,
                        sensitive_nested_paths=prereq_nested | cat_nested,
                        persist=False,
                    )
                    if clean_mvars != raw_mvars or mrefs:
                        tpl_mods_changed = True
                        tpl_mod_refs.update(r[2] for r in mrefs)
                        mod_copy = dict(mod_def)
                        mod_copy["variables"] = clean_mvars
                        new_tpl_mods.append(mod_copy)
                        continue
                new_tpl_mods.append(mod_def)

            if tpl_mods_changed:
                if project_id is not None:
                    projects_with_findings.add(project_id)
                columns_scrubbed_count += 1
                stripped_list = sorted(tpl_mod_refs) or ["[REDACTED_TEMPLATE_FIELDS]"]
                findings.append(
                    {
                        "table": "stack_templates",
                        "record_id": tpl.id,
                        "project_id": project_id,
                        "column": "modules",
                        "secret_names": stripped_list,
                    }
                )
                template_warnings.append(
                    {
                        "template_id": tpl.id,
                        "template_slug": getattr(tpl, "slug", None),
                        "column": "modules",
                        "stripped_variable_names": stripped_list,
                        "action_required": (
                            "StackTemplate rows are project-agnostic and cannot store encrypted secrets; "
                            "configure these variables as ProjectSecret or CloudCredentialTemplate on target projects."
                        ),
                    }
                )
                if persist:
                    tpl.modules = new_tpl_mods
                    flag_modified(tpl, "modules")

        if isinstance(tpl.variable_templates, dict) and tpl.variable_templates:
            clean_vt, vt_refs = extract_and_persist_secrets(
                db,
                validate_special_credentials=False,
                project_id=0,
                variables=tpl.variable_templates,
                sensitive_top_names=all_tpl_top,
                sensitive_nested_paths=all_tpl_nested,
                persist=False,
            )
            if clean_vt != tpl.variable_templates or vt_refs:
                if project_id is not None:
                    projects_with_findings.add(project_id)
                columns_scrubbed_count += 1
                vt_stripped = sorted({r[2] for r in vt_refs}) or ["[REDACTED_TEMPLATE_FIELDS]"]
                findings.append(
                    {
                        "table": "stack_templates",
                        "record_id": tpl.id,
                        "project_id": project_id,
                        "column": "variable_templates",
                        "secret_names": vt_stripped,
                    }
                )
                template_warnings.append(
                    {
                        "template_id": tpl.id,
                        "template_slug": getattr(tpl, "slug", None),
                        "column": "variable_templates",
                        "stripped_variable_names": vt_stripped,
                        "action_required": (
                            "StackTemplate rows are project-agnostic and cannot store encrypted secrets; "
                            "configure these variables as ProjectSecret or CloudCredentialTemplate on target projects."
                        ),
                    }
                )
                if persist:
                    tpl.variable_templates = clean_vt
                    flag_modified(tpl, "variable_templates")

    if persist:
        db.commit()

    quarantined_count = sum(1 for c in conflicts if c.get("resolution") == "quarantined")
    return {
        "dry_run": dry_run,
        "projects_scanned": len(projects),
        "templates_scanned": len(templates),
        "projects_with_findings": len(projects_with_findings),
        "secrets_to_migrate" if dry_run else "secrets_migrated": secrets_migrated_count,
        "secrets_migrated_count": secrets_migrated_count,  # stable key for both modes
        "columns_to_scrub" if dry_run else "columns_scrubbed": columns_scrubbed_count,
        "conflicts_detected": len(conflicts),
        "quarantined_conflicts": quarantined_count,
        "conflicts": conflicts,
        "template_defaults_stripped_warnings": template_warnings,
        "findings": findings,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Audit or remediate plaintext secrets across database JSON/log surfaces."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Read-only audit mode (default). Reports key-level findings without mutating DB.",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Execute idempotent backfill into project_secrets and scrub plaintext columns.",
    )
    parser.add_argument(
        "--project-id",
        type=int,
        default=None,
        help="Optional single project ID to audit or remediate.",
    )
    parser.add_argument(
        "--resolve-conflicts",
        choices=VALID_CONFLICT_POLICIES,
        default="keep-encrypted",
        help=(
            "Policy when an existing ProjectSecret conflicts with a legacy JSON value: "
            "'keep-encrypted' (default: preserves active decryptable ProjectSecret and scrubs JSON, "
            "while quarantining inactive/undecryptable/file conflicts without data loss), "
            "'quarantine' (leaves all conflicts untouched for manual review), or "
            "'prefer-json' (overwrites active value secrets with JSON candidate)."
        ),
    )
    parser.add_argument(
        "--no-scrub-logs",
        action="store_true",
        default=False,
        help="Skip scrubbing historical deployment/task log and error columns.",
    )
    parser.add_argument(
        "--scrub-known-values",
        action="store_true",
        default=False,
        help="Opt-in to persist boundary-checked known ProjectSecret value substitutions in historical logs.",
    )
    parser.add_argument(
        "--fail-on-quarantine",
        action="store_true",
        default=False,
        help="Exit non-zero (code 2) if any quarantined conflicts or residual findings remain.",
    )
    parser.add_argument(
        "--database-url",
        type=str,
        default=None,
        help="Optional SQLAlchemy database URL override (defaults to configured SessionLocal).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    dry_run = not args.apply

    if args.database_url:
        engine = create_engine(args.database_url)
        session_factory = sessionmaker(bind=engine)
        session = session_factory()
    else:
        from database import SessionLocal

        session = SessionLocal()

    try:
        summary = remediate_plaintext_secrets(
            session,
            dry_run=dry_run,
            project_id=args.project_id,
            resolve_conflicts=args.resolve_conflicts,
            scrub_logs=not args.no_scrub_logs,
            scrub_known_values=args.scrub_known_values,
        )
        if dry_run:
            session.rollback()
        print(json.dumps(summary, indent=2, sort_keys=True))
        if args.fail_on_quarantine and (
            summary.get("quarantined_conflicts", 0) > 0 or len(summary.get("findings", [])) > 0
        ):
            return 2
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
