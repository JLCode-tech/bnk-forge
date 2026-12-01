"""Deterministic module source-tree digests (GAP E3).

``ModuleSyncService`` records :func:`compute_tree_sha256` for every synced module
directory; execution re-computes it over the materialized source right before a
run and fails closed on drift or tampering (:func:`verify_module_tree`).

The digest covers every regular file (and symlink target) under the module
directory except VCS metadata, keyed by its sorted POSIX relative path, so it is
independent of filesystem ordering, timestamps and permissions.
"""

from __future__ import annotations

import hashlib
import os

_EXCLUDED_DIRS = frozenset({".git"})


class ModuleTreeDigestError(RuntimeError):
    """The materialized module source does not match its recorded catalog digest."""


def compute_tree_sha256(directory: str) -> str:
    entries: list[tuple[str, bytes]] = []
    for root, dirs, files in os.walk(directory):
        dirs[:] = sorted(d for d in dirs if d not in _EXCLUDED_DIRS)
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, directory).replace(os.sep, "/")
            if os.path.islink(full):
                payload = b"symlink:" + os.readlink(full).encode("utf-8")
            else:
                with open(full, "rb") as handle:
                    payload = handle.read()
            entries.append((rel, hashlib.sha256(payload).digest()))
    digest = hashlib.sha256()
    for rel, file_hash in sorted(entries):
        digest.update(rel.encode("utf-8") + b"\0" + file_hash)
    return digest.hexdigest()


def requires_tree_digest(lib_module) -> bool:
    """Hashed (D-033) git-catalog rows must carry a tree digest; legacy rows may not."""
    return bool(
        getattr(lib_module, "content_sha256", None)
        and getattr(lib_module, "module_source_id", None)
        and getattr(lib_module, "module_source_kind", None) == "git_catalog"
        and not str(getattr(lib_module, "git_source", "") or "").startswith("builtin://")
    )


def verify_module_tree(lib_module, source_dir: str) -> None:
    """Fail closed unless ``source_dir`` matches the row's recorded tree digest."""
    if lib_module is None:
        return
    expected = getattr(lib_module, "tree_sha256", None)
    label = f"{getattr(lib_module, 'path', None) or getattr(lib_module, 'name', '?')}@{getattr(lib_module, 'version', None)}"
    if not expected:
        if requires_tree_digest(lib_module):
            raise ModuleTreeDigestError(
                f"Module {label} has hashed catalog provenance but no recorded source tree digest; "
                "re-sync its module source before deploying."
            )
        return
    actual = compute_tree_sha256(source_dir)
    if actual != expected:
        raise ModuleTreeDigestError(
            f"Module {label} source tree digest mismatch (expected sha256:{expected[:12]}…, "
            f"got sha256:{actual[:12]}…); refusing to execute drifted or tampered module source."
        )
