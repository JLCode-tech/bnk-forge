"""
Maintenance mode management for backup/restore operations.

Uses the shared bounded Redis client in `core.cache` for multi-worker safe
coordination without leaking per-request connection pools. The maintenance flag
has a 10-minute TTL as a safety net — if a restore crashes, the flag auto-clears.
"""
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any

import redis

from core.config import settings

logger = logging.getLogger(__name__)

# Redis key for maintenance mode
MAINTENANCE_KEY = "bnkforge:maintenance_mode"
MAINTENANCE_TTL_SECONDS = 600  # 10 minutes safety timeout

_MEMO_TTL_SECONDS = 1.0
_memo_expires_at: float = 0.0
_memo_value: dict[str, str] | None = None


def invalidate_maintenance_memo() -> None:
    """Clear the per-worker 1.0s maintenance status memo."""
    global _memo_expires_at, _memo_value
    _memo_expires_at = 0.0
    _memo_value = None


def _get_redis() -> Any:
    """Return shared bounded Redis client from core.cache."""
    if not settings.REDIS_URL:
        raise RuntimeError("REDIS_URL not configured — maintenance mode requires Redis")
    from core.cache import cache

    client = cache.redis
    if client is None:
        raise redis.ConnectionError("Shared Redis client unavailable")
    return client


def set_maintenance_mode(message: str = "System maintenance in progress") -> None:
    """Enable maintenance mode."""
    r = _get_redis()
    data = {
        "message": message,
        "started_at": datetime.now(UTC).isoformat(),
    }
    r.setex(MAINTENANCE_KEY, MAINTENANCE_TTL_SECONDS, json.dumps(data))
    invalidate_maintenance_memo()
    logger.warning(f"Maintenance mode ENABLED: {message}")


def clear_maintenance_mode() -> None:
    """Disable maintenance mode."""
    r = _get_redis()
    r.delete(MAINTENANCE_KEY)
    invalidate_maintenance_memo()
    logger.info("Maintenance mode CLEARED")


def get_maintenance_status(*, use_memo: bool = False) -> dict[str, str] | None:
    """Get current maintenance mode status, optionally using 1.0s in-proc memoization."""
    global _memo_expires_at, _memo_value
    now = time.monotonic()
    if use_memo and now < _memo_expires_at:
        return _memo_value

    result: dict[str, str] | None = None
    try:
        r = _get_redis()
        raw = r.get(MAINTENANCE_KEY)
        if raw:
            parsed: dict[str, str] = json.loads(raw)
            result = parsed
    except (RuntimeError, redis.ConnectionError, redis.RedisError):
        result = None
    except (TypeError, ValueError):
        logger.warning("Ignoring unparseable value under %s", MAINTENANCE_KEY)
        result = None

    if use_memo:
        _memo_value = result
        _memo_expires_at = now + _MEMO_TTL_SECONDS
    return result


def is_maintenance_mode() -> bool:
    """Check if system is in maintenance mode."""
    return get_maintenance_status() is not None
