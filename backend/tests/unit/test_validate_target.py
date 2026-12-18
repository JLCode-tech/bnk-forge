"""
Unit tests for ``validate_target`` in BenchmarkTargetService.
"""

from unittest.mock import MagicMock, patch

import pytest

from models.enums import BenchmarkTargetStatus
from services.benchmark_target_service import BenchmarkTargetService


def _target(
    target_id: int = 1,
    llm_base_url: str = "http://vllm.awsbnkctl-scn-aiinference:80",
    cluster_id: int | None = 2,
    llm_namespace: str = "awsbnkctl-scn-aiinference",
) -> MagicMock:
    target = MagicMock()
    target.id = target_id
    target.name = "vllm-test"
    target.llm_base_url = llm_base_url
    target.llm_model = "Qwen/Qwen2.5-72B-Instruct"
    target.cluster_id = cluster_id
    target.llm_namespace = llm_namespace
    target.tags = {}
    target.proxy_deployments = []
    target.cluster = MagicMock()
    target.status = BenchmarkTargetStatus.VALIDATING
    target.validation_msg = None
    target.last_validated = None
    target.updated_at = None
    return target


class TestValidateTarget:
    @patch("requests.get")
    def test_http_probe_success(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"data": [{"id": "Qwen/Qwen2.5-72B-Instruct"}]}
        mock_get.return_value = mock_resp

        db = MagicMock()
        target = _target(llm_base_url="https://llm.example.com", cluster_id=None)
        query_mock = db.query.return_value
        query_mock.options.return_value = query_mock
        query_mock.filter.return_value.first.return_value = target

        svc = BenchmarkTargetService(db)
        result = svc.validate_target(1)

        assert result.status == BenchmarkTargetStatus.ACTIVE
        assert "HTTP 200" in result.validation_msg

    @patch("socket.create_connection")
    @patch("requests.get")
    def test_tcp_probe_rejected_no_false_positive(self, mock_get, mock_conn):
        mock_get.side_effect = Exception("Connection refused")
        mock_conn.return_value = MagicMock()

        db = MagicMock()
        target = _target(llm_base_url="https://llm.example.com", cluster_id=None)
        query_mock = db.query.return_value
        query_mock.options.return_value = query_mock
        query_mock.filter.return_value.first.return_value = target

        svc = BenchmarkTargetService(db)
        result = svc.validate_target(1)

        assert result.status == BenchmarkTargetStatus.ERROR
        mock_conn.assert_not_called()

    @patch("kubernetes.client.CoreV1Api")
    @patch("services.kubernetes.KubernetesService.load_kubeconfig")
    @patch("socket.create_connection")
    @patch("requests.get")
    def test_k8s_fallback_success_with_ready_pods(
        self, mock_get, mock_conn, mock_load, mock_core_cls
    ):
        mock_get.side_effect = Exception("Connection refused")
        mock_conn.side_effect = OSError("Name or service not known")

        mock_core = MagicMock()
        mock_core_cls.return_value = mock_core

        # Mock Service
        svc_mock = MagicMock()
        svc_mock.metadata.name = "vllm"
        svc_mock.metadata.namespace = "awsbnkctl-scn-aiinference"
        svc_mock.spec.selector = {"app": "vllm"}
        svc_mock.spec.ports = [MagicMock(port=80)]
        mock_core.read_namespaced_service.return_value = svc_mock

        # Mock Pod with Ready condition
        pod = MagicMock()
        pod.metadata.name = "vllm-pod-1"
        cond = MagicMock()
        cond.type = "Ready"
        cond.status = "True"
        pod.status.conditions = [cond]
        mock_core.list_namespaced_pod.return_value = MagicMock(items=[pod])

        db = MagicMock()
        target = _target()
        query_mock = db.query.return_value
        query_mock.options.return_value = query_mock
        query_mock.filter.return_value.first.return_value = target

        svc = BenchmarkTargetService(db)
        result = svc.validate_target(1)

        assert result.status == BenchmarkTargetStatus.ACTIVE
        assert "1/1 ready endpoint(s)" in result.validation_msg

    @patch("kubernetes.client.CoreV1Api")
    @patch("services.kubernetes.KubernetesService.load_kubeconfig")
    @patch("socket.create_connection")
    @patch("requests.get")
    def test_k8s_fallback_fails_with_zero_ready_pods(
        self, mock_get, mock_conn, mock_load, mock_core_cls
    ):
        mock_get.side_effect = Exception("Connection refused")
        mock_conn.side_effect = OSError("Name or service not known")

        mock_core = MagicMock()
        mock_core_cls.return_value = mock_core

        svc_mock = MagicMock()
        svc_mock.spec.selector = {"app": "vllm"}
        svc_mock.spec.ports = [MagicMock(port=80)]
        mock_core.read_namespaced_service.return_value = svc_mock

        pod = MagicMock()
        pod.status.conditions = []
        mock_core.list_namespaced_pod.return_value = MagicMock(items=[pod])

        db = MagicMock()
        target = _target()
        query_mock = db.query.return_value
        query_mock.options.return_value = query_mock
        query_mock.filter.return_value.first.return_value = target

        svc = BenchmarkTargetService(db)
        result = svc.validate_target(1)

        assert result.status == BenchmarkTargetStatus.ERROR
        assert "0/1 ready endpoints" in result.validation_msg

    def _k8s_fallback(self, mock_get, mock_conn, llm_base_url, svc_mock=None, eps=None):
        mock_get.side_effect = Exception("Connection refused")
        mock_conn.side_effect = OSError("Name or service not known")
        mock_core = MagicMock()
        if svc_mock is not None:
            mock_core.read_namespaced_service.return_value = svc_mock
        if eps is not None:
            mock_core.read_namespaced_endpoints.return_value = eps

        db = MagicMock()
        target = _target(llm_base_url=llm_base_url)
        query_mock = db.query.return_value
        query_mock.options.return_value = query_mock
        query_mock.filter.return_value.first.return_value = target
        with patch("kubernetes.client.CoreV1Api", return_value=mock_core), \
                patch("services.kubernetes.KubernetesService.load_kubeconfig"):
            result = BenchmarkTargetService(db).validate_target(1)
        return result, mock_core

    @patch("socket.create_connection")
    @patch("requests.get")
    def test_k8s_fallback_ignores_external_hostname(self, mock_get, mock_conn):
        """https://api.example.com must not validate because a Service named 'api' exists."""
        result, core = self._k8s_fallback(mock_get, mock_conn, "https://api.example.com")
        assert result.status == BenchmarkTargetStatus.ERROR
        core.read_namespaced_service.assert_not_called()

    @patch("socket.create_connection")
    @patch("requests.get")
    def test_k8s_fallback_requires_matching_port(self, mock_get, mock_conn):
        svc_mock = MagicMock()
        svc_mock.spec.selector = {"app": "vllm"}
        svc_mock.spec.ports = [MagicMock(port=8000)]
        result, _ = self._k8s_fallback(
            mock_get, mock_conn, "http://vllm.awsbnkctl-scn-aiinference:80", svc_mock=svc_mock,
        )
        assert result.status == BenchmarkTargetStatus.ERROR
        assert "missing port 80" in result.validation_msg

    @patch("socket.create_connection")
    @patch("requests.get")
    def test_k8s_fallback_selectorless_requires_ready_endpoints(self, mock_get, mock_conn):
        svc_mock = MagicMock()
        svc_mock.spec.selector = None
        svc_mock.spec.ports = [MagicMock(port=80)]
        empty = MagicMock(subsets=[MagicMock(addresses=None, not_ready_addresses=None)])
        result, _ = self._k8s_fallback(
            mock_get, mock_conn, "http://vllm.awsbnkctl-scn-aiinference:80", svc_mock=svc_mock, eps=empty,
        )
        assert result.status == BenchmarkTargetStatus.ERROR
        assert "0/0 ready endpoints" in result.validation_msg

        ready = MagicMock(subsets=[MagicMock(addresses=[MagicMock(ip="10.0.0.5")])])
        result, _ = self._k8s_fallback(
            mock_get, mock_conn, "http://vllm.awsbnkctl-scn-aiinference:80", svc_mock=svc_mock, eps=ready,
        )
        assert result.status == BenchmarkTargetStatus.ACTIVE
