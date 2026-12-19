"""Gunicorn Copy-on-Write preload + gc.freeze() configuration for BNK-Forge API.

Preloads ``main:app`` once in the master process, disposes any pre-fork DB/Redis
handles, freezes all imported Python modules/schemas/mappers in permanent memory
via ``gc.freeze()`` so worker cyclic GC never dirties Copy-on-Write pages, and
re-initializes per-worker pools cleanly in ``post_fork``.
"""

from __future__ import annotations

import gc
import logging
import os
import sys
import warnings
from typing import Any

warnings.filterwarnings("ignore", message=".*uvicorn\\.workers.*", category=DeprecationWarning)

from uvicorn.workers import UvicornWorker  # noqa: E402

logger = logging.getLogger("gunicorn.error")


class ForgeUvicornWorker(UvicornWorker):
    """ASGI Uvicorn worker preserving proxy-header, WebSocket, and lifespan parity."""

    CONFIG_KWARGS: dict[str, Any] = {
        "loop": "auto",
        "http": "auto",
        "ws": "auto",
        "lifespan": "on",
        "proxy_headers": True,
        "access_log": True,
    }


bind = os.getenv("GUNICORN_BIND", "127.0.0.1:8000")
workers = max(1, int(os.getenv("UVICORN_WORKERS", "4")))
worker_class = "gunicorn_conf.ForgeUvicornWorker"
preload_app = True
forwarded_allow_ips = os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1")
timeout = int(os.getenv("GUNICORN_TIMEOUT", "120"))
graceful_timeout = 30
keepalive = 5
accesslog = "-"
errorlog = "-"
loglevel = os.getenv("LOG_LEVEL", "info").lower()


def prepare_master_for_fork() -> dict[str, int]:
    """Dispose pre-fork handles and freeze preloaded objects for Copy-on-Write sharing."""
    try:
        from database import engine

        engine.dispose()
    except Exception as exc:
        logger.warning("Pre-fork engine.dispose() skipped: %s", exc)

    try:
        from core.cache import cache

        cache.reset_for_fork()
    except Exception as exc:
        logger.warning("Pre-fork cache reset skipped: %s", exc)

    gc.collect(2)
    gc.collect(1)
    gc.collect(0)
    gc.freeze()
    gc.set_threshold(2000, 20, 20)
    frozen = gc.get_freeze_count()
    logger.info("Pre-fork CoW heap frozen: %d permanent objects", frozen)
    return {"frozen_objects": frozen}


def reset_worker_after_fork() -> None:
    """Discard inherited parent pool state in a freshly forked worker process."""
    try:
        from database import engine

        engine.dispose(close=False)
    except Exception as exc:
        logger.warning("Post-fork engine.dispose(close=False) failed: %s", exc)

    try:
        from core.cache import cache

        cache.reset_for_fork()
    except Exception as exc:
        logger.warning("Post-fork cache reset failed: %s", exc)

    relay_mod = sys.modules.get("services.ws_worker_relay")
    if relay_mod is not None:
        relay_mod._worker_pid = None  # type: ignore[attr-defined]
        relay_mod._worker_id = None  # type: ignore[attr-defined]
        relay_mod._async_redis_pid = None  # type: ignore[attr-defined]
        relay_mod._async_redis_client = None  # type: ignore[attr-defined]

    reach_mod = sys.modules.get("services.reachability.registry")
    if reach_mod is not None and hasattr(reach_mod, "registry"):
        reach_mod.registry.reset_for_fork()

    k8s_base_mod = sys.modules.get("services.kubernetes._base")
    if k8s_base_mod is not None and hasattr(k8s_base_mod, "KubernetesServiceBase"):
        k8s_base_mod.KubernetesServiceBase.clear_api_client_cache()

    try:
        from core.logging_config import install_uvicorn_token_scrub_filter

        install_uvicorn_token_scrub_filter()
    except Exception:
        pass


def when_ready(server: Any) -> None:  # noqa: ARG001
    prepare_master_for_fork()


def post_fork(server: Any, worker: Any) -> None:  # noqa: ARG001
    reset_worker_after_fork()
