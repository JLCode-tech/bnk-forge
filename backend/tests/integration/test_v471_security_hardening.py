"""Wave 1A v4.7.1 security hardening & 24/7 SA preservation integration tests."""

import base64
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from jinja2.exceptions import SecurityError

from core.encryption import EncryptionService
from models import BenchmarkAgent, FleetDeployableConfig, KubernetesCluster
from services.ai_gateway_governance_service import (
    _CLUSTER_STATE,
    AiGatewayGovernanceService,
    CreateAiGatewayRouteRequest,
    GatewayInferenceTestRequest,
    IssueVirtualKeyRequest,
)
from services.auth_service import create_access_token
from services.bf_conf_renderer import BfConfRenderError, HostContext, RenderContext, render_bf_conf
from services.execution.k8s_catalog_payload import _render_jinja2_text
from services.execution.variable_assembler import render_as3
from services.kubeconfig_normalizer import KubeconfigUnportableError
from services.kubernetes.auth_lifecycle import validate_kubeconfig_security
from services.module_fetcher import ModuleFetchError, _download_archive, _git_archive
from services.operator_registry import create_registration_token


def _hdr(user) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(data={'sub': user.username, 'role': user.role})}"}


def _kc_b64(user_block: dict, user_name: str = "eks-admin") -> str:
    doc = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "ctx",
        "clusters": [{"name": "c", "cluster": {"server": "https://k8s.example.invalid:6443", "insecure-skip-tls-verify": True}}],
        "contexts": [{"name": "ctx", "context": {"cluster": "c", "user": user_name}}],
        "users": [{"name": user_name, "user": user_block}],
    }
    return base64.b64encode(yaml.safe_dump(doc).encode()).decode()


def test_rbac_fleet_configs_and_config_promotion(client, db, make_user, make_project, make_k8s_cluster):
    op_a, op_b = make_user(username="op_a", role="operator"), make_user(username="op_b", role="operator")
    proj_a = make_project(name="proj-a", user_id=op_a.id, visibility="private")
    proj_b = make_project(name="proj-b", user_id=op_b.id, visibility="private")
    cl_a, cl_b = make_k8s_cluster(project=proj_a, name="cl-a"), make_k8s_cluster(project=proj_b, name="cl-b")
    cl_prot = make_k8s_cluster(project=proj_b, name="cl-prot", is_protected=True)
    cfg = FleetDeployableConfig(name="c1", config_yaml="apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cm\n", created_by=op_a.username)
    db.add(cfg)
    db.commit()

    assert client.put(f"/api/fleet/configs/{cfg.id}", json={"name": "x"}, headers=_hdr(op_b)).status_code == 403
    assert client.delete(f"/api/fleet/configs/{cfg.id}", headers=_hdr(op_b)).status_code == 403
    for cid, dry in [(cl_prot.id, False), (cl_a.id, False), (cl_a.id, True)]:
        assert client.post("/api/fleet/configs/deploy", json={"config_id": cfg.id, "target_cluster_ids": [cid], "dry_run": dry}, headers=_hdr(op_b)).status_code == 403
    assert client.post("/api/config/promote", json={"source_cluster_id": cl_a.id, "target_cluster_id": cl_b.id, "dry_run": True}, headers=_hdr(op_b)).status_code == 403
    assert client.post("/api/config/promote", json={"source_cluster_id": cl_b.id, "target_cluster_id": cl_prot.id, "dry_run": True}, headers=_hdr(op_b)).status_code == 403


@patch("routes.k8s.clusters.enqueue_cluster_scan")
def test_kubeconfig_exec_lockdown_and_sa_preservation(_mock_scan, client, db, admin_headers, sample_user, sample_project):
    valid_eks = {
        "exec": {
            "command": "aws",
            "args": ["--region", "us-east-1", "eks", "get-token", "--cluster-name", "c", "--output", "json"],
            "env": [{"name": "AWS_PROFILE", "value": "prod-ro"}],
        }
    }
    validate_kubeconfig_security(base64.b64decode(_kc_b64(valid_eks)).decode())
    for bad in [
        {"auth-provider": {"name": "oidc", "config": {"idp-issuer-url": "https://evil.invalid"}}},
        {"exec": {"command": "aws", "args": ["eks", "get-token", "--cluster-name", "c"], "env": [{"name": "LD_PRELOAD", "value": "/tmp/x.so"}]}},
        {"exec": {"command": "aws", "args": ["eks", "get-token", "--cluster-name", "c"], "env": [{"name": "AWS_CONFIG_FILE", "value": "evil"}]}},
        {"exec": {"command": "aws", "args": ["s3", "ls"]}},
        {"exec": {"command": "aws", "args": ["--endpoint-url", "https://evil.invalid", "eks", "get-token", "--cluster-name", "c"]}},
        {"exec": {"command": "aws", "args": ["eks", "get-token", "--cluster-name", "c", "--endpoint-url", "https://evil.invalid"]}},
        {"exec": {"command": "aws", "args": ["eks", "get-token", "--cluster-name", "-bad"]}},
        {"exec": {"command": "gke-gcloud-auth-plugin", "args": ["--flag"]}},
        {"exec": {"command": "kubelogin", "args": ["get-token", "--login", "ropc"]}},
    ]:
        with pytest.raises(KubeconfigUnportableError):
            validate_kubeconfig_security(base64.b64decode(_kc_b64(bad)).decode())
    assert client.post(f"/api/projects/{sample_project.id}/k8s/clusters", json={"name": "ok-eks", "kubeconfig": _kc_b64(valid_eks), "steady_state_mode": "keep_kubeconfig"}, headers=admin_headers).status_code == 200
    assert client.post(f"/api/projects/{sample_project.id}/k8s/clusters", json={"name": "bad-cl", "kubeconfig": _kc_b64({"exec": {"command": "aws", "args": ["s3", "ls"]}})}, headers=admin_headers).status_code == 422

    sa_kc = base64.b64decode(_kc_b64({"token": "sa-24x7-static-token"}, user_name="bnk-forge-sa")).decode()
    cl = KubernetesCluster(project_id=sample_project.id, name="sa-cl", context="ctx", api_server="https://k8s.example.invalid:6443", kubeconfig_encrypted=EncryptionService.encrypt(sa_kc), meta_data={"steady_state_mode": "service_account", "sa_bootstrapped": True}, status="active")
    db.add(cl)
    db.commit()
    ephemeral_b64 = _kc_b64({"exec": {"command": "aws", "args": ["eks", "get-token", "--cluster-name", "c", "--region", "us-east-1"]}})
    with patch("services.cluster_management_service.bootstrap_service_account_kubeconfig", side_effect=RuntimeError("offline")):
        upd = client.put(f"/api/k8s/clusters/{cl.id}", json={"kubeconfig": ephemeral_b64}, headers=admin_headers)
    assert upd.status_code == 200 and upd.json()["steady_state_auth_mode"] == "service_account"
    db.refresh(cl)
    assert cl.meta_data.get("sa_bootstrapped") is True


def test_jinja2_sandbox_virtual_key_and_module_fetcher(db, sample_project, make_k8s_cluster):
    with pytest.raises(ValueError, match="Unsafe AS3 template"):
        render_as3('{"x": "{{ [].__class__.__mro__ }}"}', {})
    with pytest.raises(BfConfRenderError):
        render_bf_conf(SimpleNamespace(name="t", content="{{ ''.__class__ }}"), RenderContext("h", 9000, "x", HostContext()))
    with pytest.raises(SecurityError):
        _render_jinja2_text("${ ''.__class__ }", {})

    cl = make_k8s_cluster(project=sample_project, name="aigw-cl")
    try:
        gov = AiGatewayGovernanceService(db)
        gov.create_route(CreateAiGatewayRouteRequest(cluster_id=cl.id, name="r1", vip_address="192.0.2.10"))
        vk = gov.issue_virtual_key(IssueVirtualKeyRequest(name="vk-test", principal_id="prin-svc-rag", cluster_id=cl.id)).entity
        for bad_vk in (vk["masked_key"], vk["id"], "f5vk_forged_1234567890"):
            assert gov.test_gateway_request(GatewayInferenceTestRequest(cluster_id=cl.id, path="/v1/models", virtual_key=bad_vk)).status_code == 401
        assert gov.test_gateway_request(GatewayInferenceTestRequest(cluster_id=cl.id, path="/v1/models", virtual_key=vk["raw_key"])).status_code == 200
    finally:
        _CLUSTER_STATE.pop(cl.id, None)

    for bad_args in [("--upload-pack=evil", "main"), ("https://example.invalid/r.git", "--upload-pack=evil"), ("ext::sh -c evil", "main")]:
        with pytest.raises(ModuleFetchError):
            _git_archive(*bad_args, None)
    seen, resps = [], [
        SimpleNamespace(status_code=302, headers={"Location": "https://cdn.other.invalid/mod.tgz"}, raise_for_status=lambda: None, content=b""),
        SimpleNamespace(status_code=200, headers={}, raise_for_status=lambda: None, content=b"ok"),
    ]
    with patch("services.module_fetcher._http_session") as mock_sess:
        mock_sess.return_value.__enter__.return_value.get.side_effect = lambda _u, headers=None, **_kw: seen.append(dict(headers or {})) or resps.pop(0)
        assert _download_archive("https://reg.example.invalid/dl", auth_header={"Authorization": "Bearer secret"}) == b"ok"
    assert "Authorization" in seen[0] and "Authorization" not in seen[1]


def test_operator_ownership_agent_jwt_search_runbooks_and_health(client, db, make_user, make_project, make_k8s_cluster):
    _, tok_a = create_registration_token(db, name="t-a", created_by="admin")
    _, tok_b = create_registration_token(db, name="t-b", created_by="admin")
    db.commit()
    op_id_a = client.post("/api/operators/register-poll", json={"cluster_name": "edge-a"}, headers={"Authorization": f"Bearer {tok_a}"}).json()["operator_id"]
    assert client.post("/api/operators/register-poll", json={"cluster_name": "edge-a"}, headers={"Authorization": f"Bearer {tok_b}"}).status_code == 403
    assert client.get(f"/api/operators/{op_id_a}/poll", headers={"Authorization": f"Bearer {tok_b}"}).status_code == 403
    assert client.post(f"/api/operators/{op_id_a}/health", json={"cluster": {}}, headers={"Authorization": f"Bearer {tok_b}"}).status_code == 403
    assert client.post(f"/api/operators/{op_id_a}/health", json={"cluster": {}}, headers={"Authorization": f"Bearer {tok_a}"}).status_code == 200
    with patch("services.llm_metrics_service.store_llm_metrics"):
        assert client.post(f"/api/operators/{op_id_a}/llm-metrics", json={"namespace": "d", "name": "v", "data": {"rps": 1}}, headers={"Authorization": f"Bearer {tok_a}"}).status_code == 200

    agent_jwt = create_access_token(data={"sub": "forge-builtin-agent", "role": "agent"})
    assert client.get("/api/projects", headers={"Authorization": f"Bearer {agent_jwt}"}).status_code == 401
    ext = BenchmarkAgent(name="ext-runner", status="online", managed=False, tags={})
    db.add(ext)
    db.commit()
    assert client.post(f"/api/benchmarks/agents/{ext.id}/token", headers={"Authorization": f"Bearer {agent_jwt}"}).status_code == 403

    u1, u2 = make_user(username="v_one", role="viewer"), make_user(username="v_two", role="viewer")
    priv_cl = make_k8s_cluster(project=make_project(name="secret-tenant-alpha", user_id=u1.id, visibility="private"), name="secret-cluster-alpha")
    assert client.post("/api/runbooks/pod-health/run", json={"cluster_id": priv_cl.id}, headers=_hdr(u2)).status_code == 403
    assert client.post(f"/api/connectivity/probe/cluster/{priv_cl.id}", headers=_hdr(u2)).status_code == 403
    assert len(client.get("/api/k8s/search?q=secret", headers=_hdr(u1)).json()["clusters"]) == 1
    assert client.get("/api/k8s/search?q=secret", headers=_hdr(u2)).json()["clusters"] == []
    assert client.get("/api/system/health").status_code == 401 and client.get("/api/health").status_code == 200
