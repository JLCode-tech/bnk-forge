"""
WebSocket Service for Real-Time Task Updates

Uses Redis pub/sub to communicate between Celery workers and FastAPI WebSocket connections.

Architecture:
    Celery Worker -> Redis Publish -> Redis Subscriber -> WebSocket -> Browser
                     (channel)        (background task)    (push)      (React)
"""
import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from typing import Any

# Import sync redis for publishing from Celery tasks
import redis as sync_redis
import redis.asyncio as redis
from fastapi import WebSocket

logger = logging.getLogger(__name__)

# Configuration - use environment variable for Redis URL (includes password if set)
REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
TASK_UPDATES_CHANNEL = "bnk-forge:task-updates"

# PERFORMANCE OPTIMIZATION (ADR-019):
# Use a connection pool instead of creating new connection per publish
# This significantly reduces connection overhead
_sync_redis_pool = None

def get_sync_redis_client():
    """Get a Redis client from the connection pool (for Celery tasks)."""
    global _sync_redis_pool
    if _sync_redis_pool is None:
        _sync_redis_pool = sync_redis.ConnectionPool.from_url(
            REDIS_URL,
            decode_responses=True,
            max_connections=20
        )
    return sync_redis.Redis(connection_pool=_sync_redis_pool)


class WebSocketManager:
    """Manages WebSocket connections and broadcasts messages with per-connection project authorization."""

    def __init__(self):
        self.active_connections: list[WebSocket] = []
        self._connection_auth: dict[WebSocket, dict[str, Any]] = {}

    async def connect(
        self,
        websocket: WebSocket,
        auth_context: dict[str, Any] | None = None,
        subprotocol: str | None = None,
    ):
        """Accept and register a new WebSocket connection (with optional auth context and subprotocol echo)."""
        await websocket.accept(subprotocol=subprotocol)
        self.active_connections.append(websocket)
        if auth_context is not None:
            self._connection_auth[websocket] = dict(auth_context)
        logger.info(f"WebSocket connected. Total connections: {len(self.active_connections)}")

    def disconnect(self, websocket: WebSocket):
        """Unregister a WebSocket connection."""
        self._connection_auth.pop(websocket, None)
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
            logger.info(f"WebSocket disconnected. Total connections: {len(self.active_connections)}")

    @staticmethod
    def _resolve_message_project_meta(message: dict) -> tuple[int | None, int | None, str | None, bool]:
        """Resolve ``(project_id, owner_user_id, visibility, project_exists)`` for a broadcast message."""
        import database
        from models import Project, ProjectModule

        raw_pid = message.get("project_id")
        raw_mid = message.get("module_id")
        pid: int | None = raw_pid if isinstance(raw_pid, int) else None

        sess = database.SessionLocal()
        try:
            if pid is None and isinstance(raw_mid, int):
                mod = sess.query(ProjectModule.project_id).filter(ProjectModule.id == raw_mid).first()
                if mod is not None and isinstance(mod[0], int):
                    pid = mod[0]

            if pid is None:
                return None, None, None, False

            proj = sess.query(Project.user_id, Project.visibility).filter(Project.id == pid).first()
            if proj is None:
                return pid, None, "private", False
            return pid, proj[0], proj[1], True
        finally:
            sess.close()

    @staticmethod
    def _connection_authorized_for_message(
        auth_ctx: dict[str, Any],
        message: dict,
        project_meta: tuple[int | None, int | None, str | None, bool] | None,
    ) -> bool:
        """Return True if *auth_ctx* is permitted to receive *message*."""
        msg_type = message.get("type")
        if msg_type == "ping":
            return True

        scoped_ids = auth_ctx.get("request_project_ids")
        role = auth_ctx.get("role", "viewer")
        user_id = auth_ctx.get("user_id")

        if project_meta is None:
            return False
        pid, owner_uid, visibility, proj_exists = project_meta

        if pid is None:
            # Unscoped system events: denied to project-scoped tokens
            return scoped_ids is None

        if scoped_ids is not None and pid not in scoped_ids:
            return False

        if role == "admin":
            return True

        if not proj_exists:
            return False

        if owner_uid is None or owner_uid == user_id or (visibility or "private") == "public":
            return True
        return False

    async def broadcast(self, message: dict):
        """Broadcast a message to authorized connected WebSocket clients."""
        if not self.active_connections:
            return

        project_meta: tuple[int | None, int | None, str | None, bool] | None = None
        if self._connection_auth and message.get("type") != "ping":
            try:
                project_meta = await asyncio.to_thread(self._resolve_message_project_meta, message)
            except Exception as exc:
                logger.warning(f"Failed to resolve project authorization for WS broadcast: {exc}")
                project_meta = None

        disconnected = []
        for connection in list(self.active_connections):
            auth_ctx = self._connection_auth.get(connection)
            if auth_ctx is not None and not self._connection_authorized_for_message(
                auth_ctx, message, project_meta
            ):
                continue
            try:
                await connection.send_json(message)
            except Exception as e:
                logger.error(f"Error sending message to WebSocket: {e}")
                disconnected.append(connection)

        # Clean up disconnected clients
        for conn in disconnected:
            self.disconnect(conn)

    async def send_ping(self):
        """Send ping to all connected clients to keep connections alive."""
        ping_message = {
            "type": "ping",
            "timestamp": datetime.now(UTC).isoformat() + 'Z'
        }
        await self.broadcast(ping_message)


# Global WebSocket manager instance
ws_manager = WebSocketManager()


class RedisSubscriber:
    """Subscribes to Redis pub/sub and broadcasts to WebSocket clients."""

    def __init__(self, redis_url: str, channel: str):
        self.redis_url = redis_url
        self.channel = channel
        self.redis_client: redis.Redis | None = None
        self.pubsub: redis.client.PubSub | None = None

    async def connect(self):
        """Connect to Redis and subscribe to channel."""
        try:
            self.redis_client = redis.from_url(
                self.redis_url,
                encoding="utf-8",
                decode_responses=True
            )
            self.pubsub = self.redis_client.pubsub()
            await self.pubsub.subscribe(self.channel)
            logger.info(f"Subscribed to Redis channel: {self.channel}")
        except Exception as e:
            logger.error(f"Error connecting to Redis: {e}")
            raise

    async def disconnect(self):
        """Disconnect from Redis."""
        if self.pubsub:
            await self.pubsub.unsubscribe(self.channel)
            await self.pubsub.close()
        if self.redis_client:
            await self.redis_client.close()
        logger.info("Disconnected from Redis")

    async def listen(self):
        """Listen for messages from Redis and broadcast to WebSocket clients."""
        if not self.pubsub:
            raise RuntimeError("Not connected to Redis. Call connect() first.")

        logger.info("Started listening for Redis messages...")

        try:
            async for message in self.pubsub.listen():
                if message["type"] == "message":
                    try:
                        # Parse message data
                        data = json.loads(message["data"])
                        logger.debug(f"Received task update: {data}")

                        # Broadcast to all WebSocket clients
                        await ws_manager.broadcast(data)
                    except json.JSONDecodeError as e:
                        logger.error(f"Error decoding message: {e}")
                    except Exception as e:
                        logger.error(f"Error processing message: {e}")
        except asyncio.CancelledError:
            logger.info("Redis listener cancelled")
            raise
        except Exception as e:
            logger.error(f"Error in Redis listener: {e}")
            raise


# Global Redis subscriber instance
redis_subscriber: RedisSubscriber | None = None


async def start_redis_subscriber():
    """Start the Redis subscriber in the background."""
    global redis_subscriber

    redis_subscriber = RedisSubscriber(REDIS_URL, TASK_UPDATES_CHANNEL)

    try:
        await redis_subscriber.connect()
        await redis_subscriber.listen()
    except asyncio.CancelledError:
        logger.info("Redis subscriber shutdown requested")
    except Exception as e:
        logger.error(f"Redis subscriber error: {e}")
    finally:
        await redis_subscriber.disconnect()


async def stop_redis_subscriber():
    """Stop the Redis subscriber."""
    if redis_subscriber:
        await redis_subscriber.disconnect()


# Keepalive task for WebSocket connections
async def keepalive_task():
    """Send periodic pings to keep WebSocket connections alive."""
    while True:
        try:
            await asyncio.sleep(30)  # Ping every 30 seconds
            await ws_manager.send_ping()
        except asyncio.CancelledError:
            logger.info("Keepalive task cancelled")
            break
        except Exception as e:
            logger.error(f"Error in keepalive task: {e}")


# === Publishing functions (called from Celery tasks) ===

def publish_task_update(
    task_id: int,
    status: str,
    project_id: int,
    module_id: int | None = None,
    task_type: str | None = None,
    exit_code: int | None = None,
    error: str | None = None,
    duration_seconds: float | None = None,
    metadata: dict[str, Any] | None = None
):
    """
    Publish a task update to Redis for WebSocket broadcast.

    Called from Celery tasks (synchronous context).

    Args:
        task_id: Database task ID
        status: Task status (queued, in_progress, completed, failed, cancelled)
        project_id: Project ID
        module_id: Module ID (optional)
        task_type: Task type (init, plan, apply, destroy)
        exit_code: Task exit code (optional)
        error: Error message (optional)
        duration_seconds: Task duration in seconds (optional)
        metadata: Additional metadata (optional)
    """
    try:
        # Use connection-pooled Redis client (ADR-019 performance optimization)
        redis_client = get_sync_redis_client()

        message = {
            "type": "task_update",
            "task_id": task_id,
            "status": status,
            "project_id": project_id,
            "module_id": module_id,
            "task_type": task_type,
            "timestamp": datetime.now(UTC).isoformat() + 'Z',
        }

        # Sanitize error & metadata defense-in-depth before publishing to Redis
        from services.secret_containment import redact_log_text_for_project, redact_variables_dict

        if exit_code is not None:
            message["exit_code"] = exit_code
        if error:
            from database import SessionLocal

            db = SessionLocal()
            try:
                message["error"] = redact_log_text_for_project(db, project_id, error)
            except Exception:
                message["error"] = redact_log_text_for_project(None, None, error)
            finally:
                db.close()
        if duration_seconds is not None:
            message["duration_seconds"] = duration_seconds
        if metadata:
            message["metadata"] = (
                redact_variables_dict(metadata) if isinstance(metadata, dict) else metadata
            )

        # Publish to Redis (no close() needed - connection returns to pool)
        redis_client.publish(TASK_UPDATES_CHANNEL, json.dumps(message))
        logger.debug(f"Published task update: task_id={task_id}, status={status}")

    except Exception as e:
        # Don't fail the task if WebSocket notification fails
        logger.error(f"Error publishing task update: {e}")


_MODULE_PROJECT_CACHE: dict[int, int] = {}
_PROJECT_REDACT_CACHE: dict[int, tuple[float, tuple[set[str], list[str]]]] = {}
_PROJECT_REDACT_TTL_SEC = 30.0


def _redact_module_line(module_id: int, line: str, project_id: int | None = None) -> str:
    """Resolve owning project_id for *module_id* and redact project secrets from *line*."""
    import time

    from database import SessionLocal
    from models import ProjectModule
    from services.secret_containment import redact_log_text_for_project

    resolved_project_id = project_id if project_id is not None else _MODULE_PROJECT_CACHE.get(module_id)
    now = time.monotonic()
    cached_entry = _PROJECT_REDACT_CACHE.get(resolved_project_id) if isinstance(resolved_project_id, int) else None
    if isinstance(resolved_project_id, int) and cached_entry and (now - cached_entry[0]) < _PROJECT_REDACT_TTL_SEC:
        shim_cache = {resolved_project_id: cached_entry[1]}
        # Non-None sentinel satisfies `if db is not None` when _project_cache already holds resolved schemas/values
        return redact_log_text_for_project(True, resolved_project_id, line, _project_cache=shim_cache) or ""  # type: ignore[arg-type]

    db = SessionLocal()
    try:
        if resolved_project_id is None:
            row = db.query(ProjectModule.project_id).filter(ProjectModule.id == module_id).first()
            if row and row[0] is not None:
                resolved_project_id = int(row[0])
                if len(_MODULE_PROJECT_CACHE) > 2048:
                    _MODULE_PROJECT_CACHE.clear()
                _MODULE_PROJECT_CACHE[module_id] = resolved_project_id
        local_cache: dict[int, tuple[set[str], list[str]]] = {}
        redacted = redact_log_text_for_project(
            db, resolved_project_id, line, _project_cache=local_cache
        )
        if isinstance(resolved_project_id, int) and resolved_project_id in local_cache:
            if len(_PROJECT_REDACT_CACHE) > 512:
                _PROJECT_REDACT_CACHE.clear()
            _PROJECT_REDACT_CACHE[resolved_project_id] = (now, local_cache[resolved_project_id])
        return redacted or ""
    except Exception:
        return redact_log_text_for_project(None, None, line) or ""
    finally:
        db.close()


def publish_module_log(module_id: int, line: str, project_id: int | None = None) -> None:
    """Publish a single log line for a module to Redis for WebSocket broadcast.

    Called from Celery tasks (synchronous context) during SSH execution
    to stream real-time output to the DeploymentLogViewer frontend.
    Best-effort: failures are silently logged, never block execution.
    """
    try:
        redis_client = get_sync_redis_client()

        message = {
            "type": "module_log",
            "module_id": module_id,
            "line": _redact_module_line(module_id, line, project_id=project_id),
            "timestamp": datetime.now(UTC).isoformat() + "Z",
        }

        redis_client.publish(TASK_UPDATES_CHANNEL, json.dumps(message))
    except Exception as e:
        logger.debug("Error publishing module log: %s", e)
