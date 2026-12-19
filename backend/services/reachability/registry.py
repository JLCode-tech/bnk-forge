"""ReachabilityRegistry — singleton coordinating probes, breakers, state, SSE.

Responsibilities:
- Hold one registered ``Probe`` per ``target_type``.
- Run an asyncio task per probe class that polls every ``probe_interval_seconds``
  with ±10% jitter (anti-synchronization, blackbox_exporter pattern).
- Maintain in-process breaker state per (target_type, target_id), keyed by
  the asyncio event loop currently running the API.
- Cache the latest ``ProbeResult`` per target in Redis (and locally) so
  ``GET /api/connectivity/state`` is O(1).
- Publish state-change deltas to in-process SSE subscribers via asyncio.Queue.
- Accept passive observation of real call success/failure from the
  ``with_breaker`` decorator (Envoy-style hybrid passive+active).

Storage notes
-------------
Breaker state is in-process (cheap; resets to CLOSED on restart by design —
fail-open avoids phantom outages). Redis stores only the latest probe
result per target so cross-process readers (workers, multiple SSE
subscribers across the same backend process) see a coherent snapshot.

Single-process today: forge runs one backend container in both deploy
modes. If the topology grows, a Redis pub/sub fan-out would be the
straight-line upgrade — kept minimal here per RFC scope.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from services.reachability.breaker import _Breaker
from services.reachability.probe import (
    ErrorCategory,
    Probe,
    ProbeResult,
    ReachabilityState,
)

logger = logging.getLogger(__name__)

REDIS_KEY_PREFIX = "reachability:state:"
REDIS_EVENTS_CHANNEL = "reachability:events"
SSE_HEARTBEAT_SECONDS = 15  # below typical 30-60s nginx idle timeout


def _state_key(target_type: str, target_id: int) -> str:
    return f"{REDIS_KEY_PREFIX}{target_type}:{target_id}"


def _serialize_result(result: ProbeResult, target_type: str, target_id: int, target_name: str | None) -> dict[str, Any]:
    return {
        "target_type": target_type,
        "target_id": target_id,
        "target_name": target_name,
        "state": result.state.value,
        "latency_ms": result.latency_ms,
        "error_category": result.error_category.value if result.error_category else None,
        "error_context": result.error_context,
        "checked_at": result.checked_at.astimezone(UTC).isoformat(),
    }


class ReachabilityRegistry:
    """Singleton — get the module-level ``registry`` instance, don't instantiate."""

    def __init__(self) -> None:
        self._probes: dict[str, Probe] = {}
        self._breakers: dict[tuple[str, int], _Breaker] = {}
        self._latest: dict[tuple[str, int], dict[str, Any]] = {}
        self._target_names: dict[tuple[str, int], str] = {}
        # last-success epoch (monotonic-ish wall time) for friendly error rendering
        self._last_success_wall: dict[tuple[str, int], datetime] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._scheduler_tasks: dict[str, asyncio.Task[None]] = {}
        self._pubsub_task: asyncio.Task[None] | None = None
        self._db_session_factory: Callable[[], Session] | None = None
        self._redis: Any = None  # populated lazily, optional
        self._started = False

    # ------------------------------------------------------------------
    # Registration / lifecycle
    # ------------------------------------------------------------------

    def reset_breaker_state(self) -> None:
        """Drop all per-target state: breakers, last snapshots, names, last-success.

        For test isolation (#55). The registry is a process-global singleton
        keyed by ``(target_type, target_id)``, so a breaker tripped OPEN by one
        test -- a probe against cluster 1 in an integration test, say -- stays
        open for every later test that reuses that id, and their mocked logic
        short-circuits on BreakerOpenError before it runs. CI never saw it
        because it runs the suites in separate processes; a monolithic
        ``pytest tests/`` did.

        Deliberately leaves ``_probes`` and the configured session factory
        alone: those are app wiring set once at startup, and tests that call
        probes rely on them being registered. Only the mutable per-target
        state that leaks between tests is cleared.
        """
        self._breakers.clear()
        self._latest.clear()
        self._target_names.clear()
        self._last_success_wall.clear()

    def reset_for_fork(self) -> None:
        """Drop cached parent Redis client across os.fork() boundaries."""
        if self._redis is not False:
            self._redis = None

    def register(self, probe: Probe) -> None:
        if not probe.target_type:
            raise ValueError("Probe.target_type must be set")
        self._probes[probe.target_type] = probe
        logger.info("Registered probe target_type=%s interval=%ds", probe.target_type, probe.probe_interval_seconds)

    def configure(self, *, db_session_factory: Callable[[], Session]) -> None:
        """Wire up a SQLAlchemy session factory for probe scheduling.

        Optional Redis connection is picked up lazily on first use.
        """
        self._db_session_factory = db_session_factory

    async def start_probes(self) -> None:
        """Start active polling loops for all registered probe classes (leader-only in multi-worker mode)."""
        started_any = False
        for target_type, probe in self._probes.items():
            existing = self._scheduler_tasks.get(target_type)
            if existing is None or existing.done():
                self._scheduler_tasks[target_type] = asyncio.create_task(
                    self._scheduler_loop(probe), name=f"reachability-{target_type}"
                )
                started_any = True
        if started_any:
            logger.info("Reachability active probes started for: %s", list(self._scheduler_tasks))

    async def stop_probes(self) -> None:
        """Stop active polling loops while preserving Redis pub/sub listener and cached state."""
        tasks = list(self._scheduler_tasks.values())
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._scheduler_tasks.clear()

    async def start(self, *, run_probes: bool = True) -> None:
        """Start cross-worker Redis pub/sub listener and (when run_probes=True) active probe loops."""
        if self._pubsub_task is None or self._pubsub_task.done():
            self._pubsub_task = asyncio.create_task(
                self._events_pubsub_loop(), name="reachability-events-pubsub"
            )
        if run_probes:
            await self.start_probes()
        self._started = True

    async def stop(self) -> None:
        if self._pubsub_task is not None:
            self._pubsub_task.cancel()
            try:
                await self._pubsub_task
            except asyncio.CancelledError:
                pass
            self._pubsub_task = None
        await self.stop_probes()
        self._started = False

    # ------------------------------------------------------------------
    # Read API (used by routes/connectivity.py)
    # ------------------------------------------------------------------

    def all_states(self) -> list[dict[str, Any]]:
        """Return latest known state for every target across workers (in-process + Redis)."""
        merged = dict(self._latest)
        r = self._get_redis()
        if r:
            try:
                for key in r.scan_iter(match=f"{REDIS_KEY_PREFIX}*", count=100):
                    raw = r.get(key)
                    if not raw:
                        continue
                    snap = json.loads(raw)
                    t_type = snap.get("target_type")
                    t_id = snap.get("target_id")
                    if t_type and isinstance(t_id, int):
                        merged[(t_type, t_id)] = snap
                        self._latest[(t_type, t_id)] = snap
            except Exception as exc:
                logger.debug("Redis scan in all_states skipped: %s", exc)
        return list(merged.values())

    def get_state(self, target_type: str, target_id: int) -> dict[str, Any] | None:
        local = self._latest.get((target_type, target_id))
        if local is not None:
            return local
        r = self._get_redis()
        if r:
            try:
                raw = r.get(_state_key(target_type, target_id))
                if raw:
                    snap = json.loads(raw)
                    if isinstance(snap, dict):
                        self._latest[(target_type, target_id)] = snap
                        return snap
            except Exception:
                pass
        return None

    def get_target_name(self, target_type: str, target_id: int) -> str | None:
        return self._target_names.get((target_type, target_id))

    def get_last_success_iso(self, target_type: str, target_id: int) -> str | None:
        ts = self._last_success_wall.get((target_type, target_id))
        return ts.astimezone(UTC).isoformat() if ts else None

    # ------------------------------------------------------------------
    # Breaker integration (called by with_breaker decorator)
    # ------------------------------------------------------------------

    def _breaker_for(self, target_type: str, target_id: int) -> _Breaker:
        key = (target_type, target_id)
        b = self._breakers.get(key)
        if b is None:
            probe = self._probes.get(target_type)
            b = _Breaker(
                failure_threshold=probe.breaker_failure_threshold if probe else 5,
                sleep_window_seconds=probe.breaker_sleep_window_seconds if probe else 30,
                target_name=self._target_names.get(key),
            )
            self._breakers[key] = b
        return b

    def allow_call(self, target_type: str, target_id: int) -> bool:
        return self._breaker_for(target_type, target_id).can_attempt()

    def is_open(self, target_type: str, target_id: int) -> bool:
        """Peek: True while the breaker is open (does not take a half-open trial)."""
        return self._breaker_for(target_type, target_id).is_open()

    def is_target_unreachable(self, target_type: str, target_id: int) -> bool:
        """True when the breaker is open OR the latest probe snapshot marks target unreachable."""
        if self.is_open(target_type, target_id):
            return True
        snap = self.get_state(target_type, target_id)
        if snap is None:
            try:
                from core.cache import cache

                cached_snap = cache.get(_state_key(target_type, target_id))
                if isinstance(cached_snap, dict):
                    snap = cached_snap
            except Exception:
                snap = None
        return bool(isinstance(snap, dict) and snap.get("state") == ReachabilityState.UNREACHABLE.value)

    def clear_half_open_inflight(self, target_type: str, target_id: int) -> None:
        """Close/release half-open trial when target answered with a non-reachability 4xx."""
        b = self._breaker_for(target_type, target_id)
        b.half_open_inflight = False
        if b.state.value == "half_open":
            b.record_success()

    def record_real_call(
        self,
        target_type: str,
        target_id: int,
        *,
        success: bool,
        error_category: ErrorCategory | None = None,
        latency_ms: float = 0.0,
    ) -> None:
        """Passive observation hook — feed real-traffic outcome into the breaker.

        Slow-call detection: a "successful" response above slow_threshold_ms is
        treated as a TARGET failure (resilience4j slowCallDurationThreshold).
        """
        b = self._breaker_for(target_type, target_id)
        probe = self._probes.get(target_type)
        slow_threshold = probe.slow_threshold_ms if probe else 5000
        if success and latency_ms >= slow_threshold:
            b.record_failure(ErrorCategory.SLOW)
            return
        if success:
            b.record_success()
            self._last_success_wall[(target_type, target_id)] = datetime.now(UTC)
        else:
            b.record_failure(error_category)

    # ------------------------------------------------------------------
    # SSE subscription
    # ------------------------------------------------------------------

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        """Yield state-change events. Caller iterates with ``async for``.

        On subscription the registry first replays current state so a fresh
        subscriber doesn't have to wait for the next probe to populate the UI.
        Subsequent yields are deltas published by ``_publish``.
        """
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        # Replay current snapshot first
        for snapshot in self.all_states():
            await queue.put(snapshot)
        self._subscribers.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self._subscribers.discard(queue)

    def _publish_local(self, snapshot: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(snapshot)
            except asyncio.QueueFull:
                logger.warning("SSE subscriber queue full, dropping event")

    def _publish(self, snapshot: dict[str, Any], *, force: bool = False) -> None:
        self._publish_local(snapshot)
        r = self._get_redis()
        if r and not type(r).__module__.startswith("unittest.mock"):
            try:
                r.publish(
                    REDIS_EVENTS_CHANNEL,
                    json.dumps({"pid": os.getpid(), "force": force, "snapshot": snapshot}),
                )
            except Exception as exc:
                logger.debug("Reachability pub/sub publish skipped: %s", exc)

    def _apply_remote_event(self, payload: dict[str, Any]) -> None:
        if payload.get("pid") == os.getpid():
            return
        snapshot = payload.get("snapshot")
        if not isinstance(snapshot, dict):
            return
        t_type = snapshot.get("target_type")
        t_id = snapshot.get("target_id")
        if not isinstance(t_type, str) or not isinstance(t_id, int):
            return
        key = (t_type, t_id)
        prev = self._latest.get(key)
        self._latest[key] = snapshot
        if snapshot.get("target_name"):
            self._target_names[key] = str(snapshot["target_name"])

        state_val = snapshot.get("state")
        is_force = bool(payload.get("force"))
        if is_force:
            self._breaker_for(t_type, t_id).record_success()
        if state_val == ReachabilityState.REACHABLE.value:
            self.record_real_call(
                t_type,
                t_id,
                success=True,
                latency_ms=float(snapshot.get("latency_ms") or 0.0),
            )
        elif state_val == ReachabilityState.UNREACHABLE.value:
            cat_raw = snapshot.get("error_category")
            try:
                err_cat = ErrorCategory(cat_raw) if cat_raw else ErrorCategory.TARGET
            except ValueError:
                err_cat = ErrorCategory.TARGET
            self.record_real_call(
                t_type,
                t_id,
                success=False,
                error_category=err_cat,
                latency_ms=float(snapshot.get("latency_ms") or 0.0),
            )

        if (
            is_force
            or not prev
            or prev.get("state") != state_val
            or prev.get("error_context") != snapshot.get("error_context")
        ):
            self._publish_local(snapshot)

    async def _events_pubsub_loop(self) -> None:
        import redis.asyncio as aioredis

        from core.cache import DEFAULT_REDIS_URL
        from core.config import settings

        while True:
            if not self._get_redis():
                await asyncio.sleep(5.0)
                continue
            client: Any = None
            pubsub: Any = None
            try:
                redis_url = os.getenv("REDIS_URL") or getattr(settings, "REDIS_URL", DEFAULT_REDIS_URL)
                client = aioredis.from_url(
                    redis_url,
                    encoding="utf-8",
                    decode_responses=True,
                    socket_connect_timeout=2.0,
                    max_connections=8,
                )
                pubsub = client.pubsub()
                await pubsub.subscribe(REDIS_EVENTS_CHANNEL)
                async for msg in pubsub.listen():
                    if msg.get("type") != "message":
                        continue
                    try:
                        self._apply_remote_event(json.loads(msg["data"]))
                    except Exception as err:
                        logger.debug("Reachability pub/sub message error: %s", err)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Reachability pub/sub listener retrying after error: %s", exc)
                await asyncio.sleep(2.0)
            finally:
                if pubsub is not None:
                    try:
                        await pubsub.unsubscribe(REDIS_EVENTS_CHANNEL)
                        await pubsub.close()
                    except Exception:
                        pass
                if client is not None:
                    try:
                        await client.aclose()
                    except Exception:
                        pass

    # ------------------------------------------------------------------
    # Force-probe (retry button)
    # ------------------------------------------------------------------

    async def force_probe(self, target_type: str, target_id: int) -> dict[str, Any]:
        probe = self._probes.get(target_type)
        if probe is None:
            raise ValueError(f"Unknown target_type: {target_type}")
        # Force-probe overrides breaker on this worker and broadcasts reset across workers.
        self._breaker_for(target_type, target_id).record_success()
        result = await probe.probe(target_id)
        await self._record_probe_result(probe, target_id, result, force=True)
        return self.get_state(target_type, target_id) or {}

    # ------------------------------------------------------------------
    # Internal scheduling
    # ------------------------------------------------------------------

    async def _scheduler_loop(self, probe: Probe) -> None:
        """One task per probe class — polls list_targets() each cycle on the elected leader worker."""
        logger.info("Probe scheduler tick start: %s", probe.target_type)
        while True:
            try:
                target_ids = self._list_targets_safe(probe)
                if target_ids:
                    await asyncio.gather(
                        *(self._probe_one(probe, tid) for tid in target_ids),
                        return_exceptions=True,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduler loop error for %s", probe.target_type)
            # Jittered sleep ±10% (Envoy / blackbox_exporter convention)
            base = probe.probe_interval_seconds
            sleep_for = base * (1.0 + random.uniform(-0.1, 0.1))
            await asyncio.sleep(max(1.0, sleep_for))

    def _list_targets_safe(self, probe: Probe) -> list[int]:
        if not self._db_session_factory:
            return []
        db = self._db_session_factory()
        try:
            return probe.list_targets(db)
        except Exception:
            logger.exception("list_targets failed for %s", probe.target_type)
            return []
        finally:
            try:
                db.close()
            except Exception:
                pass

    async def _probe_one(self, probe: Probe, target_id: int) -> None:
        try:
            result = await probe.probe(target_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Probe raised unexpectedly for %s:%d", probe.target_type, target_id)
            result = ProbeResult(
                state=ReachabilityState.UNREACHABLE,
                checked_at=datetime.now(UTC),
                error_category=ErrorCategory.TARGET,
                error_context={"suggested_action": f"Probe failed unexpectedly: {exc}"},
            )
        await self._record_probe_result(probe, target_id, result)

    async def _record_probe_result(
        self,
        probe: Probe,
        target_id: int,
        result: ProbeResult,
        *,
        force: bool = False,
    ) -> None:
        target_name = result.error_context.get("target_name") or self._target_names.get(
            (probe.target_type, target_id)
        )
        if target_name:
            self._target_names[(probe.target_type, target_id)] = target_name
            b = self._breakers.get((probe.target_type, target_id))
            if b is not None and not b.target_name:
                b.target_name = target_name
        snapshot = _serialize_result(result, probe.target_type, target_id, target_name)
        key = (probe.target_type, target_id)
        prev = self._latest.get(key)
        self._latest[key] = snapshot

        # Feed probe result into the breaker (active observation).
        if result.state is ReachabilityState.REACHABLE:
            self.record_real_call(
                probe.target_type, target_id,
                success=True,
                latency_ms=result.latency_ms or 0.0,
            )
        elif result.state is ReachabilityState.UNREACHABLE:
            self.record_real_call(
                probe.target_type, target_id,
                success=False,
                error_category=result.error_category,
                latency_ms=result.latency_ms or 0.0,
            )

        # Persist to Redis (best-effort).
        await self._persist_redis(snapshot)

        # Publish on state transition, first observation, or explicit force_probe.
        if (
            force
            or not prev
            or prev.get("state") != snapshot["state"]
            or prev.get("error_context") != snapshot["error_context"]
        ):
            self._publish(snapshot, force=force)
            logger.info(
                "Reachability transition: %s:%d %s -> %s",
                probe.target_type, target_id,
                (prev or {}).get("state", "<new>"),
                snapshot["state"],
            )

    # ------------------------------------------------------------------
    # Redis persistence (best-effort, optional)
    # ------------------------------------------------------------------

    def _get_redis(self) -> Any:
        if self._redis is False:
            return None
        if self._redis is not None:
            return self._redis
        try:
            from core.cache import cache

            if cache.redis is not None:
                self._redis = cache.redis
                return self._redis
        except Exception:
            pass
        return None

    async def _persist_redis(self, snapshot: dict[str, Any]) -> None:
        r = self._get_redis()
        if not r:
            return
        try:
            # Run the (sync) redis SET off the event loop so we don't block.
            await asyncio.to_thread(
                r.setex,
                _state_key(snapshot["target_type"], snapshot["target_id"]),
                # 5 minute TTL — every cluster probes well within that
                300,
                json.dumps(snapshot),
            )
        except Exception as exc:
            logger.debug("Redis persist failed (continuing): %s", exc)


# Module-level singleton. Imported widely.
registry = ReachabilityRegistry()
