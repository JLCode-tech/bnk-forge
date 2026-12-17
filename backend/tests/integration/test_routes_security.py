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


def test_bnk_243_crd_fallback_health_security_and_canvas_routes(
    client, db, make_user, make_project, make_k8s_cluster
):
    from kubernetes.client.rest import ApiException

    from services.crd_discovery_service import CrdDiscoveryService, _get_registry_index

    _get_registry_index.cache_clear()
    admin = make_user(username="bnk243_admin", role="admin")
    proj = make_project(name="bnk243-proj", user_id=admin.id, visibility="public")
    cl = make_k8s_cluster(project=proj, name="sydney-bnk-243", connectivity_status="connected")
    cl_empty = make_k8s_cluster(project=proj, name="empty-bnk-243", connectivity_status="connected")

    discovered_crds = [
        {
            "metadata": {"name": "f5epps.inference.k8s.f5.com"},
            "spec": {
                "group": "inference.k8s.f5.com",
                "names": {"kind": "F5Epp", "plural": "f5epps"},
                "scope": "Namespaced",
                "versions": [{"name": "v1alpha1", "served": True, "storage": True}],
            },
        },
        {
            "metadata": {"name": "tlsroutes.gateway.networking.k8s.io"},
            "spec": {
                "group": "gateway.networking.k8s.io",
                "names": {"kind": "TLSRoute", "plural": "tlsroutes"},
                "scope": "Namespaced",
                "versions": [
                    {"name": "v1alpha2", "served": True, "storage": True},
                    {"name": "v1alpha3", "served": False, "storage": False},
                ],
            },
        },
    ]

    class _FakeCustomApi:
        def __init__(self, _api_client=None):
            pass

        def list_cluster_custom_object(self, group, version, plural, **_kw):
            if (group, version, plural) == ("inference.k8s.f5.com", "v1alpha1", "f5epps"):
                return {"items": [{"metadata": {"name": "epp-1", "namespace": "ai"}}]}
            if (group, version, plural) == ("gateway.networking.k8s.io", "v1alpha2", "tlsroutes"):
                return {"items": [{"metadata": {"name": "tls-1", "namespace": "ai"}}]}
            raise ApiException(status=404, reason="Not Found")

        def delete_namespaced_custom_object(self, group, version, namespace, plural, name, **_kw):
            if (group, version, plural, name) == ("inference.k8s.f5.com", "v1alpha1", "f5epps", "epp-1"):
                return {"status": "Success"}
            raise ApiException(status=404, reason="Not Found")

    with (
        patch.object(CrdDiscoveryService, "_discover", return_value=discovered_crds),
        patch("services.kubernetes._base.KubernetesServiceBase.load_kubeconfig", return_value=object()),
        patch("services.kubernetes._resources.client.CustomObjectsApi", _FakeCustomApi),
        patch("services.crd_discovery_service.cache.get", return_value=None),
        patch("services.crd_discovery_service.cache.set", return_value=True),
    ):
        r_epp = client.get(f"/api/k8s/clusters/{cl.id}/resources/f5epp", headers=_hdr(admin))
        assert r_epp.status_code == 200 and r_epp.json()["count"] == 1
        r_tls = client.get(f"/api/k8s/clusters/{cl.id}/resources/tlsroute", headers=_hdr(admin))
        assert r_tls.status_code == 200 and r_tls.json()["count"] == 1
        r_del = client.delete(f"/api/k8s/clusters/{cl.id}/resources/f5epp/epp-1?namespace=ai", headers=_hdr(admin))
        assert r_del.status_code == 200 and r_del.json()["success"] is True

    bnk_payload = {
        "resources": {
            "gatewayclass": [{"apiVersion": "gateway.networking.k8s.io/v1", "kind": "GatewayClass", "metadata": {"name": "f5"}, "spec": {"controllerName": "f5.com/f5-bnk"}}],
            "gateway": [{"apiVersion": "gateway.networking.k8s.io/v1", "kind": "Gateway", "metadata": {"name": "ai-gw", "namespace": "ai"}, "spec": {"gatewayClassName": "f5", "listeners": [{"name": "https", "port": 443, "protocol": "HTTPS"}]}, "status": {"conditions": [{"type": "Programmed", "status": "True"}, {"type": "Accepted", "status": "True"}]}}],
            "infra": [{"apiVersion": "gateway.k8s.f5.com/v1alpha1", "kind": "Infra", "metadata": {"name": "underlay", "namespace": "f5-bnk"}, "spec": {"networks": [{"name": "ext"}], "networkAttachments": [{"name": "attach-1", "networkAttachmentDefinitions": [{"name": "nad-ext"}]}], "ipams": [{"name": "pool-1"}], "vrfs": [{"name": "blue"}], "vxlan": {"name": "vx0"}, "egressDefaults": {"maxActiveReplicas": 2}, "staticRoutes": [{"destinations": ["0.0.0.0/0"], "nextHop": "10.0.0.1"}]}, "status": {"conditions": [{"type": "Programmed", "status": "True"}]}}],
            "gatewaysettings": [{"apiVersion": "gateway.k8s.f5.com/v1alpha1", "kind": "GatewaySettings", "metadata": {"name": "gs-ai", "namespace": "ai"}, "spec": {"ingressConfig": {"defaultListenerNetwork": {"networkRefs": [{"name": "ext"}], "ipamRefs": [{"name": "pool-1"}]}}, "egressConfigs": [{"name": "eg-1"}], "sourceNATPools": [{"name": "snat-1"}]}, "status": {"conditions": [{"type": "Accepted", "status": "True"}, {"type": "Programmed", "status": "False", "message": "IPAM pending"}]}}],
            "egressgateway": [{"apiVersion": "gateway.k8s.f5.com/v1alpha1", "kind": "EgressGateway", "metadata": {"name": "egw-ai", "namespace": "ai"}, "spec": {"gatewayClassName": "f5", "infrastructure": {"parametersRef": {"name": "gs-ai", "sectionName": "eg-1"}}}, "status": {"conditions": [{"type": "Accepted", "status": "True"}, {"type": "Programmed", "status": "True"}]}}],
            "apppolicy": [{"apiVersion": "gateway.k8s.f5.com/v1alpha1", "kind": "AppPolicy", "metadata": {"name": "llm-app-pol", "namespace": "ai"}, "spec": {"targetRefs": [{"kind": "Gateway", "name": "ai-gw", "sectionName": "https"}, {"kind": "Gateway", "name": "ai-gw"}], "extensionRefs": [{"group": "inference.k8s.f5.com", "kind": "AIGatewayProfile", "name": "gov-prof"}]}, "status": {"ancestors": [{"conditions": [{"type": "Accepted", "status": "True"}]}], "descendants": [{"conditions": [{"type": "Programmed", "status": "True"}]}]}}],
            "secpolicy": [{"apiVersion": "gateway.k8s.f5.com/v1alpha1", "kind": "SecPolicy", "metadata": {"name": "zt-sec-pol", "namespace": "ai"}, "spec": {"targetRefs": [{"kind": "Gateway", "name": "ai-gw"}], "extensionRefs": [{"group": "access.k8s.f5net.com", "kind": "F5BigAccessProfile", "name": "zt-prof"}]}, "status": {"conditions": [{"type": "Accepted", "status": "True"}]}}],
            "aitenant": [{"apiVersion": "inference.k8s.f5.com/v1alpha1", "kind": "AITenant", "metadata": {"name": "corp"}}],
            "aicredential": [{"apiVersion": "inference.k8s.f5.com/v1alpha1", "kind": "AICredential", "metadata": {"name": "oai-cred", "namespace": "ai"}, "spec": {"tenantRef": "corp", "secretRef": {"name": "oai-sec"}}}],
            "aiprovider": [{"apiVersion": "inference.k8s.f5.com/v1alpha1", "kind": "AIProvider", "metadata": {"name": "openai", "namespace": "ai"}, "spec": {"tenantRef": "corp", "type": "OpenAI", "credentialRef": "oai-cred"}}],
            "aimodel": [{"apiVersion": "inference.k8s.f5.com/v1alpha1", "kind": "AIModel", "metadata": {"name": "gpt4", "namespace": "ai"}, "spec": {"tenantRef": "corp", "modelName": "gpt-4o", "deployments": [{"providerRef": "openai"}]}}],
            "aigatewayprofile": [{"apiVersion": "inference.k8s.f5.com/v1alpha1", "kind": "AIGatewayProfile", "metadata": {"name": "gov-prof", "namespace": "ai"}, "spec": {"tenantRef": "corp", "auth": {"jwt": True}, "failover": {"enabled": True}, "promptCache": {"enabled": True}}, "status": {"conditions": [{"type": "Accepted", "status": "False", "reason": "RefNotFound"}]}}],
            "aigateway": [{"apiVersion": "k8s.f5.com/v1", "kind": "AIGateway", "metadata": {"name": "aigw-rt", "namespace": "ai"}, "spec": {"gatewayRef": {"name": "ai-gw"}}}],
            "accesspolicymanagement": [{"apiVersion": "k8s.f5.com/v1", "kind": "AccessPolicyManagement", "metadata": {"name": "apm-1", "namespace": "ai"}, "spec": {}}],
            "f5bigaccessprofile": [{"apiVersion": "access.k8s.f5net.com/v1alpha1", "kind": "F5BigAccessProfile", "metadata": {"name": "zt-prof", "namespace": "ai"}, "spec": {"jwtConfigRef": "jwt-1"}}],
            "f5bigaccessjwtconfig": [{"apiVersion": "access.k8s.f5net.com/v1alpha1", "kind": "F5BigAccessJwtConfig", "metadata": {"name": "jwt-1", "namespace": "ai"}, "spec": {"jwkConfigRef": "jwk-1"}}],
            "f5bigoauthjwkconfig": [{"apiVersion": "k8s.f5net.com/v1", "kind": "F5BigOauthJwkConfig", "metadata": {"name": "jwk-1", "namespace": "ai"}, "spec": {}}],
            "cneinstance": [{"apiVersion": "k8s.f5.com/v1", "kind": "CNEInstance", "metadata": {"name": "cne-1", "namespace": "f5-bnk"}, "spec": {"manifestVersion": "2.4.3"}}],
            "cnemanifest": [{"apiVersion": "k8s.f5.com/v1", "kind": "CNEManifest", "metadata": {"name": "bigip-k8s-manifest-2-4-3"}, "spec": {"version": "2.4.3", "charts": [{"name": "charts/f5-lifecycle-operator", "version": "v2.30.0-0.11.8"}, {"name": "charts/f5ingress", "version": "v15.1020.0"}], "images": [{"name": "images/f5-tmm", "version": "15.1020.0"}]}}],
            "routingconfig": [{"apiVersion": "routing.f5.com/v1", "kind": "RoutingConfig", "metadata": {"name": "bgp-1", "namespace": "f5-bnk"}, "spec": {}}],
        },
        "classified_pods": {
            "flo": [{"name": "flo-0", "namespace": "f5-utils", "phase": "Running", "containers": [{"name": "flo", "ready": True, "state": "running"}]}],
            "controller": [{"name": "f5-cne-controller-0", "namespace": "f5-bnk", "phase": "Running", "env": {}, "containers": [{"name": "controller", "ready": True, "state": "running"}]}],
            "tmm": [{"name": "f5-tmm-0", "namespace": "f5-bnk", "phase": "Running", "env": {}, "containers": [{"name": "f5-tmm", "ready": True, "state": "running"}]}],
            "analyzer": [],
            "crd_installer": [],
        },
        "nodes": {},
    }
    empty_payload = {"resources": {}, "classified_pods": {"flo": [], "controller": [], "tmm": []}, "nodes": {}}
    sec_cache = {
        f"reachability:state:cluster:{cl.id}": {"state": "reachable"},
        f"reachability:state:cluster:{cl_empty.id}": {"state": "reachable"},
        f"bnk:data:{cl.id}:all:True": bnk_payload,
        f"bnk:data:{cl_empty.id}:all:True": empty_payload,
    }

    with (
        patch("routes.security.cache.get", side_effect=lambda k: sec_cache.get(k)),
        patch("routes.security.cache.set", side_effect=lambda k, v, ttl_seconds=300: sec_cache.__setitem__(k, v) or True),
        patch("services.llm_observability_service.LlmObservabilityService.logs", return_value={"available": False}),
        patch("routes.k8s.f5bnk.fetch_all_bnk_data", return_value=bnk_payload),
        patch("routes.k8s.f5bnk.fetch_canvas_extras", return_value={}),
    ):
        p_resp = client.get(f"/api/security/posture?cluster_id={cl.id}", headers=_hdr(admin))
        assert p_resp.status_code == 200
        p_body = p_resp.json()
        cl_posture = p_body["clusters"][0]
        assert cl_posture["multus_nads"] == 2
        assert cl_posture["vlans_count"] == 5  # Infra networks+ipams+vrfs (3) + GatewaySettings ingress network+ipam refs (2)
        assert cl_posture["egress_snat_count"] == 4  # EgressGateway (1) + Infra egressDefaults (1) + GS egressConfigs+sourceNATPools (2)
        gr_by_name = {g["name"]: g for g in p_body["agent_guardrails"]}
        assert gr_by_name["llm-app-pol"]["status"] == "Programmed"
        assert "Gateway/ai-gw:https, Gateway/ai-gw -> AIGatewayProfile/gov-prof" == gr_by_name["llm-app-pol"]["target"]
        assert gr_by_name["gov-prof"]["status"] == "Degraded"
        assert "[auth, failover, promptCache]" in gr_by_name["gov-prof"]["target"]
        assert gr_by_name["zt-sec-pol"]["status"] == "Accepted"
        assert gr_by_name["apm-1"]["status"] == "Pending"
        assert all(g["status"] != "Active" for g in p_body["agent_guardrails"])

        empty_resp = client.get(f"/api/security/posture?cluster_id={cl_empty.id}", headers=_hdr(admin)).json()
        assert empty_resp["agent_guardrails"] == [] and empty_resp["summary"]["active_guardrails_count"] == 0

        h_resp = client.get(f"/api/k8s/clusters/{cl.id}/f5bnk/health", headers=_hdr(admin))
        assert h_resp.status_code == 200
        h_body = h_resp.json()
        assert h_body["networking"]["severity"] == "critical"  # GatewaySettings Programmed=False (0/1 healthy)
        assert h_body["networking"]["snatPools"] == 1
        assert h_body["networkingDetails"]["vrfs"] == 1 and h_body["networkingDetails"]["vxlans"] == 1
        assert h_body["networkingDetails"]["egressConfigs"] == 1
        assert h_body["cneManifest"]["version"] == "2.4.3" and h_body["cneManifest"]["chartsCount"] == 2
        diag_codes = {d["code"] for d in h_body["diagnostics"]}
        assert {"missing_use_gateway_settings", "missing_tmm_k8s_routes"} <= diag_codes

        # TMM_K8S_ROUTES configured as a CIDR list must NOT emit missing_tmm_k8s_routes
        bnk_payload["classified_pods"]["tmm"][0]["env"] = {"TMM_K8S_ROUTES": "172.20.0.0/16,10.0.11.0/24"}
        cidr_diag = {d["code"] for d in client.get(f"/api/k8s/clusters/{cl.id}/f5bnk/health?force=true", headers=_hdr(admin)).json()["diagnostics"]}
        assert "missing_tmm_k8s_routes" not in cidr_diag

        c_resp = client.get(f"/api/k8s/clusters/{cl.id}/f5bnk/canvas", headers=_hdr(admin))
        assert c_resp.status_code == 200
        edges = {(e["source"].split("|")[2], e["target"].split("|")[2], e["status"]) for e in c_resp.json()["edges"]}
        assert ("AppPolicy", "AIGatewayProfile", "valid") in edges
        assert ("AIGatewayProfile", "AITenant", "valid") in edges
        assert ("AIModel", "AIProvider", "valid") in edges
        assert ("AIGateway", "Gateway", "valid") in edges
        assert ("SecPolicy", "F5BigAccessProfile", "valid") in edges
        assert ("F5BigAccessJwtConfig", "F5BigOauthJwkConfig", "valid") in edges
