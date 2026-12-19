"""
Integration tests for general API routes — /, /health, /api/health, /api/logs, /api/version.

Covers: root endpoint, health checks, log listing, RBAC enforcement.
Uses FastAPI TestClient with real SQLite DB.
"""

import os
from unittest.mock import MagicMock, patch

import pytest


class TestRootEndpoint:
    """GET /."""

    def test_root_returns_api_info(self, client, admin_headers, sample_user):
        """Root returns API message and version."""
        response = client.get("/", headers=admin_headers)
        assert response.status_code == 200
        data = response.json()
        assert "message" in data
        assert "BNK-Forge" in data["message"]
        assert "version" in data

    def test_root_unauthenticated(self, client):
        """Root without auth returns 401."""
        response = client.get("/")
        assert response.status_code == 401


class TestHealthCheck:
    """GET /health and GET /api/health."""

    # The /health endpoint probes redis via redis.from_url().ping() — stub it
    # so the test container (no redis reachable) doesn't report degraded.
    _redis_ok = patch("redis.from_url", return_value=MagicMock(ping=lambda: True))

    def test_health_check(self, client, admin_headers, sample_user):
        """Health check returns healthy status."""
        with self._redis_ok:
            response = client.get("/health", headers=admin_headers)
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "healthy"
        assert "timestamp" in data

    def test_api_health_check(self, client, admin_headers, sample_user):
        """API health check at /api/health returns healthy."""
        with self._redis_ok:
            response = client.get("/api/health", headers=admin_headers)
        assert response.status_code == 200
        assert response.json()["status"] == "healthy"

    def test_health_unauthenticated(self, client):
        """Health check without auth returns 401."""
        response = client.get("/health")
        assert response.status_code == 401


class TestCapabilitiesAndLeaderDeduplication:
    """GET /api/capabilities bootstrap contract + 4-worker leader deduplication."""

    def test_capabilities_defaults_across_auth_states(
        self,
        client,
        admin_headers,
        operator_headers,
        viewer_headers,
        sample_user,
        sample_operator_user,
        sample_viewer_user,
    ):
        expected = {
            "core_fleet": True,
            "build_iac": True,
            "security": True,
            "ai_gateway": True,
            "benchmarks": True,
            "eob": False,
            "agent_forge": False,
        }
        for hdrs in (
            {},
            admin_headers,
            operator_headers,
            viewer_headers,
            {"Authorization": "Bearer expired.invalid.jwt"},
        ):
            res = client.get("/api/capabilities", headers=hdrs)
            assert res.status_code == 200
            assert res.json() == expected

    def test_capabilities_env_overrides(self, client, monkeypatch):
        monkeypatch.setenv("CAPABILITY_BUILD_IAC", "false")
        monkeypatch.setenv("CAPABILITY_BENCHMARKS", "0")
        monkeypatch.setenv("CAPABILITY_EOB", "true")
        monkeypatch.setenv("CAPABILITY_AGENT_FORGE", "1")
        res = client.get("/api/capabilities")
        assert res.status_code == 200
        assert res.json() == {
            "core_fleet": True,
            "build_iac": False,
            "security": True,
            "ai_gateway": True,
            "benchmarks": False,
            "eob": True,
            "agent_forge": True,
        }

    def test_four_worker_leader_election_single_owner_and_failover(self):
        import asyncio

        from core.leader_election import WorkerLeaderElector

        lease_state: dict[str, str] = {}

        class _FakeRedis:
            def set(self, key: str, val: str, nx: bool = False, ex: int | None = None) -> bool:
                if nx and key in lease_state:
                    return False
                lease_state[key] = val
                return True

            def eval(self, script: str, numkeys: int, key: str, wid: str, *rest: str) -> int:
                if "expire" in script:
                    return 1 if lease_state.get(key) == wid else 0
                if lease_state.get(key) == wid:
                    lease_state.pop(key, None)
                    return 1
                return 0

        fake_r = _FakeRedis()

        async def _exercise() -> None:
            elected_counts = [0, 0, 0, 0]
            demoted_counts = [0, 0, 0, 0]
            workers = [
                WorkerLeaderElector(
                    worker_id=f"w-{idx}",
                    lease_ttl_seconds=10,
                    renew_interval_seconds=60.0,
                    redis_getter=lambda: fake_r,
                )
                for idx in range(4)
            ]
            for idx, w in enumerate(workers):
                await w.start(
                    on_elected=lambda i=idx: elected_counts.__setitem__(i, elected_counts[i] + 1),
                    on_demoted=lambda i=idx: demoted_counts.__setitem__(i, demoted_counts[i] + 1),
                )

            assert [w.is_leader for w in workers] == [True, False, False, False]
            assert elected_counts == [1, 0, 0, 0]

            # Stop leader w-0 -> releases lease cleanly -> next follower tick elects exactly one new leader
            await workers[0].stop()
            assert demoted_counts[0] == 1
            for w in workers[1:]:
                await w.tick()
            assert [w.is_leader for w in workers[1:]] == [True, False, False]
            assert elected_counts == [1, 1, 0, 0]

            for w in workers[1:]:
                await w.stop()

        asyncio.run(_exercise())

    def test_gunicorn_cow_fork_hooks_and_breaker_aware_prewarm_skip(self, client, db, sample_project, monkeypatch):
        import gc
        from contextlib import contextmanager

        import gunicorn_conf
        from core.cache import CacheService
        from models import KubernetesCluster
        from services.ai_gateway_governance_service import AiGatewayGovernanceService
        from services.reachability import ErrorCategory
        from services.reachability import registry as reach_registry
        from startup_steps import _run_ui_cache_prewarm

        assert gunicorn_conf.preload_app is True
        assert gunicorn_conf.worker_class == "gunicorn_conf.ForgeUvicornWorker"
        assert gunicorn_conf.ForgeUvicornWorker.CONFIG_KWARGS["proxy_headers"] is True
        dispose_calls: list[dict] = []
        monkeypatch.setattr("database.engine.dispose", lambda **kw: dispose_calls.append(kw))
        try:
            frozen = gunicorn_conf.prepare_master_for_fork()
            assert frozen["frozen_objects"] > 100_000
            import sys as _sys

            assert "services.system_service" in _sys.modules
            gunicorn_conf.reset_worker_after_fork()
        finally:
            gc.unfreeze()
            gc.set_threshold(700, 10, 10)
        assert dispose_calls == [{}, {"close": False}]
        assert client.get("/api/capabilities").status_code == 200

        c_down = KubernetesCluster(name="aks-down", context="aks", project_id=sample_project.id, api_server="https://192.0.2.1:443", status="active")
        c_up = KubernetesCluster(name="eks-up", context="eks", project_id=sample_project.id, api_server="https://192.0.2.2:443", status="active")
        db.add_all([c_down, c_up])
        db.flush()

        @contextmanager
        def _test_db_ctx():
            yield db

        monkeypatch.setattr("database.get_db_context", _test_db_ctx)
        store: dict[str, str] = {}
        live_cache = CacheService()
        live_cache.redis = type("_R", (), {
            "get": staticmethod(lambda k: store.get(k)),
            "setex": staticmethod(lambda k, _t, v: store.__setitem__(k, v)),
            "delete": staticmethod(lambda *ks: sum(1 for k in ks if store.pop(k, None) is not None)),
        })()
        monkeypatch.setattr("core.cache.cache", live_cache)
        reach_registry.reset_breaker_state()
        for _ in range(6):
            reach_registry.record_real_call("cluster", int(c_down.id), success=False, error_category=ErrorCategory.NETWORK)
        assert reach_registry.is_target_unreachable("cluster", int(c_down.id)) is True

        probed_cids: list[int] = []
        monkeypatch.setattr("services.crd_discovery_service.CrdDiscoveryService.get_cluster", lambda _s, cid: probed_cids.append(int(cid)) or (_ for _ in ()).throw(RuntimeError("stop")))
        monkeypatch.setattr("services.kubernetes_service.KubernetesService.get_resources", lambda _s, cid, *_a, **_k: probed_cids.append(int(cid)) or [])
        monkeypatch.setenv("CAPABILITY_CORE_FLEET", "true")
        monkeypatch.setenv("CAPABILITY_AI_GATEWAY", "true")
        monkeypatch.setenv("CAPABILITY_BUILD_IAC", "false")
        _run_ui_cache_prewarm()
        AiGatewayGovernanceService().overview(force_refresh=True)
        assert int(c_down.id) not in probed_cids
        assert int(c_up.id) in probed_cids
        reach_registry.reset_breaker_state()



