"""Canonical BNK credential normalization and fail-closed structural preflight (GAP E1).

Single source of truth for the two special BNK credentials every surface accepts:

``cne_pull_secret`` (FAR pull secret)
    Accepts raw or base64 GCP service-account JSON, and raw or base64
    ``dockerconfigjson``. Always emits one canonical base64 ``dockerconfigjson``
    (compact, key-sorted JSON). Service-account keys are wrapped for
    ``repo.f5.com`` via :meth:`ContainerRegistryService.build_far_dockerconfigjson`.
    The output is idempotent: normalizing it again returns the same bytes, so a
    value is never encoded twice.

``jwt_token`` (BNK / CWC license token)
    Strips whitespace and an optional ``Bearer`` prefix. Requires a three-segment
    JWS with a JSON header that declares ``alg``, a JSON payload, a non-empty
    signature, and an ``exp`` (if present) that is numeric and in the future.

This is structural validation only. It never contacts CWC or FAR and never marks
anything as licensed. Error messages are fixed strings and never echo credential
bytes.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import logging
import math
import re
import tarfile
import time
from typing import Any

from core.errors import BadRequestError

logger = logging.getLogger(__name__)

FAR_REGISTRY_HOST = "repo.f5.com"
CNE_PULL_SECRET = "cne_pull_secret"
JWT_TOKEN = "jwt_token"
SPECIAL_CREDENTIAL_NAMES: frozenset[str] = frozenset({CNE_PULL_SECRET, JWT_TOKEN})

_SA_REQUIRED_FIELDS = ("project_id", "client_email", "private_key")
_PLACEHOLDERS = frozenset(
    {"bad", "todo", "tbd", "changeme", "change_me", "placeholder", "none", "null", "test", "xxx",
     "dummy", "fixme", "replace_me", "secret", "token", "n/a", "[redacted]"}
)
_B64URL_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")
_B64_STD_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_URLSAFE_TO_STD = str.maketrans("-_", "+/")
_ERROR_CODES = {CNE_PULL_SECRET: "INVALID_CNE_PULL_SECRET", JWT_TOKEN: "INVALID_JWT_TOKEN"}


class CredentialFormatError(BadRequestError):
    """A special credential failed structural preflight (HTTP 400, sanitized reason)."""

    def __init__(self, name: str, reason: str):
        self.reason = reason
        super().__init__(
            f"Invalid {name}: {reason}",
            code=_ERROR_CODES.get(name, "INVALID_CREDENTIAL"),
            details={"secret_name": name, "reason": reason},
        )


def _reject_placeholder(name: str, text: str) -> None:
    # Short values that are not placeholders still fail the structural checks below.
    if text.strip().lower() in _PLACEHOLDERS:
        raise CredentialFormatError(name, "value is a placeholder, not a real credential")


def _b64decode_strict(text: str) -> bytes | None:
    """Strictly decode standard OR URL-safe base64 (never a mix); ``None`` when invalid."""
    compact = "".join(text.split())
    if not _B64_STD_RE.match(compact):
        if not _B64URL_SEGMENT_RE.match(compact):
            return None
        compact = compact.translate(_URLSAFE_TO_STD)
    try:
        return base64.b64decode(compact + "=" * (-len(compact) % 4), validate=True)
    except (binascii.Error, ValueError):
        return None


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token}")


def _json_object(text: str) -> dict | None:
    try:
        parsed = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _canonical_b64(document: dict) -> str:
    return base64.b64encode(json.dumps(document, separators=(",", ":"), sort_keys=True).encode("utf-8")).decode("ascii")


def _validate_service_account(name: str, sa: dict) -> None:
    if sa.get("type") != "service_account":
        raise CredentialFormatError(name, "embedded key is not a GCP service_account JSON key")
    missing = [f for f in _SA_REQUIRED_FIELDS if not (isinstance(sa.get(f), str) and sa[f].strip())]
    if missing:
        raise CredentialFormatError(name, f"GCP service account JSON is missing required fields: {', '.join(missing)}")
    if "PRIVATE KEY" not in sa["private_key"]:
        raise CredentialFormatError(name, "GCP service account private_key is not a PEM private key")


def _canonical_registry_entry(name: str, host: Any, entry: Any) -> dict:
    """Validate one ``auths`` entry and return it with consistent username/password/auth."""
    if not isinstance(host, str) or not host.strip():
        raise CredentialFormatError(name, "auths contains an empty registry host")
    if not isinstance(entry, dict):
        raise CredentialFormatError(name, f"auths entry for '{host}' must be an object")
    username, password = entry.get("username"), entry.get("password")
    if entry.get("auth"):
        decoded = _b64decode_strict(str(entry["auth"]))
        try:
            pair = decoded.decode("utf-8") if decoded is not None else ""
        except UnicodeDecodeError:
            pair = ""
        if ":" not in pair:
            raise CredentialFormatError(name, f"auths entry for '{host}' has an undecodable 'auth' value")
        auth_user, auth_pass = pair.split(":", 1)
        if username not in (None, auth_user) or password not in (None, auth_pass):
            raise CredentialFormatError(name, f"auths entry for '{host}' has 'auth' conflicting with username/password")
        username, password = auth_user, auth_pass
    if not (isinstance(username, str) and username and isinstance(password, str) and password):
        raise CredentialFormatError(name, f"auths entry for '{host}' needs 'auth' or 'username'+'password'")
    if username in ("_json_key", "_json_key_base64"):
        key_text = password
        if username == "_json_key_base64":
            raw = _b64decode_strict(password)
            key_text = raw.decode("utf-8", errors="replace") if raw is not None else ""
        sa = _json_object(key_text)
        if sa is None:
            raise CredentialFormatError(name, f"auths entry for '{host}' embeds an invalid service account JSON key")
        _validate_service_account(name, sa)
    # PKG-E-06: always carry "auth" so consumers reading only auths[host]["auth"] (helm login) work.
    auth = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return {**entry, "username": username, "password": password, "auth": auth}


def _normalize_pull_secret_document(name: str, document: dict) -> str:
    if document.get("type") == "service_account":
        from services.container_registry_service import ContainerRegistryService

        _validate_service_account(name, document)
        sa_json = json.dumps(document, separators=(",", ":"))
        wrapped = ContainerRegistryService.build_far_dockerconfigjson(FAR_REGISTRY_HOST, sa_json)
        return _canonical_b64(json.loads(base64.b64decode(wrapped)))
    auths = document.get("auths")
    if not isinstance(auths, dict) or not auths:
        raise CredentialFormatError(name, "JSON must be a dockerconfigjson with a non-empty 'auths' object or a GCP service_account key")
    canonical = {host.strip(): _canonical_registry_entry(name, host, entry) for host, entry in auths.items()}
    if len(canonical) != len(auths):
        raise CredentialFormatError(name, "auths contains duplicate registry hosts")
    return _canonical_b64({**document, "auths": canonical})


def normalize_cne_pull_secret(value: Any) -> str:
    """Normalize any accepted FAR pull-secret format into canonical base64 dockerconfigjson."""
    if not isinstance(value, str) or not value.strip():
        raise CredentialFormatError(CNE_PULL_SECRET, "value is empty")
    raw = value.strip()
    _reject_placeholder(CNE_PULL_SECRET, raw)
    document = _json_object(raw) if raw.startswith("{") else None
    if document is None:
        if raw.startswith("{"):
            raise CredentialFormatError(CNE_PULL_SECRET, "value is not valid JSON")
        decoded = _b64decode_strict(raw)
        if decoded is None:
            raise CredentialFormatError(CNE_PULL_SECRET, "value is neither JSON nor valid base64")
        try:
            document = _json_object(decoded.decode("utf-8"))
        except UnicodeDecodeError:
            document = None
        if document is None:
            raise CredentialFormatError(CNE_PULL_SECRET, "base64 content does not decode to a JSON object")
    wrapped_inner = document.get(CNE_PULL_SECRET)
    if set(document) == {CNE_PULL_SECRET} and isinstance(wrapped_inner, str):
        return normalize_cne_pull_secret(wrapped_inner)
    return _normalize_pull_secret_document(CNE_PULL_SECRET, document)


def _decode_jws_json(segment: str, label: str) -> dict:
    raw = _b64decode_strict(segment) if _B64URL_SEGMENT_RE.match(segment) else None
    try:
        parsed = _json_object(raw.decode("utf-8")) if raw is not None else None
    except UnicodeDecodeError:
        parsed = None
    if parsed is None:
        raise CredentialFormatError(JWT_TOKEN, f"JWT {label} is not base64url-encoded JSON")
    return parsed


def normalize_jwt_token(value: Any, *, now: float | None = None) -> str:
    """Validate a license JWT structurally and return the bare compact token."""
    if not isinstance(value, str) or not value.strip():
        raise CredentialFormatError(JWT_TOKEN, "value is empty")
    token = value.strip()
    if token.startswith("{"):
        wrapper = _json_object(token) or {}
        token = next((wrapper[k].strip() for k in (JWT_TOKEN, "jwt", "token") if isinstance(wrapper.get(k), str)), "")
    if token[:7].lower() == "bearer ":
        token = token[7:].strip()
    _reject_placeholder(JWT_TOKEN, token)
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        raise CredentialFormatError(JWT_TOKEN, "JWT must have three dot-separated segments (header.payload.signature), all non-empty")
    if not _B64URL_SEGMENT_RE.match(parts[2]):
        raise CredentialFormatError(JWT_TOKEN, "JWT signature segment is not base64url")
    header = _decode_jws_json(parts[0], "header")
    if not (isinstance(header.get("alg"), str) and header["alg"].strip()):
        raise CredentialFormatError(JWT_TOKEN, "JWT header must declare a non-empty 'alg'")
    if header["alg"].strip().lower() == "none":
        raise CredentialFormatError(JWT_TOKEN, "JWT header 'alg' must not be 'none' (unsecured JWS)")
    payload = _decode_jws_json(parts[1], "payload")
    if "exp" in payload:
        exp = payload["exp"]
        if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
            raise CredentialFormatError(JWT_TOKEN, "JWT 'exp' claim must be numeric")
        if float(exp) <= (time.time() if now is None else now):
            raise CredentialFormatError(JWT_TOKEN, "JWT license token is expired (exp claim is in the past)")
    return token


def special_credential_name(name: str | None, target_variable_name: str | None = None) -> str | None:
    """The special BNK credential a secret feeds (its target variable wins over its name)."""
    for candidate in (target_variable_name, name):
        if isinstance(candidate, str) and candidate.strip() in SPECIAL_CREDENTIAL_NAMES:
            return candidate.strip()
    return None


def normalize_special_credential(name: str | None, value: Any) -> Any:
    """Strictly normalize ``value`` when ``name`` is a special credential; pass anything else through."""
    if name == CNE_PULL_SECRET:
        return normalize_cne_pull_secret(value)
    if name == JWT_TOKEN:
        return normalize_jwt_token(value)
    return value


def validate_credential(name: str, value: Any) -> tuple[bool, str | None]:
    """Non-raising structural preflight: ``(ok, sanitized_reason)``."""
    try:
        normalize_special_credential(name, value)
    except CredentialFormatError as exc:
        return False, exc.reason
    return True, None


def normalize_runtime_credential(name: str, value: Any) -> Any:
    """Runtime (execution-time) canonicalization.

    Deploy preflight is the fail-closed gate; at execution time a legacy value
    that cannot be canonicalized is passed through whitespace-stripped so an
    already-running stack is not broken mid-flight. Nothing about the value is
    logged.
    """
    if name not in SPECIAL_CREDENTIAL_NAMES or not isinstance(value, str):
        return value
    try:
        return normalize_special_credential(name, value)
    except CredentialFormatError as exc:
        logger.warning("Runtime %s failed canonical normalization (%s); passing through", name, exc.reason)
    stripped = value.strip()
    wrapper = _json_object(stripped) if stripped.startswith("{") else None
    if name == JWT_TOKEN:
        inner = next((wrapper[k] for k in (JWT_TOKEN, "jwt", "token") if isinstance((wrapper or {}).get(k), str)), None)
        return inner.strip() if inner else stripped
    if wrapper is not None and isinstance(wrapper.get(CNE_PULL_SECRET), str):
        stripped = wrapper[CNE_PULL_SECRET].strip()
    if stripped.startswith("{"):
        return base64.b64encode(stripped.encode("utf-8")).decode("ascii")
    return "".join(stripped.split())


def _text_candidates(text: str) -> list[str]:
    """Candidate credential strings embedded in an uploaded JSON/YAML/env/CLI snippet."""
    out: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("auths"), dict) or node.get("type") == "service_account":
                out.append(json.dumps(node))
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)
        elif isinstance(node, str) and node.strip():
            out.append(node.strip())

    parsed: Any = None
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        parsed = None
    if parsed is not None:
        walk(parsed)
    for line in text.splitlines():
        for sep in ("=", ":"):
            if sep in line:
                tail = line.split(sep, 1)[1].strip().strip(",").strip('"').strip("'")
                if tail:
                    out.append(tail)
    return out


def _tarball_texts(content: bytes) -> list[str]:
    try:
        with tarfile.open(fileobj=io.BytesIO(content), mode="r:*") as tar:
            members = sorted(
                (m for m in tar.getmembers() if m.isfile()),
                key=lambda m: (
                    0 if "cne" in m.name.lower() or "pull" in m.name.lower() else 1,
                    0 if m.name.lower().endswith((".json", ".txt")) else 1,
                    -m.size,
                ),
            )
            texts = []
            for member in members:
                handle = tar.extractfile(member)
                data = handle.read() if handle else b""
                if data:
                    texts.append(data.decode("utf-8", errors="ignore"))
            return texts
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise CredentialFormatError(CNE_PULL_SECRET, "uploaded FAR archive could not be read") from exc


def normalize_special_credential_upload(name: str, filename: str | None, content: bytes) -> str:
    """Normalize an uploaded special credential file (FAR ``.tgz``/``.tar``/JSON/text, or JWT text)."""
    if name not in SPECIAL_CREDENTIAL_NAMES:
        raise BadRequestError(f"Unsupported special secret '{name}'", code="INVALID_SECRET_KIND")
    if name == CNE_PULL_SECRET and (filename or "").strip().lower().endswith((".tgz", ".tar.gz", ".tar")):
        first_error: CredentialFormatError | None = None
        for text in _tarball_texts(content):
            try:
                return extract_special_credential_from_text(name, text)
            except CredentialFormatError as exc:
                first_error = first_error or exc
        raise first_error or CredentialFormatError(name, "uploaded FAR archive contains no credential")
    return extract_special_credential_from_text(name, content.decode("utf-8", errors="ignore"))


def extract_special_credential_from_text(name: str, raw_text: str) -> str:
    """Extract + canonically normalize a special credential from uploaded text (fail-closed)."""
    text = (raw_text or "").strip()
    if not text:
        raise CredentialFormatError(name, "uploaded payload is empty")
    try:
        return normalize_special_credential(name, text)
    except CredentialFormatError as first_error:
        for candidate in _text_candidates(text):
            try:
                return normalize_special_credential(name, candidate)
            except CredentialFormatError:
                continue
        raise first_error
