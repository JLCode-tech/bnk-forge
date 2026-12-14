"""
Cross-worker WebSocket presence & command/response relay over Redis.

Under multi-worker uvicorn (--workers 4), live WebSocket connections from
benchmark agents (routes/benchmarks.py) and cluster operators
(services/operator_registry.py) terminate on whichever worker accepted the
TCP upgrade, while HTTP status/poll/dispatch requests may land on any worker.

This module provides:
  - Short-TTL Redis presence keys owned by a per-process worker_id
    (refreshed automatically while the socket stays open locally, and
    atomically cleared on disconnect only if this worker still owns the slot).
  - Fast-fail Redis pub/sub request dispatch (`bnk-forge:ws-relay:req:<wid>`)
    paired with race-free `RPUSH` / `BLPOP` reply queues
    (`bnk-forge:ws-relay:resp:<req_id>`), supporting streaming `on_output`
    lines for operator commands as well as sync/async benchmark dispatch.
  - Broadcast fan-out (`bnk-forge:ws-relay:broadcast`) for forced disconnects,
    operator broadcasts, and live benchmark run progress updates.
  - Zero-overhead no-op fallback when Redis is unavailable or mocked in tests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
import uuid
from collections.abc import Callable, Coroutine
from typing import Any

import redis.asyncio as aioredis

import core.cache as _cache_mod

logger = logging.getLogger(__name__)

REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
_PRESENCE_TTL_SEC = 90
_REFRESH_INTERVAL_SEC = 25.0
_BROADCAST_CHANNEL = "bnk-forge:ws-relay:broadcast"

_worker_pid: int | None = None
_worker_id: str | None = None
_async_redis_pid: int | None = None
_async_redis_client: aioredis.Redis | None = None

_AGENT_UNREGISTER_LUA = """
local cur = redis.call('get', KEYS[1])
if not cur then
    return 1
end
if cur == ARGV[1] then
    redis.call('del', KEYS[1])
    return 1
end
return 0
"""

_OPERATOR_UNREGISTER_LUA = """
local cur = redis.call('get', KEYS[1])
if not cur then
    return 1
end
local ok, parsed = pcall(cjson.decode, cur)
if (not ok) or (type(parsed) ~= 'table') or (not parsed['worker_id']) or (parsed['worker_id'] == ARGV[1]) then
    redis.call('del', KEYS[1])
    return 1
end
return 0
"""


def get_worker_id() -> str:
    """Return a unique worker identifier, regenerating automatically across fork()."""
    global _worker_pid, _worker_id
    pid = os.getpid()
    if _worker_id is None or _worker_pid != pid:
        _worker_pid = pid
        _worker_id = f"{pid}:{uuid.uuid4().hex[:8]}"
    return _worker_id


def _sync_redis() -> Any | None:
    """Return a real connected sync Redis client, or None when unavailable/mocked."""
    cache_obj = getattr(_cache_mod, "cache", None)
    if cache_obj is None or type(cache_obj).__module__.startswith("unittest.mock"):
        return None
    r = getattr(cache_obj, "redis", None)
    if r is None or type(r).__module__.startswith("unittest.mock"):
        return None
    return r


def _get_async_redis() -> aioredis.Redis | None:
    """Return a per-process async Redis client when sync Redis is available."""
    global _async_redis_pid, _async_redis_client
    if _sync_redis() is None:
        return None
    pid = os.getpid()
    if _async_redis_client is None or _async_redis_pid != pid:
        _async_redis_pid = pid
        _async_redis_client = aioredis.from_url(
            REDIS_URL,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=2.0,
            max_connections=16,
        )
    return _async_redis_client


def _agent_key(agent_id: int) -> str:
    return f"ws:bench_agent:owner:{agent_id}"


def _operator_key(operator_id: str) -> str:
    return f"ws:operator:owner:{operator_id}"


def _req_channel(worker_id: str) -> str:
    return f"bnk-forge:ws-relay:req:{worker_id}"


def _resp_key(req_id: str) -> str:
    return f"bnk-forge:ws-relay:resp:{req_id}"


# ---------------------------------------------------------------------------
# Benchmark Agent Presence & Relay
# ---------------------------------------------------------------------------


def register_agent_presence(agent_id: int) -> None:
    r = _sync_redis()
    if r is None:
        return
    wid = get_worker_id()
    key = _agent_key(agent_id)
    try:
        old_owner = r.get(key)
        r.setex(key, _PRESENCE_TTL_SEC, wid)
        if isinstance(old_owner, str) and old_owner and old_owner != wid:
            r.publish(
                _req_channel(old_owner),
                json.dumps({"kind": "agent_supersede", "agent_id": agent_id, "new_worker": wid}),
            )
    except Exception as exc:
        logger.debug("Agent presence register failed for %s: %s", agent_id, exc)


def touch_agent_presence(agent_id: int) -> None:
    r = _sync_redis()
    if r is None:
        return
    wid = get_worker_id()
    key = _agent_key(agent_id)
    try:
        cur = r.get(key)
        if cur == wid:
            r.expire(key, _PRESENCE_TTL_SEC)
        elif cur is None:
            r.set(key, wid, nx=True, ex=_PRESENCE_TTL_SEC)
    except Exception:
        pass


def unregister_agent_presence(agent_id: int) -> bool:
    """Clear Redis presence if still owned by this worker.

    Returns True when no other worker superseded this agent (safe to mark
    disconnected in DB), or False if another worker already owns a newer WS.
    """
    r = _sync_redis()
    if r is None:
        return True
    wid = get_worker_id()
    key = _agent_key(agent_id)
    try:
        res = r.eval(_AGENT_UNREGISTER_LUA, 1, key, wid)
        return bool(int(res))
    except Exception:
        try:
            cur = r.get(key)
            if cur in (None, wid):
                r.delete(key)
                return True
            return False
        except Exception:
            return True


def get_agent_ws_owner(agent_id: int) -> str | None:
    r = _sync_redis()
    if r is None:
        return None
    try:
        val = r.get(_agent_key(agent_id))
        return val if isinstance(val, str) and val else None
    except Exception:
        return None


def get_connected_agent_ids() -> set[int]:
    """Return agent IDs currently registered across all uvicorn workers in Redis."""
    r = _sync_redis()
    if r is None:
        return set()
    ids: set[int] = set()
    try:
        for key in r.scan_iter(match="ws:bench_agent:owner:*", count=100):
            suffix = str(key).rsplit(":", 1)[-1]
            if suffix.isdigit():
                ids.add(int(suffix))
    except Exception:
        pass
    return ids


def register_dispatching_run(run_id: int, ttl_sec: int = 60) -> None:
    """Mark a benchmark run ID as in-flight dispatching across all workers."""
    r = _sync_redis()
    if r is None:
        return
    try:
        r.setex(f"ws:bench_run:dispatching:{int(run_id)}", max(5, int(ttl_sec)), get_worker_id())
    except Exception:
        pass


def clear_dispatching_run(run_id: int) -> None:
    """Clear the cross-worker dispatching marker once WS handoff finishes or reverts."""
    r = _sync_redis()
    if r is None:
        return
    try:
        r.delete(f"ws:bench_run:dispatching:{int(run_id)}")
    except Exception:
        pass


def get_dispatching_run_ids() -> set[int]:
    """Return benchmark run IDs currently in _DISPATCHING across all workers."""
    r = _sync_redis()
    if r is None:
        return set()
    ids: set[int] = set()
    try:
        for key in r.scan_iter(match="ws:bench_run:dispatching:*", count=100):
            suffix = str(key).rsplit(":", 1)[-1]
            if suffix.isdigit():
                ids.add(int(suffix))
    except Exception:
        pass
    return ids


def publish_agent_close(agent_id: int) -> None:
    r = _sync_redis()
    if r is None:
        return
    try:
        r.delete(_agent_key(agent_id))
        r.publish(
            _BROADCAST_CHANNEL,
            json.dumps({"kind": "agent_close", "agent_id": agent_id, "sender_worker": get_worker_id()}),
        )
    except Exception as exc:
        logger.debug("Agent close broadcast failed for %s: %s", agent_id, exc)


def publish_run_update_cross_worker(run_id: int, message: dict[str, Any]) -> None:
    r = _sync_redis()
    if r is None:
        return
    try:
        r.publish(
            _BROADCAST_CHANNEL,
            json.dumps(
                {
                    "kind": "bench_run_update",
                    "sender_worker": get_worker_id(),
                    "run_id": run_id,
                    "message": message,
                },
                default=str,
            ),
        )
    except Exception:
        pass


def relay_agent_command_sync(agent_id: int, command: dict[str, Any], timeout: float = 15.0) -> bool:
    """Send a benchmark command to the worker owning `agent_id` synchronously."""
    r = _sync_redis()
    if r is None:
        return False
    wid = get_worker_id()
    owner = get_agent_ws_owner(agent_id)
    if not owner or owner == wid:
        return False

    req_id = uuid.uuid4().hex
    reply_key = _resp_key(req_id)
    payload = json.dumps(
        {"req_id": req_id, "kind": "agent_cmd", "agent_id": agent_id, "command": command},
        default=str,
    )
    try:
        subs = r.publish(_req_channel(owner), payload)
        if not subs:
            return False
        item = r.blpop(reply_key, timeout=max(1, int(math.ceil(timeout))))
        r.delete(reply_key)
        if not item:
            return False
        parsed = json.loads(item[1])
        return bool(parsed.get("ok"))
    except Exception as exc:
        logger.warning("Cross-worker agent dispatch failed for agent %s: %s", agent_id, exc)
        return False


async def relay_agent_command_async(agent_id: int, command: dict[str, Any], timeout: float = 15.0) -> bool:
    """Async wrapper for relaying a benchmark command to another worker."""
    ar = _get_async_redis()
    if ar is None:
        return False
    wid = get_worker_id()
    owner = get_agent_ws_owner(agent_id)
    if not owner or owner == wid:
        return False

    req_id = uuid.uuid4().hex
    reply_key = _resp_key(req_id)
    payload = json.dumps(
        {"req_id": req_id, "kind": "agent_cmd", "agent_id": agent_id, "command": command},
        default=str,
    )
    try:
        subs = await ar.publish(_req_channel(owner), payload)
        if not subs:
            return False
        item = await ar.blpop(reply_key, timeout=max(1, int(math.ceil(timeout))))
        await ar.delete(reply_key)
        if not item:
            return False
        parsed = json.loads(item[1])
        return bool(parsed.get("ok"))
    except Exception as exc:
        logger.warning("Async cross-worker agent dispatch failed for agent %s: %s", agent_id, exc)
        return False


# ---------------------------------------------------------------------------
# Operator Presence & Relay
# ---------------------------------------------------------------------------


def register_operator_presence(operator_id: str, info: dict[str, Any]) -> None:
    r = _sync_redis()
    if r is None:
        return
    wid = get_worker_id()
    key = _operator_key(operator_id)
    try:
        old_raw = r.get(key)
        old_owner: str | None = None
        if isinstance(old_raw, str) and old_raw:
            try:
                old_owner = json.loads(old_raw).get("worker_id")
            except Exception:
                old_owner = None
        r.setex(key, _PRESENCE_TTL_SEC, json.dumps({"worker_id": wid, "info": info}, default=str))
        if isinstance(old_owner, str) and old_owner and old_owner != wid:
            r.publish(
                _req_channel(old_owner),
                json.dumps({"kind": "operator_supersede", "operator_id": operator_id, "new_worker": wid}),
            )
    except Exception as exc:
        logger.debug("Operator presence register failed for %s: %s", operator_id, exc)


def touch_operator_presence(operator_id: str, info: dict[str, Any] | None = None) -> None:
    r = _sync_redis()
    if r is None:
        return
    wid = get_worker_id()
    key = _operator_key(operator_id)
    try:
        raw = r.get(key)
        if isinstance(raw, str) and raw:
            data = json.loads(raw)
            if data.get("worker_id") == wid:
                r.expire(key, _PRESENCE_TTL_SEC)
        elif info is not None:
            r.set(
                key,
                json.dumps({"worker_id": wid, "info": info}, default=str),
                nx=True,
                ex=_PRESENCE_TTL_SEC,
            )
    except Exception:
        pass


def unregister_operator_presence(operator_id: str, *, force_all: bool = False, reason: str = "disconnected") -> bool:
    """Clear operator Redis presence. Returns True if no other worker superseded it."""
    r = _sync_redis()
    if r is None:
        return True
    wid = get_worker_id()
    key = _operator_key(operator_id)
    try:
        if force_all:
            r.delete(key)
            r.publish(
                _BROADCAST_CHANNEL,
                json.dumps(
                    {
                        "kind": "operator_close",
                        "operator_id": operator_id,
                        "reason": reason,
                        "sender_worker": wid,
                    }
                ),
            )
            return True
        res = r.eval(_OPERATOR_UNREGISTER_LUA, 1, key, wid)
        return bool(int(res))
    except Exception:
        return True


def get_operator_ws_owner(operator_id: str) -> str | None:
    r = _sync_redis()
    if r is None:
        return None
    try:
        raw = r.get(_operator_key(operator_id))
        if not isinstance(raw, str) or not raw:
            return None
        owner = json.loads(raw).get("worker_id")
        return owner if isinstance(owner, str) and owner else None
    except Exception:
        return None


def list_all_operator_infos() -> dict[str, dict[str, Any]]:
    """Return {operator_id: info_dict} across all workers from Redis."""
    r = _sync_redis()
    if r is None:
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        cursor = 0
        prefix = "ws:operator:owner:"
        while True:
            cursor, keys = r.scan(cursor, match=f"{prefix}*", count=100)
            if keys:
                vals = r.mget(keys)
                for k, raw in zip(keys, vals):
                    if isinstance(k, str) and isinstance(raw, str) and raw:
                        op_id = k[len(prefix) :]
                        try:
                            parsed = json.loads(raw)
                            info = parsed.get("info")
                            out[op_id] = info if isinstance(info, dict) else {}
                        except Exception:
                            out[op_id] = {}
            if cursor == 0:
                break
    except Exception:
        pass
    return out


def publish_operator_broadcast(message: dict[str, Any]) -> None:
    r = _sync_redis()
    if r is None:
        return
    try:
        r.publish(
            _BROADCAST_CHANNEL,
            json.dumps(
                {"kind": "operator_broadcast", "sender_worker": get_worker_id(), "message": message},
                default=str,
            ),
        )
    except Exception:
        pass


async def relay_operator_command_async(
    operator_id: str,
    command: dict[str, Any],
    timeout: float = 300.0,
    on_output: Callable[[str], Coroutine[Any, Any, Any]] | None = None,
) -> dict[str, Any]:
    """Relay an operator command to its owning worker and stream output/final result back."""
    ar = _get_async_redis()
    if ar is None:
        raise ConnectionError(f"Operator {operator_id} is not connected")
    wid = get_worker_id()
    owner = get_operator_ws_owner(operator_id)
    if not owner or owner == wid:
        raise ConnectionError(f"Operator {operator_id} is not connected")

    req_id = uuid.uuid4().hex
    reply_key = _resp_key(req_id)
    payload = json.dumps(
        {
            "req_id": req_id,
            "kind": "operator_cmd",
            "operator_id": operator_id,
            "command": dict(command),
            "timeout": timeout,
            "stream_output": on_output is not None,
        },
        default=str,
    )
    subs = await ar.publish(_req_channel(owner), payload)
    if not subs:
        raise ConnectionError(f"Operator {operator_id} is not connected")

    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Command timed out after {timeout}s")
            wait_s = min(5, max(1, int(math.ceil(remaining))))
            item = await ar.blpop(reply_key, timeout=wait_s)
            if item is None:
                continue
            evt = json.loads(item[1])
            kind = evt.get("event")
            if kind == "output":
                if on_output is not None:
                    try:
                        await on_output(str(evt.get("line", "")))
                    except Exception as cb_err:
                        logger.warning("Relayed operator output callback error: %s", cb_err)
            elif kind == "result":
                return evt.get("result") or {}
            elif kind == "error":
                exc_type = evt.get("exc_type", "RuntimeError")
                msg = str(evt.get("message") or "Operator command failed")
                if exc_type == "ConnectionError":
                    raise ConnectionError(msg)
                if exc_type == "TimeoutError":
                    raise TimeoutError(msg)
                raise RuntimeError(msg)
    finally:
        try:
            await ar.delete(reply_key)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Per-Worker Background Pub/Sub Listener & Presence Refresher
# ---------------------------------------------------------------------------


async def _push_reply(ar: aioredis.Redis, req_id: str, payload: dict[str, Any], ttl_sec: int = 120) -> None:
    key = _resp_key(req_id)
    await ar.rpush(key, json.dumps(payload, default=str))
    await ar.expire(key, max(60, ttl_sec))


async def _handle_relay_message(ar: aioredis.Redis, data: dict[str, Any]) -> None:
    wid = get_worker_id()
    kind = data.get("kind")

    if kind == "agent_cmd":
        from routes import benchmarks as bm

        req_id = str(data.get("req_id") or "")
        agent_id = int(data["agent_id"])
        command = data.get("command") or {}
        ok = False
        if agent_id in bm._agent_ws_connections:
            ok = await bm.send_command_to_agent(agent_id, command, _local_only=True)
        if req_id:
            await _push_reply(ar, req_id, {"ok": ok}, ttl_sec=60)

    elif kind == "agent_supersede":
        from routes import benchmarks as bm

        agent_id = int(data["agent_id"])
        ws = bm._agent_ws_connections.pop(agent_id, None)
        if ws is not None:
            try:
                await ws.close(code=bm._WS_CLOSE_SUPERSEDED)
            except Exception:
                pass

    elif kind == "agent_close":
        if data.get("sender_worker") == wid:
            return
        from routes import benchmarks as bm

        agent_id = int(data["agent_id"])
        ws = bm._agent_ws_connections.pop(agent_id, None)
        if ws is not None:
            await bm._close_agent_ws(ws)

    elif kind == "bench_run_update":
        if data.get("sender_worker") == wid:
            return
        from routes import benchmarks as bm

        run_id = int(data["run_id"])
        message = data.get("message") or {}
        await bm.broadcast_run_update(run_id, message, _local_only=True)

    elif kind == "operator_cmd":
        from services.operator_registry import operator_connections

        req_id = str(data.get("req_id") or "")
        operator_id = str(data["operator_id"])
        command = data.get("command") or {}
        timeout = float(data.get("timeout") or 300.0)
        stream_output = bool(data.get("stream_output"))
        ttl_sec = int(timeout) + 60

        async def _forward_line(line: str) -> None:
            if req_id:
                await _push_reply(ar, req_id, {"event": "output", "line": line}, ttl_sec=ttl_sec)

        try:
            res = await operator_connections.send_command(
                operator_id=operator_id,
                command=command,
                timeout=timeout,
                on_output=_forward_line if stream_output else None,
                _local_only=True,
            )
            if req_id:
                await _push_reply(ar, req_id, {"event": "result", "result": res}, ttl_sec=ttl_sec)
        except Exception as exc:
            if req_id:
                await _push_reply(
                    ar,
                    req_id,
                    {"event": "error", "exc_type": type(exc).__name__, "message": str(exc)},
                    ttl_sec=ttl_sec,
                )

    elif kind == "operator_supersede":
        from services.operator_registry import operator_connections

        operator_id = str(data["operator_id"])
        old_ws = operator_connections._connections.pop(operator_id, None)
        operator_connections._operator_info.pop(operator_id, None)
        if old_ws is not None:
            try:
                await old_ws.close(code=1000, reason="Replaced by new connection")
            except Exception:
                pass

    elif kind == "operator_close":
        if data.get("sender_worker") == wid:
            return
        from services.operator_registry import operator_connections

        operator_id = str(data["operator_id"])
        old_ws = operator_connections._connections.get(operator_id)
        if old_ws is not None:
            try:
                await old_ws.close(code=1000, reason=str(data.get("reason") or "closed"))
            except Exception:
                pass
            await operator_connections.unregister(operator_id, reason=str(data.get("reason") or "closed"), _local_only=True)

    elif kind == "operator_broadcast":
        if data.get("sender_worker") == wid:
            return
        from services.operator_registry import operator_connections

        await operator_connections.broadcast(data.get("message") or {}, _local_only=True)


async def _presence_refresh_loop() -> None:
    """Keep Redis TTLs fresh for sockets actively held in this worker process."""
    while True:
        await asyncio.sleep(_REFRESH_INTERVAL_SEC)
        try:
            from routes import benchmarks as bm
            from services.operator_registry import operator_connections

            for agent_id in list(bm._agent_ws_connections.keys()):
                touch_agent_presence(agent_id)
            for op_id, info in list(operator_connections._operator_info.items()):
                if op_id in operator_connections._connections:
                    touch_operator_presence(op_id, info)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass


async def start_ws_worker_relay() -> None:
    """Background task started per uvicorn worker to listen for cross-worker WS commands."""
    wid = get_worker_id()
    req_chan = _req_channel(wid)
    refresh_task = asyncio.create_task(_presence_refresh_loop())
    try:
        while True:
            if _sync_redis() is None:
                await asyncio.sleep(5.0)
                continue
            client: aioredis.Redis | None = None
            pubsub: aioredis.client.PubSub | None = None
            try:
                client = aioredis.from_url(
                    REDIS_URL,
                    encoding="utf-8",
                    decode_responses=True,
                    socket_connect_timeout=2.0,
                    max_connections=16,
                )
                pubsub = client.pubsub()
                await pubsub.subscribe(req_chan, _BROADCAST_CHANNEL)
                logger.info("WS worker relay subscribed on %s", req_chan)
                async for msg in pubsub.listen():
                    if msg.get("type") != "message":
                        continue
                    try:
                        payload = json.loads(msg["data"])
                        asyncio.create_task(_handle_relay_message(client, payload))
                    except Exception as err:
                        logger.warning("WS worker relay message error: %s", err)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("WS worker relay listener error (retrying in 2s): %s", exc)
                await asyncio.sleep(2.0)
            finally:
                if pubsub is not None:
                    try:
                        await pubsub.unsubscribe(req_chan, _BROADCAST_CHANNEL)
                        await pubsub.close()
                    except Exception:
                        pass
                if client is not None:
                    try:
                        await client.close()
                    except Exception:
                        pass
    finally:
        refresh_task.cancel()
        try:
            await refresh_task
        except asyncio.CancelledError:
            pass
