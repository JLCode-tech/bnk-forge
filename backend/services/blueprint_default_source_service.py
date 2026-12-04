"""Startup seeding for the default blueprint catalog source."""

from __future__ import annotations

import logging
import re
import subprocess
from typing import Any

from sqlalchemy.orm import Session

from models import ApplicationSetting, BlueprintSource, ModuleSource
from services.defaults_service import get_default, set_default
from services.git_auth_service import GitAuthContext, GitAuthService
from utils.catalog_lifecycle import operator_removed, set_operator_removed, source_identity

logger = logging.getLogger(__name__)

DEFAULT_CATALOG_BRANCH = "release/2.4"
LEGACY_CATALOG_BRANCHES = {"", "release/2.2", "release/2.4.1"}
_RELEASE_HEAD_RE = re.compile(r"refs/heads/(release/(\d+(?:\.\d+)*))$")
_CANONICAL_BLUEPRINT_REPO_TAILS = {"bnk-forge-catalog-shared", "bnk-forge-catalog-aws-eks"}
_CANONICAL_MODULE_REPO_TAILS = {"bnk-forge-catalog-shared", "bnk-forge-catalog-aws-eks", "bnk-forge-modules"}
_LAST_CANONICAL_ORG_BASE_KEY = "catalog.last_canonical_org_base"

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
    raw = url if isinstance(url, str) else ""
    return GitAuthService.strip_url_credentials(raw.strip()).rstrip("/").removesuffix(".git")


def get_canonical_catalog_org_base(db: Session | None, *, override_prefix: str | None = None) -> str | None:
    """Return the first 1-segment org URL base (https://<host>/<org>) or None if only repo URLs exist."""
    for entry in GitAuthService.get_allowed_catalog_prefixes(db, override_prefix=override_prefix):
        if entry.endswith("/"):
            return entry.rstrip("/")
    return None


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
    if getattr(source, "source_type", None) != "git":
        return False
    git_url = get_default(db, "blueprint_library.git_url")
    git_ref = get_default(db, "blueprint_library.git_ref") or "main"
    if not git_url:
        return False

    return (
        _normalize_git_url(source.url) == _normalize_git_url(str(git_url))
        and (source.git_ref or source.branch or "main").removeprefix('refs/heads/').removeprefix('refs/tags/')
        == git_ref.removeprefix('refs/heads/').removeprefix('refs/tags/')
    )


def is_canonical_catalog_blueprint_source(source: BlueprintSource, db: Session) -> bool:
    """Return True when source is one of the canonical catalog Git blueprint sources."""
    if getattr(source, "source_type", None) != "git":
        return False
    src_url = getattr(source, "url", None)
    if not isinstance(src_url, str) or not src_url.strip():
        return False
    repo_tail = _normalize_git_url(src_url).lower().rsplit("/", 1)[-1]
    allowed_tails = (
        _CANONICAL_BLUEPRINT_REPO_TAILS | {"bnk-forge-blueprints"}
        if is_default_blueprint_source(source, db)
        else _CANONICAL_BLUEPRINT_REPO_TAILS
    )
    return repo_tail in allowed_tails and GitAuthService.is_allowed_catalog_git_url(db, src_url)


def set_default_blueprint_source(source: BlueprintSource, db: Session) -> None:
    """Point system defaults at the selected blueprint source."""
    if source.source_type != "git":
        raise ValueError("Only git blueprint sources can be configured as default")

    git_ref = source.git_ref or source.branch or "main"
    set_default(db, "blueprint_library.git_url", source.url)
    set_default(db, "blueprint_library.git_ref", git_ref)


def _resolve_desired_canonical_url(
    spec: dict[str, str], allowed_prefixes: list[str], org_base: str | None
) -> str | None:
    if not allowed_prefixes:
        return None
    raw_tail = spec["url"].rsplit("/", 1)[-1]
    git_suffix = ".git" if raw_tail.lower().endswith(".git") else ""
    spec_tail = (raw_tail[:-4] if git_suffix else raw_tail).lower()
    if org_base:
        return f"{org_base.rstrip('/')}/{raw_tail}"
    for prefix in allowed_prefixes:
        if not prefix.endswith("/"):
            parsed = GitAuthService._parse_https_repo_target(prefix)
            if parsed is not None and parsed[2].lower() == spec_tail:
                return f"https://{parsed[0]}/{parsed[1]}/{parsed[2]}{git_suffix}"
    if GitAuthService.is_allowed_catalog_git_url(None, spec["url"], override_prefix=", ".join(allowed_prefixes)):
        return spec["url"]
    return None


def _is_owned_canonical_row(
    row: BlueprintSource | ModuleSource, spec: dict[str, str], desired_url: str, db: Session
) -> bool:
    if row.name != spec["name"]:
        return False
    row_norm = _normalize_git_url(row.url).lower()
    spec_norm = _normalize_git_url(spec["url"]).lower()
    if row_norm.rsplit("/", 1)[-1] != spec_norm.rsplit("/", 1)[-1]:
        return False
    return row_norm == _normalize_git_url(desired_url).lower() or GitAuthService.is_allowed_catalog_git_url(
        db, row.url
    )


def _ensure_default_catalog_sources(
    db: Session,
    model_cls: type[BlueprintSource] | type[ModuleSource],
    specs: tuple[dict[str, str], ...],
    kind: str,
    extra_fields: dict[str, object],
) -> list[Any]:
    allowed_prefixes = GitAuthService.get_allowed_catalog_prefixes(db)
    if not allowed_prefixes:
        return []
    existing_sources = (
        db.query(model_cls)
        .filter(model_cls.source_type == "git")
        .order_by(model_cls.id.asc())
        .all()
    )
    org_base = get_canonical_catalog_org_base(db)
    active_sources: list[Any] = []

    for spec in specs:
        desired_url = _resolve_desired_canonical_url(spec, allowed_prefixes, org_base)
        if desired_url is None:
            continue
        target_url = _normalize_git_url(desired_url)
        if any(operator_removed(db, kind, (u, spec["git_ref"])) for u in {target_url, _normalize_git_url(spec["url"])}):
            continue
        matched = next(
            (
                row
                for row in existing_sources
                if source_identity(row) == (target_url, spec["git_ref"])
                or (
                    _is_owned_canonical_row(row, spec, desired_url, db)
                    and (
                        (row.git_ref or row.branch or "").strip() == spec["git_ref"]
                        or (
                            _normalize_git_url(row.url).lower() == target_url.lower()
                            and (row.git_ref or row.branch or "").strip() in LEGACY_CATALOG_BRANCHES
                        )
                    )
                )
            ),
            None,
        )
        if matched is not None:
            if _is_owned_canonical_row(matched, spec, desired_url, db):
                if (matched.branch or "").strip() in LEGACY_CATALOG_BRANCHES:
                    matched.branch = spec["branch"]
                if (matched.git_ref or "").strip() in LEGACY_CATALOG_BRANCHES:
                    matched.git_ref = spec["git_ref"]
            db.flush()
            if matched.is_active:
                active_sources.append(matched)
            continue

        base_name = spec["name"]
        candidate_name = base_name
        suffix = 2
        while db.query(model_cls).filter(model_cls.name == candidate_name).first() is not None:
            candidate_name = f"{base_name}-{suffix}"
            suffix += 1

        created = model_cls(
            name=candidate_name,
            source_type="git",
            url=desired_url,
            branch=spec["branch"],
            git_ref=spec["git_ref"],
            sync_status="pending",
            sync_error=None,
            is_active=True,
            description=spec["description"],
            **extra_fields,
        )
        db.add(created)
        db.flush()
        existing_sources.append(created)
        active_sources.append(created)

    return active_sources


def ensure_default_catalog_blueprint_sources(db: Session) -> list[BlueprintSource]:
    """Ensure the canonical default external Blueprint Catalog sources exist."""
    return _ensure_default_catalog_sources(
        db, BlueprintSource, DEFAULT_CATALOG_BLUEPRINT_SOURCES, "blueprint_source", {}
    )


def ensure_default_catalog_module_sources(db: Session) -> list[ModuleSource]:
    """Ensure the canonical default external Module Catalog sources exist."""
    return _ensure_default_catalog_sources(
        db,
        ModuleSource,
        DEFAULT_CATALOG_MODULE_SOURCES,
        "module_source",
        {"auth_type": "none", "credential_type": "none"},
    )


def _prior_catalog_prefixes(db: Session, prior_override_prefix: str | None) -> list[str]:
    if prior_override_prefix is not None:
        raw = prior_override_prefix.strip()
        if not raw:
            return GitAuthService.parse_allowed_catalog_prefixes(None, strict=False)
        try:
            return GitAuthService.parse_allowed_catalog_prefixes(raw, strict=True)
        except ValueError:
            return []
    return GitAuthService.get_allowed_catalog_prefixes(db)


def _read_saved_last_org_base(db: Session) -> str | None:
    raw = GitAuthService._read_setting(db, _LAST_CANONICAL_ORG_BASE_KEY)
    if not raw or any(ch in raw for ch in ",\r\n"):
        return None
    try:
        parsed = GitAuthService.parse_allowed_catalog_prefixes(raw, strict=True)
    except ValueError:
        return None
    return parsed[0].rstrip("/") if len(parsed) == 1 and parsed[0].endswith("/") else None


def _write_saved_last_org_base(db: Session, org_base: str) -> None:
    row = db.query(ApplicationSetting).filter(ApplicationSetting.key == _LAST_CANONICAL_ORG_BASE_KEY).first()
    if row is None:
        db.add(
            ApplicationSetting(
                key=_LAST_CANONICAL_ORG_BASE_KEY,
                value=org_base,
                value_type="string",
                category="catalog_lifecycle",
                is_encrypted=False,
            )
        )
    else:
        row.value = org_base


def retarget_canonical_catalog_sources(
    db: Session,
    new_org_base: str | list[str] | None = None,
    *,
    prior_override_prefix: str | None = None,
    new_prefixes: list[str] | None = None,
) -> None:
    """Retarget canonical BlueprintSource, ModuleSource, and module_library.git_url to new prefix(es)."""
    if isinstance(new_org_base, list):
        resolved_prefixes = list(new_org_base)
    elif new_prefixes is not None:
        resolved_prefixes = list(new_prefixes)
    elif new_org_base:
        resolved_prefixes = GitAuthService.parse_allowed_catalog_prefixes(new_org_base, strict=False)
    else:
        resolved_prefixes = GitAuthService.get_allowed_catalog_prefixes(db)
    if not resolved_prefixes:
        return
    org_base = next((p.rstrip("/") for p in resolved_prefixes if p.endswith("/")), None)

    prior_allowed = _prior_catalog_prefixes(db, prior_override_prefix)
    prior_valid = bool(prior_allowed)
    prior_org_base = next((p.rstrip("/") for p in prior_allowed if p.endswith("/")), None)
    prior_override_eff = ", ".join(prior_allowed) if prior_valid else None
    saved_last_org_base = _read_saved_last_org_base(db)
    prior_org_bases = {b for b in (prior_org_base, saved_last_org_base) if b}
    prior_org_bases_lower = {b.lower() for b in prior_org_bases}

    inferred_org_bases: set[str] = set()
    if not prior_valid:
        for model_cls, specs in (
            (BlueprintSource, DEFAULT_CATALOG_BLUEPRINT_SOURCES),
            (ModuleSource, DEFAULT_CATALOG_MODULE_SOURCES),
        ):
            by_name = {s["name"]: s for s in specs}
            for row in db.query(model_cls).filter(model_cls.source_type == "git", model_cls.name.in_(by_name)).all():
                spec_tail = _normalize_git_url(by_name[row.name]["url"]).lower().rsplit("/", 1)[-1]
                parsed = GitAuthService._parse_https_repo_target(row.url)
                if parsed is not None and parsed[2].lower() == spec_tail:
                    inferred_org_bases.add(f"https://{parsed[0]}/{parsed[1]}")
        parsed_mod = GitAuthService._parse_https_repo_target(str(get_default(db, "module_library.git_url") or ""))
        if parsed_mod is not None and parsed_mod[2].lower() in _CANONICAL_MODULE_REPO_TAILS:
            inferred_org_bases.add(f"https://{parsed_mod[0]}/{parsed_mod[1]}")

    for model_cls, specs, kind in (
        (BlueprintSource, DEFAULT_CATALOG_BLUEPRINT_SOURCES, "blueprint_source"),
        (ModuleSource, DEFAULT_CATALOG_MODULE_SOURCES, "module_source"),
    ):
        by_name = {spec["name"]: spec for spec in specs}
        for spec in specs:
            desired_url = _resolve_desired_canonical_url(spec, resolved_prefixes, org_base)
            if desired_url is None:
                continue
            tail = spec["url"].rsplit("/", 1)[-1]
            new_norm = _normalize_git_url(desired_url)
            old_norms = {_normalize_git_url(spec["url"]), *(_normalize_git_url(f"{b}/{tail}") for b in prior_org_bases)}
            if prior_valid:
                prior_spec_url = _resolve_desired_canonical_url(spec, prior_allowed, prior_org_base)
                if prior_spec_url:
                    old_norms.add(_normalize_git_url(prior_spec_url))
            else:
                for cand_base in inferred_org_bases:
                    old_norms.add(_normalize_git_url(f"{cand_base}/{tail}"))
            if any(operator_removed(db, kind, (u, spec["git_ref"])) for u in old_norms):
                set_operator_removed(db, kind, (new_norm, spec["git_ref"]), removed=True)

        for row in (
            db.query(model_cls)
            .filter(model_cls.source_type == "git", model_cls.name.in_(by_name.keys()))
            .all()
        ):
            spec = by_name[row.name]
            desired_url = _resolve_desired_canonical_url(spec, resolved_prefixes, org_base)
            if desired_url is None:
                continue
            spec_norm = _normalize_git_url(spec["url"]).lower()
            spec_tail = spec_norm.rsplit("/", 1)[-1]
            old_url = row.url or ""
            old_norm = _normalize_git_url(old_url)
            old_lower = old_norm.lower()
            if old_lower.rsplit("/", 1)[-1] != spec_tail:
                continue
            if prior_valid:
                owned_prior_org = old_lower in {f"{b}/{spec_tail}" for b in prior_org_bases_lower}
                if (
                    old_lower != spec_norm
                    and not owned_prior_org
                    and not GitAuthService.is_allowed_catalog_git_url(db, old_url, override_prefix=prior_override_eff)
                ):
                    continue
            elif GitAuthService._parse_https_repo_target(old_url) is None:
                continue
            new_norm = _normalize_git_url(desired_url)
            ref = (
                (row.git_ref or row.branch or spec["git_ref"])
                .strip()
                .removeprefix("refs/heads/")
                .removeprefix("refs/tags/")
            )
            if operator_removed(db, kind, (old_norm, ref)):
                set_operator_removed(db, kind, (new_norm, ref), removed=True)
            if old_lower != new_norm.lower():
                row.sync_status = "pending"
                row.sync_error = None
            row.url = desired_url

    desired_mod_url = _resolve_desired_canonical_url(DEFAULT_CATALOG_MODULE_SOURCES[2], resolved_prefixes, org_base)
    if desired_mod_url:
        cur_mod_url = str(get_default(db, "module_library.git_url") or "").strip()
        cur_mod_norm = _normalize_git_url(cur_mod_url).lower()
        cur_mod_tail = cur_mod_norm.rsplit("/", 1)[-1]
        mod_owned = not cur_mod_url or (
            cur_mod_tail in _CANONICAL_MODULE_REPO_TAILS
            and (
                (
                    cur_mod_norm == "https://github.com/jlcode-tech/bnk-forge-modules"
                    or cur_mod_norm in {f"{b}/{cur_mod_tail}" for b in prior_org_bases_lower}
                    or GitAuthService.is_allowed_catalog_git_url(db, cur_mod_url, override_prefix=prior_override_eff)
                )
                if prior_valid
                else GitAuthService._parse_https_repo_target(cur_mod_url) is not None
            )
        )
        if mod_owned:
            set_default(db, "module_library.git_url", desired_mod_url)
    if org_base is not None:
        _write_saved_last_org_base(db, org_base)
    db.flush()


def apply_canonical_catalog_retarget(db: Session, *, prior_override_prefix: str | None = None) -> None:
    """Retarget canonical catalog sources when an allowed catalog prefix is active."""
    new_prefixes = GitAuthService.get_allowed_catalog_prefixes(db)
    if new_prefixes:
        retarget_canonical_catalog_sources(
            db,
            get_canonical_catalog_org_base(db),
            prior_override_prefix=prior_override_prefix,
            new_prefixes=new_prefixes,
        )
