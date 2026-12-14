"""Integration guards for v4.6.5 RBAC (v2_166 3-role estate) & /mcp lockdown."""

from unittest.mock import MagicMock, patch

import pytest
from starlette.websockets import WebSocketDisconnect

from core.errors import NotFoundError
from models import AlertChannel, Task, TaskStatus
from models.benchmark import BenchmarkTarget
from services.auth_service import create_access_token


@patch("services.cluster_scanner.ClusterScanner")
def test_protected_project_cluster_matrix_and_scan_gate(
    mock_scanner_cls, client, db, all_test_users, admin_headers, operator_headers, viewer_headers, make_project, make_k8s_cluster,
):
    op = all_test_users["operator"]
    prot_proj = make_project(name="Estate Lab", user_id=op.id, visibility="private", is_protected=True)
    own_proj = make_project(name="SA Sandbox", user_id=op.id, visibility="private", is_protected=False)
    prot_cluster = make_k8s_cluster(project=prot_proj, name="ocp-hub", is_protected=True)
    own_cluster = make_k8s_cluster(project=own_proj, name="sa-eks", is_protected=False)

    vw_projects = {p["name"]: p for p in client.get("/api/projects", headers=viewer_headers).json()["projects"]}
    assert vw_projects["Estate Lab"]["is_protected"] is True and "SA Sandbox" not in vw_projects
    vw_clusters = {c["name"]: c for c in client.get("/api/k8s/clusters", headers=viewer_headers).json()["clusters"]}
    assert vw_clusters["ocp-hub"]["is_protected"] is True and "sa-eks" not in vw_clusters

    assert client.put(f"/api/projects/{prot_proj.id}", json={"description": "x"}, headers=operator_headers).status_code == 403
    assert client.put(f"/api/projects/{prot_proj.id}", json={"description": "ok"}, headers=admin_headers).status_code == 200
    assert client.delete(f"/api/k8s/clusters/{prot_cluster.id}", headers=operator_headers).status_code == 403
    assert client.put(f"/api/projects/{own_proj.id}", json={"visibility": "public"}, headers=operator_headers).status_code == 200
    assert client.put(f"/api/projects/{own_proj.id}", json={"description": "no"}, headers=viewer_headers).status_code == 403
    assert client.get(f"/api/k8s/clusters/{own_cluster.id}/scan", headers=viewer_headers).status_code == 200
    assert client.get("/api/k8s/clusters/999999/scan", headers=viewer_headers).status_code == 404

    mock_scanner_cls.return_value.scan.return_value = {
        "cluster_id": prot_cluster.id, "cluster_name": "ocp-hub", "cluster_info": {"version": "1.30"},
        "prerequisites": {}, "bnk_install": {"installed": True}, "recommendations": [],
        "enabled_prerequisites": [], "scan_metadata": {"duration_ms": 12},
    }
    assert client.post(f"/api/k8s/clusters/{prot_cluster.id}/scan", headers=viewer_headers).status_code == 403
    assert client.post(f"/api/k8s/clusters/{prot_cluster.id}/scan?force=true", headers=operator_headers).status_code == 200
    assert client.get(f"/api/k8s/clusters/{prot_cluster.id}/scan", headers=viewer_headers).json()["bnk_install"]["installed"] is True


@patch("routes.k8s.resources.KubernetesService")
def test_security_hardening_rce_secret_redaction_and_tokens(
    mock_k8s_cls, client, db, all_test_users, admin_headers, operator_headers, viewer_headers, sample_project, make_k8s_cluster,
):
    prot = make_k8s_cluster(project=sample_project, name="sec-prot", is_protected=True)
    for role in ("viewer", "operator"):
        tok = create_access_token(data={"sub": f"test{role}", "role": role})
        with pytest.raises(WebSocketDisconnect) as exc_info, client.websocket_connect(
            f"/ws/k8s/clusters/{prot.id}/pods/tmm-0/exec?namespace=default&token={tok}",
        ):
            pass
        assert exc_info.value.code == 4403

    secret_doc = {
        "name": "cwc-secret", "kind": "Secret", "data": {"ca.crt": "test"}, "stringData": {"note": "test"},
        "metadata": {"name": "cwc-secret", "managed_fields": [{"manager": "kubectl"}],
                     "annotations": {"kubectl.kubernetes.io/last-applied-configuration": "{}"}},
    }
    svc = MagicMock()
    svc.get_resources.side_effect = lambda _cid, rt, *_a, **_kw: (
        (_ for _ in ()).throw(NotFoundError("CustomResource", rt)) if rt == "f5-spk-vlans" else [dict(secret_doc)]
    )
    mock_k8s_cls.return_value = svc

    vw = client.get(f"/api/k8s/clusters/{prot.id}/resources/secret?namespace=f5-bnk", headers=viewer_headers).json()["resources"][0]
    assert "data" not in vw and "stringData" not in vw and vw["data_keys"] == ["ca.crt", "note"]
    assert "managed_fields" not in vw["metadata"] and "kubectl.kubernetes.io/last-applied-configuration" not in vw["metadata"]["annotations"]
    assert client.get(f"/api/k8s/clusters/{prot.id}/resources/secret?namespace=f5-bnk", headers=admin_headers).json()["resources"][0]["data"]["ca.crt"] == "test"
    assert client.get(f"/api/k8s/clusters/{prot.id}/resources/f5-spk-vlans?namespace=f5-bnk", headers=viewer_headers).json()["resources"] == []

    assert client.post("/api/auth/tokens", json={"name": "vw-tok"}, headers=viewer_headers).status_code == 403
    assert client.post("/api/auth/tokens", json={"name": "op-tok"}, headers=operator_headers).status_code in (200, 201)
    assert client.post("/api/ssh-credentials", json={"name": "k", "username": "u"}, headers=operator_headers).status_code == 403

    db.add(AlertChannel(name="ops-hook", channel_type="webhook", url="https://hooks.example.com/secret-id", enabled=True))
    db.commit()
    assert client.get("/api/alert-channels", headers=operator_headers).json()[0]["url"].endswith("/********")
    assert client.get("/api/alert-channels", headers=admin_headers).json()[0]["url"] == "https://hooks.example.com/secret-id"


def test_system_errors_scoping_qkview_filepath_and_cluster_mutability_guards(
    client, db, all_test_users, admin_headers, operator_headers, viewer_headers, make_project, make_k8s_cluster,
):
    adm, op = all_test_users["admin"], all_test_users["operator"]
    priv_proj = make_project(name="Private Ops", user_id=adm.id, visibility="private", is_protected=False)
    pub_proj = make_project(name="Public Lab", user_id=op.id, visibility="public", is_protected=False)
    db.add_all([
        Task(project_id=priv_proj.id, task_type="apply", status=TaskStatus.FAILED, error="RAW_PRIV_STDERR_HOST_PATH"),
        Task(project_id=pub_proj.id, task_type="plan", status=TaskStatus.FAILED, error="RAW_PUB_STDERR_TRACE"),
    ])
    db.commit()

    scoped_jwt = create_access_token(data={"sub": op.username, "role": "operator", "scopes": [f"project:{pub_proj.id}"]})
    for hdrs in (viewer_headers, {"Authorization": f"Bearer {scoped_jwt}"}):
        body = client.get("/api/system/errors", headers=hdrs).json()
        assert [e["project"] for e in body["errors"]] == ["Public Lab"] and body["total"] == 1
        assert body["errors"][0]["error"] == "Redacted — Platform Admin required" and "RAW_" not in str(body)
    assert any("RAW_PRIV_STDERR_HOST_PATH" in e["error"] for e in client.get("/api/system/errors", headers=admin_headers).json()["errors"])

    own_c = make_k8s_cluster(project=pub_proj, name="op-c", is_protected=False)
    prot_c = make_k8s_cluster(project=priv_proj, name="prot-c", is_protected=True)
    with patch("routes.qkview._try_operator_dispatch", return_value={"success": True, "file_path": "/etc/hosts"}):
        qk_resp = client.get(f"/api/qkview/qk-1/download?cluster_id={own_c.id}", headers=operator_headers)
        assert qk_resp.status_code == 502 and "localhost" not in qk_resp.text

    tgt = BenchmarkTarget(name="t1", cluster_id=own_c.id, llm_base_url="http://vllm:8000", llm_model="m1")
    db.add(tgt)
    db.commit()
    assert client.put(f"/api/benchmarks/targets/{tgt.id}", json={"cluster_id": prot_c.id}, headers=operator_headers).status_code == 403

    with patch("routes.licensing._try_operator_dispatch", return_value=None), patch(
        "routes.licensing.legacy_get_license_status", return_value={"success": True},
    ) as mock_lic:
        assert client.get(f"/api/licensing/{prot_c.id}/status?create_client_pod=true", headers=operator_headers).status_code == 200
        assert mock_lic.call_args.kwargs["allow_create_pod"] is False
