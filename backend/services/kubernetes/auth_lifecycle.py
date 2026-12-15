"""
2-Phase Cluster Auth Lifecycle: Kubeconfig Introspection & 24/7 ServiceAccount Handoff.

Classifies cluster steady-state authentication without logging secrets:
  - ``outbound_agent``    : bnk-forge-agent / operator connected or enrolled over WSS :443
  - ``service_account``   : static cluster-scoped K8s ServiceAccount bearer token (bnk-forge-sa)
  - ``static_kubeconfig`` : static client certificate or opaque non-ephemeral token
  - ``ephemeral_exec``    : CLI exec plugin (aws, kubelogin, gke-gcloud-auth-plugin, oc, ...)
                            or short-lived cloud/OIDC session token

Provides ``bootstrap_service_account_kubeconfig`` and zero-downtime token rotation:
  1. Uses the bootstrap credential once to idempotently ensure:
     - ServiceAccount ``bnk-forge-sa`` (in ``f5-cne-system`` if present, else ``kube-system``)
     - ClusterRoleBinding ``bnk-forge-sa-admin`` -> ``cluster-admin``
     - Secret ``bnk-forge-sa-token`` (or stamped ``bnk-forge-sa-token-<ts>`` on rotation)
       of type ``kubernetes.io/service-account-token``
  2. Waits for ``.data.token`` & cluster CA, builds an exec-free static Bearer kubeconfig,
     and verifies ``/version`` connectivity BEFORE updating the DB or deleting the prior Secret.
"""

from __future__ import annotations

import base64
import json
import logging
import posixpath
import re
import secrets
import threading
import time
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any, Literal

import urllib3.util
import yaml
from kubernetes import client
from kubernetes import config as k8s_config
from kubernetes.client.rest import ApiException
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from core.encryption import EncryptionService
from core.errors import AppError, BadRequestError, ServiceError
from models import KubernetesCluster
from services.cluster_utils import _maybe_open_ssh_tunnel
from services.kubeconfig_normalizer import (
    KubeconfigUnportableError,
    NormalizationSource,
    normalize_kubeconfig,
)

logger = logging.getLogger(__name__)

SteadyStateAuthMode = Literal[
    "outbound_agent",
    "service_account",
    "static_kubeconfig",
    "ephemeral_exec",
]
SteadyStateRequestedMode = Literal[
    "service_account",
    "outbound_agent",
    "keep_kubeconfig",
]

FORGE_SA_NAME = "bnk-forge-sa"
FORGE_SA_CRB_NAME = "bnk-forge-sa-admin"
FORGE_SA_SECRET_NAME = "bnk-forge-sa-token"
PREFERRED_SA_NAMESPACE = "f5-cne-system"
FALLBACK_SA_NAMESPACE = "kube-system"

_BOOTSTRAP_TIMEOUT: tuple[float, float] = (2.5, 6.0)
_SAFE_BINARY_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "eks",
        "get-token",
        "token",
        "whoami",
        "config",
        "config-helper",
        "oidc-login",
        "get-credentials",
        "auth",
    }
)
_FLAGS_WITH_VALUE: frozenset[str] = frozenset(
    {
        "--region",
        "--profile",
        "--cluster-name",
        "--cluster",
        "--role-arn",
        "--server-id",
        "--tenant-id",
        "--client-id",
        "--client-secret",
        "--login",
        "--environment",
        "--authority-host",
        "--token-cache-dir",
        "--oidc-issuer-url",
        "--oidc-client-id",
        "--oidc-extra-scope",
        "-i",
        "-r",
        "-n",
        "-s",
    }
)

_INTROSPECTION_CACHE_MAX = 256
_introspection_cache: OrderedDict[tuple[int, str | None], tuple[SteadyStateAuthMode, str | None]] = OrderedDict()
_introspection_lock = threading.Lock()

_STRICT_EXEC_COMMANDS: frozenset[str] = frozenset(
    {"aws", "aws-iam-authenticator", "gke-gcloud-auth-plugin", "kubelogin"}
)
_AWS_GLOBAL_FLAGS: frozenset[str] = frozenset({"--region", "--profile", "--output"})
_AWS_SUBCMD_FLAGS: frozenset[str] = frozenset(
    {"--cluster-name", "--region", "--role-arn", "--profile", "--output"}
)
_AWS_IAM_AUTH_VALUE_FLAGS: frozenset[str] = frozenset(
    {"-i", "--cluster-id", "-r", "--role", "-s", "--session-name"}
)
_KUBELOGIN_ALLOWED_FLAGS: frozenset[str] = frozenset(
    {"--login", "--server-id", "--tenant-id", "--client-id", "--environment"}
)
_KUBELOGIN_SAFE_LOGINS: frozenset[str] = frozenset(
    {"spn", "azurecli", "msi", "workloadidentity", "devicecode"}
)
_ALLOWED_EXEC_ENV_VARS: dict[str, frozenset[str]] = {
    "aws": frozenset({"AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_STS_REGIONAL_ENDPOINTS"}),
    "aws-iam-authenticator": frozenset(
        {"AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_STS_REGIONAL_ENDPOINTS"}
    ),
    "gke-gcloud-auth-plugin": frozenset({"CLOUDSDK_CORE_PROJECT"}),
    "kubelogin": frozenset(),
}
_SAFE_ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")


def _validate_non_flag_exec_value(value: Any, *, flag: str) -> str:
    if not isinstance(value, str):
        raise KubeconfigUnportableError(
            field="exec.args",
            user_message=f"Invalid non-string value for exec argument `{flag}`.",
        )
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("-") or any(ch in value for ch in ("\x00", "\n", "\r")):
        raise KubeconfigUnportableError(
            field="exec.args",
            user_message=f"Disallowed or flag-like value for exec argument `{flag}`.",
        )
    return cleaned


def _parse_strict_exec_flag_pairs(
    tokens: list[str],
    *,
    value_flags: frozenset[str],
    bool_flags: frozenset[str] = frozenset(),
) -> list[tuple[str, str | None]]:
    parsed: list[tuple[str, str | None]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok.startswith("-"):
            raise KubeconfigUnportableError(
                field="exec.args",
                user_message=f"Unexpected positional exec argument `{tok}`.",
            )
        if "=" in tok:
            flag, raw_val = tok.split("=", 1)
            if flag not in value_flags:
                raise KubeconfigUnportableError(
                    field="exec.args",
                    user_message=f"Disallowed exec flag `{flag}`.",
                )
            parsed.append((flag, _validate_non_flag_exec_value(raw_val, flag=flag)))
            i += 1
        elif tok in bool_flags:
            parsed.append((tok, None))
            i += 1
        elif tok in value_flags:
            if i + 1 >= len(tokens):
                raise KubeconfigUnportableError(
                    field="exec.args",
                    user_message=f"Missing value for exec flag `{tok}`.",
                )
            parsed.append((tok, _validate_non_flag_exec_value(tokens[i + 1], flag=tok)))
            i += 2
        else:
            raise KubeconfigUnportableError(
                field="exec.args",
                user_message=f"Disallowed exec flag `{tok}`.",
            )
    return parsed


def _validate_exec_env_block(command: str, env_val: Any) -> None:
    if env_val is None:
        return
    if not isinstance(env_val, list):
        raise KubeconfigUnportableError(
            field="exec.env",
            user_message="Kubeconfig `exec.env` must be a list of allowlisted `{name, value}` pairs.",
        )
    allowed_names = _ALLOWED_EXEC_ENV_VARS.get(command, frozenset())
    for item in env_val:
        if not isinstance(item, dict) or not (set(item.keys()) <= {"name", "value"}):
            raise KubeconfigUnportableError(
                field="exec.env",
                user_message="Kubeconfig `exec.env` entries must only contain `name` and `value`.",
            )
        name = item.get("name")
        val = item.get("value")
        if not isinstance(name, str) or name not in allowed_names:
            raise KubeconfigUnportableError(
                field="exec.env",
                user_message=f"Disallowed kubeconfig `exec.env` variable `{name}`.",
            )
        if not isinstance(val, str) or val.startswith("-") or not _SAFE_ENV_VALUE_RE.fullmatch(val):
            raise KubeconfigUnportableError(
                field="exec.env",
                user_message=f"Disallowed value for kubeconfig `exec.env` variable `{name}`.",
            )
        if name == "AWS_STS_REGIONAL_ENDPOINTS" and val not in ("regional", "legacy"):
            raise KubeconfigUnportableError(
                field="exec.env",
                user_message="Invalid `AWS_STS_REGIONAL_ENDPOINTS` value in `exec.env`.",
            )


def _validate_exec_args_block(command: str, raw_args: Any) -> None:
    if raw_args is None:
        args: list[str] = []
    elif isinstance(raw_args, list) and all(isinstance(a, str) for a in raw_args):
        args = list(raw_args)
    else:
        raise KubeconfigUnportableError(
            field="exec.args",
            user_message="Kubeconfig `exec.args` must be a list of strings.",
        )

    if command == "aws":
        pre_pairs: list[tuple[str, str | None]] = []
        idx = 0
        while idx < len(args) and args[idx].startswith("-"):
            tok = args[idx]
            if "=" in tok:
                flag, raw_val = tok.split("=", 1)
                if flag not in _AWS_GLOBAL_FLAGS:
                    raise KubeconfigUnportableError(
                        field="exec.args",
                        user_message=f"Disallowed `aws` global exec flag `{flag}`.",
                    )
                pre_pairs.append((flag, _validate_non_flag_exec_value(raw_val, flag=flag)))
                idx += 1
            elif tok in _AWS_GLOBAL_FLAGS:
                if idx + 1 >= len(args):
                    raise KubeconfigUnportableError(
                        field="exec.args",
                        user_message=f"Missing value for exec flag `{tok}`.",
                    )
                pre_pairs.append((tok, _validate_non_flag_exec_value(args[idx + 1], flag=tok)))
                idx += 2
            else:
                raise KubeconfigUnportableError(
                    field="exec.args",
                    user_message=f"Disallowed `aws` global exec flag `{tok}`.",
                )
        if idx + 1 >= len(args) or args[idx] != "eks" or args[idx + 1] != "get-token":
            raise KubeconfigUnportableError(
                field="exec.args",
                user_message="`aws` exec plugin must invoke `eks get-token` with allowlisted flags only.",
            )
        post_pairs = _parse_strict_exec_flag_pairs(args[idx + 2 :], value_flags=_AWS_SUBCMD_FLAGS)
        for flag, val in pre_pairs + post_pairs:
            if flag == "--output" and val not in ("json", "yaml"):
                raise KubeconfigUnportableError(
                    field="exec.args",
                    user_message="Disallowed `--output` format in `aws eks get-token`.",
                )
            if flag in ("--profile", "--region", "--cluster-name") and val and (
                "/" in val or "\\" in val or ".." in val
            ):
                raise KubeconfigUnportableError(
                    field="exec.args",
                    user_message=f"Disallowed path characters in `{flag}` value.",
                )
        return

    if command == "aws-iam-authenticator":
        if len(args) < 2 or args[0] != "token" or not (args[1] == "-i" or args[1].startswith("-i=")):
            raise KubeconfigUnportableError(
                field="exec.args",
                user_message="`aws-iam-authenticator` exec plugin must begin with `['token', '-i', ...]`.",
            )
        _parse_strict_exec_flag_pairs(
            args[1:],
            value_flags=_AWS_IAM_AUTH_VALUE_FLAGS,
            bool_flags=frozenset({"--token-only"}),
        )
        return

    if command == "gke-gcloud-auth-plugin":
        if args:
            raise KubeconfigUnportableError(
                field="exec.args",
                user_message="`gke-gcloud-auth-plugin` does not allow extra arguments.",
            )
        return

    if command == "kubelogin":
        if not args or args[0] != "get-token":
            raise KubeconfigUnportableError(
                field="exec.args",
                user_message="`kubelogin` exec plugin must begin with `['get-token', ...]`.",
            )
        pairs = _parse_strict_exec_flag_pairs(args[1:], value_flags=_KUBELOGIN_ALLOWED_FLAGS)
        for flag, val in pairs:
            if flag == "--login" and val not in _KUBELOGIN_SAFE_LOGINS:
                raise KubeconfigUnportableError(
                    field="exec.args",
                    user_message=f"Disallowed `kubelogin --login` mode `{val}`.",
                )
        return


def validate_kubeconfig_security(yaml_or_dict: str | dict[str, Any]) -> None:
    """Reject kubeconfig `auth-provider` and validate `exec.command` / `exec.env` / `exec.args`."""
    if isinstance(yaml_or_dict, str):
        try:
            parsed = yaml.safe_load(yaml_or_dict)
        except yaml.YAMLError as exc:
            raise KubeconfigUnportableError(
                field="yaml",
                user_message=f"Kubeconfig could not be parsed as YAML: {exc}",
            ) from exc
    else:
        parsed = yaml_or_dict
    if not isinstance(parsed, dict):
        raise KubeconfigUnportableError(
            field="yaml",
            user_message="Kubeconfig must be a YAML mapping.",
        )

    for entry in parsed.get("users") or []:
        user = (entry or {}).get("user") if isinstance(entry, dict) else None
        if not isinstance(user, dict):
            continue
        if "auth-provider" in user and user.get("auth-provider") is not None:
            raise KubeconfigUnportableError(
                field="auth-provider",
                user_message=(
                    "Kubeconfig `auth-provider` plugins are deprecated and not supported. "
                    "Use a static ServiceAccount bearer token or an allowlisted `exec` plugin."
                ),
            )
        if "exec" in user and user.get("exec") is not None:
            exec_block = user.get("exec")
            if not isinstance(exec_block, dict):
                raise KubeconfigUnportableError(
                    field="exec",
                    user_message="Kubeconfig `exec` block must be a YAML mapping.",
                )
            command = exec_block.get("command", "")
            if not isinstance(command, str) or command not in _STRICT_EXEC_COMMANDS:
                raise KubeconfigUnportableError(
                    field="exec.command",
                    user_message=f"Unsupported kubeconfig exec plugin `{command}`.",
                )
            _validate_exec_env_block(command, exec_block.get("env"))
            _validate_exec_args_block(command, exec_block.get("args"))


def _sanitize_exec_command(exec_block: dict[str, Any]) -> str:
    """Return ONLY the command binary and safe subcommands — zero flags, ARNs, or tokens."""
    raw_cmd = str(exec_block.get("command") or "").strip().replace("\\", "/")
    binary = posixpath.basename(raw_cmd)
    if not binary or not _SAFE_BINARY_RE.match(binary):
        binary = "exec-plugin"

    raw_args = exec_block.get("args")
    subcommands: list[str] = []
    if isinstance(raw_args, list):
        skip_next = False
        for item in raw_args:
            if skip_next:
                skip_next = False
                continue
            arg = str(item or "").strip()
            if not arg:
                continue
            if arg.startswith("-"):
                if "=" not in arg and arg in _FLAGS_WITH_VALUE:
                    skip_next = True
                continue
            lower = arg.lower()
            if lower in _SAFE_SUBCOMMANDS and len(subcommands) < 2:
                subcommands.append(lower)

    return " ".join([binary, *subcommands]) if subcommands else binary


def _decode_jwt_claims_unverified(token: str) -> dict[str, Any] | None:
    """Decode JWT payload claims in-memory for auth classification; never logs token."""
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode((payload_b64 + padding).encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _classify_bearer_token(
    token: str,
    user_name: str | None,
) -> tuple[SteadyStateAuthMode, str | None]:
    """Classify a kubeconfig bearer token without logging secret material."""
    norm_user = (user_name or "").strip()
    if norm_user == FORGE_SA_NAME or norm_user.startswith("system:serviceaccount:"):
        return "service_account", None

    if token.startswith("sha256~"):
        return "ephemeral_exec", "oc oauth-token"
    if token.startswith("k8s-aws-v1."):
        return "ephemeral_exec", "aws eks get-token"
    if token.startswith("ya29."):
        return "ephemeral_exec", "gcp oauth-token"

    claims = _decode_jwt_claims_unverified(token)
    if claims is not None:
        iss = str(claims.get("iss") or "").lower()
        sub = str(claims.get("sub") or "")
        if (
            "kubernetes.io/serviceaccount/service-account.name" in claims
            or iss == "kubernetes/serviceaccount"
            or sub.startswith("system:serviceaccount:")
        ):
            return "service_account", None
        if iss or "exp" in claims:
            if "microsoft" in iss or "windows.net" in iss:
                return "ephemeral_exec", "kubelogin get-token"
            if "ibm.com" in iss:
                return "ephemeral_exec", "ibmcloud iam-token"
            if "google" in iss:
                return "ephemeral_exec", "gke-gcloud-auth-plugin"
            return "ephemeral_exec", "oidc-token"

    return "static_kubeconfig", None


def _select_kubeconfig_context_parts(
    kubeconfig: dict[str, Any],
    preferred_context: str | None = None,
) -> tuple[str | None, dict[str, Any] | None, str | None, dict[str, Any] | None]:
    """Return ``(context_name, cluster_dict, user_name, user_dict)`` for the active context."""
    contexts = kubeconfig.get("contexts") or []
    clusters = kubeconfig.get("clusters") or []
    users = kubeconfig.get("users") or []

    ctx_name = preferred_context or kubeconfig.get("current-context")
    if not ctx_name and contexts and isinstance(contexts[0], dict):
        ctx_name = contexts[0].get("name")

    cluster_ref = None
    user_ref = None
    for entry in contexts:
        if isinstance(entry, dict) and entry.get("name") == ctx_name:
            ctx_body = entry.get("context") or {}
            if isinstance(ctx_body, dict):
                cluster_ref = ctx_body.get("cluster")
                user_ref = ctx_body.get("user")
            break

    cluster_dict = None
    for cl_entry in clusters:
        if not isinstance(cl_entry, dict):
            continue
        if cluster_ref and cl_entry.get("name") != cluster_ref:
            continue
        cand = cl_entry.get("cluster")
        if isinstance(cand, dict):
            cluster_dict = cand
            break
    if cluster_dict is None and clusters and isinstance(clusters[0], dict):
        cand = clusters[0].get("cluster")
        if isinstance(cand, dict):
            cluster_dict = cand

    user_name = None
    user_dict = None
    for u_entry in users:
        if not isinstance(u_entry, dict):
            continue
        if user_ref and u_entry.get("name") != user_ref:
            continue
        cand = u_entry.get("user")
        if isinstance(cand, dict):
            user_name = str(u_entry.get("name") or "")
            user_dict = cand
            break
    if user_dict is None and users and isinstance(users[0], dict):
        cand = users[0].get("user")
        if isinstance(cand, dict):
            user_name = str(users[0].get("name") or "")
            user_dict = cand

    return (str(ctx_name) if ctx_name else None), cluster_dict, user_name, user_dict


def introspect_kubeconfig_auth(
    kubeconfig_input: str | dict[str, Any] | None,
    preferred_context: str | None = None,
) -> tuple[SteadyStateAuthMode, str | None]:
    """Inspect kubeconfig YAML/dict (never logging secrets) to classify steady-state auth."""
    if not kubeconfig_input:
        return "static_kubeconfig", None

    if isinstance(kubeconfig_input, str):
        try:
            parsed = yaml.safe_load(kubeconfig_input)
        except Exception:
            return "static_kubeconfig", None
    elif isinstance(kubeconfig_input, dict):
        parsed = kubeconfig_input
    else:
        return "static_kubeconfig", None

    if not isinstance(parsed, dict):
        return "static_kubeconfig", None

    _, _, user_name, user_dict = _select_kubeconfig_context_parts(parsed, preferred_context)
    if not isinstance(user_dict, dict):
        return "static_kubeconfig", None

    exec_block = user_dict.get("exec")
    if isinstance(exec_block, dict):
        return "ephemeral_exec", _sanitize_exec_command(exec_block)

    auth_provider = user_dict.get("auth-provider")
    if isinstance(auth_provider, dict):
        ap_name = str(auth_provider.get("name") or "oidc").strip().lower()
        if not _SAFE_BINARY_RE.match(ap_name):
            ap_name = "oidc"
        return "ephemeral_exec", f"auth-provider:{ap_name}"

    token = user_dict.get("token")
    if isinstance(token, str) and token.strip():
        return _classify_bearer_token(token.strip(), user_name)

    return "static_kubeconfig", None


def is_service_account_kubeconfig(
    kubeconfig_input: str | dict[str, Any] | None,
    preferred_context: str | None = None,
) -> bool:
    """Return True when kubeconfig already uses a static K8s ServiceAccount token."""
    mode, _ = introspect_kubeconfig_auth(kubeconfig_input, preferred_context)
    return mode == "service_account"


def has_static_k8s_credentials(
    kubeconfig_input: str | dict[str, Any] | None,
    preferred_context: str | None = None,
) -> bool:
    """Return True when the active kubeconfig user carries a static token or client cert/key with no exec block."""
    if not kubeconfig_input:
        return False
    if isinstance(kubeconfig_input, str):
        try:
            parsed = yaml.safe_load(kubeconfig_input)
        except Exception:
            return False
    elif isinstance(kubeconfig_input, dict):
        parsed = kubeconfig_input
    else:
        return False
    if not isinstance(parsed, dict):
        return False
    _, _, _, user_dict = _select_kubeconfig_context_parts(parsed, preferred_context)
    if not isinstance(user_dict, dict):
        return False
    if isinstance(user_dict.get("exec"), dict) or isinstance(user_dict.get("auth-provider"), dict):
        return False
    has_token = isinstance(user_dict.get("token"), str) and bool(user_dict["token"].strip())
    has_cert_key = bool(user_dict.get("client-certificate-data")) and bool(user_dict.get("client-key-data"))
    return has_token or has_cert_key


def introspect_cluster_auth(cluster: Any) -> tuple[SteadyStateAuthMode, str | None]:
    """Derive ``(steady_state_auth_mode, ephemeral_exec_command)`` for a cluster ORM row."""
    access_method = getattr(cluster, "access_method", None)
    integration_status = getattr(cluster, "integration_status", None)
    meta = getattr(cluster, "meta_data", None)
    meta_mode = meta.get("steady_state_mode") if isinstance(meta, dict) else None
    encrypted_kc = getattr(cluster, "kubeconfig_encrypted", None)

    if (
        access_method in ("outbound_agent", "operator")
        or integration_status in ("agent_connected", "agent_disconnected", "agent_pending")
        or (meta_mode == "outbound_agent" and not encrypted_kc)
    ):
        return "outbound_agent", None

    if not isinstance(encrypted_kc, str) or not encrypted_kc:
        return "static_kubeconfig", None

    ctx_name = getattr(cluster, "context", None)
    cache_key = (hash(encrypted_kc), ctx_name if isinstance(ctx_name, str) else None)
    with _introspection_lock:
        cached = _introspection_cache.get(cache_key)
        if cached is not None:
            _introspection_cache.move_to_end(cache_key)
            return cached

    decrypted = EncryptionService.decrypt_or_none(encrypted_kc)
    if not decrypted:
        return "static_kubeconfig", None

    result = introspect_kubeconfig_auth(decrypted, ctx_name if isinstance(ctx_name, str) else None)
    if result[0] == "static_kubeconfig" and isinstance(meta, dict) and meta.get("sa_bootstrapped"):
        result = ("service_account", None)

    with _introspection_lock:
        _introspection_cache[cache_key] = result
        _introspection_cache.move_to_end(cache_key)
        while len(_introspection_cache) > _INTROSPECTION_CACHE_MAX:
            _introspection_cache.popitem(last=False)

    return result


def _validate_ca_pem_or_none(ca_b64: str | None) -> str | None:
    """Verify ``ca_b64`` decodes to PEM certificate data before attempting TLS dial."""
    if not ca_b64 or not isinstance(ca_b64, str):
        return None
    try:
        decoded = base64.b64decode(ca_b64, validate=False)
    except Exception as exc:
        raise BadRequestError("Cluster certificate-authority-data is not valid base64") from exc
    if b"BEGIN CERTIFICATE" not in decoded or b"END CERTIFICATE" not in decoded:
        raise BadRequestError("Cluster certificate-authority-data is not a valid PEM certificate")
    return ca_b64.strip()


def _build_static_verify_client(
    cluster: KubernetesCluster,
    sa_kubeconfig_dict: dict[str, Any],
    context_name: str,
) -> client.ApiClient:
    """Create an isolated unpooled ApiClient for verifying the newly minted SA kubeconfig."""
    kc_copy = json.loads(json.dumps(sa_kubeconfig_dict))
    tunnel_port = _maybe_open_ssh_tunnel(cluster)
    if tunnel_port:
        for entry in kc_copy.get("clusters", []):
            c_block = entry.get("cluster")
            if isinstance(c_block, dict):
                c_block["server"] = f"https://127.0.0.1:{tunnel_port}"
                c_block["insecure-skip-tls-verify"] = True
                c_block.pop("certificate-authority-data", None)

    cfg = client.Configuration()
    validate_kubeconfig_security(kc_copy)
    k8s_config.load_kube_config_from_dict(
        kc_copy,
        context=context_name,
        client_configuration=cfg,
        persist_config=False,
    )
    cfg.retries = urllib3.util.Retry(total=1, connect=1, read=0, redirect=0, status=0, other=0)
    cfg.connection_pool_maxsize = 2
    return client.ApiClient(configuration=cfg, pool_threads=1)


def _resolve_sa_namespace(core_v1: client.CoreV1Api) -> str:
    """Prefer ``f5-cne-system`` when active, otherwise fall back to ``kube-system``."""
    try:
        ns_obj = core_v1.read_namespace(PREFERRED_SA_NAMESPACE, _request_timeout=_BOOTSTRAP_TIMEOUT)
        phase = getattr(getattr(ns_obj, "status", None), "phase", None)
        if phase != "Terminating":
            return PREFERRED_SA_NAMESPACE
    except ApiException as exc:
        if exc.status not in (403, 404):
            raise
    return FALLBACK_SA_NAMESPACE


def _ensure_service_account(core_v1: client.CoreV1Api, namespace: str) -> None:
    try:
        core_v1.read_namespaced_service_account(
            FORGE_SA_NAME, namespace, _request_timeout=_BOOTSTRAP_TIMEOUT
        )
    except ApiException as exc:
        if exc.status != 404:
            raise
        body = client.V1ServiceAccount(
            metadata=client.V1ObjectMeta(
                name=FORGE_SA_NAME,
                namespace=namespace,
                labels={"app.kubernetes.io/managed-by": "bnk-forge"},
            )
        )
        try:
            core_v1.create_namespaced_service_account(
                namespace, body, _request_timeout=_BOOTSTRAP_TIMEOUT
            )
        except ApiException as create_exc:
            if create_exc.status != 409:
                raise


def _ensure_cluster_role_binding(rbac_v1: client.RbacAuthorizationV1Api, namespace: str) -> None:
    subject = client.RbacV1Subject(
        kind="ServiceAccount",
        name=FORGE_SA_NAME,
        namespace=namespace,
    )
    role_ref = client.V1RoleRef(
        api_group="rbac.authorization.k8s.io",
        kind="ClusterRole",
        name="cluster-admin",
    )
    try:
        existing = rbac_v1.read_cluster_role_binding(
            FORGE_SA_CRB_NAME, _request_timeout=_BOOTSTRAP_TIMEOUT
        )
        subjects = list(getattr(existing, "subjects", None) or [])
        has_subject = any(
            getattr(s, "kind", None) == "ServiceAccount"
            and getattr(s, "name", None) == FORGE_SA_NAME
            and getattr(s, "namespace", None) == namespace
            for s in subjects
        )
        if not has_subject:
            subjects.append(subject)
            rbac_v1.patch_cluster_role_binding(
                FORGE_SA_CRB_NAME,
                {"subjects": [s.to_dict() if hasattr(s, "to_dict") else s for s in subjects]},
                _request_timeout=_BOOTSTRAP_TIMEOUT,
            )
    except ApiException as exc:
        if exc.status != 404:
            raise
        body = client.V1ClusterRoleBinding(
            metadata=client.V1ObjectMeta(
                name=FORGE_SA_CRB_NAME,
                labels={"app.kubernetes.io/managed-by": "bnk-forge"},
            ),
            subjects=[subject],
            role_ref=role_ref,
        )
        try:
            rbac_v1.create_cluster_role_binding(body, _request_timeout=_BOOTSTRAP_TIMEOUT)
        except ApiException as create_exc:
            if create_exc.status != 409:
                raise


def _ensure_or_mint_token_secret(
    core_v1: client.CoreV1Api,
    namespace: str,
    *,
    rotate: bool,
    previous_secret_name: str | None,
) -> tuple[str, bool]:
    """Return ``(secret_name, created_new)`` for ``bnk-forge-sa``."""
    if not rotate:
        secret_name = FORGE_SA_SECRET_NAME
        try:
            existing = core_v1.read_namespaced_secret(
                secret_name, namespace, _request_timeout=_BOOTSTRAP_TIMEOUT
            )
            annotations = getattr(getattr(existing, "metadata", None), "annotations", None) or {}
            if (
                getattr(existing, "type", None) == "kubernetes.io/service-account-token"
                and annotations.get("kubernetes.io/service-account.name") == FORGE_SA_NAME
            ):
                return secret_name, False
        except ApiException as exc:
            if exc.status != 404:
                raise
    else:
        short_ts = str(int(time.time()))
        secret_name = f"{FORGE_SA_SECRET_NAME}-{short_ts}"
        if secret_name == previous_secret_name:
            secret_name = f"{secret_name}-{secrets.token_hex(2)}"

    secret_body = client.V1Secret(
        metadata=client.V1ObjectMeta(
            name=secret_name,
            namespace=namespace,
            annotations={"kubernetes.io/service-account.name": FORGE_SA_NAME},
            labels={"app.kubernetes.io/managed-by": "bnk-forge"},
        ),
        type="kubernetes.io/service-account-token",
    )
    try:
        core_v1.create_namespaced_secret(
            namespace, secret_body, _request_timeout=_BOOTSTRAP_TIMEOUT
        )
        return secret_name, True
    except ApiException as exc:
        if exc.status == 409 and not rotate:
            return secret_name, False
        if exc.status == 409 and rotate:
            secret_name = f"{secret_name}-{secrets.token_hex(2)}"
            secret_body.metadata.name = secret_name
            core_v1.create_namespaced_secret(
                namespace, secret_body, _request_timeout=_BOOTSTRAP_TIMEOUT
            )
            return secret_name, True
        raise


def _wait_for_secret_token(
    core_v1: client.CoreV1Api,
    namespace: str,
    secret_name: str,
    *,
    max_attempts: int = 12,
    poll_interval_sec: float = 0.25,
) -> tuple[str, str | None]:
    """Wait for TokenController to populate ``.data.token`` (and optional ``ca.crt``)."""
    for attempt in range(max_attempts):
        secret = core_v1.read_namespaced_secret(
            secret_name, namespace, _request_timeout=_BOOTSTRAP_TIMEOUT
        )
        data = getattr(secret, "data", None) or {}
        token_b64 = data.get("token")
        if token_b64:
            token_text = base64.b64decode(token_b64).decode("utf-8").strip()
            if token_text:
                ca_b64 = data.get("ca.crt")
                return token_text, (str(ca_b64).strip() if ca_b64 else None)
        if attempt + 1 < max_attempts:
            time.sleep(poll_interval_sec)

    raise ServiceError(
        "kubernetes",
        f"Timed out waiting for Kubernetes TokenController to populate Secret '{namespace}/{secret_name}'",
    )


def bootstrap_service_account_kubeconfig(
    db: Session | None,
    cluster: KubernetesCluster,
    *,
    bootstrap_kubeconfig_yaml: str | None = None,
    rotate: bool = False,
) -> dict[str, Any]:
    """Bootstrap or zero-downtime-rotate a 24/7 K8s ServiceAccount kubeconfig for ``cluster``.

    Uses the caller's bootstrap kubeconfig (or current cluster credential) once to ensure
    ``bnk-forge-sa``, ``bnk-forge-sa-admin``, and a ``kubernetes.io/service-account-token``
    Secret, verifies ``/version`` connectivity with the new static SA kubeconfig BEFORE
    persisting via ``EncryptionService``, and on rotation deletes the previous Secret only
    after the DB update is committed.
    """
    from services.kubernetes._base import KubernetesServiceBase, _close_api_client_quietly

    original_encrypted = cluster.kubeconfig_encrypted
    raw_yaml = bootstrap_kubeconfig_yaml or (
        EncryptionService.decrypt(original_encrypted) if original_encrypted else None
    )
    if not raw_yaml:
        raise BadRequestError(
            f"Cluster '{cluster.name}' has no kubeconfig configured to bootstrap a ServiceAccount"
        )

    normalized_yaml = normalize_kubeconfig(raw_yaml, source=NormalizationSource.INTERNAL_REREAD)
    validate_kubeconfig_security(normalized_yaml)
    parsed_kc = yaml.safe_load(normalized_yaml) or {}
    _, cluster_dict, _, _ = _select_kubeconfig_context_parts(parsed_kc, cluster.context)
    if not isinstance(cluster_dict, dict) or not cluster_dict.get("server"):
        raise BadRequestError(f"Cluster '{cluster.name}' kubeconfig has no API server endpoint")

    original_server = str(cluster_dict["server"]).strip()
    original_insecure = bool(cluster_dict.get("insecure-skip-tls-verify"))
    original_ca = _validate_ca_pem_or_none(cluster_dict.get("certificate-authority-data"))

    if bootstrap_kubeconfig_yaml is not None and not original_encrypted:
        cluster.kubeconfig_encrypted = EncryptionService.encrypt(normalized_yaml)

    bootstrap_client: client.ApiClient | None = None
    verify_client: client.ApiClient | None = None
    created_new_secret = False
    sa_namespace = FALLBACK_SA_NAMESPACE
    secret_name = FORGE_SA_SECRET_NAME

    meta = dict(cluster.meta_data or {}) if isinstance(cluster.meta_data, dict) else {}
    previous_secret_name = meta.get("sa_secret_name") or (
        FORGE_SA_SECRET_NAME if rotate and meta.get("sa_bootstrapped") else None
    )
    previous_secret_ns = meta.get("sa_namespace")

    try:
        bootstrap_client = KubernetesServiceBase(db).load_kubeconfig(cluster, pooled=False)
        core_v1 = client.CoreV1Api(bootstrap_client)
        rbac_v1 = client.RbacAuthorizationV1Api(bootstrap_client)

        sa_namespace = _resolve_sa_namespace(core_v1)
        if previous_secret_ns is None:
            previous_secret_ns = sa_namespace

        _ensure_service_account(core_v1, sa_namespace)
        _ensure_cluster_role_binding(rbac_v1, sa_namespace)
        secret_name, created_new_secret = _ensure_or_mint_token_secret(
            core_v1,
            sa_namespace,
            rotate=rotate,
            previous_secret_name=previous_secret_name,
        )
        bearer_token, secret_ca_b64 = _wait_for_secret_token(core_v1, sa_namespace, secret_name)

        effective_ca = original_ca or _validate_ca_pem_or_none(secret_ca_b64)
        cluster_entry_block: dict[str, Any] = {"server": original_server}
        if effective_ca:
            cluster_entry_block["certificate-authority-data"] = effective_ca
        elif original_insecure:
            cluster_entry_block["insecure-skip-tls-verify"] = True

        context_name = cluster.name
        sa_kubeconfig_dict: dict[str, Any] = {
            "apiVersion": "v1",
            "kind": "Config",
            "current-context": context_name,
            "clusters": [{"name": cluster.name, "cluster": cluster_entry_block}],
            "contexts": [
                {
                    "name": context_name,
                    "context": {
                        "cluster": cluster.name,
                        "user": FORGE_SA_NAME,
                        "namespace": cluster.default_namespace or "default",
                    },
                }
            ],
            "users": [
                {
                    "name": FORGE_SA_NAME,
                    "user": {"token": bearer_token},
                }
            ],
        }
        sa_kubeconfig_yaml = normalize_kubeconfig(
            yaml.safe_dump(sa_kubeconfig_dict, sort_keys=False),
            source=NormalizationSource.CLOUD_API_GENERATED,
        )

        # Verify /version with the new static SA kubeconfig BEFORE updating DB or deleting old Secret!
        verify_client = _build_static_verify_client(cluster, sa_kubeconfig_dict, context_name)
        version_info = client.VersionApi(verify_client).get_code(_request_timeout=_BOOTSTRAP_TIMEOUT)
        major = getattr(version_info, "major", None)
        minor = getattr(version_info, "minor", None)
        k8s_version = f"{major}.{minor}".lstrip("v") if major and minor else None

        # Persist ONLY the verified static SA kubeconfig via EncryptionService.
        cluster.kubeconfig_encrypted = EncryptionService.encrypt(sa_kubeconfig_yaml)
        cluster.context = context_name
        if getattr(cluster, "access_method", None) in ("outbound_agent", "operator", None):
            cluster.access_method = "ssh_tunnel" if cluster.ssh_tunnel_enabled else "kubeconfig"
        if k8s_version:
            cluster.version = k8s_version

        meta["steady_state_mode"] = "service_account"
        meta["sa_bootstrapped"] = True
        meta["sa_name"] = FORGE_SA_NAME
        meta["sa_namespace"] = sa_namespace
        meta["sa_secret_name"] = secret_name
        meta["sa_updated_at"] = datetime.now(UTC).isoformat()
        meta.pop("auth_handoff_warning", None)
        cluster.meta_data = meta
        flag_modified(cluster, "meta_data")

        if db is not None:
            db.flush()
            if rotate and getattr(cluster, "id", None) is not None:
                db.commit()

        if getattr(cluster, "id", None) is not None:
            KubernetesServiceBase.clear_api_client_cache(cluster.id)

        # Zero-downtime cleanup: delete old Secret ONLY AFTER new token is verified & persisted.
        previous_secret_deleted = False
        if (
            rotate
            and previous_secret_name
            and (previous_secret_ns, previous_secret_name) != (sa_namespace, secret_name)
        ):
            try:
                core_v1.delete_namespaced_secret(
                    previous_secret_name,
                    previous_secret_ns,
                    _request_timeout=_BOOTSTRAP_TIMEOUT,
                )
                previous_secret_deleted = True
            except ApiException as del_exc:
                if del_exc.status != 404:
                    logger.warning(
                        "Rotated SA token for cluster %s, but failed to delete old Secret %s/%s (status=%s)",
                        cluster.name,
                        previous_secret_ns,
                        previous_secret_name,
                        del_exc.status,
                    )

        action_word = "Rotated" if rotate else "Bootstrapped"
        return {
            "success": True,
            "message": (
                f"{action_word} 24/7 ServiceAccount '{sa_namespace}/{FORGE_SA_NAME}' "
                f"(Secret '{secret_name}') for cluster '{cluster.name}'"
            ),
            "cluster_id": cluster.id,
            "cluster_name": cluster.name,
            "steady_state_auth_mode": "service_account",
            "service_account_name": FORGE_SA_NAME,
            "service_account_namespace": sa_namespace,
            "secret_name": secret_name,
            "previous_secret_deleted": previous_secret_deleted,
            "kubernetes_version": k8s_version or cluster.version,
        }
    except Exception as exc:
        if bootstrap_kubeconfig_yaml is not None and not original_encrypted:
            cluster.kubeconfig_encrypted = original_encrypted
        if created_new_secret and bootstrap_client is not None:
            try:
                client.CoreV1Api(bootstrap_client).delete_namespaced_secret(
                    secret_name, sa_namespace, _request_timeout=_BOOTSTRAP_TIMEOUT
                )
            except Exception:
                pass
        if isinstance(exc, AppError):
            raise
        if isinstance(exc, ApiException):
            if exc.status in (401, 403):
                raise BadRequestError(
                    f"Kubernetes RBAC denied ServiceAccount bootstrap on cluster '{cluster.name}' "
                    f"(HTTP {exc.status} {exc.reason}). Grant cluster-admin or ServiceAccount/ClusterRoleBinding "
                    f"create permissions, or use Outbound Forge Agent."
                ) from exc
            raise ServiceError(
                "kubernetes",
                f"Kubernetes API error during ServiceAccount bootstrap on '{cluster.name}': "
                f"HTTP {exc.status} {exc.reason}",
            ) from exc
        raise ServiceError(
            "kubernetes",
            f"Failed to bootstrap 24/7 ServiceAccount on cluster '{cluster.name}': {exc}",
        ) from exc
    finally:
        if verify_client is not None:
            _close_api_client_quietly(verify_client)
        if bootstrap_client is not None:
            _close_api_client_quietly(bootstrap_client)


def rotate_service_account_kubeconfig(
    db: Session | None,
    cluster: KubernetesCluster,
) -> dict[str, Any]:
    """Zero-downtime rotation wrapper for ``bootstrap_service_account_kubeconfig(..., rotate=True)``."""
    return bootstrap_service_account_kubeconfig(db, cluster, rotate=True)
