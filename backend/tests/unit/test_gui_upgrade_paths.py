"""Unit tests for GUI system upgrade path resolution and Docker mount construction."""

from unittest.mock import MagicMock, patch

from services.system_service import SystemService, _resolve_host_user_home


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


class TestTriggerUpgradeDockerMount:
    @patch("services.system_service.threading.Thread", _ImmediateThread)
    @patch("services.system_service.SystemService._save_upgrade_state_standalone")
    @patch("services.system_service.SystemService._save_upgrade_state")
    @patch("services.system_service.subprocess.Popen")
    @patch("services.system_service.subprocess.run")
    @patch.object(SystemService, "get_system_version")
    @patch.object(SystemService, "get_upgrade_readiness")
    def test_trigger_upgrade_mounts_host_home_and_safe_directory(
        self,
        mock_ready,
        mock_version,
        mock_run,
        mock_popen,
        _mock_save,
        _mock_save_standalone,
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
            "current_version": "4.3.7",
            "latest_version": "4.3.8",
            "update_available": True,
        }
        mock_run.return_value = MagicMock(returncode=0, stdout="28.1.1\n", stderr="")

        fake_proc = MagicMock()
        fake_proc.stdout = iter(["##PHASE:complete\n"])
        fake_proc.wait.return_value = 0
        mock_popen.return_value = fake_proc

        svc = SystemService(db)
        res = svc.trigger_upgrade()

        assert res["status"] == "upgrading"
        cmd = mock_popen.call_args[0][0]
        assert "/root/bnk-forge:/repo" in cmd
        assert "/root:/host-home:ro" in cmd
        assert "/root/.gitconfig:/root/.gitconfig:ro" not in cmd
        assert "safe.directory /repo" in cmd[-1]
