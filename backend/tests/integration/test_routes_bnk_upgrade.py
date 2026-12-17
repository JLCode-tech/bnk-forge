"""
Integration tests for BNK upgrade routes — /api/k8s/clusters/{id}/bnk/upgrade/*.

Covers: available versions, current version, create plan, execute, rollback,
        cancel, history, detail, RBAC enforcement.
Uses FastAPI TestClient with real SQLite DB. BnkUpgradeService + Celery tasks mocked.
"""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from models import BnkUpgrade


def _make_upgrade(db, cluster, **overrides):
    """Helper to create a BnkUpgrade record directly in the DB."""
    defaults = {
        "cluster_id": cluster.id,
        "project_id": None,
        "from_version": "1.6.0",
        "to_version": "1.7.0",
        "status": "ready",
        "pre_check_passed": True,
        "pre_checks": [{"name": "health", "status": "pass"}],
        "plan": [{"step": 1, "action": "backup", "label": "Backup config"}],
        "total_steps": 3,
        "current_step": 0,
        "rollback_available": False,
        "triggered_by": "testadmin",
    }
    defaults.update(overrides)
    upgrade = BnkUpgrade(**defaults)
    db.add(upgrade)
    db.commit()
    db.refresh(upgrade)
    return upgrade


class TestGetAvailableVersions:
    """GET /api/k8s/clusters/{cluster_id}/bnk/upgrade/versions."""

    @patch("services.bnk_upgrade_service.BnkUpgradeService")
    def test_get_versions(
        self, mock_svc_cls, client, viewer_headers, all_test_users,
        sample_project, make_k8s_cluster,
    ):
        """Viewer can list available BNK versions for a cluster."""
        cluster = make_k8s_cluster(project=sample_project, name="ver-cluster")

        mock_svc = MagicMock()
        mock_svc.get_available_versions.return_value = (
            [
                {"version": "1.7.0", "label": "BNK 1.7.0"},
                {"version": "1.8.0", "label": "BNK 1.8.0"},
            ],
            None,
        )
        mock_svc.get_cluster_bnk_version.return_value = {"flo_version": "1.6.0"}
        mock_svc_cls.return_value = mock_svc

        response = client.get(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/versions",
            headers=viewer_headers,
        )
        assert response.status_code == 200

        data = response.json()
        assert data["current_version"] == "1.6.0"
        assert len(data["available_versions"]) == 2
        assert data["registry_available"] is True


class TestGetCurrentVersion:
    """GET /api/k8s/clusters/{cluster_id}/bnk/upgrade/current."""

    @patch("services.bnk_upgrade_service.BnkUpgradeService")
    def test_get_current_version(
        self, mock_svc_cls, client, viewer_headers, all_test_users,
        sample_project, make_k8s_cluster,
    ):
        """Viewer can get the current BNK version for a cluster."""
        cluster = make_k8s_cluster(project=sample_project, name="cur-ver-cluster")

        mock_svc = MagicMock()
        mock_svc.get_cluster_bnk_version.return_value = {
            "status": "healthy",
            "flo_version": "1.6.0",
            "health": "ok",
        }
        mock_svc_cls.return_value = mock_svc

        response = client.get(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/current",
            headers=viewer_headers,
        )
        assert response.status_code == 200

        data = response.json()
        assert data["flo_version"] == "1.6.0"
        assert data["status"] == "healthy"


class TestCreateUpgradePlan:
    """POST /api/k8s/clusters/{cluster_id}/bnk/upgrade/plan."""

    @patch("services.bnk_upgrade_service.BnkUpgradeService")
    def test_create_plan(
        self, mock_svc_cls, client, operator_headers, all_test_users,
        sample_project, make_k8s_cluster, db,
    ):
        """Operator can create an upgrade plan."""
        cluster = make_k8s_cluster(project=sample_project, name="plan-cluster")

        mock_upgrade = MagicMock()
        mock_upgrade.id = 1
        mock_upgrade.cluster_id = cluster.id
        mock_upgrade.project_id = None
        mock_upgrade.from_version = "1.6.0"
        mock_upgrade.to_version = "1.7.0"
        mock_upgrade.status = "ready"
        mock_upgrade.pre_check_passed = True
        mock_upgrade.pre_checks = [{"name": "health", "status": "pass"}]
        mock_upgrade.plan = [{"step": 1, "action": "backup"}]
        mock_upgrade.total_steps = 3
        mock_upgrade.current_step = 0
        mock_upgrade.step_results = []
        mock_upgrade.pre_health = None
        mock_upgrade.post_health = None
        mock_upgrade.health_gate_passed = None
        mock_upgrade.rollback_available = False
        mock_upgrade.error_message = None
        mock_upgrade.error_step = None
        mock_upgrade.triggered_by = "testoperator"
        mock_upgrade.approved_by = None
        mock_upgrade.started_at = None
        mock_upgrade.completed_at = None
        mock_upgrade.duration_seconds = None
        mock_upgrade.celery_task_id = None
        mock_upgrade.created_at = datetime.now(UTC)

        mock_svc = MagicMock()
        mock_svc.create_upgrade.return_value = mock_upgrade
        mock_svc_cls.return_value = mock_svc

        response = client.post(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/plan",
            json={"target_version": "1.7.0"},
            headers=operator_headers,
        )
        assert response.status_code == 200

        data = response.json()
        assert data["to_version"] == "1.7.0"
        assert data["status"] == "ready"
        assert data["pre_check_passed"] is True

    def test_viewer_cannot_create_plan(
        self, client, viewer_headers, all_test_users,
        sample_project, make_k8s_cluster,
    ):
        """Viewer cannot create an upgrade plan — returns 403."""
        cluster = make_k8s_cluster(project=sample_project, name="viewer-plan-cluster")

        response = client.post(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/plan",
            json={"target_version": "1.7.0"},
            headers=viewer_headers,
        )
        assert response.status_code == 403


class TestExecuteUpgrade:
    """POST /api/k8s/clusters/{cluster_id}/bnk/upgrade/{upgrade_id}/execute."""

    @patch("tasks.bnk_upgrade_tasks.execute_upgrade_task")
    def test_execute_ready_upgrade(
        self, mock_task, client, operator_headers, all_test_users,
        sample_project, make_k8s_cluster, db,
    ):
        """Operator can execute a ready upgrade plan."""
        cluster = make_k8s_cluster(project=sample_project, name="exec-cluster")
        upgrade = _make_upgrade(db, cluster, status="ready")

        mock_task.delay.return_value = MagicMock(id="celery-task-abc")

        response = client.post(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/{upgrade.id}/execute",
            headers=operator_headers,
        )
        assert response.status_code == 200

        data = response.json()
        assert data["status"] == "in_progress"
        assert data["celery_task_id"] == "celery-task-abc"
        mock_task.delay.assert_called_once_with(upgrade.id)

    @patch("tasks.bnk_upgrade_tasks.execute_upgrade_task")
    def test_execute_non_ready_upgrade_rejected(
        self, mock_task, client, operator_headers, all_test_users,
        sample_project, make_k8s_cluster, db,
    ):
        """Cannot execute an upgrade that isn't in 'ready' status — returns 400."""
        cluster = make_k8s_cluster(project=sample_project, name="exec-fail-cluster")
        upgrade = _make_upgrade(db, cluster, status="planning")

        response = client.post(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/{upgrade.id}/execute",
            headers=operator_headers,
        )
        assert response.status_code == 400


class TestRollbackUpgrade:
    """POST /api/k8s/clusters/{cluster_id}/bnk/upgrade/{upgrade_id}/rollback."""

    @patch("tasks.bnk_upgrade_tasks.rollback_upgrade_task")
    def test_rollback_failed_upgrade(
        self, mock_task, client, operator_headers, all_test_users,
        sample_project, make_k8s_cluster, db,
    ):
        """Operator can rollback a failed upgrade."""
        cluster = make_k8s_cluster(project=sample_project, name="rollback-cluster")
        upgrade = _make_upgrade(
            db, cluster, status="failed", rollback_available=True,
        )

        mock_task.delay.return_value = MagicMock(id="celery-rollback-abc")

        response = client.post(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/{upgrade.id}/rollback",
            headers=operator_headers,
        )
        assert response.status_code == 200

        data = response.json()
        assert data["status"] == "rolling_back"
        mock_task.delay.assert_called_once_with(upgrade.id)

    @patch("tasks.bnk_upgrade_tasks.rollback_upgrade_task")
    def test_rollback_without_availability_rejected(
        self, mock_task, client, operator_headers, all_test_users,
        sample_project, make_k8s_cluster, db,
    ):
        """Cannot rollback if rollback_available is False — returns 400."""
        cluster = make_k8s_cluster(project=sample_project, name="no-rb-cluster")
        upgrade = _make_upgrade(
            db, cluster, status="failed", rollback_available=False,
        )

        response = client.post(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/{upgrade.id}/rollback",
            headers=operator_headers,
        )
        assert response.status_code == 400


class TestCancelUpgrade:
    """POST /api/k8s/clusters/{cluster_id}/bnk/upgrade/{upgrade_id}/cancel."""

    @patch("services.bnk_upgrade_service.BnkUpgradeService")
    def test_cancel_upgrade(
        self, mock_svc_cls, client, operator_headers, all_test_users,
        sample_project, make_k8s_cluster, db,
    ):
        """Operator can cancel a pending upgrade."""
        cluster = make_k8s_cluster(project=sample_project, name="cancel-cluster")

        mock_upgrade = MagicMock()
        mock_upgrade.id = 99
        mock_upgrade.cluster_id = cluster.id
        mock_upgrade.project_id = None
        mock_upgrade.from_version = "1.6.0"
        mock_upgrade.to_version = "1.7.0"
        mock_upgrade.status = "cancelled"
        mock_upgrade.pre_check_passed = True
        mock_upgrade.pre_checks = []
        mock_upgrade.plan = []
        mock_upgrade.total_steps = 0
        mock_upgrade.current_step = 0
        mock_upgrade.step_results = []
        mock_upgrade.pre_health = None
        mock_upgrade.post_health = None
        mock_upgrade.health_gate_passed = None
        mock_upgrade.rollback_available = False
        mock_upgrade.error_message = None
        mock_upgrade.error_step = None
        mock_upgrade.triggered_by = "testoperator"
        mock_upgrade.approved_by = None
        mock_upgrade.started_at = None
        mock_upgrade.completed_at = None
        mock_upgrade.duration_seconds = None
        mock_upgrade.celery_task_id = None
        mock_upgrade.created_at = datetime.now(UTC)

        mock_svc = MagicMock()
        mock_svc.cancel_upgrade.return_value = mock_upgrade
        mock_svc_cls.return_value = mock_svc

        response = client.post(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/{99}/cancel",
            headers=operator_headers,
        )
        assert response.status_code == 200

        data = response.json()
        assert data["status"] == "cancelled"


class TestUpgradeHistory:
    """GET /api/k8s/clusters/{cluster_id}/bnk/upgrade/history."""

    @patch("services.bnk_upgrade_service.BnkUpgradeService")
    def test_list_upgrade_history(
        self, mock_svc_cls, client, viewer_headers, all_test_users,
        sample_project, make_k8s_cluster,
    ):
        """Viewer can list upgrade history for a cluster."""
        cluster = make_k8s_cluster(project=sample_project, name="hist-cluster")

        mock_u = MagicMock()
        mock_u.id = 1
        mock_u.cluster_id = cluster.id
        mock_u.project_id = None
        mock_u.from_version = "1.5.0"
        mock_u.to_version = "1.6.0"
        mock_u.status = "completed"
        mock_u.pre_check_passed = True
        mock_u.pre_checks = []
        mock_u.plan = []
        mock_u.total_steps = 3
        mock_u.current_step = 3
        mock_u.step_results = []
        mock_u.pre_health = None
        mock_u.post_health = None
        mock_u.health_gate_passed = True
        mock_u.rollback_available = False
        mock_u.error_message = None
        mock_u.error_step = None
        mock_u.triggered_by = "admin"
        mock_u.approved_by = "admin"
        mock_u.started_at = datetime.now(UTC)
        mock_u.completed_at = datetime.now(UTC)
        mock_u.duration_seconds = 120.5
        mock_u.celery_task_id = "celery-done-123"
        mock_u.created_at = datetime.now(UTC)

        mock_svc = MagicMock()
        mock_svc.list_upgrades.return_value = [mock_u]
        mock_svc_cls.return_value = mock_svc

        response = client.get(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/history",
            headers=viewer_headers,
        )
        assert response.status_code == 200

        data = response.json()
        assert data["total"] == 1
        assert data["upgrades"][0]["status"] == "completed"


class TestGetUpgradeDetail:
    """GET /api/k8s/clusters/{cluster_id}/bnk/upgrade/{upgrade_id}."""

    @patch("services.bnk_upgrade_service.BnkUpgradeService")
    def test_get_upgrade_detail(
        self, mock_svc_cls, client, viewer_headers, all_test_users,
        sample_project, make_k8s_cluster,
    ):
        """Viewer can get upgrade detail."""
        cluster = make_k8s_cluster(project=sample_project, name="detail-cluster")

        mock_u = MagicMock()
        mock_u.id = 5
        mock_u.cluster_id = cluster.id
        mock_u.project_id = None
        mock_u.from_version = "1.6.0"
        mock_u.to_version = "1.7.0"
        mock_u.status = "in_progress"
        mock_u.pre_check_passed = True
        mock_u.pre_checks = []
        mock_u.plan = [{"step": 1, "action": "backup"}]
        mock_u.total_steps = 3
        mock_u.current_step = 1
        mock_u.step_results = [{"step": 1, "status": "done"}]
        mock_u.pre_health = {"status": "ok"}
        mock_u.post_health = None
        mock_u.health_gate_passed = None
        mock_u.rollback_available = True
        mock_u.error_message = None
        mock_u.error_step = None
        mock_u.triggered_by = "admin"
        mock_u.approved_by = "admin"
        mock_u.started_at = datetime.now(UTC)
        mock_u.completed_at = None
        mock_u.duration_seconds = None
        mock_u.celery_task_id = "celery-running-456"
        mock_u.created_at = datetime.now(UTC)

        mock_svc = MagicMock()
        mock_svc.get_upgrade.return_value = mock_u
        mock_svc_cls.return_value = mock_svc

        response = client.get(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/5",
            headers=viewer_headers,
        )
        assert response.status_code == 200

        data = response.json()
        assert data["id"] == 5
        assert data["status"] == "in_progress"
        assert data["rollback_available"] is True

    @patch("services.bnk_upgrade_service.BnkUpgradeService")
    def test_get_upgrade_not_found(
        self, mock_svc_cls, client, viewer_headers, all_test_users,
        sample_project, make_k8s_cluster,
    ):
        """Nonexistent upgrade returns 404."""
        cluster = make_k8s_cluster(project=sample_project, name="nf-cluster")

        mock_svc = MagicMock()
        mock_svc.get_upgrade.return_value = None
        mock_svc_cls.return_value = mock_svc

        response = client.get(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/99999",
            headers=viewer_headers,
        )
        assert response.status_code == 404


class TestBnkUpgradeRBAC:
    """RBAC enforcement for BNK upgrade endpoints."""

    def test_viewer_cannot_execute(
        self, client, viewer_headers, all_test_users,
        sample_project, make_k8s_cluster, db,
    ):
        """Viewer cannot execute an upgrade — returns 403."""
        cluster = make_k8s_cluster(project=sample_project, name="rbac-exec-cluster")

        response = client.post(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/1/execute",
            headers=viewer_headers,
        )
        assert response.status_code == 403

    def test_viewer_cannot_rollback(
        self, client, viewer_headers, all_test_users,
        sample_project, make_k8s_cluster,
    ):
        """Viewer cannot rollback an upgrade — returns 403."""
        cluster = make_k8s_cluster(project=sample_project, name="rbac-rb-cluster")

        response = client.post(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/1/rollback",
            headers=viewer_headers,
        )
        assert response.status_code == 403

    def test_unauthenticated_cannot_list_versions(
        self, client, sample_project, make_k8s_cluster, db,
    ):
        """Unauthenticated request to list versions returns 401."""
        cluster = make_k8s_cluster(project=sample_project, name="unauth-cluster")

        response = client.get(
            f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/versions",
        )
        assert response.status_code == 401


class TestBnk243InClusterUpgradeRouteFlow:
    """Route + service integration guard for BNK 2.4.1 -> 2.4.3 in-cluster FLO upgrade."""

    def test_plan_serialize_execute_and_helm_values_guard(
        self, client, operator_headers, all_test_users, sample_project, make_k8s_cluster, db,
    ):
        import base64
        import gzip
        import json

        from services.bnk_upgrade_service import BnkUpgradeService
        from services.scanner.fetch import _decode_helm_release_secret

        # Double-base64 Helm release secret decode parity with live K8s CoreV1Api
        dbl_b64 = base64.b64encode(
            base64.b64encode(gzip.compress(json.dumps({"chart": {"metadata": {"name": "f5-lifecycle-operator", "version": "2.30.0-0.11.4"}}}).encode()))
        ).decode()
        assert _decode_helm_release_secret(dbl_b64)["chart"]["metadata"]["version"] == "2.30.0-0.11.4"

        cluster = make_k8s_cluster(project=sample_project, name="syd-241-cluster")
        scan_241 = {
            "bnk_install": {
                "status": "installed",
                "health": "healthy",
                "install_shape": "flo",
                "crds": {"has_gateway_24": True, "api_generation": "2.4"},
                "flo": {
                    "version": "2.30.0-0.11.4",
                    "pods": 1,
                    "running": 1,
                    "helm_release": {
                        "name": "flo",
                        "namespace": "f5-cne-core",
                        "chart": "f5-lifecycle-operator-2.30.0-0.11.4",
                        "chart_name": "f5-lifecycle-operator",
                        "chart_version": "2.30.0-0.11.4",
                    },
                },
                "controller": {"pods": 1, "running": 1, "version": "v14.91.12-0.19.4"},
                "tmm": {"pods": 2, "running": 2, "version": "v10.204.15-0.8.20", "containers": {"total_containers": 8, "ready_containers": 8}},
                "cne_instance": {"name": "bnk-instance", "namespace": "f5-cne-system", "manifest_version": "2.4.1", "registry_uri": "repo.f5.com"},
                "vlans": [],
            },
            "cluster_info": {"version": "v1.33.1"},
        }

        with patch("services.bnk_upgrade_service.ClusterScanner.scan", return_value=scan_241):
            resp = client.post(
                f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/plan",
                json={"target_version": "2.30.0-0.11.8"},
                headers=operator_headers,
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ready"
        assert body["from_ga_label"] == "BNK 2.4.1 GA"
        assert body["to_ga_label"] == "BNK 2.4.3 GA"
        assert body["manifest_version"] == "2.4.3"
        assert all(c["status"] == "pass" for c in body["pre_checks"])
        helm_step = next(s for s in body["plan"] if s["action"] == "helm_upgrade")
        assert helm_step["chart"] == "oci://repo.f5.com/charts/f5-lifecycle-operator"
        assert not any(s["action"] == "warn" for s in body["plan"])
        assert [s["phase"] for s in body["plan"]] == [
            "pre_upgrade", "flo_upgrade", "flo_health", "cneinstance_update",
            "crd_migration", "tmm_health", "gatewayclass_update", "post_upgrade",
        ]
        by_phase = {s["phase"]: s for s in body["plan"]}
        assert by_phase["flo_health"]["checks"] == ["flo_pods_ready"]
        assert by_phase["cneinstance_update"]["manifest_version"] == "2.4.3"
        assert by_phase["crd_migration"]["timeout"] == 180
        assert by_phase["tmm_health"]["checks"] == ["controller_pods_ready", "tmm_pods_ready", "tmm_containers_ready"]
        assert by_phase["tmm_health"]["timeout"] == 600
        assert "controller_pods_ready" in by_phase["post_upgrade"]["checks"]
        assert by_phase["post_upgrade"]["timeout"] == 180

        # P0-1 error guard: transient get_values failure must fail hard rather than wiping values with {}
        svc = BnkUpgradeService(db)
        with (
            patch("services.bnk_upgrade_execution_service.HelmService.get_history", return_value=[{"revision": 1}]),
            patch("services.bnk_upgrade_execution_service.HelmService.get_values", side_effect=RuntimeError("api timeout")),
            patch("services.bnk_upgrade_execution_service.ClusterScanner.scan", return_value=scan_241),
        ):
            failed = svc.execute_upgrade(body["id"])
        assert failed.status == "failed"
        assert "api timeout" in (failed.error_message or "")
        assert failed.rollback_info["from_manifest_version"] == "2.4.1"

        # Split FLO upgrade (FLO at v2.30.0-0.11.8, CNEInstance still 2.4.1) + <60s scan cache + DB catalog first
        from tests.integration.test_pkg_c_readiness_licensing_replay import _seed_deployable_release

        _seed_deployable_release(db, manifest_version="2.4.3-3.2900.1-0.0.4", flo_version="v2.30.0-0.11.8", digest="sha256:syd243", ga_label="BNK 2.4.3 GA")
        db.commit()

        split_scan = {
            "bnk_install": {
                **scan_241["bnk_install"],
                "flo": {
                    "version": "v2.30.0-0.11.8",
                    "pods": 1,
                    "running": 1,
                    "helm_release": {"name": "flo", "namespace": "f5-cne-core", "chart": "f5-lifecycle-operator-2.30.0-0.11.8", "chart_version": "2.30.0-0.11.8", "status": "deployed"},
                },
            },
            "cluster_info": {"version": "v1.33.1"},
            "scan_metadata": {"scanned_at": datetime.now(UTC).isoformat()},
        }
        with (
            patch("services.bnk_upgrade_service.ClusterScanner.scan", return_value=split_scan),
            patch("services.bnk_upgrade_service.BnkUpgradeService._fetch_oci_versions", side_effect=AssertionError("must prefer DB catalog")),
        ):
            cur_resp = client.get(f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/current", headers=operator_headers)
            ver_resp = client.get(f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/versions", headers=operator_headers)
        assert cur_resp.status_code == 200 and cur_resp.json()["ga_label"] == "BNK 2.4.1 GA"
        assert ver_resp.status_code == 200 and ver_resp.json()["current_version"] == "2.4.1"
        assert ver_resp.json()["available_versions"][0]["version"] == "v2.30.0-0.11.8"

        # <60s scan reuse: POST /plan must not trigger synchronous ClusterScanner.scan
        with patch("services.bnk_upgrade_service.ClusterScanner.scan", side_effect=AssertionError("must reuse <60s scan")):
            split_plan = client.post(f"/api/k8s/clusters/{cluster.id}/bnk/upgrade/plan", json={"target_version": "v2.30.0-0.11.8"}, headers=operator_headers)
        assert split_plan.status_code == 200 and split_plan.json()["status"] == "ready"
        vc_check = next(c for c in split_plan.json()["pre_checks"] if c["name"] == "version_change")
        assert vc_check["detail"] == "Complete split upgrade: FLO already at v2.30.0-0.11.8, CNEInstance 2.4.1 → 2.4.3"

        # Idempotent helm skip + gateway.k8s.f5.com/v1alpha1 lookup + pre-cneinstance flo_health gate
        logs: list[str] = []
        with (
            patch("services.bnk_upgrade_execution_service.HelmService.get_history", return_value=[{"revision": 2}]),
            patch("services.bnk_upgrade_execution_service.HelmService.get_release", return_value={"info": {"status": "deployed"}, "chart": {"metadata": {"version": "2.30.0-0.11.8"}}}),
            patch("services.bnk_upgrade_execution_service.HelmService.upgrade_release", side_effect=AssertionError("must skip redundant helm upgrade")),
            patch("services.bnk_upgrade_execution_service.BnkUpgradeExecutionMixin._patch_cneinstance_in_place", return_value={"message": "patched", "manifest_version": "2.4.3"}),
            patch("services.bnk_upgrade_execution_service.BnkUpgradeExecutionMixin._execute_crd_wait", return_value={"message": "cnemanifest ready"}),
            patch("services.bnk_upgrade_execution_service.ClusterScanner.scan", return_value=split_scan),
        ):
            done = svc.execute_upgrade(split_plan.json()["id"], on_output=logs.append)
        assert done.status == "completed" and any("skipping redundant helm upgrade" in m for m in logs)

        custom_mock = MagicMock()
        custom_mock.list_cluster_custom_object.side_effect = [{"items": [{"metadata": {"name": "bnk-infra"}}]}, {"items": []}]
        with patch.object(svc, "_load_cluster_api_client", return_value=MagicMock()), patch("kubernetes.client.CustomObjectsApi", return_value=custom_mock):
            net_res = svc._verify_brownfield_network_resources(cluster.id, "bnk/bnk-vlans", {"phase": "vlans_update"}, logs.append)
        assert net_res["count"] == 1 and custom_mock.list_cluster_custom_object.call_args_list[0].kwargs["version"] == "v1alpha1"
