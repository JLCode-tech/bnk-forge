"""
EKS-specific service for auto-registration and kubeconfig generation.

ENG-006: This service retains its own db.commit() calls because it is called
exclusively from Celery tasks (opentofu_tasks.py) which are the outermost callers.
"""

import logging
from typing import Any

import yaml
from sqlalchemy.orm import Session

from core.encryption import encrypt_value
from models import KubernetesCluster, ProjectModule
from services.kubeconfig_normalizer import NormalizationSource, normalize_kubeconfig

logger = logging.getLogger(__name__)

# Required output keys that identify a deployed EKS cluster.
# This list is the single source of truth shared by register_eks_cluster (validation)
# and matches_eks_output_contract (detection) — they must not drift.
_EKS_CONTRACT_REQUIRED_KEYS = (
    "cluster_name",
    "cluster_endpoint",
    "cluster_certificate_authority_data",
    "region",
)


def matches_eks_output_contract(outputs: dict) -> bool:
    """Return True iff *outputs* satisfies the EKS registration contract.

    A module's outputs match the contract when ``cluster_name``,
    ``cluster_endpoint``, ``cluster_certificate_authority_data``, and a region
    indicator (``region``, ``aws_region``, ``eks_cluster_arn``, or ``cluster_arn``)
    are present with non-empty values.

    Args:
        outputs: Module output dict (may be None or empty — both return False).

    Returns:
        True if the outputs identify a deployable EKS cluster; False otherwise.
    """
    if not outputs or not isinstance(outputs, dict):
        return False
    has_core = all(
        bool(_out_val(outputs, key))
        for key in ("cluster_name", "cluster_endpoint", "cluster_certificate_authority_data")
    )
    has_region = any(
        bool(_out_val(outputs, key)) for key in ("region", "aws_region", "eks_cluster_arn", "cluster_arn", "cluster_id")
    )
    return has_core and has_region


def generate_eks_kubeconfig(
    cluster_name: str, cluster_endpoint: str, cluster_ca_data: str, region: str, context_name: str = None
) -> str:
    """
    Generate a kubeconfig YAML for an EKS cluster.

    Uses aws eks get-token for authentication (exec plugin).
    This requires AWS CLI credentials to be configured.

    Args:
        cluster_name: EKS cluster name
        cluster_endpoint: HTTPS endpoint URL
        cluster_ca_data: Base64-encoded CA certificate
        region: AWS region (e.g., 'ap-southeast-2')
        context_name: Optional context name (defaults to cluster_name)

    Returns:
        YAML string with complete kubeconfig
    """
    if not context_name:
        context_name = cluster_name

    kubeconfig = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [
            {
                "name": cluster_name,
                "cluster": {"server": cluster_endpoint, "certificate-authority-data": cluster_ca_data},
            }
        ],
        "contexts": [{"name": context_name, "context": {"cluster": cluster_name, "user": cluster_name}}],
        "current-context": context_name,
        "users": [
            {
                "name": cluster_name,
                "user": {
                    "exec": {
                        "apiVersion": "client.authentication.k8s.io/v1beta1",
                        "command": "aws",
                        "args": ["eks", "get-token", "--cluster-name", cluster_name, "--region", region],
                    }
                },
            }
        ],
    }

    return yaml.dump(kubeconfig)


def _out_val(outputs: dict[str, Any] | None, key: str) -> Any:
    """Extract a scalar output value from flat or Terraform-wrapped ({'value': ...}) outputs."""
    if not isinstance(outputs, dict):
        return None
    raw = outputs.get(key)
    if isinstance(raw, dict) and "value" in raw:
        return raw["value"]
    return raw


def register_eks_cluster(db: Session, eks_module: ProjectModule) -> KubernetesCluster:
    """
    Auto-register an EKS cluster to the Kubernetes page after deployment.

    Args:
        db: Database session
        eks_module: The deployed EKS ProjectModule with outputs

    Returns:
        The created or updated KubernetesCluster record

    Raises:
        ValueError: If required outputs are missing
    """
    # Extract required outputs
    outputs = eks_module.outputs or {}
    cluster_name = _out_val(outputs, "cluster_name")
    cluster_endpoint = _out_val(outputs, "cluster_endpoint")
    cluster_ca_data = _out_val(outputs, "cluster_certificate_authority_data")

    # Extract region from cluster ARN (most accurate - shows actual deployment location).
    # Support both `cluster_arn` and `eks_cluster_arn` (as well as `cluster_id` when it is an ARN).
    region = None
    raw_arn = (
        _out_val(outputs, "cluster_arn") or _out_val(outputs, "eks_cluster_arn") or _out_val(outputs, "cluster_id")
    )
    if isinstance(raw_arn, str) and raw_arn.startswith("arn:aws:eks:"):
        # ARN format: arn:aws:eks:region:account:cluster/name
        arn_parts = raw_arn.split(":")
        if len(arn_parts) >= 4 and arn_parts[3]:
            region = arn_parts[3]

    # Fallback 1: explicit region output from module
    if not region:
        region = _out_val(outputs, "region") or _out_val(outputs, "aws_region")

    # Fallback 2: use project region or project variable_defaults if ARN/output extraction failed
    if not region and getattr(eks_module, "project", None) is not None:
        region = getattr(eks_module.project, "region", None)
        if not region:
            proj_vars = getattr(eks_module.project, "project_variables", None) or {}
            if isinstance(proj_vars, dict):
                var_defaults = proj_vars.get("variable_defaults") or {}
                if isinstance(var_defaults, dict):
                    region = var_defaults.get("aws_region") or var_defaults.get("region")

    # Validate required outputs
    if not all([cluster_name, cluster_endpoint, cluster_ca_data, region]):
        missing = []
        if not cluster_name:
            missing.append("cluster_name")
        if not cluster_endpoint:
            missing.append("cluster_endpoint")
        if not cluster_ca_data:
            missing.append("cluster_certificate_authority_data")
        if not region:
            missing.append("region")
        raise ValueError(f"Missing required EKS outputs for registration: {', '.join(missing)}")

    # Generate kubeconfig
    logger.info(f"Generating kubeconfig for EKS cluster {cluster_name}")
    kubeconfig_yaml = generate_eks_kubeconfig(
        cluster_name=cluster_name, cluster_endpoint=cluster_endpoint, cluster_ca_data=cluster_ca_data, region=region
    )

    # Assert invariant — EKS kubeconfig builder must produce portable output.
    # Hard-fail on violation (kubeconfig_invariant_violation) so the bug surfaces loudly.
    try:
        kubeconfig_yaml = normalize_kubeconfig(kubeconfig_yaml, source=NormalizationSource.CLOUD_API_GENERATED)
    except Exception as norm_exc:
        logger.error(
            "kubeconfig_invariant_violation: EKS kubeconfig builder produced non-portable output for cluster %s: %s",
            cluster_name,
            norm_exc,
        )
        raise

    # Encrypt kubeconfig
    logger.info(f"Encrypting kubeconfig for cluster {cluster_name}")
    kubeconfig_encrypted = encrypt_value(kubeconfig_yaml)

    resolved_arn = (
        _out_val(outputs, "cluster_arn") or _out_val(outputs, "eks_cluster_arn") or _out_val(outputs, "cluster_id")
    )
    cluster_version = _out_val(outputs, "cluster_version") or _out_val(outputs, "eks_cluster_version")
    oidc_provider_url = _out_val(outputs, "oidc_provider_url") or _out_val(outputs, "cluster_oidc_issuer_url")
    mod_path = (
        (getattr(eks_module, "path_in_project", None) or "").rstrip("/")
        or (getattr(getattr(eks_module, "library_module", None), "path", None) or "").rstrip("/")
    )
    is_brownfield_register = mod_path.endswith("-register")
    meta_payload = {
        "auto_registered": True,
        "source_module_id": eks_module.id,
        "cluster_arn": resolved_arn,
        "oidc_provider_url": oidc_provider_url,
        "nodegroup_name": _out_val(outputs, "nodegroup_name"),
        "nodegroup_status": _out_val(outputs, "nodegroup_status"),
    }
    if is_brownfield_register:
        meta_payload["pre_existing"] = True

    # Check if cluster already registered by name in this project
    existing = (
        db.query(KubernetesCluster)
        .filter(KubernetesCluster.name == cluster_name, KubernetesCluster.project_id == eks_module.project_id)
        .first()
    )

    project_clusters = db.query(KubernetesCluster).filter(KubernetesCluster.project_id == eks_module.project_id).all()
    if not existing and isinstance(project_clusters, list):
        for candidate in project_clusters:
            cand_meta = getattr(candidate, "meta_data", None)
            if isinstance(cand_meta, dict) and str(cand_meta.get("source_module_id")) == str(eks_module.id):
                existing = candidate
                break

    if existing:
        existing_meta = getattr(existing, "meta_data", None)
        merged_meta = {**(existing_meta if isinstance(existing_meta, dict) else {}), **meta_payload}
        if isinstance(existing_meta, dict) and (
            existing_meta.get("discovery_source")
            or existing_meta.get("pre_existing")
            or not existing_meta.get("source_module_id")
        ):
            merged_meta["pre_existing"] = True
        existing.name = cluster_name
        existing.context = cluster_name
        existing.api_server = cluster_endpoint
        if cluster_version:
            existing.version = cluster_version
        existing.status = "active"
        existing.kubeconfig_encrypted = kubeconfig_encrypted
        existing.cloud_provider = "aws"
        existing.region = region
        existing.meta_data = merged_meta
        cluster = existing
        logger.info(f"Updated existing EKS cluster {cluster_name} (id={cluster.id}) with fresh endpoint and kubeconfig")
    else:
        cluster = KubernetesCluster(
            name=cluster_name,
            context=cluster_name,  # Use cluster name as context
            api_server=cluster_endpoint,
            version=cluster_version,
            status="active",
            project_id=eks_module.project_id,
            kubeconfig_encrypted=kubeconfig_encrypted,
            cloud_provider="aws",
            region=region,
            default_namespace="default",
            meta_data=meta_payload,
        )
        db.add(cluster)

    from services.stack_verification_service import bind_cluster_to_module_stack

    bind_cluster_to_module_stack(db, cluster, eks_module, claim_source_module=False)

    # Remove any other stale auto-registered EKS cluster rows in the same project
    if isinstance(project_clusters, list):
        for other in project_clusters:
            if other is cluster or (
                getattr(other, "id", None) is not None and getattr(other, "id", None) == getattr(cluster, "id", None)
            ):
                continue
            other_meta = getattr(other, "meta_data", None)
            is_cred_discovered = isinstance(other_meta, dict) and (
                other_meta.get("discovery_source") == "credential_template"
            )
            is_stale_auto_eks = (
                not is_cred_discovered
                and isinstance(other_meta, dict)
                and (
                    str(other_meta.get("source_module_id")) == str(eks_module.id)
                    or (
                        other_meta.get("auto_registered") is True
                        and other_meta.get("source_module_id") is not None
                        and getattr(other, "cloud_provider", None) in ("aws", "eks")
                    )
                )
            )
            if is_stale_auto_eks:
                logger.info(
                    f"Removing stale auto-registered EKS cluster record {other.name} (id={other.id}) "
                    f"superseded by {cluster_name}"
                )
                db.delete(other)

    db.commit()
    db.refresh(cluster)

    logger.info(f"Successfully registered EKS cluster {cluster_name} (id={cluster.id}) to Kubernetes page")
    return cluster


def unregister_eks_cluster(db: Session, eks_module: ProjectModule, outputs: dict[str, Any] | None = None) -> bool:
    """
    Remove an EKS cluster from the Kubernetes page when module is destroyed.

    Args:
        db: Database session
        eks_module: The EKS ProjectModule being destroyed
        outputs: Optional snapshot of module outputs captured before clearing

    Returns:
        True if cluster was removed, False if not found
    """
    cluster = None
    effective_outputs = outputs if isinstance(outputs, dict) else (getattr(eks_module, "outputs", None) or {})
    target_name = _out_val(effective_outputs, "cluster_name")

    query = db.query(KubernetesCluster).filter(KubernetesCluster.project_id == eks_module.project_id)
    candidates = query.all()
    if isinstance(candidates, list):
        for cand in candidates:
            cand_meta = getattr(cand, "meta_data", None)
            if isinstance(cand_meta, dict) and str(cand_meta.get("source_module_id")) == str(eks_module.id):
                cluster = cand
                break
        if not cluster and target_name:
            for cand in candidates:
                if cand.name == target_name:
                    cluster = cand
                    break
        if not cluster:
            for cand in candidates:
                cand_meta = getattr(cand, "meta_data", None)
                if (
                    isinstance(cand_meta, dict)
                    and cand_meta.get("auto_registered") is True
                    and getattr(cand, "cloud_provider", None) in ("aws", "eks")
                ):
                    cluster = cand
                    break
    else:
        cluster = query.first()

    if cluster:
        cluster_name = cluster.name
        cand_meta = getattr(cluster, "meta_data", None)
        mod_path = (
            (getattr(eks_module, "path_in_project", None) or "").rstrip("/")
            or (getattr(getattr(eks_module, "library_module", None), "path", None) or "").rstrip("/")
        )
        is_brownfield = (
            mod_path.endswith("-register")
            or (
                isinstance(cand_meta, dict)
                and (
                    cand_meta.get("pre_existing") is True
                    or bool(cand_meta.get("discovery_source"))
                )
            )
        )
        if is_brownfield:
            if isinstance(cand_meta, dict):
                updated_meta = dict(cand_meta)
                updated_meta["auto_registered"] = False
                updated_meta.pop("source_module_id", None)
                cluster.meta_data = updated_meta
            db.commit()
            logger.info(
                "Preserved pre-existing brownfield EKS cluster %s (id=%s) on module %s destroy",
                cluster_name,
                cluster.id,
                eks_module.id,
            )
            return False

        db.delete(cluster)
        db.commit()
        logger.info(f"Unregistered EKS cluster {cluster_name} (id={cluster.id}) from Kubernetes page")
        return True

    logger.info(f"No registered cluster found for module {eks_module.id}")
    return False


# ---------------------------------------------------------------------------
# Credential-template-driven discovery
# ---------------------------------------------------------------------------


def _decrypt_template_aws_keys(template) -> tuple[str | None, str | None, str | None]:
    """Decrypt stored AWS key, secret key, and session token from *template*."""
    from core.encryption import decrypt_value

    access_key = getattr(template, "aws_access_key_id", None)
    secret_enc = getattr(template, "aws_secret_access_key_encrypted", None)
    token_enc = getattr(template, "aws_session_token_encrypted", None)
    secret_key = decrypt_value(secret_enc) if secret_enc else None
    session_token = decrypt_value(token_enc) if token_enc else None
    return access_key, secret_key, session_token


def _boto3_session_from_template(template, db: Session | None = None) -> Any:
    """Build a boto3 Session from a CloudCredentialTemplate.

    Handles DB-stored temporary STS credentials for AWS SSO templates (refreshing
    on demand when ``db`` is available and STS keys are expired), static IAM keys,
    and host AWS profiles with DB-cached fallback.
    """
    from datetime import UTC, datetime

    import boto3

    default_region = getattr(template, "region", None) or getattr(template, "aws_sso_region", None) or None

    if template.aws_auth_method == "access_keys":
        access_key, secret_key, session_token = _decrypt_template_aws_keys(template)
        return boto3.Session(
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            aws_session_token=session_token,
            region_name=default_region,
        )

    if template.aws_auth_method == "sso" or getattr(template, "aws_sso_enabled", False):
        creds_expiry = getattr(template, "aws_credentials_expiry", None)
        if creds_expiry is not None and creds_expiry.tzinfo is None:
            creds_expiry = creds_expiry.replace(tzinfo=UTC)
        now_utc = datetime.now(UTC)
        needs_refresh = (
            not getattr(template, "aws_access_key_id", None)
            or not getattr(template, "aws_secret_access_key_encrypted", None)
            or (creds_expiry is not None and now_utc >= creds_expiry)
        )
        if needs_refresh and db is not None and (
            getattr(template, "aws_sso_refresh_token_encrypted", None)
            or getattr(template, "aws_sso_access_token_encrypted", None)
        ):
            try:
                from services.credential_template_service import CredentialTemplateService

                CredentialTemplateService(db).refresh_sso(template.id)
                db.refresh(template)
            except Exception as exc:
                logger.warning("On-demand SSO refresh failed for template %s: %s", getattr(template, "id", "?"), exc)

        creds_expiry = getattr(template, "aws_credentials_expiry", None)
        if creds_expiry is not None and creds_expiry.tzinfo is None:
            creds_expiry = creds_expiry.replace(tzinfo=UTC)
        access_key, secret_key, session_token = _decrypt_template_aws_keys(template)

        if not access_key or not secret_key:
            raise ValueError(
                f"AWS SSO credentials for template '{template.name}' are not populated. "
                "Authenticate via Settings → Cloud Credentials."
            )
        if creds_expiry is not None and datetime.now(UTC) >= creds_expiry:
            raise ValueError(
                f"AWS SSO credentials for template '{template.name}' have expired. "
                "Refresh or re-authenticate in Settings → Cloud Credentials."
            )

        return boto3.Session(
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            aws_session_token=session_token,
            region_name=default_region,
        )

    if template.aws_auth_method == "profile":
        from botocore.exceptions import ProfileNotFound

        from services.credentials_service import attach_aws_cli_credential_cache

        try:
            session = boto3.Session(profile_name=template.aws_profile, region_name=default_region)
            attach_aws_cli_credential_cache(session)
            return session
        except ProfileNotFound:
            access_key, secret_key, session_token = _decrypt_template_aws_keys(template)
            if access_key and secret_key:
                return boto3.Session(
                    aws_access_key_id=access_key,
                    aws_secret_access_key=secret_key,
                    aws_session_token=session_token,
                    region_name=default_region,
                )
            raise

    return boto3.Session(region_name=default_region)


def _discover_enabled_aws_regions(session: Any, fallback_region: str | None) -> list[str]:
    """Return enabled opt-in AWS regions visible to *session*, preserving fallback first."""
    base_regions: list[str] = [fallback_region] if fallback_region else []
    probe_region = fallback_region or session.region_name or "us-east-1"
    try:
        from botocore.config import Config

        ec2 = session.client(
            "ec2",
            region_name=probe_region,
            config=Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2}),
        )
        resp = ec2.describe_regions(
            Filters=[{"Name": "opt-in-status", "Values": ["opt-in-not-required", "opted-in"]}]
        )
        discovered = [r["RegionName"] for r in resp.get("Regions", []) if r.get("RegionName")]
        merged = list(dict.fromkeys([*base_regions, *sorted(discovered)]))
        return merged or ([probe_region] if probe_region else [])
    except Exception as exc:
        logger.debug("ec2:DescribeRegions unavailable (%s); scanning single region %s", exc, probe_region)
        return list(dict.fromkeys([r for r in base_regions if r] or [probe_region]))


def _list_eks_in_region(session: Any, region: str, *, eks_client: Any = None) -> list[dict[str, Any]]:
    """List and describe all EKS clusters in a single *region* using paginated API calls."""
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError

    if eks_client is not None:
        eks = eks_client
    else:
        cfg = Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2, "mode": "adaptive"})
        eks = session.client("eks", region_name=region, config=cfg)

    cluster_names: list[str] = []
    try:
        paginator = eks.get_paginator("list_clusters")
        for page in paginator.paginate():
            cluster_names.extend(page.get("clusters", []))
    except (AttributeError, TypeError):
        # Fallback for stub clients in tests without get_paginator
        resp = eks.list_clusters()
        cluster_names.extend(resp.get("clusters", []))
    except (ClientError, BotoCoreError) as e:
        raise RuntimeError(f"Failed to list EKS clusters in {region}: {e}") from e

    results: list[dict[str, Any]] = []
    for name in cluster_names:
        try:
            detail = eks.describe_cluster(name=name)["cluster"]
        except (ClientError, BotoCoreError) as e:
            logger.warning(f"Skipping EKS cluster {name} in {region}: describe_cluster failed: {e}")
            continue

        endpoint = detail.get("endpoint")
        ca_data = detail.get("certificateAuthority", {}).get("data")
        if not endpoint or not ca_data:
            logger.warning(f"Skipping EKS cluster {name} in {region}: missing endpoint or CA data")
            continue

        arn = detail.get("arn") or ""
        account_id = arn.split(":")[4] if len(arn.split(":")) >= 5 else None
        results.append(
            {
                "name": name,
                "endpoint": endpoint,
                "certificate_authority_data": ca_data,
                "region": region,
                "version": detail.get("version"),
                "arn": arn or None,
                "account_id": account_id,
            }
        )
    return results


def list_eks_clusters_from_template(
    template,
    *,
    regions: list[str] | None = None,
    db: Session | None = None,
) -> list[dict[str, Any]]:
    """List EKS clusters reachable via *template* credentials across enabled AWS regions.

    Queries ``ec2:DescribeRegions`` (falling back to the template's configured
    region when EC2 DescribeRegions is denied or unsupported) so clusters living
    outside the template's default region are still discovered.
    """
    from concurrent.futures import ThreadPoolExecutor

    session = _boto3_session_from_template(template, db=db)
    fallback_region = getattr(template, "region", None) or session.region_name or getattr(template, "aws_sso_region", None)

    if regions:
        target_regions = list(dict.fromkeys(r for r in regions if r))
    else:
        target_regions = _discover_enabled_aws_regions(session, fallback_region)

    if not target_regions:
        raise ValueError("AWS region is required to list EKS clusters")

    if len(target_regions) == 1:
        return _list_eks_in_region(session, target_regions[0])

    from botocore.config import Config

    cfg = Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2, "mode": "adaptive"})
    eks_clients = {
        region: session.client("eks", region_name=region, config=cfg)
        for region in target_regions
    }

    clusters: list[dict[str, Any]] = []
    region_errors: list[tuple[str, Exception]] = []
    with ThreadPoolExecutor(max_workers=min(8, len(target_regions))) as pool:
        futures = {
            region: pool.submit(_list_eks_in_region, session, region, eks_client=eks_clients[region])
            for region in target_regions
        }
        for region, fut in futures.items():
            try:
                clusters.extend(fut.result())
            except Exception as exc:
                region_errors.append((region, exc))
                logger.warning("EKS discovery failed in region %s: %s", region, exc)

    if not clusters and region_errors and len(region_errors) == len(target_regions):
        first_region, first_err = region_errors[0]
        raise RuntimeError(f"Failed to list EKS clusters in {first_region}: {first_err}") from first_err

    return clusters
