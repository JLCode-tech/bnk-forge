"""Resolve-once BNK release lock service (Package C / GAP C2, ADR-478, ADR-494)."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from core.errors import BadRequestError, NotFoundError
from models import BlueprintRelease, BnkDeployableRelease, KubernetesCluster, ProjectModule, StackInstance
from models.enums import ModuleStatus
from services.bare_metal.release_source_oci import _SEMVER_TAG_RE, _tag_sort_key
from services.bnk_compatibility_service import BnkCompatibilityService
from utils.catalog_lifecycle import inactive_deployable_reason, inactive_stack_reason
from utils.release_identity import release_line

logger = logging.getLogger(__name__)

LOCK_INPUT_KEYS: frozenset[str] = frozenset(
    {
        "locked_resolved_tag",
        "locked_manifest_digest",
        "locked_archive_sha256",
        "release_refresh_revision",
        "release_lock_revision",
        "resolved_bnk_tag",
        "manifest_digest",
    }
)

_FLOATING_SELECTORS: frozenset[str] = frozenset({"latest", "auto", "default"})
_MINOR_SELECTOR_RE = re.compile(r"^(?:release/)?v?(\d+\.\d+)(?:\.x)?$", re.IGNORECASE)
_PATCH_SELECTOR_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
_CONCRETE_MANIFEST_VER_RE = re.compile(r"^v?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?$")
_LOCK_REV_GEN_RE = re.compile(r"^rlock-(\d+)-")


class ReleaseLockConflictError(BadRequestError):
    """Raised when post-apply module outputs contradict a frozen StackInstance release lock."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="RELEASE_LOCK_CONTRADICTION")


def unwrap_output_value(raw: Any) -> Any:
    """Unwrap OpenTofu {'value': ..., 'type': ...} output envelopes when present."""
    if isinstance(raw, dict) and "value" in raw and set(raw.keys()) <= {"value", "type", "sensitive"}:
        return raw["value"]
    return raw


def is_ehf_version(version: str | None) -> bool:
    return bool(version and "-ehf-" in str(version).lower())


def is_prerelease_version(version: str | None) -> bool:
    if not version:
        return False
    cleaned = str(version).strip()
    if not cleaned or cleaned.lower() in _FLOATING_SELECTORS:
        return False
    if _MINOR_SELECTOR_RE.match(cleaned) or _PATCH_SELECTOR_RE.match(cleaned):
        return False
    if is_ehf_version(cleaned):
        return False
    return _SEMVER_TAG_RE.match(cleaned) is None


def is_unpinned_track_selector(selector: str | None) -> bool:
    if not selector:
        return False
    cleaned = str(selector).strip()
    return cleaned.lower() in _FLOATING_SELECTORS or bool(_MINOR_SELECTOR_RE.match(cleaned))


def is_concrete_build_tag(selector: str | None) -> bool:
    if not selector:
        return False
    cleaned = str(selector).strip()
    return (
        "-" in cleaned
        and _SEMVER_TAG_RE.match(cleaned) is not None
        and not re.match(r"^v?\d+\.\d+\.\d+-ehf-\d+$", cleaned, re.IGNORECASE)
    )


def is_concrete_manifest_version(selector: str | None) -> bool:
    """Return True when selector has at least X.Y.Z semver (optionally with build/tag suffix)."""
    if not selector:
        return False
    cleaned = str(selector).strip()
    if not cleaned or cleaned.lower() in _FLOATING_SELECTORS or _MINOR_SELECTOR_RE.match(cleaned):
        return False
    return _CONCRETE_MANIFEST_VER_RE.match(cleaned) is not None


def compute_canonical_bom_sha256(bom: dict[str, Any] | str | None) -> str | None:
    """Compute canonical SHA-256 over a release BOM dict (excluding transport metadata)."""
    parsed: Any = bom
    if isinstance(bom, str):
        raw = bom.strip()
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except Exception:
            return hashlib.sha256(raw.encode("utf-8")).hexdigest()
    if not isinstance(parsed, dict):
        return None
    cleaned = {str(k): parsed[k] for k in parsed if str(k) != "oci_manifest_digest"}
    if not cleaned:
        return None
    canonical = json.dumps(cleaned, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_release_lock_revision(
    *,
    deployable_release_id: int | None,
    resolved_tag: str | None,
    manifest_digest: str | None,
    archive_sha256: str | None = None,
    bom_sha256: str | None = None,
    generation: int = 1,
) -> str:
    payload = json.dumps(
        {
            "gen": int(generation),
            "release_id": deployable_release_id,
            "tag": (resolved_tag or "").strip(),
            "digest": (manifest_digest or "").strip().lower(),
            "archive": (archive_sha256 or "").strip().lower(),
            "bom": (bom_sha256 or "").strip().lower(),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"rlock-{int(generation)}-{digest}"


def _next_lock_generation(stack: StackInstance) -> int:
    summary = stack.verification_summary if isinstance(stack.verification_summary, dict) else {}
    prior_gen = summary.get("release_lock_generation")
    if isinstance(prior_gen, int) and prior_gen >= 1:
        return prior_gen + 1
    if isinstance(stack.release_lock_revision, str):
        match = _LOCK_REV_GEN_RE.match(stack.release_lock_revision)
        if match:
            return int(match.group(1)) + 1
        return 2
    return 1


def _release_sort_key(row: BnkDeployableRelease) -> tuple:
    mv = (row.bnk_manifest_version or "").strip()
    has_build = int("-" in mv and not re.match(r"^v?\d+\.\d+\.\d+-ehf-\d+$", mv, re.IGNORECASE))
    return (_tag_sort_key(mv), has_build, int(row.id or 0))


def resolve_deployable_release(
    db: Session,
    *,
    selector: str | None = None,
    deployable_release_id: int | None = None,
    strict: bool = False,
    allow_inactive_lifecycle: bool = False,
) -> BnkDeployableRelease | None:
    """Resolve a selector or explicit ID against active BnkDeployableRelease rows."""
    if deployable_release_id is not None:
        rel = db.get(BnkDeployableRelease, deployable_release_id)
        if rel is None:
            if strict:
                raise NotFoundError("bnk_deployable_release", deployable_release_id)
            return None
        if not allow_inactive_lifecycle:
            reason = inactive_deployable_reason(rel)
            if reason:
                if strict:
                    raise BadRequestError(reason, code="STACK_DEPLOY_ERROR")
                return None
        return rel

    sel = (selector or "").strip()
    if not sel:
        if strict:
            raise BadRequestError("A BNK release selector or deployable_release_id is required")
        return None

    eligible = [
        r
        for r in db.query(BnkDeployableRelease).filter(BnkDeployableRelease.is_active.is_(True)).all()
        if inactive_deployable_reason(r) is None
    ]
    if not eligible:
        if strict:
            raise NotFoundError("bnk_deployable_release", sel)
        return None

    # 1. Explicit row name match (e.g. "bnk-2.4.3-3.3175.0-0.0.671" or "bnk-2.4.3")
    if sel.lower().startswith("bnk-"):
        stripped_sel = sel[4:]
        if is_concrete_build_tag(stripped_sel) or is_ehf_version(stripped_sel) or is_prerelease_version(stripped_sel):
            by_name = [r for r in eligible if (r.name or "").lower() == sel.lower()]
            if by_name:
                return max(by_name, key=_release_sort_key)
        sel = stripped_sel

    # 2. Explicit EHF selector (e.g. "2.3.0-ehf-2" or concrete EHF build tag)
    if is_ehf_version(sel):
        sel_clean = sel.lstrip("v")
        exact_ehf = [r for r in eligible if (r.bnk_manifest_version or "").lstrip("v").lower() == sel_clean.lower()]
        if exact_ehf and sel_clean.lower() != release_line(sel_clean).lower():
            return max(exact_ehf, key=_release_sort_key)
        target_line = release_line(sel_clean).lower()
        ehf_candidates = [
            r
            for r in eligible
            if is_ehf_version(r.bnk_manifest_version) and release_line(r.bnk_manifest_version).lower() == target_line
        ]
        if ehf_candidates:
            return max(ehf_candidates, key=_release_sort_key)
        if strict:
            raise NotFoundError("bnk_deployable_release", selector)
        return None

    # 3. Explicit prerelease selector (e.g. "2.5.0-rc1")
    if is_prerelease_version(sel):
        sel_low = sel.lstrip("v").lower()
        pre_candidates = [
            r
            for r in eligible
            if (r.bnk_manifest_version or "").lstrip("v").lower() == sel_low
            or (r.bnk_manifest_version or "").lstrip("v").lower().startswith(f"{sel_low}-")
        ]
        if pre_candidates:
            return max(pre_candidates, key=_release_sort_key)
        if strict:
            raise NotFoundError("bnk_deployable_release", selector)
        return None

    # 4. GA non-prerelease / non-EHF pool
    ga_rows = [
        r
        for r in eligible
        if not is_ehf_version(r.bnk_manifest_version) and not is_prerelease_version(r.bnk_manifest_version)
    ]
    if not ga_rows:
        if strict:
            raise NotFoundError("bnk_deployable_release", selector)
        return None

    if sel.lower() in _FLOATING_SELECTORS:
        return max(ga_rows, key=_release_sort_key)

    if is_concrete_build_tag(sel):
        sel_clean = sel.lstrip("v")
        exact = [r for r in ga_rows if (r.bnk_manifest_version or "").lstrip("v") == sel_clean]
        if exact:
            return max(exact, key=_release_sort_key)
        if strict:
            raise NotFoundError("bnk_deployable_release", selector)
        return None

    minor_match = _MINOR_SELECTOR_RE.match(sel)
    if minor_match:
        track = minor_match.group(1)
        candidates = [
            r for r in ga_rows if BnkCompatibilityService.extract_minor_track(r.bnk_manifest_version) == track
        ]
        if candidates:
            return max(candidates, key=_release_sort_key)
        if strict:
            raise NotFoundError("bnk_deployable_release", selector)
        return None

    patch_match = _PATCH_SELECTOR_RE.match(sel)
    if patch_match:
        base_ver = patch_match.group(1)
        candidates = [r for r in ga_rows if release_line(r.bnk_manifest_version) == base_ver]
        if candidates:
            return max(candidates, key=_release_sort_key)

    # Fallback: match by FLO chart version on GA rows (useful for upgrade flows)
    fv = sel.lstrip("v")
    flo_matches = [
        r
        for r in ga_rows
        if (r.flo_version or "").lstrip("v") == fv
        or str((r.components_json or {}).get("charts/f5-lifecycle-operator") or "").lstrip("v") == fv
    ]
    if flo_matches:
        return max(flo_matches, key=_release_sort_key)

    if strict:
        raise NotFoundError("bnk_deployable_release", selector)
    return None


def get_declared_variable_names(lib_module: Any) -> set[str]:
    """Return variable names declared in lib_module.variables_schema."""
    if lib_module is None:
        return set()
    v_schema = getattr(lib_module, "variables_schema", None)
    if isinstance(v_schema, list):
        return {
            str(item["name"])
            for item in v_schema
            if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]
        }
    if isinstance(v_schema, dict):
        props = v_schema.get("properties")
        if isinstance(props, dict):
            return {str(k) for k in props if isinstance(k, str)}
        return {str(k) for k in v_schema if isinstance(k, str)}
    if v_schema is None and (getattr(lib_module, "module_source_kind", None) or "").strip().lower() == "artifact":
        manifest = getattr(lib_module, "pack_manifest", None)
        if isinstance(manifest, dict):
            inputs = manifest.get("inputs")
            if isinstance(inputs, list):
                return {str(d["name"]) for d in inputs if isinstance(d, dict) and isinstance(d.get("name"), str)}
            if isinstance(inputs, dict):
                names: set[str] = set()
                for grp in inputs.values():
                    if isinstance(grp, list):
                        names.update(str(d["name"]) for d in grp if isinstance(d, dict) and isinstance(d.get("name"), str))
                return names
    return set()


def _extract_selector_from_dict(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    direct = data.get("bnk_manifest_version")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    for val in data.values():
        if isinstance(val, dict):
            nested = val.get("bnk_manifest_version")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return None


def extract_stack_bnk_selector(db: Session, stack: StackInstance) -> str | None:
    """Inspect stack/module/project/blueprint/template metadata for a BNK release selector."""
    from_vars = _extract_selector_from_dict(stack.variables)
    if from_vars:
        return from_vars

    modules = list(stack.modules or [])
    if not modules and stack.id is not None:
        modules = db.query(ProjectModule).filter(ProjectModule.stack_instance_id == stack.id).all()

    for pm in modules:
        for src in (pm.variable_overrides, pm.variables):
            val = _extract_selector_from_dict(src)
            if val:
                return val

    project = stack.project
    if project is not None and isinstance(project.project_variables, dict):
        vdefs = project.project_variables.get("variable_defaults")
        val = _extract_selector_from_dict(vdefs if isinstance(vdefs, dict) else project.project_variables)
        if val:
            return val

    if stack.blueprint_release_id is not None:
        bp_rel = db.get(BlueprintRelease, stack.blueprint_release_id)
        manifest = (bp_rel.manifest or {}) if bp_rel is not None else {}
        if isinstance(manifest, dict):
            inputs = manifest.get("inputs")
            input_items: list[dict[str, Any]] = []
            if isinstance(inputs, list):
                input_items = [i for i in inputs if isinstance(i, dict)]
            elif isinstance(inputs, dict):
                for grp in ("required", "optional"):
                    input_items.extend(i for i in (inputs.get(grp) or []) if isinstance(i, dict))
            for inp in input_items:
                if inp.get("name") == "bnk_manifest_version" and isinstance(inp.get("default"), str) and inp["default"].strip():
                    return inp["default"].strip()
            for mdef in manifest.get("modules") or []:
                if isinstance(mdef, dict):
                    mval = _extract_selector_from_dict(mdef.get("variables"))
                    if mval:
                        return mval
            has_bnk_lock_consumer = any(
                bool(get_declared_variable_names(pm.library_module) & (LOCK_INPUT_KEYS | {"bnk_manifest_version"}))
                for pm in modules
            )
            if has_bnk_lock_consumer and isinstance(manifest.get("bnk_version"), str) and manifest["bnk_version"].strip():
                return manifest["bnk_version"].strip()

    if stack.template is not None:
        for mdef in stack.template.modules or []:
            if isinstance(mdef, dict):
                mval = _extract_selector_from_dict(mdef.get("variables"))
                if mval:
                    return mval
        if isinstance(stack.template.bnk_version, str) and stack.template.bnk_version.strip():
            return stack.template.bnk_version.strip().rstrip("+")

    for pm in modules:
        lib = pm.library_module
        v_schema = getattr(lib, "variables_schema", None) if lib else None
        if isinstance(v_schema, list):
            for entry in v_schema:
                if (
                    isinstance(entry, dict)
                    and entry.get("name") == "bnk_manifest_version"
                    and isinstance(entry.get("default"), str)
                    and entry["default"].strip()
                ):
                    return entry["default"].strip()

    return None


def _is_module_applied(module: ProjectModule) -> bool:
    """Return True only when normalized module status equals 'applied'."""
    raw_status = getattr(module, "status", None)
    if raw_status == ModuleStatus.APPLIED:
        return True
    status_val = raw_status.value if hasattr(raw_status, "value") else raw_status
    return isinstance(status_val, str) and status_val.strip().lower() == ModuleStatus.APPLIED.value


def stamp_linked_cluster_release_on_verified_bnk(
    db: Session,
    stack: StackInstance | None,
    *,
    module: ProjectModule | None = None,
    target_cluster: KubernetesCluster | None = None,
    overwrite: bool = True,
) -> bool:
    """Stamp cluster.deployable_release_id strictly on stack's linked cluster upon verified BNK evidence."""
    if stack is None or stack.deployable_release_id is None:
        return False

    from services.stack_verification_service import (
        classify_stack_module_role,
        resolve_stack_linked_cluster,
    )

    has_verified_evidence = bool(stack.bnk_ready)
    if not has_verified_evidence and module is not None:
        role = classify_stack_module_role(module)
        if role == "cne_install" and _is_module_applied(module):
            has_verified_evidence = True

    if not has_verified_evidence:
        return False

    cluster = target_cluster
    if cluster is not None:
        resolved = resolve_stack_linked_cluster(
            db,
            project_id=stack.project_id,
            stack_id=stack.id,
            stack_variables=stack.variables if isinstance(stack.variables, dict) else None,
        )
        if resolved is not None and resolved.id != cluster.id:
            return False
    else:
        cluster = resolve_stack_linked_cluster(
            db,
            project_id=stack.project_id,
            stack_id=stack.id,
            stack_variables=stack.variables if isinstance(stack.variables, dict) else None,
        )

    if cluster is None:
        return False

    if overwrite or cluster.deployable_release_id is None:
        cluster.deployable_release_id = stack.deployable_release_id
        if isinstance(stack.verification_summary, dict) and "refreshed_against_cluster_release_id" in stack.verification_summary:
            cleaned = dict(stack.verification_summary)
            cleaned.pop("refreshed_against_cluster_release_id", None)
            stack.verification_summary = cleaned
            flag_modified(stack, "verification_summary")
        db.flush()
        return True
    return False


def assert_stack_cluster_release_aligned(db: Session, stack: StackInstance | None) -> None:
    """Fail closed if a stack's frozen release lock mismatches its linked cluster's active release."""
    if stack is None or stack.deployable_release_id is None:
        return

    from services.stack_verification_service import resolve_stack_linked_cluster

    linked_cluster = resolve_stack_linked_cluster(
        db,
        project_id=stack.project_id,
        stack_id=stack.id,
        stack_variables=stack.variables if isinstance(stack.variables, dict) else None,
    )
    if linked_cluster is None or linked_cluster.deployable_release_id is None:
        return
    if linked_cluster.deployable_release_id == stack.deployable_release_id:
        return

    summary = stack.verification_summary if isinstance(stack.verification_summary, dict) else {}
    if summary.get("refreshed_against_cluster_release_id") == linked_cluster.deployable_release_id:
        return

    raise ReleaseLockConflictError(
        f"Stack '{stack.name}' release lock (deployable_release_id={stack.deployable_release_id}, "
        f"tag='{stack.locked_resolved_tag}') mismatches linked cluster '{linked_cluster.name}' "
        f"(deployable_release_id={linked_cluster.deployable_release_id}). "
        "Refresh the stack release lock before deploying or retrying."
    )


def is_stack_locked(stack: StackInstance) -> bool:
    return bool(stack.locked_resolved_tag or stack.deployable_release_id or stack.release_lock_revision)


def _apply_release_to_stack(
    stack: StackInstance,
    rel: BnkDeployableRelease,
    *,
    selector: str | None,
    generation: int = 1,
    is_refresh: bool = False,
) -> None:
    resolved_tag = (rel.bnk_manifest_version or "").strip()
    manifest_digest = rel.oci_manifest_digest
    bom_sha256 = compute_canonical_bom_sha256(rel.components_json)

    stack.deployable_release_id = rel.id
    stack.release_selector = selector or stack.release_selector or resolved_tag
    stack.locked_resolved_tag = resolved_tag
    stack.locked_manifest_digest = manifest_digest
    if is_refresh:
        stack.locked_archive_sha256 = None
    stack.locked_bom_sha256 = bom_sha256
    stack.release_lock_revision = compute_release_lock_revision(
        deployable_release_id=rel.id,
        resolved_tag=resolved_tag,
        manifest_digest=manifest_digest,
        archive_sha256=stack.locked_archive_sha256,
        bom_sha256=bom_sha256,
        generation=generation,
    )
    stack.release_locked_at = datetime.now(UTC)

    summary = dict(stack.verification_summary) if isinstance(stack.verification_summary, dict) else {}
    summary["release_lock_generation"] = generation
    summary["release_lock_revision"] = stack.release_lock_revision
    summary["release_refresh_revision"] = (
        f"rrefresh-{generation}-{stack.release_lock_revision.split('-')[-1]}"
        if is_refresh
        else summary.get("release_refresh_revision") or stack.release_lock_revision
    )
    stack.verification_summary = summary
    flag_modified(stack, "verification_summary")


def ensure_stack_release_lock(
    db: Session,
    stack: StackInstance | None,
    *,
    deployable_release_id: int | None = None,
) -> bool:
    """Resolve-once lock initializer. Reuses existing lock on replay without re-resolving."""
    if stack is None:
        return False

    if deployable_release_id is not None:
        if is_stack_locked(stack):
            if stack.deployable_release_id == deployable_release_id and stack.locked_resolved_tag:
                return False
            refresh_stack_release_lock(db, stack, deployable_release_id=deployable_release_id)
            return True
        rel = resolve_deployable_release(db, deployable_release_id=deployable_release_id, strict=True)
        assert rel is not None
        selector = extract_stack_bnk_selector(db, stack) or rel.bnk_manifest_version
        _apply_release_to_stack(stack, rel, selector=selector, generation=1, is_refresh=False)
        db.flush()
        return True

    if is_stack_locked(stack):
        return False

    selector = stack.release_selector or extract_stack_bnk_selector(db, stack)
    if not selector:
        return False

    stack.release_selector = selector
    rel = resolve_deployable_release(db, selector=selector, strict=False)
    if rel is not None:
        _apply_release_to_stack(stack, rel, selector=selector, generation=1, is_refresh=False)
        db.flush()
        return True

    if is_concrete_build_tag(selector):
        tag = selector.lstrip("v").strip()
        stack.locked_resolved_tag = tag
        stack.release_lock_revision = compute_release_lock_revision(
            deployable_release_id=None,
            resolved_tag=tag,
            manifest_digest=None,
            generation=1,
        )
        stack.release_locked_at = datetime.now(UTC)
        summary = dict(stack.verification_summary) if isinstance(stack.verification_summary, dict) else {}
        summary["release_lock_generation"] = 1
        summary["release_lock_revision"] = stack.release_lock_revision
        summary["release_refresh_revision"] = stack.release_lock_revision
        stack.verification_summary = summary
        flag_modified(stack, "verification_summary")
        db.flush()
        return True

    db.flush()
    return False


def capture_post_apply_lock_outputs(
    db: Session,
    module: ProjectModule,
    outputs: dict[str, Any] | None,
) -> None:
    """Backfill/enrich StackInstance lock from prereq outputs; fail closed on contradiction."""
    if not isinstance(outputs, dict) or not outputs:
        return

    unwrapped = {k: unwrap_output_value(v) for k, v in outputs.items()}
    lock_output_keys = {
        "resolved_tag",
        "manifest_version",
        "manifest_digest",
        "archive_sha256",
        "bom_json",
        "bom_sha256",
        "release_lock_revision",
    }
    if not (set(unwrapped.keys()) & lock_output_keys):
        return

    emitted_tag = str(unwrapped.get("resolved_tag") or "").strip() or None
    raw_mv = str(unwrapped.get("manifest_version") or "").strip() or None
    concrete_mv = raw_mv.lstrip("v") if (raw_mv and is_concrete_manifest_version(raw_mv)) else None
    emitted_digest = str(unwrapped.get("manifest_digest") or "").strip() or None
    emitted_archive = str(unwrapped.get("archive_sha256") or "").strip() or None
    emitted_bom_sha = str(unwrapped.get("bom_sha256") or "").strip() or None
    emitted_bom_json = unwrapped.get("bom_json")
    emitted_lock_rev = str(unwrapped.get("release_lock_revision") or "").strip() or None

    if not emitted_bom_sha and emitted_bom_json is not None:
        emitted_bom_sha = compute_canonical_bom_sha256(emitted_bom_json)

    stack = db.get(StackInstance, module.stack_instance_id) if module.stack_instance_id else None
    matched_rel: BnkDeployableRelease | None = None

    if stack is not None:
        if (
            stack.locked_resolved_tag
            and emitted_tag
            and emitted_tag.lstrip("v") != stack.locked_resolved_tag.lstrip("v")
        ):
            raise ReleaseLockConflictError(
                f"Module '{module.path_in_project}' emitted resolved_tag '{emitted_tag}' "
                f"contradicting frozen locked_resolved_tag '{stack.locked_resolved_tag}'"
            )
        if stack.locked_resolved_tag and concrete_mv:
            locked_clean = stack.locked_resolved_tag.strip().lstrip("v")
            mv_ok = (
                (concrete_mv == locked_clean)
                if "-" in concrete_mv
                else (concrete_mv == locked_clean.split("-", 1)[0])
            )
            if not mv_ok:
                raise ReleaseLockConflictError(
                    f"Module '{module.path_in_project}' emitted manifest_version '{raw_mv}' "
                    f"contradicting frozen locked_resolved_tag '{stack.locked_resolved_tag}'"
                )
        if (
            stack.locked_manifest_digest
            and emitted_digest
            and emitted_digest.lower() != stack.locked_manifest_digest.lower()
        ):
            raise ReleaseLockConflictError(
                f"Module '{module.path_in_project}' emitted manifest_digest '{emitted_digest}' "
                f"contradicting frozen locked_manifest_digest '{stack.locked_manifest_digest}'"
            )

        effective_backfill_tag = emitted_tag or concrete_mv
        changed = False
        if effective_backfill_tag and not stack.locked_resolved_tag:
            stack.locked_resolved_tag = effective_backfill_tag
            changed = True
        if emitted_digest and not stack.locked_manifest_digest:
            stack.locked_manifest_digest = emitted_digest
            changed = True
        if emitted_archive and stack.locked_archive_sha256 != emitted_archive:
            stack.locked_archive_sha256 = emitted_archive
            changed = True
        if emitted_bom_sha and not stack.locked_bom_sha256:
            stack.locked_bom_sha256 = emitted_bom_sha
            changed = True

        lookup_tag = stack.locked_resolved_tag or effective_backfill_tag
        if stack.deployable_release_id is None and lookup_tag:
            matched_rel = resolve_deployable_release(db, selector=lookup_tag, strict=False)
            if matched_rel is not None and (matched_rel.bnk_manifest_version or "").lstrip("v") == lookup_tag.lstrip("v"):
                stack.deployable_release_id = matched_rel.id
                changed = True
            elif matched_rel is not None and release_line(matched_rel.bnk_manifest_version) == release_line(lookup_tag):
                same_line = [
                    r
                    for r in db.query(BnkDeployableRelease).filter(BnkDeployableRelease.is_active.is_(True)).all()
                    if release_line(r.bnk_manifest_version) == release_line(lookup_tag)
                ]
                if len(same_line) == 1:
                    stack.deployable_release_id = same_line[0].id
                    changed = True

        if not stack.release_lock_revision and (stack.locked_resolved_tag or emitted_lock_rev):
            stack.release_lock_revision = emitted_lock_rev or compute_release_lock_revision(
                deployable_release_id=stack.deployable_release_id,
                resolved_tag=stack.locked_resolved_tag,
                manifest_digest=stack.locked_manifest_digest,
                archive_sha256=stack.locked_archive_sha256,
                bom_sha256=stack.locked_bom_sha256,
                generation=1,
            )
            changed = True

        if changed and stack.release_locked_at is None:
            stack.release_locked_at = datetime.now(UTC)

        if changed:
            summary = dict(stack.verification_summary) if isinstance(stack.verification_summary, dict) else {}
            summary.setdefault("release_lock_generation", 1)
            summary["release_lock_revision"] = stack.release_lock_revision
            summary.setdefault("release_refresh_revision", stack.release_lock_revision)
            stack.verification_summary = summary
            flag_modified(stack, "verification_summary")
            db.flush()

        if stack.deployable_release_id is not None:
            stamp_linked_cluster_release_on_verified_bnk(db, stack, module=module, overwrite=True)


def inject_release_lock_variables(
    db: Session | None,
    module: Any,
    lib_module: Any,
    variables: dict[str, Any],
) -> None:
    """Hydrate frozen StackInstance release-lock inputs strictly for declared schema keys."""
    declared = get_declared_variable_names(lib_module)
    target_keys = declared & LOCK_INPUT_KEYS
    selector_only_override = (
        "bnk_manifest_version" in declared
        and not (declared & {"locked_resolved_tag", "resolved_bnk_tag"})
    )
    if not target_keys and not selector_only_override:
        return

    stack = getattr(module, "stack_instance", None)
    if stack is None and db is not None and getattr(module, "stack_instance_id", None) is not None:
        stack = db.get(StackInstance, module.stack_instance_id)
    if stack is None or not is_stack_locked(stack):
        return

    summary = stack.verification_summary if isinstance(stack.verification_summary, dict) else {}
    refresh_rev = summary.get("release_refresh_revision") or stack.release_lock_revision

    candidates: dict[str, str | None] = {
        "locked_resolved_tag": stack.locked_resolved_tag,
        "locked_manifest_digest": stack.locked_manifest_digest,
        "locked_archive_sha256": stack.locked_archive_sha256,
        "release_refresh_revision": refresh_rev,
        "release_lock_revision": stack.release_lock_revision,
        "resolved_bnk_tag": stack.locked_resolved_tag,
        "manifest_digest": stack.locked_manifest_digest,
    }
    for key in target_keys:
        val = candidates.get(key)
        if isinstance(val, str) and val.strip():
            variables[key] = val

    if selector_only_override and isinstance(stack.locked_resolved_tag, str) and stack.locked_resolved_tag.strip():
        variables["bnk_manifest_version"] = stack.locked_resolved_tag.strip()


def _update_selector_across_stack(
    db: Session,
    stack: StackInstance,
    new_selector: str,
) -> None:
    """Propagate an explicit bnk_manifest_version selector change without touching secrets."""
    stack_vars = dict(stack.variables) if isinstance(stack.variables, dict) else {}
    updated_nested = False
    for k, v in list(stack_vars.items()):
        if isinstance(v, dict) and "bnk_manifest_version" in v:
            nested = dict(v)
            nested["bnk_manifest_version"] = new_selector
            stack_vars[k] = nested
            updated_nested = True
    if "bnk_manifest_version" in stack_vars or not updated_nested:
        stack_vars["bnk_manifest_version"] = new_selector
    stack.variables = stack_vars
    flag_modified(stack, "variables")

    if stack.project is not None and isinstance(stack.project.project_variables, dict):
        pvars = dict(stack.project.project_variables)
        if isinstance(pvars.get("variable_defaults"), dict):
            vdefs = dict(pvars["variable_defaults"])
            vdefs["bnk_manifest_version"] = new_selector
            pvars["variable_defaults"] = vdefs
        elif "bnk_manifest_version" in pvars:
            pvars["bnk_manifest_version"] = new_selector
        stack.project.project_variables = pvars
        flag_modified(stack.project, "project_variables")

    for pm in stack.modules or []:
        if isinstance(pm.variable_overrides, dict) and "bnk_manifest_version" in pm.variable_overrides:
            ov = dict(pm.variable_overrides)
            ov["bnk_manifest_version"] = new_selector
            pm.variable_overrides = ov
            flag_modified(pm, "variable_overrides")


def refresh_stack_release_lock(
    db: Session,
    stack: StackInstance,
    *,
    bnk_manifest_version: str | None = None,
    deployable_release_id: int | None = None,
    allow_inactive_lifecycle: bool = False,
) -> StackInstance:
    """Explicitly re-resolve and update a stack's release lock, resetting downstream gates."""
    if not allow_inactive_lifecycle:
        inactive_reason = inactive_stack_reason(db, stack, deployable_release_id)
        if inactive_reason:
            raise BadRequestError(inactive_reason, code="STACK_DEPLOY_ERROR")

    effective_selector = (
        bnk_manifest_version.strip()
        if isinstance(bnk_manifest_version, str) and bnk_manifest_version.strip()
        else None
    )
    if deployable_release_id is not None:
        rel = resolve_deployable_release(
            db,
            deployable_release_id=deployable_release_id,
            strict=True,
            allow_inactive_lifecycle=allow_inactive_lifecycle,
        )
    else:
        query_selector = effective_selector or stack.release_selector or extract_stack_bnk_selector(db, stack)
        rel = resolve_deployable_release(db, selector=query_selector, strict=True)
    assert rel is not None

    next_selector = effective_selector or stack.release_selector or rel.bnk_manifest_version
    if effective_selector:
        _update_selector_across_stack(db, stack, effective_selector)
    elif deployable_release_id is not None and stack.release_selector:
        existing_sel = stack.release_selector.strip()
        minor_match = _MINOR_SELECTOR_RE.match(existing_sel)
        if minor_match and BnkCompatibilityService.extract_minor_track(rel.bnk_manifest_version) != minor_match.group(1):
            next_selector = rel.bnk_manifest_version
            _update_selector_across_stack(db, stack, rel.bnk_manifest_version)
        elif not is_unpinned_track_selector(existing_sel) and existing_sel.lstrip("v") != (rel.bnk_manifest_version or "").lstrip("v"):
            next_selector = rel.bnk_manifest_version
            _update_selector_across_stack(db, stack, rel.bnk_manifest_version)

    next_gen = _next_lock_generation(stack)
    _apply_release_to_stack(
        stack,
        rel,
        selector=next_selector,
        generation=next_gen,
        is_refresh=True,
    )

    from services.stack_verification_service import (
        classify_stack_module_role,
        invalidate_stack_verification_for_lock_refresh,
        resolve_stack_linked_cluster,
    )

    linked_cluster = resolve_stack_linked_cluster(
        db,
        project_id=stack.project_id,
        stack_id=stack.id,
        stack_variables=stack.variables if isinstance(stack.variables, dict) else None,
    )
    summary = dict(stack.verification_summary) if isinstance(stack.verification_summary, dict) else {}
    if (
        linked_cluster is not None
        and linked_cluster.deployable_release_id is not None
        and linked_cluster.deployable_release_id != rel.id
    ):
        summary["refreshed_against_cluster_release_id"] = linked_cluster.deployable_release_id
    else:
        summary.pop("refreshed_against_cluster_release_id", None)
    stack.verification_summary = summary
    flag_modified(stack, "verification_summary")

    # Reset gate modules from applied -> initialized so subsequent deploy re-executes
    # all readiness/license/traffic gates, while applied infra/release modules re-run
    # via vars_changed() on the updated lock inputs.
    for pm in stack.modules or []:
        if not pm.enabled:
            continue
        role = classify_stack_module_role(pm)
        if role in {"ready_gate", "license_gate", "traffic_gate"} and pm.status in (
            ModuleStatus.APPLIED,
            ModuleStatus.APPLY_FAILED,
            ModuleStatus.PLAN_FAILED,
        ):
            pm.status = ModuleStatus.INITIALIZED
            pm.outputs = None
            pm.deployment_error = None

    invalidate_stack_verification_for_lock_refresh(db, stack)
    db.flush()
    return stack


def sync_linked_stacks_for_cluster_upgrade(
    db: Session | None,
    cluster_id: int | None,
    *,
    phase: str,
    target_release_id: int | None = None,
) -> None:
    """Synchronize linked StackInstances when a cluster BNK upgrade starts or completes."""
    if not isinstance(db, Session) or not isinstance(cluster_id, int):
        return
    cluster = db.get(KubernetesCluster, cluster_id)
    if cluster is None:
        return

    from services.stack_verification_service import (
        find_stacks_linked_to_cluster,
        invalidate_stack_verification_for_config_change,
    )

    linked_stacks = find_stacks_linked_to_cluster(db, cluster)
    if not linked_stacks:
        return

    if phase == "start":
        for stack in linked_stacks:
            invalidate_stack_verification_for_config_change(db, stack)
        db.flush()
        return

    if phase in {"completed", "complete"} and target_release_id is not None:
        for stack in linked_stacks:
            refresh_stack_release_lock(
                db,
                stack,
                deployable_release_id=int(target_release_id),
                allow_inactive_lifecycle=True,
            )
        db.flush()
