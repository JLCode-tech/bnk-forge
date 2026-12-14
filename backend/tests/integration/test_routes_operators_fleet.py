"""
Integration tests for operator fleet routes — /api/operators/fleet-health and /api/operators/fleet/compare.

Covers: fleet health aggregation (D3 kubeconfig-based), fleet comparison, RBAC enforcement.
Uses FastAPI TestClient with real SQLite DB. BNK data services are mocked.
"""

from unittest.mock import MagicMock, patch

import pytest

from models.kubernetes import KubernetesCluster


def _make_cluster(db, **overrides):
    """Create a KubernetesCluster record in the test DB."""
    cluster = KubernetesCluster(
        name=overrides.get("name", "test-cluster"),
        kubeconfig_encrypted=overrides.get("kubeconfig_encrypted", b"fake-encrypted"),
        context=overrides.get("context", "default"),
        version=overrides.get("version", "v1.28.0"),
    )
    if "project_id" in overrides:
        cluster.project_id = overrides["project_id"]
    db.add(cluster)
    db.commit()
    db.refresh(cluster)
    return cluster


class TestFleetHealth:
    """GET /api/operators/fleet-health — D3 kubeconfig-based."""

    @patch("routes.operators.fleet._query_cluster_health")
    def test_fleet_health(
        self,
        mock_query_health,
        client,
        viewer_headers,
        all_test_users,
        db,
    ):
        """Viewer can retrieve fleet health summary."""
        cluster = _make_cluster(db, name="prod-cluster", version="v1.28.0")

        mock_query_health.return_value = {
            "status": "healthy",
            "bnk_severity": "healthy",
            "effective_connectivity_status": "connected",
            "reachable": True,
            "bnk_version": "1.8.0",
            "route_count": 10,
            "tmm_count": 2,
            "gateway_count": 2,
            "uptime_seconds": 3600,
            "health_summary": {"healthy": 4, "warning": 0, "critical": 0},
        }

        response = client.get("/api/operators/fleet-health", headers=viewer_headers)
        assert response.status_code == 200

        data = response.json()
        assert data["total_clusters"] == 1
        assert data["healthy"] == 1
        assert len(data["operators"]) == 1
        assert data["operators"][0]["cluster_name"] == "prod-cluster"
        assert data["operators"][0]["bnk_version"] == "1.8.0"
        assert data["operators"][0]["connectivity_mode"] == "kubeconfig"
        assert data["operators"][0]["effective_connectivity_status"] == "connected"
        assert data["operators"][0]["bnk_severity"] == "healthy"
        assert data["unknown"] == 0
        assert data["operators"][0]["detected_platform_profile"] in {
            "generic_onprem",
            "eks",
            "aks",
            "gke",
            "ocp",
            "unknown",
        }
        assert "platform_context" in data
        assert "mixed_platform_profiles" in data["platform_context"]

    def test_fleet_health_no_clusters(self, client, viewer_headers, all_test_users):
        """Fleet health with no clusters returns empty response."""
        response = client.get("/api/operators/fleet-health", headers=viewer_headers)
        assert response.status_code == 200

        data = response.json()
        assert data["total_clusters"] == 0
        assert data["operators"] == []
        assert data["platform_context"]["mixed_platform_profiles"] is False

    @patch("routes.operators.fleet._query_cluster_health")
    def test_fleet_health_tracks_unknown_bnk_severity_without_marking_offline(
        self,
        mock_query_health,
        client,
        viewer_headers,
        all_test_users,
        db,
    ):
        """Reachable clusters with unknown BNK severity stay connected, not offline."""
        _make_cluster(db, name="reachable-no-bnk")
        mock_query_health.return_value = {
            "status": "unknown",
            "bnk_severity": "unknown",
            "effective_connectivity_status": "connected",
            "reachable": True,
            "bnk_version": None,
            "route_count": 0,
            "tmm_count": 0,
            "gateway_count": 0,
            "uptime_seconds": 0,
            "health_summary": {"healthy": 0, "warning": 0, "critical": 0},
            "health_issues": [],
        }

        response = client.get("/api/operators/fleet-health", headers=viewer_headers)
        assert response.status_code == 200
        data = response.json()

        assert data["offline"] == 0
        assert data["unknown"] == 1
        assert data["operators"][0]["effective_connectivity_status"] == "connected"

    @patch("routes.operators.fleet.KubernetesService")
    @patch("routes.operators.fleet._probe_tcp")
    def test_query_cluster_health_skips_tcp_precheck_for_aws_cluster(
        self,
        mock_probe_tcp,
        mock_k8s_service,
        db,
    ):
        """AWS clusters should rely on kubeconfig API check, not raw TCP probe."""
        cluster = _make_cluster(
            db,
            name="aws-cluster",
            context="aws-cluster",
        )
        cluster.cloud_provider = "aws"
        cluster.api_server = "https://example.eks.amazonaws.com"
        cluster.ssh_tunnel_enabled = False
        db.commit()

        svc = MagicMock()
        mock_k8s_service.return_value = svc
        svc.test_connection.return_value = {
            "success": True,
            "message": "Connection successful",
        }

        with (
            patch("routes.operators.fleet._cluster_has_bnk_api_groups", return_value=False),
            patch("routes.operators.fleet._cluster_has_dpf_api_groups", return_value=False),
        ):
            from routes.operators.fleet import _query_cluster_health

            result = _query_cluster_health(cluster, db)

        mock_probe_tcp.assert_not_called()
        svc.test_connection.assert_called_once_with(cluster.id)
        assert result["effective_connectivity_status"] == "connected"
        assert result["status"] == "warning"

    @patch("routes.operators.fleet.KubernetesService")
    @patch("routes.operators.fleet._probe_tcp")
    def test_query_cluster_health_short_circuits_on_test_connection_failure(
        self,
        mock_probe_tcp,
        mock_k8s_service,
        db,
    ):
        """Unreachable cluster should short-circuit immediately without querying API groups or BNK data."""
        cluster = _make_cluster(
            db,
            name="failing-cluster",
            context="failing-cluster",
        )
        cluster.cloud_provider = "aws"
        cluster.api_server = "https://example.eks.amazonaws.com"
        cluster.ssh_tunnel_enabled = False
        db.commit()

        svc = MagicMock()
        mock_k8s_service.return_value = svc
        svc.test_connection.return_value = {
            "success": False,
            "message": "Connection refused",
        }

        with (
            patch("routes.operators.fleet._cluster_has_bnk_api_groups") as mock_bnk_groups,
            patch("routes.operators.fleet._cluster_has_dpf_api_groups") as mock_dpf_groups,
            patch("routes.operators.fleet.fetch_all_bnk_data") as mock_fetch_bnk,
        ):
            from routes.operators.fleet import _query_cluster_health

            result = _query_cluster_health(cluster, db)

        mock_probe_tcp.assert_not_called()
        svc.test_connection.assert_called_once_with(cluster.id)
        mock_bnk_groups.assert_not_called()
        mock_dpf_groups.assert_not_called()
        mock_fetch_bnk.assert_not_called()
        assert result["effective_connectivity_status"] == "unreachable"
        assert result["status"] == "offline"
        assert result["reachable"] is False

    @patch("routes.operators.fleet.as_completed")
    @patch("routes.operators.fleet._query_cluster_health")
    def test_fleet_health_caches_partial_timeout_with_short_ttl(
        self,
        mock_query_health,
        mock_as_completed,
        client,
        viewer_headers,
        all_test_users,
        db,
    ):
        """Partial-timeout responses are SWR-cached with a short 30s soft TTL."""
        from routes.operators import fleet as fleet_mod

        _make_cluster(db, name="slow-cluster")
        mock_as_completed.side_effect = TimeoutError("timed out")
        fleet_mod._fleet_health_cache.clear()

        with (
            patch("core.cache.cache.get", return_value=None),
            patch("core.cache.cache.set_swr", return_value=True) as mock_set_swr,
        ):
            response = client.get("/api/operators/fleet-health", headers=viewer_headers)

        assert response.status_code == 200
        data = response.json()
        assert data["offline"] == 1
        assert data["operators"][0]["status"] == "offline"
        mock_set_swr.assert_called_once()
        assert mock_set_swr.call_args.kwargs["soft_ttl"] == 30


class TestFleetCompare:
    """POST /api/operators/fleet/compare."""

    def test_fleet_compare_via_clusters_returns_cluster_config_shape(
        self,
        client,
        operator_headers,
        all_test_users,
        db,
    ):
        """Operator can compare two clusters directly and get cluster-config response shape."""
        from models.kubernetes import KubernetesCluster

        cluster_a = KubernetesCluster(name="mgx1", context="mgx1", kubeconfig_encrypted="fake-encrypted")
        cluster_b = KubernetesCluster(name="mgx3", context="mgx3", kubeconfig_encrypted="fake-encrypted")
        db.add_all([cluster_a, cluster_b])
        db.commit()

        with (
            patch("services.config_export_service.export_cluster_config") as mock_export,
            patch("services.config_export_service.diff_configs") as mock_diff,
        ):
            mock_export.side_effect = [
                {"bnk_forge_export": {"cluster": {"name": "mgx1"}}, "resources": {}, "module_config": {}},
                {"bnk_forge_export": {"cluster": {"name": "mgx3"}}, "resources": {}, "module_config": {}},
            ]
            mock_diff.return_value = {
                "summary": "1 difference(s) between 'mgx1' and 'mgx3'",
                "total_diffs": 1,
                "cluster_a": "mgx1",
                "cluster_b": "mgx3",
                "resources": {
                    "only_in_a": ["Gateway/default/gw-a"],
                    "only_in_b": [],
                    "changed": [],
                },
                "modules": {
                    "only_in_a": [],
                    "only_in_b": [],
                    "changed": [],
                },
            }

            response = client.post(
                "/api/operators/fleet/compare",
                json={"operator_a_id": cluster_a.id, "operator_b_id": cluster_b.id},
                headers=operator_headers,
            )

        assert response.status_code == 200
        data = response.json()
        assert data["comparison_mode"] == "cluster_config"
        assert data["operator_a"] == "mgx1"
        assert data["operator_b"] == "mgx3"
        assert "platform_context" in data
        assert data["platform_context"]["mixed_platform_profiles"] is False
        assert data["resources"]["only_in_a"] == [
            {"kind": "Gateway", "namespace": "default", "name": "gw-a"},
        ]

    def test_fleet_compare_via_operators(
        self,
        client,
        operator_headers,
        all_test_users,
        db,
    ):
        """Operator can compare two operators' configurations (health-report fallback)."""
        from models import ConnectedOperator

        # Create two operator records in DB
        op_a = ConnectedOperator(
            operator_id="op-a-uuid",
            cluster_name="cluster-a",
            status="connected",
            last_health_report={
                "bnk": {"installed": True, "bnk_version": "1.8.0", "tmm_total": 2},
            },
        )
        op_b = ConnectedOperator(
            operator_id="op-b-uuid",
            cluster_name="cluster-b",
            status="connected",
            last_health_report={
                "bnk": {"installed": True, "bnk_version": "1.9.0", "tmm_total": 3},
            },
        )
        db.add_all([op_a, op_b])
        db.commit()

        response = client.post(
            "/api/operators/fleet/compare",
            json={"operator_a_id": op_a.id, "operator_b_id": op_b.id},
            headers=operator_headers,
        )
        assert response.status_code == 200

        data = response.json()
        assert data == {
            "operator_a": "cluster-a",
            "operator_b": "cluster-b",
            "comparison_mode": "health_report",
            "total_diffs": data["total_diffs"],
            "summary": data["summary"],
            "differences": data["differences"],
            "platform_context": None,
        }
        assert data["operator_a"] == "cluster-a"
        assert data["operator_b"] == "cluster-b"
        assert data["comparison_mode"] == "health_report"
        assert data["total_diffs"] > 0
        assert isinstance(data["differences"], list)


class TestFleetRBAC:
    """RBAC enforcement for fleet endpoints."""

    def test_viewer_compare_enforces_cluster_read_access(
        self, client, viewer_headers, all_test_users, make_project, make_k8s_cluster
    ):
        """Viewer can compare readable clusters, and gets 403 on another user's private cluster."""
        op = all_test_users["operator"]
        priv_proj = make_project(name="priv-fleet", user_id=op.id, visibility="private")
        priv_cluster = make_k8s_cluster(project=priv_proj, name="priv-c")
        pub_cluster = make_k8s_cluster(name="pub-c")
        assert client.post(
            "/api/operators/fleet/compare",
            json={"operator_a_id": priv_cluster.id, "operator_b_id": pub_cluster.id},
            headers=viewer_headers,
        ).status_code == 403
        assert client.post(
            "/api/operators/fleet/compare",
            json={"operator_a_id": 9991, "operator_b_id": 9992},
            headers=viewer_headers,
        ).status_code == 200

    def test_unauthenticated_fleet_health(self, client):
        """Unauthenticated request to fleet health returns 401."""
        response = client.get("/api/operators/fleet-health")
        assert response.status_code == 401


def test_bnk_24_gateway_group_counts_as_bnk():
    """A cluster serving only the BNK 2.4 gateway.k8s.f5.com group still gets the BNK fetch."""
    from routes.operators import fleet

    with patch.object(fleet, "_cluster_api_groups", return_value=frozenset({"gateway.k8s.f5.com"})):
        assert fleet._cluster_has_bnk_api_groups(MagicMock(), MagicMock()) is True


def test_derive_status_from_health_partial_returns_warning():
    from routes.operators import fleet

    health = {"overall": "unknown", "partial": True}
    assert fleet._derive_status_from_health(health) == "warning"


def test_extract_health_metrics_partial_surfaces_informative_message():
    from routes.operators import fleet

    health = {"overall": "unknown", "partial": True, "counts": {}}
    data = {"partial": True}
    res = fleet._extract_health_metrics(health, data)
    assert any("timed out or was incomplete" in issue["message"] for issue in res["health_issues"])
