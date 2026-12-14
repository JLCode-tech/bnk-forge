"""OCI registry session helper for ReleaseSource live-fetch (ADR-494).

Provides a context manager that logs in to the OCI/mirror registry ONCE per
call, reusing a temporary registry config file across list + pull operations,
and cleaning it up in the finally block.

Security contract:
- The decrypted credential is passed via subprocess stdin, never via argv or
  environment variables (multi-threaded uvicorn → concurrent-sync collision if
  os.environ is mutated).
- The temp config dir is removed in the finally block regardless of outcome.
- The credential is never included in log messages or error strings returned
  to API callers.
- Per-call tempfile.mkdtemp() ensures uniqueness across concurrent requests.

Credential shape detection (mirrors bnk_ssh_base.py:400-421):
  - If the stored credential (after decryption) is a base64 string that decodes
    to JSON containing "auths" → it is a dockerconfigjson blob; extract user:pass.
  - Otherwise → treat as a raw base64-encoded GCP SA key; use
    username="_json_key_base64" with the base64 blob as password.
"""

import base64
import json
import logging
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from core.encryption import decrypt_value  # module-level import for patchability

if TYPE_CHECKING:
    from models.release_source import ReleaseSource

logger = logging.getLogger(__name__)

# Fixed registry host for OCI-kind sources (repo.f5.com).
OCI_HOST = "repo.f5.com"

# OCI repo path for the BNK manifest chart — same for oci and mirror kinds.
MANIFEST_REPO_PATH = "release/f5-bigip-k8s-manifest"

# Subprocess timeout (seconds) for network operations.
_LOGIN_TIMEOUT = 60
_TAGS_TIMEOUT = 60
_PULL_TIMEOUT = 180


def _host_for(source: "ReleaseSource") -> str:
    """Return the registry hostname for the given source.

    oci → fixed OCI_HOST ("repo.f5.com").
    mirror → parse host from source.url (strip scheme and path components).
    """
    if source.kind == "oci":
        return OCI_HOST
    url = (source.url or "").strip()
    for prefix in ("oci://", "https://", "http://"):
        if url.startswith(prefix):
            url = url[len(prefix):]
    return url.split("/")[0] or OCI_HOST


def _detect_credential(cred: str) -> tuple[str, str]:
    """Return (username, password) for helm registry login and HTTPS OCI APIs.

    Credential shapes:
    1. Raw GCP SA key JSON (contains `"type": "service_account"` and `"private_key"`)
       → base64-encode cleanly and return ("_json_key_base64", b64_json).
    2. Raw dockerconfigjson with `"auths"` → extract user:pass from first auth entry.
    3. Base64-encoded dockerconfigjson with `"auths"` → extract user:pass from first auth entry.
    4. Base64 SA key JSON → username="_json_key_base64", password=cred.

    Falls back to the SA key shape on any decoding / parse error.
    """
    stripped = (cred or "").strip()

    def _extract_auths(data: dict) -> tuple[str, str] | None:
        auths = data.get("auths")
        if not isinstance(auths, dict):
            return None
        for _host_key, auth_data in auths.items():
            if not isinstance(auth_data, dict):
                continue
            if "auth" in auth_data and auth_data["auth"]:
                user_pass = base64.b64decode(auth_data["auth"]).decode("utf-8")
                username, _, password = user_pass.partition(":")
                return username, password
            if auth_data.get("username") and auth_data.get("password"):
                return str(auth_data["username"]), str(auth_data["password"])
        return None

    if stripped.startswith("{"):
        try:
            raw_obj = json.loads(stripped)
            if isinstance(raw_obj, dict):
                if raw_obj.get("type") == "service_account" and raw_obj.get("private_key"):
                    encoded = base64.b64encode(stripped.encode("utf-8")).decode("ascii")
                    return "_json_key_base64", encoded
                parsed_auth = _extract_auths(raw_obj)
                if parsed_auth is not None:
                    return parsed_auth
        except Exception:
            pass

    try:
        # Pad the base64 string to avoid binascii.Error on missing padding.
        decoded_bytes = base64.b64decode(stripped + "==")
        decoded_str = decoded_bytes.decode("utf-8")
        if '"auths"' in decoded_str:
            data = json.loads(decoded_str)
            parsed_auth = _extract_auths(data)
            if parsed_auth is not None:
                return parsed_auth
    except Exception:
        pass  # Fall through to SA key shape.

    # Raw base64 SA key: helm accepts it as the password with _json_key_base64 user.
    return "_json_key_base64", stripped


_SEMVER_TAG_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:-ehf-(\d+))?(?:-([0-9]+[0-9A-Za-z.-]*))?$",
    re.IGNORECASE,
)


def _tag_sort_key(tag: str) -> tuple[int, ...]:
    """Sort stable tags descending by (major, minor, patch, build_nums...)."""
    m = _SEMVER_TAG_RE.match(tag.strip())
    if not m:
        return (0, 0, 0)
    base = [int(m.group(1)), int(m.group(2)), int(m.group(3))]
    base.append(int(m.group(4) or 0))
    base.extend(int(part) for part in re.findall(r"\d+", m.group(5) or ""))
    return tuple(base)


def resolve_manifest_tag(tags: list[str], selector: str | None = None) -> str | None:
    """Resolve a selector ('2.4', 'latest', '2.4.3', or build tag) from OCI tags."""
    cleaned_tags = [t.strip() for t in tags if t and t.strip()]
    if not cleaned_tags:
        return None

    stable = [t for t in cleaned_tags if _SEMVER_TAG_RE.match(t)]
    ga_tags = [t for t in stable if "-ehf-" not in t.lower()]
    sel = (selector or "").strip()

    if not sel or sel.lower() in {"latest", "auto", "default"}:
        if not ga_tags:
            return None
        return max(ga_tags, key=_tag_sort_key)

    # Only build identities get exact precedence; canonical patch selectors
    # resolve to the newest build even if a canonical alias tag is also listed.
    if "-" in sel and sel in cleaned_tags and not re.match(r"^v?\d+\.\d+\.\d+-ehf-\d+$", sel, re.IGNORECASE):
        return sel
    ehf_match = re.match(r"^v?(\d+\.\d+\.\d+-ehf-\d+)$", sel, re.IGNORECASE)
    if ehf_match:
        prefix = ehf_match.group(1)
        candidates = [t for t in stable if t.lstrip("v") == prefix or t.lstrip("v").startswith(f"{prefix}-")]
        return max(candidates, key=_tag_sort_key) if candidates else None

    # Minor track selector: "2.4" or "2.4.x"
    minor_match = re.match(r"^v?(\d+\.\d+)(?:\.x)?$", sel)
    if minor_match:
        prefix = f"{minor_match.group(1)}."
        candidates = [t for t in ga_tags if t.lstrip("v").startswith(prefix)]
        if candidates:
            return max(candidates, key=_tag_sort_key)
        return None

    # Patch selector without build suffix: "2.4.3" -> "2.4.3" or newest "2.4.3-<build>"
    patch_match = re.match(r"^v?(\d+\.\d+\.\d+)$", sel)
    if patch_match:
        base_ver = patch_match.group(1)
        candidates = [
            t
            for t in ga_tags
            if t.lstrip("v") == base_ver or t.lstrip("v").startswith(f"{base_ver}-")
        ]
        if candidates:
            return max(candidates, key=_tag_sort_key)
    return None


class OciRegistrySession:
    """Single-login session against an OCI registry.

    Do not instantiate directly — use registry_session() instead.
    """

    def __init__(
        self,
        host: str,
        config_dir: str,
        username: str = "",
        password: str = "",
    ) -> None:
        self._host = host
        self._config_file = str(Path(config_dir) / "config.json")
        self._username = username
        self._password = password
        self.last_manifest_digest: str | None = None

    def _list_tags_via_https(self) -> list[str]:
        """Query OCI Distribution v2 /_token + /v2/.../tags/list over HTTPS."""
        basic_raw = f"{self._username}:{self._password}".encode()
        basic_hdr = "Basic " + base64.b64encode(basic_raw).decode("ascii")
        tags_url = f"https://{self._host}/v2/{MANIFEST_REPO_PATH}/tags/list?n=500"

        token: str | None = None
        token_url = (
            f"https://{self._host}/_token?"
            + urllib.parse.urlencode(
                {
                    "service": self._host,
                    "scope": f"repository:{MANIFEST_REPO_PATH}:pull",
                }
            )
        )
        try:
            req = urllib.request.Request(token_url, headers={"Authorization": basic_hdr})
            with urllib.request.urlopen(req, timeout=_TAGS_TIMEOUT) as resp:
                tok_data = json.loads(resp.read().decode("utf-8"))
                token = tok_data.get("token") or tok_data.get("access_token")
        except urllib.error.HTTPError:
            token = None

        auth_hdr = f"Bearer {token}" if token else basic_hdr
        req_tags = urllib.request.Request(tags_url, headers={"Authorization": auth_hdr})
        try:
            with urllib.request.urlopen(req_tags, timeout=_TAGS_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return [str(t).strip() for t in (data.get("tags") or []) if str(t).strip()]
        except urllib.error.HTTPError as err:
            if err.code == 401 and "www-authenticate" in {k.lower() for k in err.headers.keys()}:
                www_auth = err.headers.get("WWW-Authenticate", "")
                realm_m = re.search(r'realm="([^"]+)"', www_auth)
                if realm_m:
                    realm_url = realm_m.group(1)
                    parsed_realm = urllib.parse.urlparse(realm_url)
                    realm_host = (parsed_realm.hostname or "").lower()
                    expected_host = self._host.split(":", 1)[0].lower()
                    host_parts = expected_host.split(".")
                    parent_suffix = "." + ".".join(host_parts[-2:]) if len(host_parts) >= 2 else ""
                    trusted_realm = parsed_realm.scheme == "https" and bool(realm_host) and (
                        realm_host == expected_host
                        or (bool(parent_suffix) and realm_host.endswith(parent_suffix))
                    )
                    if not trusted_realm:
                        raise RuntimeError(
                            f"Refusing to send credentials to untrusted OCI auth realm {realm_url!r}"
                        ) from err
                    params = {}
                    for key in ("service", "scope"):
                        km = re.search(rf'{key}="([^"]+)"', www_auth)
                        if km:
                            params[key] = km.group(1)
                    sep = "&" if "?" in realm_url else "?"
                    dyn_url = realm_url + (sep + urllib.parse.urlencode(params) if params else "")
                    dyn_req = urllib.request.Request(dyn_url, headers={"Authorization": basic_hdr})
                    with urllib.request.urlopen(dyn_req, timeout=_TAGS_TIMEOUT) as resp:
                        tok_data = json.loads(resp.read().decode("utf-8"))
                        token = tok_data.get("token") or tok_data.get("access_token")
                    if token:
                        req_tags2 = urllib.request.Request(
                            tags_url, headers={"Authorization": f"Bearer {token}"}
                        )
                        with urllib.request.urlopen(req_tags2, timeout=_TAGS_TIMEOUT) as resp2:
                            data = json.loads(resp2.read().decode("utf-8"))
                            return [str(t).strip() for t in (data.get("tags") or []) if str(t).strip()]
            raise

    def list_tags(self) -> list[str]:
        """List tags for the manifest repo via HTTPS OCI v2, falling back to oras."""
        if self._username and self._password:
            try:
                return self._list_tags_via_https()
            except Exception as exc:
                logger.debug("HTTPS OCI v2 tag listing failed for %s (%s); falling back to oras", self._host, exc)

        result = subprocess.run(
            [
                "oras",
                "repo",
                "tags",
                "--registry-config",
                self._config_file,
                f"{self._host}/{MANIFEST_REPO_PATH}",
            ],
            capture_output=True,
            text=True,
            timeout=_TAGS_TIMEOUT,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"oras repo tags failed (exit {result.returncode}): {result.stderr[:300]}"
            )
        return [t.strip() for t in result.stdout.strip().splitlines() if t.strip()]

    def pull_manifest_yaml(self, tag: str) -> str:
        """Pull the manifest Helm chart for *tag* and return the manifest YAML text.

        Uses helm pull --untar into a per-call temp dir, then finds the manifest
        YAML file (not Chart.yaml / values.yaml) and returns its content.

        Raises RuntimeError if the pull fails or no manifest YAML is found.
        """
        self.last_manifest_digest = None
        workdir = tempfile.mkdtemp(prefix="bnk-manifest-")
        try:
            result = subprocess.run(
                [
                    "helm",
                    "pull",
                    f"oci://{self._host}/{MANIFEST_REPO_PATH}",
                    "--version",
                    tag,
                    "--registry-config",
                    self._config_file,
                    "--untar",
                    "--destination",
                    workdir,
                ],
                capture_output=True,
                text=True,
                timeout=_PULL_TIMEOUT,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"helm pull {tag!r} failed (exit {result.returncode}): {result.stderr[:300]}"
                )

            digest_match = re.search(r"Digest:\s*(sha256:[0-9a-fA-F]{64})", result.stdout + result.stderr)
            if digest_match:
                self.last_manifest_digest = digest_match.group(1).lower()

            # Locate the manifest YAML: prefer files with "manifest" in the name,
            # excluding Chart.yaml and values.yaml (chart metadata, not release data).
            # Both lists are sorted so file selection is deterministic across filesystems.
            _excluded = {"Chart.yaml", "values.yaml"}
            candidates = sorted(
                p
                for p in Path(workdir).rglob("*.yaml")
                if p.name not in _excluded and "manifest" in p.name.lower()
            )
            if not candidates:
                # Fallback: any yaml that is not chart metadata.
                candidates = sorted(
                    p for p in Path(workdir).rglob("*.yaml") if p.name not in _excluded
                )
            if not candidates:
                raise RuntimeError(
                    f"No manifest YAML found in chart for tag {tag!r}"
                )

            return candidates[0].read_text()
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


@contextmanager
def registry_session(source: "ReleaseSource") -> Generator[OciRegistrySession, None, None]:
    """Context manager: decrypt credential, login once, yield a session, cleanup.

    Usage::

        with registry_session(source) as sess:
            tags = sess.list_tags()
            yaml = sess.pull_manifest_yaml("2.2.1-3.2226.0-0.0.511")

    The temp config dir (holding config.json with the registry token) is
    removed in the finally block regardless of outcome.
    """
    host = _host_for(source)
    config_dir = tempfile.mkdtemp(prefix="bnk-registry-")
    try:
        if not source.credential_encrypted:
            raise RuntimeError(
                f"Release source {source.id!r} has no stored credential"
            )

        cred = decrypt_value(source.credential_encrypted)
        if not cred:
            raise RuntimeError(
                f"Credential decryption returned empty value for source {source.id!r}"
            )

        username, password = _detect_credential(cred)

        config_file = str(Path(config_dir) / "config.json")
        result = subprocess.run(
            [
                "helm",
                "registry",
                "login",
                "--registry-config",
                config_file,
                "-u",
                username,
                "--password-stdin",
                host,
            ],
            input=password.encode(),
            capture_output=True,
            timeout=_LOGIN_TIMEOUT,
        )
        if result.returncode != 0:
            stderr = result.stderr.decode(errors="replace")[:300]
            raise RuntimeError(
                f"helm registry login to {host!r} failed (exit {result.returncode}): {stderr}"
            )

        yield OciRegistrySession(
            host=host,
            config_dir=config_dir,
            username=username,
            password=password,
        )
    finally:
        # Remove the temp config dir — no credential lingers on disk.
        shutil.rmtree(config_dir, ignore_errors=True)
