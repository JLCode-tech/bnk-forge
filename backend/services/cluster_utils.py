"""
Shared Kubernetes Cluster Utilities

DRY utilities for cluster operations used by multiple services
(kubernetes_service.py, helm_service.py, etc.)
"""
import logging
import os
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from sqlalchemy.orm import Session

from core.encryption import decrypt_value
from models import KubernetesCluster
from services.kubeconfig_normalizer import (
    NormalizationSource,
    normalize_kubeconfig,
    rewrite_kubeconfig_for_tunnel,
)

logger = logging.getLogger(__name__)


def _try_backfill_kubeconfig_from_source_module(
    cluster: KubernetesCluster, db: Session
) -> bool:
    """If an auto-registered cluster has no kubeconfig, try to read one from
    its source module's terraform outputs. Returns True if the cluster was
    updated (caller should commit).

    Also corrects ``cluster.context`` to match the kubeconfig's
    current-context — the auto-register path used to default it to the
    cluster's display name, which doesn't match the IBM-issued context.
    """
    meta = cluster.meta_data or {}
    source_module_id = meta.get("source_module_id")
    if not source_module_id:
        return False

    from core.encryption import encrypt_value
    from models import ProjectModule
    from services.cluster_management_service import ClusterManagementService

    module = db.query(ProjectModule).filter(ProjectModule.id == int(source_module_id)).first()
    if module is None:
        return False

    yaml_text = ClusterManagementService._decode_module_kubeconfig_output(module.outputs or {})
    if not yaml_text:
        return False

    # Assert invariant — module outputs must be portable; hard-fail if not so the
    # bug surfaces loudly (kubeconfig_invariant_violation).
    try:
        from services.kubernetes.auth_lifecycle import validate_kubeconfig_security

        yaml_text = normalize_kubeconfig(yaml_text, source=NormalizationSource.MODULE_OUTPUT)
        validate_kubeconfig_security(yaml_text)
    except Exception as norm_exc:
        logger.error(
            "kubeconfig_invariant_violation: module %s outputs contain non-portable kubeconfig "
            "for cluster %s: %s",
            source_module_id, cluster.name, norm_exc,
        )
        raise

    cluster.kubeconfig_encrypted = encrypt_value(yaml_text)
    new_context = ClusterManagementService._kubeconfig_default_context(yaml_text)
    if new_context:
        cluster.context = new_context
    logger.info(
        "Backfilled kubeconfig for cluster %s (id=%s) from module %s outputs",
        cluster.name, cluster.id, source_module_id,
    )
    return True


def get_cluster(db: Session, cluster_id: int) -> KubernetesCluster:
    """
    Get cluster configuration from database.

    Args:
        db: Database session
        cluster_id: Cluster ID

    Returns:
        KubernetesCluster object

    Raises:
        ValueError: If cluster not found
    """
    cluster = db.query(KubernetesCluster).filter(
        KubernetesCluster.id == cluster_id
    ).first()
    if not cluster:
        raise ValueError(f"Cluster {cluster_id} not found")
    return cluster


@contextmanager
def kubeconfig_for_cluster(
    cluster: KubernetesCluster, db: Session
) -> Generator[str, None, None]:
    """
    Context manager that creates a temporary kubeconfig file and guarantees cleanup.

    Usage:
        with kubeconfig_for_cluster(cluster, db) as kubeconfig_path:
            api = kr8s.api(kubeconfig=kubeconfig_path)
            # ... use api ...
        # temp file is automatically deleted here

    Yields:
        str: Path to the temporary kubeconfig file
    """
    kubeconfig_path = _write_kubeconfig(cluster, db)
    try:
        yield kubeconfig_path
    finally:
        _cleanup_kubeconfig(kubeconfig_path)


def prepare_kubeconfig(cluster: KubernetesCluster, db: Session) -> Any:
    """
    Prepare kubeconfig file for cluster operations.

    IMPORTANT: Caller MUST clean up the temp file when done.
    Prefer using `kubeconfig_for_cluster()` context manager instead,
    which guarantees cleanup.

    For EKS clusters, also sets AWS credentials in environment so that
    the kubeconfig's 'aws eks get-token' command can authenticate.

    For SSH/on-prem clusters, opens an SSH tunnel and rewrites the
    kubeconfig server URL to route through the tunnel.

    Args:
        cluster: Kubernetes cluster configuration
        db: Database session (for credential lookup)

    Returns:
        Temporary file object (NamedTemporaryFile) - caller must clean up
        Use .name to get the file path, and os.unlink(.name) to delete.

    Raises:
        ValueError: If cluster has no kubeconfig
    """
    kubeconfig_path = _write_kubeconfig(cluster, db)

    # Return a simple object with .name for backward compat with callers
    # that do kubeconfig_file.name
    class _KubeconfigFile:
        def __init__(self, path: str):
            self.name = path
        def close(self):
            pass  # already closed
    return _KubeconfigFile(kubeconfig_path)


def _write_kubeconfig(cluster: KubernetesCluster, db: Session) -> str:
    """
    Internal: write kubeconfig to a temp file and return the path.
    Sets up SSH tunnels and AWS credentials as needed.

    Returns:
        str: Path to the temporary kubeconfig file. Caller must delete.
    """
    if not cluster.kubeconfig_encrypted:
        if _try_backfill_kubeconfig_from_source_module(cluster, db):
            db.commit()
            db.refresh(cluster)
        if not cluster.kubeconfig_encrypted:
            raise ValueError(f"Cluster {cluster.name} has no kubeconfig configured")

    ca_bundle = "/home/bnkforge/.bnk-forge-ca-bundle.crt"
    if os.path.exists(ca_bundle):
        for env_var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
            if env_var not in os.environ:
                os.environ[env_var] = ca_bundle

    # Decrypt kubeconfig
    kubeconfig_content = decrypt_value(cluster.kubeconfig_encrypted)
    if not kubeconfig_content:
        raise ValueError("Failed to decrypt kubeconfig")

    # Defense-in-depth: assert portability before writing to disk.
    # A KubeconfigUnportableError here means a legacy DB row survived pre-fix;
    # the error message instructs the user to re-upload.
    kubeconfig_content = normalize_kubeconfig(
        kubeconfig_content, source=NormalizationSource.INTERNAL_REREAD
    )
    from services.kubernetes.auth_lifecycle import validate_kubeconfig_security

    validate_kubeconfig_security(kubeconfig_content)

    # Check if project uses SSH credential template — open tunnel if so
    tunnel_port = _maybe_open_ssh_tunnel(cluster)
    if tunnel_port:
        # Shared with config_writer (the OpenTofu path) so both tunnel consumers
        # get the same rewrite -- verification ON via tls-server-name where the
        # CA allows it, legacy skip only as a fallback (#7).
        kubeconfig_content = rewrite_kubeconfig_for_tunnel(kubeconfig_content, tunnel_port)

    from services.kubernetes.auth_lifecycle import has_static_k8s_credentials

    has_static_creds = has_static_k8s_credentials(kubeconfig_content, getattr(cluster, "context", None))

    # For EKS/AWS clusters, mint a short-lived k8s-aws-v1 bearer token via boto3
    # STS presigned URL and rewrite the kubeconfig user to a static token
    # (mirroring the GKE path below and KubernetesService.load_kubeconfig).
    # This eliminates dependence on host `~/.aws` profiles (`--profile`), `--role-arn`
    # CLI flags, and thread-unsafe process-global `os.environ` mutations for helm/tofu.
    if not has_static_creds and cluster.cloud_provider in ["eks", "aws"]:
        import yaml as yaml_lib

        from services.credentials_service import get_cloud_credentials_env
        from services.kubernetes._base import KubernetesServiceBase

        project = cluster.project
        aws_env = get_cloud_credentials_env(project, db, strict=True)
        kubeconfig_dict = yaml_lib.safe_load(kubeconfig_content) or {}
        token = KubernetesServiceBase._generate_eks_token(cluster, aws_env, kubeconfig_dict)
        if token:
            for user_entry in kubeconfig_dict.get("users", []):
                if isinstance(user_entry, dict):
                    user_entry["user"] = {"token": token}
            kubeconfig_content = yaml_lib.dump(kubeconfig_dict, default_flow_style=False)
            logger.info("Injected boto3 EKS bearer token into temp kubeconfig for %s", cluster.name)

    # For GKE/GCP clusters, mint an OAuth access token via google-auth and
    # rewrite the kubeconfig user to a static bearer token.  Required for
    # shell-out clients (helm, kubectl) — they don't share the in-process
    # rewrite done by KubernetesService, so they hit the kubeconfig's
    # `gke-gcloud-auth-plugin` exec block which isn't installed in the
    # backend container.  Mirrors the EKS token-rewrite path on KubernetesService.
    elif not has_static_creds and cluster.cloud_provider in ["gke", "gcp"]:
        from services.credentials_service import get_gcp_service_account_info
        project = cluster.project
        sa_info = get_gcp_service_account_info(project, db)
        if not sa_info:
            logger.warning(
                "No GCP service-account credentials configured for cluster %s "
                "(project '%s'); shell-out clients will fail without "
                "gke-gcloud-auth-plugin in the container",
                cluster.name, project.name if project else "<none>",
            )
        else:
            try:
                token = _generate_gcp_token(sa_info)
                if token:
                    import yaml as yaml_lib
                    kubeconfig_dict = yaml_lib.safe_load(kubeconfig_content)
                    for user_entry in kubeconfig_dict.get("users", []):
                        user_entry["user"] = {"token": token}
                    kubeconfig_content = yaml_lib.dump(
                        kubeconfig_dict, default_flow_style=False
                    )
                    logger.info(
                        "Injected google-auth-generated bearer token into "
                        "kubeconfig for GKE cluster %s", cluster.name,
                    )
            except Exception as e:
                logger.warning(
                    "Failed to generate google-auth GCP token for %s, "
                    "falling back to exec plugin: %s", cluster.name, e,
                )
    elif not has_static_creds and cluster.cloud_provider in ["azure", "aks"]:
        from services.credentials_service import get_azure_service_principal_info
        from services.kubernetes._base import KubernetesServiceBase

        project = cluster.project
        azure_info = get_azure_service_principal_info(project, db)
        if azure_info:
            try:
                tenant_id, client_id, client_secret = azure_info
                token = KubernetesServiceBase._generate_azure_token(tenant_id, client_id, client_secret)
                if token:
                    import yaml as yaml_lib
                    kubeconfig_dict = yaml_lib.safe_load(kubeconfig_content) or {}
                    for user_entry in kubeconfig_dict.get("users", []):
                        if isinstance(user_entry, dict):
                            user_entry["user"] = {"token": token}
                    kubeconfig_content = yaml_lib.dump(kubeconfig_dict, default_flow_style=False)
                    logger.info("Injected Azure AKS OAuth bearer token into temp kubeconfig for %s", cluster.name)
            except Exception as e:
                logger.warning("Failed to generate Azure AKS token for %s: %s", cluster.name, e)

    # Create temporary kubeconfig file
    fd, kubeconfig_path = tempfile.mkstemp(suffix='.yaml', prefix='kubeconfig-')
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(kubeconfig_content)
    except Exception:
        # If write fails, clean up the file descriptor
        try:
            os.close(fd)
        except OSError:
            pass
        _cleanup_kubeconfig(kubeconfig_path)
        raise
    return kubeconfig_path


write_temp_kubeconfig = _write_kubeconfig


def _cleanup_kubeconfig(kubeconfig_path: str | None) -> None:
    """Safely delete a temporary kubeconfig file."""
    if kubeconfig_path:
        try:
            os.unlink(kubeconfig_path)
        except OSError:
            pass


def _resolve_ssh_tunnel_relations(cluster: KubernetesCluster) -> tuple[Any, Any]:
    """Return (cluster_ssh_credential, project_with_ssh_credential) safely even if cluster is detached."""
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.orm import selectinload

    state = sa_inspect(cluster, raiseerr=False)
    if state is None or not state.detached:
        return getattr(cluster, "ssh_credential", None), getattr(cluster, "project", None)

    c_dict = cluster.__dict__
    has_cred = ("ssh_credential" in c_dict) or not getattr(cluster, "ssh_credential_id", None)
    has_proj = ("project" in c_dict) or not getattr(cluster, "project_id", None)
    if has_proj and c_dict.get("project") is not None:
        proj_obj = c_dict["project"]
        proj_state = sa_inspect(proj_obj, raiseerr=False)
        if proj_state is not None and proj_state.detached and getattr(proj_obj, "ssh_credential_id", None):
            has_proj = "ssh_credential" in proj_obj.__dict__

    if has_cred and has_proj:
        return c_dict.get("ssh_credential"), c_dict.get("project")

    from database import get_db_context
    from models import Project
    from models.ssh_credential import SSHCredential

    with get_db_context() as tmp_db:
        cred_id = getattr(cluster, "ssh_credential_id", None)
        proj_id = getattr(cluster, "project_id", None)
        ssh_cred = tmp_db.query(SSHCredential).filter(SSHCredential.id == cred_id).first() if cred_id else None
        proj = (
            tmp_db.query(Project)
            .options(selectinload(Project.ssh_credential))
            .filter(Project.id == proj_id)
            .first()
            if proj_id
            else None
        )
        tmp_db.expunge_all()
        return ssh_cred, proj


def _maybe_open_ssh_tunnel(cluster: KubernetesCluster) -> int | None:
    """
    Check if the cluster has SSH tunneling enabled (per-cluster opt-in).
    If so, open/reuse an SSH tunnel and return the local port.
    Returns None if tunneling is not enabled.

    SSH credential resolution order:
      1. Per-cluster SSHCredential (ssh_credential_id)
      2. Project-level SSHCredential (project.ssh_credential_id)

    SSH is orthogonal to cloud_provider: an AWS cluster behind a private VPC
    might need SSH tunneling, and an on-prem cluster might not.

    Shared by kubernetes_service.py and cluster_utils.prepare_kubeconfig().
    """
    try:
        # Per-cluster opt-in: only tunnel if explicitly enabled
        if not cluster.ssh_tunnel_enabled:
            return None

        cluster_ssh_cred, project = _resolve_ssh_tunnel_relations(cluster)

        ssh_host = None
        ssh_port = 22
        ssh_username = None
        ssh_auth_type = "key"
        ssh_password_encrypted = None
        ssh_key_encrypted = None
        ssh_key_passphrase_encrypted = None
        resolved_from = None

        # 1. First-class: per-cluster SSHCredential
        if cluster.ssh_credential_id and cluster_ssh_cred:
            cred = cluster_ssh_cred
            # ssh_host_override allows reusing a credential's key for a different host
            # (e.g. kind on a directly-reachable node that shares the jumphost's SSH key)
            ssh_host = cluster.ssh_host_override or cred.host
            ssh_port = cred.port or 22
            ssh_username = cred.username
            ssh_auth_type = cred.auth_type or "key"
            ssh_password_encrypted = cred.password_encrypted
            ssh_key_encrypted = cred.private_key_encrypted
            ssh_key_passphrase_encrypted = cred.key_passphrase_encrypted
            if cluster.ssh_host_override:
                resolved_from = f"cluster.ssh_credential (id={cred.id}, host_override={cluster.ssh_host_override})"
            else:
                resolved_from = f"cluster.ssh_credential (id={cred.id})"

        # 2. First-class: project-level SSHCredential
        if not ssh_host:
            if project and project.ssh_credential_id and project.ssh_credential:
                cred = project.ssh_credential
                ssh_host = cred.host
                ssh_port = cred.port or 22
                ssh_username = cred.username
                ssh_auth_type = cred.auth_type or "key"
                ssh_password_encrypted = cred.password_encrypted
                ssh_key_encrypted = cred.private_key_encrypted
                ssh_key_passphrase_encrypted = cred.key_passphrase_encrypted
                resolved_from = f"project.ssh_credential (id={cred.id})"

        # Legacy fallbacks removed (K8S-013).
        # ssh_credential_template_id and project.credential_template SSH paths
        # are no longer supported. All SSH operations use ssh_credential_id.

        if not ssh_host:
            logger.warning(
                f"Cluster {cluster.name} has ssh_tunnel_enabled but no SSH credential found. "
                f"Set an SSH credential on the cluster or project."
            )
            return None

        logger.debug(f"Cluster {cluster.name}: SSH credential resolved from {resolved_from}")

        # If the project has a separate SSH credential from the cluster
        # (typical bare-metal: project.ssh_credential = jumphost,
        # cluster.ssh_credential = host's own creds), the tunnel must
        # hop through the jumphost first — the worker can't reach the
        # host's mgmt IP directly. Without this, paramiko gets
        # "Connection refused" at SSH layer and the OpenTofu modules see
        # "connection refused" at the K8s API layer downstream.
        jumphost_dict: dict | None = None
        if (
            project
            and project.ssh_credential_id
            and project.ssh_credential
            and project.ssh_credential_id != getattr(cluster_ssh_cred, "id", None)
        ):
            jh = project.ssh_credential
            jumphost_dict = {
                "host": jh.host,
                "port": jh.port or 22,
                "username": jh.username,
                "auth_type": jh.auth_type or "key",
                "password_encrypted": jh.password_encrypted,
                "key_encrypted": jh.private_key_encrypted,
                "key_passphrase_encrypted": jh.key_passphrase_encrypted,
            }
            logger.info(
                "Cluster %s tunnel will hop via project jumphost %s@%s:%d",
                cluster.name, jh.username, jh.host, jh.port or 22,
            )

        from services.ssh_tunnel_manager import get_tunnel_manager
        tunnel_mgr = get_tunnel_manager()

        local_port = tunnel_mgr.get_or_open_tunnel(
            cluster_id=cluster.id,
            ssh_host=ssh_host,
            ssh_port=ssh_port,
            ssh_username=ssh_username,
            ssh_auth_type=ssh_auth_type,
            ssh_password_encrypted=ssh_password_encrypted,
            ssh_key_encrypted=ssh_key_encrypted,
            ssh_key_passphrase_encrypted=ssh_key_passphrase_encrypted,
            remote_k8s_host=cluster.ssh_remote_k8s_host or "localhost",
            remote_k8s_port=cluster.ssh_remote_k8s_port or 6443,
            jumphost=jumphost_dict,
        )
        return local_port

    except Exception as e:
        logger.error(f"Failed to open SSH tunnel for cluster {cluster.name}: {e}")
        raise ValueError(f"SSH tunnel error: {e}")


def _generate_gcp_token(sa_info: dict) -> str | None:
    """
    Mint a GKE-compatible OAuth access token from a GCP service-account key dict.

    Python-native equivalent of `gke-gcloud-auth-plugin`.  Returns a Google
    OAuth2 access token (~1h TTL) with the cloud-platform scope, which GKE
    accepts as a bearer.  Returns None if google-auth is not importable.

    Kept module-private; KubernetesServiceBase has its own copy because the
    in-process Python-client rewrite predates this shared utility.  The two
    are intentionally identical — collapse later if a refactor warrants it.
    """
    try:
        from google.auth.transport.requests import Request  # noqa: F401
        from google.oauth2 import service_account
    except ImportError:
        logger.warning("google-auth not available — cannot generate GCP token natively")
        return None

    from services.gcp_service import gcp_auth_request

    credentials = service_account.Credentials.from_service_account_info(
        sa_info,
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )
    with gcp_auth_request() as auth_req:
        credentials.refresh(auth_req)
    return credentials.token


def decrypt_credential(encrypted_value: str, field_name: str) -> str | None:
    """
    Safely decrypt a credential field with error handling.

    Args:
        encrypted_value: The encrypted value to decrypt
        field_name: Name of field (for logging)

    Returns:
        Decrypted value or None if decryption fails
    """
    if not encrypted_value:
        return None
    try:
        return decrypt_value(encrypted_value)
    except Exception as e:
        logger.error(f"Error decrypting {field_name}: {e}")
        return None
