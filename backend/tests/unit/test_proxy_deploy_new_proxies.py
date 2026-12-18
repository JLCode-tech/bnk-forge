"""
Unit tests for F5EPP manifest generation and target pod/model/KV-events discovery helpers.
"""

from unittest.mock import MagicMock

import pytest
import yaml

import services.proxy_deploy_service as pds
from services.proxy_deploy_service import (
    _context_args,
    _f5_epp_kv_events,
    _hf_model_from_pods,
    _is_llm_d_simulator,
    _kv_events_port_from_pods,
    _model_from_container,
    _parse_kv_events_port,
    _pod_port_from_service,
    _port_from_kv_events_config,
    _served_model_from_container,
)


def _target(
    llm_url: str = "http://vllm-qwen.default:8000",
    namespace: str = "default",
    llm_model: str = "Qwen/Qwen3-32B",
) -> MagicMock:
    t = MagicMock()
    t.llm_base_url = llm_url
    t.llm_namespace = namespace
    t.proxy_namespace = "perf-proxies"
    t.llm_model = llm_model
    return t


def _parse_docs(manifest: str) -> list[dict]:
    return [d for d in yaml.safe_load_all(manifest) if d]


class TestContextArgs:
    def test_emits_context_flag_when_set(self):
        assert _context_args("my-ctx") == ["--context", "my-ctx"]

    def test_omits_context_flag_when_none(self):
        assert _context_args(None) == []

    def test_omits_context_flag_when_empty_string(self):
        assert _context_args("") == []

    def test_leading_dash_context_rejected(self):
        with pytest.raises(ValueError, match="context"):
            _context_args("--kubeconfig=/evil")


class TestKvEventsPortParsing:
    """Discovering the ZMQ port the target's vLLM publishes KV-cache events on."""

    def test_port_from_kv_events_config_wildcard_endpoint(self):
        raw = '{"enable_kv_cache_events": true, "publisher": "zmq", "endpoint": "tcp://*:5557"}'
        assert _port_from_kv_events_config(raw) == 5557

    def test_port_from_kv_events_config_host_endpoint(self):
        raw = '{"endpoint": "tcp://gaie-kv-events-epp.ns.svc.cluster.local:6001"}'
        assert _port_from_kv_events_config(raw) == 6001

    def test_port_from_kv_events_config_garbage_returns_none(self):
        assert _port_from_kv_events_config("not-json") is None
        assert _port_from_kv_events_config('{"endpoint": "tcp://host"}') is None

    def test_parse_kv_events_port_prefers_named_container_port(self):
        container = {
            "name": "vllm",
            "ports": [
                {"name": "vllm", "containerPort": 8000},
                {"name": "kv-events", "containerPort": 5557},
            ],
        }
        assert _parse_kv_events_port(container) == 5557

    def test_parse_kv_events_port_from_args(self):
        container = {
            "name": "vllm",
            "args": [
                "--block-size=64",
                "--kv-events-config",
                '{"endpoint": "tcp://*:5599"}',
            ],
        }
        assert _parse_kv_events_port(container) == 5599

    def test_parse_kv_events_port_from_equals_arg(self):
        container = {"args": ['--kv-events-config={"endpoint": "tcp://*:5560"}']}
        assert _parse_kv_events_port(container) == 5560

    def test_parse_kv_events_port_absent_returns_none(self):
        assert _parse_kv_events_port({"name": "vllm", "ports": [{"name": "vllm", "containerPort": 8000}]}) is None

    def test_kv_events_port_from_pods_scans_items(self):
        pods = {
            "items": [
                {"spec": {"containers": [
                    {"name": "sidecar", "ports": [{"name": "http", "containerPort": 80}]},
                    {"name": "vllm", "ports": [{"name": "kv-events", "containerPort": 7001}]},
                ]}},
            ],
        }
        assert _kv_events_port_from_pods(pods) == 7001

    def test_kv_events_port_from_pods_none_when_empty(self):
        assert _kv_events_port_from_pods(None) is None
        assert _kv_events_port_from_pods({"items": []}) is None


class TestSimulatorDetection:
    SIM = "ghcr.io/llm-d/llm-d-inference-sim:v1.1.0"

    def _pods(self, *containers):
        return {"items": [{"spec": {"containers": list(containers)}}]}

    def test_simulator_with_relay_sidecar(self):
        pods = self._pods(
            {"name": "vllm", "image": self.SIM, "args": ["--zmq-endpoint=tcp://127.0.0.1:5557"],
             "ports": [{"containerPort": 8000}, {"name": "kv-replay", "containerPort": 20081}]},
            {"name": "kv-relay", "image": "python:3.12-slim", "ports": [{"name": "kv-events", "containerPort": 20080}]},
        )
        assert _is_llm_d_simulator(pods)
        assert _kv_events_port_from_pods(pods) == 20080

    def test_vllm_is_not_the_simulator(self):
        assert not _is_llm_d_simulator(self._pods({"image": "vllm/vllm-openai:v0.11.0", "args": ["--model", "m"]}))

    def test_f5_epp_kv_events(self):
        assert _f5_epp_kv_events(20080).startswith("per pod")
        assert _f5_epp_kv_events(5557).startswith("none") and _f5_epp_kv_events(None).startswith("none")


class TestGieCrdsPresent:
    def test_present_when_get_succeeds(self, monkeypatch):
        monkeypatch.setattr(
            pds.subprocess, "run",
            lambda cmd, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
        )
        assert pds._gie_crds_present("/kc") is True

    def test_absent_when_get_fails(self, monkeypatch):
        monkeypatch.setattr(
            pds.subprocess, "run",
            lambda cmd, **kw: type("R", (), {"returncode": 1, "stdout": "", "stderr": "NotFound"})(),
        )
        assert pds._gie_crds_present("/kc") is False

    def test_queries_the_inferencepool_crd(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(
            pds.subprocess, "run",
            lambda cmd, **kw: seen.update(cmd=cmd) or type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
        )
        pds._gie_crds_present("/kc")
        assert "inferencepools.inference.networking.k8s.io" in seen["cmd"]
        assert "get" in seen["cmd"] and "crd" in seen["cmd"]


class TestHfModelDiscovery:
    def _pods(self, containers):
        return {"items": [{"spec": {"containers": containers}}]}

    def test_discrete_token_args(self):
        pods = self._pods([{"name": "vllm", "args": ["--model", "Qwen/Qwen3-32B", "--port", "8000"]}])
        assert _hf_model_from_pods(pods) == "Qwen/Qwen3-32B"

    def test_single_shell_string_arg(self):
        pods = self._pods([{
            "name": "vllm",
            "args": ["python3 -m dynamo.vllm --model Qwen/Qwen3-32B --served-model-name qwen3-32b --tensor-parallel-size 1"],
        }])
        assert _hf_model_from_pods(pods) == "Qwen/Qwen3-32B"

    def test_does_not_match_served_model_name(self):
        pods = self._pods([{"name": "vllm", "args": ["vllm serve --served-model-name qwen3-32b"]}])
        assert _hf_model_from_pods(pods) is None

    def test_equals_form(self):
        pods = self._pods([{"name": "vllm", "command": ["sh", "-c", "vllm --model=meta-llama/Llama-3.1-70B"]}])
        assert _hf_model_from_pods(pods) == "meta-llama/Llama-3.1-70B"

    def test_none_when_absent(self):
        assert _hf_model_from_pods(self._pods([{"name": "x", "args": ["--foo", "bar"]}])) is None
        assert _hf_model_from_pods(None) is None


class TestShellWrappedDiscovery:
    SHELL_ARG = (
        'KV_TOPIC="kv@${POD_IP}@Qwen/Qwen3-32B"\n'
        'exec vllm serve Qwen/Qwen3-32B \\\n'
        '  --served-model-name Qwen/Qwen3-32B \\\n'
        '  --port 8000 \\\n'
        '  --block-size 64 \\\n'
        '  --kv-events-config "{\\"publisher\\":\\"zmq\\",\\"endpoint\\":\\"tcp://*:20080\\",'
        '\\"replay_endpoint\\":\\"tcp://*:20081\\",\\"enable_kv_cache_events\\":true,'
        '\\"topic\\":\\"${KV_TOPIC}\\"}"\n'
    )

    def _container(self):
        return {"name": "vllm", "image": "vllm/vllm-openai:v0.17.1",
                "command": ["/bin/sh", "-c"], "args": [self.SHELL_ARG]}

    def test_model_from_positional_vllm_serve_in_shell(self):
        assert _model_from_container(self._container()) == "Qwen/Qwen3-32B"

    def test_model_ignores_served_model_name_only(self):
        c = {"command": ["/bin/sh", "-c"], "args": ["vllm serve --served-model-name qwen3-32b"]}
        assert _model_from_container(c) is None

    def test_kv_port_from_embedded_config_picks_primary_endpoint(self):
        assert _parse_kv_events_port(self._container()) == 20080

    def test_pods_helpers_extract_both(self):
        pods = {"items": [{"spec": {"containers": [self._container()]}}]}
        assert _hf_model_from_pods(pods) == "Qwen/Qwen3-32B"
        assert _kv_events_port_from_pods(pods) == 20080


class TestServedModelFromContainer:
    def test_discrete_token(self):
        c = {"args": ["--served-model-name", "llama70b", "--model", "neuralmagic/Llama"]}
        assert _served_model_from_container(c) == "llama70b"

    def test_shell_wrapped(self):
        c = {"command": ["/bin/sh", "-c"],
             "args": ["exec vllm serve neuralmagic/Llama --served-model-name llama70b --port 8000"]}
        assert _served_model_from_container(c) == "llama70b"

    def test_equals_form(self):
        c = {"args": ["--served-model-name=Qwen/Qwen3-32B"]}
        assert _served_model_from_container(c) == "Qwen/Qwen3-32B"

    def test_none_when_absent(self):
        assert _served_model_from_container({"args": ["--model", "Qwen/Qwen3-32B"]}) is None


class TestPodPortFromService:
    def _svc(self, target_port):
        port = {"port": 80, "protocol": "TCP"}
        if target_port is not None:
            port["targetPort"] = target_port
        return {"spec": {"ports": [port]}}

    def test_numeric_target_port(self):
        assert _pod_port_from_service(self._svc(8000), 80, None) == 8000

    def test_named_target_port_from_pods(self):
        pods = {"items": [{"spec": {"containers": [{"ports": [{"name": "http", "containerPort": 8000}]}]}}]}
        assert _pod_port_from_service(self._svc("http"), 80, pods) == 8000

    def test_omitted_target_port_is_the_service_port(self):
        assert _pod_port_from_service(self._svc(None), 80, None) == 80

    def test_unknown_service_port(self):
        assert _pod_port_from_service(self._svc(8000), 8080, None) is None


class TestF5EppManifest:
    def test_alias_gets_rewrite_and_route_has_own_host(self):
        docs = _parse_docs(pds._build_f5_epp_manifest(
            "rel", "ai", {"app": "vllm"}, 8000, 64, "org/Model-8B", "llama3", "org/Model-8B", "gw", "ai", "rel.forge.local",
        ))
        kinds = {d["kind"]: d for d in docs}
        assert kinds["F5EPP"]["spec"] == {"poolRef": {"name": "rel"}, "engine": "vllm", "blockSize": 64, "tokenizer": {"name": "org/Model-8B"}}
        assert kinds["InferencePool"]["spec"]["endpointPickerRef"]["name"] == "rel-epp"
        rule = kinds["InferenceModelRewrite"]["spec"]["rules"][0]
        assert rule["matches"][0]["model"]["value"] == "llama3" and rule["targets"][0]["modelRewrite"] == "org/Model-8B"
        assert kinds["HTTPRoute"]["spec"]["hostnames"] == ["rel.forge.local"]

    def test_served_models_and_request_settings(self):
        pods = {"items": [{"spec": {"containers": [{"args": ["--model=m", "--served-model-name", "llama3", "org/M", "--port=8000"]}]}}]}
        assert pds._served_models_from_pods(pods) == ["llama3", "org/M"]
        deploy = MagicMock(routing_info={"host_header": "rel.forge.local"})
        assert pds.proxy_request_settings(deploy) == {"header": ["Host:rel.forge.local"], "host_header": "rel.forge.local"}
        assert pds.proxy_request_settings(MagicMock(routing_info=None)) == {}


class TestModelServerTags:
    def test_simulator_profile_from_pod_annotations(self, monkeypatch):
        from types import SimpleNamespace
        pod = SimpleNamespace(
            status=SimpleNamespace(phase="Running"),
            spec=SimpleNamespace(containers=[SimpleNamespace(image="ghcr.io/llm-d/llm-d-inference-sim:v1.1.0")]),
            metadata=SimpleNamespace(annotations={"awsbnkctl.io/sim-profile": "llama-3.3-70b", "awsbnkctl.io/sim-model": "org/M-70B"}),
        )
        core = MagicMock()
        core.read_namespaced_service.return_value = SimpleNamespace(spec=SimpleNamespace(selector={"app": "vllm"}))
        core.list_namespaced_pod.return_value = SimpleNamespace(items=[pod, pod])
        monkeypatch.setattr(pds, "KubernetesService", MagicMock())
        monkeypatch.setattr(pds.k8s_client, "CoreV1Api", lambda _api: core)
        target = _target()
        target.cluster_id = 1
        assert pds.model_server_tags(MagicMock(), target) == {
            "model_server": "llm-d-inference-sim", "model_server_replicas": 2,
            "sim_profile": "llama-3.3-70b", "sim_model": "org/M-70B",
        }
