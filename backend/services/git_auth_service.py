"""Shared Git authentication resolution + secret-safe transport helpers."""

from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
from base64 import b64encode
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from core.encryption import decrypt_value_or_none
from models import ApplicationSetting, ModuleSource
from services.github_app_auth_service import GitHubAppAuthService

logger = logging.getLogger(__name__)

TOKEN_LIKE_CREDENTIAL_TYPES = {
    "fine_grained_pat",
    "legacy_pat",
    "oauth_token",
    "service_account_token",
    "gitlab_project_token",
    "gitlab_group_token",
    "gitlab_deploy_token",
    "github_app",
}

DEFAULT_CATALOG_GIT_HOST_PREFIX = "https://github.com/JLCode-tech/"
CATALOG_GITHUB_APP_KEYS: tuple[str, ...] = (
    "catalog.github_app_id",
    "catalog.github_app_installation_id",
    "catalog.github_app_owner",
    "catalog.github_app_repo",
    "catalog.github_app_private_key",
)
_CATALOG_GITHUB_APP_REQUIRED_KEYS: tuple[str, ...] = (
    "catalog.github_app_id",
    "catalog.github_app_installation_id",
    "catalog.github_app_private_key",
)


@dataclass
class GitAuthContext:
    transport: str  # none | https_token | ssh_key
    credential_type: str
    secret: str | None = None
    username: str | None = None
    ssh_known_hosts: str | None = None

    @property
    def has_secret(self) -> bool:
        return bool(self.secret)


class GitAuthService:
    """Resolve non-secret metadata + secrets into a runtime auth context."""

    @classmethod
    def resolve_for_module_source(
        cls, source: ModuleSource, db: Any | None = None, *, override_prefix: str | None = None
    ) -> GitAuthContext:
        credential_type = cls._derive_credential_type(source)
        secret = decrypt_value_or_none(source.auth_token_encrypted) if source.auth_token_encrypted else None

        metadata = source.credential_metadata if isinstance(source.credential_metadata, dict) else {}
        nested_gitlab = metadata.get("gitlab") if isinstance(metadata.get("gitlab"), dict) else {}
        username = str(
            metadata.get("username")
            or nested_gitlab.get("deploy_username")
            or nested_gitlab.get("username")
            or ""
        ).strip() or None

        if credential_type == "github_app":
            if not secret:
                raise RuntimeError("GitHub App private key is not configured for source")
            token, token_expires_at = GitHubAppAuthService.acquire_installation_token(
                private_key=secret,
                metadata=metadata,
            )
            if db is not None:
                try:
                    source.credential_expires_at = cls._parse_datetime_or_none(token_expires_at)
                    source.credential_validation_error = None
                    db.flush()
                except Exception:
                    # Auth resolution should not fail due to metadata timestamp persistence errors.
                    pass
            return GitAuthContext(
                transport="https_token",
                credential_type=credential_type,
                secret=token,
                username="x-access-token",
            )

        if credential_type == "ssh_deploy_key":
            ssh_metadata = metadata.get("ssh") if isinstance(metadata.get("ssh"), dict) else {}
            known_hosts_value = ssh_metadata.get("known_hosts")
            known_hosts_text = cls.normalize_known_hosts(known_hosts_value)
            return GitAuthContext(
                transport="ssh_key",
                credential_type=credential_type,
                secret=secret,
                ssh_known_hosts=known_hosts_text,
            )

        if credential_type in TOKEN_LIKE_CREDENTIAL_TYPES and secret:
            source_url = str(getattr(source, "url", None) or "").strip().lower()
            if credential_type == "gitlab_deploy_token":
                default_username = "oauth2"
            elif "github.com" in source_url or credential_type in {"fine_grained_pat", "legacy_pat"}:
                default_username = "x-access-token"
            else:
                default_username = "git"
            return GitAuthContext(
                transport="https_token",
                credential_type=credential_type,
                secret=secret,
                username=username or default_username,
            )

        if db is not None:
            fallback_ctx = cls.resolve_for_catalog_git_auth(
                db, repo_url=getattr(source, "url", None), override_prefix=override_prefix
            )
            if fallback_ctx.transport != "none":
                return fallback_ctx

        return GitAuthContext(transport="none", credential_type=credential_type)

    @classmethod
    def _read_setting(cls, db: Any, key: str) -> str:
        setting = db.query(ApplicationSetting).filter(ApplicationSetting.key == key).first()
        if not setting or setting.value is None:
            return ""
        raw = decrypt_value_or_none(setting.value) or setting.value if setting.is_encrypted else setting.value
        cleaned = str(raw).strip()
        if key != "catalog.git_host_prefix" and cleaned.lower() in {"", "change_me", "your_token_here", "placeholder"}:
            return ""
        return cleaned

    @classmethod
    def extract_repo_url(cls, git_source: str | None) -> str:
        """Extract clean repository base URL from a module git_source string."""
        raw = (git_source or "").strip()
        if not raw:
            return ""
        if raw.startswith("git::"):
            raw = raw[5:]
        raw = raw.split("?", 1)[0]
        if "://" in raw:
            scheme, rest = raw.split("://", 1)
            if "//" in rest:
                rest, _ = rest.split("//", 1)
            raw = f"{scheme}://{rest}"
        elif "//" in raw:
            raw, _ = raw.split("//", 1)
        return cls.strip_url_credentials(raw)

    @staticmethod
    def _has_unsafe_chars(text: str) -> bool:
        return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text)

    @classmethod
    def _parse_https_repo_target(cls, url: str | None) -> tuple[str, str, str] | None:
        raw = (url or "").strip()
        if not raw or cls._has_unsafe_chars(raw) or "\\" in raw or "?" in raw or "#" in raw:
            return None
        try:
            parsed = urlsplit(raw)
            _ = parsed.port
        except ValueError:
            return None
        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or not parsed.netloc
            or cls._has_unsafe_chars(parsed.netloc)
            or parsed.username is not None
            or parsed.password is not None
            or "@" in parsed.netloc
            or parsed.query
            or parsed.fragment
            or "%" in parsed.path
            or "//" in parsed.path
        ):
            return None
        segs = [s for s in parsed.path.split("/") if s]
        if len(segs) != 2 or any(s in {".", ".."} for s in segs) or segs[0].lower().endswith(".git"):
            return None
        repo = segs[1][:-4] if segs[1].lower().endswith(".git") else segs[1]
        if not repo or repo in {".", ".."}:
            return None
        return parsed.netloc.lower(), segs[0], repo

    @classmethod
    def parse_allowed_catalog_prefixes(cls, raw_value: str | None, *, strict: bool = True) -> list[str]:
        if raw_value is None or not raw_value.strip():
            if strict:
                raise ValueError("catalog.git_host_prefix must contain at least one https:// org or repo URL")
            return [DEFAULT_CATALOG_GIT_HOST_PREFIX]

        entries = [part.strip() for part in re.split(r"[,\r\n]+", raw_value) if part.strip()]
        if not entries:
            if strict:
                raise ValueError("catalog.git_host_prefix must contain at least one https:// org or repo URL")
            return []

        normalized: list[str] = []
        seen: set[str] = set()
        for entry in entries:
            error: str | None = None
            norm: str | None = None
            if cls._has_unsafe_chars(entry):
                error = "URL must not contain whitespace or control characters"
            else:
                try:
                    parsed = urlsplit(entry)
                    _ = parsed.port
                except ValueError:
                    parsed = None
                    error = "Invalid URL format or port"
                if error is None and parsed is not None:
                    if parsed.scheme.lower() != "https" or not parsed.hostname or not parsed.netloc:
                        error = "URL must use https:// with a valid hostname"
                    elif cls._has_unsafe_chars(parsed.netloc):
                        error = "URL host must not contain whitespace or control characters"
                    elif parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
                        error = "URL must not include credentials or userinfo"
                    elif parsed.query or parsed.fragment or "?" in entry or "#" in entry:
                        error = "URL must not include query parameters or fragments"
                    elif "\\" in entry or "%" in parsed.path:
                        error = "URL path must not contain backslashes or percent-encoded characters"
                    else:
                        segments = [s for s in parsed.path.split("/") if s]
                        if not segments or any(s in {".", ".."} for s in segments):
                            error = "URL must specify at least an organization/owner path segment without '.' or '..'"
                        elif len(segments) == 1:
                            if segments[0].lower().endswith(".git"):
                                error = "Organization prefix must not end with .git"
                            else:
                                norm = f"https://{parsed.netloc.lower()}/{segments[0]}/"
                        else:
                            if segments[-1].lower().endswith(".git"):
                                segments[-1] = segments[-1][:-4]
                            if not segments[-1] or segments[-1] in {".", ".."}:
                                error = "Repository name segment is invalid"
                            else:
                                norm = f"https://{parsed.netloc.lower()}/{'/'.join(segments)}"

            if error is not None or norm is None:
                if strict:
                    raise ValueError(error or "Invalid catalog Git prefix")
                continue

            dedupe_key = norm.lower()
            if dedupe_key not in seen:
                seen.add(dedupe_key)
                normalized.append(norm)

        return normalized

    @classmethod
    def get_allowed_catalog_prefixes(cls, db: Any | None, *, override_prefix: str | None = None) -> list[str]:
        if override_prefix is not None and override_prefix.strip():
            raw_prefix = override_prefix.strip()
        else:
            raw_prefix = cls._read_setting(db, "catalog.git_host_prefix") if db is not None else ""
        if not raw_prefix:
            return [DEFAULT_CATALOG_GIT_HOST_PREFIX]
        try:
            return cls.parse_allowed_catalog_prefixes(raw_prefix, strict=True)
        except ValueError:
            return []

    @staticmethod
    def allowed_catalog_netlocs(prefixes: list[str]) -> set[str]:
        return {urlsplit(p).netloc.lower() for p in prefixes if urlsplit(p).netloc}

    @classmethod
    def stored_catalog_auth_flags(cls, db: Any) -> tuple[bool, bool]:
        has_pat = bool(cls._read_setting(db, "module_library.git_token"))
        has_app = all(bool(cls._read_setting(db, k)) for k in _CATALOG_GITHUB_APP_REQUIRED_KEYS)
        return has_pat, has_app

    @classmethod
    def validate_and_prepare_git_host_prefix_update(
        cls,
        db: Any,
        raw_prefix: str,
        *,
        new_git_token: str | None = None,
        clear_git_token: bool = False,
        clear_github_app: bool = False,
        incoming_app_clearing: bool = False,
    ) -> tuple[list[str], str]:
        from core.errors import BadRequestError

        prior_override_prefix = cls._read_setting(db, "catalog.git_host_prefix") or DEFAULT_CATALOG_GIT_HOST_PREFIX
        cleaned = (raw_prefix or "").strip()
        if cleaned == "":
            new_prefixes = [DEFAULT_CATALOG_GIT_HOST_PREFIX]
        else:
            try:
                new_prefixes = cls.parse_allowed_catalog_prefixes(cleaned, strict=True)
            except ValueError as exc:
                raise BadRequestError(str(exc), code="INVALID_GIT_HOST_PREFIX") from exc

        has_stored_pat, has_stored_app = cls.stored_catalog_auth_flags(db)
        saved_prefixes = cls.get_allowed_catalog_prefixes(db)
        saved_netlocs = cls.allowed_catalog_netlocs(saved_prefixes)
        new_netlocs = cls.allowed_catalog_netlocs(new_prefixes)
        if not new_netlocs.issubset(saved_netlocs):
            if has_stored_app and not (clear_github_app or incoming_app_clearing):
                raise BadRequestError(
                    "Changing catalog Git host while GitHub App credentials are stored requires clearing GitHub App credentials first",
                    code="HOST_SWITCH_REQUIRES_TOKEN",
                )
            if has_stored_pat and not clear_git_token and not (new_git_token and str(new_git_token).strip()):
                raise BadRequestError(
                    "Changing catalog Git host while credentials are stored requires re-entering git_token or clearing stored credentials",
                    code="HOST_SWITCH_REQUIRES_TOKEN",
                )
        return new_prefixes, prior_override_prefix

    @classmethod
    def prepare_batch_git_host_prefix_update(cls, db: Any, updates: dict[str, Any]) -> str | None:
        if "catalog.git_host_prefix" not in updates:
            return None
        incoming_app_clearing = all(
            not str(updates[k] or "").strip() if k in updates else not cls._read_setting(db, k)
            for k in _CATALOG_GITHUB_APP_REQUIRED_KEYS
        )
        new_prefixes, prior_override_prefix = cls.validate_and_prepare_git_host_prefix_update(
            db,
            str(updates["catalog.git_host_prefix"] or ""),
            new_git_token=updates.get("module_library.git_token"),
            clear_git_token=(
                "module_library.git_token" in updates and not str(updates["module_library.git_token"] or "").strip()
            ),
            incoming_app_clearing=incoming_app_clearing,
        )
        updates["catalog.git_host_prefix"] = ", ".join(new_prefixes)
        return prior_override_prefix

    @classmethod
    def is_allowed_catalog_git_url(
        cls, db: Any | None, repo_url: str | None, *, override_prefix: str | None = None
    ) -> bool:
        raw = (repo_url or "").strip()
        if not raw or cls._has_unsafe_chars(raw) or "\\" in raw or "#" in raw:
            return False
        is_git_module_src = raw.startswith("git::")
        raw_no_git = raw[5:] if is_git_module_src else raw
        try:
            parsed_raw = urlsplit(raw_no_git)
        except ValueError:
            return False
        if parsed_raw.username is not None or parsed_raw.password is not None or "@" in parsed_raw.netloc:
            return False
        if parsed_raw.fragment:
            return False
        if "?" in raw_no_git or parsed_raw.query:
            if (
                not is_git_module_src
                or not parsed_raw.query.startswith("ref=")
                or "&" in parsed_raw.query
                or "?" in parsed_raw.query
                or "//" in parsed_raw.query
            ):
                return False
        if not is_git_module_src and "//" in parsed_raw.path:
            return False

        clean_url = cls.extract_repo_url(raw)
        if not clean_url or cls._has_unsafe_chars(clean_url):
            return False
        parsed_url = urlsplit(clean_url)
        try:
            _ = parsed_url.port
        except ValueError:
            return False
        if parsed_url.scheme.lower() != "https" or not parsed_url.hostname or not parsed_url.netloc:
            return False
        if cls._has_unsafe_chars(parsed_url.netloc):
            return False
        if parsed_url.username is not None or parsed_url.password is not None or "@" in parsed_url.netloc:
            return False
        if parsed_url.query or parsed_url.fragment or "\\" in parsed_url.path or "%" in parsed_url.path:
            return False

        url_segments = [s for s in parsed_url.path.split("/") if s]
        if len(url_segments) < 2 or any(s in {".", ".."} for s in url_segments):
            return False
        if url_segments[-1].lower().endswith(".git"):
            url_segments[-1] = url_segments[-1][:-4]
        if not url_segments[-1] or url_segments[-1] in {".", ".."}:
            return False

        url_netloc = parsed_url.netloc.lower()
        url_segs_lower = [s.lower() for s in url_segments]
        for entry in cls.get_allowed_catalog_prefixes(db, override_prefix=override_prefix):
            p = urlsplit(entry)
            if p.netloc.lower() != url_netloc:
                continue
            p_segs = [s.lower() for s in p.path.split("/") if s]
            if entry.endswith("/"):
                if len(p_segs) == 1 and url_segs_lower[0] == p_segs[0]:
                    return True
            elif len(p_segs) >= 2 and url_segs_lower == p_segs:
                return True
        return False

    @classmethod
    def resolve_for_catalog_git_auth(
        cls, db: Any, repo_url: str | None = None, *, override_prefix: str | None = None
    ) -> GitAuthContext:
        if db is None or not cls.is_allowed_catalog_git_url(db, repo_url, override_prefix=override_prefix):
            return GitAuthContext(transport="none", credential_type="none")

        target_host = urlsplit(cls.extract_repo_url(repo_url or "")).hostname or ""
        if target_host.lower() == "github.com":
            app_id = cls._read_setting(db, "catalog.github_app_id")
            installation_id = cls._read_setting(db, "catalog.github_app_installation_id")
            private_key = cls._read_setting(db, "catalog.github_app_private_key")
            if app_id and installation_id and private_key:
                try:
                    owner = cls._read_setting(db, "catalog.github_app_owner")
                    repository = cls._read_setting(db, "catalog.github_app_repo")
                    if not owner or not repository:
                        parsed_path = urlsplit(cls.strip_url_credentials(repo_url or "")).path.strip("/")
                        parts = [p for p in parsed_path.split("/") if p]
                        if len(parts) >= 2:
                            owner = owner or parts[0]
                            repository = repository or parts[1].removesuffix(".git")
                    token, _ = GitHubAppAuthService.acquire_installation_token(
                        private_key=private_key,
                        metadata={
                            "app_id": app_id,
                            "installation_id": installation_id,
                            "owner": owner,
                            "repository": repository,
                        },
                    )
                    return GitAuthContext(
                        transport="https_token",
                        credential_type="github_app",
                        secret=token,
                        username="x-access-token",
                    )
                except Exception as exc:
                    logger.warning(
                        "Global catalog GitHub App auth failed for %s: %s",
                        cls.strip_url_credentials(repo_url or ""),
                        cls.sanitize_error_text(str(exc), secrets=[private_key]),
                    )

        token = cls._read_setting(db, "module_library.git_token")
        if token:
            return GitAuthContext(
                transport="https_token",
                credential_type="fine_grained_pat",
                secret=token,
                username="x-access-token",
            )

        return GitAuthContext(transport="none", credential_type="none")

    @classmethod
    def resolve_for_blueprint_source(
        cls, source: Any, db: Any | None = None, *, override_prefix: str | None = None
    ) -> GitAuthContext:
        source_url = getattr(source, "url", None)
        if db is not None and source_url:
            from services.module_resolution import source_key

            bp_key = source_key(source_url, getattr(source, "branch", None), getattr(source, "git_ref", None))
            git_sources = (
                db.query(ModuleSource).filter(ModuleSource.source_type == "git").order_by(ModuleSource.id.asc()).all()
            )
            for ms in git_sources:
                if source_key(ms.url, ms.branch, ms.git_ref) == bp_key:
                    ms_ctx = cls.resolve_for_module_source(ms, db=None)
                    if ms_ctx.transport != "none":
                        return ms_ctx
            return cls.resolve_for_catalog_git_auth(db, repo_url=source_url, override_prefix=override_prefix)
        return GitAuthContext(transport="none", credential_type="none")

    @staticmethod
    def strip_url_credentials(url: str) -> str:
        """Remove userinfo component from URL if present."""
        try:
            parsed = urlsplit(url)
        except Exception:
            return url

        if not parsed.netloc or "@" not in parsed.netloc:
            return url

        netloc = parsed.netloc.rsplit("@", 1)[1]
        return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))

    @classmethod
    def classify_http_failure(cls, status_code: int, response_text: str = "") -> tuple[str, str]:
        text = (response_text or "").lower()

        if status_code == 404:
            return "repo_or_ref_not_found", "Repository or requested ref was not found"

        if status_code in {401, 403}:
            if "rate limit" in text:
                return "auth_failure", "Remote service rate limit reached or auth scope is insufficient"
            return "auth_failure", "HTTP authentication/authorization failed"

        if 500 <= status_code < 600:
            return "remote_service_error", "Remote Git service returned a server error"

        return "unknown_http_error", f"Remote Git service returned status {status_code}"

    @staticmethod
    def build_http_headers(auth: GitAuthContext, request_url: str) -> dict[str, str]:
        if auth.transport != "https_token" or not auth.secret:
            return {}

        if auth.credential_type in {"gitlab_project_token", "gitlab_group_token"}:
            return {"PRIVATE-TOKEN": auth.secret}
        if auth.credential_type == "gitlab_deploy_token":
            username = auth.username or "oauth2"
            token = b64encode(f"{username}:{auth.secret}".encode()).decode("utf-8")
            return {"Authorization": f"Basic {token}"}

        lower_url = request_url.lower()
        if "github.com" in lower_url or "raw.githubusercontent.com" in lower_url:
            return {"Authorization": f"token {auth.secret}"}
        return {"Authorization": f"Bearer {auth.secret}"}

    @staticmethod
    def classify_git_failure(error_text: str) -> tuple[str, str]:
        text = (error_text or "").lower()

        if any(msg in text for msg in [
            "could not resolve host",
            "failed to connect",
            "connection timed out",
            "name or service not known",
            "connection refused",
            "network is unreachable",
            "no route to host",
            "operation timed out",
        ]):
            return "connectivity_dns", "Git host is unreachable or DNS resolution failed from runtime network"

        if any(msg in text for msg in ["ssl certificate problem", "tls", "certificate verify failed", "x509"]):
            return "tls_trust", "TLS trust validation failed when connecting to Git host"

        if any(msg in text for msg in [
            "host key verification failed",
            "remote host identification has changed",
            "no matching host key type found",
            "host key mismatch",
            "offending",
        ]):
            return "ssh_host_key", "SSH host-key verification failed"

        if "permission denied (publickey)" in text:
            return "ssh_auth", "SSH authentication failed for the configured key"

        if any(msg in text for msg in ["authentication failed", "could not read username", "access denied", "authorization failed", "http basic: access denied"]):
            return "auth_failure", "Git authentication/authorization failed"

        if any(msg in text for msg in ["repository not found", "remote branch", "couldn't find remote ref", "not found"]):
            return "repo_or_ref_not_found", "Repository or requested ref was not found"

        return "unknown", "Git operation failed"

    @staticmethod
    def sanitize_error_text(text: str, secrets: list[str] | None = None) -> str:
        sanitized = text or ""

        # Strip credentials from URL patterns.
        sanitized = re.sub(r"(https?://)[^/\s@]+@", r"\1***@", sanitized)
        sanitized = re.sub(r"(ssh://)[^/\s@]+@", r"\1***@", sanitized)
        sanitized = re.sub(r"\b[^\s:@/]+@[^\s:/]+:", "***@***:", sanitized)
        sanitized = re.sub(r"([?&](?:access_token|token|auth|password)=)[^&\s]+", r"\1***", sanitized, flags=re.IGNORECASE)
        sanitized = re.sub(r"(authorization:\s*(?:token|bearer)\s+)[^\s]+", r"\1***", sanitized, flags=re.IGNORECASE)

        for secret in secrets or []:
            if secret:
                sanitized = sanitized.replace(secret, "***")

        return sanitized

    @classmethod
    def build_git_env(cls, base_env: dict[str, str] | None = None) -> dict[str, str]:
        """Return a non-interactive, timeout-bounded git subprocess environment."""
        env = dict(base_env or os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_HTTP_LOW_SPEED_LIMIT"] = "1000"
        env["GIT_HTTP_LOW_SPEED_TIME"] = "15"
        env.setdefault(
            "GIT_SSH_COMMAND",
            "ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=2",
        )
        return env

    @classmethod
    def build_git_environment(cls, auth: GitAuthContext, base_env: dict[str, str] | None = None) -> tuple[dict[str, str], Callable[[], None]]:
        env = cls.build_git_env(base_env)

        temp_dir = tempfile.mkdtemp(prefix="git-auth-")

        def _cleanup() -> None:
            shutil.rmtree(temp_dir, ignore_errors=True)

        if auth.transport == "https_token" and auth.secret:
            askpass_path = os.path.join(temp_dir, "askpass.sh")
            with open(askpass_path, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n")
                f.write("case \"$1\" in\n")
                f.write("  *sername*) echo \"$GIT_AUTH_USERNAME\" ;;\n")
                f.write("  *) echo \"$GIT_AUTH_PASSWORD\" ;;\n")
                f.write("esac\n")
            os.chmod(askpass_path, 0o700)

            env["GIT_ASKPASS"] = askpass_path
            env["GIT_AUTH_USERNAME"] = auth.username or "git"
            env["GIT_AUTH_PASSWORD"] = auth.secret
            return env, _cleanup

        if auth.transport == "ssh_key" and auth.secret:
            key_path = os.path.join(temp_dir, "id_rsa")
            with open(key_path, "w", encoding="utf-8") as f:
                f.write(auth.secret)
            os.chmod(key_path, 0o600)

            known_hosts = (auth.ssh_known_hosts or "").strip()
            if not known_hosts:
                _cleanup()
                raise RuntimeError(
                    "SSH known_hosts trust material is required for strict host-key verification"
                )

            known_hosts_path = os.path.join(temp_dir, "known_hosts")
            with open(known_hosts_path, "w", encoding="utf-8") as f:
                f.write(f"{known_hosts}\n")
            os.chmod(known_hosts_path, 0o600)

            ssh_wrapper = os.path.join(temp_dir, "git_ssh.sh")
            with open(ssh_wrapper, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n")
                f.write(
                    "exec ssh "
                    f'-i "{key_path}" '
                    "-o BatchMode=yes "
                    "-o ConnectTimeout=10 "
                    "-o ServerAliveInterval=15 "
                    "-o ServerAliveCountMax=2 "
                    "-o IdentitiesOnly=yes "
                    "-o StrictHostKeyChecking=yes "
                    "-o GlobalKnownHostsFile=/dev/null "
                    f'-o UserKnownHostsFile="{known_hosts_path}" '
                    '"$@"\n'
                )
            os.chmod(ssh_wrapper, 0o700)
            env["GIT_SSH"] = ssh_wrapper
            env.pop("GIT_SSH_COMMAND", None)

        return env, _cleanup

    @staticmethod
    def _derive_credential_type(source: ModuleSource) -> str:
        if source.credential_type:
            return source.credential_type

        legacy_auth = (source.auth_type or "none").lower()
        if legacy_auth == "ssh":
            return "ssh_deploy_key"
        if legacy_auth == "token":
            return "legacy_pat"
        if source.auth_token_encrypted:
            return "legacy_pat"
        return "none"

    @staticmethod
    def _parse_datetime_or_none(value: str | None) -> datetime | None:
        if not value:
            return None
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    @staticmethod
    def normalize_known_hosts(value: Any) -> str | None:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        if isinstance(value, list):
            entries = [str(item).strip() for item in value if str(item).strip()]
            return "\n".join(entries) if entries else None
        return None

    @staticmethod
    def parse_ssh_git_target(source_url: str) -> tuple[str, str] | None:
        """Parse conservative SSH Git URL formats and return (host, repo_path)."""
        url = (source_url or "").strip()
        if not url:
            return None

        # Conservative support for standard ssh:// URLs.
        if url.startswith("ssh://"):
            parsed = urlsplit(url)
            if parsed.scheme != "ssh" or not parsed.hostname:
                return None
            if parsed.query or parsed.fragment:
                return None
            if parsed.username and "@" in parsed.username:
                return None
            path = parsed.path.strip("/")
            if not path:
                return None
            if any(ch.isspace() for ch in path):
                return None
            host = parsed.hostname.strip().lower()
            if not host or any(ch.isspace() for ch in host):
                return None
            return host, path

        # Conservative support for SCP-style URLs: user@host:path
        if url.startswith(("http://", "https://")) or "://" in url:
            return None
        if url.count("@") != 1:
            return None
        user_host, sep, path = url.partition(":")
        if not sep:
            return None
        user, _, host = user_host.partition("@")
        user = user.strip()
        host = host.strip().lower()
        repo_path = path.strip().strip("/")
        if not user or not host or not repo_path:
            return None
        if any(ch.isspace() for ch in user) or any(ch.isspace() for ch in host) or any(ch.isspace() for ch in repo_path):
            return None
        if "@" in host or ":" in host:
            return None
        return host, repo_path
