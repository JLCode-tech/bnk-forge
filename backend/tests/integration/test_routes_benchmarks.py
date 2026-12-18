"""
Integration tests for ALL benchmark API routes (35 HTTP endpoints).

Covers:
  - Result ingestion (2 endpoints)
  - Config CRUD (5 endpoints)
  - Run lifecycle (5 endpoints)
  - Agent CRUD (4 endpoints)
  - Comparison & Summary (2 endpoints)
  - Target CRUD + validate (6 endpoints)
  - Target discovery (1 endpoint)
  - Proxy discovery (1 endpoint)
  - Proxy CRUD + deploy/redeploy/delete/task-status (8 endpoints)
  - Trigger run (1 endpoint)

Auth rules (global AuthMiddleware enforces JWT on ALL /api/ routes):
  - All endpoints require a valid JWT token (any role) — no truly public endpoints.
  - Endpoints with `dependencies=[Depends(require_viewer)]` additionally enforce
    the viewer role; endpoints without that decorator work with any valid token.
  - "No route-level dep" endpoints: use operator_headers (any valid token).
  - "Viewer dep" endpoints: use viewer_headers + all_test_users fixture.
"""

import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.full

from models import User
from models.benchmark import (
    BenchmarkAgent,
    BenchmarkConfig,
    BenchmarkRun,
    BenchmarkRunGroup,
    BenchmarkTarget,
    ProxyDeployment,
)
from services.auth_service import hash_password

# ---------------------------------------------------------------------------
# Real aiperf 0.10.0 fixture (loaded once at module import)
# ---------------------------------------------------------------------------
_FIXTURE_PATH = os.path.join(
    os.path.dirname(__file__),
    "..",
    "fixtures",
    "sample_aiperf_profile_export.json",
)
with open(_FIXTURE_PATH) as _f:
    _REAL_AIPERF_EXPORT = json.load(_f)


@pytest.fixture(autouse=True)
def _operator_user_exists(request, db):
    """Ensure the `testoperator` user (used by operator_headers) exists in the DB.

    Mutating benchmark routes now carry Depends(require_operator) (M1), which does
    a DB lookup of the JWT subject and enforces the operator role. Without a real
    row the lookup 401s before the route runs, so every operator-token test needs
    this user present.

    Skipped when the test also requests `all_test_users` (which itself creates
    testoperator) — that fixture runs after this autouse one and would hit a
    UNIQUE collision if we'd already inserted the row.
    """
    if "all_test_users" in request.fixturenames:
        return
    if not db.query(User).filter(User.username == "testoperator").first():
        db.add(
            User(
                username="testoperator",
                email="testoperator@bnk-forge.test",
                hashed_password=hash_password("testpassword123"),
                role="operator",
                is_active=True,
                must_change_password=False,
            )
        )
        db.commit()


@pytest.fixture()
def make_k8s_cluster(db, make_project):
    from models import Project
    from tests.factories import KubernetesClusterFactory

    def _create(**kwargs):
        if "project" not in kwargs and "project_id" not in kwargs:
            op = db.query(User).filter(User.username == "testoperator").first()
            if op is not None:
                kwargs["project"] = db.query(Project).filter_by(name="_bench_op_proj").first() or make_project(name="_bench_op_proj", user_id=op.id)
        return KubernetesClusterFactory(db, **kwargs)

    return _create


# ---------------------------------------------------------------------------
# Helper factories — create DB rows directly for test setup
# ---------------------------------------------------------------------------


def _make_config(db, **overrides):
    config = BenchmarkConfig(
        name=overrides.get("name", "test-config"),
        tool=overrides.get("tool", "aiperf"),
        config_json=overrides.get("config_json", {"url": "http://vllm.default:8000", "request_count": 10}),
        created_by=overrides.get("created_by", "admin"),
    )
    db.add(config)
    db.commit()
    db.refresh(config)
    return config


def _make_run(db, **overrides):
    run = BenchmarkRun(
        tool=overrides.get("tool", "aiperf"),
        proxy=overrides.get("proxy", "nodeport"),
        model=overrides.get("model", "tinyllama"),
        base_url=overrides.get("base_url", "http://vllm:8000"),
        run_label=overrides.get("run_label"),
        status=overrides.get("status", "completed"),
        config_id=overrides.get("config_id", None),
        agent_id=overrides.get("agent_id", None),
        target_id=overrides.get("target_id", None),
        latency_p50=overrides.get("latency_p50", 0.05),
        latency_p99=overrides.get("latency_p99", 0.15),
        overall_rps=overrides.get("overall_rps", 100.0),
        total_requests=overrides.get("total_requests", 1000),
        successful_requests=overrides.get("successful_requests", 990),
        failed_requests=overrides.get("failed_requests", 10),
        success_rate_pct=overrides.get("success_rate_pct", 99.0),
        duration_seconds=overrides.get("duration_seconds", 10.0),
        result_json=overrides.get("result_json", None),
        run_group_id=overrides.get("run_group_id", None),
        scenario_key=overrides.get("scenario_key", None),
        variant_label=overrides.get("variant_label", None),
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def _make_agent(db, **overrides):
    agent = BenchmarkAgent(
        name=overrides.get("name", "agent-1"),
        hostname=overrides.get("hostname", "bench-host"),
        ip_address=overrides.get("ip_address", "10.0.0.1"),
        status=overrides.get("status", "connected"),
        project_id=overrides.get("project_id"),
    )
    db.add(agent)
    db.commit()
    db.refresh(agent)
    return agent


def _make_target(db, cluster_id, **overrides):
    target = BenchmarkTarget(
        name=overrides.get("name", "target-a"),
        cluster_id=cluster_id,
        llm_base_url=overrides.get("llm_base_url", "http://vllm.default:8000"),
        llm_model=overrides.get("llm_model", "tinyllama"),
        llm_namespace=overrides.get("llm_namespace", "default"),
        llm_endpoint=overrides.get("llm_endpoint", "/v1/chat/completions"),
        proxy_namespace=overrides.get("proxy_namespace", "perf-proxies"),
        status=overrides.get("status", "active"),
    )
    db.add(target)
    db.commit()
    db.refresh(target)
    return target


def _make_proxy(db, target_id, **overrides):
    proxy = ProxyDeployment(
        target_id=target_id,
        proxy_type=overrides.get("proxy_type", "envoy"),
        status=overrides.get("status", "ready"),
        status_message=overrides.get("status_message", "Proxy ready"),
        proxy_url=overrides.get("proxy_url", "http://envoy.perf-proxies:10080"),
        celery_task_id=overrides.get("celery_task_id", None),
    )
    db.add(proxy)
    db.commit()
    db.refresh(proxy)
    return proxy


# ---------------------------------------------------------------------------
# Minimal valid BenchmarkResultPush payload
# ---------------------------------------------------------------------------


def _result_push_payload(**overrides):
    """Return a minimal valid payload for POST /api/benchmarks/results."""
    base = {
        "result_id": "test-result-001",
        "result_version": "1.0",
        "labels": {"proxy": "envoy", "model": "tinyllama", "base_url": "http://vllm:8000"},
        "tags": {},
        "run_start": "2026-03-19T00:00:00Z",
        "run_end": "2026-03-19T00:01:00Z",
        "duration_seconds": 60.0,
        "duration_minutes": 1.0,
        "config": {"tool": "aiperf", "url": "http://vllm:8000", "model": "tinyllama"},
        "total_requests": 100,
        "successful": 95,
        "failed": 5,
        "success_rate_pct": 95.0,
        "total_input_tokens": 5000,
        "total_output_tokens": 10000,
        "avg_input_tokens": 50.0,
        "avg_output_tokens": 100.0,
        "latency": {"p50": 0.05, "p99": 0.15, "min": 0.01, "max": 0.5, "avg": 0.08},
        "throughput": {"overall_rps": 10.0, "peak_rps": 15.0, "gen_tokens_per_sec": 500.0},
        "phases": {"profiling": {"requests": 100, "successful": 95, "failed": 5, "duration_seconds": 60.0}},
    }
    base.update(overrides)
    return base


def _aiperf_raw_payload():
    """Return a minimal raw aiperf export JSON for POST /api/benchmarks/results/aiperf."""
    return {
        "benchmark_id": "aiperf-raw-001",
        "schema_version": "1.0",
        "request_latency": {
            "avg": 50.0,
            "min": 10.0,
            "p25": 30.0,
            "p50": 45.0,
            "p75": 60.0,
            "p90": 70.0,
            "p95": 80.0,
            "p99": 150.0,
            "max": 200.0,
        },
        "request_throughput": {"avg": 20.0},
        "output_token_throughput": {"avg": 300.0},
        "request_count": {"avg": 50},
        "time_to_first_token": {"avg": 0.01},
        "inter_token_latency": {"avg": 0.005},
        "output_sequence_length": {"avg": 100},
        "input_sequence_length": {"avg": 50},
        "benchmark_duration": {"avg": 30.0},
        "config": {"url": "http://vllm:8000", "model": "tinyllama"},
    }


# ============================================================================
# 1. Result Ingestion
# ============================================================================


class TestIngestBenchmarkResult:
    """POST /api/benchmarks/results — ingest canonical result push.

    No route-level auth dep — any authenticated user can push results.
    """

    def test_happy_path(self, client, operator_headers, db):
        payload = _result_push_payload()
        resp = client.post("/api/benchmarks/results", json=payload, headers=operator_headers)
        assert resp.status_code == 201
        data = resp.json()
        assert "id" in data
        assert "run_id" in data
        assert data["proxy"] == "envoy"
        assert data["model"] == "tinyllama"
        assert data["status"] == "completed"

    def test_requires_valid_token(self, client, db, monkeypatch):
        """When BENCHMARK_AGENT_AUTH_REQUIRED is ON, unauthenticated requests are rejected."""
        monkeypatch.setattr("routes.benchmarks.settings.BENCHMARK_AGENT_AUTH_REQUIRED", True)
        resp = client.post("/api/benchmarks/results", json=_result_push_payload())
        assert resp.status_code in (400, 401)

    def test_response_contract(self, client, operator_headers, db):
        resp = client.post("/api/benchmarks/results", json=_result_push_payload(), headers=operator_headers)
        data = resp.json()
        expected_keys = {"id", "run_id", "proxy", "model", "status"}
        assert expected_keys <= set(data.keys())

    def test_config_id_linkage_sets_on_run(self, client, operator_headers, db):
        """Pushing a result with a valid config_id links the run to that config."""
        cfg = _make_config(db, name="linkage-cfg")
        payload = _result_push_payload(config_id=cfg.id)
        resp = client.post("/api/benchmarks/results", json=payload, headers=operator_headers)
        assert resp.status_code == 201
        data = resp.json()
        assert data["config_id"] == cfg.id

    def test_stale_target_id_is_nulled_defensively(self, client, operator_headers, db):
        """Pushing with a non-existent target_id must NOT error — target_id is silently set to None."""
        payload = _result_push_payload(target_id=999999)
        resp = client.post("/api/benchmarks/results", json=payload, headers=operator_headers)
        assert resp.status_code == 201
        data = resp.json()
        assert data["target_id"] is None


class TestIngestAiperfResult:
    """POST /api/benchmarks/results/aiperf — ingest raw aiperf JSON."""

    def test_happy_path(self, client, operator_headers, db):
        resp = client.post(
            "/api/benchmarks/results/aiperf?proxy=envoy&model=tinyllama",
            json=_aiperf_raw_payload(),
            headers=operator_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["proxy"] == "envoy"
        assert data["model"] == "tinyllama"
        assert data["status"] == "completed"

    def test_requires_valid_token(self, client, db, monkeypatch):
        monkeypatch.setattr("routes.benchmarks.settings.BENCHMARK_AGENT_AUTH_REQUIRED", True)
        resp = client.post("/api/benchmarks/results/aiperf", json=_aiperf_raw_payload())
        assert resp.status_code in (400, 401)

    def test_response_contract(self, client, operator_headers, db):
        resp = client.post("/api/benchmarks/results/aiperf", json=_aiperf_raw_payload(), headers=operator_headers)
        data = resp.json()
        expected_keys = {"id", "run_id", "proxy", "model", "status"}
        assert expected_keys <= set(data.keys())


class TestIngestAiperfResultRealExport:
    """POST /api/benchmarks/results/aiperf — exercises the REAL aiperf 0.10.0 fixture
    and the 4 new linkage query params (target_id, config_id, proxy_deployment_id,
    dataset_name).
    """

    def test_real_export_model_url_timestamps_populated(self, client, operator_headers, db):
        """Fix latent transform bug: input_config/start_time/end_time keys must be read.

        The legacy payload uses "config"/"run_start"/"run_end"; the real 0.10.0 export
        uses "input_config"/"start_time"/"end_time". After the fix, model, url, and
        timestamps must all be non-empty/non-"unknown".
        """
        resp = client.post(
            "/api/benchmarks/results/aiperf?proxy=bnk",
            json=_REAL_AIPERF_EXPORT,
            headers=operator_headers,
        )
        assert resp.status_code == 201
        run_id = resp.json()["run_id"]

        run = db.query(BenchmarkRun).filter(BenchmarkRun.id == run_id).first()
        assert run is not None

        # model comes from input_config.models.items[0].name
        assert run.model == "llama3"

        # base_url comes from input_config.endpoint.urls[0]
        assert run.base_url == "http://10.0.10.108"

        # started_at / completed_at populated from start_time / end_time
        assert run.started_at is not None
        assert run.completed_at is not None

        # result_json must have correct timestamps (not empty strings)
        rj = run.result_json or {}
        assert rj.get("run_start", "") != ""
        assert rj.get("run_end", "") != ""

    def test_real_export_http_timing_block_present(self, client, operator_headers, db):
        """http_timing block is built from the 5 http_req_* distribution fields."""
        resp = client.post(
            "/api/benchmarks/results/aiperf",
            json=_REAL_AIPERF_EXPORT,
            headers=operator_headers,
        )
        assert resp.status_code == 201
        run = db.query(BenchmarkRun).filter(BenchmarkRun.id == resp.json()["run_id"]).first()
        rj = run.result_json or {}
        assert "http_timing" in rj
        ht = rj["http_timing"]
        for key in (
            "http_req_blocked",
            "http_req_dns_lookup",
            "http_req_connecting",
            "http_req_waiting",
            "http_req_sending",
        ):
            assert key in ht

    def test_real_export_telemetry_block_present(self, client, operator_headers, db):
        """telemetry block is populated from telemetry_data in the export."""
        resp = client.post(
            "/api/benchmarks/results/aiperf",
            json=_REAL_AIPERF_EXPORT,
            headers=operator_headers,
        )
        assert resp.status_code == 201
        run = db.query(BenchmarkRun).filter(BenchmarkRun.id == resp.json()["run_id"]).first()
        rj = run.result_json or {}
        assert "telemetry" in rj
        assert "summary" in rj["telemetry"]

    def test_real_export_usage_block_present(self, client, operator_headers, db):
        """usage block built from usage_prompt_tokens / usage_completion_tokens."""
        resp = client.post(
            "/api/benchmarks/results/aiperf",
            json=_REAL_AIPERF_EXPORT,
            headers=operator_headers,
        )
        assert resp.status_code == 201
        run = db.query(BenchmarkRun).filter(BenchmarkRun.id == resp.json()["run_id"]).first()
        rj = run.result_json or {}
        assert "usage" in rj
        assert "prompt_tokens" in rj["usage"]
        assert "completion_tokens" in rj["usage"]

    def test_linkage_params_set_fk_columns_when_rows_exist(self, client, operator_headers, make_k8s_cluster, db):
        """target_id / config_id / proxy_deployment_id are written to the run row
        when the referenced rows exist, and dataset_name lands in result_json.
        """
        cluster = make_k8s_cluster(name="aiperf-link-cluster")
        target = _make_target(db, cluster.id, name="aiperf-link-target")
        cfg = _make_config(db, name="aiperf-link-config")
        proxy = _make_proxy(db, target.id, proxy_type="bnk")

        url = (
            f"/api/benchmarks/results/aiperf"
            f"?proxy=bnk"
            f"&target_id={target.id}"
            f"&config_id={cfg.id}"
            f"&proxy_deployment_id={proxy.id}"
            f"&dataset_name=synthetic-512-128"
        )
        resp = client.post(url, json=_REAL_AIPERF_EXPORT, headers=operator_headers)
        assert resp.status_code == 201
        run_id = resp.json()["run_id"]

        db.expire_all()
        run = db.query(BenchmarkRun).filter(BenchmarkRun.id == run_id).first()
        assert run.target_id == target.id
        assert run.config_id == cfg.id
        assert run.proxy_deployment_id == proxy.id

        # dataset_name stored in result_json
        rj = run.result_json or {}
        assert rj.get("dataset_name") == "synthetic-512-128"

    def test_linkage_params_gracefully_null_when_rows_missing(self, client, operator_headers, db):
        """Non-existent FK IDs are silently dropped — ingestion must succeed."""
        url = (
            "/api/benchmarks/results/aiperf"
            "?proxy=bnk"
            "&target_id=99999"
            "&config_id=99999"
            "&proxy_deployment_id=99999"
            "&dataset_name=ghost-dataset"
        )
        resp = client.post(url, json=_REAL_AIPERF_EXPORT, headers=operator_headers)
        assert resp.status_code == 201
        run_id = resp.json()["run_id"]

        db.expire_all()
        run = db.query(BenchmarkRun).filter(BenchmarkRun.id == run_id).first()
        # FK columns nulled out by defensive resolution
        assert run.target_id is None
        assert run.config_id is None
        assert run.proxy_deployment_id is None
        # dataset_name still persisted in result_json (it's just a string, no FK)
        rj = run.result_json or {}
        assert rj.get("dataset_name") == "ghost-dataset"

    def test_old_format_still_works_via_fallback(self, client, operator_headers, db):
        """Legacy payload with 'config'/'run_start'/'run_end' still ingests correctly."""
        resp = client.post(
            "/api/benchmarks/results/aiperf?proxy=envoy&model=tinyllama",
            json=_aiperf_raw_payload(),
            headers=operator_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["model"] == "tinyllama"
        assert data["status"] == "completed"


# ============================================================================
# 2. Config CRUD
# ============================================================================


class TestListBenchmarkConfigs:
    """GET /api/benchmarks/configs — list saved configs (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, db):
        _make_config(db, name="cfg-1")
        _make_config(db, name="cfg-2")
        resp = client.get("/api/benchmarks/configs", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        assert len(data) >= 2

    def test_requires_auth(self, client):
        resp = client.get("/api/benchmarks/configs")
        assert resp.status_code == 401

    def test_filter_by_tool(self, client, viewer_headers, all_test_users, db):
        _make_config(db, name="cfg-aiperf", tool="aiperf")
        _make_config(db, name="cfg-llmbench", tool="llm-bench")
        resp = client.get("/api/benchmarks/configs?tool=aiperf", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert all(c["tool"] == "aiperf" for c in data)

    def test_response_contract(self, client, viewer_headers, all_test_users, db):
        _make_config(db, name="cfg-contract")
        resp = client.get("/api/benchmarks/configs", headers=viewer_headers)
        item = resp.json()[0]
        for key in ("id", "name", "tool", "config_json", "created_at", "updated_at"):
            assert key in item


class TestGetBenchmarkConfig:
    """GET /api/benchmarks/configs/{config_id} (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, db):
        cfg = _make_config(db, name="cfg-get")
        resp = client.get(f"/api/benchmarks/configs/{cfg.id}", headers=viewer_headers)
        assert resp.status_code == 200
        assert resp.json()["id"] == cfg.id
        assert resp.json()["name"] == "cfg-get"

    def test_requires_auth(self, client, db):
        cfg = _make_config(db, name="cfg-get-noauth")
        resp = client.get(f"/api/benchmarks/configs/{cfg.id}")
        assert resp.status_code == 401

    def test_not_found(self, client, viewer_headers, all_test_users, db):
        resp = client.get("/api/benchmarks/configs/99999", headers=viewer_headers)
        assert resp.status_code == 404


class TestCreateBenchmarkConfig:
    """POST /api/benchmarks/configs (require_operator)."""

    def test_happy_path(self, client, operator_headers, db):
        payload = {
            "name": "new-config",
            "tool": "aiperf",
            "config_json": {"url": "http://vllm.default:8000"},
        }
        resp = client.post("/api/benchmarks/configs", json=payload, headers=operator_headers)
        assert resp.status_code == 201
        data = resp.json()
        assert data["name"] == "new-config"
        assert data["tool"] == "aiperf"
        assert "id" in data

    def test_requires_valid_token(self, client, db):
        payload = {"name": "pub-config", "config_json": {"url": "http://x"}}
        resp = client.post("/api/benchmarks/configs", json=payload)
        assert resp.status_code == 401

    def test_duplicate_name_conflict(self, client, operator_headers, db):
        _make_config(db, name="dup-cfg")
        payload = {"name": "dup-cfg", "config_json": {"url": "http://x"}}
        resp = client.post("/api/benchmarks/configs", json=payload, headers=operator_headers)
        assert resp.status_code == 409

    def test_response_contract(self, client, operator_headers, db):
        payload = {"name": "contract-cfg", "config_json": {"url": "http://x"}}
        resp = client.post("/api/benchmarks/configs", json=payload, headers=operator_headers)
        data = resp.json()
        for key in ("id", "name", "tool", "config_json", "created_at", "updated_at"):
            assert key in data


class TestUpdateBenchmarkConfig:
    """PUT /api/benchmarks/configs/{config_id} (require_operator)."""

    def test_happy_path(self, client, operator_headers, db):
        cfg = _make_config(db, name="cfg-update")
        resp = client.put(
            f"/api/benchmarks/configs/{cfg.id}",
            json={"name": "cfg-updated", "config_json": {"url": "http://new"}},
            headers=operator_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["name"] == "cfg-updated"

    def test_requires_valid_token(self, client, db):
        cfg = _make_config(db, name="cfg-update-noauth")
        resp = client.put(f"/api/benchmarks/configs/{cfg.id}", json={"description": "hi"})
        assert resp.status_code == 401

    def test_not_found(self, client, operator_headers, db):
        resp = client.put("/api/benchmarks/configs/99999", json={"name": "x"}, headers=operator_headers)
        assert resp.status_code == 404


class TestDeleteBenchmarkConfig:
    """DELETE /api/benchmarks/configs/{config_id} (require_operator)."""

    def test_happy_path(self, client, operator_headers, db):
        cfg = _make_config(db, name="cfg-del")
        resp = client.delete(f"/api/benchmarks/configs/{cfg.id}", headers=operator_headers)
        assert resp.status_code == 204

    def test_requires_valid_token(self, client, db):
        cfg = _make_config(db, name="cfg-del-noauth")
        resp = client.delete(f"/api/benchmarks/configs/{cfg.id}")
        assert resp.status_code == 401

    def test_not_found(self, client, operator_headers, db):
        resp = client.delete("/api/benchmarks/configs/99999", headers=operator_headers)
        assert resp.status_code == 404


# ============================================================================
# 3. Run Endpoints
# ============================================================================


class TestListBenchmarkRuns:
    """GET /api/benchmarks/runs (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, db):
        _make_run(db)
        resp = client.get("/api/benchmarks/runs", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert "runs" in data
        assert "total" in data
        assert "limit" in data
        assert "offset" in data
        assert len(data["runs"]) >= 1

    def test_requires_auth(self, client):
        resp = client.get("/api/benchmarks/runs")
        assert resp.status_code == 401

    def test_filter_by_proxy(self, client, viewer_headers, all_test_users, db):
        _make_run(db, proxy="envoy", model="m1")
        _make_run(db, proxy="nginx", model="m2")
        resp = client.get("/api/benchmarks/runs?proxy=envoy", headers=viewer_headers)
        data = resp.json()
        assert all(r["proxy"] == "envoy" for r in data["runs"])

    def test_response_contract(self, client, viewer_headers, all_test_users, db):
        _make_run(db)
        resp = client.get("/api/benchmarks/runs", headers=viewer_headers)
        data = resp.json()
        assert set(data.keys()) == {"runs", "total", "limit", "offset"}
        if data["runs"]:
            run = data["runs"][0]
            for key in (
                "id",
                "tool",
                "proxy",
                "model",
                "base_url",
                "status",
                "latency_p50",
                "latency_p99",
                "overall_rps",
                "created_at",
            ):
                assert key in run


class TestGetBenchmarkRun:
    """GET /api/benchmarks/runs/{run_id} (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, db):
        run = _make_run(db)
        resp = client.get(f"/api/benchmarks/runs/{run.id}", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == run.id
        assert data["proxy"] == "nodeport"

    def test_requires_auth(self, client, db):
        run = _make_run(db)
        resp = client.get(f"/api/benchmarks/runs/{run.id}")
        assert resp.status_code == 401

    def test_not_found(self, client, viewer_headers, all_test_users, db):
        resp = client.get("/api/benchmarks/runs/99999", headers=viewer_headers)
        assert resp.status_code == 404

    def test_detail_response_contract(self, client, viewer_headers, all_test_users, db):
        run = _make_run(db, result_json={"some": "data"})
        resp = client.get(f"/api/benchmarks/runs/{run.id}", headers=viewer_headers)
        data = resp.json()
        assert "result_json" in data
        assert "config_snapshot" in data

    def test_linkage_fk_fields_exposed_in_get_response(
        self, client, viewer_headers, all_test_users, make_k8s_cluster, db
    ):
        """GET /api/benchmarks/runs/{id} must expose target_id and proxy_deployment_id.

        The FK columns are populated by the aiperf ingest route (via linkage query
        params). This test verifies that the run response schema serialises them so
        the linkage is visible to the UI / API consumers — the root cause of PRD-11
        linkage being invisible despite the DB columns being set.
        """
        cluster = make_k8s_cluster(name="run-linkage-cluster")
        target = _make_target(db, cluster.id, name="run-linkage-target")
        proxy = _make_proxy(db, target.id, proxy_type="bnk")

        run = _make_run(db, target_id=target.id)
        # Patch proxy_deployment_id directly — _make_run doesn't expose it yet
        run.proxy_deployment_id = proxy.id
        db.commit()
        db.refresh(run)

        resp = client.get(f"/api/benchmarks/runs/{run.id}", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()

        assert data["target_id"] == target.id
        assert data["proxy_deployment_id"] == proxy.id


class TestCreateBenchmarkRun:
    """POST /api/benchmarks/runs — no route-level auth dep."""

    def test_happy_path(self, client, operator_headers, db):
        payload = {
            "tool": "aiperf",
            "proxy": "envoy",
            "model": "tinyllama",
            "base_url": "http://vllm:8000",
        }
        resp = client.post("/api/benchmarks/runs", json=payload, headers=operator_headers)
        assert resp.status_code == 201
        data = resp.json()
        assert data["model"] == "tinyllama"
        assert data["status"] == "pending"

    def test_requires_valid_token(self, client, db):
        payload = {"model": "t", "base_url": "http://x"}
        resp = client.post("/api/benchmarks/runs", json=payload)
        assert resp.status_code == 401

    def test_response_contract(self, client, operator_headers, db):
        payload = {"model": "t2", "base_url": "http://x"}
        resp = client.post("/api/benchmarks/runs", json=payload, headers=operator_headers)
        data = resp.json()
        for key in ("id", "tool", "proxy", "model", "base_url", "status", "created_at"):
            assert key in data


class TestCancelBenchmarkRun:
    """POST /api/benchmarks/runs/{run_id}/cancel — no route-level auth dep."""

    def test_happy_path(self, client, operator_headers, db):
        run = _make_run(db, status="pending")
        resp = client.post(f"/api/benchmarks/runs/{run.id}/cancel", headers=operator_headers)
        assert resp.status_code == 200
        assert resp.json()["status"] == "cancelled"

    def test_requires_valid_token(self, client, db):
        run = _make_run(db, status="running")
        resp = client.post(f"/api/benchmarks/runs/{run.id}/cancel")
        assert resp.status_code == 401

    def test_cancel_terminal_run_fails(self, client, operator_headers, db):
        run = _make_run(db, status="completed")
        resp = client.post(f"/api/benchmarks/runs/{run.id}/cancel", headers=operator_headers)
        assert resp.status_code == 400

    def test_not_found(self, client, operator_headers, db):
        resp = client.post("/api/benchmarks/runs/99999/cancel", headers=operator_headers)
        assert resp.status_code == 404

    def test_cancel_dispatches_cancel_command_to_agent(self, client, operator_headers, db):
        # Regression: cancel must terminate the agent's aiperf, not just flip the
        # DB row — otherwise the run shows "cancelled" while load keeps running.
        agent = _make_agent(db, name="cancel-agent", status="connected")
        run = _make_run(db, status="running", agent_id=agent.id)
        with patch("routes.benchmarks.dispatch_to_agent", return_value=True) as mock_dispatch:
            resp = client.post(f"/api/benchmarks/runs/{run.id}/cancel", headers=operator_headers)
        assert resp.status_code == 200
        assert resp.json()["status"] == "cancelled"
        mock_dispatch.assert_called_once_with(agent.id, {"type": "cancel", "run_id": run.id})

    def test_cancel_run_without_agent_does_not_dispatch(self, client, operator_headers, db):
        run = _make_run(db, status="pending", agent_id=None)
        with patch("routes.benchmarks.dispatch_to_agent") as mock_dispatch:
            resp = client.post(f"/api/benchmarks/runs/{run.id}/cancel", headers=operator_headers)
        assert resp.status_code == 200
        mock_dispatch.assert_not_called()


class TestDeleteBenchmarkRun:
    """DELETE /api/benchmarks/runs/{run_id} — no route-level auth dep."""

    def test_happy_path(self, client, operator_headers, db):
        run = _make_run(db, status="completed")
        resp = client.delete(f"/api/benchmarks/runs/{run.id}", headers=operator_headers)
        assert resp.status_code == 204

    def test_requires_valid_token(self, client, db):
        run = _make_run(db, status="failed")
        resp = client.delete(f"/api/benchmarks/runs/{run.id}")
        assert resp.status_code == 401

    def test_cannot_delete_running(self, client, operator_headers, db):
        run = _make_run(db, status="running")
        resp = client.delete(f"/api/benchmarks/runs/{run.id}", headers=operator_headers)
        assert resp.status_code == 400

    def test_not_found(self, client, operator_headers, db):
        resp = client.delete("/api/benchmarks/runs/99999", headers=operator_headers)
        assert resp.status_code == 404


class TestSetBenchmarkRunBaseline:
    """POST /api/benchmarks/runs/{run_id}/baseline (require_operator)."""

    def test_happy_path(self, client, operator_headers, db, make_k8s_cluster):
        target = _make_target(db, cluster_id=make_k8s_cluster(name="baseline-happy-cluster").id)
        run = _make_run(db, target_id=target.id, status="completed")
        resp = client.post(f"/api/benchmarks/runs/{run.id}/baseline", headers=operator_headers)
        assert resp.status_code == 200
        assert resp.json()["is_baseline"] is True

    def test_rejects_missing_target_id(self, client, operator_headers, db):
        run = _make_run(db, status="completed")
        resp = client.post(f"/api/benchmarks/runs/{run.id}/baseline", headers=operator_headers)
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "MISSING_TARGET_ID"

    def test_requires_valid_token(self, client, db):
        run = _make_run(db, status="completed")
        resp = client.post(f"/api/benchmarks/runs/{run.id}/baseline")
        assert resp.status_code == 401

    def test_replaces_previous_baseline_in_same_context(self, client, operator_headers, db, make_k8s_cluster):
        target = _make_target(db, cluster_id=make_k8s_cluster(name="baseline-replace-cluster").id)
        first = _make_run(db, target_id=target.id, status="completed")
        second = _make_run(db, target_id=target.id, status="completed")

        resp1 = client.post(f"/api/benchmarks/runs/{first.id}/baseline", headers=operator_headers)
        assert resp1.status_code == 200
        resp2 = client.post(f"/api/benchmarks/runs/{second.id}/baseline", headers=operator_headers)
        assert resp2.status_code == 200

        db.refresh(first)
        db.refresh(second)
        assert first.is_baseline is False
        assert second.is_baseline is True

    def test_non_completed_run_returns_400(self, client, operator_headers, db, make_k8s_cluster):
        target = _make_target(db, cluster_id=make_k8s_cluster(name="baseline-running-cluster").id)
        run = _make_run(db, target_id=target.id, status="running")
        resp = client.post(f"/api/benchmarks/runs/{run.id}/baseline", headers=operator_headers)
        assert resp.status_code == 400

    def test_not_found(self, client, operator_headers, db):
        resp = client.post("/api/benchmarks/runs/99999/baseline", headers=operator_headers)
        assert resp.status_code == 404


class TestUnsetBenchmarkRunBaseline:
    """DELETE /api/benchmarks/runs/{run_id}/baseline (require_operator)."""

    def test_happy_path(self, client, operator_headers, db, make_k8s_cluster):
        target = _make_target(db, cluster_id=make_k8s_cluster(name="unset-baseline-cluster").id)
        run = _make_run(db, target_id=target.id, status="completed")
        client.post(f"/api/benchmarks/runs/{run.id}/baseline", headers=operator_headers)
        resp = client.delete(f"/api/benchmarks/runs/{run.id}/baseline", headers=operator_headers)
        assert resp.status_code == 200
        assert resp.json()["is_baseline"] is False

    def test_requires_valid_token(self, client, db):
        run = _make_run(db, status="completed")
        resp = client.delete(f"/api/benchmarks/runs/{run.id}/baseline")
        assert resp.status_code == 401

    def test_not_found(self, client, operator_headers, db):
        resp = client.delete("/api/benchmarks/runs/99999/baseline", headers=operator_headers)
        assert resp.status_code == 404


# ============================================================================
# 4. Agent Endpoints
# ============================================================================


class TestRegisterBenchmarkAgent:
    """POST /api/benchmarks/agents — no route-level auth dep."""

    def test_happy_path(self, client, operator_headers, db):
        payload = {"name": "new-agent", "hostname": "host-01", "ip_address": "10.0.0.5"}
        resp = client.post("/api/benchmarks/agents", json=payload, headers=operator_headers)
        assert resp.status_code == 201
        data = resp.json()
        assert data["name"] == "new-agent"
        assert data["status"] == "disconnected"  # connected only once its WebSocket opens

    def test_requires_valid_token(self, client, db, monkeypatch):
        monkeypatch.setattr("routes.benchmarks.settings.BENCHMARK_AGENT_AUTH_REQUIRED", True)
        resp = client.post("/api/benchmarks/agents", json={"name": "noauth-agent"})
        assert resp.status_code in (400, 401)

    def test_upsert_existing_agent(self, client, operator_headers, db):
        _make_agent(db, name="upsert-agent", hostname="old-host", status="disconnected")
        payload = {"name": "upsert-agent", "hostname": "new-host"}
        resp = client.post("/api/benchmarks/agents", json=payload, headers=operator_headers)
        assert resp.status_code == 201
        data = resp.json()
        assert data["hostname"] == "new-host"
        assert data["status"] == "disconnected"  # registering does not claim a live connection

    def test_response_contract(self, client, operator_headers, db):
        resp = client.post("/api/benchmarks/agents", json={"name": "contract-agent"}, headers=operator_headers)
        data = resp.json()
        for key in ("id", "name", "hostname", "ip_address", "status", "created_at", "updated_at"):
            assert key in data


class TestListBenchmarkAgents:
    """GET /api/benchmarks/agents (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, db):
        _make_agent(db, name="agent-list-1")
        _make_agent(db, name="agent-list-2")
        resp = client.get("/api/benchmarks/agents", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        assert len(data) >= 2

    def test_requires_auth(self, client):
        resp = client.get("/api/benchmarks/agents")
        assert resp.status_code == 401

    def test_response_contract(self, client, viewer_headers, all_test_users, db):
        _make_agent(db, name="agent-contract")
        resp = client.get("/api/benchmarks/agents", headers=viewer_headers)
        item = resp.json()[0]
        for key in ("id", "name", "status", "created_at"):
            assert key in item


class TestGetBenchmarkAgent:
    """GET /api/benchmarks/agents/{agent_id} (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, db):
        agent = _make_agent(db, name="agent-get")
        resp = client.get(f"/api/benchmarks/agents/{agent.id}", headers=viewer_headers)
        assert resp.status_code == 200
        assert resp.json()["name"] == "agent-get"

    def test_requires_auth(self, client, db):
        agent = _make_agent(db, name="agent-get-noauth")
        resp = client.get(f"/api/benchmarks/agents/{agent.id}")
        assert resp.status_code == 401

    def test_not_found(self, client, viewer_headers, all_test_users, db):
        resp = client.get("/api/benchmarks/agents/99999", headers=viewer_headers)
        assert resp.status_code == 404


class TestUpdateBenchmarkAgent:
    """PATCH /api/benchmarks/agents/{agent_id} (require_operator)."""

    def test_update_name_and_connected_projects(self, client, operator_headers, db):
        agent = _make_agent(db, name="agent-edit-orig")
        resp = client.patch(
            f"/api/benchmarks/agents/{agent.id}",
            json={
                "name": "agent-edit-renamed",
                "connected_projects": ["proj-a", "proj-b"],
                "tags": {"custom_tag": "active"},
            },
            headers=operator_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "agent-edit-renamed"
        assert data["connected_projects"] == ["proj-a", "proj-b"]
        assert data["tags"]["custom_tag"] == "active"

    def test_duplicate_name_conflict(self, client, operator_headers, db):
        _make_agent(db, name="agent-taken")
        agent2 = _make_agent(db, name="agent-to-rename")
        resp = client.patch(
            f"/api/benchmarks/agents/{agent2.id}",
            json={"name": "agent-taken"},
            headers=operator_headers,
        )
        assert resp.status_code == 409

    def test_not_found(self, client, operator_headers, db):
        resp = client.patch(
            "/api/benchmarks/agents/99999",
            json={"name": "agent-nonexistent"},
            headers=operator_headers,
        )
        assert resp.status_code == 404


class TestDeleteBenchmarkAgent:
    """DELETE /api/benchmarks/agents/{agent_id} — no route-level auth dep."""

    def test_happy_path(self, client, admin_headers, sample_user, db):
        agent = _make_agent(db, name="agent-del")
        resp = client.delete(f"/api/benchmarks/agents/{agent.id}", headers=admin_headers)
        assert resp.status_code == 204

    def test_requires_valid_token(self, client, db):
        agent = _make_agent(db, name="agent-del-noauth")
        resp = client.delete(f"/api/benchmarks/agents/{agent.id}")
        assert resp.status_code == 401

    def test_not_found(self, client, operator_headers, db):
        resp = client.delete("/api/benchmarks/agents/99999", headers=operator_headers)
        assert resp.status_code == 404


# ============================================================================
# 5. Comparison & Summary
# ============================================================================


class TestCompareBenchmarkRuns:
    """POST /api/benchmarks/compare (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, db):
        r1 = _make_run(db, proxy="envoy", model="m1")
        r2 = _make_run(db, proxy="nginx", model="m2")
        resp = client.post(
            "/api/benchmarks/compare",
            json={"run_ids": [r1.id, r2.id]},
            headers=viewer_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "runs" in data
        assert "winners" in data
        assert len(data["runs"]) == 2

    def test_requires_auth(self, client, db):
        r1 = _make_run(db, model="c1")
        r2 = _make_run(db, model="c2")
        resp = client.post(
            "/api/benchmarks/compare",
            json={"run_ids": [r1.id, r2.id]},
        )
        assert resp.status_code == 401

    def test_missing_run_returns_404(self, client, viewer_headers, all_test_users, db):
        r1 = _make_run(db, model="c3")
        resp = client.post(
            "/api/benchmarks/compare",
            json={"run_ids": [r1.id, 99999]},
            headers=viewer_headers,
        )
        assert resp.status_code == 404

    def test_response_contract(self, client, viewer_headers, all_test_users, db):
        r1 = _make_run(db, proxy="envoy", model="mc1")
        r2 = _make_run(db, proxy="nginx", model="mc2")
        resp = client.post(
            "/api/benchmarks/compare",
            json={"run_ids": [r1.id, r2.id]},
            headers=viewer_headers,
        )
        data = resp.json()
        run_entry = data["runs"][0]
        for key in ("run_id", "proxy", "model", "tool", "status", "latency_p50", "latency_p99", "overall_rps"):
            assert key in run_entry


class TestBenchmarkTrends:
    """GET /api/benchmarks/trends (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, db, make_k8s_cluster):
        target = _make_target(db, cluster_id=make_k8s_cluster(name="trends-cluster").id)
        _make_run(db, target_id=target.id, status="completed")
        _make_run(db, target_id=target.id, status="completed")

        resp = client.get(
            "/api/benchmarks/trends",
            params={"target_id": target.id},
            headers=viewer_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["points"]) == 2
        assert data["baseline_run_id"] is None

    def test_requires_auth(self, client, db):
        resp = client.get("/api/benchmarks/trends")
        assert resp.status_code == 401

    def test_filters_by_scenario_key(self, client, viewer_headers, all_test_users, db, make_k8s_cluster):
        target = _make_target(db, cluster_id=make_k8s_cluster(name="trends-scenario-cluster").id)
        matching = _make_run(db, target_id=target.id, status="completed", scenario_key="prefix-cache")
        _make_run(db, target_id=target.id, status="completed", scenario_key="burst")

        resp = client.get(
            "/api/benchmarks/trends",
            params={"target_id": target.id, "scenario_key": "prefix-cache"},
            headers=viewer_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert [p["id"] for p in data["points"]] == [matching.id]

    def test_includes_baseline_flag(
        self, client, viewer_headers, operator_headers, all_test_users, db, make_k8s_cluster
    ):
        target = _make_target(db, cluster_id=make_k8s_cluster(name="trends-baseline-cluster").id)
        run = _make_run(db, target_id=target.id, status="completed")
        client.post(f"/api/benchmarks/runs/{run.id}/baseline", headers=operator_headers)

        resp = client.get(
            "/api/benchmarks/trends",
            params={"target_id": target.id},
            headers=viewer_headers,
        )
        data = resp.json()
        assert data["baseline_run_id"] == run.id
        assert data["points"][0]["is_baseline"] is True

    def test_limit_out_of_bounds_returns_422(self, client, viewer_headers, all_test_users, db):
        resp = client.get(
            "/api/benchmarks/trends",
            params={"limit": 501},
            headers=viewer_headers,
        )
        assert resp.status_code == 422

    def test_limit_below_minimum_returns_422(self, client, viewer_headers, all_test_users, db):
        resp = client.get(
            "/api/benchmarks/trends",
            params={"limit": 0},
            headers=viewer_headers,
        )
        assert resp.status_code == 422


class TestBenchmarkSummary:
    """GET /api/benchmarks/summary (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, db):
        _make_run(db)
        resp = client.get("/api/benchmarks/summary", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_runs"] >= 1

    def test_requires_auth(self, client):
        resp = client.get("/api/benchmarks/summary")
        assert resp.status_code == 401

    def test_empty_db_returns_zeroes(self, client, viewer_headers, all_test_users, db):
        resp = client.get("/api/benchmarks/summary", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_runs"] >= 0

    def test_response_contract(self, client, viewer_headers, all_test_users, db):
        resp = client.get("/api/benchmarks/summary", headers=viewer_headers)
        data = resp.json()
        for key in (
            "total_runs",
            "completed_runs",
            "failed_runs",
            "running_count",
            "avg_latency_p50",
            "avg_rps",
            "avg_success_rate",
            "last_run_at",
            "runs_last_7d",
            "runs_by_proxy",
            "runs_by_tool",
        ):
            assert key in data


# ============================================================================
# 6. Benchmark Target Endpoints
# ============================================================================


class TestListBenchmarkTargets:
    """GET /api/benchmarks/targets (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-list-cluster")
        _make_target(db, cluster.id, name="tgt-list-1")
        _make_target(db, cluster.id, name="tgt-list-2")
        resp = client.get("/api/benchmarks/targets", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert "targets" in data
        assert "total" in data
        assert data["total"] >= 2

    def test_requires_auth(self, client):
        resp = client.get("/api/benchmarks/targets")
        assert resp.status_code == 401

    def test_filter_by_cluster_id(self, client, viewer_headers, all_test_users, make_k8s_cluster, db):
        c1 = make_k8s_cluster(name="tgt-filter-c1")
        c2 = make_k8s_cluster(name="tgt-filter-c2")
        _make_target(db, c1.id, name="tgt-c1")
        _make_target(db, c2.id, name="tgt-c2")
        resp = client.get(f"/api/benchmarks/targets?cluster_id={c1.id}", headers=viewer_headers)
        data = resp.json()
        assert all(t["cluster_id"] == c1.id for t in data["targets"])

    def test_filter_by_name(self, client, viewer_headers, all_test_users, make_k8s_cluster, db):
        c1 = make_k8s_cluster(name="tgt-name-c1")
        c2 = make_k8s_cluster(name="tgt-name-c2")
        _make_target(db, c1.id, name="shared-tgt")
        _make_target(db, c2.id, name="shared-tgt")
        _make_target(db, c1.id, name="other-tgt")

        resp = client.get("/api/benchmarks/targets?name=shared-tgt", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 2
        assert len(data["targets"]) == 2
        assert all(t["name"] == "shared-tgt" for t in data["targets"])

        resp2 = client.get(f"/api/benchmarks/targets?cluster_id={c1.id}&name=shared-tgt", headers=viewer_headers)
        assert resp2.status_code == 200
        data2 = resp2.json()
        assert data2["total"] == 1
        assert data2["targets"][0]["cluster_id"] == c1.id
        assert data2["targets"][0]["name"] == "shared-tgt"
        assert data2["targets"][0]["cluster_name"] == "tgt-name-c1"

    def test_response_contract(self, client, viewer_headers, all_test_users, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-contract-cluster")
        _make_target(db, cluster.id, name="tgt-contract")
        resp = client.get("/api/benchmarks/targets", headers=viewer_headers)
        item = resp.json()["targets"][0]
        for key in ("id", "name", "cluster_id", "llm_base_url", "llm_model", "status", "created_at", "updated_at"):
            assert key in item


class TestGetBenchmarkTarget:
    """GET /api/benchmarks/targets/{target_id} (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-get-cluster")
        target = _make_target(db, cluster.id, name="tgt-get")
        resp = client.get(f"/api/benchmarks/targets/{target.id}", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == target.id
        assert data["name"] == "tgt-get"

    def test_requires_auth(self, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-get-noauth-cluster")
        target = _make_target(db, cluster.id, name="tgt-get-noauth")
        resp = client.get(f"/api/benchmarks/targets/{target.id}")
        assert resp.status_code == 401

    def test_not_found(self, client, viewer_headers, all_test_users, db):
        resp = client.get("/api/benchmarks/targets/99999", headers=viewer_headers)
        assert resp.status_code == 404

    def test_detail_includes_proxy_deployments(self, client, viewer_headers, all_test_users, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-detail-cluster")
        target = _make_target(db, cluster.id, name="tgt-detail")
        _make_proxy(db, target.id, proxy_type="envoy")
        resp = client.get(f"/api/benchmarks/targets/{target.id}", headers=viewer_headers)
        data = resp.json()
        assert "proxy_deployments" in data
        assert len(data["proxy_deployments"]) >= 1


class TestCreateBenchmarkTarget:
    """POST /api/benchmarks/targets — no route-level auth dep."""

    def test_happy_path(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-create-cluster")
        payload = {
            "name": "new-target",
            "cluster_id": cluster.id,
            "llm_base_url": "http://vllm:8000",
            "llm_model": "tinyllama",
        }
        resp = client.post("/api/benchmarks/targets", json=payload, headers=operator_headers)
        assert resp.status_code == 201
        data = resp.json()
        assert data["name"] == "new-target"
        assert data["cluster_id"] == cluster.id

    def test_requires_valid_token(self, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-noauth-cluster")
        payload = {
            "name": "noauth-target",
            "cluster_id": cluster.id,
            "llm_base_url": "http://x",
            "llm_model": "m",
        }
        resp = client.post("/api/benchmarks/targets", json=payload)
        assert resp.status_code == 401

    def test_duplicate_name_conflict(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-dup-cluster")
        _make_target(db, cluster.id, name="dup-target")
        payload = {
            "name": "dup-target",
            "cluster_id": cluster.id,
            "llm_base_url": "http://x",
            "llm_model": "m",
        }
        resp = client.post("/api/benchmarks/targets", json=payload, headers=operator_headers)
        assert resp.status_code == 409

    def test_same_name_different_clusters_allowed(self, client, operator_headers, make_k8s_cluster, db):
        c1 = make_k8s_cluster(name="tgt-cross-c1")
        c2 = make_k8s_cluster(name="tgt-cross-c2")
        p1 = {
            "name": "cross-cluster-target",
            "cluster_id": c1.id,
            "llm_base_url": "http://x",
            "llm_model": "m",
        }
        p2 = {
            "name": "cross-cluster-target",
            "cluster_id": c2.id,
            "llm_base_url": "http://y",
            "llm_model": "m",
        }
        r1 = client.post("/api/benchmarks/targets", json=p1, headers=operator_headers)
        assert r1.status_code == 201
        assert r1.json()["cluster_name"] == "tgt-cross-c1"

        r2 = client.post("/api/benchmarks/targets", json=p2, headers=operator_headers)
        assert r2.status_code == 201
        assert r2.json()["cluster_name"] == "tgt-cross-c2"

    def test_invalid_cluster_id(self, client, operator_headers, db):
        payload = {
            "name": "bad-cluster-target",
            "cluster_id": 99999,
            "llm_base_url": "http://x",
            "llm_model": "m",
        }
        resp = client.post("/api/benchmarks/targets", json=payload, headers=operator_headers)
        assert resp.status_code == 404

    def test_response_contract(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-contract-create-cluster")
        payload = {
            "name": "contract-target",
            "cluster_id": cluster.id,
            "llm_base_url": "http://x",
            "llm_model": "m",
        }
        resp = client.post("/api/benchmarks/targets", json=payload, headers=operator_headers)
        data = resp.json()
        for key in (
            "id",
            "name",
            "cluster_id",
            "llm_base_url",
            "llm_model",
            "llm_namespace",
            "llm_endpoint",
            "proxy_namespace",
            "status",
            "created_at",
            "updated_at",
        ):
            assert key in data


class TestUpdateBenchmarkTarget:
    """PUT /api/benchmarks/targets/{target_id} — no route-level auth dep."""

    def test_happy_path(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-update-cluster")
        target = _make_target(db, cluster.id, name="tgt-update")
        resp = client.put(
            f"/api/benchmarks/targets/{target.id}",
            json={"name": "tgt-updated", "llm_model": "llama-70b"},
            headers=operator_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "tgt-updated"
        assert data["llm_model"] == "llama-70b"

    def test_requires_valid_token(self, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-update-noauth-cluster")
        target = _make_target(db, cluster.id, name="tgt-update-noauth")
        resp = client.put(
            f"/api/benchmarks/targets/{target.id}",
            json={"description": "updated"},
        )
        assert resp.status_code == 401

    def test_not_found(self, client, operator_headers, db):
        resp = client.put("/api/benchmarks/targets/99999", json={"name": "x"}, headers=operator_headers)
        assert resp.status_code == 404


class TestDeleteBenchmarkTarget:
    """DELETE /api/benchmarks/targets/{target_id} — no route-level auth dep."""

    def test_happy_path(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-del-cluster")
        target = _make_target(db, cluster.id, name="tgt-del")
        resp = client.delete(f"/api/benchmarks/targets/{target.id}", headers=operator_headers)
        assert resp.status_code == 204

    def test_requires_valid_token(self, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-del-noauth-cluster")
        target = _make_target(db, cluster.id, name="tgt-del-noauth")
        resp = client.delete(f"/api/benchmarks/targets/{target.id}")
        assert resp.status_code == 401

    def test_not_found(self, client, operator_headers, db):
        resp = client.delete("/api/benchmarks/targets/99999", headers=operator_headers)
        assert resp.status_code == 404


class TestValidateBenchmarkTarget:
    """POST /api/benchmarks/targets/{target_id}/validate (require_operator)."""

    def test_happy_path(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-validate-cluster")
        target = _make_target(db, cluster.id, name="tgt-validate")
        # Raw TCP connect MUST NOT pass validation; cluster-matched agent HTTP 200 on /v1/models validates cleanly
        with patch("socket.create_connection", return_value=MagicMock()):
            bad = client.post(f"/api/benchmarks/targets/{target.id}/validate", headers=operator_headers)
        assert bad.status_code == 200
        assert bad.json()["status"] == "error"

        with patch(
            "routes.benchmarks._probe_target_via_connected_agent",
            return_value={"ok": True, "status_code": 200, "models": [target.llm_model], "message": "Agent HTTP 200 on /v1/models"},
        ):
            resp = client.post(f"/api/benchmarks/targets/{target.id}/validate", headers=operator_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "active"
        assert data["last_validated"] is not None
        assert len(data["steps"]) == 3
        assert data["detected_models"] == [target.llm_model]

    def test_requires_valid_token(self, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="tgt-validate-noauth-cluster")
        target = _make_target(db, cluster.id, name="tgt-validate-noauth")
        resp = client.post(f"/api/benchmarks/targets/{target.id}/validate")
        assert resp.status_code == 401

    def test_not_found(self, client, operator_headers, db):
        resp = client.post("/api/benchmarks/targets/99999/validate", headers=operator_headers)
        assert resp.status_code == 404


# ============================================================================
# 7. Target Discovery
# ============================================================================


class TestDiscoverTargets:
    """POST /api/benchmarks/discover-targets (require_operator).

    Uses lazy import of TargetDiscoveryService inside the route function,
    so we patch at the module where it's imported from.
    """

    @patch("services.target_discovery_service.TargetDiscoveryService")
    def test_happy_path(self, mock_svc_cls, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="discover-cluster")
        mock_svc = mock_svc_cls.return_value
        mock_svc.discover_targets.return_value = {
            "cluster_id": cluster.id,
            "cluster_name": "discover-cluster",
            "discovered_services": [],
            "discovered_count": 0,
            "created_targets": [],
            "proxy_results": [],
            "created_configs": [],
        }
        payload = {"cluster_id": cluster.id}
        resp = client.post("/api/benchmarks/discover-targets", json=payload, headers=operator_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["cluster_id"] == cluster.id
        assert "discovered_services" in data
        assert "discovered_count" in data

    @patch("services.target_discovery_service.TargetDiscoveryService")
    def test_requires_valid_token(self, mock_svc_cls, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="discover-noauth-cluster")
        resp = client.post("/api/benchmarks/discover-targets", json={"cluster_id": cluster.id})
        assert resp.status_code == 401

    @patch("services.target_discovery_service.TargetDiscoveryService")
    def test_response_contract(self, mock_svc_cls, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="discover-contract-cluster")
        mock_svc = mock_svc_cls.return_value
        mock_svc.discover_targets.return_value = {
            "cluster_id": cluster.id,
            "cluster_name": "discover-contract-cluster",
            "discovered_services": [
                {
                    "service_name": "vllm-svc",
                    "namespace": "default",
                    "base_url": "http://vllm:8000",
                    "port": 8000,
                    "confidence": "high",
                    "reason": "Name contains vllm",
                    "model_hint": "tinyllama",
                    "gpu_count": 1,
                    "image": "vllm/vllm:latest",
                }
            ],
            "discovered_count": 1,
            "created_targets": [],
            "proxy_results": [],
            "created_configs": [],
        }
        resp = client.post(
            "/api/benchmarks/discover-targets", json={"cluster_id": cluster.id}, headers=operator_headers
        )
        data = resp.json()
        for key in (
            "cluster_id",
            "cluster_name",
            "discovered_services",
            "discovered_count",
            "created_targets",
            "proxy_results",
        ):
            assert key in data


# ============================================================================
# 8. Proxy Discovery
# ============================================================================


class TestDiscoverProxies:
    """POST /api/benchmarks/targets/{target_id}/discover-proxies (require_operator).

    Uses lazy import of ProxyDiscoveryService, and also instantiates
    BenchmarkTargetService at module level. We need to patch both.
    """

    @patch("services.proxy_discovery_service.ProxyDiscoveryService")
    @patch("routes.benchmarks.BenchmarkTargetService")
    def test_happy_path(self, mock_target_svc_cls, mock_disc_cls, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-disc-cluster")
        target = _make_target(db, cluster.id, name="proxy-disc-target")

        mock_target_svc = mock_target_svc_cls.return_value
        mock_target_svc.get_target.return_value = target

        mock_disc = mock_disc_cls.return_value
        mock_disc.discover_all.return_value = [
            {"proxy_type": "envoy", "found": True, "proxy_url": "http://envoy:10080"},
            {"proxy_type": "nginx", "found": False},
        ]

        resp = client.post(f"/api/benchmarks/targets/{target.id}/discover-proxies", headers=operator_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["target_id"] == target.id
        assert data["discovered_count"] == 1
        assert data["total_scanned"] == 2

    @patch("services.proxy_discovery_service.ProxyDiscoveryService")
    @patch("routes.benchmarks.BenchmarkTargetService")
    def test_requires_valid_token(self, mock_target_svc_cls, mock_disc_cls, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-disc-noauth-cluster")
        target = _make_target(db, cluster.id, name="proxy-disc-noauth")
        resp = client.post(f"/api/benchmarks/targets/{target.id}/discover-proxies")
        assert resp.status_code == 401

    @patch("services.proxy_discovery_service.ProxyDiscoveryService")
    @patch("routes.benchmarks.BenchmarkTargetService")
    def test_response_contract(
        self, mock_target_svc_cls, mock_disc_cls, client, operator_headers, make_k8s_cluster, db
    ):
        cluster = make_k8s_cluster(name="proxy-disc-contract-cluster")
        target = _make_target(db, cluster.id, name="proxy-disc-contract-target")

        mock_target_svc = mock_target_svc_cls.return_value
        mock_target_svc.get_target.return_value = target

        mock_disc = mock_disc_cls.return_value
        mock_disc.discover_all.return_value = []

        resp = client.post(f"/api/benchmarks/targets/{target.id}/discover-proxies", headers=operator_headers)
        data = resp.json()
        for key in ("target_id", "target_name", "cluster_id", "results", "discovered_count", "total_scanned"):
            assert key in data


# ============================================================================
# 9. Proxy Deployment Endpoints
# ============================================================================


class TestListProxyDeployments:
    """GET /api/benchmarks/targets/{target_id}/proxies (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-list-cluster")
        target = _make_target(db, cluster.id, name="proxy-list-target")
        _make_proxy(db, target.id, proxy_type="envoy")
        _make_proxy(db, target.id, proxy_type="nginx")
        resp = client.get(
            f"/api/benchmarks/targets/{target.id}/proxies",
            headers=viewer_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        assert len(data) >= 2

    def test_requires_auth(self, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-list-noauth-cluster")
        target = _make_target(db, cluster.id, name="proxy-list-noauth")
        resp = client.get(f"/api/benchmarks/targets/{target.id}/proxies")
        assert resp.status_code == 401

    def test_response_contract(self, client, viewer_headers, all_test_users, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-contract-cluster")
        target = _make_target(db, cluster.id, name="proxy-contract-target")
        _make_proxy(db, target.id)
        resp = client.get(
            f"/api/benchmarks/targets/{target.id}/proxies",
            headers=viewer_headers,
        )
        item = resp.json()[0]
        for key in ("id", "target_id", "proxy_type", "status", "proxy_url", "created_at", "updated_at"):
            assert key in item


class TestGetProxyDeployment:
    """GET /api/benchmarks/targets/{target_id}/proxies/{proxy_id} (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-get-cluster")
        target = _make_target(db, cluster.id, name="proxy-get-target")
        proxy = _make_proxy(db, target.id)
        resp = client.get(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}",
            headers=viewer_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["id"] == proxy.id

    def test_requires_auth(self, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-get-noauth-cluster")
        target = _make_target(db, cluster.id, name="proxy-get-noauth")
        proxy = _make_proxy(db, target.id)
        resp = client.get(f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}")
        assert resp.status_code == 401

    def test_not_found(self, client, viewer_headers, all_test_users, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-get-404-cluster")
        target = _make_target(db, cluster.id, name="proxy-get-404")
        resp = client.get(
            f"/api/benchmarks/targets/{target.id}/proxies/99999",
            headers=viewer_headers,
        )
        assert resp.status_code == 404


class TestDeployProxy:
    """POST /api/benchmarks/targets/{target_id}/proxies — no route-level auth dep.

    The route does a lazy import: `from tasks.proxy_deploy_tasks import deploy_proxy_task`
    We patch at the source module path.
    """

    @patch("tasks.proxy_deploy_tasks.deploy_proxy_task")
    def test_happy_path(self, mock_task, client, operator_headers, make_k8s_cluster, db):
        mock_task.delay.return_value = MagicMock(id="celery-deploy-001")
        cluster = make_k8s_cluster(name="proxy-deploy-cluster")
        target = _make_target(db, cluster.id, name="proxy-deploy-target")
        payload = {"proxy_type": "f5-bnk-epp"}
        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies",
            json=payload,
            headers=operator_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["proxy_type"] == "f5-bnk-epp"
        assert data["status"] == "pending"
        assert data["celery_task_id"] == "celery-deploy-001"

    @patch("tasks.proxy_deploy_tasks.deploy_proxy_task")
    def test_requires_valid_token(self, mock_task, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-deploy-noauth-cluster")
        target = _make_target(db, cluster.id, name="proxy-deploy-noauth")
        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies",
            json={"proxy_type": "f5-bnk"},
        )
        assert resp.status_code == 401

    @patch("tasks.proxy_deploy_tasks.deploy_proxy_task")
    def test_duplicate_proxy_type_conflict(self, mock_task, client, operator_headers, make_k8s_cluster, db):
        mock_task.delay.return_value = MagicMock(id="celery-dup")
        cluster = make_k8s_cluster(name="proxy-dup-cluster")
        target = _make_target(db, cluster.id, name="proxy-dup-target")
        _make_proxy(db, target.id, proxy_type="f5-bnk")
        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies",
            json={"proxy_type": "f5-bnk"},
            headers=operator_headers,
        )
        assert resp.status_code == 409

    @patch("tasks.proxy_deploy_tasks.deploy_proxy_task")
    def test_response_contract(self, mock_task, client, operator_headers, make_k8s_cluster, db):
        mock_task.delay.return_value = MagicMock(id="celery-contract")
        cluster = make_k8s_cluster(name="proxy-contract-deploy-cluster")
        target = _make_target(db, cluster.id, name="proxy-contract-deploy")
        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies",
            json={"proxy_type": "f5-bnk"},
            headers=operator_headers,
        )
        data = resp.json()
        for key in (
            "id",
            "target_id",
            "proxy_type",
            "status",
            "helm_release",
            "helm_chart",
            "created_at",
            "updated_at",
        ):
            assert key in data

    def test_direct_and_external_activate_immediately_while_legacy_3rd_party_rejected(
        self, client, operator_headers, make_k8s_cluster, db
    ):
        cluster = make_k8s_cluster(name="proxy-direct-ext-cluster")
        target = _make_target(db, cluster.id, name="proxy-direct-ext-target")
        direct = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies",
            json={"proxy_type": "direct"},
            headers=operator_headers,
        )
        assert direct.status_code == 201 and direct.json()["status"] == "ready"
        assert ".svc.cluster.local:" in direct.json()["proxy_url"]

        ext = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies",
            json={
                "proxy_type": "external",
                "proxy_url": "http://kong-ai.kong.svc.cluster.local:8000",
                "custom_label": "kong-ai",
                "host_header": "llm.internal",
                "virtual_key": "sk-secret-key",
            },
            headers=operator_headers,
        )
        assert ext.status_code == 201 and ext.json()["status"] == "ready"
        rinfo = ext.json()["routing_info"]
        assert rinfo["is_external"] is True and rinfo["custom_label"] == "kong-ai" and rinfo["has_auth_header"] is True
        assert "auth_header_encrypted" not in rinfo and "virtual_key" not in rinfo

        for retired in ("envoy", "nginx", "haproxy", "envoy-ai-gateway", "llm-d-router", "nodeport"):
            assert (
                client.post(
                    f"/api/benchmarks/targets/{target.id}/proxies",
                    json={"proxy_type": retired},
                    headers=operator_headers,
                ).status_code
                == 422
            )


class TestUpdateProxyDeployment:
    """PUT /api/benchmarks/targets/{target_id}/proxies/{proxy_id} (require_operator)."""

    def test_happy_path(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-update-cluster")
        target = _make_target(db, cluster.id, name="proxy-update-target")
        proxy = _make_proxy(db, target.id)
        resp = client.put(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}",
            json={"proxy_url": "http://new-envoy:10080", "status": "ready"},
            headers=operator_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["proxy_url"] == "http://new-envoy:10080"

    def test_requires_valid_token(self, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-update-noauth-cluster")
        target = _make_target(db, cluster.id, name="proxy-update-noauth")
        proxy = _make_proxy(db, target.id)
        resp = client.put(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}",
            json={"status_message": "Updated"},
        )
        assert resp.status_code == 401

    def test_not_found(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-update-404-cluster")
        target = _make_target(db, cluster.id, name="proxy-update-404")
        resp = client.put(
            f"/api/benchmarks/targets/{target.id}/proxies/99999",
            json={"status": "ready"},
            headers=operator_headers,
        )
        assert resp.status_code == 404


class TestDeleteProxyDeployment:
    """DELETE /api/benchmarks/targets/{target_id}/proxies/{proxy_id} — no route-level auth dep.

    Returns 202 Accepted. Pending/uninstalled proxies deleted immediately;
    ready proxies dispatch async Helm uninstall.
    """

    def test_pending_proxy_deleted_immediately(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-del-pending-cluster")
        target = _make_target(db, cluster.id, name="proxy-del-pending")
        proxy = _make_proxy(db, target.id, status="pending")
        resp = client.delete(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}",
            headers=operator_headers,
        )
        assert resp.status_code == 204
        assert client.get(f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}", headers=operator_headers).status_code == 404

    @patch("tasks.proxy_deploy_tasks.undeploy_proxy_task")
    def test_ready_proxy_dispatches_undeploy(self, mock_task, client, operator_headers, make_k8s_cluster, db):
        mock_task.delay.return_value = MagicMock(id="celery-undeploy-001")
        cluster = make_k8s_cluster(name="proxy-del-ready-cluster")
        target = _make_target(db, cluster.id, name="proxy-del-ready")
        proxy = _make_proxy(db, target.id, status="ready", helm_release="perf-f5-bnk-epp-ready")
        resp = client.delete(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}",
            headers=operator_headers,
        )
        assert resp.status_code == 202
        mock_task.delay.assert_called_once_with(proxy.id)

    def test_uninstalled_proxy_deleted_immediately(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-del-uninstalled-cluster")
        target = _make_target(db, cluster.id, name="proxy-del-uninstalled")
        proxy = _make_proxy(db, target.id, status="uninstalled")
        resp = client.delete(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}",
            headers=operator_headers,
        )
        assert resp.status_code == 204

    def test_requires_valid_token(self, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-del-noauth-cluster")
        target = _make_target(db, cluster.id, name="proxy-del-noauth")
        proxy = _make_proxy(db, target.id, status="pending")
        resp = client.delete(f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}")
        assert resp.status_code == 401

    def test_not_found(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-del-404-cluster")
        target = _make_target(db, cluster.id, name="proxy-del-404")
        resp = client.delete(
            f"/api/benchmarks/targets/{target.id}/proxies/99999",
            headers=operator_headers,
        )
        assert resp.status_code == 404


class TestRedeployProxy:
    """POST /api/benchmarks/targets/{target_id}/proxies/{proxy_id}/redeploy (require_operator)."""

    @patch("tasks.proxy_deploy_tasks.deploy_proxy_task")
    def test_happy_path(self, mock_task, client, operator_headers, make_k8s_cluster, db):
        mock_task.delay.return_value = MagicMock(id="celery-redeploy-001")
        cluster = make_k8s_cluster(name="proxy-redeploy-cluster")
        target = _make_target(db, cluster.id, name="proxy-redeploy-target")
        proxy = _make_proxy(db, target.id, status="ready")
        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/redeploy",
            headers=operator_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "pending"
        assert data["celery_task_id"] == "celery-redeploy-001"

    @patch("tasks.proxy_deploy_tasks.deploy_proxy_task")
    def test_requires_valid_token(self, mock_task, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-redeploy-noauth-cluster")
        target = _make_target(db, cluster.id, name="proxy-redeploy-noauth")
        proxy = _make_proxy(db, target.id)
        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/redeploy",
        )
        assert resp.status_code == 401

    @patch("tasks.proxy_deploy_tasks.deploy_proxy_task")
    def test_not_found(self, mock_task, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="proxy-redeploy-404-cluster")
        target = _make_target(db, cluster.id, name="proxy-redeploy-404")
        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/99999/redeploy",
            headers=operator_headers,
        )
        assert resp.status_code == 404


# ============================================================================
# 10. Proxy Task Status
# ============================================================================


class TestBenchmarkProxyTaskStatus:
    """GET /api/benchmarks/targets/{target_id}/proxies/{proxy_id}/task-status (require_viewer)."""

    @patch("routes.benchmarks.BenchmarkTargetService")
    @patch("celery_app.celery_app.AsyncResult")
    def test_returns_contract_shape_with_celery_state(
        self,
        mock_async_result,
        mock_service_cls,
        client,
        viewer_headers,
        all_test_users,
        make_k8s_cluster,
        db,
    ):
        cluster = make_k8s_cluster(name="task-status-cluster-a")
        target = _make_target(db, cluster.id, name="task-status-target-a")
        proxy = _make_proxy(
            db,
            target.id,
            status="deploying",
            status_message="Deploying chart",
            proxy_url=None,
            celery_task_id="celery-task-123",
        )

        svc = mock_service_cls.return_value
        svc.get_proxy_deployment.return_value = proxy

        mock_async_result.return_value.state = "STARTED"

        resp = client.get(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/task-status",
            headers=viewer_headers,
        )
        assert resp.status_code == 200
        data = resp.json()

        assert set(data.keys()) == {
            "proxy_id",
            "status",
            "status_message",
            "proxy_url",
            "celery_task_id",
            "celery_state",
        }
        assert data["proxy_id"] == proxy.id
        assert data["status"] == "deploying"
        assert data["celery_state"] == "STARTED"

    @patch("routes.benchmarks.BenchmarkTargetService")
    def test_returns_null_celery_state_when_no_task_id(
        self,
        mock_service_cls,
        client,
        viewer_headers,
        all_test_users,
        make_k8s_cluster,
        db,
    ):
        cluster = make_k8s_cluster(name="task-status-cluster-b")
        target = _make_target(db, cluster.id, name="task-status-target-b")
        proxy = _make_proxy(
            db,
            target.id,
            status="ready",
            status_message="Proxy ready",
            proxy_url="http://envoy.perf-proxies:10080",
            celery_task_id=None,
        )

        svc = mock_service_cls.return_value
        svc.get_proxy_deployment.return_value = proxy

        resp = client.get(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/task-status",
            headers=viewer_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["celery_task_id"] is None
        assert data["celery_state"] is None
        assert data["status"] == "ready"

    def test_requires_auth(self, client):
        resp = client.get("/api/benchmarks/targets/1/proxies/1/task-status")
        assert resp.status_code == 401


# ============================================================================
# 11. Trigger Benchmark Run
# ============================================================================


class TestTriggerBenchmarkRun:
    """POST /api/benchmarks/targets/{target_id}/proxies/{proxy_id}/run — no route-level auth dep."""

    @patch("routes.benchmarks.dispatch_to_agent")
    def test_happy_path(self, mock_send, client, operator_headers, make_k8s_cluster, db):
        """Trigger run with a connected agent and ready proxy."""
        import asyncio

        mock_send.return_value = True

        cluster = make_k8s_cluster(name="trigger-cluster")
        target = _make_target(db, cluster.id, name="trigger-target")
        proxy = _make_proxy(db, target.id, status="ready")
        agent = _make_agent(db, name="trigger-agent", status="connected")

        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run",
            json={"agent_id": agent.id},
            headers=operator_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert "run_id" in data
        assert "agent_id" in data
        assert "proxy_id" in data
        assert "target_id" in data
        assert "status" in data
        assert "message" in data
        assert data["agent_id"] == agent.id
        assert data["proxy_id"] == proxy.id

    @patch("routes.benchmarks.dispatch_to_agent")
    def test_ws_send_fails_run_stays_pending(self, mock_send, client, operator_headers, make_k8s_cluster, db):
        """When WS send fails, run is created with pending status."""
        mock_send.return_value = False

        cluster = make_k8s_cluster(name="trigger-pending-cluster")
        target = _make_target(db, cluster.id, name="trigger-pending-target")
        proxy = _make_proxy(db, target.id, status="ready")
        agent = _make_agent(db, name="trigger-pending-agent", status="connected")

        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run",
            json={"agent_id": agent.id},
            headers=operator_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["status"] == "pending"
        run = db.query(BenchmarkRun).get(data["run_id"])
        db.refresh(run)
        assert run.status == "pending"
        assert run.started_at is None

    def test_run_claimed_before_dispatch(self, client, operator_headers, make_k8s_cluster, db):
        """The run is RUNNING (claimed + committed) while dispatch is in flight, so a
        concurrent connect-drain cannot dispatch it a second time."""
        cluster = make_k8s_cluster(name="trigger-claim-cluster")
        target = _make_target(db, cluster.id, name="trigger-claim-target")
        proxy = _make_proxy(db, target.id, status="ready")
        agent = _make_agent(db, name="trigger-claim-agent", status="connected")
        seen = []

        import routes.benchmarks as bench_routes

        def _dispatch(agent_id, command):
            db.expire_all()
            seen.append(db.query(BenchmarkRun).get(command["run_id"]).status)
            # Marked in flight so a concurrent connect does not fail the claimed run.
            seen.append(bench_routes._run_owner.get(command["run_id"]) is bench_routes._DISPATCHING)
            return True

        with patch("routes.benchmarks.dispatch_to_agent", side_effect=_dispatch):
            resp = client.post(
                f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run",
                json={"agent_id": agent.id},
                headers=operator_headers,
            )
        assert resp.status_code == 201
        assert seen == ["running", True]
        assert resp.json()["status"] == "running"
        assert resp.json()["run_id"] not in bench_routes._run_owner

    def test_requires_valid_token(self, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="trigger-noauth-cluster")
        target = _make_target(db, cluster.id, name="trigger-noauth-target")
        proxy = _make_proxy(db, target.id, status="ready")
        agent = _make_agent(db, name="trigger-noauth-agent", status="connected")
        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run",
            json={"agent_id": agent.id},
        )
        assert resp.status_code == 401

    def test_proxy_not_ready_returns_400(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="trigger-notready-cluster")
        target = _make_target(db, cluster.id, name="trigger-notready-target")
        proxy = _make_proxy(db, target.id, status="pending")
        agent = _make_agent(db, name="trigger-notready-agent", status="connected")

        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run",
            json={"agent_id": agent.id},
            headers=operator_headers,
        )
        assert resp.status_code == 400

    def test_no_connected_agents_returns_400(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="trigger-noagent-cluster")
        target = _make_target(db, cluster.id, name="trigger-noagent-target")
        proxy = _make_proxy(db, target.id, status="ready")

        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run",
            json={},
            headers=operator_headers,
        )
        assert resp.status_code == 400

    def test_disconnected_agent_returns_400(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="trigger-disconn-cluster")
        target = _make_target(db, cluster.id, name="trigger-disconn-target")
        proxy = _make_proxy(db, target.id, status="ready")
        agent = _make_agent(db, name="trigger-disconn-agent", status="disconnected")

        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run",
            json={"agent_id": agent.id},
            headers=operator_headers,
        )
        assert resp.status_code == 400

    @patch("routes.benchmarks.dispatch_to_agent")
    def test_response_contract(self, mock_send, client, operator_headers, make_k8s_cluster, db):
        mock_send.return_value = True

        cluster = make_k8s_cluster(name="trigger-contract-cluster")
        target = _make_target(db, cluster.id, name="trigger-contract-target")
        proxy = _make_proxy(db, target.id, status="discovered")
        agent = _make_agent(db, name="trigger-contract-agent", status="connected")

        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run",
            json={"agent_id": agent.id, "total_requests": 50, "max_tokens": 256},
            headers=operator_headers,
        )
        data = resp.json()
        for key in ("run_id", "agent_id", "proxy_id", "target_id", "status", "message"):
            assert key in data


# ============================================================================
# 12. Scenario Catalog
# ============================================================================


class TestListBenchmarkScenarios:
    """GET /api/benchmarks/scenarios (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, db):
        resp = client.get("/api/benchmarks/scenarios", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert "scenarios" in data
        assert "total" in data
        assert data["total"] >= 1
        keys = {s["key"] for s in data["scenarios"]}
        assert "prefix-cache" in keys
        assert "mooncake" in keys

    def test_requires_auth(self, client):
        resp = client.get("/api/benchmarks/scenarios")
        assert resp.status_code == 401

    def test_response_contract(self, client, viewer_headers, all_test_users, db):
        resp = client.get("/api/benchmarks/scenarios", headers=viewer_headers)
        item = resp.json()["scenarios"][0]
        for key in ("key", "name", "description", "trace_driven", "child_run_count", "tags"):
            assert key in item

    def test_mooncake_is_trace_driven_single_child(self, client, viewer_headers, all_test_users, db):
        resp = client.get("/api/benchmarks/scenarios", headers=viewer_headers)
        mooncake = next(s for s in resp.json()["scenarios"] if s["key"] == "mooncake")
        assert mooncake["trace_driven"] is True
        assert mooncake["child_run_count"] == 1


# ============================================================================
# 13. Run Scenario — creates a run-group + N child runs
# ============================================================================


class TestRunBenchmarkScenario:
    """POST /api/benchmarks/targets/{target_id}/proxies/{proxy_id}/run-scenario."""

    @patch("routes.benchmarks.dispatch_to_agent")
    def test_creates_group_and_children(self, mock_send, client, operator_headers, make_k8s_cluster, db):
        mock_send.return_value = True

        cluster = make_k8s_cluster(name="scenario-cluster")
        target = _make_target(db, cluster.id, name="scenario-target")
        proxy = _make_proxy(db, target.id, status="ready")
        agent = _make_agent(db, name="scenario-agent", status="connected")

        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run-scenario",
            json={"scenario_key": "baseline", "agent_id": agent.id},
            headers=operator_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["scenario_key"] == "baseline"
        assert data["total_runs"] == 4  # baseline sweep of 4
        # Gated dispatch: only the FIRST child is sent now; the rest are dispatched
        # one at a time as each completes (strictly sequential, never concurrent).
        assert data["dispatched_runs"] == 1
        assert data["status"] == "running"

        # All child runs exist and link to the group (only one is RUNNING yet).
        children = db.query(BenchmarkRun).filter(BenchmarkRun.run_group_id == data["run_group_id"]).all()
        assert len(children) == 4
        assert all(c.scenario_key == "baseline" for c in children)
        running = [c for c in children if c.status == "running"]
        assert len(running) == 1
        # WS dispatched exactly one command (the first child) at trigger time.
        assert mock_send.call_count == 1

    def test_first_child_claimed_before_dispatch(self, client, operator_headers, make_k8s_cluster, db):
        """The first child is RUNNING (claimed + committed) while dispatch is in flight,
        so a concurrent connect-drain cannot dispatch it a second time."""
        cluster = make_k8s_cluster(name="scenario-claim-cluster")
        target = _make_target(db, cluster.id, name="scenario-claim-target")
        proxy = _make_proxy(db, target.id, status="ready")
        agent = _make_agent(db, name="scenario-claim-agent", status="connected")
        seen = []

        def _dispatch(agent_id, command):
            db.expire_all()
            seen.append(db.query(BenchmarkRun).get(command["run_id"]).status)
            return True

        with patch("routes.benchmarks.dispatch_to_agent", side_effect=_dispatch):
            resp = client.post(
                f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run-scenario",
                json={"scenario_key": "baseline", "agent_id": agent.id},
                headers=operator_headers,
            )
        assert resp.status_code == 201
        assert seen == ["running"]

    @patch("routes.benchmarks.dispatch_to_agent")
    def test_mooncake_single_child_trace(self, mock_send, client, operator_headers, make_k8s_cluster, db):
        mock_send.return_value = True

        cluster = make_k8s_cluster(name="scenario-mooncake-cluster")
        target = _make_target(db, cluster.id, name="scenario-mooncake-target")
        proxy = _make_proxy(db, target.id, status="ready")
        agent = _make_agent(db, name="scenario-mooncake-agent", status="connected")

        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run-scenario",
            json={"scenario_key": "mooncake", "agent_id": agent.id},
            headers=operator_headers,
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["total_runs"] == 1
        child = db.query(BenchmarkRun).filter(BenchmarkRun.run_group_id == data["run_group_id"]).first()
        snap = child.config_snapshot
        assert snap["custom_dataset_type"] == "mooncake_trace"
        assert snap["fixed_schedule"] is True
        assert "trace_url" in snap

    @patch("routes.benchmarks.dispatch_to_agent")
    def test_unknown_scenario_returns_400(self, mock_send, client, operator_headers, make_k8s_cluster, db):
        mock_send.return_value = True

        cluster = make_k8s_cluster(name="scenario-bad-cluster")
        target = _make_target(db, cluster.id, name="scenario-bad-target")
        proxy = _make_proxy(db, target.id, status="ready")
        agent = _make_agent(db, name="scenario-bad-agent", status="connected")

        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run-scenario",
            json={"scenario_key": "nope", "agent_id": agent.id},
            headers=operator_headers,
        )
        assert resp.status_code == 400

    def test_requires_valid_token(self, client, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="scenario-noauth-cluster")
        target = _make_target(db, cluster.id, name="scenario-noauth-target")
        proxy = _make_proxy(db, target.id, status="ready")
        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run-scenario",
            json={"scenario_key": "baseline"},
        )
        assert resp.status_code == 401

    def test_proxy_not_ready_returns_400(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="scenario-notready-cluster")
        target = _make_target(db, cluster.id, name="scenario-notready-target")
        proxy = _make_proxy(db, target.id, status="pending")
        agent = _make_agent(db, name="scenario-notready-agent", status="connected")
        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run-scenario",
            json={"scenario_key": "baseline", "agent_id": agent.id},
            headers=operator_headers,
        )
        assert resp.status_code == 400

    @patch("routes.benchmarks.dispatch_to_agent")
    def test_response_contract(self, mock_send, client, operator_headers, make_k8s_cluster, db):
        mock_send.return_value = True

        cluster = make_k8s_cluster(name="scenario-contract-cluster")
        target = _make_target(db, cluster.id, name="scenario-contract-target")
        proxy = _make_proxy(db, target.id, status="discovered")
        agent = _make_agent(db, name="scenario-contract-agent", status="connected")

        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run-scenario",
            json={"scenario_key": "prefix-cache", "agent_id": agent.id},
            headers=operator_headers,
        )
        data = resp.json()
        for key in (
            "run_group_id",
            "scenario_key",
            "agent_id",
            "proxy_id",
            "target_id",
            "status",
            "total_runs",
            "dispatched_runs",
            "message",
        ):
            assert key in data
        assert data["total_runs"] == 4  # prefix-cache: 4 (concurrency, ISL) pairs


# ============================================================================
# 14. Get Run-Group
# ============================================================================


def _make_run_group(db, **overrides):
    group = BenchmarkRunGroup(
        scenario_key=overrides.get("scenario_key", "baseline"),
        scenario_name=overrides.get("scenario_name", "Baseline"),
        run_label=overrides.get("run_label", "baseline-envoy"),
        target_id=overrides.get("target_id"),
        proxy=overrides.get("proxy", "envoy"),
        model=overrides.get("model", "tinyllama"),
        base_url=overrides.get("base_url", "http://envoy:10080"),
        status=overrides.get("status", "running"),
        total_runs=overrides.get("total_runs", 2),
        completed_runs=overrides.get("completed_runs", 0),
        failed_runs=overrides.get("failed_runs", 0),
    )
    db.add(group)
    db.commit()
    db.refresh(group)
    return group


class TestGetBenchmarkRunGroup:
    """GET /api/benchmarks/run-groups/{group_id} (require_viewer)."""

    def test_happy_path(self, client, viewer_headers, all_test_users, db):
        group = _make_run_group(db)
        _make_run(db, run_group_id=group.id, variant_label="c50", status="completed")
        _make_run(db, run_group_id=group.id, variant_label="c100", status="running")
        resp = client.get(f"/api/benchmarks/run-groups/{group.id}", headers=viewer_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == group.id
        assert data["scenario_key"] == "baseline"
        assert len(data["runs"]) == 2
        labels = {r["variant_label"] for r in data["runs"]}
        assert labels == {"c50", "c100"}

    def test_requires_auth(self, client, db):
        group = _make_run_group(db)
        resp = client.get(f"/api/benchmarks/run-groups/{group.id}")
        assert resp.status_code == 401

    def test_not_found(self, client, viewer_headers, all_test_users, db):
        resp = client.get("/api/benchmarks/run-groups/99999", headers=viewer_headers)
        assert resp.status_code == 404

    def test_response_contract(self, client, viewer_headers, all_test_users, db):
        group = _make_run_group(db)
        resp = client.get(f"/api/benchmarks/run-groups/{group.id}", headers=viewer_headers)
        data = resp.json()
        for key in (
            "id",
            "scenario_key",
            "scenario_name",
            "run_label",
            "status",
            "total_runs",
            "completed_runs",
            "failed_runs",
            "aggregate_json",
            "avg_latency_p50",
            "peak_rps",
            "runs",
            "created_at",
        ):
            assert key in data


# ============================================================================
# 15. Authorization — mutating routes require operator (M1)
# ============================================================================


class TestMutatingRoutesForbidViewer:
    """A viewer token must get 403 on mutating benchmark routes (M1).

    Pre-fix these routes had no role dep, so the global AuthMiddleware (token
    validity only) let a viewer trigger sweeps, deploy proxies, and delete data.
    """

    @pytest.mark.parametrize(
        ("method", "endpoint_builder", "body_builder"),
        [
            (
                "post",
                lambda c: "/api/benchmarks/runs",
                lambda c: {"model": "tinyllama", "base_url": "http://vllm:8000"},
            ),
            ("delete", lambda c: f"/api/benchmarks/runs/{c['run'].id}", None),
            ("post", lambda c: f"/api/benchmarks/runs/{c['run'].id}/cancel", None),
            ("post", lambda c: f"/api/benchmarks/runs/{c['run'].id}/baseline", None),
            ("delete", lambda c: f"/api/benchmarks/runs/{c['run'].id}/baseline", None),
            (
                "post",
                lambda c: "/api/benchmarks/targets",
                lambda c: {
                    "name": "viewer-forbid-target",
                    "cluster_id": c["cluster"].id,
                    "llm_base_url": "http://x",
                    "llm_model": "m",
                },
            ),
            ("delete", lambda c: f"/api/benchmarks/targets/{c['target'].id}", None),
            ("post", lambda c: f"/api/benchmarks/targets/{c['target'].id}/validate", None),
            (
                "post",
                lambda c: "/api/benchmarks/discover-targets",
                lambda c: {"cluster_id": c["cluster"].id, "auto_create": True},
            ),
            ("post", lambda c: f"/api/benchmarks/targets/{c['target'].id}/discover-proxies", None),
            ("post", lambda c: f"/api/benchmarks/targets/{c['target'].id}/proxies", lambda c: {"proxy_type": "f5-bnk"}),
            ("delete", lambda c: f"/api/benchmarks/targets/{c['target'].id}/proxies/{c['proxy'].id}", None),
            (
                "post",
                lambda c: f"/api/benchmarks/targets/{c['target'].id}/proxies/{c['proxy'].id}/run",
                lambda c: {"agent_id": c["agent"].id},
            ),
            (
                "post",
                lambda c: f"/api/benchmarks/targets/{c['target'].id}/proxies/{c['proxy'].id}/run-scenario",
                lambda c: {"scenario_key": "baseline", "agent_id": c["agent"].id},
            ),
            (
                "post",
                lambda c: "/api/benchmarks/configs",
                lambda c: {"name": "viewer-forbid-cfg", "config_json": {"url": "http://x"}},
            ),
            ("put", lambda c: f"/api/benchmarks/configs/{c['cfg'].id}", lambda c: {"name": "x"}),
            ("delete", lambda c: f"/api/benchmarks/configs/{c['cfg'].id}", None),
            (
                "put",
                lambda c: f"/api/benchmarks/targets/{c['target'].id}/proxies/{c['proxy'].id}",
                lambda c: {"status": "ready"},
            ),
            ("post", lambda c: f"/api/benchmarks/targets/{c['target'].id}/proxies/{c['proxy'].id}/redeploy", None),
        ],
    )
    def test_mutating_routes_forbid_viewer(
        self, client, viewer_headers, all_test_users, make_k8s_cluster, db, method, endpoint_builder, body_builder
    ):
        cluster = make_k8s_cluster(name="viewer-forbid-cluster")
        target = _make_target(db, cluster.id, name="viewer-forbid-target")
        ctx = {
            "cluster": cluster,
            "target": target,
            "proxy": _make_proxy(db, target.id, status="failed"),
            "agent": _make_agent(db, name="viewer-forbid-agent", status="connected"),
            "run": _make_run(db, status="pending"),
            "cfg": _make_config(db, name="viewer-forbid-cfg"),
        }
        url = endpoint_builder(ctx)
        kwargs = {"headers": viewer_headers}
        if body_builder is not None:
            kwargs["json"] = body_builder(ctx)
        resp = getattr(client, method)(url, **kwargs)
        assert resp.status_code == 403
        if "proxies" in url and method == "put":
            db.refresh(ctx["proxy"])
            assert ctx["proxy"].status == "failed"


class TestRunProgressWebSocketAuth:
    """The dashboard run-progress WS needs a user token, and only the run's agent
    may publish progress for it."""

    @pytest.fixture(autouse=True)
    def _auth_on(self, monkeypatch):
        monkeypatch.setattr("core.config.settings.REQUIRE_AUTH", True)

    def test_missing_token_rejected(self, client, all_test_users, db):
        run = _make_run(db, status="running")
        with pytest.raises(Exception):
            with client.websocket_connect(f"/ws/benchmarks/runs/{run.id}"):
                pass

    def test_invalid_token_rejected(self, client, all_test_users, db):
        run = _make_run(db, status="running")
        with pytest.raises(Exception):
            with client.websocket_connect(f"/ws/benchmarks/runs/{run.id}?token=garbage"):
                pass

    def test_viewer_token_accepted(self, client, viewer_headers, all_test_users, db):
        run = _make_run(db, status="running")
        token = viewer_headers["Authorization"].split(" ", 1)[1]
        with client.websocket_connect(f"/ws/benchmarks/runs/{run.id}?token={token}") as ws:
            ws.send_text("ping")
            assert ws.receive_text() == "pong"

    def test_progress_from_wrong_agent_isNotBroadcast(self, client, all_test_users, db):
        from unittest.mock import AsyncMock

        from services.auth_service import create_access_token

        owner = _make_agent(db, name="progress-owner-agent", status="connected")
        attacker = _make_agent(db, name="progress-attacker-agent", status="connected")
        run = _make_run(db, status="running", agent_id=owner.id)

        def _send_progress(agent):
            token = create_access_token(data={"sub": agent.name, "role": "agent", "agent_id": agent.id})
            with client.websocket_connect(f"/ws/benchmarks/agents/{agent.id}?token={token}") as ws:
                ws.send_json({"type": "progress", "run_id": run.id, "line": "spoofed"})
                ws.send_json({"type": "heartbeat", "status": "connected"})

        with patch("routes.benchmarks.broadcast_run_update", new_callable=AsyncMock) as mock_broadcast:
            _send_progress(attacker)
            mock_broadcast.assert_not_awaited()
            _send_progress(owner)
            mock_broadcast.assert_awaited_once()


# ============================================================================
# 16. Cancel propagation across a run-group (C1)
# ============================================================================


class TestCancelRunGroupPropagation:
    """Cancelling a group child must tear down the WHOLE group (C1).

    Pre-fix: cancel flipped one child to CANCELLED but never finalized the group
    or cancelled siblings, so the group wedged RUNNING forever and pending children
    stalled. Decided semantics: cancel-the-whole-group.
    """

    def _group_with_children(self, db):
        group = _make_run_group(db, status="running", total_runs=3)
        running = _make_run(db, run_group_id=group.id, variant_label="c1", status="running")
        pending_a = _make_run(db, run_group_id=group.id, variant_label="c2", status="pending")
        pending_b = _make_run(db, run_group_id=group.id, variant_label="c3", status="pending")
        return group, running, pending_a, pending_b

    def test_cancel_pending_child_cancelsWholeGroup(self, client, operator_headers, db):
        group, running, pending_a, pending_b = self._group_with_children(db)
        with patch("routes.benchmarks.dispatch_to_agent", return_value=True):
            resp = client.post(f"/api/benchmarks/runs/{pending_a.id}/cancel", headers=operator_headers)
        assert resp.status_code == 200
        db.expire_all()
        for child in (running, pending_a, pending_b):
            db.refresh(child)
            assert child.status == "cancelled"
        db.refresh(group)
        assert group.status == "cancelled"
        assert group.completed_at is not None

    def test_cancel_running_child_dispatchesCancelToRunningAgent(self, client, operator_headers, db):
        # Cancel a PENDING child; the cancel command must still target the agent
        # running the live child (different run_id), so the in-flight aiperf stops.
        agent = _make_agent(db, name="cancel-group-agent", status="connected")
        group = _make_run_group(db, status="running", total_runs=2)
        running = _make_run(db, run_group_id=group.id, variant_label="r1", status="running", agent_id=agent.id)
        pending = _make_run(db, run_group_id=group.id, variant_label="p1", status="pending", agent_id=agent.id)
        with patch("routes.benchmarks.dispatch_to_agent", return_value=True) as mock_dispatch:
            resp = client.post(f"/api/benchmarks/runs/{pending.id}/cancel", headers=operator_headers)
        assert resp.status_code == 200
        # Cancel targets the RUNNING child's agent + run_id, not the pending one.
        mock_dispatch.assert_called_once_with(agent.id, {"type": "cancel", "run_id": running.id})

    def test_cancel_standalone_run_unaffected(self, client, operator_headers, db):
        # No run_group_id → legacy behavior: only this run is cancelled.
        agent = _make_agent(db, name="standalone-cancel-agent", status="connected")
        run = _make_run(db, status="running", agent_id=agent.id, run_group_id=None)
        with patch("routes.benchmarks.dispatch_to_agent", return_value=True) as mock_dispatch:
            resp = client.post(f"/api/benchmarks/runs/{run.id}/cancel", headers=operator_headers)
        assert resp.status_code == 200
        db.refresh(run)
        assert run.status == "cancelled"
        mock_dispatch.assert_called_once_with(agent.id, {"type": "cancel", "run_id": run.id})


# ============================================================================
# 17. Agent WebSocket — auth + result-spoof ownership guard (M2)
# ============================================================================


class TestAgentWebSocketAuth:
    """The agent WS validates a JWT (M2) and rejects cross-agent result spoofing."""

    def test_missing_token_rejected(self, client, all_test_users, db):
        agent = _make_agent(db, name="ws-noauth-agent", status="connected")
        with pytest.raises(Exception):
            with client.websocket_connect(f"/ws/benchmarks/agents/{agent.id}"):
                pass

    def test_invalid_token_rejected(self, client, all_test_users, db):
        agent = _make_agent(db, name="ws-badauth-agent", status="connected")
        with pytest.raises(Exception):
            with client.websocket_connect(f"/ws/benchmarks/agents/{agent.id}?token=garbage"):
                pass

    def test_valid_token_accepts(self, client, all_test_users, db):
        from services.auth_service import create_access_token

        agent = _make_agent(db, name="ws-okauth-agent", status="connected")
        # An agent-bound token, as _mint_agent_token issues. Since #142 (and
        # BENCHMARK_AGENT_AUTH_REQUIRED now defaulting on, #148) the WS is
        # identity-bound: the agent_id claim is mandatory and must match the path.
        token = create_access_token(data={"sub": "ws-okauth-agent", "role": "agent", "agent_id": agent.id})
        with client.websocket_connect(f"/ws/benchmarks/agents/{agent.id}?token={token}") as ws:
            ws.send_json({"type": "heartbeat", "status": "connected"})
            # No exception means the handshake + accept succeeded.

    def test_claimless_operator_token_rejected_on_ws(self, client, all_test_users, db):
        """A human's operator token authenticates a person, not an agent. Since the
        WS is identity-bound it must be refused (close 4401) -- an operator token
        must not be able to connect as an arbitrary agent."""
        from services.auth_service import create_access_token

        token = create_access_token(data={"sub": "testoperator", "role": "operator"})
        agent = _make_agent(db, name="ws-human-token-agent", status="connected")
        with pytest.raises(Exception):
            with client.websocket_connect(f"/ws/benchmarks/agents/{agent.id}?token={token}"):
                pass

    def test_run_completed_from_wrong_agent_isIgnored(self, client, all_test_users, db):
        # Run is owned by agent A; agent B (authenticated) tries to report its result.
        # The ownership guard must skip the mutation — run stays RUNNING, not COMPLETED.
        from services.auth_service import create_access_token

        owner = _make_agent(db, name="ws-owner-agent", status="connected")
        attacker = _make_agent(db, name="ws-attacker-agent", status="connected")
        run = _make_run(db, status="running", agent_id=owner.id)
        # The attacker holds a token legitimately bound to ITS OWN id -- so it
        # passes the identity binding and reaches the ownership guard. That is
        # what makes this a spoof test rather than an identity-mismatch test.
        token = create_access_token(data={"sub": "ws-attacker-agent", "role": "agent", "agent_id": attacker.id})

        with client.websocket_connect(f"/ws/benchmarks/agents/{attacker.id}?token={token}") as ws:
            ws.send_json(
                {
                    "type": "run_completed",
                    "run_id": run.id,
                    "result": {
                        "request_count": {"avg": 10},
                        "request_latency": {"p50": 1.0, "p99": 2.0, "avg": 1.5},
                        "request_throughput": {"avg": 5.0},
                        "output_token_throughput": {"avg": 50.0},
                        "output_sequence_length": {"avg": 100},
                        "input_sequence_length": {"avg": 50},
                        "benchmark_duration": {"avg": 5.0},
                    },
                }
            )
            # Send a heartbeat afterward and wait for it to round-trip-ish by closing.
            ws.send_json({"type": "heartbeat", "status": "connected"})

        db.expire_all()
        db.refresh(run)
        assert run.status == "running"  # mutation was skipped by the spoof guard


class TestAgentWebSocketQueue:
    """Connect-drain and terminal-event dispatch of an agent's queued runs."""

    @staticmethod
    def _connect(client, agent):
        from services.auth_service import create_access_token

        token = create_access_token(data={"sub": agent.name, "role": "agent", "agent_id": agent.id})
        return client.websocket_connect(f"/ws/benchmarks/agents/{agent.id}?token={token}")

    def test_reconnect_fails_interrupted_run_and_drains_next(self, client, all_test_users, db):
        agent = _make_agent(db, name="ws-reconnect-agent", status="connected")
        stale = _make_run(db, status="running", agent_id=agent.id)
        queued = _make_run(db, status="pending", agent_id=agent.id)

        sent = []

        async def _send(agent_id, command):
            sent.append(command["run_id"])
            return True

        with patch("routes.benchmarks.send_command_to_agent", _send):
            with self._connect(client, agent) as ws:
                ws.send_json({"type": "heartbeat", "status": "connected"})

        assert sent == [queued.id]
        db.expire_all()
        assert db.query(BenchmarkRun).get(stale.id).status == "failed"
        assert "interrupted" in db.query(BenchmarkRun).get(stale.id).error_message
        assert db.query(BenchmarkRun).get(queued.id).status == "running"

    def test_standalone_terminal_event_dispatches_next_queued_run(self, client, all_test_users, db):
        agent = _make_agent(db, name="ws-chain-agent", status="connected")
        first = _make_run(db, status="pending", agent_id=agent.id)
        second = _make_run(db, status="pending", agent_id=agent.id)

        sent = []

        async def _send(agent_id, command):
            sent.append(command["run_id"])
            return True

        with patch("routes.benchmarks.send_command_to_agent", _send):
            with self._connect(client, agent) as ws:
                ws.send_json({"type": "run_failed", "run_id": first.id, "error": "boom"})
                ws.send_json({"type": "heartbeat", "status": "connected"})

        assert sent == [first.id, second.id]
        db.expire_all()
        assert db.query(BenchmarkRun).get(first.id).status == "failed"
        assert db.query(BenchmarkRun).get(second.id).status == "running"


class TestAgentRunOwnership:
    """Runs are failed only when the connection they were dispatched on is gone."""

    @pytest.fixture(autouse=True)
    def _clean_registries(self):
        import routes.benchmarks as bench_routes

        bench_routes._run_owner.clear()
        yield
        bench_routes._run_owner.clear()

    @staticmethod
    def _connect(client, agent):
        return TestAgentWebSocketQueue._connect(client, agent)

    def test_connect_spares_run_whose_dispatch_is_in_flight(self, client, all_test_users, db):
        import routes.benchmarks as bench_routes

        agent = _make_agent(db, name="ws-inflight-agent", status="connected")
        claimed = _make_run(db, status="running", agent_id=agent.id)
        queued = _make_run(db, status="pending", agent_id=agent.id)
        bench_routes._run_owner[claimed.id] = bench_routes._DISPATCHING
        sent = []

        async def _send(agent_id, command):
            sent.append(command["run_id"])
            return True

        with patch("routes.benchmarks.send_command_to_agent", _send):
            with self._connect(client, agent) as ws:
                ws.send_json({"type": "heartbeat", "status": "connected"})

        db.expire_all()
        assert db.query(BenchmarkRun).get(claimed.id).status == "running"
        assert db.query(BenchmarkRun).get(queued.id).status == "pending"
        assert sent == []  # agent still busy with the claimed run

    def test_late_result_does_not_overwrite_failed_run(self, client, all_test_users, db):
        agent = _make_agent(db, name="ws-late-agent", status="connected")
        run = _make_run(db, status="failed", agent_id=agent.id, total_requests=0)

        with self._connect(client, agent) as ws:
            ws.send_json(
                {
                    "type": "run_completed",
                    "run_id": run.id,
                    "result": {
                        "request_count": {"avg": 10},
                        "request_latency": {"p50": 1.0, "p99": 2.0, "avg": 1.5},
                        "request_throughput": {"avg": 5.0},
                        "benchmark_duration": {"avg": 5.0},
                    },
                }
            )
            ws.send_json({"type": "heartbeat", "status": "connected"})

        db.expire_all()
        assert db.query(BenchmarkRun).get(run.id).status == "failed"
        assert db.query(BenchmarkRun).get(run.id).total_requests == 0

    def test_teardown_fails_runs_dispatched_on_that_connection(self, client, all_test_users, db):
        agent = _make_agent(db, name="ws-teardown-agent", status="connected")
        run = _make_run(db, status="pending", agent_id=agent.id)

        with self._connect(client, agent) as ws:
            assert ws.receive_json()["run_id"] == run.id  # drained over this socket

        db.expire_all()
        failed = db.query(BenchmarkRun).get(run.id)
        assert failed.status == "failed"
        assert "connection closed" in failed.error_message

    def test_new_connection_supersedes_previous(self, client, all_test_users, db, monkeypatch):
        from starlette.websockets import WebSocket

        import routes.benchmarks as bench_routes

        closes = []
        real_close = WebSocket.close

        async def _close(self, code=1000, reason=None):
            closes.append((self, code))
            await real_close(self, code=code, reason=reason)

        monkeypatch.setattr(WebSocket, "close", _close)
        agent = _make_agent(db, name="ws-dup-agent", status="connected")
        with self._connect(client, agent) as first:
            first.send_json({"type": "heartbeat", "status": "connected"})
            first_server_ws = bench_routes._agent_ws_connections[agent.id]
            with self._connect(client, agent) as second:
                second.send_json({"type": "heartbeat", "status": "connected"})
                second_server_ws = bench_routes._agent_ws_connections[agent.id]

        assert second_server_ws is not first_server_ws
        assert (first_server_ws, bench_routes._WS_CLOSE_SUPERSEDED) in closes

    def test_connect_spares_run_sent_on_this_connection_while_closing_previous(
        self,
        client,
        all_test_users,
        db,
        monkeypatch,
    ):
        from starlette.websockets import WebSocket

        import routes.benchmarks as bench_routes

        agent = _make_agent(db, name="ws-supersede-race-agent", status="connected")
        run = _make_run(db, status="running", agent_id=agent.id)
        bench_routes._run_owner[run.id] = bench_routes._DISPATCHING
        real_close = WebSocket.close

        async def _close(self, code=1000, reason=None):
            if code == bench_routes._WS_CLOSE_SUPERSEDED:
                # A worker-thread dispatch sends the run on the new connection
                # while the superseded one is still closing.
                bench_routes._run_owner[run.id] = bench_routes._agent_ws_connections[agent.id]
            await real_close(self, code=code, reason=reason)

        monkeypatch.setattr(WebSocket, "close", _close)
        with self._connect(client, agent) as first:
            first.send_json({"type": "heartbeat", "status": "connected"})
            with self._connect(client, agent) as second:
                second.send_json({"type": "heartbeat", "status": "connected"})

        db.expire_all()
        # Failed only by the teardown of the connection it was sent on, not by
        # that connection's connect sweep.
        assert "connection closed" in db.query(BenchmarkRun).get(run.id).error_message


class TestDispatchToAgentTimeout:
    """dispatch_to_agent's timeout: a send that never started is abandoned (False,
    caller releases); one already writing keeps the claim (True)."""

    @pytest.fixture
    def loop(self, monkeypatch):
        import asyncio
        import threading

        import routes.benchmarks as bench_routes

        loop = asyncio.new_event_loop()
        t = threading.Thread(target=loop.run_forever, daemon=True)
        t.start()
        monkeypatch.setattr(bench_routes, "_main_loop", loop)
        monkeypatch.setattr(bench_routes, "_DISPATCH_TIMEOUT_S", 0.05)
        yield loop
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=2)
        loop.close()

    def test_unstarted_send_is_abandoned(self, loop, monkeypatch):
        import time

        import routes.benchmarks as bench_routes

        landed = []

        async def _send(agent_id, command):
            landed.append(command["run_id"])
            return True

        monkeypatch.setattr(bench_routes, "send_command_to_agent", _send)
        loop.call_soon_threadsafe(time.sleep, 0.3)  # loop busy: the send cannot start in time
        assert bench_routes.dispatch_to_agent(1, {"type": "run", "run_id": 7}) is False
        time.sleep(0.5)
        assert landed == []

    def test_started_send_keeps_claim(self, loop, monkeypatch):
        import asyncio
        import time

        import routes.benchmarks as bench_routes

        landed = []

        async def _slow_send(agent_id, command):
            await asyncio.sleep(0.3)
            landed.append(command["run_id"])
            return True

        monkeypatch.setattr(bench_routes, "send_command_to_agent", _slow_send)
        assert bench_routes.dispatch_to_agent(1, {"type": "run", "run_id": 7}) is True
        time.sleep(0.5)
        assert landed == [7]


# ============================================================================
# 18. Gated dispatch — atomic claim-before-dispatch (H1)
# ============================================================================


class TestGatedDispatchClaim:
    """`_dispatch_next_group_child` claims the next child atomically before
    dispatch, so concurrent terminal events can't double-dispatch the same run."""

    async def test_dispatch_claimsAndSendsOneChild(self, db):
        from routes.benchmarks import _dispatch_next_group_child
        from services.benchmark_service import BenchmarkService

        group = _make_run_group(db, status="running", total_runs=2)
        agent = _make_agent(db, name="gated-agent", status="connected")
        nxt = _make_run(db, run_group_id=group.id, variant_label="c2", status="pending", agent_id=agent.id)
        svc = BenchmarkService(db)

        sent = []

        async def _fake_send(agent_id, command):
            sent.append((agent_id, command))
            return True

        with patch("routes.benchmarks.send_command_to_agent", _fake_send):
            await _dispatch_next_group_child(svc, agent.id, group.id)
        db.commit()

        db.refresh(nxt)
        assert nxt.status == "running"
        assert len(sent) == 1
        assert sent[0][1]["run_id"] == nxt.id

    async def test_dispatch_secondConcurrentCallNoOps(self, db):
        # Two terminal events both try to advance the sweep. The first claims +
        # sends the lowest-id pending child; the second finds it already RUNNING
        # and must NOT send a duplicate (single aiperf invocation guarantee).
        from routes.benchmarks import _dispatch_next_group_child
        from services.benchmark_service import BenchmarkService

        group = _make_run_group(db, status="running", total_runs=2)
        agent = _make_agent(db, name="gated-race-agent", status="connected")
        nxt = _make_run(db, run_group_id=group.id, variant_label="only-pending", status="pending", agent_id=agent.id)
        svc = BenchmarkService(db)

        sends = []

        async def _fake_send(agent_id, command):
            sends.append(command["run_id"])
            return True

        with patch("routes.benchmarks.send_command_to_agent", _fake_send):
            await _dispatch_next_group_child(svc, agent.id, group.id)
            await _dispatch_next_group_child(svc, agent.id, group.id)
        db.commit()

        db.refresh(nxt)
        assert nxt.status == "running"
        assert sends == [nxt.id]  # dispatched exactly once

    async def test_dispatch_revertsClaimWhenSendFails(self, db):
        # A winning claim whose WS send fails must revert the child to PENDING so
        # a later terminal event / reconnect can re-dispatch it (not wedge RUNNING).
        from routes.benchmarks import _dispatch_next_group_child
        from services.benchmark_service import BenchmarkService

        group = _make_run_group(db, status="running", total_runs=2)
        agent = _make_agent(db, name="gated-fail-agent", status="connected")
        nxt = _make_run(db, run_group_id=group.id, variant_label="c2", status="pending", agent_id=agent.id)
        svc = BenchmarkService(db)

        async def _fake_send(agent_id, command):
            return False  # WS send failed

        with patch("routes.benchmarks.send_command_to_agent", _fake_send):
            await _dispatch_next_group_child(svc, agent.id, group.id)
        db.commit()

        db.refresh(nxt)
        assert nxt.status == "pending"
        assert nxt.started_at is None


def test_complete_run_counts_aiperf_error_records_as_failures(db):
    """Regression: aiperf request_count is SUCCESSFUL records; error_request_count
    must be counted as failures. Previously failed was hardcoded 0 / success 100%,
    masking real upstream errors (e.g. truncated streams)."""
    from services.benchmark_service import BenchmarkService

    run = _make_run(
        db, status="running", total_requests=0, successful_requests=0, failed_requests=0, success_rate_pct=0.0
    )
    db.commit()

    raw = {
        "request_count": {"avg": 886.0},  # successful records
        "error_request_count": {"avg": 114.0},  # error records (truncated/4xx/5xx)
        "request_latency": {"p50": 2000.0, "p99": 5000.0, "avg": 2500.0},
        "request_throughput": {"avg": 24.0},
        "output_token_throughput": {"avg": 3000.0},
        "output_sequence_length": {"avg": 128.0},
        "input_sequence_length": {"avg": 5000.0},
        "benchmark_duration": {"avg": 36.5},
    }
    BenchmarkService(db).complete_run_with_aiperf_result(run.id, raw)
    db.refresh(run)

    assert run.successful_requests == 886
    assert run.failed_requests == 114
    assert run.total_requests == 1000
    assert run.success_rate_pct == 88.6
    assert run.result_json["failed"] == 114
    assert run.result_json["success_rate_pct"] == 88.6


class TestMintBenchmarkAgentToken:
    """POST /api/benchmarks/agents/{id}/token (require_operator).

    External agents (awsbnkctl) register with an operator token and then need an
    agent-bound token for the WebSocket, which requires an ``agent_id`` claim
    under BENCHMARK_AGENT_AUTH_REQUIRED. This route mints exactly that token.
    Unscoped agents need admin; project-scoped agents need project ownership.
    """

    def _mint(self, client, headers, agent_id):
        return client.post(f"/api/benchmarks/agents/{agent_id}/token", headers=headers)

    def _bearer(self, token):
        return {"Authorization": f"Bearer {token}"}

    def _ws(self, token=None, headers=None):
        ws = MagicMock()
        ws.query_params = {"token": token} if token is not None else {}
        ws.headers = headers or {}
        return ws

    def test_admin_mints_agent_bound_token(self, client, admin_headers, sample_user, db):
        from services.auth_service import decode_token

        agent = _make_agent(db, name="ext-agent")
        resp = self._mint(client, admin_headers, agent.id)
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        data = resp.json()
        assert data["agent_id"] == agent.id
        assert data["agent_name"] == "ext-agent"
        payload = decode_token(data["token"])
        assert payload["agent_id"] == agent.id
        assert payload["role"] == "agent"
        assert payload["sub"] == f"agent:{agent.id}"
        # expires_at in the body matches the token's exp claim (365 days).
        expires_at = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
        assert abs(expires_at.timestamp() - payload["exp"]) < 2
        assert expires_at - datetime.now(UTC) > timedelta(days=364)

    def test_minted_token_is_accepted_by_the_agent_websocket_gate(
        self, client, admin_headers, sample_user, db, monkeypatch
    ):
        from routes.benchmarks import _agent_ws_authorized

        monkeypatch.setattr("routes.benchmarks.settings.BENCHMARK_AGENT_AUTH_REQUIRED", True)
        agent = _make_agent(db, name="ws-agent")
        other = _make_agent(db, name="ws-agent-other")
        token = self._mint(client, admin_headers, agent.id).json()["token"]
        assert _agent_ws_authorized(self._ws(token), agent.id) is None
        # Bound to this agent only: connecting as another id is rejected.
        assert _agent_ws_authorized(self._ws(token), other.id) == 4401

    def test_agent_token_bound_on_global_jwt_ws_path(self, client, admin_headers, sample_user, db, monkeypatch):
        from routes.benchmarks import _agent_ws_authorized

        monkeypatch.setattr("routes.benchmarks.settings.BENCHMARK_AGENT_AUTH_REQUIRED", False)
        monkeypatch.setattr("routes.benchmarks.settings.REQUIRE_AUTH", True)
        agent = _make_agent(db, name="l2-agent")
        other = _make_agent(db, name="l2-agent-other")
        token = self._mint(client, admin_headers, agent.id).json()["token"]
        assert _agent_ws_authorized(self._ws(token), agent.id) is None
        # 4401 (re-mint), not 4001 (reconnect): the token is valid but not this agent's.
        assert _agent_ws_authorized(self._ws(token), other.id) == 4401
        assert client.delete(f"/api/benchmarks/agents/{agent.id}", headers=admin_headers).status_code == 204
        assert _agent_ws_authorized(self._ws(token), agent.id) == 4401
        assert _agent_ws_authorized(self._ws("not.a.token"), agent.id) == 4001

    def test_viewer_cannot_mint(self, client, viewer_headers, all_test_users, db):
        agent = _make_agent(db, name="viewer-agent")
        assert self._mint(client, viewer_headers, agent.id).status_code == 403

    def test_operator_cannot_mint_for_unscoped_agent(self, client, operator_headers, db):
        agent = _make_agent(db, name="unscoped-agent")
        assert self._mint(client, operator_headers, agent.id).status_code == 403

    def test_project_owner_operator_mints(self, client, operator_headers, db, make_project):
        owner = db.query(User).filter(User.username == "testoperator").one()
        project = make_project(user_id=owner.id)
        agent = _make_agent(db, name="owned-agent", project_id=project.id)
        assert self._mint(client, operator_headers, agent.id).status_code == 200

    def test_non_owner_operator_cannot_mint(self, client, operator_headers, db, make_project, make_user):
        project = make_project(user_id=make_user(role="operator").id)
        agent = _make_agent(db, name="foreign-agent", project_id=project.id)
        assert self._mint(client, operator_headers, agent.id).status_code == 403

    def test_unknown_agent_404(self, client, operator_headers, db):
        assert self._mint(client, operator_headers, 999999).status_code == 404

    def test_agent_named_like_a_user_cannot_act_as_that_user(self, client, admin_headers, sample_user, db):
        from services.auth_service import create_access_token

        agent = _make_agent(db, name="testadmin")
        token = self._mint(client, admin_headers, agent.id).json()["token"]
        assert client.get("/api/auth/me", headers=self._bearer(token)).status_code == 401
        # A token shaped like the earlier sub=<agent name> form is refused too.
        legacy = create_access_token({"agent_id": agent.id, "role": "agent", "sub": "testadmin"})
        assert client.get("/api/auth/me", headers=self._bearer(legacy)).status_code == 401
        assert client.get("/api/benchmarks/agents", headers=self._bearer(legacy)).status_code == 401

    def test_agent_token_rejected_on_rest_routes(self, client, admin_headers, sample_user, db):
        agent = _make_agent(db, name="rest-agent")
        token = self._mint(client, admin_headers, agent.id).json()["token"]
        assert client.get("/api/benchmarks/agents", headers=self._bearer(token)).status_code == 401
        other = _make_agent(db, name="rest-agent-other")
        assert self._mint(client, self._bearer(token), other.id).status_code == 401

    def test_deleted_agent_token_rejected(self, client, admin_headers, sample_user, db, monkeypatch):
        from routes.benchmarks import _agent_ws_authorized

        monkeypatch.setattr("routes.benchmarks.settings.BENCHMARK_AGENT_AUTH_REQUIRED", True)
        agent = _make_agent(db, name="doomed-agent")
        agent_id = agent.id
        token = self._mint(client, admin_headers, agent_id).json()["token"]
        assert client.delete(f"/api/benchmarks/agents/{agent_id}", headers=admin_headers).status_code == 204
        assert _agent_ws_authorized(self._ws(token), agent_id) == 4401
        resp = client.post(
            "/api/benchmarks/agents",
            json={"name": "doomed-agent", "hostname": "h", "ip_address": "10.0.0.9"},
            headers=self._bearer(token),
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "AGENT_AUTH_INVALID"

    def test_agent_token_writes_only_as_its_own_agent(self, client, admin_headers, sample_user, db, monkeypatch):
        monkeypatch.setattr("routes.benchmarks.settings.BENCHMARK_AGENT_AUTH_REQUIRED", True)
        agent = _make_agent(db, name="self-agent")
        _make_agent(db, name="victim-agent")
        headers = self._bearer(self._mint(client, admin_headers, agent.id).json()["token"])

        resp = client.post(
            "/api/benchmarks/agents",
            json={"name": "victim-agent", "hostname": "h", "ip_address": "10.0.0.9"},
            headers=headers,
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "AGENT_AUTH_FORBIDDEN"
        resp = client.post(
            "/api/benchmarks/agents",
            json={"name": "self-agent", "hostname": "h2", "ip_address": "10.0.0.9"},
            headers=headers,
        )
        assert resp.status_code == 201

        resp = client.post(
            "/api/benchmarks/results/aiperf?agent_name=victim-agent",
            json=_aiperf_raw_payload(),
            headers=headers,
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "AGENT_AUTH_FORBIDDEN"
        resp = client.post("/api/benchmarks/results/aiperf", json=_aiperf_raw_payload(), headers=headers)
        assert resp.status_code == 201
        run = db.query(BenchmarkRun).filter(BenchmarkRun.id == resp.json()["id"]).one()
        assert run.agent_id == agent.id

    def test_delete_closes_the_agents_live_websocket(self, client, admin_headers, sample_user, db, monkeypatch):
        import asyncio
        import threading
        import time
        from unittest.mock import AsyncMock

        import routes.benchmarks as bm

        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setattr(bm, "_main_loop", loop)
            agent = _make_agent(db, name="live-agent")
            keep = _make_agent(db, name="live-agent-keep")
            ws, other_ws = MagicMock(close=AsyncMock()), MagicMock(close=AsyncMock())
            monkeypatch.setitem(bm._agent_ws_connections, agent.id, ws)
            monkeypatch.setitem(bm._agent_ws_connections, keep.id, other_ws)
            assert client.delete(f"/api/benchmarks/agents/{agent.id}", headers=admin_headers).status_code == 204
            for _ in range(50):
                if ws.close.await_count > 0:
                    break
                time.sleep(0.01)
            ws.close.assert_awaited_once_with(code=4401)
            assert agent.id not in bm._agent_ws_connections
            other_ws.close.assert_not_awaited()
            assert bm._agent_ws_connections[keep.id] is other_ws
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=5)
            loop.close()

    def test_mint_custom_expires_in_days(self, client, admin_headers, sample_user, db):
        agent = _make_agent(db, name="custom-expiry-agent")
        resp = client.post(
            f"/api/benchmarks/agents/{agent.id}/token?expires_in_days=30",
            headers=admin_headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        expires_at = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
        remaining = expires_at - datetime.now(UTC)
        assert timedelta(days=29) < remaining <= timedelta(days=30)

        # Bounds checking
        assert (
            client.post(f"/api/benchmarks/agents/{agent.id}/token?expires_in_days=0", headers=admin_headers).status_code
            == 422
        )
        assert (
            client.post(
                f"/api/benchmarks/agents/{agent.id}/token?expires_in_days=3651", headers=admin_headers
            ).status_code
            == 422
        )

    def test_rotate_agent_token_revokes_old_token(self, client, admin_headers, sample_user, db, monkeypatch):
        from routes.benchmarks import _agent_ws_authorized

        monkeypatch.setattr("routes.benchmarks.settings.BENCHMARK_AGENT_AUTH_REQUIRED", True)
        agent = _make_agent(db, name="rotating-agent")
        t1_resp = self._mint(client, admin_headers, agent.id)
        assert t1_resp.status_code == 200
        t1 = t1_resp.json()["token"]

        assert _agent_ws_authorized(self._ws(t1), agent.id) is None

        rotate_resp = client.post(f"/api/benchmarks/agents/{agent.id}/token/rotate", headers=admin_headers)
        assert rotate_resp.status_code == 200
        t2 = rotate_resp.json()["token"]
        assert t1 != t2

        # Old token is revoked on WS
        assert _agent_ws_authorized(self._ws(t1), agent.id) == 4401
        # New token is accepted on WS
        assert _agent_ws_authorized(self._ws(t2), agent.id) is None

        # Old token is revoked on REST ingest
        res1 = client.post(
            "/api/benchmarks/agents",
            json={"name": "rotating-agent", "hostname": "h", "ip_address": "10.0.0.9"},
            headers=self._bearer(t1),
        )
        assert res1.status_code == 400
        assert res1.json()["error"]["code"] == "AGENT_AUTH_REVOKED"

        # New token is accepted on REST ingest
        res2 = client.post(
            "/api/benchmarks/agents",
            json={"name": "rotating-agent", "hostname": "h", "ip_address": "10.0.0.9"},
            headers=self._bearer(t2),
        )
        assert res2.status_code == 201

    def test_revoke_agent_token_endpoint(self, client, admin_headers, sample_user, db, monkeypatch):
        from routes.benchmarks import _agent_ws_authorized

        monkeypatch.setattr("routes.benchmarks.settings.BENCHMARK_AGENT_AUTH_REQUIRED", True)
        agent = _make_agent(db, name="revoked-agent")
        token = self._mint(client, admin_headers, agent.id).json()["token"]
        assert _agent_ws_authorized(self._ws(token), agent.id) is None

        del_resp = client.delete(f"/api/benchmarks/agents/{agent.id}/token", headers=admin_headers)
        assert del_resp.status_code == 204

        # Agent still exists
        assert client.get(f"/api/benchmarks/agents/{agent.id}", headers=admin_headers).status_code == 200
        # But token is rejected
        assert _agent_ws_authorized(self._ws(token), agent.id) == 4401

    def test_minter_offboarding_revokes_agent_token(self, client, make_user, db, monkeypatch):
        from routes.benchmarks import _agent_ws_authorized
        from services.auth_service import mint_agent_token

        monkeypatch.setattr("routes.benchmarks.settings.BENCHMARK_AGENT_AUTH_REQUIRED", True)
        minter = make_user(username="tempminter", role="admin")
        agent = _make_agent(db, name="minter-offboard-agent")
        token, _ = mint_agent_token(
            agent.id,
            created_by=minter.id,
            token_version=agent.token_version,
        )
        assert _agent_ws_authorized(self._ws(token), agent.id) is None

        # Offboard minter
        minter.is_active = False
        db.commit()

        # Token is rejected on WS
        assert _agent_ws_authorized(self._ws(token), agent.id) == 4401
        # Token is rejected on REST
        res = client.post(
            "/api/benchmarks/agents",
            json={"name": "minter-offboard-agent", "hostname": "h", "ip_address": "10.0.0.9"},
            headers=self._bearer(token),
        )
        assert res.status_code == 400
        assert res.json()["error"]["code"] == "AGENT_AUTH_REVOKED"

    def test_unscoped_agent_deletion_requires_admin(self, client, operator_headers, admin_headers, all_test_users, db):
        agent = _make_agent(db, name="unscoped-del-agent")
        # Operator cannot delete unscoped agent (m2)
        assert client.delete(f"/api/benchmarks/agents/{agent.id}", headers=operator_headers).status_code == 403
        # Admin can delete unscoped agent
        assert client.delete(f"/api/benchmarks/agents/{agent.id}", headers=admin_headers).status_code == 204

    def test_websocket_auth_via_headers(self, client, admin_headers, sample_user, db, monkeypatch):
        from routes.benchmarks import _agent_ws_authorized

        monkeypatch.setattr("routes.benchmarks.settings.BENCHMARK_AGENT_AUTH_REQUIRED", True)
        agent = _make_agent(db, name="header-auth-agent")
        token = self._mint(client, admin_headers, agent.id).json()["token"]

        # Via Sec-WebSocket-Protocol
        ws_proto = self._ws(headers={"sec-websocket-protocol": f"bearer, {token}"})
        assert _agent_ws_authorized(ws_proto, agent.id) is None

        # Via Authorization header
        ws_auth = self._ws(headers={"authorization": f"Bearer {token}"})
        assert _agent_ws_authorized(ws_auth, agent.id) is None

    def test_role_agent_missing_agent_id_rejected_on_layer2(self, client, admin_headers, db, monkeypatch):
        from routes.benchmarks import _agent_ws_authorized
        from services.auth_service import create_access_token

        monkeypatch.setattr("routes.benchmarks.settings.BENCHMARK_AGENT_AUTH_REQUIRED", False)
        monkeypatch.setattr("routes.benchmarks.settings.REQUIRE_AUTH", True)
        agent = _make_agent(db, name="l2-claimless-agent")

        # Mint token with role=agent but no agent_id claim
        token = create_access_token({"role": "agent", "sub": "agent:anonymous"})
        # Must close 4401 (m4 fail-closed)
        assert _agent_ws_authorized(self._ws(token), agent.id) == 4401


# ============================================================================
# Run correctness — saved-config merge, zero-request results, peak rps,
# run-group counters, run-list search/sort/paging
# ============================================================================


class TestTriggerRunSavedConfigMerge:
    """A saved config's load shape must reach aiperf; the target/proxy still owns what is tested."""

    def _trigger(self, client, operator_headers, make_k8s_cluster, db, name, body):
        cluster = make_k8s_cluster(name=f"{name}-cluster")
        target = _make_target(db, cluster.id, name=f"{name}-target")
        proxy = _make_proxy(db, target.id, status="ready", proxy_url="http://envoy.perf:10080")
        agent = _make_agent(db, name=f"{name}-agent", status="connected")
        with patch("routes.benchmarks.dispatch_to_agent", return_value=True):
            resp = client.post(
                f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run",
                json={"agent_id": agent.id, **body},
                headers=operator_headers,
            )
        assert resp.status_code == 201
        db.expire_all()
        return db.query(BenchmarkRun).get(resp.json()["run_id"]).config_snapshot

    def test_saved_load_shape_beats_defaults(self, client, operator_headers, make_k8s_cluster, db):
        cfg = _make_config(
            db,
            name="merge-cfg",
            config_json={
                "concurrency": 7,
                "request_count": 42,
                "output_tokens_mean": 1024,
                "url": "http://somewhere-else:8000",
                "model": "other-model",
            },
        )
        snap = self._trigger(client, operator_headers, make_k8s_cluster, db, "merge", {"config_id": cfg.id})
        assert snap["concurrency"] == 7
        assert snap["request_count"] == 42
        assert snap["output_tokens_mean"] == 1024
        # Identity is the proxy's, never the saved config's.
        assert snap["url"] == "http://envoy.perf:10080"
        assert snap["model"] == "tinyllama"

    def test_explicit_fields_beat_saved(self, client, operator_headers, make_k8s_cluster, db):
        cfg = _make_config(db, name="explicit-cfg", config_json={"request_count": 42, "output_tokens_mean": 1024})
        snap = self._trigger(
            client,
            operator_headers,
            make_k8s_cluster,
            db,
            "explicit",
            {"config_id": cfg.id, "total_requests": 9, "max_tokens": 16},
        )
        assert snap["request_count"] == 9
        assert snap["output_tokens_mean"] == 16

    def test_defaults_without_saved_config(self, client, operator_headers, make_k8s_cluster, db):
        snap = self._trigger(client, operator_headers, make_k8s_cluster, db, "defaults", {})
        assert snap["concurrency"] == 50
        assert snap["request_count"] == 250


class TestZeroRequestResults:
    """A result with no requests measured nothing: stored as failed, success empty."""

    def test_raw_aiperf_zero_requests_is_failed(self, client, operator_headers, db):
        payload = {**_aiperf_raw_payload(), "request_count": {"avg": 0}}
        resp = client.post("/api/benchmarks/results/aiperf", json=payload, headers=operator_headers)
        assert resp.status_code in (200, 201)
        run = db.query(BenchmarkRun).order_by(BenchmarkRun.id.desc()).first()
        assert run.status == "failed"
        assert run.success_rate_pct is None
        assert "No requests" in run.error_message

    def test_push_zero_requests_is_failed(self, client, operator_headers, db):
        payload = _result_push_payload(total_requests=0, successful=0, failed=0, success_rate_pct=100.0)
        resp = client.post("/api/benchmarks/results", json=payload, headers=operator_headers)
        assert resp.status_code in (200, 201)
        run = db.query(BenchmarkRun).order_by(BenchmarkRun.id.desc()).first()
        assert run.status == "failed"
        assert run.success_rate_pct is None

    def test_raw_aiperf_peak_rps_is_not_the_average(self, client, operator_headers, db):
        resp = client.post("/api/benchmarks/results/aiperf", json=_aiperf_raw_payload(), headers=operator_headers)
        assert resp.status_code in (200, 201)
        run = db.query(BenchmarkRun).order_by(BenchmarkRun.id.desc()).first()
        assert run.status == "completed"
        assert run.overall_rps == 20.0
        assert run.peak_rps is None


class TestDeleteRunRecountsGroup:
    def test_delete_child_recounts_group(self, client, operator_headers, db):
        group = _make_run_group(db, status="completed", total_runs=3, completed_runs=2, failed_runs=1)
        keep = _make_run(db, run_group_id=group.id, status="completed", overall_rps=80.0)
        _make_run(db, run_group_id=group.id, status="completed", overall_rps=120.0)
        failed = _make_run(db, run_group_id=group.id, status="failed")
        assert client.delete(f"/api/benchmarks/runs/{failed.id}", headers=operator_headers).status_code == 204
        db.expire_all()
        group = db.query(BenchmarkRunGroup).get(group.id)
        assert (group.total_runs, group.completed_runs, group.failed_runs) == (2, 2, 0)
        assert group.status == "completed"
        assert group.peak_rps == 120.0
        assert keep.id in {v["run_id"] for v in group.aggregate_json["variants"]}

    def test_delete_last_child_removes_group(self, client, operator_headers, db):
        group = _make_run_group(db, status="completed", total_runs=1, completed_runs=1)
        only = _make_run(db, run_group_id=group.id, status="completed")
        assert client.delete(f"/api/benchmarks/runs/{only.id}", headers=operator_headers).status_code == 204
        db.expire_all()
        assert db.query(BenchmarkRunGroup).get(group.id) is None


class TestListRunsSearchSortPaging:
    def _seed(self, db):
        return [
            _make_run(db, run_label="alpha-envoy", proxy="envoy", latency_p99=0.3),
            _make_run(db, run_label="beta-bnk", proxy="f5-bnk", latency_p99=0.1),
            _make_run(db, run_label="gamma-bnk", proxy="f5-bnk", latency_p99=None),
        ]

    def test_search_covers_all_runs(self, client, viewer_headers, all_test_users, db):
        self._seed(db)
        resp = client.get("/api/benchmarks/runs?q=bnk", headers=viewer_headers)
        assert resp.status_code == 200
        assert resp.json()["total"] == 2
        assert {r["run_label"] for r in resp.json()["runs"]} == {"beta-bnk", "gamma-bnk"}

    def test_sort_puts_nulls_last_both_ways(self, client, viewer_headers, all_test_users, db):
        self._seed(db)
        asc = client.get("/api/benchmarks/runs?sort=latency_p99&order=asc", headers=viewer_headers).json()["runs"]
        desc = client.get("/api/benchmarks/runs?sort=latency_p99&order=desc", headers=viewer_headers).json()["runs"]
        assert [r["run_label"] for r in asc] == ["beta-bnk", "alpha-envoy", "gamma-bnk"]
        assert [r["run_label"] for r in desc] == ["alpha-envoy", "beta-bnk", "gamma-bnk"]

    def test_paging_reports_total(self, client, viewer_headers, all_test_users, db):
        self._seed(db)
        data = client.get("/api/benchmarks/runs?limit=2&offset=2", headers=viewer_headers).json()
        assert data["total"] == 3
        assert len(data["runs"]) == 1

    def test_unknown_sort_falls_back_to_created_at(self, client, viewer_headers, all_test_users, db):
        self._seed(db)
        assert client.get("/api/benchmarks/runs?sort=drop_table", headers=viewer_headers).status_code == 200

    def test_bad_order_rejected(self, client, viewer_headers, all_test_users, db):
        assert client.get("/api/benchmarks/runs?order=sideways", headers=viewer_headers).status_code == 422


class TestBenchmarkReaper:
    """Status must not outlive the connection that backs it."""

    def test_dead_agent_disconnected_and_its_running_run_failed(self, db):
        from services.benchmark_service import BenchmarkService

        old = datetime.now(UTC) - timedelta(minutes=10)
        dead = _make_agent(db, name="reaper-dead", status="connected")
        live = _make_agent(db, name="reaper-live", status="connected")
        dead.last_heartbeat = live.last_heartbeat = old
        stuck = _make_run(db, status="running", agent_id=dead.id)
        ok = _make_run(db, status="running", agent_id=live.id)
        stuck.started_at = ok.started_at = old
        db.commit()

        result = BenchmarkService(db).reap_stale_state(live_agent_ids={live.id})
        db.commit()
        assert result["agents_disconnected"] == [dead.id]
        assert result["runs_failed"] == [stuck.id]
        db.refresh(live)
        db.refresh(ok)
        assert live.status == "connected" and ok.status == "running"

    def test_old_pending_run_fails_but_queued_sweep_child_waits(self, db):
        from services.benchmark_service import BenchmarkService

        agent = _make_agent(db, name="reaper-sweep", status="connected")
        old = datetime.now(UTC) - timedelta(hours=7)
        orphan = _make_run(db, status="pending")
        group = _make_run_group(db, status="running", total_runs=2)
        _make_run(db, status="running", agent_id=agent.id, run_group_id=group.id)
        queued = _make_run(db, status="pending", agent_id=agent.id, run_group_id=group.id)
        orphan.created_at = queued.created_at = old
        db.commit()

        result = BenchmarkService(db).reap_stale_state(live_agent_ids={agent.id})
        assert result["runs_failed"] == [orphan.id]
        assert queued.id not in result["runs_failed"]


class TestTriggerRunOverrides:
    def test_overrides_beat_saved_config_and_null_unsets(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="ovr-cluster")
        target = _make_target(db, cluster.id, name="ovr-target")
        proxy = _make_proxy(db, target.id, status="ready", proxy_url="http://envoy.perf:10080")
        agent = _make_agent(db, name="ovr-agent", status="connected")
        cfg = _make_config(db, name="ovr-cfg", config_json={"concurrency": 7, "request_count": 42})
        body = {
            "agent_id": agent.id,
            "config_id": cfg.id,
            "overrides": {
                "request_rate": 20,
                "arrival_pattern": "poisson",
                "request_count": None,
                "url": "http://evil",
            },
        }
        with patch("routes.benchmarks.dispatch_to_agent", return_value=True):
            resp = client.post(
                f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run", json=body, headers=operator_headers
            )
        assert resp.status_code == 201
        db.expire_all()
        snap = db.query(BenchmarkRun).get(resp.json()["run_id"]).config_snapshot
        assert snap["request_rate"] == 20 and snap["arrival_pattern"] == "poisson" and snap["concurrency"] == 7
        # Cleared: the saved 42 is dropped, and an open-loop run gets no
        # closed-loop request-count default that would end it early.
        assert "request_count" not in snap
        assert snap["url"] == "http://envoy.perf:10080"

    def test_internal_override_keys_rejected(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="ovr-bad-cluster")
        target = _make_target(db, cluster.id, name="ovr-bad-target")
        proxy = _make_proxy(db, target.id, status="ready")
        resp = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{proxy.id}/run",
            json={"overrides": {"trace_url": "http://x", "_proxy_type": "y"}},
            headers=operator_headers,
        )
        assert resp.status_code == 422


class TestRunGroupCurves:
    def test_curves_align_points_and_flag_mismatch(self, client, viewer_headers, all_test_users, db):
        a = _make_run_group(db, scenario_key="mixed-workload", proxy="f5-bnk", status="completed")
        b = _make_run_group(db, scenario_key="mixed-workload", proxy="haproxy", status="completed", model="other")
        for g, p99 in ((a, 120.0), (b, 300.0)):
            _make_run(
                db,
                run_group_id=g.id,
                variant_label="short-c50",
                status="completed",
                result_json={"aiperf_metrics": {"ttft": {"p50": 50.0, "p99": p99}}},
            )
            _make_run(db, run_group_id=g.id, variant_label="short-c100", status="failed")
        assert client.get("/api/benchmarks/run-groups", headers=viewer_headers).json()["total"] == 2
        resp = client.post(
            "/api/benchmarks/run-groups/curves", json={"group_ids": [a.id, b.id]}, headers=viewer_headers
        )
        assert resp.status_code == 200
        data = resp.json()
        assert [len(g["points"]) for g in data["groups"]] == [1, 1]  # failed children are not points
        assert [g["points"][0]["ttft_p99"] for g in data["groups"]] == [120.0, 300.0]
        assert data["mismatch_reasons"] == ["different models"]


class TestV4110BenchmarksParity:
    """v4.11.0 regression guards: SSRF, dead enums, scoping, in-cluster agent, simulator, blueprints & A/B."""

    def test_ssrf_and_dead_options_rejected(self, client, operator_headers, make_k8s_cluster, db):
        cluster = make_k8s_cluster(name="v4110-sec-cluster")
        target = _make_target(db, cluster.id, name="v4110-sec-target")
        for bad_url in ("http://localhost:8000", "http://169.254.169.254/latest", "http://127.0.0.1:8080"):
            assert (
                client.post(
                    "/api/benchmarks/targets",
                    json={"name": "bad", "cluster_id": cluster.id, "llm_base_url": bad_url, "llm_model": "m"},
                    headers=operator_headers,
                ).status_code
                == 422
            )
        assert (
            client.post(
                "/api/benchmarks/configs",
                json={"name": "bad-tool", "tool": "llm-bench", "config_json": {"url": "http://vllm.default:8000"}},
                headers=operator_headers,
            ).status_code
            == 422
        )
        for ptype in ("envoy", "nginx", "haproxy", "nodeport"):
            assert (
                client.post(
                    f"/api/benchmarks/targets/{target.id}/proxies",
                    json={"proxy_type": ptype},
                    headers=operator_headers,
                ).status_code
                == 422
            )

    def test_scope_filters_incluster_simulator_and_blueprint_ab(
        self, client, operator_headers, viewer_headers, all_test_users, make_k8s_cluster, db
    ):
        cluster = make_k8s_cluster(name="v4110-bnk-c2")
        for ep in ("/api/benchmarks/targets", "/api/benchmarks/runs", "/api/benchmarks/run-groups", "/api/benchmarks/agents", "/api/benchmarks/configs", "/api/benchmarks/summary"):
            assert client.get(f"{ep}?project_id=all&cluster_id=all", headers=viewer_headers).status_code == 200

        bp_resp = client.get("/api/benchmarks/blueprints", headers=viewer_headers)
        assert bp_resp.status_code == 200 and bp_resp.json()["total"] >= 5

        assert client.get(f"/api/benchmarks/clusters/{cluster.id}/readiness", headers=viewer_headers).status_code == 200

        with (
            patch("services.benchmark_agent_provision_service.apply_cluster_manifests"),
            patch("services.benchmark_agent_provision_service.delete_cluster_manifests"),
            patch("core.config.settings.FORGE_EXTERNAL_URL", "https://forge.example.com"),
        ):
            ag = client.post(f"/api/benchmarks/clusters/{cluster.id}/incluster-agent", json={}, headers=operator_headers)
            assert ag.status_code == 201 and ag.json()["deployment_name"] == "f5-benchmark-agent"
            assert client.get(f"/api/benchmarks/clusters/{cluster.id}/readiness", headers=viewer_headers).status_code == 200
            assert client.delete(f"/api/benchmarks/clusters/{cluster.id}/incluster-agent", headers=operator_headers).status_code == 200

        with (
            patch("services.benchmark_agent_provision_service.apply_cluster_manifests"),
            patch("services.benchmark_agent_provision_service.delete_cluster_manifests"),
        ):
            sim1 = client.post(f"/api/benchmarks/clusters/{cluster.id}/simulator", json={}, headers=operator_headers)
            assert sim1.status_code == 201 and sim1.json()["simulator_engine"] == "llm-d-sim"
            assert "v1.1.0" in sim1.json()["image"]
            sim2 = client.post(
                f"/api/benchmarks/clusters/{cluster.id}/simulator",
                json={"simulator_engine": "nvidia-dynamo-mocker", "hardware_profile": "H200_TP1P_TP1D"},
                headers=operator_headers,
            )
            assert sim2.status_code == 201 and sim2.json()["simulator_engine"] == "nvidia-dynamo-mocker"
            assert "1.7.1" in sim2.json()["image"]
            target_id = sim2.json()["target_id"]

        epp_proxy = _make_proxy(
            db, target_id, proxy_type="f5-bnk-epp", status="ready", proxy_url="http://10.0.10.50:80",
        )
        epp_proxy.routing_info = {"epp": "F5 Endpoint Picker (F5EPP sim-epp, InferencePool sim)", "host_header": "sim.forge.local"}
        agent = _make_agent(db, name="v4110-incluster-agent", status="connected")
        db.commit()

        with patch("routes.benchmarks.dispatch_to_agent", return_value=True):
            # Reject invalid A/B when baseline is also EPP
            bad_ab = client.post(
                "/api/benchmarks/run-blueprint",
                json={
                    "blueprint_key": "bnk-243-f5epp-prefix-cache-ab",
                    "target_id": target_id,
                    "ab_compare": True,
                    "baseline_proxy_id": epp_proxy.id,
                    "epp_proxy_id": epp_proxy.id,
                    "agent_id": agent.id,
                },
                headers=operator_headers,
            )
            assert bad_ab.status_code == 400
            # Valid A/B pairs non-EPP baseline (f5-bnk) against f5-bnk-epp
            good_ab = client.post(
                "/api/benchmarks/run-blueprint",
                json={
                    "blueprint_key": "bnk-243-f5epp-prefix-cache-ab",
                    "target_id": target_id,
                    "ab_compare": True,
                    "agent_id": agent.id,
                },
                headers=operator_headers,
            )
            assert good_ab.status_code == 201
            assert len(good_ab.json()["run_group_ids"]) == 2

    def test_cross_namespace_gateway_listener_selection(self):
        from services.proxy_deploy_service import _select_gateway_listener_for_namespace, build_simulator_manifests

        docs, _ = build_simulator_manifests(simulator_engine="llm-d-sim")
        args = docs[1]["spec"]["template"]["spec"]["containers"][0]["args"]
        assert (
            "--model=Qwen/Qwen2.5-72B-Instruct" in args
            and "--prefill-overhead=65ms" in args
            and "--prefill-time-per-token=4ms" in args
            and "--inter-token-latency=22ms" in args
            and "--kv-cache-size=4096" in args
        )
        small_docs, _ = build_simulator_manifests(simulator_engine="llm-d-sim", model_preset="small")
        small_args = small_docs[1]["spec"]["template"]["spec"]["containers"][0]["args"]
        assert "--model=Qwen/Qwen2.5-7B-Instruct" in small_args and "--prefill-time-per-token=600us" in small_args

        listeners = [
            {"name": "http", "port": 80, "protocol": "HTTP", "allowedRoutes": {"namespaces": {"from": "Same"}}},
            {"name": "https", "port": 443, "protocol": "HTTPS", "allowedRoutes": {"namespaces": {"from": "All"}}},
        ]
        chosen, allows = _select_gateway_listener_for_namespace(
            listeners, gw_namespace="default", route_namespace="forge-benchmarks"
        )
        assert allows is True
        assert chosen is not None and chosen["name"] == "https" and chosen["port"] == 443


class TestV4120BenchmarksPhase2Guards:
    """Compact Phase 2 integration error guards: forge-local guard, 3-step validate, BNK version gates, F5EPP picker & simulator presets."""

    def test_simulator_presets_and_gatewayless_direct_baseline(
        self, client, operator_headers, viewer_headers, all_test_users, make_k8s_cluster, db
    ):
        presets = client.get("/api/benchmarks/simulator-presets", headers=viewer_headers)
        assert presets.status_code == 200
        pdata = presets.json()
        assert pdata["default_preset"] == "large" and pdata["default_model"] == "Qwen/Qwen2.5-72B-Instruct"
        assert {p["key"] for p in pdata["model_presets"]} >= {"nano", "small", "medium", "large", "frontier", "custom"}
        assert {h["gpu_family"] for h in pdata["hardware_profiles"]} == {"A100", "H100", "H200", "B200"}

        c4 = make_k8s_cluster(name="v4120-eks-no-gw")
        c4.meta_data = {"bnk_info": {"cne_instance": {"manifest_version": "2.4.1-100.1"}}}
        db.commit()

        rd = client.get(f"/api/benchmarks/clusters/{c4.id}/readiness", headers=viewer_headers)
        assert rd.status_code == 200 and rd.json()["bnk_version"] == "2.4.1"

        with patch("services.benchmark_agent_provision_service.apply_cluster_manifests"):
            sim = client.post(
                f"/api/benchmarks/clusters/{c4.id}/simulator",
                json={"simulator_engine": "nvidia-dynamo-mocker", "model_preset": "large", "hardware_profile": "H200"},
                headers=operator_headers,
            )
        assert sim.status_code == 201
        sjson = sim.json()
        assert sjson["model_preset"] == "large" and sjson["model"] == "Qwen/Qwen2.5-72B-Instruct"
        assert sjson["hardware_profile"] == "H200_TP1P_TP1D"
        # Gateway-less cluster registers 'direct' instead of a fake 'f5-bnk' row
        proxies = client.get(f"/api/benchmarks/targets/{sjson['target_id']}/proxies", headers=viewer_headers).json()
        assert [p["proxy_type"] for p in proxies] == ["direct"]
        assert "ZMQ mode" in proxies[0]["routing_info"]["model_server"]

    def test_forge_local_cluster_dns_blocked_and_target_delete_cancels_runs(
        self, client, operator_headers, make_k8s_cluster, db
    ):
        cluster = make_k8s_cluster(name="v4120-c2")
        cluster.meta_data = {"bnk_info": {"cne_instance": {"manifest_version": "2.4.3"}}}
        db.commit()
        target = _make_target(
            db,
            cluster.id,
            name="v4120-sim-tgt",
            llm_base_url="http://forge-vllm-sim.forge-benchmarks.svc.cluster.local:8000",
        )
        direct_proxy = _make_proxy(
            db,
            target.id,
            proxy_type="direct",
            status="ready",
            proxy_url="http://forge-vllm-sim.forge-benchmarks.svc.cluster.local:8000",
        )
        forge_local = _make_agent(db, name="forge-local", status="connected")
        forge_local.tags = {"builtin": True}
        db.commit()

        # Block dispatching .svc.cluster.local to forge-local on /run, /run-scenario, and /runs
        r1 = client.post(
            f"/api/benchmarks/targets/{target.id}/proxies/{direct_proxy.id}/run",
            json={"agent_id": forge_local.id},
            headers=operator_headers,
        )
        assert r1.status_code == 422 and "In-Cluster Load Agent" in r1.json()["error"]["message"]

        r2 = client.post(
            "/api/benchmarks/runs",
            json={"model": "m", "base_url": "http://forge-vllm-sim.forge-benchmarks.svc.cluster.local:8000"},
            headers=operator_headers,
        )
        assert r2.status_code == 422

        # 3-step validate rejects HTTP 401 (<500 false positive) and forwards Host + Authorization headers
        seen_headers: dict = {}

        def _fake_probe(_db, _tgt, _url, *, headers=None):
            seen_headers.update(headers or {})
            return {"ok": False, "status_code": 401, "message": "Agent HTTP 401 on /v1/models"}

        direct_proxy.routing_info = {"host_header": "sim.forge.local"}
        db.commit()
        with patch("routes.benchmarks._probe_target_via_connected_agent", side_effect=_fake_probe):
            pv = client.post(
                f"/api/benchmarks/targets/{target.id}/proxies/{direct_proxy.id}/validate",
                headers=operator_headers,
            )
        assert pv.status_code == 200 and pv.json()["status"] == "error"
        assert seen_headers.get("Host") == "sim.forge.local"

        # Active/pending runs are failed cleanly when target is deleted
        orphan_run = _make_run(db, target_id=target.id, status="running")
        assert client.delete(f"/api/benchmarks/targets/{target.id}", headers=operator_headers).status_code == 204
        db.refresh(orphan_run)
        assert orphan_run.status == "failed"

    def test_bnk_version_gates_and_f5epp_picker_validation_and_rollback(
        self, client, operator_headers, viewer_headers, all_test_users, make_k8s_cluster, db
    ):
        c2 = make_k8s_cluster(name="v4120-epp-c2")
        c2.meta_data = {"bnk_info": {"cne_instance": {"manifest_version": "2.4.3"}}}
        db.commit()
        target = _make_target(db, c2.id, name="v4120-dynamo-tgt", llm_model="Qwen/Qwen2.5-72B-Instruct")
        epp_proxy = _make_proxy(
            db,
            target.id,
            proxy_type="f5-bnk-epp",
            status="ready",
            helm_release="dyn-pool",
            proxy_url="http://10.0.10.99:80",
        )
        epp_proxy.routing_info = {
            "epp": "F5 Endpoint Picker (F5EPP dyn-pool-epp, InferencePool dyn-pool)",
            "epp_name": "dyn-pool-epp",
            "epp_namespace": "default",
            "engine": "dynamo",
            "nats_url": "nats://nats.default.svc:4222",
            "host_header": "dyn.forge.local",
        }
        incluster_agent = _make_agent(db, name=f"incluster-cluster-{c2.id}", status="running")
        incluster_agent.tags = {"cluster_id": c2.id}
        db.commit()

        # 1. Reject prefill_weight with explicit HTTP 422 message
        bad_w = client.patch(
            f"/api/benchmarks/targets/{target.id}/proxies/{epp_proxy.id}/epp-config",
            json={"picker_type": "linear-weighted-picker", "weights": {"prefill_weight": 1.0}},
            headers=operator_headers,
        )
        assert bad_w.status_code == 422 and "prefill_weight is not supported" in str(bad_w.json())

        # 2. CrashLoop 'Failed to parse' triggers automatic rollback + HTTP 422
        fake_custom = MagicMock()
        fake_core = MagicMock()
        fake_core.read_namespaced_service.return_value = MagicMock()
        with (
            patch("services.proxy_deploy_service.KubernetesService") as mock_k8s,
            patch("services.proxy_deploy_service.k8s_client.CustomObjectsApi", return_value=fake_custom),
            patch("services.proxy_deploy_service.k8s_client.CoreV1Api", return_value=fake_core),
            patch(
                "services.proxy_deploy_service.inspect_f5_epp_state",
                return_value={
                    "epp_name": "dyn-pool-epp",
                    "namespace": "default",
                    "engine": "dynamo",
                    "nats_url": "nats://nats.default.svc:4222",
                    "pool_name": "dyn-pool",
                    "config_source": "Merged",
                    "picker_type": "hcl-picker",
                    "picker_weights": None,
                    "conditions": {"Available": "True"},
                    "epp_config": {"config": {"plugins": [{"name": "custom-scorer", "type": "custom-scorer"}]}},
                },
            ),
            patch(
                "services.proxy_deploy_service._watch_epp_rollout_and_conditions",
                return_value=(False, 'Failed to parse config: unknown field "bad"', {}),
            ),
        ):
            mock_k8s.return_value.load_kubeconfig.return_value = MagicMock()
            rb_resp = client.patch(
                f"/api/benchmarks/targets/{target.id}/proxies/{epp_proxy.id}/epp-config",
                json={"picker_type": "linear-weighted-picker", "weights": {"prefix_weight": 3.0, "queue_weight": 2.0, "kv_weight": 1.0}},
                headers=operator_headers,
            )
        assert rb_resp.status_code == 422 and rb_resp.json()["error"]["details"]["rolled_back"] is True
        # Dry-run + apply + auto-rollback = 3 patch_namespaced_custom_object calls, preserving custom-scorer on apply
        assert fake_custom.patch_namespaced_custom_object.call_count == 3
        assert all("_content_type" not in c.kwargs for c in fake_custom.patch_namespaced_custom_object.call_args_list)
        applied_plugins = fake_custom.patch_namespaced_custom_object.call_args_list[1].kwargs["body"]["spec"]["eppConfig"]["config"]["plugins"]
        assert [p["type"] for p in applied_plugins] == ["custom-scorer", "linear-weighted-picker"]

        # 3. :9090/metrics endpoint parses linear-weighted-picker vs epp_hcl_pick_path_total
        sample_prom = (
            'inference_extension_plugin_duration_seconds_count{name="picker",plugin_type="linear-weighted-picker"} 42\n'
            'epp_hcl_pick_path_total{path="cold"} 0\n'
        )
        with patch("services.proxy_deploy_service.KubernetesService") as mock_k8s:
            mock_k8s.return_value.load_kubeconfig.return_value.call_api.return_value = sample_prom
            m_resp = client.get(
                f"/api/benchmarks/targets/{target.id}/proxies/{epp_proxy.id}/epp-metrics",
                headers=viewer_headers,
            )
        assert m_resp.status_code == 200
        assert m_resp.json()["linear_weighted_picks"] == 42.0 and m_resp.json()["verified_active_picker"] == "linear-weighted-picker"

        # 4. bnk_version_target capability gate (<2.4 & 2.4.1 vs 2.4.3) + f5-bnk-epp-picker-ab sequential blueprint
        gate_23 = client.post(
            "/api/benchmarks/run-blueprint",
            json={"blueprint_key": "f5-bnk-epp-prefix-cache-ab", "target_id": target.id, "bnk_version_target": "2.3.x"},
            headers=operator_headers,
        )
        assert gate_23.status_code == 422 and "2.4+" in gate_23.json()["error"]["message"]

        gate_241 = client.post(
            "/api/benchmarks/run-blueprint",
            json={"blueprint_key": "f5-bnk-epp-picker-ab", "target_id": target.id, "bnk_version_target": "2.4.1"},
            headers=operator_headers,
        )
        assert gate_241.status_code == 422 and "2.4.3+" in gate_241.json()["error"]["message"]

        with patch("routes.benchmarks.dispatch_to_agent", return_value=True):
            picker_ab = client.post(
                "/api/benchmarks/run-blueprint",
                json={"blueprint_key": "f5-bnk-epp-picker-ab", "target_id": target.id, "bnk_version_target": "auto"},
                headers=operator_headers,
            )
        assert picker_ab.status_code == 201
        ab_json = picker_ab.json()
        assert ab_json["resolved_bnk_version"] == "2.4.3" and len(ab_json["run_group_ids"]) == 2


class TestV4130TurnkeyBackendGuards:
    """Compact Slice 1 turnkey route guards: FORGE_EXTERNAL_URL fallback, simulator GIE+EPP+ACTIVE, target teardown + run scope persistence, and auto-deploy agent wait."""

    def test_request_url_fallback_and_auto_deploy_agent_wait(
        self, client, operator_headers, all_test_users, make_k8s_cluster, db
    ):
        from core.config import settings

        c2 = make_k8s_cluster(name="v4130-c2")
        c2.meta_data = {"bnk_info": {"cne_instance": {"manifest_version": "2.4.3"}}}
        db.commit()
        seen_manifests: list[list[dict]] = []

        with (
            patch("core.config.settings.FORGE_EXTERNAL_URL", ""),
            patch("services.benchmark_agent_provision_service.apply_cluster_manifests", side_effect=lambda _db, _c, m, **_kw: seen_manifests.append(m)),
        ):
            ag = client.post(
                f"/api/benchmarks/clusters/{c2.id}/incluster-agent",
                json={"image_pull_secret": "regcred"},
                headers={**operator_headers, "Origin": "https://192.0.2.10:8443"},
            )
        assert ag.status_code == 201 and ag.json()["image"].endswith(f":{settings.VERSION}")
        dep_spec = seen_manifests[-1][-1]["spec"]["template"]["spec"]
        env_map = {e["name"]: e.get("value") for e in dep_spec["containers"][0]["env"]}
        dshm = next(v for v in dep_spec["volumes"] if v["name"] == "dshm")
        assert env_map["FORGE_URL"] == "https://192.0.2.10:8443"
        assert dshm["emptyDir"]["sizeLimit"] == "1Gi" and dep_spec["imagePullSecrets"] == [{"name": "regcred"}]

        target = _make_target(db, c2.id, name="v4130-bp-tgt", llm_base_url="http://vllm.ai.svc.cluster.local:8000")
        _make_proxy(db, target.id, proxy_type="direct", status="ready", proxy_url="http://vllm.ai.svc.cluster.local:8000")
        db.commit()

        def _fake_wait(self_svc, cid, **_kw):
            row = db.query(BenchmarkAgent).filter(BenchmarkAgent.name == f"incluster-cluster-{cid}").first()
            row.status = "connected"
            db.commit()
            return row

        with (
            patch("core.config.settings.FORGE_EXTERNAL_URL", ""),
            patch("services.benchmark_agent_provision_service.apply_cluster_manifests"),
            patch("services.benchmark_agent_provision_service.BenchmarkAgentProvisionService.wait_for_incluster_agent_ready", _fake_wait),
            patch("routes.benchmarks.dispatch_to_agent", return_value=True),
        ):
            bp = client.post(
                "/api/benchmarks/run-blueprint",
                json={"blueprint_key": "gateway-http-latency-smoke", "target_id": target.id, "auto_deploy_incluster_agent": True},
                headers={**operator_headers, "Origin": "https://192.0.2.10:8443"},
            )
        assert bp.status_code == 201

    def test_simulator_epp_turnkey_readiness_teardown_and_run_cluster_persistence(
        self, client, operator_headers, viewer_headers, all_test_users, make_k8s_cluster, db
    ):
        c4 = make_k8s_cluster(name="v4130-c4")
        forge_local = _make_agent(db, name="forge-local-turnkey", status="connected")
        forge_local.tags = {"_forge_builtin": True, "builtin": True}
        db.commit()

        fake_custom = MagicMock()
        fake_core = MagicMock()
        applied_batches: list[list[dict]] = []
        same_only_gw = [{"metadata": {"name": "bnk-gw", "namespace": "f5-bnk"}, "spec": {"gatewayClassName": "f5-gateway-class", "listeners": [{"name": "http", "port": 80, "protocol": "HTTP", "allowedRoutes": {"namespaces": {"from": "Same"}}}]}, "status": {"addresses": [{"value": "10.0.10.80"}]}}]
        all_ns_gw = [{"metadata": {"name": "bnk-gw", "namespace": "f5-bnk"}, "spec": {"gatewayClassName": "f5-gateway-class", "listeners": [{"name": "http", "port": 80, "protocol": "HTTP", "allowedRoutes": {"namespaces": {"from": "All"}}}]}, "status": {"addresses": [{"value": "10.0.10.80"}]}}]
        cnes = [{"metadata": {"name": "f5-cne", "namespace": "f5-bnk"}, "spec": {"eppNamespaces": ["default"]}}]

        with (
            patch("services.proxy_deploy_service.KubernetesService") as mock_k8s,
            patch("services.proxy_deploy_service.k8s_client.CustomObjectsApi", return_value=fake_custom),
            patch("services.proxy_deploy_service.k8s_client.CoreV1Api", return_value=fake_core),
            patch("services.proxy_deploy_service._read_crd_dict", return_value=None),
            patch("services.proxy_deploy_service._discover_benchmark_crd_names", return_value={"f5-epps.inference.k8s.f5.com"}),
            patch("services.proxy_deploy_service._wait_f5_epp_available", return_value=True),
            patch("services.benchmark_agent_provision_service.is_openshift_cluster", return_value=False),
            patch("services.benchmark_agent_provision_service.apply_cluster_manifests", side_effect=lambda _db, _c, m, **_kw: applied_batches.append(m)),
        ):
            mock_k8s.return_value.get_cluster.return_value = c4
            mock_k8s.return_value.load_kubeconfig.return_value = MagicMock()
            with patch("services.proxy_discovery_service._safe_list_cluster_custom", return_value=[{"metadata": {"name": "f5-gateway-class"}, "spec": {"controllerName": "f5.com/cne"}}]):
                with patch("services.proxy_discovery_service._safe_list_all_custom", side_effect=[same_only_gw]):
                    bad = client.post(f"/api/benchmarks/clusters/{c4.id}/simulator", json={}, headers=operator_headers)
                    assert bad.status_code == 422
                with patch("services.proxy_discovery_service._safe_list_all_custom", side_effect=[all_ns_gw, cnes]):
                    ok = client.post(f"/api/benchmarks/clusters/{c4.id}/simulator", json={"image_pull_secret": "ngc-sec"}, headers=operator_headers)
        assert ok.status_code == 201
        tid = ok.json()["target_id"]
        assert db.get(BenchmarkTarget, tid).status == "active"
        fake_custom.patch_namespaced_custom_object.assert_called_once()
        assert "forge-benchmarks" in fake_custom.patch_namespaced_custom_object.call_args.args[5]["spec"]["eppNamespaces"]
        assert any(d.get("kind") == "CustomResourceDefinition" for batch in applied_batches for d in batch)
        sim_dep = next(d for d in applied_batches[-1] if d.get("kind") == "Deployment")
        assert sim_dep["spec"]["template"]["spec"]["securityContext"]["runAsUser"] == 10001

        run = _make_run(db, target_id=tid, status="completed")
        assert run.cluster_id == c4.id
        with patch("services.proxy_deploy_service.teardown_simulator_k8s_resources") as mock_td:
            assert client.delete(f"/api/benchmarks/targets/{tid}", headers=operator_headers).status_code == 204
            mock_td.assert_called_once_with(db, c4.id)

        assert client.get(f"/api/benchmarks/runs?cluster_id={c4.id}", headers=viewer_headers).json()["total"] == 1
        assert client.get(f"/api/benchmarks/summary?cluster_id={c4.id}", headers=viewer_headers).json()["total_runs"] == 1

        fake_apps = MagicMock()
        fake_apps.list_namespaced_deployment.return_value.items = [MagicMock(metadata=MagicMock(labels={"forge.f5.com/simulator-engine": "llm-d-sim"}))]
        fake_apps.list_namespaced_deployment.return_value.items[0].metadata.name = "forge-vllm-sim"
        with (
            patch("services.proxy_deploy_service.KubernetesService") as mock_k8s2,
            patch("services.proxy_deploy_service.k8s_client.AppsV1Api", return_value=fake_apps),
            patch("services.proxy_deploy_service.k8s_client.CoreV1Api"),
            patch("services.proxy_deploy_service.k8s_client.CustomObjectsApi"),
        ):
            mock_k8s2.return_value.get_cluster.return_value = c4
            mock_k8s2.return_value.load_kubeconfig.return_value = MagicMock()
            rd = client.get(f"/api/benchmarks/clusters/{c4.id}/readiness", headers=viewer_headers).json()
        assert rd["simulator_deployed"] is False and rd["simulator_orphaned"] is True and rd["external_agents_connected"] == 0

