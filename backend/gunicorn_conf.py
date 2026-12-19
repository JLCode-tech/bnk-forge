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


def _preload_worker_runtime_graph() -> None:
    """Eagerly import deferred lifespan/health modules and compile ORM mappers before fork().

    Without pre-fork ``configure_mappers()`` and middleware compilation, the first
    SQLAlchemy query and HTTP request inside each forked worker mutate ~60 ORM
    model classes and Starlette middleware stacks, triggering ~70 MiB of private
    Copy-on-Write page faults per worker (~280 MiB total across 4 workers).
    """
    import importlib

    import sqlalchemy.orm as sa_orm

    for mod_name in (
        "startup_steps",
        "routes.operators.fleet",
        "services.ai_gateway_governance_service",
        "services.bnk.fetch",
        "services.crd_discovery_service",
        "services.kubernetes_service",
        "services.llm_observability_service",
        "services.operator_registry",
        "services.reachability.probes.cluster",
        "services.reachability.probes.ssh",
        "services.ssh_tunnel_manager",
        "services.system_service",
        "services.websocket_service",
        "services.ws_worker_relay",
    ):
        try:
            importlib.import_module(mod_name)
        except Exception as exc:
            logger.debug("Pre-fork optional import skipped (%s): %s", mod_name, exc)

    try:
        import models  # noqa: F401

        sa_orm.configure_mappers()
    except Exception as exc:
        logger.warning("Pre-fork configure_mappers() skipped: %s", exc)

    main_mod = sys.modules.get("main")
    if main_mod is not None and hasattr(main_mod, "app"):
        app_obj = main_mod.app
        if getattr(app_obj, "middleware_stack", None) is None:
            try:
                app_obj.middleware_stack = app_obj.build_middleware_stack()
            except Exception as exc:
                logger.debug("Pre-fork build_middleware_stack() skipped: %s", exc)


def prepare_master_for_fork() -> dict[str, int]:
    """Dispose pre-fork handles and freeze preloaded objects for Copy-on-Write sharing."""
    _preload_worker_runtime_graph()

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
