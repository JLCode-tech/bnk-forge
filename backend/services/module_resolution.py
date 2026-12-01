"""Canonical resolution of a ModuleLibrary row from a bare `path`.

D-033 defines module identity as ``(module_source_id, path, version)``, but
several surfaces resolve on ``path`` alone -- blueprint pins carry no source, so
they have nothing else to go on. When two sources catalog the same path (a fork
of bnkctl-index registered alongside the original, say), those surfaces have to
break the tie, and they did it *differently*:

    deploy  (stack_deployment_service)  is_latest DESC, last_synced DESC, id DESC
    policy  (project_secrets)           is_latest ASC,  id ASC  -> last wins
    stacks  (stack_service)             is_latest ASC,  id ASC  -> last wins

The map builds omit ``last_synced`` entirely, so with two sources the
secret-policy check and the deploy could pick *different* modules for the same
path -- disagreeing about which schema counts. That is the silent drift D-033
exists to kill (#90 F8).

The ordering lives here once, in both directions, so a `first()` query and a
last-wins map build cannot diverge again. `_MAP_ORDER` is the exact reverse of
`_ROW_ORDER`: iterating in that order leaves the winner last, which is the row
`resolve_module_row` would have returned.
"""

from __future__ import annotations

import json
import logging
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.errors import ConflictError
from models import ModuleLibrary, ModuleSource


def active_module_source():
    return ModuleLibrary.module_source_id.is_(None) | ModuleLibrary.module_source_id.in_(
        select(ModuleSource.id).where(ModuleSource.is_active.is_(True))
    )

logger = logging.getLogger(__name__)


def _row_order() -> list:
    """Winner-first ordering: use with .first()."""
    return [
        ModuleLibrary.is_latest.desc(),
        ModuleLibrary.last_synced.desc().nullslast(),
        ModuleLibrary.id.desc(),
    ]


def _map_order() -> list:
    """Winner-LAST ordering: use when building a {path: row} map by last-wins.

    Must stay the exact reverse of _row_order(); nullslast on DESC becomes
    nullsfirst on ASC.
    """
    return [
        ModuleLibrary.is_latest.asc(),
        ModuleLibrary.last_synced.asc().nullsfirst(),
        ModuleLibrary.id.asc(),
    ]


def warn_on_cross_source_ambiguity(rows: list[ModuleLibrary], path: str) -> None:
    """Log when one path is claimed by more than one module source.

    Blueprint pins carry no source, so this cannot be resolved automatically --
    but it must not stay silent either. Which source wins is decided by sync
    recency and row id, neither of which the blueprint author controls or can
    see, so an operator needs to be told the binding was a coin toss they did
    not know they were flipping.
    """
    source_ids = {r.module_source_id for r in rows if r.module_source_id is not None}
    if len(source_ids) > 1:
        _log_cross_source_ambiguity(path, source_ids)


def _log_cross_source_ambiguity(path: str, source_ids) -> None:
    logger.warning(
        "Cross-source module ambiguity for path %r: matched by %d module sources "
        "(ids %s). Blueprint pins carry no source, so the binding is decided by "
        "is_latest/last_synced/id. Deactivate the duplicate source, or make the "
        "paths distinct, to make this deterministic.",
        path,
        len(set(source_ids)),
        sorted(set(source_ids)),
    )


def resolve_module_row(
    db: Session, module_path: str, *, warn_ambiguous: bool = True
) -> ModuleLibrary | None:
    """Resolve one active ModuleLibrary row for a bare path, canonically."""
    query = db.query(ModuleLibrary).filter(
        ModuleLibrary.path == module_path,
        ModuleLibrary.is_active,
        active_module_source(),
    )
    row = query.order_by(*_row_order()).first()
    if row is None:
        return None
    if warn_ambiguous:
        # Detect ambiguity with a distinct-source-id probe rather than by
        # hydrating every matching row. Under the D-033 multi-version catalog a
        # path can have many active versions, and this sits on the deploy path --
        # the winner is still fetched with LIMIT 1.
        source_ids = [
            sid
            for (sid,) in query.with_entities(ModuleLibrary.module_source_id).distinct().all()
            if sid is not None
        ]
        if len(source_ids) > 1:
            _log_cross_source_ambiguity(module_path, source_ids)
    return row


def resolve_module_rows_by_path(
    db: Session, module_paths: list[str], *, warn_ambiguous: bool = True
) -> dict[str, ModuleLibrary]:
    """Batch-resolve paths to rows, agreeing with resolve_module_row row for row.

    Built last-wins over _map_order() rather than per-path queries, to keep the
    single round trip these call sites rely on to avoid N+1.
    """
    if not module_paths:
        return {}

    rows = (
        db.query(ModuleLibrary)
        .filter(
            ModuleLibrary.path.in_(module_paths),
            ModuleLibrary.is_active,
            active_module_source(),
        )
        .order_by(*_map_order())
        .all()
    )

    if warn_ambiguous:
        by_path: dict[str, list[ModuleLibrary]] = {}
        for row in rows:
            if isinstance(row.path, str):
                by_path.setdefault(row.path, []).append(row)
        for path, path_rows in by_path.items():
            warn_on_cross_source_ambiguity(path_rows, path)

    return {row.path: row for row in rows if isinstance(row.path, str)}


# ---------------------------------------------------------------------------
# GAP E2 (D-033 / #446): source-aware (path, version) resolution
# ---------------------------------------------------------------------------

SHARED_CATALOG_REPO = "bnk-forge-catalog-shared"


def normalize_repo_url(url: str | None) -> str:
    """Credential-free, scheme-free, lowercase ``host/org/repo`` (SSH scp-style included)."""
    u = (url or "").strip().removeprefix("git::")
    u = re.sub(r"^[a-z][a-z0-9+.-]*://", "", u, flags=re.IGNORECASE)
    u = re.sub(r"^[^@/]+@", "", u)  # credentials or ssh user
    u = re.sub(r"^([^/:]+):(?!\d+/)", r"\1/", u)  # scp-style host:org/repo
    return u.rstrip("/").removesuffix(".git").rstrip("/").lower()


def source_key(url: str | None, branch: str | None, git_ref: str | None) -> tuple[str, str]:
    ref = ((git_ref or branch or "main").strip() or "main").removeprefix("refs/heads/").removeprefix("refs/tags/")
    return normalize_repo_url(url), ref


class SourcePriority(list):
    """Flat priority-ordered ModuleSource ids, plus ``groups`` of equal-priority tiers."""

    groups: list[list[int]]


def source_priority_ids(db: Session, blueprint_source=None, module_source_id: int | None = None) -> SourcePriority:
    """Active ModuleSource ids in resolution priority tiers.

    1. the explicit ``module_source_id``;
    2. the ModuleSource(s) linked to ``blueprint_source`` (same normalized url + ref);
    3. canonical shared catalog sources (``bnk-forge-catalog-shared``) tiered by how
       closely they match the blueprint source: same owner+ref, same owner, other.
    Several sources in one tier must agree on verified digests (see select_source_aware).
    """
    sources = db.query(ModuleSource).filter(ModuleSource.is_active.is_(True)).order_by(ModuleSource.id.asc()).all()
    groups: list[list[int]] = [[module_source_id]] if module_source_id is not None else []
    owner = ref = None
    if blueprint_source is not None:
        key = source_key(blueprint_source.url, blueprint_source.branch, blueprint_source.git_ref)
        owner, ref = key[0].rsplit("/", 1)[0], key[1]
        groups.append([s.id for s in sources if source_key(s.url, s.branch, s.git_ref) == key])
    tiers: dict[int, list[int]] = {0: [], 1: [], 2: []}
    for src in sources:
        url, src_ref = source_key(src.url, src.branch, src.git_ref)
        if url.endswith("/" + SHARED_CATALOG_REPO):
            same_owner = owner is not None and url.rsplit("/", 1)[0] == owner
            tiers[0 if same_owner and src_ref == ref else 1 if same_owner else 2].append(src.id)
    groups += [tiers[0], tiers[1], tiers[2]]
    result = SourcePriority(dict.fromkeys(i for g in groups for i in g))
    result.groups = [g for g in groups if g]
    return result


def _verified_digest(row: ModuleLibrary) -> tuple | None:
    """Immutable content identity, or None when the row's content is not verifiable."""
    if row.module_source_kind in ("artifact", "registry"):
        key = (row.content_sha256, row.tarball_sha256)
        return key if any(key) else None
    # git_catalog: content_sha256 covers only the pack manifest; the source tree must be hashed too.
    if not (row.content_sha256 and row.tree_sha256):
        return None
    siblings = json.dumps(row.sibling_tree_digests or {}, sort_keys=True)  # PKG-E-R2-05
    return (row.content_sha256, row.tree_sha256, siblings)


def _single_verified(rows: list[ModuleLibrary], label: str) -> ModuleLibrary:
    per_source: dict[int | None, ModuleLibrary] = {}
    for row in rows:
        per_source.setdefault(row.module_source_id, row)
    digests = {_verified_digest(row) for row in per_source.values()}
    if len(per_source) <= 1 or (len(digests) == 1 and None not in digests):
        return rows[0]
    labels = sorted(
        f"{getattr(row.source, 'name', None) or 'unsourced'} (id={row.module_source_id})" for row in per_source.values()
    )
    raise ConflictError(
        "module",
        f"Module {label} is published with divergent or unverified content by multiple active module sources: "
        f"{', '.join(labels)}. Bind an explicit module source or deactivate the duplicate source.",
        details={
            "identity": label,
            "module_source_ids": sorted(sid for sid in per_source if sid is not None),
            "code": "MODULE_SOURCE_AMBIGUOUS",
        },
    )


def select_source_aware(
    candidates: list[ModuleLibrary], label: str, preferred_source_ids: list[int] | tuple[int, ...] = ()
) -> ModuleLibrary | None:
    """Pick one row from winner-first ordered candidates for a single (path|name, version).

    Priority tiers are tried in order; within a tier (and among non-preferred
    sources) several sources are tolerated only when every source's winner has
    an identical *verified* digest, otherwise resolution fails closed instead of
    tie-breaking by id.
    """
    if not candidates:
        return None
    groups = getattr(preferred_source_ids, "groups", None) or [[sid] for sid in preferred_source_ids]
    for group in groups:
        hits = [c for c in candidates if c.module_source_id in group]
        if hits:
            return _single_verified(hits, label)
    return _single_verified(candidates, label)


def resolve_module_by_path_and_version(
    db: Session,
    path: str,
    version: str | None = None,
    *,
    preferred_source_ids: list[int] | tuple[int, ...] = (),
) -> ModuleLibrary | None:
    """Resolve an active ModuleLibrary row for (path, version) source-aware, fail-closed on divergence.

    Unpinned refs compare each source's latest row the same way.
    """
    query = db.query(ModuleLibrary).filter(
        ModuleLibrary.path == path, ModuleLibrary.is_active, active_module_source()
    )
    if version:
        query = query.filter(ModuleLibrary.version == version)
    candidates = query.order_by(*_row_order()).all()
    return select_source_aware(candidates, f"{path}@{version}" if version else path, preferred_source_ids)
