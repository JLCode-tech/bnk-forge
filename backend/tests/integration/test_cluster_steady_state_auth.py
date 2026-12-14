"""Integration guard for 2-phase cluster auth introspection, SA bootstrap, rotation, and RBAC."""

import base64
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from kubernetes.client.rest import ApiException

from core.encryption import EncryptionService
from models import CloudCredentialTemplate, KubernetesCluster
from services.cluster_utils import kubeconfig_for_cluster
from services.kubernetes import KubernetesService


def _test_ca_b64() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "forge-test-ca")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return base64.b64encode(cert.public_bytes(serialization.Encoding.PEM)).decode("ascii")


def _eks_exec_kubeconfig_b64(ca_b64: str) -> str:
    doc = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "eks-prod",
        "clusters": [
            {
                "name": "eks-prod",
                "cluster": {
                    "server": "https://eks-prod.us-east-1.eks.amazonaws.com",
                    "certificate-authority-data": ca_b64,
                },
            }
        ],
        "contexts": [{"name": "eks-prod", "context": {"cluster": "eks-prod", "user": "eks-admin"}}],
        "users": [
            {
                "name": "eks-admin",
                "user": {
                    "exec": {
                        "apiVersion": "client.authentication.k8s.io/v1beta1",
                        "command": "aws",
                        "args": ["eks", "get-token", "--cluster-name", "eks-prod", "--region", "us-east-1"],
                    }
                },
            }
        ],
    }
    return base64.b64encode(yaml.safe_dump(doc).encode("utf-8")).decode("ascii")


@patch("routes.k8s.clusters.enqueue_cluster_scan")
def test_cluster_steady_state_auth_lifecycle_and_rbac(
    _mock_scan, client, db, admin_headers, viewer_headers, all_test_users, sample_project
):
    ca_b64 = _test_ca_b64()
    create_resp = client.post(
        f"/api/projects/{sample_project.id}/k8s/clusters",
        json={
            "name": "eks-prod",
            "kubeconfig": _eks_exec_kubeconfig_b64(ca_b64),
            "cloud_provider": "aws",
            "region": "us-east-1",
            "steady_state_mode": "keep_kubeconfig",
        },
        headers=admin_headers,
    )
    assert create_resp.status_code == 200, create_resp.text
    created = create_resp.json()
    cid = created["id"]
    assert created["steady_state_auth_mode"] == "ephemeral_exec"
    assert created["ephemeral_exec_command"] == "aws eks get-token"

    detail = client.get(f"/api/k8s/clusters/{cid}", headers=viewer_headers).json()
    assert detail["steady_state_auth_mode"] == "ephemeral_exec"
    assert detail["ephemeral_exec_command"] == "aws eks get-token"

    # Viewer RBAC guard -> 403 on both mutation routes
    assert client.post(f"/api/k8s/clusters/{cid}/bootstrap-service-account", headers=viewer_headers).status_code == 403
    assert client.post(f"/api/k8s/clusters/{cid}/rotate-service-account", headers=viewer_headers).status_code == 403

    events: list[str] = []
    minted = {"bnk-forge-sa-token": "sa-static-v1"}
    core_v1 = MagicMock()
    rbac_v1 = MagicMock()
    core_v1.read_namespace.return_value = SimpleNamespace(status=SimpleNamespace(phase="Active"))
    core_v1.read_namespaced_service_account.side_effect = ApiException(status=404, reason="Not Found")
    rbac_v1.read_cluster_role_binding.side_effect = ApiException(status=404, reason="Not Found")

    def _read_secret(name, _ns, **_kw):
        if name not in minted:
            raise ApiException(status=404, reason="Not Found")
        return SimpleNamespace(
            type="kubernetes.io/service-account-token",
            metadata=SimpleNamespace(annotations={"kubernetes.io/service-account.name": "bnk-forge-sa"}),
            data={"token": base64.b64encode(minted[name].encode()).decode(), "ca.crt": ca_b64},
        )

    def _create_secret(_ns, body, **_kw):
        events.append(f"create:{body.metadata.name}")
        minted[body.metadata.name] = "sa-static-v2" if body.metadata.name != "bnk-forge-sa-token" else "sa-static-v1"
        return body

    def _delete_secret(name, _ns, **_kw):
        events.append(f"delete:{name}")
        minted.pop(name, None)

    core_v1.read_namespaced_secret.side_effect = _read_secret
    core_v1.create_namespaced_secret.side_effect = _create_secret
    core_v1.delete_namespaced_secret.side_effect = _delete_secret
    version_api = MagicMock()
    version_api.get_code.side_effect = lambda **_kw: (
        events.append("verify_version") or SimpleNamespace(major="1", minor="31")
    )

    with (
        patch("services.kubernetes._base.KubernetesServiceBase.load_kubeconfig", return_value=MagicMock()),
        patch("services.kubernetes.auth_lifecycle.client.CoreV1Api", return_value=core_v1),
        patch("services.kubernetes.auth_lifecycle.client.RbacAuthorizationV1Api", return_value=rbac_v1),
        patch("services.kubernetes.auth_lifecycle.client.VersionApi", return_value=version_api),
    ):
        boot = client.post(f"/api/k8s/clusters/{cid}/bootstrap-service-account", headers=admin_headers)
    assert boot.status_code == 200, boot.text
    boot_body = boot.json()
    assert boot_body["steady_state_auth_mode"] == "service_account"
    assert boot_body["service_account_namespace"] == "f5-cne-system"
    assert boot_body["secret_name"] == "bnk-forge-sa-token"

    # Expired AWS SSO CloudCredentialTemplate must NOT raise CredentialUnavailableError once on static SA token
    expired_tpl = CloudCredentialTemplate(
        name="expired-sso",
        provider="aws",
        aws_auth_method="sso",
        aws_access_key_id="EXPIRED_DEMO_ID",
        aws_secret_access_key_encrypted=EncryptionService.encrypt("expired-demo-secret"),
        aws_credentials_expiry=datetime.now(UTC) - timedelta(hours=4),
        region="us-east-1",
    )
    db.add(expired_tpl)
    db.flush()
    sample_project.credential_template_id = expired_tpl.id
    db.commit()

    cluster_row = db.get(KubernetesCluster, cid)
    api_client = KubernetesService(db).load_kubeconfig(cluster_row, pooled=False)
    try:
        assert api_client.configuration.api_key.get("authorization") == "Bearer sa-static-v1"
    finally:
        api_client.close()
    with kubeconfig_for_cluster(cluster_row, db) as kc_path:
        with open(kc_path) as fh:
            materialized = yaml.safe_load(fh)
        assert materialized["users"][0]["user"] == {"token": "sa-static-v1"}

    # Zero-downtime rotation: create new Secret -> verify /version -> commit DB -> delete old Secret
    events.clear()
    core_v1.read_namespaced_service_account.side_effect = None
    rbac_v1.read_cluster_role_binding.side_effect = None
    rbac_v1.read_cluster_role_binding.return_value = SimpleNamespace(
        subjects=[SimpleNamespace(kind="ServiceAccount", name="bnk-forge-sa", namespace="f5-cne-system")]
    )
    with (
        patch("services.kubernetes.auth_lifecycle.client.CoreV1Api", return_value=core_v1),
        patch("services.kubernetes.auth_lifecycle.client.RbacAuthorizationV1Api", return_value=rbac_v1),
        patch("services.kubernetes.auth_lifecycle.client.VersionApi", return_value=version_api),
    ):
        rot = client.post(f"/api/k8s/clusters/{cid}/rotate-service-account", headers=admin_headers)
    assert rot.status_code == 200, rot.text
    rot_body = rot.json()
    new_sec = rot_body["secret_name"]
    assert new_sec.startswith("bnk-forge-sa-token-") and new_sec != "bnk-forge-sa-token"
    assert rot_body["previous_secret_deleted"] is True
    assert events == [f"create:{new_sec}", "verify_version", "delete:bnk-forge-sa-token"]

    db.refresh(cluster_row)
    stored_kc = yaml.safe_load(EncryptionService.decrypt(cluster_row.kubeconfig_encrypted))
    assert stored_kc["users"] == [{"name": "bnk-forge-sa", "user": {"token": "sa-static-v2"}}]
