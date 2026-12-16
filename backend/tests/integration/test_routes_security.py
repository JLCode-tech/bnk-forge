"""Integration tests for v4.9.0 Security Plane & NVIDIA DOCA Argus Containment API."""

from unittest.mock import patch

from routes.security import _ARGUS_MEM_STATE
from services.api_token_service import ApiTokenService
from services.auth_service import create_access_token


def _hdr(user) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(data={'sub': user.username, 'role': user.role})}"}


def test_security_posture_argus_containment_and_three_role_rbac(
    client, db, make_user, make_project, make_k8s_cluster
):
    _ARGUS_MEM_STATE["expires_mono"] = 0.0
    _ARGUS_MEM_STATE["quarantines"] = {}
    _ARGUS_MEM_STATE["timeline"] = []

    admin = make_user(username="sec_admin", role="admin")
    operator = make_user(username="sec_operator", role="operator")
    viewer = make_user(username="sec_viewer", role="viewer")
    other_op = make_user(username="other_tenant_op", role="operator")

    pub_proj = make_project(name="shared-sec-proj", user_id=operator.id, visibility="public")
    priv_proj = make_project(name="priv-sec-proj", user_id=other_op.id, visibility="private")

    cl_live = make_k8s_cluster(
        project=pub_proj,
        name="eks-agentcore-prod",
        cloud_provider="aws",
        connectivity_status="connected",
    )
    cl_offline = make_k8s_cluster(
        project=pub_proj,
        name="bm-bf3-offline",
        cloud_provider="on-prem",
        connectivity_status="unreachable",
    )
    cl_priv = make_k8s_cluster(project=priv_proj, name="tenant-b-secret", connectivity_status="connected")

    fake_cache_store: dict = {
        f"reachability:state:cluster:{cl_live.id}": {"state": "reachable"},
        f"reachability:state:cluster:{cl_offline.id}": {"state": "unreachable"},
        f"bnk:data:{cl_live.id}:all:True": {
            "resources": {
                "f5bigfwpolicy": [{"metadata": {"name": "mcp-fw", "namespace": "default"}}],
                "secpolicy": [{"metadata": {"name": "agent-sec", "namespace": "default"}}],
                "netpolicy": [{"metadata": {"name": "agent-net", "namespace": "default"}}],
                "f5bigcneirule": [{"metadata": {"name": "mcp-rbac-irule", "namespace": "default"}}],
                "f5bigpersistenceprofile": [
                    {
                        "metadata": {"name": "mcp-sess", "namespace": "default"},
                        "spec": {"persistenceType": "MODEL_CONTEXT_PROTOCOL"},
                    }
                ],
                "infra": [{"spec": {"networkAttachments": [{"name": "net1"}, {"name": "net2"}], "vlans": [{"name": "v100"}]}}],
                "egressgateway": [{"metadata": {"name": "agent-egress", "namespace": "default"}}],
                "gateway": [{"metadata": {"name": "bnk-ai-gw", "namespace": "default"}}],
                "httproute": [],
                "service": [{"metadata": {"name": "bedrock-mcp-server", "namespace": "ai"}}],
            },
            "nodes": {},
        },
    }

    fake_logs = {
        "401": {"available": True, "rows": [{"ts": "2026-12-16T01:00:00Z", "status": "401", "model": "mcp-gateway", "message": "unauth", "req_body": '{"Authorization":"Bearer secret-jwt","cost_usd":1.23}', "resp_body": "{}"}]},
        "403": {"available": True, "rows": [{"ts": "2026-12-16T01:01:00Z", "status": "403", "model": "mcp-tools", "message": "outbound dlp block", "req_body": '{"vk_id":"f5vk_supersecret123"}', "resp_body": "{}"}]},
        "429": {"available": True, "rows": [{"ts": "2026-12-16T01:02:00Z", "status": "429", "model": "claude-agent", "message": "loop guard", "req_body": "{}", "resp_body": "{}"}]},
        "200": {"available": True, "rows": []},
    }

    with (
        patch("routes.security.cache.get", side_effect=lambda k: fake_cache_store.get(k)),
        patch("routes.security.cache.set", side_effect=lambda k, v, ttl_seconds=300: fake_cache_store.__setitem__(k, v) or True),
        patch("routes.security.cache.delete_pattern", side_effect=lambda _p: fake_cache_store.pop(f"security:posture:{cl_live.id},{cl_offline.id}", None) or 1),
        patch("services.llm_observability_service.LlmObservabilityService.logs", side_effect=lambda _cid, _r, status="200", **_kw: fake_logs.get(status, {"available": False})),
    ):
        # 1. Viewer & Operator & Admin GET /api/security/posture -> 200, private cluster excluded for viewer/operator
        for usr in (viewer, operator, admin):
            r = client.get("/api/security/posture", headers=_hdr(usr))
            assert r.status_code == 200
            body = r.json()
            c_by_id = {c["id"]: c for c in body["clusters"]}
            assert cl_live.id in c_by_id and cl_offline.id in c_by_id
            assert c_by_id[cl_live.id]["reachable"] is True
            assert c_by_id[cl_live.id]["dataplane_mode"] == "multus_dpdk"
            assert c_by_id[cl_live.id]["discovered_agents_count"] == 1
            assert c_by_id[cl_offline.id]["reachable"] is False
            if usr.role != "admin":
                assert cl_priv.id not in c_by_id
            assert body["summary"]["active_guardrails_count"] >= 5
            assert body["summary"]["blocked_calls_24h"] == 2
            assert body["summary"]["loop_throttles_24h"] == 1
            raw_dump = str(body["recent_decisions"])
            assert "secret-jwt" not in raw_dump and "f5vk_supersecret123" not in raw_dump
            assert "cost_usd" not in raw_dump

        # Cross-tenant private cluster direct filter -> 403
        assert client.get(f"/api/security/posture?cluster_id={cl_priv.id}", headers=_hdr(viewer)).status_code == 403

        # 2. Viewer RBAC: GET /argus/status -> 200, POST /argus/events & /argus/reset -> 403
        assert client.get("/api/security/argus/status", headers=_hdr(viewer)).status_code == 200
        alert_payload = {
            "cluster_id": cl_live.id,
            "namespace": "ai",
            "pod_name": "agent-runner-01",
            "detection_type": "RCE Shell Spawn",
            "severity": "critical",
            "process_cmd": "curl Bearer leaked-tok",
            "simulation": True,
        }
        assert client.post("/api/security/argus/events", json=alert_payload, headers=_hdr(viewer)).status_code == 403
        assert client.post("/api/security/argus/reset", json={}, headers=_hdr(viewer)).status_code == 403

        # 3. Operator JWT & Webhook API Token POST /argus/events -> 200 (4-step containment)
        _, raw_api_tok = ApiTokenService(db).issue(user=operator, name="argus-webhook", role="operator")
        ev_res = client.post(
            "/api/security/argus/events",
            json=alert_payload,
            headers={"Authorization": f"Bearer {raw_api_tok}"},
        )
        assert ev_res.status_code == 200
        ev_data = ev_res.json()
        assert [s["key"] for s in ev_data["steps"]] == [
            "step1_detect",
            "step2_correlate",
            "step3_quarantine",
            "step4_sever",
        ]
        assert "leaked-tok" not in ev_data["process_cmd"]

        st_res = client.get("/api/security/argus/status", headers=_hdr(viewer)).json()
        assert st_res["integration_status"] == "quarantine_active"
        assert st_res["active_quarantines_count"] == 1

        fake_cache_store.clear()
        posture_after = client.get(f"/api/security/posture?cluster_id={cl_live.id}", headers=_hdr(admin)).json()
        assert posture_after["summary"]["active_argus_quarantines"] == 1
        assert posture_after["recent_decisions"][0]["verdict"] == "ARGUS_QUARANTINE"

        # 4. Admin POST /argus/reset -> restores healthy posture
        rst_res = client.post("/api/security/argus/reset", json={}, headers=_hdr(admin))
        assert rst_res.status_code == 200
        assert rst_res.json()["integration_status"] == "healthy"
        assert rst_res.json()["active_quarantines_count"] == 0
