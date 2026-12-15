"""
Core KubernetesService: cluster loading, kubeconfig, connection testing.
"""

import atexit
import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any

import urllib3.util
from kubernetes import client
from kubernetes import config as k8s_config
from kubernetes.client.rest import ApiException
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session, selectinload

from core.cache import cache
from core.encryption import decrypt_value, decrypt_value_or_none, encrypt_value
from core.errors import BreakerOpenError
from database import get_db_context
from models import KubernetesCluster, Project
from services.cluster_utils import _maybe_open_ssh_tunnel
from services.cluster_utils import get_cluster as get_cluster_util
from services.kubeconfig_normalizer import NormalizationSource, normalize_kubeconfig
from services.reachability import registry, with_breaker
from services.reachability.breaker import breaker_open_error

# EKS/GCP bearer tokens are valid for ~15 minutes. Generating them on every
# kubeconfig load is expensive (boto3/google-auth crypto + STS calls) and shows
# up prominently under concurrent BNK page loads. Cache per cluster for 10 min.
_TOKEN_TTL_SECONDS = 600
DEFAULT_K8S_TIMEOUT: tuple[int, int] = (3, 8)
DEFAULT_STREAM_K8S_TIMEOUT: tuple[int, None] = (3, None)
_API_CLIENT_TTL_SECONDS = 540
_API_CLIENT_MAX_ENTRIES = 32

logger = logging.getLogger(__name__)


def _close_api_client_quietly(api_client: Any) -> None:
    try:
        close_fn = getattr(api_client, "close", None)
        if callable(close_fn):
            close_fn()
    except Exception:
        pass


def clone_unpooled_api_client(api_client: Any) -> tuple[Any, bool]:
    """Return a fresh unpooled ``client.ApiClient`` sharing ``api_client.configuration`` for ``kubernetes.stream``.

    ``kubernetes.stream.stream()`` monkey-patches ``api_client.request = websocket_call``
    on the ``ApiClient`` instance for the duration of an exec/attach/portforward call.
    Running ``stream()`` on an isolated unpooled ``client.ApiClient`` prevents concurrent
    REST calls on the pooled ``_BoundedApiClient`` from hitting ``ApiException(status=0)``
    and keeps ``_preload_content=True`` exec commands free of the 8s REST read timeout.
    """
    if isinstance(api_client, client.ApiClient):
        return client.ApiClient(configuration=api_client.configuration, pool_threads=1), True
    return api_client, False


def _is_streaming_k8s_call(args: tuple[Any, ...], kwargs: dict[str, Any]) -> bool:
    """Return True when the K8s call streams logs/events/watches rather than reading a bounded response."""
    preload = args[13] if len(args) > 13 else kwargs.get("_preload_content", True)
    if preload is False:
        return True
    qparams = args[3] if len(args) > 3 else kwargs.get("query_params")
    if isinstance(qparams, dict):
        entries = list(qparams.items())
    elif isinstance(qparams, (list, tuple)):
        entries = list(qparams)
    else:
        return False
    for item in entries:
        if isinstance(item, tuple) and len(item) == 2:
            key, val = item
            if key in ("follow", "watch") and str(val).lower() in ("true", "1"):
                return True
    return False


class _BoundedApiClient(client.ApiClient):
    """ApiClient enforcing bounded timeouts on standard calls while keeping log/watch streams open."""

    def __init__(self, configuration: client.Configuration | None = None):
        super().__init__(configuration=configuration, pool_threads=1)

    def _default_timeout_for_call(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        if _is_streaming_k8s_call(args, kwargs):
            return DEFAULT_STREAM_K8S_TIMEOUT
        return DEFAULT_K8S_TIMEOUT

    def call_api(self, *args: Any, **kwargs: Any) -> Any:
        if len(args) > 14:
            if args[14] is None:
                default_to = self._default_timeout_for_call(args, kwargs)
                if default_to is not None:
                    args = (*args[:14], default_to, *args[15:])
        elif kwargs.get("_request_timeout") is None:
            default_to = self._default_timeout_for_call(args, kwargs)
            if default_to is not None:
                kwargs["_request_timeout"] = default_to
        return super().call_api(*args, **kwargs)


class KubernetesServiceBase:
    """
    Core Kubernetes service methods: cluster access, kubeconfig, connection testing.
    """

    _azure_token_cache: dict[str, tuple[str, float]] = {}
    _gcp_token_cache: dict[str, tuple[str, float]] = {}
    _shared_api_clients: OrderedDict[tuple[int, str], tuple[float, client.ApiClient]] = OrderedDict()
    _shared_api_clients_lock = threading.Lock()

    def __init__(self, db: Session | None = None):
        self.db = db

    @classmethod
    def clear_api_client_cache(cls, cluster_id: int | None = None) -> None:
        """Evict and cleanly close cached ApiClient instances (all or for one cluster)."""
        to_close: list[client.ApiClient] = []
        with cls._shared_api_clients_lock:
            if cluster_id is None:
                to_close.extend(ac for _, ac in cls._shared_api_clients.values())
                cls._shared_api_clients.clear()
            else:
                keys = [k for k in cls._shared_api_clients if k[0] == cluster_id]
                for k in keys:
                    _, ac = cls._shared_api_clients.pop(k)
                    to_close.append(ac)
        for ac in to_close:
            _close_api_client_quietly(ac)

    def _resolve_project_and_db(self, cluster: KubernetesCluster) -> tuple[Project | None, Session | None, Any]:
        """Resolve cluster.project safely even when self.db was released or cluster is detached."""
        if isinstance(self.db, Session):
            try:
                state = sa_inspect(cluster)
                if not state.detached:
                    return cluster.project, self.db, None
            except Exception:
                return getattr(cluster, "project", None), self.db, None
            pid = getattr(cluster, "project_id", None)
            proj = self.db.get(Project, pid) if pid else None
            return proj, self.db, None
        if self.db is not None:
            # Non-Session mock in unit tests
            return getattr(cluster, "project", None), self.db, None
        ctx = get_db_context()
        tmp_db = ctx.__enter__()
        pid = getattr(cluster, "project_id", None)
        proj = tmp_db.get(Project, pid) if pid else None
        return proj, tmp_db, ctx

    def get_cluster(self, cluster_id: int) -> KubernetesCluster:
        """Get cluster configuration from database."""
        if self.db is not None:
            return get_cluster_util(self.db, cluster_id)
        with get_db_context() as tmp_db:
            cluster = (
                tmp_db.query(KubernetesCluster)
                .options(
                    selectinload(KubernetesCluster.ssh_credential),
                    selectinload(KubernetesCluster.project).selectinload(Project.ssh_credential),
                    selectinload(KubernetesCluster.project).selectinload(Project.credential_template),
                    selectinload(KubernetesCluster.project).selectinload(Project.cloud_config),
                )
                .filter(KubernetesCluster.id == cluster_id)
                .first()
            )
            if not cluster:
                raise ValueError(f"Cluster {cluster_id} not found")
            tmp_db.expunge_all()
            return cluster

    def load_kubeconfig(self, cluster: KubernetesCluster, *, pooled: bool = True) -> client.ApiClient:
        """
        Load kubeconfig for a cluster.
        Parses the decrypted kubeconfig in-memory via
        ``load_kube_config_from_dict`` (no temporary file on disk) and returns
        a configured API client.

        For EKS clusters, mints a bearer token via boto3 and rewrites the
        kubeconfig user to use it as a static token, so the API container
        does not need the AWS CLI / aws-iam-authenticator binaries.

        For GKE clusters, mints an OAuth access token via google-auth and
        rewrites the kubeconfig user the same way, so the API container
        does not need gcloud / gke-gcloud-auth-plugin.

        For SSH/on-prem clusters, opens an SSH tunnel and rewrites the
        kubeconfig server URL to route through the tunnel.
        """
        if not cluster.kubeconfig_encrypted:
            raise ValueError(f"Cluster {cluster.name} has no kubeconfig configured")

        # Decrypt kubeconfig
        kubeconfig_yaml = decrypt_value(cluster.kubeconfig_encrypted)
        if not kubeconfig_yaml:
            raise ValueError("Failed to decrypt kubeconfig")

        # Defense-in-depth: assert portability before consuming.
        # KubeconfigUnportableError here means a legacy row survived pre-fix;
        # the error propagates to the caller with an actionable re-upload message.
        kubeconfig_yaml = normalize_kubeconfig(kubeconfig_yaml, source=NormalizationSource.INTERNAL_REREAD)

        import yaml as yaml_lib

        kubeconfig_dict = yaml_lib.safe_load(kubeconfig_yaml)
        if not isinstance(kubeconfig_dict, dict):
            raise ValueError("Kubeconfig payload is not a valid YAML dictionary")
        from services.kubernetes.auth_lifecycle import validate_kubeconfig_security

        validate_kubeconfig_security(kubeconfig_dict)

        # Check if project uses SSH credential template -- open tunnel if so
        tunnel_port = self._maybe_open_ssh_tunnel(cluster)
        if tunnel_port:
            # Rewrite kubeconfig to route through SSH tunnel
            for c in kubeconfig_dict.get("clusters", []):
                # 127.0.0.1 not "localhost" — see cluster_utils. Tunnel
                # listener is IPv4-only and "localhost" resolves to ::1
                # first on most installs, causing connection-refused.
                c["cluster"]["server"] = f"https://127.0.0.1:{tunnel_port}"
                c["cluster"]["insecure-skip-tls-verify"] = True
                c["cluster"].pop("certificate-authority-data", None)
                c["cluster"].pop("certificate-authority", None)

        # Once a cluster carries static K8s credentials (ServiceAccount bearer token or
        # inline client cert/key with no exec block), bypass cloud IAM/SSO token lookup
        # and overwrite across AWS/EKS, GCP/GKE, and Azure/AKS so steady-state auth
        # survives cloud SSO expiry with zero cloud IAM calls.
        from services.kubernetes.auth_lifecycle import has_static_k8s_credentials

        has_static_creds = has_static_k8s_credentials(kubeconfig_dict, getattr(cluster, "context", None))

        # For EKS/AWS clusters, generate a bearer token using boto3 (Python-native)
        # so the API container does not need the AWS CLI binary. The worker
        # containers have `aws` and can use the exec-plugin kubeconfig directly,
        # but the slim API image intentionally omits heavy CLI tools.
        if not has_static_creds and cluster.cloud_provider in ["eks", "aws"]:
            from services.credentials_service import (
                CredentialUnavailableError,
                get_cloud_credentials_env,
            )

            project, cred_db, cred_ctx = self._resolve_project_and_db(cluster)
            try:
                # strict=True: CredentialUnavailableError propagates when SSO
                # keys are absent or expired — intentionally NOT caught below
                # so test_connection returns success:false with a credential
                # message rather than masking it as a 401.
                aws_env = get_cloud_credentials_env(project, cred_db, strict=True)
            finally:
                if cred_ctx is not None:
                    cred_ctx.__exit__(None, None, None)
            logger.info(f"Loaded AWS credentials for EKS cluster {cluster.name}")

            # Generate a bearer token via boto3 STS presigned URL (same mechanism
            # as `aws eks get-token`) and rewrite the kubeconfig to use it as a
            # static token instead of the exec plugin. This avoids the need for
            # the `aws` binary in the API container.
            try:
                token = self._generate_eks_token(cluster, aws_env, kubeconfig_dict)
                if token:
                    # Replace exec-based user auth with a static bearer token
                    for user_entry in kubeconfig_dict.get("users", []):
                        user_entry["user"] = {"token": token}
                    logger.info("Injected boto3-generated bearer token for EKS cluster %s", cluster.name)
            except CredentialUnavailableError:
                raise  # propagate structured credential error — not a transient mint glitch
            except Exception as e:
                # Propagate AWS credential-expiry errors as AuthenticationError rather than
                # silently falling back to the exec plugin (which would fail with a vague error).
                try:
                    from botocore.exceptions import ClientError as BotoCoreClientError

                    from core.errors import classify_aws_credential_error

                    if isinstance(e, BotoCoreClientError):
                        classified = classify_aws_credential_error(e)
                        if classified is not None:
                            raise classified from e
                except (ImportError, CredentialUnavailableError):
                    pass
                logger.warning(
                    "Failed to generate boto3 EKS token for %s, falling back to exec plugin: %s", cluster.name, e
                )

        # For GKE/GCP clusters, mint an OAuth access token from a service-account
        # key via google-auth (Python-native) and rewrite the kubeconfig user to
        # use it as a static token. Mirrors the EKS path: avoids needing
        # gke-gcloud-auth-plugin or gcloud inside the container.
        elif not has_static_creds and cluster.cloud_provider in ["gke", "gcp"]:
            from services.credentials_service import get_gcp_service_account_info

            project, cred_db, cred_ctx = self._resolve_project_and_db(cluster)
            try:
                sa_info = get_gcp_service_account_info(project, cred_db)
            finally:
                if cred_ctx is not None:
                    cred_ctx.__exit__(None, None, None)

            if not sa_info:
                logger.warning(
                    "No GCP service-account credentials configured for cluster %s "
                    "(project '%s'); kubeconfig exec plugin will be invoked and "
                    "is expected to fail in slim API container",
                    cluster.name,
                    project.name if project else "<none>",
                )
            else:
                try:
                    token = self._generate_gcp_token(sa_info)
                    if token:
                        for user_entry in kubeconfig_dict.get("users", []):
                            user_entry["user"] = {"token": token}
                        logger.info("Injected google-auth-generated bearer token for GKE cluster %s", cluster.name)
                except Exception as e:
                    logger.warning(
                        "Failed to generate google-auth GCP token for %s, falling back to exec plugin: %s",
                        cluster.name,
                        e,
                    )

        # For Azure / AKS clusters, mint an OAuth access token scoped to AKS AAD Server
        # via pure Python OAuth2 token exchange and rewrite the kubeconfig user to
        # use it as a static token. Mirrors the EKS and GKE paths: avoids needing
        # `az` CLI or `kubelogin` inside the container and prevents token expiration.
        elif not has_static_creds and cluster.cloud_provider in ["azure", "aks"]:
            from services.credentials_service import get_azure_service_principal_info

            project, cred_db, cred_ctx = self._resolve_project_and_db(cluster)
            try:
                azure_info = get_azure_service_principal_info(project, cred_db)
            finally:
                if cred_ctx is not None:
                    cred_ctx.__exit__(None, None, None)

            if not azure_info:
                logger.warning(
                    "No Azure service-principal credentials configured for cluster %s "
                    "(project '%s'); static token in kubeconfig will be used and "
                    "may expire",
                    cluster.name,
                    project.name if project else "<none>",
                )
            else:
                try:
                    tenant_id, client_id, client_secret = azure_info
                    token = self._generate_azure_token(tenant_id, client_id, client_secret)
                    if token:
                        for user_entry in kubeconfig_dict.get("users", []):
                            user_entry["user"] = {"token": token}
                        logger.info("Injected pure-Python OAuth bearer token for Azure AKS cluster %s", cluster.name)
                except Exception as e:
                    logger.warning("Failed to generate Azure AKS token for %s: %s", cluster.name, e)

        raw_cid = getattr(cluster, "id", None)
        proxy_env = "|".join(
            os.environ.get(k, "")
            for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy")
        )
        fingerprint = hashlib.sha256(
            json.dumps(
                {"kc": kubeconfig_dict, "ctx": getattr(cluster, "context", None), "proxy": proxy_env},
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        cache_key = (
            (raw_cid, fingerprint)
            if pooled and isinstance(raw_cid, int) and not isinstance(raw_cid, bool)
            else None
        )

        now = time.monotonic()
        stale_clients: list[client.ApiClient] = []
        if cache_key is not None:
            with self._shared_api_clients_lock:
                expired_keys = [
                    k for k, (ts, _) in self._shared_api_clients.items() if (now - ts) >= _API_CLIENT_TTL_SECONDS
                ]
                for k in expired_keys:
                    _, old_ac = self._shared_api_clients.pop(k)
                    stale_clients.append(old_ac)
                hit = self._shared_api_clients.get(cache_key)
                if hit is not None:
                    self._shared_api_clients.move_to_end(cache_key)
                    cached_ac = hit[1]
                else:
                    cached_ac = None
            for old_ac in stale_clients:
                _close_api_client_quietly(old_ac)
            if cached_ac is not None:
                return cached_ac

        # Load into an explicit Configuration instance (never mutating global Configuration._default).
        cfg = client.Configuration()
        k8s_config.load_kube_config_from_dict(
            kubeconfig_dict,
            context=cluster.context,
            client_configuration=cfg,
            persist_config=False,
        )
        # Connect-only retry on fresh ephemeral port so Dual-WAN ECMP re-hashes onto
        # the healthy WAN in <3s without ever retrying non-idempotent reads/writes.
        cfg.retries = urllib3.util.Retry(
            total=2,
            connect=2,
            read=0,
            redirect=0,
            status=0,
            other=0,
            backoff_factor=0.15,
        )
        if not pooled:
            cfg.connection_pool_maxsize = 4
            unpooled_client = client.ApiClient(configuration=cfg, pool_threads=1)
            setattr(unpooled_client, "_forge_cluster_id", raw_cid)
            return unpooled_client

        cfg.connection_pool_maxsize = 24
        api_client = _BoundedApiClient(cfg)
        setattr(api_client, "_forge_cluster_id", raw_cid)

        if cache_key is not None:
            evicted: list[client.ApiClient] = []
            with self._shared_api_clients_lock:
                existing = self._shared_api_clients.get(cache_key)
                if existing is not None and (now - existing[0]) < _API_CLIENT_TTL_SECONDS:
                    self._shared_api_clients.move_to_end(cache_key)
                    winner = existing[1]
                    evicted.append(api_client)
                    api_client = winner
                else:
                    if existing is not None:
                        evicted.append(existing[1])
                    self._shared_api_clients[cache_key] = (now, api_client)
                    self._shared_api_clients.move_to_end(cache_key)
                    while len(self._shared_api_clients) > _API_CLIENT_MAX_ENTRIES:
                        _, old_ac = self._shared_api_clients.popitem(last=False)
                        evicted.append(old_ac)
            for old_ac in evicted:
                _close_api_client_quietly(old_ac)

        return api_client

    @staticmethod
    def _generate_eks_token(
        cluster: KubernetesCluster,
        aws_env: dict,
        kubeconfig_dict: dict | None = None,
    ) -> str | None:
        """
        Generate an EKS bearer token using boto3 STS presigned GetCallerIdentity.

        Resolves real EKS cluster name (from ``exec.args`` ``--cluster-name``,
        ``meta_data.eks_cluster_name`` / ``cluster_arn``, or ARN context),
        home region (``cluster.region``, ``--region``, EKS endpoint URL, or env),
        and optional ``--role-arn`` assumption before signing.

        Returns:
            Base64-encoded presigned URL token prefixed with 'k8s-aws-v1.', or None on failure.
        """
        import base64

        from services.kubeconfig_normalizer import (
            extract_eks_kubeconfig_metadata,
            extract_region_from_eks_endpoint,
        )

        meta = getattr(cluster, "meta_data", None) or {}
        if not isinstance(meta, dict):
            meta = {}
        kc_meta = (
            extract_eks_kubeconfig_metadata(kubeconfig_dict, getattr(cluster, "context", None))
            if kubeconfig_dict
            else {}
        )

        # Extract cluster name — must be the BARE EKS cluster name (not an ARN or local context alias).
        cluster_name = kc_meta.get("eks_cluster_name") or meta.get("eks_cluster_name")
        if not cluster_name:
            if meta.get("cluster_arn") and len(str(meta["cluster_arn"]).split("/")) >= 2:
                cluster_name = str(meta["cluster_arn"]).split("/")[-1]
            else:
                cluster_name = getattr(cluster, "context", None) or cluster.name
                if isinstance(cluster_name, str) and ":cluster/" in cluster_name:
                    cluster_name = cluster_name.split(":cluster/", 1)[-1]

        # The cluster's own home region MUST win over any inherited AWS_REGION /
        # AWS_DEFAULT_REGION from the backend's process env.
        region = (
            getattr(cluster, "region", None)
            or kc_meta.get("region")
            or extract_region_from_eks_endpoint(getattr(cluster, "api_server", None))
            or aws_env.get("AWS_REGION")
            or aws_env.get("AWS_DEFAULT_REGION")
            or "us-east-1"
        )
        role_arn = kc_meta.get("role_arn") or meta.get("eks_role_arn")
        access_key = aws_env.get("AWS_ACCESS_KEY_ID") or "default"
        cluster_id = getattr(cluster, "id", getattr(cluster, "name", "default"))
        cache_key = f"eks_token:{cluster_id}:{cluster_name}:{region}:{role_arn or ''}:{access_key}"
        # The token is a bearer credential; it is stored encrypted in Redis.
        cached = cache.get(cache_key)
        cached_token = decrypt_value_or_none(cached) if isinstance(cached, str) else None
        if cached_token:
            logger.debug("Using cached EKS token for cluster %s", getattr(cluster, "name", "unknown"))
            return cached_token

        try:
            import boto3
            from botocore.auth import SigV4QueryAuth
            from botocore.awsrequest import AWSRequest
        except ImportError:
            logger.warning("boto3/botocore not available — cannot generate EKS token natively")
            return None

        session = boto3.Session(
            aws_access_key_id=aws_env.get("AWS_ACCESS_KEY_ID"),
            aws_secret_access_key=aws_env.get("AWS_SECRET_ACCESS_KEY"),
            aws_session_token=aws_env.get("AWS_SESSION_TOKEN"),
            region_name=region,
        )

        # Detect truly absent credentials via boto3's full resolution chain
        # (env vars, ~/.aws/credentials, IMDS, IRSA/web-identity token file).
        if session.get_credentials() is None:
            from services.credentials_service import CredentialUnavailableError

            raise CredentialUnavailableError(
                f"No AWS credentials resolved for cluster '{cluster.name}' — "
                "bind a credential template or configure a default template."
            )

        if role_arn:
            from botocore.config import Config

            sts = session.client(
                "sts",
                region_name=region,
                config=Config(connect_timeout=3, read_timeout=8, retries={"max_attempts": 2}),
            )
            assumed = sts.assume_role(
                RoleArn=role_arn,
                RoleSessionName="bnk-forge-eks",
            )["Credentials"]
            session = boto3.Session(
                aws_access_key_id=assumed["AccessKeyId"],
                aws_secret_access_key=assumed["SecretAccessKey"],
                aws_session_token=assumed["SessionToken"],
                region_name=region,
            )

        regional_sts_url = f"https://sts.{region}.amazonaws.com/?Action=GetCallerIdentity&Version=2011-06-15"

        credentials = session.get_credentials().get_frozen_credentials()
        signer = SigV4QueryAuth(credentials, "sts", region, expires=60)
        request = AWSRequest(
            method="GET",
            url=regional_sts_url,
            headers={
                "x-k8s-aws-id": cluster_name,
            },
        )
        signer.add_auth(request)

        # The fully signed URL (with auth params in query string) is the token payload
        signed_url = request.url

        # Encode as k8s-aws-v1 token
        token = "k8s-aws-v1." + base64.urlsafe_b64encode(signed_url.encode("utf-8")).rstrip(b"=").decode("utf-8")

        cache.set(cache_key, encrypt_value(token), ttl_seconds=_TOKEN_TTL_SECONDS)
        logger.info("Generated EKS bearer token for cluster %s (region=%s)", cluster_name, region)
        return token

    @classmethod
    def _generate_gcp_token(cls, sa_info: dict) -> str | None:
        """
        Generate a GCP access token for a GKE cluster from a service-account
        key dict, using google-auth.  This is the Python-native equivalent of
        ``gke-gcloud-auth-plugin`` and does not require the gcloud CLI.

        The token is a Google OAuth2 access token (~1 hour TTL) with the
        ``cloud-platform`` scope, which GKE accepts as a bearer token.
        Cached in-memory until shortly before the token's real expiry (with a
        5-minute safety buffer) to prevent redundant network calls.

        Returns the token string, or None on failure.
        """
        client_email = sa_info.get("client_email", "")
        now = time.time()
        if client_email:
            cached = cls._gcp_token_cache.get(client_email)
            if cached and cached[1] > now:
                return cached[0]
            try:
                from core.cache import cache
                from core.encryption import decrypt_value

                redis_cached = cache.get(f"k8s:gcp_token:{client_email}")
                if redis_cached and isinstance(redis_cached, str):
                    decrypted = decrypt_value(redis_cached)
                    if decrypted:
                        cls._gcp_token_cache[client_email] = (decrypted, now + 300)
                        return decrypted
            except Exception:
                pass

        try:
            from google.auth.transport.requests import Request  # noqa: F401
            from google.oauth2 import service_account
        except ImportError:
            logger.warning("google-auth not available — cannot generate GCP token natively")
            return None

        try:
            from services.gcp_service import gcp_auth_request

            credentials = service_account.Credentials.from_service_account_info(
                sa_info,
                scopes=["https://www.googleapis.com/auth/cloud-platform"],
            )
            with gcp_auth_request() as auth_req:
                credentials.refresh(auth_req)

            token = credentials.token
            if token and client_email:
                # Derive the cache TTL from the token's real expiry (google-auth
                # stores it as a naive UTC datetime), mirroring the Azure path, with
                # a 5-minute safety buffer and a 60s floor. Fall back to a 1-hour
                # assumption if the expiry is unavailable.
                expiry = getattr(credentials, "expiry", None)
                if isinstance(expiry, datetime):
                    expires_in = (expiry - datetime.utcnow()).total_seconds()
                else:
                    expires_in = 3600
                ttl = max(60, expires_in - 300)
                cls._gcp_token_cache[client_email] = (token, now + ttl)
                try:
                    from core.cache import cache
                    from core.encryption import encrypt_value

                    cache.set(
                        f"k8s:gcp_token:{client_email}",
                        encrypt_value(token),
                        ttl_seconds=int(ttl),
                    )
                except Exception:
                    pass
            logger.info(
                "Generated GCP access token for service account %s",
                client_email or "<unknown>",
            )
            return token
        except Exception as e:
            logger.warning("Failed to generate GCP access token for %s: %s", client_email or "unknown", e)
            if client_email:
                cls._gcp_token_cache[client_email] = (None, now + 120)
            return None

    @classmethod
    def _generate_azure_token(cls, tenant_id: str, client_id: str, client_secret: str) -> str | None:
        """
        Generate an AKS bearer token using Azure OAuth2 client_credentials flow.
        Cached in-memory and encrypted in Redis across workers.
        """
        import hashlib

        secret_tag = hashlib.sha256(client_secret.encode("utf-8")).hexdigest()[:12]
        cache_key = f"{tenant_id}:{client_id}:{secret_tag}"
        now = time.time()
        cached = cls._azure_token_cache.get(cache_key)
        if cached and cached[1] > now:
            return cached[0]
        try:
            from core.cache import cache
            from core.encryption import decrypt_value

            redis_cached = cache.get(f"k8s:azure_token:{cache_key}")
            if redis_cached and isinstance(redis_cached, str):
                decrypted = decrypt_value(redis_cached)
                if decrypted:
                    cls._azure_token_cache[cache_key] = (decrypted, now + 300)
                    return decrypted
        except Exception:
            pass

        from services.azure_oauth_service import request_azure_oauth_token

        # Microsoft AKS Azure AD Server Application ID
        # Authority: https://learn.microsoft.com/en-us/azure/aks/azure-ad-integration-cli
        aks_aad_server_app_id = "6dae42f8-4368-4678-94ff-3960e28e3630"
        try:
            token_data = request_azure_oauth_token(
                tenant_id=tenant_id,
                data={
                    "grant_type": "client_credentials",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "scope": f"{aks_aad_server_app_id}/.default",
                },
                timeout=15,
            )
            token = token_data.get("access_token")
            if token:
                expires_in = token_data.get("expires_in", 3600)
                ttl = max(60, expires_in - 300)
                cls._azure_token_cache[cache_key] = (token, now + ttl)
                try:
                    from core.cache import cache
                    from core.encryption import encrypt_value

                    cache.set(
                        f"k8s:azure_token:{cache_key}",
                        encrypt_value(token),
                        ttl_seconds=int(ttl),
                    )
                except Exception:
                    pass
                return token
        except Exception as e:
            logger.error("Failed to fetch AKS OAuth bearer token from Azure: %s", e)
            raise
        return None

    @staticmethod
    def _maybe_open_ssh_tunnel(cluster: KubernetesCluster) -> int | None:
        """Delegate to shared cluster_utils._maybe_open_ssh_tunnel()."""
        return _maybe_open_ssh_tunnel(cluster)

    def test_connection(self, cluster_id: int) -> dict[str, Any]:
        """Test connection to cluster."""
        # An open breaker skips kubeconfig loading too (SSH tunnel, cloud token).
        if registry.is_open("cluster", cluster_id):
            raise breaker_open_error("cluster", cluster_id)
        try:
            cluster = self.get_cluster(cluster_id)
            api_client = self.load_kubeconfig(cluster)
            version_info = self._probe_api_server(cluster_id, api_client)

            return {
                "success": True,
                "message": "Connection successful",
                "cluster_name": cluster.name,
                "version": f"{version_info.major}.{version_info.minor}",
                "api_server": cluster.api_server,
                "cloud_provider": cluster.cloud_provider,
                "region": cluster.region,
            }
        except BreakerOpenError:
            raise
        except ApiException as e:
            logger.error(f"Kubernetes API error during connection test: {e}")
            msg = f"Kubernetes API error: {e.reason}"
            if e.status in (401, 403) and cluster.cloud_provider in ("aws", "eks"):
                caller_arn = self._resolve_aws_caller_arn(cluster)
                arn_note = f" Authenticated AWS principal: {caller_arn}." if caller_arn else ""
                if e.status == 401:
                    msg = (
                        f"EKS API rejected authentication (401 Unauthorized).{arn_note} "
                        f"Verify that this IAM principal has an EKS Access Entry or aws-auth ConfigMap mapping "
                        f"on cluster '{cluster.name}'."
                    )
                else:
                    msg = (
                        f"EKS RBAC denied access (403 Forbidden).{arn_note} "
                        f"Grant cluster-admin or view RBAC permissions via EKS Access Entry."
                    )
            return {"success": False, "message": msg, "status_code": e.status}
        except Exception as e:
            logger.error(f"Connection test failed: {e}")
            return {"success": False, "message": str(e)}

    def _resolve_aws_caller_arn(self, cluster: KubernetesCluster) -> str | None:
        """Best-effort sts:GetCallerIdentity lookup for diagnostics on 401/403 EKS errors."""
        try:
            import boto3
            from botocore.config import Config

            from services.credentials_service import get_cloud_credentials_env

            aws_env = get_cloud_credentials_env(cluster.project, self.db, strict=False)
            region = cluster.region or aws_env.get("AWS_REGION") or aws_env.get("AWS_DEFAULT_REGION") or "us-east-1"
            session = boto3.Session(
                aws_access_key_id=aws_env.get("AWS_ACCESS_KEY_ID"),
                aws_secret_access_key=aws_env.get("AWS_SECRET_ACCESS_KEY"),
                aws_session_token=aws_env.get("AWS_SESSION_TOKEN"),
                region_name=region,
            )
            role_arn = (cluster.meta_data or {}).get("eks_role_arn") if isinstance(cluster.meta_data, dict) else None
            if role_arn:
                return f"{role_arn} (via --role-arn)"
            sts = session.client(
                "sts",
                region_name=region,
                config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 1}),
            )
            return sts.get_caller_identity().get("Arn")
        except Exception:
            return None

    @with_breaker("cluster", target_id_arg="cluster_id")
    def _probe_api_server(self, cluster_id: int, api_client: client.ApiClient) -> Any:
        """The wire calls of test_connection, behind the cluster breaker.

        Raises on failure so the breaker records it (test_connection itself
        returns a failure dict, which the breaker would count as a success).
        """
        # Bound the wire attempt: connect=3s, read=8s.
        client.CoreV1Api(api_client).list_namespace(limit=1, _request_timeout=DEFAULT_K8S_TIMEOUT)
        return client.VersionApi(api_client).get_code(_request_timeout=DEFAULT_K8S_TIMEOUT)

    def list_namespaces(self, cluster_id: int, force: bool = False) -> list[str]:
        """List all namespaces in a cluster."""
        cache_key = f"k8s:namespaces:{cluster_id}"
        if not force:
            cached = cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        cluster = self.get_cluster(cluster_id)
        api_client = self.load_kubeconfig(cluster)
        v1 = client.CoreV1Api(api_client)

        namespaces = v1.list_namespace(_request_timeout=DEFAULT_K8S_TIMEOUT)
        result = [ns.metadata.name for ns in namespaces.items]
        cache.set(cache_key, result, ttl_seconds=60)
        return result

    def get_node_count(self, cluster_id: int, force: bool = False) -> int:
        """Get the total number of nodes in a cluster."""
        cache_key = f"k8s:nodes:count:{cluster_id}"
        if not force:
            cached = cache.get(cache_key)
            if cached is not None and isinstance(cached, int):
                return cached

        cluster = self.get_cluster(cluster_id)
        api_client = self.load_kubeconfig(cluster)
        v1 = client.CoreV1Api(api_client)

        nodes = v1.list_node(_request_timeout=DEFAULT_K8S_TIMEOUT)
        result = len(nodes.items)
        cache.set(cache_key, result, ttl_seconds=60)
        return result


atexit.register(KubernetesServiceBase.clear_api_client_cache)
