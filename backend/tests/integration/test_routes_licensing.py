"""Integration tests for licensing routes contract shapes."""

from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _seed_licensing_clusters(db, all_test_users, make_project):
    from models import KubernetesCluster
    proj = make_project(name="lic-proj", user_id=all_test_users["operator"].id, visibility="public")
    db.add_all([KubernetesCluster(id=cid, name=f"lic-c{cid}", context=f"ctx-{cid}", project_id=proj.id) for cid in (10, 999)])
    db.commit()


class TestLicensingStatusContracts:
    """Contract tests for typed licensing responses."""

    @patch("routes.licensing.legacy_get_license_status")
    @patch("routes.licensing._try_operator_dispatch")
    def test_status_returns_typed_contract_keys(
        self,
        mock_dispatch,
        mock_legacy_status,
        client,
        viewer_headers,
        all_test_users,
    ):
        mock_dispatch.return_value = None
        mock_legacy_status.return_value = {
            "success": True,
            "Status": {
                "LicenseStatus": {"State": "Active"},
                "TelemetryStatus": {"State": "Running"},
            },
            "extra_field": "preserved",
        }

        resp = client.get("/api/licensing/10/status", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()

        # Typed response_model keeps required key and allows passthrough extras
        assert "success" in data
        # Optional None fields may be omitted by response serialization
        assert "operator_dispatch" not in data or data["operator_dispatch"] is None
        assert "Status" in data
        assert data["success"] is True
        assert data["extra_field"] == "preserved"

    @patch("routes.licensing.legacy_get_license_status")
    @patch("routes.licensing._try_operator_dispatch")
    def test_status_create_client_pod_bypasses_passive_cache(
        self,
        mock_dispatch,
        mock_legacy_status,
        client,
        operator_headers,
        viewer_headers,
        all_test_users,
    ):
        mock_dispatch.return_value = None
        mock_legacy_status.side_effect = [
            {
                "success": True,
                "installed": True,
                "client_pod_running": False,
                "Status": {},
            },
            {
                "success": True,
                "installed": True,
                "client_pod_running": True,
                "Status": {"LicenseStatus": {"State": "Active"}},
            },
        ]

        from unittest.mock import ANY

        # Passive call caches client_pod_running: False
        resp_passive = client.get(
            "/api/licensing/999/status",
            headers=viewer_headers,
        )
        assert resp_passive.status_code == 200
        assert resp_passive.json()["client_pod_running"] is False
        mock_legacy_status.assert_called_with(
            ANY,
            999,
            force=False,
            allow_create_pod=False,
        )

        # Active call with operator + create_client_pod=true bypasses passive cache and sets allow_create_pod=True
        resp_active = client.get(
            "/api/licensing/999/status?create_client_pod=true",
            headers=operator_headers,
        )
        assert resp_active.status_code == 200
        assert resp_active.json()["client_pod_running"] is True
        mock_legacy_status.assert_called_with(
            ANY,
            999,
            force=False,
            allow_create_pod=True,
        )
        assert mock_legacy_status.call_count == 2

    @patch("routes.licensing._try_operator_dispatch")
    def test_cwc_status_returns_typed_contract_keys(
        self,
        mock_dispatch,
        client,
        viewer_headers,
        all_test_users,
    ):
        mock_dispatch.return_value = {
            "success": True,
            "cwc_service_found": True,
            "cwc_reachable": True,
            "certs_mounted": True,
            "setup_complete": True,
            "cert_manager_available": True,
            "server_cert_exists": True,
            "client_cert_exists": True,
            "message": "ok",
        }

        resp = client.get("/api/licensing/10/cwc-status", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()

        assert set(data.keys()) == {
            "cwc_service_found",
            "cwc_reachable",
            "certs_mounted",
            "setup_complete",
            "cert_manager_available",
            "message",
            "operator_dispatch",
            "success",
            "server_cert_exists",
            "client_cert_exists",
        }
        assert data["operator_dispatch"] is True
        assert data["success"] is True

    def test_status_requires_auth(self, client):
        resp = client.get("/api/licensing/10/status")
        assert resp.status_code == 401

    @patch("routes.licensing.legacy_get_license_report")
    @patch("routes.licensing._try_operator_dispatch")
    def test_report_returns_typed_contract(
        self,
        mock_dispatch,
        mock_legacy_report,
        client,
        viewer_headers,
        all_test_users,
    ):
        mock_dispatch.return_value = None
        mock_legacy_report.return_value = {
            "success": True,
            "raw": "signed-report-data",
            "extra": "kept",
        }

        resp = client.get("/api/licensing/10/report", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()

        assert "success" in data
        assert "raw" in data
        assert "operator_dispatch" not in data or data["operator_dispatch"] is None
        assert data["success"] is True
        assert data["raw"] == "signed-report-data"
        assert data["extra"] == "kept"

    @patch("routes.licensing.legacy_activate_license")
    @patch("routes.licensing._try_operator_dispatch")
    def test_activate_returns_typed_contract(
        self,
        mock_dispatch,
        mock_legacy_activate,
        client,
        operator_headers,
        all_test_users,
    ):
        mock_dispatch.return_value = None
        mock_legacy_activate.return_value = {
            "success": True,
            "message": "activated",
            "receipt_required": False,
        }

        resp = client.post(
            "/api/licensing/10/activate",
            headers=operator_headers,
            json={"jwt": "jwt-data"},
        )
        assert resp.status_code == 200
        data = resp.json()

        assert data["success"] is True
        assert data["message"] == "activated"
        assert data["receipt_required"] is False
        assert "operator_dispatch" not in data or data["operator_dispatch"] is None

    @patch("routes.licensing.legacy_post_license_receipt")
    @patch("routes.licensing._try_operator_dispatch")
    def test_receipt_returns_typed_contract(
        self,
        mock_dispatch,
        mock_legacy_receipt,
        client,
        operator_headers,
        all_test_users,
    ):
        mock_dispatch.return_value = None
        mock_legacy_receipt.return_value = {
            "success": True,
            "message": "receipt accepted",
        }

        resp = client.post(
            "/api/licensing/10/receipt",
            headers=operator_headers,
            json={"manifest": "signed-manifest"},
        )
        assert resp.status_code == 200
        data = resp.json()

        assert data["success"] is True
        assert data["message"] == "receipt accepted"
        assert "operator_dispatch" not in data or data["operator_dispatch"] is None

    @patch("routes.licensing.legacy_get_license_status")
    @patch("routes.licensing._try_operator_dispatch", return_value=None)
    def test_passive_status_falls_back_to_cached_db_verification(
        self,
        _mock_dispatch,
        mock_legacy_status,
        client,
        db,
        viewer_headers,
    ):
        from models import KubernetesCluster
        from services.qkview_service import QKViewError

        cluster = db.get(KubernetesCluster, 10)
        cluster.meta_data = {
            "cwc_license_verification": {
                "verified": True,
                "license_state": "Verification Complete",
                "digital_asset_id": "asset-demo-10",
                "license_expiry_date": "2027-01-13T00:59:19Z",
                "license_expiry_days": 29,
            }
        }
        db.commit()
        mock_legacy_status.side_effect = QKViewError("CWC client pod not running", 503)

        resp = client.get("/api/licensing/10/status?create_client_pod=false", headers=viewer_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["passive_source"] == "cached_db"
        assert body["license_state"] == "Verification Complete"
        assert body["digital_asset_id"] == "asset-demo-10"
