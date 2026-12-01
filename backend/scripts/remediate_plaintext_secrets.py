"""Idempotent audit and remediation helper for plaintext secrets in JSON columns.

Scans ``Project.project_variables``, ``ProjectModule.variables``,
``ProjectModule.variable_overrides``, ``StackInstance.variables``, and
``ConfigSnapshot.config_data`` across schema-declared, blueprint-declared, and
heuristic secret names.

- Defaults to ``--dry-run`` (read-only; emits key-name findings only, never values).
- With ``--apply``, migrates discovered plaintext secrets into encrypted
  ``ProjectSecret`` rows (preserving global, module-scoped, and nested scoping)
  and strips plaintext keys from the JSON columns.
- Strictly idempotent: running ``--apply`` repeatedly produces zero duplicate rows
  and zero residual findings on subsequent ``--dry-run`` checks.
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

from models import ConfigSnapshot, Project, ProjectModule, StackInstance
from services.secret_containment import (
    collect_project_module_schemas,
    collect_sensitive_schema_info,
    extract_and_persist_secrets,
    redact_variables_dict,
)

logger = logging.getLogger(__name__)


def remediate_plaintext_secrets(
    db: Session,
    *,
    dry_run: bool = True,
    project_id: int | None = None,
) -> dict[str, Any]:
    """Audit (``dry_run=True``) or remediate (``dry_run=False``) plaintext secrets in *db*.

    Never logs or returns secret values — only table/record/column metadata and
    deterministic ``ProjectSecret`` target names.
    """
    persist = not dry_run
    proj_query = db.query(Project).order_by(Project.id.asc())
    if project_id is not None:
        proj_query = proj_query.filter(Project.id == project_id)
    projects = proj_query.all()

    findings: list[dict[str, Any]] = []
    projects_with_findings: set[int] = set()
    secrets_migrated_count = 0
    columns_scrubbed_count = 0

    for project in projects:
        pid = project.id
        proj_top, proj_nested, mod_schemas = collect_project_module_schemas(db, pid)

        # Include blueprint/template-declared sensitive inputs from stack instances
        stacks = (
            db.query(StackInstance)
            .filter(StackInstance.project_id == pid)
            .order_by(StackInstance.id.asc())
            .all()
        )
        stack_extra_top: dict[int, set[str]] = {}
        stack_extra_nested: dict[int, set[tuple[str, ...]]] = {}
        for st in stacks:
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

        # 1. Project.project_variables (process first so global secrets exist before deduping modules)
        if isinstance(project.project_variables, dict) and project.project_variables:
            pv = dict(project.project_variables)
            pv_refs: list[tuple[str, str | None, str]] = []
            pv_changed = False

            if isinstance(pv.get("variable_defaults"), dict):
                sanitized_defs, refs_defs = extract_and_persist_secrets(
                    db,
                    project_id=pid,
                    variables=pv["variable_defaults"],
                    sensitive_top_names=proj_top,
                    sensitive_nested_paths=proj_nested,
                    module_schemas_by_path=mod_schemas,
                    persist=persist,
                )
                if sanitized_defs != pv["variable_defaults"] or refs_defs:
                    pv["variable_defaults"] = sanitized_defs
                    pv_refs.extend(refs_defs)
                    pv_changed = True

            other_keys = {k: v for k, v in pv.items() if k != "variable_defaults"}
            if other_keys:
                sanitized_other, refs_other = extract_and_persist_secrets(
                    db,
                    project_id=pid,
                    variables=other_keys,
                    sensitive_top_names=proj_top,
                    sensitive_nested_paths=proj_nested,
                    module_schemas_by_path=mod_schemas,
                    persist=persist,
                )
                if sanitized_other != other_keys or refs_other:
                    new_pv: dict[str, Any] = {}
                    if "variable_defaults" in pv:
                        new_pv["variable_defaults"] = pv["variable_defaults"]
                    new_pv.update(sanitized_other)
                    pv = new_pv
                    pv_refs.extend(refs_other)
                    pv_changed = True

            if pv_changed:
                projects_with_findings.add(pid)
                secrets_migrated_count += len(pv_refs)
                columns_scrubbed_count += 1
                findings.append(
                    {
                        "table": "projects",
                        "record_id": pid,
                        "project_id": pid,
                        "column": "project_variables",
                        "secret_names": sorted({r[0] for r in pv_refs}),
                    }
                )
                if persist:
                    project.project_variables = pv
                    flag_modified(project, "project_variables")

        # 2. StackInstance.variables
        for st in stacks:
            if not isinstance(st.variables, dict) or not st.variables:
                continue
            sanitized_st, st_refs = extract_and_persist_secrets(
                db,
                project_id=pid,
                variables=st.variables,
                sensitive_top_names=proj_top | stack_extra_top.get(st.id, set()),
                sensitive_nested_paths=proj_nested | stack_extra_nested.get(st.id, set()),
                module_schemas_by_path=mod_schemas,
                dedupe_against_project_global=True,
                persist=persist,
            )
            if sanitized_st != st.variables or st_refs:
                projects_with_findings.add(pid)
                secrets_migrated_count += len(st_refs)
                columns_scrubbed_count += 1
                findings.append(
                    {
                        "table": "stack_instances",
                        "record_id": st.id,
                        "project_id": pid,
                        "column": "variables",
                        "secret_names": sorted({r[0] for r in st_refs}),
                    }
                )
                if persist:
                    st.variables = sanitized_st
                    flag_modified(st, "variables")

        # 3. ProjectModule.variables & ProjectModule.variable_overrides
        modules = (
            db.query(ProjectModule)
            .filter(ProjectModule.project_id == pid)
            .order_by(ProjectModule.id.asc())
            .all()
        )
        for pm in modules:
            lib = pm.library_module
            mod_top, mod_nested = collect_sensitive_schema_info(
                variables_schema=lib.variables_schema if lib else None,
                inputs_metadata=lib.inputs_metadata if lib else None,
            )
            effective_top = mod_top | proj_top
            effective_nested = mod_nested | proj_nested

            for col_name in ("variables", "variable_overrides"):
                raw_col = getattr(pm, col_name, None)
                if not isinstance(raw_col, dict) or not raw_col:
                    continue
                sanitized_col, col_refs = extract_and_persist_secrets(
                    db,
                    project_id=pid,
                    variables=raw_col,
                    module_scope=pm.path_in_project,
                    sensitive_top_names=effective_top,
                    sensitive_nested_paths=effective_nested,
                    dedupe_against_project_global=True,
                    persist=persist,
                )
                if sanitized_col != raw_col or col_refs:
                    projects_with_findings.add(pid)
                    secrets_migrated_count += len(col_refs)
                    columns_scrubbed_count += 1
                    findings.append(
                        {
                            "table": "project_modules",
                            "record_id": pm.id,
                            "project_id": pid,
                            "column": col_name,
                            "secret_names": sorted({r[0] for r in col_refs}),
                        }
                    )
                    if persist:
                        setattr(pm, col_name, sanitized_col)
                        flag_modified(pm, col_name)

        # 4. ConfigSnapshot.config_data (scrub any unredacted module variables/outputs)
        snapshots = (
            db.query(ConfigSnapshot)
            .filter(ConfigSnapshot.project_id == pid)
            .order_by(ConfigSnapshot.id.asc())
            .all()
        )
        for snap in snapshots:
            exp = getattr(snap, "config_data", None)
            if not isinstance(exp, dict) or not isinstance(exp.get("module_config"), dict):
                continue
            new_mc: dict[str, Any] = {}
            snap_changed = False
            for mpath, mentry in exp["module_config"].items():
                if not isinstance(mentry, dict):
                    new_mc[mpath] = mentry
                    continue
                m_top, m_nested = mod_schemas.get(mpath, (set(), set()))
                red_vars = redact_variables_dict(
                    mentry.get("variables") if isinstance(mentry.get("variables"), dict) else {},
                    sensitive_top_names=proj_top | m_top,
                    sensitive_nested_paths=proj_nested | m_nested,
                )
                red_outs = redact_variables_dict(
                    mentry.get("outputs") if isinstance(mentry.get("outputs"), dict) else {}
                )
                if red_vars != (mentry.get("variables") or {}) or red_outs != (mentry.get("outputs") or {}):
                    snap_changed = True
                new_mc[mpath] = {**mentry, "variables": red_vars, "outputs": red_outs}

            if snap_changed:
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
                    new_exp = dict(exp)
                    new_exp["module_config"] = new_mc
                    snap.config_data = new_exp
                    flag_modified(snap, "config_data")

    if persist:
        db.commit()

    return {
        "dry_run": dry_run,
        "projects_scanned": len(projects),
        "projects_with_findings": len(projects_with_findings),
        "secrets_to_migrate" if dry_run else "secrets_migrated": secrets_migrated_count,
        "columns_to_scrub" if dry_run else "columns_scrubbed": columns_scrubbed_count,
        "findings": findings,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Audit or remediate plaintext secrets in ordinary JSON database columns."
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
        help="Execute idempotent backfill into project_secrets and scrub JSON columns.",
    )
    parser.add_argument(
        "--project-id",
        type=int,
        default=None,
        help="Optional single project ID to audit or remediate.",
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
        )
        if dry_run:
            session.rollback()
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
