"""Fetch module sources from registries and public git URLs.

All fetchers return a uniform `FetchResult` so downstream code (catalog writer,
variable scraper, pack synthesizer) doesn't need to care which kind of source
the bytes came from.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

logger = logging.getLogger(__name__)

OPENTOFU_REGISTRY = "https://registry.opentofu.org/v1"
TERRAFORM_REGISTRY = "https://registry.terraform.io/v1"
DEFAULT_TIMEOUT: tuple[float, float] = (5.0, 20.0)
USER_AGENT = "BNK-Forge/2.0"


@dataclass(frozen=True)
class FetchResult:
    tarball_bytes: bytes
    sha256: str
    canonical_url: str
    upstream_version: str
    extracted_root: str = ""  # Path inside the tarball that holds the actual module (subpath, etc.)


class ModuleFetchError(RuntimeError):
    """Raised when a registry or git source can't be fetched."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _http_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT})
    return s


def _resolve_registry_download_url(
    base: str,
    namespace: str,
    name: str,
    provider: str,
    version: str,
    *,
    auth_header: dict[str, str] | None = None,
) -> str:
    """Hit /modules/<ns>/<name>/<provider>/<version>/download and follow the X-Terraform-Get header."""
    url = f"{base}/modules/{namespace}/{name}/{provider}/{version}/download"
    with _http_session() as session:
        if auth_header:
            session.headers.update(auth_header)
        resp = session.get(url, timeout=DEFAULT_TIMEOUT, allow_redirects=False)
    if resp.status_code == 204 and "X-Terraform-Get" in resp.headers:
        return resp.headers["X-Terraform-Get"]
    if resp.status_code in (301, 302, 303, 307):
        return resp.headers["Location"]
    if resp.status_code == 200 and "X-Terraform-Get" in resp.headers:
        return resp.headers["X-Terraform-Get"]
    raise ModuleFetchError(
        f"Unexpected response from registry download endpoint {url}: {resp.status_code}"
    )


def _download_archive(url: str, *, auth_header: dict[str, str] | None = None) -> bytes:
    """Download a tarball or zip from a fully-resolved URL.

    Terraform-style `git::` URLs are normalized to plain https for fetching.
    Never forwards `Authorization` headers across cross-host or scheme-downgrade redirects.
    """
    if url.startswith("git::"):
        url = url[len("git::"):]
    if "?" in url and url.split("?", 1)[1].startswith("ref="):
        # Registries return git URLs with `?ref=tag`; honor that as the git ref.
        repo_url, qs = url.split("?", 1)
        ref = qs.split("=", 1)[1].split("&", 1)[0]
        return _git_archive(repo_url, ref, subpath=None)

    origin = urlparse(url)
    if origin.scheme not in ("https", "http"):
        raise ModuleFetchError(f"Unsupported archive URL scheme: {origin.scheme!r}")
    if auth_header and origin.scheme != "https":
        raise ModuleFetchError("Refusing to send Authorization header over non-HTTPS URL")

    current_url = url
    max_redirects = 5
    with _http_session() as session:
        for _ in range(max_redirects + 1):
            cur_parsed = urlparse(current_url)
            same_origin = (
                cur_parsed.scheme == origin.scheme
                and cur_parsed.hostname == origin.hostname
                and cur_parsed.port == origin.port
            )
            req_headers = auth_header if (auth_header and same_origin) else None
            resp = session.get(
                current_url,
                headers=req_headers,
                timeout=DEFAULT_TIMEOUT,
                allow_redirects=False,
            )
            if resp.status_code in (301, 302, 303, 307, 308) and "Location" in resp.headers:
                next_url = urljoin(current_url, resp.headers["Location"])
                next_parsed = urlparse(next_url)
                if next_parsed.scheme not in ("https", "http"):
                    raise ModuleFetchError(f"Redirect to unsupported scheme: {next_parsed.scheme!r}")
                current_url = next_url
                continue
            resp.raise_for_status()
            return resp.content
    raise ModuleFetchError(f"Too many redirects fetching {url}")


def _git_archive(url: str, ref: str, subpath: str | None) -> bytes:
    """Shallow-clone a public git repo at `ref` and return a tar.gz of the working tree.

    `git archive --remote` would be cheaper but most public hosts (GitHub, GitLab) disable
    it, so we fall back to a shallow clone.
    """
    from services.git_auth_service import GitAuthService

    cleaned_url = (url or "").strip()
    cleaned_ref = (ref or "").strip()
    if not cleaned_url or cleaned_url.startswith("-") or any(c in cleaned_url for c in ("\x00", "\n", "\r")):
        raise ModuleFetchError(f"Invalid git URL: {url!r}")
    if not cleaned_ref or cleaned_ref.startswith("-") or any(c in cleaned_ref for c in ("\x00", "\n", "\r")):
        raise ModuleFetchError(f"Invalid git ref: {ref!r}")
    parsed_git = urlparse(cleaned_url)
    if parsed_git.scheme and parsed_git.scheme.lower() not in ("https", "ssh"):
        raise ModuleFetchError(
            f"Disallowed git URL protocol {parsed_git.scheme!r}; only https and ssh are allowed"
        )
    if subpath is not None:
        cleaned_subpath = subpath.strip()
        if cleaned_subpath.startswith("-") or "\x00" in subpath:
            raise ModuleFetchError(f"Invalid module subpath: {subpath!r}")

    git_env = {**GitAuthService.build_git_env(), "GIT_ALLOW_PROTOCOL": "https:ssh"}
    with tempfile.TemporaryDirectory(prefix="bnk-forge-git-") as tmp:
        clone_dir = Path(tmp) / "repo"
        try:
            subprocess.run(
                [
                    "git", "clone", "--depth", "1", "--branch", cleaned_ref, "--single-branch",
                    "--", cleaned_url, str(clone_dir),
                ],
                check=True,
                capture_output=True,
                env=git_env,
                timeout=60,
            )
        except subprocess.CalledProcessError as exc:
            # `--branch` only takes named refs; shallow-fetch exact commit/ref instead of full clone.
            shutil.rmtree(clone_dir, ignore_errors=True)
            clone_dir.mkdir(parents=True, exist_ok=True)
            try:
                subprocess.run(
                    ["git", "-C", str(clone_dir), "init", "-q"],
                    check=True,
                    capture_output=True,
                    env=git_env,
                    timeout=15,
                )
                subprocess.run(
                    ["git", "-C", str(clone_dir), "remote", "add", "--", "origin", cleaned_url],
                    check=True,
                    capture_output=True,
                    env=git_env,
                    timeout=15,
                )
                subprocess.run(
                    ["git", "-C", str(clone_dir), "fetch", "--depth", "1", "origin", "--", cleaned_ref],
                    check=True,
                    capture_output=True,
                    env=git_env,
                    timeout=60,
                )
                subprocess.run(
                    ["git", "-C", str(clone_dir), "checkout", "-q", "FETCH_HEAD"],
                    check=True,
                    capture_output=True,
                    env=git_env,
                    timeout=30,
                )
            except subprocess.CalledProcessError as exc2:
                raise ModuleFetchError(
                    f"git clone {cleaned_url}@{cleaned_ref} failed: {exc2.stderr.decode(errors='replace')}"
                ) from exc

        # Strip .git before resolving subpath so `.git` can never be archived.
        shutil.rmtree(clone_dir / ".git", ignore_errors=True)

        clone_root = clone_dir.resolve()
        target_dir = clone_root if not subpath else (clone_root / subpath).resolve()
        try:
            target_dir.relative_to(clone_root)
        except ValueError as exc:
            raise ModuleFetchError(f"subpath {subpath!r} escapes repository root") from exc

        if not target_dir.is_dir():
            raise ModuleFetchError(f"subpath {subpath!r} does not exist in {cleaned_url}@{cleaned_ref}")

        def _safe_tar_filter(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
            if tarinfo.issym() or tarinfo.islnk():
                return None
            return tarinfo

        buf = BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            tar.add(target_dir, arcname=".", recursive=True, filter=_safe_tar_filter)
        return buf.getvalue()


# ---------------------------------------------------------------------------
# Public fetchers
# ---------------------------------------------------------------------------


def fetch_terraform_registry(
    namespace: str, name: str, provider: str, version: str
) -> FetchResult:
    download_url = _resolve_registry_download_url(
        TERRAFORM_REGISTRY, namespace, name, provider, version
    )
    data = _download_archive(download_url)
    return FetchResult(
        tarball_bytes=data,
        sha256=_sha256(data),
        canonical_url=f"{TERRAFORM_REGISTRY}/modules/{namespace}/{name}/{provider}/{version}",
        upstream_version=version,
    )


def fetch_opentofu_registry(
    namespace: str, name: str, provider: str, version: str
) -> FetchResult:
    download_url = _resolve_registry_download_url(
        OPENTOFU_REGISTRY, namespace, name, provider, version
    )
    data = _download_archive(download_url)
    return FetchResult(
        tarball_bytes=data,
        sha256=_sha256(data),
        canonical_url=f"{OPENTOFU_REGISTRY}/modules/{namespace}/{name}/{provider}/{version}",
        upstream_version=version,
    )


def fetch_tfc_private(
    hostname: str,
    namespace: str,
    name: str,
    provider: str,
    version: str,
    token: str,
) -> FetchResult:
    base = f"https://{hostname}/api/registry/v1"
    auth = {"Authorization": f"Bearer {token}"}
    download_url = _resolve_registry_download_url(
        base, namespace, name, provider, version, auth_header=auth
    )
    data = _download_archive(download_url, auth_header=auth)
    return FetchResult(
        tarball_bytes=data,
        sha256=_sha256(data),
        canonical_url=f"{base}/modules/{namespace}/{name}/{provider}/{version}",
        upstream_version=version,
    )


def fetch_public_git(url: str, ref: str, subpath: str | None = None) -> FetchResult:
    data = _git_archive(url, ref, subpath)
    canonical = url
    if subpath:
        canonical = f"{url}//{subpath}"
    canonical = f"{canonical}?ref={ref}"
    return FetchResult(
        tarball_bytes=data,
        sha256=_sha256(data),
        canonical_url=canonical,
        upstream_version=ref,
        extracted_root=subpath or "",
    )


def verify_sha256(data: bytes, expected: str) -> None:
    actual = _sha256(data)
    if actual != expected:
        raise ModuleFetchError(
            f"Tarball SHA256 mismatch: expected {expected}, got {actual}"
        )
