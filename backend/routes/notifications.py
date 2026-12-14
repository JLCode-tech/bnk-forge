"""
Notifications API for user notifications and alerts
"""

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Query, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict
from sqlalchemy import desc
from sqlalchemy.orm import Session

from core.cache import cache
from core.errors import ForbiddenError, NotFoundError, handle_route_errors
from database import get_db
from models import Notification, User
from routes.auth import ROLE_ADMIN, effective_role, get_username_from_request, require_admin, require_viewer

router = APIRouter(prefix="/api/notifications", tags=["notifications"], dependencies=[Depends(require_viewer)])
# Separate router for WebSocket — cannot use HTTP auth dependencies
ws_router = APIRouter(prefix="/api/notifications", tags=["notifications"])
logger = logging.getLogger(__name__)

# Valid values for severity and category
SEVERITY_VALUES = {"info", "success", "warning", "error", "critical"}
# Maps severity to the legacy "type" field so existing readers still work
_SEVERITY_TO_TYPE = {
    "info": "info",
    "success": "success",
    "warning": "warning",
    "error": "error",
    "critical": "error",  # collapse critical → error for back-compat
}
# Window for deduplication: suppress duplicate (user, dedupe_key) within 1 hour
_DEDUPE_WINDOW = timedelta(hours=1)


class NotificationCreate(BaseModel):
    user: str | None = None
    type: str | None = None
    title: str
    message: str
    resource_type: str | None = None
    resource_id: int | None = None
    severity: str = "info"
    category: str = "general"
    action_url: str | None = None
    dedupe_key: str | None = None
    extra_metadata: dict | None = None


class NotificationResponse(BaseModel):
    id: int
    user: str
    type: str
    title: str
    message: str
    resource_type: str | None
    resource_id: int | None
    is_read: bool
    created_at: datetime
    read_at: datetime | None
    severity: str
    category: str
    action_url: str | None
    dedupe_key: str | None
    extra_metadata: dict | None

    model_config = ConfigDict(from_attributes=True)


class UnreadCountResponse(BaseModel):
    count: int


class NotificationActionResponse(BaseModel):
    success: bool
    message: str


def _resolve_target_username(current_user: User, requested_user: str | None) -> str:
    """Resolve effective notification owner, blocking cross-user overrides for non-admins."""
    if requested_user and requested_user != current_user.username:
        if effective_role(current_user) != ROLE_ADMIN:
            raise ForbiddenError("Only administrators can access another user's notifications")
        return requested_user
    return current_user.username


@router.get("", response_model=list[NotificationResponse])
@handle_route_errors("list notifications")
def get_notifications(
    user: str | None = None,
    unread_only: bool = False,
    limit: int = 50,
    before_id: int | None = None,
    category: str | None = None,
    severity: str | None = None,
    current_user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    """
    Get notifications for a user.

    Returns a bare list of notifications, newest-first.
    Cursor pagination: pass before_id = last_item.id to fetch older pages.
    Iteration ends when fewer than `limit` rows are returned.
    """
    effective_user = _resolve_target_username(current_user, user)
    query = db.query(Notification).filter((Notification.user == effective_user) | (Notification.user == "all"))

    if unread_only:
        query = query.filter(Notification.is_read == False)  # noqa: E712

    if category is not None:
        query = query.filter(Notification.category == category)

    if severity is not None:
        query = query.filter(Notification.severity == severity)

    if before_id is not None:
        query = query.filter(Notification.id < before_id)

    return query.order_by(desc(Notification.id)).limit(limit).all()


@router.get("/unread-count", response_model=UnreadCountResponse)
@handle_route_errors("get unread count")
def get_unread_count(
    user: str | None = None,
    current_user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    """Get count of unread notifications for a user."""
    effective_user = _resolve_target_username(current_user, user)
    count = (
        db.query(Notification)
        .filter(
            ((Notification.user == effective_user) | (Notification.user == "all")),
            Notification.is_read == False,  # noqa: E712
        )
        .count()
    )

    return {"count": count}


@router.patch("/{notification_id}/read", response_model=NotificationActionResponse)
@handle_route_errors("mark notification read")
def mark_notification_read(
    notification_id: int,
    current_user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    """Mark a notification as read. Only the owning user may mark their own."""
    notification = db.query(Notification).filter(Notification.id == notification_id).first()

    if not notification:
        raise NotFoundError("notification", notification_id)

    if notification.user != current_user.username and notification.user != "all":
        raise ForbiddenError("Not your notification")

    if not notification.is_read:
        notification.is_read = True
        notification.read_at = datetime.now(UTC)
        db.commit()

    return {"success": True, "message": "Notification marked as read"}


@router.post("/mark-all-read", response_model=NotificationActionResponse)
@handle_route_errors("mark all read")
def mark_all_read(
    user: str | None = None,
    current_user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    """Mark all notifications as read for a user."""
    effective_user = _resolve_target_username(current_user, user)
    notifications = (
        db.query(Notification)
        .filter(
            ((Notification.user == effective_user) | (Notification.user == "all")),
            Notification.is_read == False,  # noqa: E712
        )
        .all()
    )

    for notification in notifications:
        notification.is_read = True
        notification.read_at = datetime.now(UTC)

    db.commit()

    return {"success": True, "message": f"Marked {len(notifications)} notifications as read"}


@router.delete("/{notification_id}", response_model=NotificationActionResponse)
@handle_route_errors("delete notification")
def delete_notification(
    notification_id: int,
    current_user: User = Depends(require_viewer),
    db: Session = Depends(get_db),
):
    """Delete a notification. Only the owning user may delete their own."""
    notification = db.query(Notification).filter(Notification.id == notification_id).first()

    if not notification:
        raise NotFoundError("notification", notification_id)

    if notification.user != current_user.username and notification.user != "all":
        raise ForbiddenError("Not your notification")

    db.delete(notification)
    db.commit()

    return {"success": True, "message": "Notification deleted"}


@router.post("", response_model=NotificationResponse, dependencies=[Depends(require_admin)])
@handle_route_errors("create notification")
def create_notification(notification: NotificationCreate, request: Request, db: Session = Depends(get_db)):
    """Create a new notification (for system use). Applies dedupe if dedupe_key is set."""
    data = notification.model_dump()
    if not data.get("user"):
        data["user"] = get_username_from_request(request)

    # Derive the legacy `type` field from severity for back-compat
    severity = data.get("severity", "info")
    data["type"] = data.get("type") or _SEVERITY_TO_TYPE.get(severity, "info")

    # Dedupe: if dedupe_key + user matches an existing unread notification within 1h,
    # update it instead of inserting a duplicate.
    dedupe_key = data.get("dedupe_key")
    if dedupe_key:
        window_start = datetime.now(UTC) - _DEDUPE_WINDOW
        existing = (
            db.query(Notification)
            .filter(
                Notification.user == data["user"],
                Notification.dedupe_key == dedupe_key,
                Notification.is_read == False,  # noqa: E712
                Notification.created_at >= window_start,
            )
            .first()
        )
        if existing:
            existing.message = data["message"]
            existing.title = data["title"]
            existing.created_at = datetime.now(UTC)
            db.commit()
            db.refresh(existing)
            return existing

    db_notification = Notification(**data)
    db.add(db_notification)
    db.commit()
    db.refresh(db_notification)

    return db_notification


_DEPLOYMENTS_PUBSUB_CHANNEL = "deployments:events"


async def _validate_deployments_ws_token(websocket: WebSocket, token: str | None) -> bool:
    """Validate JWT / bearer token before accepting /ws/deployments."""
    from core.config import settings

    if not settings.REQUIRE_AUTH:
        return True

    raw_token = token
    if not raw_token:
        auth_header = websocket.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            raw_token = auth_header.split(" ", 1)[1].strip()

    if not raw_token:
        await websocket.close(code=4401, reason="Unauthorized — token required")
        return False

    try:
        from starlette.concurrency import run_in_threadpool

        from services.auth_service import decode_token, token_user_state

        payload = decode_token(raw_token)
        if payload.get("role", "") not in ("admin", "operator", "viewer"):
            await websocket.close(code=4401, reason="Unauthorized — invalid role")
            return False
        ws_user = await run_in_threadpool(token_user_state, raw_token)
        if ws_user is None or ws_user.must_change_password:
            await websocket.close(code=4401, reason="Unauthorized")
            return False
        return True
    except Exception:
        await websocket.close(code=4401, reason="Unauthorized — invalid or expired token")
        return False


# WebSocket connection manager for deployment notifications
class ConnectionManager:
    def __init__(self):
        self.active_connections: list[WebSocket] = []
        self._pubsub_task: asyncio.Task | None = None

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)
        self._ensure_pubsub_listener()
        logger.info(f"WebSocket connected. Total connections: {len(self.active_connections)}")

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
            logger.info(f"WebSocket disconnected. Total connections: {len(self.active_connections)}")

    def _ensure_pubsub_listener(self) -> None:
        if self._pubsub_task is not None and not self._pubsub_task.done():
            return
        if getattr(cache, "redis", None) is None:
            return
        try:
            loop = asyncio.get_running_loop()
            self._pubsub_task = loop.create_task(self._run_pubsub_listener())
        except RuntimeError:
            pass

    async def _run_pubsub_listener(self) -> None:
        redis_client = getattr(cache, "redis", None)
        if redis_client is None:
            return
        pubsub = None
        try:
            pubsub = await asyncio.to_thread(redis_client.pubsub)
            await asyncio.to_thread(pubsub.subscribe, _DEPLOYMENTS_PUBSUB_CHANNEL)
            my_pid = os.getpid()
            while self.active_connections:
                raw_msg = await asyncio.to_thread(
                    pubsub.get_message, ignore_subscribe_messages=True, timeout=1.0
                )
                if not raw_msg:
                    await asyncio.sleep(0.05)
                    continue
                data = raw_msg.get("data")
                if isinstance(data, bytes):
                    data = data.decode("utf-8", errors="replace")
                if not isinstance(data, str):
                    continue
                try:
                    envelope = json.loads(data)
                except Exception:
                    continue
                if isinstance(envelope, dict) and envelope.get("origin_pid") != my_pid:
                    payload = envelope.get("payload")
                    if isinstance(payload, dict):
                        await self.broadcast(payload, relay_redis=False)
        except Exception as exc:
            logger.debug("Deployment WS Redis pub/sub listener stopped: %s", exc)
        finally:
            if pubsub is not None:
                try:
                    await asyncio.to_thread(pubsub.close)
                except Exception:
                    pass

    async def broadcast(self, message: dict, *, relay_redis: bool = True):
        """Broadcast message to local WebSocket clients and relay across workers via Redis."""
        if relay_redis:
            redis_client = getattr(cache, "redis", None)
            if redis_client is not None:
                try:
                    envelope = json.dumps({"origin_pid": os.getpid(), "payload": message})
                    await asyncio.to_thread(redis_client.publish, _DEPLOYMENTS_PUBSUB_CHANNEL, envelope)
                except Exception as exc:
                    logger.debug("Failed to publish deployment WS event to Redis: %s", exc)

        disconnected = []
        for connection in list(self.active_connections):
            try:
                await connection.send_json(message)
            except Exception as e:
                logger.error(f"Error sending message to WebSocket: {e}")
                disconnected.append(connection)

        for conn in disconnected:
            self.disconnect(conn)


# Global connection manager instance
deployment_manager = ConnectionManager()


@ws_router.websocket("/ws/deployments")
async def websocket_deployment_notifications(
    websocket: WebSocket,
    token: str | None = Query(None),
):
    """WebSocket endpoint for real-time deployment notifications (JWT-authenticated)."""
    if not await _validate_deployments_ws_token(websocket, token):
        return
    await deployment_manager.connect(websocket)
    try:
        # Keep connection alive and listen for client messages (ping/pong)
        while True:
            try:
                # Wait for client messages (primarily for keepalive)
                await asyncio.wait_for(websocket.receive_text(), timeout=30.0)
                # Echo back to confirm connection is alive
                await websocket.send_json({"type": "pong", "timestamp": datetime.now(UTC).isoformat()})
            except TimeoutError:
                # Send ping to check if client is still connected
                try:
                    await websocket.send_json({"type": "ping", "timestamp": datetime.now(UTC).isoformat()})
                except Exception:
                    break
    except WebSocketDisconnect:
        deployment_manager.disconnect(websocket)
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
        deployment_manager.disconnect(websocket)


async def send_deployment_notification(
    deployment_id: int,
    module_id: int,
    module_name: str,
    action: str,
    status: str,
    duration: float | None = None,
    error_message: str | None = None,
    resource_changes: dict | None = None,
):
    """
    Send a deployment notification to all connected WebSocket clients.

    This function should be called from deployment operations to notify clients
    of status changes in real-time.
    """
    message = {
        "deployment_id": deployment_id,
        "module_id": module_id,
        "module_name": module_name,
        "action": action,
        "status": status,
        "timestamp": datetime.now(UTC).isoformat(),
    }

    if duration is not None:
        message["duration"] = duration

    if error_message:
        message["error_message"] = error_message

    if resource_changes:
        message["resource_changes"] = resource_changes

    await deployment_manager.broadcast(message)
