"""Redis-leased single-leader election across multi-worker uvicorn processes.

Under ``uvicorn --workers 4``, only one worker should run periodic background
schedulers (APScheduler jobs, UI SWR pre-warming) and active reachability
probes (ClusterProbe, SSHProbe), while all 4 workers continue serving HTTP
requests, WebSocket upgrades, and lightweight Redis pub/sub relays.

Design:
- Atomic Redis ``SET <key> <worker_id> NX EX <ttl>`` acquisition.
- Atomic Lua compare-and-expire renewal every ``renew_interval_seconds`` so a
  slow tick never steals another worker's lease, and automatic failover within
  ``lease_ttl_seconds`` if the leader worker crashes or exits.
- Atomic Lua compare-and-delete release on clean shutdown for instant handoff
  during rolling restarts.
- Fail-open single-worker fallback (``is_leader = True``) when Redis is
  unavailable or mocked in unit/integration tests.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import uuid
from collections.abc import Callable
from typing import Any

import core.cache as _cache_mod

logger = logging.getLogger(__name__)

LEADER_REDIS_KEY = "bnk-forge:backend:leader"
DEFAULT_LEASE_TTL_SECONDS = 30
DEFAULT_RENEW_INTERVAL_SECONDS = 10.0

_leader_pid: int | None = None
_leader_worker_id: str | None = None


def _default_worker_id() -> str:
    global _leader_pid, _leader_worker_id
    pid = os.getpid()
    if _leader_worker_id is None or _leader_pid != pid:
        _leader_pid = pid
        _leader_worker_id = f"{pid}:{uuid.uuid4().hex[:8]}"
    return _leader_worker_id


def _default_sync_redis() -> Any | None:
    cache_obj = getattr(_cache_mod, "cache", None)
    if cache_obj is None or type(cache_obj).__module__.startswith("unittest.mock"):
        return None
    r = getattr(cache_obj, "redis", None)
    if r is None or type(r).__module__.startswith("unittest.mock"):
        return None
    return r

_RENEW_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('expire', KEYS[1], tonumber(ARGV[2]))
end
return 0
"""

_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


async def _maybe_await(cb: Callable[[], Any] | None) -> None:
    if cb is None:
        return
    res = cb()
    if inspect.isawaitable(res):
        await res


class WorkerLeaderElector:
    """Coordinates single-leader background task ownership across uvicorn workers."""

    def __init__(
        self,
        *,
        redis_key: str = LEADER_REDIS_KEY,
        lease_ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
        renew_interval_seconds: float = DEFAULT_RENEW_INTERVAL_SECONDS,
        worker_id: str | None = None,
        redis_getter: Callable[[], Any | None] = _default_sync_redis,
    ) -> None:
        self.redis_key = redis_key
        self.lease_ttl_seconds = max(5, int(lease_ttl_seconds))
        self.renew_interval_seconds = max(0.05, float(renew_interval_seconds))
        self._explicit_worker_id = worker_id
        self._redis_getter = redis_getter
        self._is_leader = False
        self._task: asyncio.Task[None] | None = None
        self._on_elected: Callable[[], Any] | None = None
        self._on_demoted: Callable[[], Any] | None = None

    @property
    def worker_id(self) -> str:
        return self._explicit_worker_id or _default_worker_id()

    @property
    def is_leader(self) -> bool:
        return self._is_leader

    def _step_sync(self) -> bool:
        """Attempt to acquire or renew the Redis lease synchronously.

        Returns True when this worker currently owns the lease (or when Redis is
        absent/mocked so single-process execution fails open).
        """
        r = self._redis_getter()
        if r is None:
            return True

        wid = self.worker_id
        try:
            if self._is_leader:
                renewed = r.eval(_RENEW_LUA, 1, self.redis_key, wid, str(self.lease_ttl_seconds))
                if int(renewed or 0) == 1:
                    return True
                # Lease expired before renewal; try immediate re-acquire if nobody else claimed it.
                return bool(r.set(self.redis_key, wid, nx=True, ex=self.lease_ttl_seconds))

            return bool(r.set(self.redis_key, wid, nx=True, ex=self.lease_ttl_seconds))
        except Exception as exc:
            logger.warning("Leader election Redis step failed (preserving is_leader=%s): %s", self._is_leader, exc)
            return self._is_leader

    def _release_sync(self) -> None:
        r = self._redis_getter()
        if r is None:
            return
        try:
            r.eval(_RELEASE_LUA, 1, self.redis_key, self.worker_id)
        except Exception as exc:
            logger.debug("Leader lease release skipped: %s", exc)

    async def tick(self) -> bool:
        """Run one election/renewal cycle and fire transition callbacks if needed."""
        now_leader = await asyncio.to_thread(self._step_sync)
        if now_leader and not self._is_leader:
            self._is_leader = True
            logger.info("Worker %s elected background leader", self.worker_id)
            try:
                await _maybe_await(self._on_elected)
            except Exception as exc:
                logger.error("Leader on_elected callback error on %s: %s", self.worker_id, exc)
        elif not now_leader and self._is_leader:
            self._is_leader = False
            logger.warning("Worker %s lost background leadership; demoting to follower", self.worker_id)
            try:
                await _maybe_await(self._on_demoted)
            except Exception as exc:
                logger.error("Leader on_demoted callback error on %s: %s", self.worker_id, exc)
        return self._is_leader

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.renew_interval_seconds)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Leader election loop error on %s: %s", self.worker_id, exc)

    async def start(
        self,
        *,
        on_elected: Callable[[], Any] | None = None,
        on_demoted: Callable[[], Any] | None = None,
    ) -> bool:
        """Perform initial election attempt and start background lease renewal loop."""
        self._on_elected = on_elected
        self._on_demoted = on_demoted
        elected = await self.tick()
        if not elected:
            logger.info("Worker %s started as follower (background jobs run on leader only)", self.worker_id)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="backend-leader-elector")
        return elected

    async def stop(self) -> None:
        """Stop renewal loop, run demotion cleanup if leader, and release Redis lease."""
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

        if self._is_leader:
            self._is_leader = False
            try:
                await _maybe_await(self._on_demoted)
            except Exception as exc:
                logger.warning("Leader shutdown demotion error on %s: %s", self.worker_id, exc)
            await asyncio.to_thread(self._release_sync)
