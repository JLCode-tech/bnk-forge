"""Startup seeding for the default blueprint catalog source."""

from __future__ import annotations

import logging
import re
import subprocess

from sqlalchemy.orm import Session

from models import BlueprintSource, ModuleSource
from services.defaults_service import get_default, set_default
from services.git_auth_service import GitAuthContext, GitAuthService
from utils.catalog_lifecycle import operator_removed, source_identity

logger = logging.getLogger(__name__)

DEFAULT_CATALOG_BRANCH = "release/2.4"
LEGACY_CATALOG_BRANCHES = {"", "release/2.2", "release/2.4.1"}
_RELEASE_HEAD_RE = re.compile(r"refs/heads/(release/(\d+(?:\.\d+)*))$")

DEFAULT_CATALOG_BLUEPRINT_SOURCES: tuple[dict[str, str], ...] = (
    {
        "name": "bnk-forge-modules-shared",
        "url": "https://github.com/JLCode-tech/bnk-forge-catalog-shared",
        "branch": DEFAULT_CATALOG_BRANCH,
        "git_ref": DEFAULT_CATALOG_BRANCH,
        "description": "Official shared BNK Forge blueprint and module catalog",
    },
    {
        "name": "bnk-forge-modules-aws-eks",
        "url": "https://github.com/JLCode-tech/bnk-forge-catalog-aws-eks.git",
        "branch": DEFAULT_CATALOG_BRANCH,
        "git_ref": DEFAULT_CATALOG_BRANCH,
        "description": "Official AWS EKS + F5 BNK blueprint and module catalog",
    },
)

DEFAULT_CATALOG_MODULE_SOURCES: tuple[dict[str, str], ...] = (
    {
        "name": "bnk-forge-modules-aws-eks modules",
        "url": "https://github.com/JLCode-tech/bnk-forge-catalog-aws-eks.git",
        "branch": DEFAULT_CATALOG_BRANCH,
        "git_ref": DEFAULT_CATALOG_BRANCH,
        "description": "Auto-created from blueprint source 'bnk-forge-modules-aws-eks'",
    },
    {
        "name": "bnk-forge-modules-shared modules",
        "url": "https://github.com/JLCode-tech/bnk-forge-catalog-shared",
        "branch": DEFAULT_CATALOG_BRANCH,
        "git_ref": DEFAULT_CATALOG_BRANCH,
        "description": "Auto-created from blueprint source 'bnk-forge-modules-shared'",
    },
    {
        "name": "official-bnk-forge-modules",
        "url": "https://github.com/JLCode-tech/bnk-forge-modules.git",
        "branch": DEFAULT_CATALOG_BRANCH,
        "git_ref": DEFAULT_CATALOG_BRANCH,
        "description": "Canonical official module catalog source",
    },
)


def _release_branch_sort_key(ver: str) -> tuple[int, int, int, int]:
    """Order `release/2.5` > `release/2.4` > `release/2.4.1` cleanly."""
    parts = [int(p) for p in ver.split(".")]
    major = parts[0] if len(parts) > 0 else 0
    minor = parts[1] if len(parts) > 1 else 0
    patch = parts[2] if len(parts) > 2 else 0
    is_track = 1 if len(parts) <= 2 else 0
    return (major, minor, patch, is_track)


def resolve_latest_release_branch(
    repo_url: str,
    *,
    fallback: str = DEFAULT_CATALOG_BRANCH,
    timeout_seconds: float = 5.0,
    db: Session | None = None,
) -> str:
    """Resolve the newest `release/<minor>` branch via `git ls-remote --heads`."""
    cleanup_env = lambda: None  # noqa: E731
    try:
        auth_ctx = (
            GitAuthService.resolve_for_catalog_git_auth(db, repo_url=repo_url)
            if db is not None
            else GitAuthContext(transport="none", credential_type="none")
        )
        env, cleanup_env = GitAuthService.build_git_environment(auth_ctx)
        safe_url = GitAuthService.strip_url_credentials(repo_url)
        proc = subprocess.run(
            ["git", "ls-remote", "--heads", safe_url, "refs/heads/release/*"],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return fallback
        candidates: list[tuple[tuple[int, int, int, int], str]] = []
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            m = _RELEASE_HEAD_RE.match(parts[1].strip())
            if m:
                candidates.append((_release_branch_sort_key(m.group(2)), m.group(1)))
        if not candidates:
            return fallback
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]
    except Exception as exc:
        logger.debug("Release branch discovery failed for %s (%s); using %s", repo_url, exc, fallback)
        return fallback
    finally:
        cleanup_env()


def _normalize_git_url(url: str | None) -> str:
    return GitAuthService.strip_url_credentials((url or "").strip()).rstrip("/").removesuffix(".git")


def _build_official_blueprint_source_name(repo_name: str) -> str:
    return f"official-{repo_name}-blueprints"


def ensure_default_blueprint_source(db: Session) -> BlueprintSource | None:
    """Create or update the canonical default blueprint source from system defaults."""
    git_url = get_default(db, "blueprint_library.git_url")
    git_ref = get_default(db, "blueprint_library.git_ref") or "main"

    if not git_url:
        logger.info("Default blueprint source not configured; skipping blueprint source seed")
        return None

    clean_url = str(git_url).strip()
    git_ref = git_ref.removeprefix('refs/heads/').removeprefix('refs/tags/')
    repo_name = clean_url.rstrip("/").split("/")[-1]
    if repo_name.endswith(".git"):
        repo_name = repo_name[:-4]

    clean_url = _normalize_git_url(clean_url)
    identity = (clean_url, git_ref)
    if operator_removed(db, "blueprint_source", identity):
        return None
    from utils.catalog_lifecycle import source_identity

    existing = next((row for row in db.query(BlueprintSource).filter(BlueprintSource.source_type == "git").all()
                     if source_identity(row) == identity), None)
    if existing is None:
        existing = next((row for row in db.query(BlueprintSource).filter(BlueprintSource.source_type == 'git').all()
                         if row.name == _build_official_blueprint_source_name(repo_name)
                         and source_identity(row)[0] == clean_url
                         and (row.git_ref or row.branch or '') in LEGACY_CATALOG_BRANCHES), None)
    if existing:
        existing.branch = git_ref
        existing.git_ref = git_ref
        existing.sync_error = None
        db.flush()
        return existing

    base_name = _build_official_blueprint_source_name(repo_name)
    candidate_name = base_name
    suffix = 2
    while db.query(BlueprintSource).filter(BlueprintSource.name == candidate_name).first() is not None:
        candidate_name = f"{base_name}-{suffix}"
        suffix += 1

    source = BlueprintSource(
        name=candidate_name,
        source_type="git",
        url=clean_url,
        branch=git_ref,
        git_ref=git_ref,
        sync_status="pending",
        sync_error=None,
        is_active=True,
        description="Canonical official blueprint catalog source",
    )
    db.add(source)
    db.flush()
    return source


def is_default_blueprint_source(source: BlueprintSource, db: Session) -> bool:
    """Whether the given source matches the configured canonical default blueprint source."""
    git_url = get_default(db, "blueprint_library.git_url")
    git_ref = get_default(db, "blueprint_library.git_ref") or "main"
    if not git_url:
        return False

    return (
        source.source_type == "git"
        and _normalize_git_url(source.url) == _normalize_git_url(str(git_url))
        and (source.git_ref or source.branch or "main").removeprefix('refs/heads/').removeprefix('refs/tags/')
        == git_ref.removeprefix('refs/heads/').removeprefix('refs/tags/')
    )


def set_default_blueprint_source(source: BlueprintSource, db: Session) -> None:
    """Point system defaults at the selected blueprint source."""
    if source.source_type != "git":
        raise ValueError("Only git blueprint sources can be configured as default")

    git_ref = source.git_ref or source.branch or "main"
    set_default(db, "blueprint_library.git_url", source.url)
    set_default(db, "blueprint_library.git_ref", git_ref)


def ensure_default_catalog_blueprint_sources(db: Session) -> list[BlueprintSource]:
    """Ensure the canonical default external Blueprint Catalog sources exist."""
    existing_sources = (
        db.query(BlueprintSource)
        .filter(BlueprintSource.source_type == "git")
        .order_by(BlueprintSource.id.asc())
        .all()
    )
    active_sources: list[BlueprintSource] = []

    for spec in DEFAULT_CATALOG_BLUEPRINT_SOURCES:
        target_url = _normalize_git_url(spec["url"])
        if operator_removed(db, "blueprint_source", (target_url, spec["git_ref"])):
            continue
        matched = next(
            (
                row
                for row in existing_sources
                if source_identity(row) == (target_url, spec['git_ref']) or (
                    row.name == spec['name'] and _normalize_git_url(row.url) == target_url
                    and (row.git_ref or row.branch or '') in LEGACY_CATALOG_BRANCHES
                )
            ),
            None,
        )
        if matched is not None:
            if matched.name == spec['name'] and (matched.branch or "").strip() in LEGACY_CATALOG_BRANCHES:
                matched.branch = spec["branch"]
            if matched.name == spec['name'] and (matched.git_ref or "").strip() in LEGACY_CATALOG_BRANCHES:
                matched.git_ref = spec["git_ref"]
            db.flush()
            if matched.is_active:
                active_sources.append(matched)
            continue

        base_name = spec["name"]
        candidate_name = base_name
        suffix = 2
        while db.query(BlueprintSource).filter(BlueprintSource.name == candidate_name).first() is not None:
            candidate_name = f"{base_name}-{suffix}"
            suffix += 1

        created = BlueprintSource(
            name=candidate_name,
            source_type="git",
            url=spec["url"],
            branch=spec["branch"],
            git_ref=spec["git_ref"],
            sync_status="pending",
            sync_error=None,
            is_active=True,
            description=spec["description"],
        )
        db.add(created)
        db.flush()
        existing_sources.append(created)
        active_sources.append(created)

    return active_sources


def ensure_default_catalog_module_sources(db: Session) -> list[ModuleSource]:
    """Ensure the canonical default external Module Catalog sources exist."""
    existing_sources = (
        db.query(ModuleSource)
        .filter(ModuleSource.source_type == "git")
        .order_by(ModuleSource.id.asc())
        .all()
    )
    active_sources: list[ModuleSource] = []

    for spec in DEFAULT_CATALOG_MODULE_SOURCES:
        target_url = _normalize_git_url(spec["url"])
        if operator_removed(db, "module_source", (target_url, spec["git_ref"])):
            continue
        matched = next(
            (
                row
                for row in existing_sources
                if source_identity(row) == (target_url, spec['git_ref']) or (
                    row.name == spec['name'] and _normalize_git_url(row.url) == target_url
                    and (row.git_ref or row.branch or '') in LEGACY_CATALOG_BRANCHES
                )
            ),
            None,
        )
        if matched is not None:
            if matched.name == spec['name'] and (matched.branch or "").strip() in LEGACY_CATALOG_BRANCHES:
                matched.branch = spec["branch"]
            if matched.name == spec['name'] and (matched.git_ref or "").strip() in LEGACY_CATALOG_BRANCHES:
                matched.git_ref = spec["git_ref"]
            db.flush()
            if matched.is_active:
                active_sources.append(matched)
            continue

        base_name = spec["name"]
        candidate_name = base_name
        suffix = 2
        while db.query(ModuleSource).filter(ModuleSource.name == candidate_name).first() is not None:
            candidate_name = f"{base_name}-{suffix}"
            suffix += 1

        created = ModuleSource(
            name=candidate_name,
            source_type="git",
            url=spec["url"],
            branch=spec["branch"],
            git_ref=spec["git_ref"],
            auth_type="none",
            credential_type="none",
            sync_status="pending",
            sync_error=None,
            is_active=True,
            description=spec["description"],
        )
        db.add(created)
        db.flush()
        existing_sources.append(created)
        active_sources.append(created)

    return active_sources
