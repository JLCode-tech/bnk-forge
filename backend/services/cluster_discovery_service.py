"""Credential-template-driven Kubernetes cluster discovery.

This service queries cloud provider APIs using a project's credential templates
and registers discovered clusters in the same way as module-output-driven
discovery (``services/cluster_management_service.py``).

Supported providers: aws, ibm, azure, gcp.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from core.encryption import EncryptionService
from core.errors import scrub_secrets
from models import CloudCredentialTemplate, KubernetesCluster
from services.azure_service import (
    fetch_aks_bearer_token,
    fetch_aks_cluster_credentials,
    generate_aks_kubeconfig,
    list_aks_clusters_from_template,
)
from services.base_service import BaseService
from services.eks_service import generate_eks_kubeconfig, list_eks_clusters_from_template
from services.gcp_service import (
    fetch_gke_cluster_credentials,
    generate_gke_kubeconfig,
    list_gke_clusters_from_template,
)
from services.ibm_cloud_service import (
    IBMCloudService,
    describe_roks_cluster,
    generate_roks_kubeconfig,
    list_roks_clusters_from_template,
)
from services.kubeconfig_normalizer import (
    NormalizationSource,
    normalize_api_server_url,
    normalize_kubeconfig,
)
from services.kubernetes.auth_lifecycle import (
    bootstrap_service_account_kubeconfig,
    introspect_cluster_auth,
    validate_kubeconfig_security,
)
from services.platform_context_service import PlatformContextService

logger = logging.getLogger(__name__)


def _normalize_api_server_host(server: str) -> str:
    """Build a single well-formed ``https://<host>:443`` URL from *server*.

    Azure's AKS credentials normally hand back a bare hostname, but if a scheme
    (``https://``/``http://``) or an explicit ``:port`` ever leaks into that
    value, naively composing ``f"https://{server}:443"`` double-prefixes into a
    malformed URL. Normalize defensively so a bare host, a scheme-prefixed host,
    or a ``host:port`` all yield one correct URL.
    """
    host = server.strip()
    for scheme in ("https://", "http://"):
        if host.startswith(scheme):
            host = host[len(scheme):]
            break
    host = host.rstrip("/")
    # Strip a trailing :<port> if present (an AKS hostname never contains a colon).
    if ":" in host:
        candidate_host, _, port = host.rpartition(":")
        if candidate_host and port.isdigit():
            host = candidate_host
    return f"https://{host}:443"


def register_discovered_cluster(
    db: Session,
    project_id: int,
    name: str,
    api_server: str,
    cloud_provider: str,
    region: str | None,
    kubeconfig_yaml: str,
    context_name: str | None = None,
    version: str | None = None,
    account_id: str | None = None,
    access_method: str = "kubeconfig",
    meta_data: dict[str, Any] | None = None,
    steady_state_mode: str | None = None,
) -> KubernetesCluster:
    """Register a cloud-discovered cluster, reusing existing normalization.

    Idempotent: if a cluster with the same name already exists in the project,
    the existing record is returned as a skip.

    This helper is the single registration path for credential-template
    discovery so EKS/ROKS/Azure/GCP discovery do not duplicate cluster creation
    logic.
    """
    existing = db.query(KubernetesCluster).filter(
        KubernetesCluster.name == name,
        KubernetesCluster.project_id == project_id,
    ).first()
    if existing:
        logger.info(f"Cluster {name} already registered (id={existing.id}), skipping")
        return existing

    kubeconfig_yaml = normalize_kubeconfig(
        kubeconfig_yaml, source=NormalizationSource.CLOUD_API_GENERATED
    )
    validate_kubeconfig_security(kubeconfig_yaml)
    is_outbound_agent = steady_state_mode == "outbound_agent"
    kubeconfig_encrypted = None if is_outbound_agent else EncryptionService.encrypt(kubeconfig_yaml)

    merged_meta: dict[str, Any] = {
        "auto_registered": True,
        "discovery_source": "credential_template",
        **(meta_data or {}),
    }
    if is_outbound_agent:
        merged_meta["steady_state_mode"] = "outbound_agent"

    cluster = KubernetesCluster(
        name=name,
        context=context_name or name,
        api_server=api_server,
        version=version,
        status="active",
        project_id=project_id,
        kubeconfig_encrypted=kubeconfig_encrypted,
        cloud_provider=cloud_provider,
        region=region,
        account_id=account_id,
        discovery_status="completed",
        access_method="outbound_agent" if is_outbound_agent else access_method,
        integration_status="agent_disconnected" if is_outbound_agent else None,
        default_namespace="default",
        meta_data=merged_meta,
    )
    PlatformContextService.apply_cluster_context(cluster)
    db.add(cluster)
    db.flush()
    db.refresh(cluster)

    if steady_state_mode == "service_account":
        try:
            bootstrap_service_account_kubeconfig(
                db,
                cluster,
                bootstrap_kubeconfig_yaml=kubeconfig_yaml,
            )
        except Exception as exc:
            safe_reason = scrub_secrets(str(exc))
            fallback_meta = dict(cluster.meta_data or {}) if isinstance(cluster.meta_data, dict) else {}
            fallback_meta["steady_state_mode"] = "keep_kubeconfig"
            fallback_meta["auth_handoff_warning"] = (
                f"Automatic 24/7 ServiceAccount bootstrap could not complete ({safe_reason}); "
                "kept discovered kubeconfig as-is."
            )
            cluster.meta_data = fallback_meta
            flag_modified(cluster, "meta_data")
            db.flush()

    # D-022: upsert fleet membership for the newly discovered cluster.
    try:
        from services.fleet_reconcile_service import reconcile_fleet_member
        reconcile_fleet_member(db, "cluster", cluster.id)
    except Exception:
        logger.exception("Fleet reconcile failed for discovered cluster id=%s", cluster.id)

    logger.info(f"Registered discovered {cloud_provider} cluster {name} (id={cluster.id})")
    return cluster


class ClusterDiscoveryService(BaseService):
    """Discover Kubernetes clusters from a project's credential templates."""

    def _project_templates(self, project_id: int) -> list[CloudCredentialTemplate]:
        """Return the credential template bound to *project_id*, if any.

        Only the bound template is used: ``load_kubeconfig`` resolves cluster
        credentials from that same template, so a cluster discovered through
        any other template could not authenticate later.
        """
        project = self._get_project(project_id)
        if project.credential_template_id and project.credential_template:
            return [project.credential_template]
        return []

    def detect_clusters_from_credentials(
        self,
        project_id: int,
        steady_state_mode: str | None = "service_account",
    ) -> dict[str, Any]:
        """Query cloud APIs from credential templates and register clusters."""
        self._steady_state_mode = steady_state_mode
        self._get_project(project_id)
        templates = self._project_templates(project_id)

        if not templates:
            return {
                "success": True,
                "message": "No cloud credential template bound to this project",
                "reason": "no_bound_template",
                "registered": [],
                "skipped": [],
                "errors": [],
            }

        registered_clusters: list[dict[str, Any]] = []
        skipped_clusters: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        for template in templates:
            provider = template.provider
            try:
                provider_registered, provider_skipped, provider_errors = self._detect_for_provider(
                    project_id, template
                )
                registered_clusters.extend(provider_registered)
                skipped_clusters.extend(provider_skipped)
                errors.extend(provider_errors)
            except Exception as e:
                logger.exception(f"Credential discovery failed for provider {provider}")
                errors.append({
                    "provider": provider,
                    "name": None,
                    "error": str(e),
                })

        total_found = len(registered_clusters) + len(skipped_clusters)
        message = (
            f"Discovered {total_found} cluster(s) from credential templates, "
            f"registered {len(registered_clusters)} new cluster(s)"
        )
        if not total_found and not errors:
            message = "No clusters found via credential templates"

        return {
            "success": True,
            "message": message,
            "registered": registered_clusters,
            "skipped": skipped_clusters,
            "errors": errors,
        }

    def _detect_for_provider(
        self,
        project_id: int,
        template: CloudCredentialTemplate,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        """Dispatch to the correct provider discovery implementation."""
        provider = template.provider
        if provider == "aws":
            return self._detect_aws_clusters(project_id, template)
        if provider == "ibm":
            return self._detect_ibm_clusters(project_id, template)
        if provider == "azure":
            return self._detect_azure_clusters(project_id, template)
        if provider == "gcp":
            return self._detect_gcp_clusters(project_id, template)

        return [], [], [{"provider": provider, "name": None, "error": "Unsupported provider"}]

    def _detect_aws_clusters(
        self,
        project_id: int,
        template: CloudCredentialTemplate,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        registered: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        try:
            clusters = list_eks_clusters_from_template(template, db=self.db)
        except Exception as e:
            return [], [], [{"provider": "aws", "name": None, "error": str(e)}]

        project_clusters = (
            self.db.query(KubernetesCluster)
            .filter(KubernetesCluster.project_id == project_id)
            .all()
        )
        by_name = {c.name: c for c in project_clusters if getattr(c, "name", None)}
        by_endpoint = {
            normalize_api_server_url(c.api_server): c
            for c in project_clusters
            if normalize_api_server_url(getattr(c, "api_server", None))
        }
        by_arn = {
            (c.meta_data or {}).get("cluster_arn"): c
            for c in project_clusters
            if isinstance(getattr(c, "meta_data", None), dict) and (c.meta_data or {}).get("cluster_arn")
        }

        for cluster in clusters:
            name = cluster["name"]
            norm_ep = normalize_api_server_url(cluster.get("endpoint"))
            arn = cluster.get("arn")
            try:
                existing = (
                    by_name.get(name)
                    or (by_endpoint.get(norm_ep) if norm_ep else None)
                    or (by_arn.get(arn) if arn else None)
                )
                if existing:
                    # Backfill missing cloud identity fields on manually uploaded EKS clusters
                    if not getattr(existing, "account_id", None) and cluster.get("account_id"):
                        existing.account_id = cluster["account_id"]
                    if not getattr(existing, "region", None) and cluster.get("region"):
                        existing.region = cluster["region"]
                    existing_meta = dict(existing.meta_data or {}) if isinstance(getattr(existing, "meta_data", None), dict) else {}
                    if arn and not existing_meta.get("cluster_arn"):
                        existing_meta["cluster_arn"] = arn
                    if not existing_meta.get("eks_cluster_name"):
                        existing_meta["eks_cluster_name"] = name
                    if existing_meta:
                        existing.meta_data = existing_meta
                    if getattr(existing, "cloud_provider", None) in (None, "", "on-prem"):
                        existing.cloud_provider = "aws"
                        PlatformContextService.apply_cluster_context(existing)
                    self.db.flush()

                    skipped.append({
                        "provider": "aws",
                        "name": name,
                        "existing_name": existing.name,
                        "reason": "already_registered",
                    })
                    continue

                kubeconfig_yaml = generate_eks_kubeconfig(
                    cluster_name=name,
                    cluster_endpoint=cluster["endpoint"],
                    cluster_ca_data=cluster["certificate_authority_data"],
                    region=cluster["region"],
                )
                registered_cluster = register_discovered_cluster(
                    self.db,
                    project_id=project_id,
                    name=name,
                    api_server=cluster["endpoint"],
                    cloud_provider="aws",
                    region=cluster["region"],
                    kubeconfig_yaml=kubeconfig_yaml,
                    context_name=name,
                    version=cluster["version"],
                    account_id=cluster.get("account_id"),
                    access_method="kubeconfig",
                    meta_data={
                        "cluster_arn": cluster["arn"],
                        "account_id": cluster.get("account_id"),
                    },
                    steady_state_mode=getattr(self, "_steady_state_mode", None),
                )
                registered.append(self._build_registered_item(registered_cluster, "aws"))
            except Exception as e:
                logger.warning(f"Failed to register discovered AWS cluster {name}: {e}")
                errors.append({"provider": "aws", "name": name, "error": str(e)})

        return registered, skipped, errors

    def _detect_ibm_clusters(
        self,
        project_id: int,
        template: CloudCredentialTemplate,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        from core.encryption import decrypt_value

        registered: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        try:
            clusters = list_roks_clusters_from_template(template)
        except Exception as e:
            return [], [], [{"provider": "ibm", "name": None, "error": str(e)}]

        api_key = decrypt_value(template.ibmcloud_api_key_encrypted) if template.ibmcloud_api_key_encrypted else None
        access_token = IBMCloudService(None)._exchange_api_key(api_key, template=template) if api_key else None

        for cluster in clusters:
            name = cluster["name"]
            try:
                existing = self.db.query(KubernetesCluster).filter(
                    KubernetesCluster.name == name,
                    KubernetesCluster.project_id == project_id,
                ).first()
                if existing:
                    skipped.append({
                        "provider": "ibm",
                        "name": name,
                        "reason": "already_registered",
                    })
                    continue

                config = describe_roks_cluster(name, access_token)
                server_url = config.get("serverURL") or cluster.get("server_url")
                ca_cert = config.get("caCert")
                if not server_url or not ca_cert:
                    errors.append({
                        "provider": "ibm",
                        "name": name,
                        "error": "Cluster config missing server URL or CA certificate",
                    })
                    continue

                if not access_token:
                    errors.append({
                        "provider": "ibm",
                        "name": name,
                        "error": "Unable to obtain IBM IAM token",
                    })
                    continue

                kubeconfig_yaml = generate_roks_kubeconfig(
                    cluster_name=name,
                    server_url=server_url,
                    ca_cert=ca_cert,
                    token=access_token,
                )
                registered_cluster = register_discovered_cluster(
                    self.db,
                    project_id=project_id,
                    name=name,
                    api_server=server_url,
                    cloud_provider="ibm",
                    region=cluster.get("region") or template.region,
                    kubeconfig_yaml=kubeconfig_yaml,
                    context_name=name,
                    access_method="kubeconfig",
                    meta_data={
                        "cluster_id": cluster.get("id"),
                        "resource_group": cluster.get("resource_group"),
                    },
                    steady_state_mode=getattr(self, "_steady_state_mode", None),
                )
                registered.append(self._build_registered_item(registered_cluster, "ibm"))
            except Exception as e:
                logger.warning(f"Failed to register discovered IBM cluster {name}: {e}")
                errors.append({"provider": "ibm", "name": name, "error": str(e)})

        return registered, skipped, errors

    def _detect_azure_clusters(
        self,
        project_id: int,
        template: CloudCredentialTemplate,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        registered: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        try:
            clusters = list_aks_clusters_from_template(template)
        except Exception as e:
            return [], [], [{"provider": "azure", "name": None, "error": str(e)}]

        for cluster in clusters:
            name = cluster["name"]
            try:
                existing = self.db.query(KubernetesCluster).filter(
                    KubernetesCluster.name == name,
                    KubernetesCluster.project_id == project_id,
                ).first()
                if existing:
                    skipped.append({
                        "provider": "azure",
                        "name": name,
                        "reason": "already_registered",
                    })
                    continue

                creds = fetch_aks_cluster_credentials(
                    cluster_name=name,
                    resource_group=cluster["resource_group"],
                    subscription_id=cluster["subscription_id"],
                    template=template,
                )
                token = fetch_aks_bearer_token(template)
                api_server = _normalize_api_server_host(creds["server"])
                kubeconfig_yaml = generate_aks_kubeconfig(
                    cluster_name=name,
                    server=api_server,
                    ca_data=creds["certificate_authority_data"],
                    token=token,
                )
                registered_cluster = register_discovered_cluster(
                    self.db,
                    project_id=project_id,
                    name=name,
                    api_server=api_server,
                    cloud_provider="azure",
                    region=cluster.get("location"),
                    kubeconfig_yaml=kubeconfig_yaml,
                    context_name=name,
                    version=cluster.get("version"),
                    account_id=cluster.get("subscription_id"),
                    access_method="kubeconfig",
                    meta_data={
                        "subscription_id": cluster.get("subscription_id"),
                        "tenant_id": cluster.get("tenant_id"),
                    },
                    steady_state_mode=getattr(self, "_steady_state_mode", None),
                )
                registered.append(self._build_registered_item(registered_cluster, "azure"))
            except Exception as e:
                logger.warning(f"Failed to register discovered Azure cluster {name}: {e}")
                errors.append({"provider": "azure", "name": name, "error": str(e)})

        return registered, skipped, errors

    def _detect_gcp_clusters(
        self,
        project_id: int,
        template: CloudCredentialTemplate,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        registered: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        try:
            clusters = list_gke_clusters_from_template(template)
        except Exception as e:
            return [], [], [{"provider": "gcp", "name": None, "error": str(e)}]

        for cluster in clusters:
            name = cluster["name"]
            try:
                existing = self.db.query(KubernetesCluster).filter(
                    KubernetesCluster.name == name,
                    KubernetesCluster.project_id == project_id,
                ).first()
                if existing:
                    skipped.append({
                        "provider": "gcp",
                        "name": name,
                        "reason": "already_registered",
                    })
                    continue

                creds = fetch_gke_cluster_credentials(
                    cluster_name=name,
                    project_id=cluster["project_id"],
                    location=cluster["location"],
                    template=template,
                )
                kubeconfig_yaml = generate_gke_kubeconfig(
                    cluster_name=name,
                    project_id=cluster["project_id"],
                    location=cluster["location"],
                    server=creds["server"],
                    certificate_authority_data=creds["certificate_authority_data"],
                )
                registered_cluster = register_discovered_cluster(
                    self.db,
                    project_id=project_id,
                    name=name,
                    api_server=creds["server"],
                    cloud_provider="gcp",
                    region=cluster.get("location"),
                    kubeconfig_yaml=kubeconfig_yaml,
                    context_name=name,
                    version=cluster.get("version"),
                    account_id=cluster.get("project_id"),
                    access_method="kubeconfig",
                    meta_data={
                        "project_id": cluster.get("project_id"),
                        "full_name": cluster.get("full_name"),
                    },
                    steady_state_mode=getattr(self, "_steady_state_mode", None),
                )
                registered.append(self._build_registered_item(registered_cluster, "gcp"))
            except Exception as e:
                logger.warning(f"Failed to register discovered GCP cluster {name}: {e}")
                errors.append({"provider": "gcp", "name": name, "error": str(e)})

        return registered, skipped, errors

    @staticmethod
    def _build_registered_item(cluster: KubernetesCluster, provider: str) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": cluster.id,
            "name": cluster.name,
            "provider": provider,
            "status": "registered",
            "steady_state_auth_mode": introspect_cluster_auth(cluster)[0],
        }
        meta = getattr(cluster, "meta_data", None)
        if isinstance(meta, dict) and isinstance(meta.get("auth_handoff_warning"), str):
            item["warning"] = meta["auth_handoff_warning"]
        return item
