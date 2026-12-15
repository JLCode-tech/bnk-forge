"""Shared paramiko primitives for SSH key loading and credential handling.

This module consolidates duplicated SSH key-loading logic from:
- services/bare_metal/ssh_session.py
- services/ssh_tunnel_manager.py
- services/ssh_service.py
- services/discovery_service.py

Key try-order is standardized: Ed25519 → RSA → ECDSA (modern → legacy).
"""

import base64
import hashlib
import hmac
import io
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import paramiko

if TYPE_CHECKING:
    from models.ssh_credential import SSHCredential

logger = logging.getLogger(__name__)

_TOFU_LOCK = threading.Lock()
_TOFU_HOST_FINGERPRINTS: dict[str, str] = {}


def compute_ssh_key_fingerprint(key: paramiko.PKey) -> str:
    """Return canonical OpenSSH ``SHA256:<base64-no-pad>`` fingerprint for *key*."""
    digest = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode("ascii").rstrip("=")
    return f"SHA256:{digest}"


def _matches_pinned_fingerprint(key: paramiko.PKey, expected: str) -> bool:
    raw = expected.strip()
    if not raw:
        return False
    key_bytes = key.asbytes()
    sha256_b64 = base64.b64encode(hashlib.sha256(key_bytes).digest()).decode("ascii").rstrip("=")
    sha256_hex = hashlib.sha256(key_bytes).hexdigest()
    candidates = [
        f"SHA256:{sha256_b64}",
        sha256_b64,
        f"sha256:{sha256_hex}",
        sha256_hex,
        f"{key.get_name()} {key.get_base64()}",
        key.get_base64(),
    ]
    # Also accept full OpenSSH known_hosts lines ("<host> <keytype> <base64> [comment]")
    parts = raw.split()
    if len(parts) >= 3 and parts[1].startswith(("ssh-", "ecdsa-")):
        raw = f"{parts[1]} {parts[2]}"
    elif len(parts) >= 2 and parts[0].startswith(("ssh-", "ecdsa-")):
        raw = f"{parts[0]} {parts[1]}"
    return any(hmac.compare_digest(raw, cand) for cand in candidates)


def clear_tofu_host_fingerprint(hostname: str | None = None) -> None:
    """Clear cached TOFU SSH host fingerprint(s) (e.g. after intentional DPU reflash or in tests)."""
    with _TOFU_LOCK:
        if hostname is None:
            _TOFU_HOST_FINGERPRINTS.clear()
        else:
            _TOFU_HOST_FINGERPRINTS.pop(hostname.strip().lower(), None)


class PinnedOrTofuHostKeyPolicy(paramiko.MissingHostKeyPolicy):
    """Enforce pinned SSH host-key fingerprint when present, else Trust-On-First-Use (TOFU)."""

    def __init__(
        self,
        known_host_fingerprint: str | None = None,
        on_tofu_fingerprint: Callable[[str, str], None] | None = None,
    ) -> None:
        self.known_host_fingerprint = (known_host_fingerprint or "").strip() or None
        self.on_tofu_fingerprint = on_tofu_fingerprint

    def missing_host_key(self, client: paramiko.SSHClient, hostname: str, key: paramiko.PKey) -> None:
        actual_fp = compute_ssh_key_fingerprint(key)
        norm_host = (hostname or "").strip().lower()

        if self.known_host_fingerprint:
            if not _matches_pinned_fingerprint(key, self.known_host_fingerprint):
                raise paramiko.SSHException(
                    f"SSH host-key verification failed for {hostname}: "
                    f"expected {self.known_host_fingerprint}, got {actual_fp}"
                )
        elif norm_host:
            with _TOFU_LOCK:
                recorded = _TOFU_HOST_FINGERPRINTS.get(norm_host)
                if recorded is None:
                    _TOFU_HOST_FINGERPRINTS[norm_host] = actual_fp
                    first_use = True
                else:
                    first_use = False
            if not first_use and not hmac.compare_digest(recorded, actual_fp):
                raise paramiko.SSHException(
                    f"SSH TOFU host-key mismatch for {hostname}: "
                    f"previously trusted {recorded}, got {actual_fp}"
                )
            if first_use and self.on_tofu_fingerprint is not None:
                self.on_tofu_fingerprint(hostname, actual_fp)

        host_keys = getattr(client, "_host_keys", None)
        if host_keys is not None:
            host_keys.add(hostname, key.get_name(), key)


def configure_ssh_host_key_policy(
    client: paramiko.SSHClient,
    *,
    known_host_fingerprint: str | None = None,
    on_tofu_fingerprint: Callable[[str, str], None] | None = None,
) -> PinnedOrTofuHostKeyPolicy:
    """Attach :class:`PinnedOrTofuHostKeyPolicy` to *client* instead of unconditional AutoAddPolicy."""
    policy = PinnedOrTofuHostKeyPolicy(
        known_host_fingerprint=known_host_fingerprint,
        on_tofu_fingerprint=on_tofu_fingerprint,
    )
    client.set_missing_host_key_policy(policy)
    return policy


def load_private_key_from_content(
    content: str,
    passphrase: str | None = None,
) -> paramiko.PKey:
    """Load a private key from string content (PEM/OpenSSH format).

    Args:
        content: Private key content as string
        passphrase: Optional passphrase for encrypted keys

    Returns:
        paramiko.PKey instance

    Raises:
        paramiko.SSHException: If key cannot be loaded as any supported type

    Try-order: Ed25519 → RSA → ECDSA (preferred → legacy)
    """
    key_file = io.StringIO(content)

    # Try Ed25519 first (modern, preferred)
    try:
        key_file.seek(0)
        return paramiko.Ed25519Key.from_private_key(key_file, password=passphrase)
    except (paramiko.SSHException, ValueError):
        pass

    # Try RSA (common, legacy)
    try:
        key_file.seek(0)
        return paramiko.RSAKey.from_private_key(key_file, password=passphrase)
    except (paramiko.SSHException, ValueError):
        pass

    # Try ECDSA (less common)
    try:
        key_file.seek(0)
        return paramiko.ECDSAKey.from_private_key(key_file, password=passphrase)
    except (paramiko.SSHException, ValueError):
        pass

    raise paramiko.SSHException(
        "Unable to load private key: not a valid Ed25519, RSA, or ECDSA key"
    )


def load_private_key_from_file(
    path: str | Path,
    passphrase: str | None = None,
) -> paramiko.PKey:
    """Load a private key from a file path.

    Args:
        path: Path to private key file
        passphrase: Optional passphrase for encrypted keys

    Returns:
        paramiko.PKey instance

    Raises:
        paramiko.SSHException: If key cannot be loaded as any supported type
        FileNotFoundError: If key file doesn't exist

    Try-order: Ed25519 → RSA → ECDSA (preferred → legacy)
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Private key file not found: {path}")

    password = passphrase if passphrase else None

    # Try Ed25519 first (modern, preferred)
    try:
        return paramiko.Ed25519Key.from_private_key_file(str(path), password=password)
    except (paramiko.SSHException, ValueError):
        pass

    # Try RSA (common, legacy)
    try:
        return paramiko.RSAKey.from_private_key_file(str(path), password=password)
    except (paramiko.SSHException, ValueError):
        pass

    # Try ECDSA (less common)
    try:
        return paramiko.ECDSAKey.from_private_key_file(str(path), password=password)
    except (paramiko.SSHException, ValueError):
        pass

    raise paramiko.SSHException(
        f"Unable to load private key from {path}: not a valid Ed25519, RSA, or ECDSA key"
    )


def decrypt_ssh_credential(credential: "SSHCredential") -> dict:
    """Decrypt an SSHCredential into a connection-ready dict.

    Args:
        credential: SSHCredential ORM model instance

    Returns:
        Dict with keys:
        - username: str
        - port: int
        - host: str | None (from credential, may be None if caller provides host separately)
        - auth_type: "key" | "password"
        - password: str | None (decrypted)
        - private_key_content: str | None (decrypted key string)
        - key_passphrase: str | None (decrypted)

    Preference: key auth over password when both are present.
    """
    from core.encryption import decrypt_value

    result = {
        "username": credential.username,
        "port": credential.port or 22,
        "host": credential.host,
        "auth_type": credential.auth_type or "key",
        "password": None,
        "private_key_content": None,
        "key_passphrase": None,
        "known_host_fingerprint": getattr(credential, "known_host_fingerprint", None),
    }

    # Decrypt password if present
    if credential.password_encrypted:
        try:
            result["password"] = decrypt_value(str(credential.password_encrypted))
        except Exception as e:
            logger.warning("Failed to decrypt SSH credential password: %s", e)

    # Decrypt private key if present
    if credential.private_key_encrypted:
        try:
            result["private_key_content"] = decrypt_value(str(credential.private_key_encrypted))
        except Exception as e:
            logger.warning("Failed to decrypt SSH credential private key: %s", e)

    # Decrypt key passphrase if present
    if credential.key_passphrase_encrypted:
        try:
            result["key_passphrase"] = decrypt_value(str(credential.key_passphrase_encrypted))
        except Exception as e:
            logger.warning("Failed to decrypt SSH credential key passphrase: %s", e)

    # Determine effective auth type
    if result["private_key_content"]:
        result["auth_type"] = "key"
    elif result["password"]:
        result["auth_type"] = "password"

    return result
