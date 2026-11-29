"""Unit tests for Scenario 1 & 2 EKS discovery, SSO dual-clock refresh, kubeconfig normalization, and dedup."""

import base64
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from core.encryption import encrypt_value
from core.errors import ConflictError
from models import CloudCredentialTemplate, KubernetesCluster
from services import cluster_utils
from services.aws_auth_service import AWSAuthService
from services.cluster_discovery_service import ClusterDiscoveryService
from services.cluster_management_service import ClusterManagementService
from services.credential_refresh_service import CredentialRefreshService
from services.credential_template_service import CredentialTemplateService
from services.eks_service import (
    _boto3_session_from_template,
    generate_eks_kubeconfig,
    list_eks_clusters_from_template,
    register_eks_cluster,
)
from services.kubeconfig_normalizer import (
    extract_eks_kubeconfig_metadata,
    extract_region_from_eks_endpoint,
    normalize_api_server_url,
)
from services.kubernetes._base import KubernetesServiceBase


def _make_eks_kubeconfig(
    *,
    server: str = "https://EXAMPLE123.gr7.ap-southeast-1.eks.amazonaws.com",
    context_name: str = "sg-alias",
    cluster_name_arg: str = "eks-sg-prod",
    region_arg: str | None = "ap-southeast-1",
    region_before_subcmd: bool = False,
    profile_arg: str | None = "my-laptop-sso",
    env_profile: str | None = None,
    role_arn: str | None = None,
) -> str:
    args: list[str] = []
    if region_before_subcmd and region_arg:
        args.extend(["--region", region_arg])
    if profile_arg:
        args.extend(["--profile", profile_arg])
    args.extend(["eks", "get-token", "--cluster-name", cluster_name_arg])
    if region_arg and not region_before_subcmd:
        args.extend(["--region", region_arg])
    if role_arn:
        args.extend(["--role-arn", role_arn])

    exec_spec: dict = {
        "apiVersion": "client.authentication.k8s.io/v1beta1",
        "command": "aws",
        "args": args,
    }
    if env_profile:
        exec_spec["env"] = [{"name": "AWS_PROFILE", "value": env_profile}]

    return yaml.safe_dump(
        {
            "apiVersion": "v1",
            "kind": "Config",
            "clusters": [
                {
                    "name": context_name,
                    "cluster": {
                        "server": server,
                        "certificate-authority-data": base64.b64encode(b"fake-ca").decode(),
                    },
                }
            ],
            "contexts": [
                {
                    "name": context_name,
                    "context": {"cluster": context_name, "user": context_name},
                }
            ],
            "current-context": context_name,
            "users": [{"name": context_name, "user": {"exec": exec_spec}}],
        }
    )


class TestAwsSsoSessionAndRefresh:
    def test_aws_auth_expiration_is_utc_aware(self):
        mock_boto3 = MagicMock()
        mock_sso = MagicMock()
        mock_sso.get_role_credentials.return_value = {
            "roleCredentials": {
                "accessKeyId": "ASIA_TEST",
                "secretAccessKey": "secret",
                "sessionToken": "token",
                "expiration": 1764240000000,
            }
        }
        mock_boto3.client.return_value = mock_sso

        with patch("services.aws_auth_service._import_boto3", return_value=mock_boto3):
            res = AWSAuthService().get_account_credentials("tok", "123456789012", "Admin", "us-east-1")

        parsed = datetime.fromisoformat(res["expiration"])
        assert parsed.tzinfo is not None

    def test_boto3_session_from_sso_template_uses_db_sts_keys(self):
        template = CloudCredentialTemplate(
            name="aws-sso",
            provider="aws",
            aws_auth_method="sso",
            aws_sso_enabled=True,
            region="ap-southeast-2",
            aws_access_key_id="ASIA_DB_KEY",
            aws_secret_access_key_encrypted=encrypt_value("db-secret"),
            aws_session_token_encrypted=encrypt_value("db-token"),
            aws_credentials_expiry=datetime.now(UTC) + timedelta(minutes=45),
        )

        with patch("boto3.Session") as mock_session:
            _boto3_session_from_template(template)

        mock_session.assert_called_once_with(
            aws_access_key_id="ASIA_DB_KEY",
            aws_secret_access_key="db-secret",
            aws_session_token="db-token",
            region_name="ap-southeast-2",
        )

    def test_boto3_session_from_expired_sso_template_triggers_refresh(self, db):
        template = CloudCredentialTemplate(
            name="aws-sso-expired",
            provider="aws",
            aws_auth_method="sso",
            aws_sso_enabled=True,
            region="ap-southeast-2",
            aws_sso_access_token_encrypted=encrypt_value("valid-oidc"),
            aws_sso_refresh_token_encrypted=encrypt_value("valid-refresh"),
            aws_sso_token_expiry=datetime.now(UTC) + timedelta(hours=6),
            aws_access_key_id="ASIA_OLD",
            aws_secret_access_key_encrypted=encrypt_value("old-secret"),
            aws_session_token_encrypted=encrypt_value("old-token"),
            aws_credentials_expiry=datetime.now(UTC) - timedelta(minutes=5),
        )
        db.add(template)
        db.commit()

        def _fake_refresh(tid):
            row = db.get(CloudCredentialTemplate, tid)
            row.aws_access_key_id = "ASIA_FRESH"
            row.aws_secret_access_key_encrypted = encrypt_value("fresh-secret")
            row.aws_session_token_encrypted = encrypt_value("fresh-token")
            row.aws_credentials_expiry = datetime.now(UTC) + timedelta(minutes=55)
            db.commit()
            return {"success": True}

        with patch("services.credential_template_service.CredentialTemplateService") as mock_cts, \
             patch("boto3.Session") as mock_session:
            mock_cts.return_value.refresh_sso.side_effect = _fake_refresh
            _boto3_session_from_template(template, db=db)

        mock_cts.return_value.refresh_sso.assert_called_once_with(template.id)
        mock_session.assert_called_once_with(
            aws_access_key_id="ASIA_FRESH",
            aws_secret_access_key="fresh-secret",
            aws_session_token="fresh-token",
            region_name="ap-southeast-2",
        )

    def test_refresh_service_renews_when_sts_clock_expiring_despite_fresh_oidc(self):
        svc = CredentialRefreshService()
        svc.aws_auth = MagicMock()
        svc.aws_auth.get_account_credentials.return_value = {
            "access_key_id": "ASIA_RENEWED",
            "secret_access_key": "sec-renewed",
            "session_token": "tok-renewed",
            "expiration": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }
        template = MagicMock(
            id=9,
            name="dual-clock",
            provider="aws",
            azure_auth_method=None,
            azure_sso_refresh_token_encrypted=None,
            aws_auth_method="sso",
            aws_sso_enabled=True,
            aws_sso_region="us-east-1",
            region="ap-southeast-2",
            aws_sso_account_id="123456789012",
            aws_sso_role_name="Admin",
            aws_sso_access_token_encrypted="enc-access",
            aws_sso_refresh_token_encrypted="enc-refresh",
            aws_sso_token_expiry=datetime.now(UTC) + timedelta(hours=7),
            aws_credentials_expiry=datetime.now(UTC) + timedelta(minutes=5),
        )
        db = MagicMock()

        with patch("services.credential_refresh_service.decrypt_value", return_value="access-tok"), \
             patch("services.credential_refresh_service.encrypt_value", return_value="enc-new"):
            refreshed = svc.check_and_refresh_template(template, db)

        assert refreshed is True
        svc.aws_auth.get_account_credentials.assert_called_once()
        svc.aws_auth.refresh_credentials.assert_not_called()
        assert template.aws_access_key_id == "ASIA_RENEWED"

    def test_poll_sso_fails_cleanly_when_role_exchange_errors(self, db):
        template = CloudCredentialTemplate(
            name="bad-role",
            provider="aws",
            aws_auth_method="sso",
            aws_sso_enabled=True,
            aws_sso_region="us-east-1",
            aws_sso_client_id="cid",
            aws_sso_client_secret_encrypted=encrypt_value("csec"),
            aws_sso_account_id="123456789012",
            aws_sso_role_name="NonExistentRole",
        )
        db.add(template)
        db.commit()

        mock_auth = MagicMock()
        mock_auth.poll_for_token.return_value = {
            "access_token": "oidc-tok",
            "refresh_token": "ref-tok",
            "expires_in": 28800,
        }
        mock_auth.get_account_credentials.side_effect = Exception("AccessDenied")

        with patch("services.credential_template_service.AWSAuthService", return_value=mock_auth):
            res = CredentialTemplateService(db).poll_sso(template.id, "dev-code")

        assert res["success"] is False
        assert "NonExistentRole" in res["error"]
        assert template.last_error_code == "sso_role_exchange_failed"


class TestMultiRegionDiscoveryAndDedup:
    def test_list_eks_clusters_scans_enabled_regions(self):
        template = SimpleNamespace(
            id=1,
            name="sso-tmpl",
            aws_auth_method="sso",
            aws_sso_enabled=True,
            region="ap-southeast-2",
            aws_sso_region="us-east-1",
            aws_access_key_id="ASIA_TEST",
            aws_secret_access_key_encrypted=encrypt_value("sec"),
            aws_session_token_encrypted=encrypt_value("tok"),
            aws_credentials_expiry=datetime.now(UTC) + timedelta(hours=1),
        )

        mock_ec2 = MagicMock()
        mock_ec2.describe_regions.return_value = {
            "Regions": [
                {"RegionName": "ap-southeast-2"},
                {"RegionName": "ap-southeast-1"},
            ]
        }

        def _client(service_name, region_name=None, **_kwargs):
            if service_name == "ec2":
                return mock_ec2
            eks = MagicMock()
            pag = MagicMock()
            if region_name == "ap-southeast-2":
                pag.paginate.return_value = [{"clusters": ["syd-eks"]}]
                eks.describe_cluster.return_value = {
                    "cluster": {
                        "endpoint": "https://SYD.gr7.ap-southeast-2.eks.amazonaws.com",
                        "certificateAuthority": {"data": "Q0E="},
                        "version": "1.32",
                        "arn": "arn:aws:eks:ap-southeast-2:123456789012:cluster/syd-eks",
                    }
                }
            else:
                pag.paginate.return_value = [{"clusters": ["sin-eks"]}]
                eks.describe_cluster.return_value = {
                    "cluster": {
                        "endpoint": "https://SIN.gr7.ap-southeast-1.eks.amazonaws.com",
                        "certificateAuthority": {"data": "Q0E="},
                        "version": "1.35",
                        "arn": "arn:aws:eks:ap-southeast-1:123456789012:cluster/sin-eks",
                    }
                }
            eks.get_paginator.return_value = pag
            return eks

        mock_session = MagicMock()
        mock_session.region_name = "ap-southeast-2"
        mock_session.client.side_effect = _client

        with patch("services.eks_service._boto3_session_from_template", return_value=mock_session):
            found = list_eks_clusters_from_template(template)

        assert {(c["name"], c["region"]) for c in found} == {
            ("syd-eks", "ap-southeast-2"),
            ("sin-eks", "ap-southeast-1"),
        }

    def test_manual_upload_and_detect_credentials_deduplicate_by_endpoint(self, db, make_project):
        project = make_project()
        template = CloudCredentialTemplate(
            name="aws-dedup",
            provider="aws",
            aws_auth_method="access_keys",
            aws_access_key_id="AKIA_TEST",
            aws_secret_access_key_encrypted=encrypt_value("sec"),
            region="ap-southeast-2",
        )
        db.add(template)
        db.flush()
        project.credential_template_id = template.id
        db.commit()

        # Upload with omitted cloud_provider/region and custom alias name
        kc_yaml = _make_eks_kubeconfig(
            server="https://ABC123.gr7.ap-southeast-1.eks.amazonaws.com",
            context_name="custom-sg-alias",
            cluster_name_arg="real-sg-eks",
            region_arg="ap-southeast-1",
            region_before_subcmd=True,
            profile_arg="laptop-profile",
            role_arn="arn:aws:iam::123456789012:role/EksAdmin",
        )
        req = SimpleNamespace(
            name="My SG Cluster",
            kubeconfig=base64.b64encode(kc_yaml.encode()).decode(),
            cloud_provider=None,
            region=None,
            context=None,
            default_namespace="default",
            ssh_tunnel_enabled=False,
            ssh_remote_k8s_host=None,
            ssh_remote_k8s_port=None,
            ssh_credential_id=None,
            ssh_host_override=None,
        )
        created = ClusterManagementService(db).create_cluster(project.id, req)
        assert created["cloud_provider"] == "aws"
        assert created["region"] == "ap-southeast-1"
        assert created["detected_platform_profile"] == "eks"

        row = db.get(KubernetesCluster, created["id"])
        assert row.meta_data["eks_cluster_name"] == "real-sg-eks"
        assert row.meta_data["eks_role_arn"] == "arn:aws:iam::123456789012:role/EksAdmin"

        # Scenario 2 duplicate endpoint under a different name is rejected
        with pytest.raises(ConflictError):
            req2 = SimpleNamespace(**{**req.__dict__, "name": "Another Name Same Endpoint"})
            ClusterManagementService(db).create_cluster(project.id, req2)

        # Subsequent Scenario 1 discovery reconciles by endpoint without duplicating
        discovered = [
            {
                "name": "real-sg-eks",
                "endpoint": "https://abc123.gr7.ap-southeast-1.eks.amazonaws.com:443/",
                "certificate_authority_data": "ZmFrZS1jYQ==",
                "region": "ap-southeast-1",
                "version": "1.35",
                "arn": "arn:aws:eks:ap-southeast-1:123456789012:cluster/real-sg-eks",
                "account_id": "123456789012",
            }
        ]
        with patch("services.cluster_discovery_service.list_eks_clusters_from_template", return_value=discovered):
            res = ClusterDiscoveryService(db).detect_clusters_from_credentials(project.id)

        assert res["registered"] == []
        assert len(res["skipped"]) == 1
        assert res["skipped"][0]["reason"] == "already_registered"
        db.refresh(row)
        assert row.account_id == "123456789012"
        assert db.query(KubernetesCluster).filter(KubernetesCluster.project_id == project.id).count() == 1

    def test_register_eks_cluster_preserves_credential_template_clusters(self, db, make_project):
        from models import ModuleLibrary, ProjectModule

        project = make_project()
        cred_cluster = KubernetesCluster(
            name="discovered-via-sso",
            context="discovered-via-sso",
            project_id=project.id,
            cloud_provider="aws",
            region="ap-southeast-1",
            api_server="https://SSO.gr7.ap-southeast-1.eks.amazonaws.com",
            kubeconfig_encrypted=encrypt_value(
                generate_eks_kubeconfig("discovered-via-sso", "https://SSO.gr7.ap-southeast-1.eks.amazonaws.com", "CA==", "ap-southeast-1")
            ),
            status="active",
            meta_data={"auto_registered": True, "discovery_source": "credential_template"},
        )
        lib = ModuleLibrary(name="eks", category="infra", provider="aws", execution_engine="opentofu", git_source="https://example.com/repo", version="1.0.0")
        db.add_all([cred_cluster, lib])
        db.flush()
        mod = ProjectModule(
            project_id=project.id,
            module_library_id=lib.id,
            path_in_project="eks",
            deployment_order=1,
            status="applied",
            outputs={
                "cluster_name": {"value": "module-eks"},
                "cluster_endpoint": {"value": "https://MOD.gr7.ap-southeast-2.eks.amazonaws.com"},
                "cluster_certificate_authority_data": {"value": "Q0E="},
                "region": {"value": "ap-southeast-2"},
            },
        )
        db.add(mod)
        db.commit()

        register_eks_cluster(db, mod)
        remaining_names = {c.name for c in db.query(KubernetesCluster).filter(KubernetesCluster.project_id == project.id).all()}
        assert remaining_names == {"discovered-via-sso", "module-eks"}


class TestEksTokenAndDiskKubeconfig:
    def test_extract_metadata_handles_pre_subcmd_flags_and_urls(self):
        kc = yaml.safe_load(
            _make_eks_kubeconfig(
                context_name="aliased",
                cluster_name_arg="true-cluster",
                region_arg="ap-southeast-1",
                region_before_subcmd=True,
                env_profile="laptop-sso",
                profile_arg=None,
                role_arn="arn:aws:iam::123456789012:role/Admin",
            )
        )
        meta = extract_eks_kubeconfig_metadata(kc)
        assert meta["is_eks"] is True
        assert meta["eks_cluster_name"] == "true-cluster"
        assert meta["region"] == "ap-southeast-1"
        assert meta["role_arn"] == "arn:aws:iam::123456789012:role/Admin"
        assert meta["source_profile"] == "laptop-sso"
        assert extract_region_from_eks_endpoint("https://XYZ.gr7.eu-west-2.eks.amazonaws.com") == "eu-west-2"
        assert normalize_api_server_url("HTTPS://XYZ.gr7.ap-southeast-1.eks.amazonaws.com:443/") == (
            "https://xyz.gr7.ap-southeast-1.eks.amazonaws.com"
        )

    def test_generate_eks_token_uses_role_arn_and_exec_cluster_name(self):
        kc = yaml.safe_load(
            _make_eks_kubeconfig(
                context_name="my-alias",
                cluster_name_arg="real-eks-name",
                region_arg="ap-southeast-1",
                role_arn="arn:aws:iam::123456789012:role/EksAdmin",
            )
        )
        cluster = SimpleNamespace(
            id=99,
            name="My Alias Display",
            context="my-alias",
            region=None,
            api_server="https://XYZ.gr7.ap-southeast-1.eks.amazonaws.com",
            meta_data={},
        )
        env = {"AWS_ACCESS_KEY_ID": "AKIA_BASE", "AWS_SECRET_ACCESS_KEY": "base-sec"}

        captured_headers: dict = {}
        assumed_creds = {
            "AccessKeyId": "ASIA_ASSUMED",
            "SecretAccessKey": "assumed-sec",
            "SessionToken": "assumed-tok",
        }
        base_session = MagicMock()
        base_session.get_credentials.return_value = MagicMock()
        base_session.client.return_value.assume_role.return_value = {"Credentials": assumed_creds}
        assumed_session = MagicMock()
        assumed_session.get_credentials.return_value.get_frozen_credentials.return_value = MagicMock()

        def _fake_req(method, url, headers=None, **kw):
            captured_headers.update(headers or {})
            req = MagicMock()
            req.url = "https://sts.ap-southeast-1.amazonaws.com/?Action=GetCallerIdentity"
            return req

        with patch("boto3.Session", side_effect=[base_session, assumed_session]) as sess_cls, \
             patch("botocore.auth.SigV4QueryAuth") as sig_auth, \
             patch("botocore.awsrequest.AWSRequest", side_effect=_fake_req):
            tok = KubernetesServiceBase._generate_eks_token(cluster, env, kc)

        assert tok and tok.startswith("k8s-aws-v1.")
        assert captured_headers["x-k8s-aws-id"] == "real-eks-name"
        assert sig_auth.call_args[0][2] == "ap-southeast-1"
        assert sess_cls.call_args_list[1].kwargs["aws_access_key_id"] == "ASIA_ASSUMED"

    def test_write_kubeconfig_rewrites_eks_exec_to_static_token(self):
        kc_yaml = _make_eks_kubeconfig(profile_arg="nonexistent-laptop-profile")
        cluster = MagicMock(
            kubeconfig_encrypted="enc",
            cloud_provider="aws",
            ssh_tunnel_enabled=False,
            ssh_credential_id=None,
            name="eks-test",
            context="sg-alias",
            region="ap-southeast-1",
            api_server="https://EXAMPLE123.gr7.ap-southeast-1.eks.amazonaws.com",
            meta_data={},
            project=MagicMock(name="proj"),
        )
        db = MagicMock()

        with patch.object(cluster_utils, "decrypt_value", return_value=kc_yaml), \
             patch("services.credentials_service.get_cloud_credentials_env", return_value={"AWS_ACCESS_KEY_ID": "AK", "AWS_SECRET_ACCESS_KEY": "SK"}), \
             patch("services.kubernetes._base.KubernetesServiceBase._generate_eks_token", return_value="k8s-aws-v1.signed"):
            path = cluster_utils._write_kubeconfig(cluster, db)

        try:
            with open(path) as f:
                written = yaml.safe_load(f)
        finally:
            cluster_utils._cleanup_kubeconfig(path)

        assert written["users"][0]["user"] == {"token": "k8s-aws-v1.signed"}
        assert "exec" not in written["users"][0]["user"]
