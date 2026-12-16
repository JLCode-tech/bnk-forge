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
    cl_protected = make_k8s_cluster(
        project=pub_proj,
        name="shared-protected-cl",
        is_protected=True,
        connectivity_status="connected",
    )
    cl_priv = make_k8s_cluster(project=priv_proj, name="tenant-b-secret", connectivity_status="connected")

    fake_cache_store: dict = {
        f"reachability:state:cluster:{cl_live.id}": {"state": "reachable"},
        f"reachability:state:cluster:{cl_offline.id}": {"state": "unreachable"},
        f"reachability:state:cluster:{cl_protected.id}": {"state": "unreachable"},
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
        patch("routes.security.cache.delete_pattern", side_effect=lambda _p: 1),
        patch("services.llm_observability_service.LlmObservabilityService.logs", side_effect=lambda cid, _r, status="200", **_kw: fake_logs.get(status, {"available": False}) if cid == cl_live.id else {"available": False}),
    ):
        # 1. Viewer, Operator, Admin GET /api/security/posture -> 200; private cluster excluded for non-admin
        for usr in (viewer, operator, admin):
            r = client.get("/api/security/posture", headers=_hdr(usr))
            assert r.status_code == 200
            body = r.json()
            c_by_id = {c["id"]: c for c in body["clusters"]}
            assert c_by_id[cl_live.id]["reachable"] is True
            assert c_by_id[cl_live.id]["dataplane_mode"] == "multus_dpdk"
            assert c_by_id[cl_live.id]["discovered_agents_count"] == 1
            assert c_by_id[cl_offline.id]["reachable"] is False
            if usr.role != "admin":
                assert cl_priv.id not in c_by_id
            assert body["summary"]["active_guardrails_count"] >= 5
            assert len(body["agent_guardrails"]) >= 4
            assert body["summary"]["blocked_calls_24h"] == 2
            assert body["summary"]["loop_throttles_24h"] == 1
            raw_dump = str(body["recent_decisions"])
            assert "secret-jwt" not in raw_dump and "f5vk_supersecret123" not in raw_dump
            assert "cost_usd" not in raw_dump

        assert client.get(f"/api/security/posture?cluster_id={cl_priv.id}", headers=_hdr(viewer)).status_code == 403

        # 2. RBAC & mutability guards: viewer 403 on POST; operator 403 on cluster_id=None & protected cluster
        assert client.get("/api/security/argus/status", headers=_hdr(viewer)).status_code == 200
        sim_payload = {
            "cluster_id": cl_live.id,
            "cluster_name": "spoofed-name-ignored",
            "namespace": "ai",
            "pod_name": "agent-runner-01",
            "detection_type": "RCE Shell Spawn",
            "severity": "critical",
            "process_cmd": "curl Bearer leaked-tok",
            "simulation": True,
        }
        assert client.post("/api/security/argus/events", json=sim_payload, headers=_hdr(viewer)).status_code == 403
        assert client.post("/api/security/argus/reset", json={}, headers=_hdr(viewer)).status_code == 403
        assert client.post("/api/security/argus/events", json={**sim_payload, "cluster_id": None}, headers=_hdr(operator)).status_code == 403
        assert client.post("/api/security/argus/events", json={**sim_payload, "cluster_id": cl_protected.id}, headers=_hdr(operator)).status_code == 403

        # 2b. Runtime Containment Policies CRUD + RBAC + cluster mutability + event correlation
        assert client.get("/api/security/runtime/policies", headers=_hdr(viewer)).json()["policies"] == []
        pol_req = {
            "name": "quarantine-ai-pool",
            "cluster_id": cl_live.id,
            "sensor_type": "nvidia_doca_argus",
            "severity_threshold": "high",
            "action": "quarantine_bnk_pool",
            "target_namespace": "ai",
            "target_pool": "mcp-pool",
            "enabled": True,
        }
        assert client.post("/api/security/runtime/policies", json=pol_req, headers=_hdr(viewer)).status_code == 403
        assert client.post("/api/security/runtime/policies", json={**pol_req, "cluster_id": None}, headers=_hdr(operator)).status_code == 403
        assert client.post("/api/security/runtime/policies", json={**pol_req, "cluster_id": cl_protected.id}, headers=_hdr(operator)).status_code == 403
        assert client.post("/api/security/runtime/policies", json={**pol_req, "cluster_id": cl_priv.id}, headers=_hdr(operator)).status_code == 403
        assert client.post("/api/security/runtime/policies", json={**pol_req, "sensor_type": "invalid"}, headers=_hdr(operator)).status_code == 422

        p_live = client.post("/api/security/runtime/policies", json=pol_req, headers=_hdr(operator))
        assert p_live.status_code == 200 and p_live.json()["cluster_name"] == cl_live.name
        p_priv = client.post("/api/security/runtime/policies", json={**pol_req, "cluster_id": cl_priv.id}, headers=_hdr(other_op))
        assert p_priv.status_code == 200
        assert [p["id"] for p in client.get("/api/security/runtime/policies", headers=_hdr(viewer)).json()["policies"]] == [p_live.json()["id"]]
        assert client.delete(f"/api/security/runtime/policies/{p_live.json()['id']}", headers=_hdr(viewer)).status_code == 403
        assert client.delete(f"/api/security/runtime/policies/{p_priv.json()['id']}", headers=_hdr(operator)).status_code == 403

        # 3. Operator webhook API token on mutable cluster -> 200 (correlates policy + simulated vs live step honesty)
        op_api_tok = ApiTokenService(db).create(user=operator, name="argus-webhook", role="operator").plaintext
        ev_sim = client.post("/api/security/argus/events", json=sim_payload, headers={"Authorization": f"Bearer {op_api_tok}"})
        assert ev_sim.status_code == 200
        assert ev_sim.json()["cluster_name"] == cl_live.name
        assert ev_sim.json()["matched_policy_id"] == p_live.json()["id"]
        assert ev_sim.json()["pool_name"] == "mcp-pool"
        assert [s["status"] for s in ev_sim.json()["steps"]] == ["simulated"] * 4
        assert "leaked-tok" not in ev_sim.json()["process_cmd"]

        assert client.delete(f"/api/security/runtime/policies/{p_live.json()['id']}", headers=_hdr(operator)).status_code == 200
        assert client.delete(f"/api/security/runtime/policies/{p_priv.json()['id']}", headers=_hdr(admin)).status_code == 200
        assert client.get("/api/security/runtime/policies", headers=_hdr(admin)).json()["policies"] == []

        ev_real = client.post("/api/security/argus/events", json={**sim_payload, "pod_name": "agent-live-02", "simulation": False}, headers=_hdr(operator))
        assert ev_real.status_code == 200
        assert [s["status"] for s in ev_real.json()["steps"]] == ["completed", "completed", "pending", "pending"]

        # 4. Downscoped admin bnk_* tokens respect effective_role (cannot view private tenant or wipe other tenants)
        client.post("/api/security/argus/events", json={**sim_payload, "cluster_id": cl_priv.id}, headers=_hdr(other_op))
        downscoped_viewer_tok = ApiTokenService(db).create(user=admin, name="ds-viewer", role="viewer").plaintext
        downscoped_op_tok = ApiTokenService(db).create(user=admin, name="ds-op", role="operator").plaintext
        ds_status = client.get("/api/security/argus/status", headers={"Authorization": f"Bearer {downscoped_viewer_tok}"}).json()
        assert all(q["cluster_id"] != cl_priv.id for q in ds_status["quarantined_workloads"])
        assert client.post("/api/security/argus/reset", json={"cluster_id": cl_priv.id}, headers={"Authorization": f"Bearer {downscoped_op_tok}"}).status_code == 403

        # Operator reset clears only operator's mutable cl_live, leaving other_op's cl_priv intact
        assert client.post("/api/security/argus/reset", json={}, headers=_hdr(operator)).status_code == 200
        admin_status = client.get("/api/security/argus/status", headers=_hdr(admin)).json()
        assert [q["cluster_id"] for q in admin_status["quarantined_workloads"]] == [cl_priv.id]

        # Global Admin reset clears remaining state
        rst_res = client.post("/api/security/argus/reset", json={}, headers=_hdr(admin))
        assert rst_res.status_code == 200 and rst_res.json()["active_quarantines_count"] == 0
