"""Unit tests for GUI system upgrade path resolution and Docker mount construction."""

import io
from unittest.mock import MagicMock, patch

from services.system_service import (
    SystemService,
    _resolve_compose_project_name,
    _resolve_host_user_home,
)


class _ImmediateThread:
    def __init__(self, target=None, daemon=None):
        self._target = target

    def start(self):
        if self._target:
            self._target()


class TestResolveHostUserHome:
    def test_resolves_root_and_home_paths(self):
        assert _resolve_host_user_home("/root/bnk-forge") == "/root"
        assert _resolve_host_user_home("/home/ubuntu/bnk-forge") == "/home/ubuntu"
        assert _resolve_host_user_home("/Users/dev/Code/bnk-forge") == "/Users/dev"
        assert _resolve_host_user_home("/opt/bnk-forge") == "/root"
        assert _resolve_host_user_home("/opt/bnk-forge", "/home/custom/") == "/home/custom"


class TestResolveComposeProjectName:
    def test_prefers_explicit_env_then_container_label_then_basename(self, monkeypatch):
        monkeypatch.setenv("COMPOSE_PROJECT_NAME", "custom-proj")
        assert _resolve_compose_project_name("/root/bnk-forge") == "custom-proj"

        monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
        with patch("services.system_service.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="bnk-forge\n")
            assert _resolve_compose_project_name("/opt/repo") == "bnk-forge"

            mock_run.return_value = MagicMock(returncode=1, stdout="")
            assert _resolve_compose_project_name("/root/bnk-forge-v2") == "bnk-forge-v2"


class TestTriggerUpgradeDockerMount:
    @patch("services.system_service.threading.Thread", _ImmediateThread)
    @patch("services.system_service.SystemService.is_upgrader_container_running", return_value=False)
    @patch("services.system_service._resolve_compose_project_name", return_value="bnk-forge")
    @patch("services.system_service.SystemService._save_upgrade_state_standalone")
    @patch("services.system_service.SystemService._save_upgrade_state")
    @patch("services.system_service.subprocess.Popen")
    @patch("services.system_service.subprocess.run")
    @patch.object(SystemService, "get_system_version")
    @patch.object(SystemService, "get_upgrade_readiness")
    def test_trigger_upgrade_launches_detached_same_path_and_project(
        self,
        mock_ready,
        mock_version,
        mock_run,
        mock_popen,
        _mock_save,
        mock_save_standalone,
        _mock_proj,
        _mock_running,
        db,
        monkeypatch,
    ):
        monkeypatch.setenv("HOST_REPO_PATH", "/root/bnk-forge")
        monkeypatch.delenv("HOST_USER_HOME", raising=False)

        mock_ready.return_value = {
            "host_repo_path_set": True,
            "docker_socket_available": True,
            "upgrade_ready": True,
            "upgrade_in_progress": False,
        }
        mock_version.return_value = {
            "current_version": "4.3.8",
            "latest_version": "4.4.0",
            "update_available": True,
        }
        mock_run.return_value = MagicMock(returncode=0, stdout="28.1.1\n", stderr="")

        fake_proc = MagicMock()
        fake_proc.stdout = io.StringIO("##PHASE:complete\n##EXIT:0\n")
        fake_proc.wait.return_value = 0
        mock_popen.return_value = fake_proc

        svc = SystemService(db)
        res = svc.trigger_upgrade()

        assert res["status"] == "upgrading"
        # First call = docker info, second = docker rm -f stale upgrader, third = docker run -d
        launch_cmd = mock_run.call_args_list[-1][0][0]
        assert "-d" in launch_cmd
        assert "--rm" not in launch_cmd
        assert "bnk-forge-upgrader" in launch_cmd
        assert "COMPOSE_PROJECT_NAME=bnk-forge" in launch_cmd
        assert "PRE_PULL_VERSION=4.3.8" in launch_cmd
        assert "bnk-forge-api:latest" in launch_cmd
        assert "/root/bnk-forge:/root/bnk-forge" in launch_cmd
        assert "/root/bnk-forge:/repo" not in launch_cmd
        assert "/root:/host-home:ro" in launch_cmd
        assert "safe.directory /root/bnk-forge" in launch_cmd[-1]
        assert mock_popen.call_args[0][0] == ["docker", "logs", "-f", "bnk-forge-upgrader"]
        assert mock_save_standalone.call_args[0][0]["status"] == "completed"

    @patch("services.system_service.threading.Thread", _ImmediateThread)
    @patch("services.system_service.SystemService.is_upgrader_container_running", return_value=False)
    @patch("services.system_service._resolve_compose_project_name", return_value="bnk-forge")
    @patch("services.system_service.SystemService._save_upgrade_state_standalone")
    @patch("services.system_service.SystemService._save_upgrade_state")
    @patch("services.system_service.subprocess.Popen")
    @patch("services.system_service.subprocess.run")
    @patch.object(SystemService, "get_system_version")
    @patch.object(SystemService, "get_upgrade_readiness")
    def test_trigger_upgrade_reports_exit_marker_failure(
        self,
        mock_ready,
        mock_version,
        mock_run,
        mock_popen,
        _mock_save,
        mock_save_standalone,
        _mock_proj,
        _mock_running,
        db,
        monkeypatch,
    ):
        monkeypatch.setenv("HOST_REPO_PATH", "/root/bnk-forge")
        mock_ready.return_value = {
            "host_repo_path_set": True,
            "docker_socket_available": True,
            "upgrade_ready": True,
            "upgrade_in_progress": False,
        }
        mock_version.return_value = {
            "current_version": "4.3.8",
            "latest_version": "4.4.0",
            "update_available": True,
        }
        mock_run.return_value = MagicMock(returncode=0, stdout="ok\n", stderr="")

        fake_proc = MagicMock()
        fake_proc.stdout = io.StringIO("##PHASE:restart\n##EXIT:3\n")
        fake_proc.wait.return_value = 0
        mock_popen.return_value = fake_proc

        svc = SystemService(db)
        svc.trigger_upgrade()

        final_state = mock_save_standalone.call_args[0][0]
        assert final_state["status"] == "failed"
        assert any("Failed to restart services" in line for line in final_state["log"])

    @patch("services.system_service.threading.Thread", _ImmediateThread)
    @patch("services.system_service.SystemService.is_upgrader_container_running", side_effect=[False, True])
    @patch("services.system_service._resolve_compose_project_name", return_value="bnk-forge")
    @patch("services.system_service.SystemService._save_upgrade_state_standalone")
    @patch("services.system_service.SystemService._save_upgrade_state")
    @patch("services.system_service.subprocess.Popen")
    @patch("services.system_service.subprocess.run")
    @patch.object(SystemService, "get_system_version")
    @patch.object(SystemService, "get_upgrade_readiness")
    def test_trigger_upgrade_does_not_mark_failed_when_upgrader_still_running_on_stream_eof(
        self,
        mock_ready,
        mock_version,
        mock_run,
        mock_popen,
        _mock_save,
        mock_save_standalone,
        _mock_proj,
        _mock_running,
        db,
        monkeypatch,
    ):
        monkeypatch.setenv("HOST_REPO_PATH", "/root/bnk-forge")
        mock_ready.return_value = {
            "host_repo_path_set": True,
            "docker_socket_available": True,
            "upgrade_ready": True,
            "upgrade_in_progress": False,
        }
        mock_version.return_value = {
            "current_version": "4.4.0",
            "latest_version": "4.5.1",
            "update_available": True,
        }
        mock_run.return_value = MagicMock(returncode=0, stdout="ok\n", stderr="")

        fake_proc = MagicMock()
        fake_proc.stdout = io.StringIO("##PHASE:restart\n")
        fake_proc.wait.return_value = 141
        mock_popen.return_value = fake_proc

        svc = SystemService(db)
        svc.trigger_upgrade()

        assert all(call[0][0]["status"] != "failed" for call in mock_save_standalone.call_args_list)

    def test_get_system_version_ignores_stale_cached_version(self, db):
        with (
            patch("core.cache.cache.get", return_value={"current_version": "4.4.0", "latest_version": "4.5.1"}),
            patch("core.cache.cache.set"),
            patch.object(SystemService, "read_installed_version", return_value="4.5.1"),
            patch("services.system_service.requests.get") as mock_get,
        ):
            mock_get.return_value = MagicMock(status_code=200, text="4.5.1\n")
            res = SystemService(db).get_system_version()

        assert res["current_version"] == "4.5.1"
        assert res["update_available"] is False


class TestUpgradeStatusReconciliation:
    def test_status_tracks_upgrader_and_heals_on_new_version(self, db):
        from routes.system import get_upgrade_status

        svc = SystemService(db)
        svc._save_upgrade_state(
            {
                "status": "in_progress",
                "old_version": "4.3.8",
                "new_version": "4.4.0",
                "current_phase": "restart",
                "phase_label": "Restarting services",
                "log": [],
            }
        )

        with patch.object(SystemService, "is_upgrade_in_progress", return_value=False):
            with patch.object(SystemService, "is_upgrader_container_running", return_value=True):
                res_running = get_upgrade_status(db=db)
                assert res_running["status"] == "in_progress"

            with (
                patch.object(SystemService, "is_upgrader_container_running", return_value=False),
                patch.object(SystemService, "get_upgrader_container_state", return_value=(None, None)),
                patch.object(SystemService, "read_installed_version", return_value="4.3.8"),
            ):
                res_interrupted = get_upgrade_status(db=db)
                assert res_interrupted["status"] == "interrupted"

            with (
                patch.object(SystemService, "is_upgrader_container_running", return_value=False),
                patch.object(SystemService, "get_upgrader_container_state", return_value=("exited", 2)),
                patch.object(SystemService, "read_installed_version", return_value="4.3.8"),
            ):
                res_failed = get_upgrade_status(db=db)
                assert res_failed["status"] == "failed"
                assert res_failed["current_phase"] == "failed"

            svc._save_upgrade_state(
                {
                    "status": "in_progress",
                    "old_version": "4.3.8",
                    "new_version": "4.4.0",
                    "current_phase": "restart",
                    "phase_label": "Restarting services",
                    "log": [],
                }
            )
            with (
                patch.object(SystemService, "is_upgrader_container_running", return_value=False),
                patch.object(SystemService, "get_upgrader_container_state", return_value=("exited", 0)),
                patch.object(SystemService, "read_installed_version", return_value="4.4.0"),
            ):
                res_done = get_upgrade_status(db=db)
                assert res_done["status"] == "completed"
                assert res_done["phase_label"] == "Upgrade complete"
                assert svc.get_upgrade_state()["status"] == "completed"
