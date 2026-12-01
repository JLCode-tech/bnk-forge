"""Deterministic module source-tree digests (GAP E3).

``ModuleSyncService`` records :func:`compute_tree_sha256` for every synced module
directory (plus :func:`compute_sibling_digests` for ``../sibling`` trees it
references); execution re-verifies the materialized source right before a run
and fails closed on drift, tampering or symlink escapes (:func:`verify_module_tree`,
:func:`sibling_allowed`).

The digest covers every regular file and every file/directory symlink (by its
link target, never dereferenced) under the module directory except VCS
metadata, keyed by sorted POSIX relative path, so it is independent of
filesystem ordering, timestamps and permissions.
"""

from __future__ import annotations

import hashlib
import logging
import os

logger = logging.getLogger(__name__)

_EXCLUDED_DIRS = frozenset({".git"})


class ModuleTreeDigestError(RuntimeError):
    """The materialized module source does not match its recorded catalog digest."""


def _within(path: str, root: str) -> bool:
    return os.path.commonpath([path, root]) == root


def compute_tree_sha256(directory: str) -> str:
    entries: list[tuple[str, bytes]] = []
    for root, dirs, files in os.walk(directory):
        for name in sorted(dirs) + files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, directory).replace(os.sep, "/")
            if os.path.islink(full):
                entries.append((rel, hashlib.sha256(b"symlink:" + os.readlink(full).encode("utf-8")).digest()))
            elif name in files:
                with open(full, "rb") as handle:
                    entries.append((rel, hashlib.sha256(handle.read()).digest()))
        # Symlinked directories are hashed above by target and never descended into.
        dirs[:] = sorted(d for d in dirs if d not in _EXCLUDED_DIRS and not os.path.islink(os.path.join(root, d)))
    digest = hashlib.sha256()
    for rel, file_hash in sorted(entries):
        digest.update(rel.encode("utf-8") + b"\0" + file_hash)
    return digest.hexdigest()


def assert_tree_contained(directory: str, *, repo_root: str | None = None) -> None:
    """Fail closed on any file/dir symlink that is absolute or resolves outside ``directory``.

    PKG-E-R2-02: the module directory itself, and every path segment between
    ``repo_root`` and it, must be a real directory inside ``repo_root`` too.
    """
    if os.path.islink(directory):
        raise ModuleTreeDigestError("Module source directory is a symlink; refusing to execute.")
    if repo_root is not None:
        root_abs, dir_abs = os.path.abspath(repo_root), os.path.abspath(directory)
        if not _within(dir_abs, root_abs):
            raise ModuleTreeDigestError("Module source directory escapes its repository; refusing to execute.")
        current = root_abs
        for part in os.path.relpath(dir_abs, root_abs).split(os.sep):
            current = os.path.join(current, part)
            if part not in ("", ".") and os.path.islink(current):
                raise ModuleTreeDigestError("Module source path crosses a symlink; refusing to execute.")
        if not _within(os.path.realpath(directory), os.path.realpath(repo_root)):
            raise ModuleTreeDigestError("Module source directory resolves outside its repository.")
    root_real = os.path.realpath(directory)
    for root, dirs, files in os.walk(directory):
        for name in dirs + files:
            full = os.path.join(root, name)
            if os.path.islink(full) and (
                os.path.isabs(os.readlink(full)) or not _within(os.path.realpath(full), root_real)
            ):
                rel = os.path.relpath(full, directory)
                raise ModuleTreeDigestError(f"Module source symlink '{rel}' escapes the module tree; refusing to execute.")
        dirs[:] = [d for d in dirs if d not in _EXCLUDED_DIRS]


def requires_tree_digest(lib_module) -> bool:
    """Hashed (D-033) git-catalog rows: the ones a tree digest is recorded/backfilled for."""
    return bool(
        getattr(lib_module, "content_sha256", None)
        and getattr(lib_module, "module_source_id", None)
        and getattr(lib_module, "module_source_kind", None) == "git_catalog"
        and not str(getattr(lib_module, "git_source", "") or "").startswith("builtin://")
    )


def _label(lib_module) -> str:
    return f"{getattr(lib_module, 'path', None) or getattr(lib_module, 'name', '?')}@{getattr(lib_module, 'version', None)}"


def tree_digests(repo_root: str, module_dir: str) -> dict:
    """Contained module tree digest + digests of the ../sibling trees it co-fetches."""
    assert_tree_contained(module_dir, repo_root=repo_root)
    return {
        "tree_sha256": compute_tree_sha256(module_dir),
        "sibling_tree_digests": compute_sibling_digests(repo_root, module_dir) or None,
    }


def verify_module_tree(lib_module, source_dir: str, *, repo_root: str | None = None) -> None:
    """Fail closed unless ``source_dir`` is contained and matches the row's recorded tree digest.

    PKG-E-01: rows migrated by v2_164 carry no digest yet. They are never wedged
    (plan/apply/destroy keep working, symlink containment still enforced); the
    current (``is_latest``) hashed row records its digest on first clean use, a
    historical pinned version stays grandfathered until a sync records it.
    """
    if lib_module is None:
        return
    assert_tree_contained(source_dir, repo_root=repo_root)
    expected = getattr(lib_module, "tree_sha256", None)
    if not expected:
        if requires_tree_digest(lib_module) and getattr(lib_module, "is_latest", False):
            # PKG-E-R2-01: record tree AND sibling digests atomically before any co-fetch.
            for key, digest in tree_digests(repo_root or source_dir, source_dir).items():
                setattr(lib_module, key, digest)
            logger.warning("Backfilled source tree digest for grandfathered module %s", _label(lib_module))
        return
    actual = compute_tree_sha256(source_dir)
    if actual != expected:
        raise ModuleTreeDigestError(
            f"Module {_label(lib_module)} source tree digest mismatch (expected sha256:{expected[:12]}…, "
            f"got sha256:{actual[:12]}…); refusing to execute drifted or tampered module source."
        )


def compute_sibling_digests(repo_root: str, module_dir: str) -> dict[str, str]:
    """Digests of in-repo ``../sibling`` trees a module (transitively) references, keyed by repo path."""
    from services.execution.opentofu_runtime import _scan_relative_module_sources

    root, module_abs = os.path.realpath(repo_root), os.path.realpath(module_dir)
    found: dict[str, str] = {}
    queue, seen = [module_abs], set()
    while queue:
        current = queue.pop()
        if current in seen or not os.path.isdir(current):
            continue
        seen.add(current)
        for rel_source in _scan_relative_module_sources(current):
            target = os.path.realpath(os.path.join(current, rel_source))
            if target == root or not _within(target, root) or _within(module_abs, target) or _within(target, module_abs):
                continue
            if os.path.isdir(target):
                found[os.path.relpath(target, root).replace(os.sep, "/")] = compute_tree_sha256(target)
                queue.append(target)
    return found


def sibling_allowed(lib_module, repo_root: str, sibling_dir: str) -> bool:
    """Co-fetch gate: contained, and verified against the recorded sibling digest when one exists.

    Rows with a recorded tree digest only co-fetch siblings recorded at sync time
    (unrecorded siblings are skipped; a recorded-but-drifted sibling fails closed).
    Legacy rows without any recorded digest keep the pre-v2_164 behaviour.
    """
    assert_tree_contained(sibling_dir, repo_root=repo_root)
    if lib_module is None or not getattr(lib_module, "tree_sha256", None):
        return True
    rel = os.path.relpath(os.path.realpath(sibling_dir), os.path.realpath(repo_root)).replace(os.sep, "/")
    expected = (getattr(lib_module, "sibling_tree_digests", None) or {}).get(rel)
    if expected is None:
        logger.warning("Skipping unverified sibling '%s' for module %s", rel, _label(lib_module))
        return False
    if compute_tree_sha256(sibling_dir) != expected:
        raise ModuleTreeDigestError(f"Sibling '{rel}' of module {_label(lib_module)} drifted from its recorded digest.")
    return True
