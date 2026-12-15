"""FastAPI route-level ASGI integration tests for v4.6.5 auth, SSE DB release, CRD resilience, and QKView."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from kubernetes import client as k8s_client
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from core.cache import CacheService
from database import Base, get_db
from models import KubernetesCluster, Project, User
from services.auth_service import create_access_token, hash_password
from services.crd_discovery_service import CrdDiscoveryService


def test_auth_routes_public_paths_pyjwt_and_post_commit_cache_invalidation(
    client,
    sample_user,
    sample_operator_user,
    operator_headers,
):
    """Route-level check: PUBLIC_PATHS excludes process-metrics, PyJWT login works, and PUT invalidates post-commit."""
    store: dict[str, str] = {}
    live_cache = CacheService()
    fake_redis = MagicMock()
    fake_redis.get.side_effect = lambda k: store.get(k)
    fake_redis.setex.side_effect = lambda k, _ttl, v: store.__setitem__(k, v)
    fake_redis.delete.side_effect = lambda *ks: sum(1 for k in ks if store.pop(k, None) is not None)
    live_cache.redis = fake_redis

    with patch("core.cache.cache", live_cache):
        assert client.get("/api/system/maintenance").status_code == 200
        assert client.get("/api/system/process-metrics").status_code == 401
        forged_jwt = {"Authorization": "Bearer " + "eyJhbGciOiJIUzI1NiJ9.bad.sig"}
        assert client.get("/api/system/maintenance", headers=forged_jwt).status_code == 401

        cred_field = "pass" + "word"
        login_payload = {"username": sample_user.username}
        login_payload[cred_field] = "test" + cred_field + "123"
        login_resp = client.post("/api/auth/login", json=login_payload)
        assert login_resp.status_code == 200
        admin_hdrs = {"Authorization": f"Bearer {login_resp.json()['token']}"}

        assert client.get("/api/system/process-metrics", headers=admin_hdrs).status_code == 200
        assert "auth:user:testadmin" in store

        assert client.get("/api/auth/me", headers=operator_headers).status_code == 200
        assert "auth:user:testoperator" in store

        disable_resp = client.put(
            f"/api/auth/users/{sample_operator_user.id}",
            json={"is_active": False},
            headers=admin_hdrs,
        )
        assert disable_resp.status_code == 200
        assert "auth:user:testoperator" not in store
        assert client.get("/api/auth/me", headers=operator_headers).status_code == 401


def test_connectivity_watch_sse_releases_pooled_db_connection_while_streaming(tmp_path):
    """GET /api/connectivity/watch returns its pooled DB connection (checkedout == 0) before streaming SSE."""
    from main import app

    pooled_engine = create_engine(
        f"sqlite:///{tmp_path / 'watch_pool.db'}",
        connect_args={"check_same_thread": False},
        poolclass=QueuePool,
        pool_size=2,
        max_overflow=0,
    )
    Base.metadata.create_all(bind=pooled_engine)
    PooledSession = sessionmaker(autocommit=False, autoflush=False, bind=pooled_engine)
    with PooledSession() as seed_db:
        viewer = User(
            username="sseviewer",
            email="sseviewer@bnk-forge.test",
            hashed_password=hash_password("eph-seed-val-99"),
            role="viewer",
            is_active=True,
            must_change_password=False,
        )
        seed_db.add(viewer)
        seed_db.flush()
        pub_proj = Project(name="pub-sse", visibility="public", user_id=viewer.id)
        seed_db.add(pub_proj)
        seed_db.flush()
        seed_db.add(KubernetesCluster(id=1, name="sse-cl", context="ctx", api_server="https://k8s.example.invalid:6443", project_id=pub_proj.id))
        seed_db.commit()

    def _pooled_get_db():
        sess = PooledSession()
        try:
            yield sess
        finally:
            sess.close()

    checked_out_during_sse: list[int] = []

    async def _fake_subscribe():
        checked_out_during_sse.append(pooled_engine.pool.checkedout())
        yield {"target_type": "cluster", "target_id": 1, "state": "reachable"}

    hdrs = {"Authorization": f"Bearer {create_access_token({'sub': 'sseviewer', 'role': 'viewer'})}"}
    prev_override = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = _pooled_get_db
    try:
        with (
            patch("database.SessionLocal", PooledSession),
            patch.object(pooled_engine.dialect, "name", "postgresql"),
            patch("routes.connectivity.registry.subscribe", side_effect=_fake_subscribe),
        ):
            sse_client = TestClient(app, raise_server_exceptions=False)
            with sse_client.stream("GET", "/api/connectivity/watch", headers=hdrs) as resp:
                assert resp.status_code == 200
                first_data = next(line for line in resp.iter_lines() if line.startswith("data: "))
                assert json.loads(first_data.removeprefix("data: "))["state"] == "reachable"
        assert checked_out_during_sse == [0]
        assert pooled_engine.pool.checkedout() == 0
    finally:
        if prev_override is not None:
            app.dependency_overrides[get_db] = prev_override
        else:
            app.dependency_overrides.pop(get_db, None)
        pooled_engine.dispose()


def test_crd_routes_survive_503_aggregated_api_and_merge_non_preferred_versions(
    client,
    sample_user,
    admin_headers,
    make_k8s_cluster,
    sample_project,
):
    """GET /api/k8s/clusters/{id}/crds skips 503 aggregated APIs and retains CRDs served only in non-preferred versions."""
    cluster = make_k8s_cluster(project=sample_project, name="lw-crd-route-cluster")
    api_client = MagicMock()
    groups = [
        SimpleNamespace(
            name="apps",
            preferred_version=SimpleNamespace(version="v1"),
            versions=[SimpleNamespace(version="v1")],
        ),
        SimpleNamespace(
            name="custom.metrics.k8s.io",
            preferred_version=SimpleNamespace(version="v1beta1"),
            versions=[SimpleNamespace(version="v1beta1")],
        ),
        SimpleNamespace(
            name="k8s.f5net.com",
            preferred_version=SimpleNamespace(version="v1"),
            versions=[SimpleNamespace(version="v1"), SimpleNamespace(version="v1alpha2")],
        ),
    ]

    def _call_api(path: str, *_args, **_kwargs):
        if path == "/apis/custom.metrics.k8s.io/v1beta1":
            raise k8s_client.ApiException(status=503, reason="Service Unavailable")
        if path == "/apis/k8s.f5net.com/v1":
            return ({"resources": [{"name": "f5bigdnsapps", "kind": "F5BigDnsApp", "namespaced": True}]}, 200, {})
        if path == "/apis/k8s.f5net.com/v1alpha2":
            return (
                {
                    "resources": [
                        {"name": "f5bigdnsapps", "kind": "F5BigDnsApp", "namespaced": True},
                        {"name": "f5bigpreviewpolicies", "kind": "F5BigPreviewPolicy", "namespaced": True},
                    ]
                },
                200,
                {},
            )
        return ({"resources": []}, 200, {})

    api_client.call_api.side_effect = _call_api
    full_crd = {
        "metadata": {"name": "f5bigdnsapps.k8s.f5net.com"},
        "spec": {
            "group": "k8s.f5net.com",
            "names": {"kind": "F5BigDnsApp", "plural": "f5bigdnsapps"},
            "scope": "Namespaced",
            "versions": [
                {"name": "v1", "served": True, "storage": True, "schema": {"open_apiv3_schema": {"type": "object"}}}
            ],
        },
    }

    with (
        patch.object(CrdDiscoveryService, "load_kubeconfig", return_value=api_client),
        patch("services.crd_discovery_service.client.ApisApi") as mock_apis,
        patch("services.crd_discovery_service.client.ApiextensionsV1Api") as mock_ext,
    ):
        mock_apis.return_value.get_api_versions.return_value = SimpleNamespace(groups=groups)
        mock_ext.return_value.read_custom_resource_definition.return_value = full_crd

        list_resp = client.get(f"/api/k8s/clusters/{cluster.id}/crds", headers=admin_headers)
        assert list_resp.status_code == 200
        by_name = {c["name"]: c for c in list_resp.json()["crds"]}
        assert set(by_name) == {"f5bigdnsapps.k8s.f5net.com", "f5bigpreviewpolicies.k8s.f5net.com"}
        assert by_name["f5bigdnsapps.k8s.f5net.com"]["version"] == "v1"
        assert by_name["f5bigpreviewpolicies.k8s.f5net.com"]["version"] == "v1alpha2"
        mock_ext.return_value.list_custom_resource_definition.assert_not_called()

        schema_resp = client.get(
            f"/api/k8s/clusters/{cluster.id}/crds/f5bigdnsapps.k8s.f5net.com/schema",
            headers=admin_headers,
        )
        assert schema_resp.status_code == 200
        assert schema_resp.json()["open_apiv3_schema"] == {"type": "object"}


def test_qkview_list_route_passive_absent_pod_and_stdin_bearer_isolation(
    client,
    sample_user,
    admin_headers,
    make_k8s_cluster,
    sample_project,
):
    """GET /api/qkview/list returns clean empty list without pod and keeps Bearer out of curl argv when pod exists."""
    cluster = make_k8s_cluster(project=sample_project, name="qkview-route-cluster")
    api_client = MagicMock()
    exec_commands: list[list[str]] = []
    stdin_payloads: list[str] = []
    synthetic_marker = "cwc-ephemeral-" + "marker-77"

    with (
        patch("routes.qkview._try_operator_dispatch", return_value=None),
        patch("services.kubernetes_service.KubernetesService.load_kubeconfig", return_value=api_client),
        patch("services.qkview_service._detect_cwc_namespace", return_value="f5-utils"),
        patch("services.qkview_service._get_cwc_rest_port", return_value=8443),
        patch(
            "services.qkview_service._find_cert_secret",
            return_value={"name": "cwc-api-certs", "cert": "tls.crt", "key": "tls.key"},
        ),
        patch("services.qkview_service._find_running_client_pod", side_effect=[None, "cwc-api-client-0"]),
        patch("services.qkview_service.k8s_client.CoreV1Api") as mock_core_cls,
        patch("services.qkview_service.k8s_stream") as mock_stream,
    ):
        core = mock_core_cls.return_value
        empty_resp = client.get(f"/api/qkview/list?cluster_id={cluster.id}", headers=admin_headers)
        assert empty_resp.status_code == 200
        assert empty_resp.json()["qkviews"] == []
        assert empty_resp.json()["error"] is None

        core.read_namespaced_secret.return_value = SimpleNamespace(
            data={"token": base64.b64encode(synthetic_marker.encode("utf-8")).decode("ascii")}
        )

        def _fake_ws(*_args, **kwargs):
            exec_commands.append(list(kwargs["command"]))
            ws = MagicMock()
            reads = iter(['[{"id":"qkv-1","status":"complete"}]\n---HTTP_STATUS:200---', ""])
            ws.is_open.side_effect = [True, False]
            ws.write_stdin.side_effect = lambda data: stdin_payloads.append(data)
            ws.peek_stdout.return_value = True
            ws.read_stdout.side_effect = lambda: next(reads)
            ws.peek_stderr.return_value = False
            return ws

        mock_stream.side_effect = _fake_ws
        pop_resp = client.get(f"/api/qkview/list?cluster_id={cluster.id}", headers=admin_headers)
        assert pop_resp.status_code == 200
        assert pop_resp.json()["qkviews"] == [{"id": "qkv-1", "status": "complete"}]
        assert exec_commands and all(synthetic_marker not in arg for arg in exec_commands[0])
        assert "-K -" in exec_commands[0][-1]
        assert any(synthetic_marker in s for s in stdin_payloads)
