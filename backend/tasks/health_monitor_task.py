"""
Health monitoring Celery task.

Periodically checks BNK cluster health and fires alerts when status changes.
Runs every 60 seconds via Celery beat.

Architecture:
  - Fetches health for each cluster with an active project
  - Compares current health against last known state (stored in Redis)
  - If severity changed (e.g., healthy → critical), fires alert via alert_service
  - Stores current health state in Redis for next comparison
"""
import json
import logging
from datetime import UTC, datetime
from typing import Any

from celery_app import celery_app
from database import get_db_context
from models.enums import HealthSeverity

logger = logging.getLogger(__name__)

# Redis key prefix for health state caching
HEALTH_STATE_PREFIX = "health_state:"


def _get_redis():
    """Get Redis client from celery app."""
    try:
        from redis import Redis

        from core.config import settings
        redis_url = getattr(settings, 'REDIS_URL', 'redis://redis:6379/0')
        return Redis.from_url(redis_url, decode_responses=True)
    except Exception as e:
        logger.warning(f"Could not connect to Redis for health state: {e}")
        return None


def _get_cluster_health(cluster_id: int, db=None) -> dict[str, Any] | None:
    """
    Fetch current BNK health for a cluster using bounded shared Kubernetes ApiClient.
    Releases DB session before performing any remote Kubernetes API probes.
    """
    try:
        from kubernetes import client as k8s_client

        from models import KubernetesCluster
        from services.kubernetes._base import DEFAULT_K8S_TIMEOUT
        from services.kubernetes_service import KubernetesService

        def _load_client(session):
            row = session.query(KubernetesCluster).filter(
                KubernetesCluster.id == cluster_id
            ).first()
            if not row or not row.kubeconfig_encrypted:
                return None, None
            svc = KubernetesService(session)
            return row.name, svc.load_kubeconfig(row)

        if db is not None:
            cluster_name, api_client = _load_client(db)
        else:
            with get_db_context() as session:
                cluster_name, api_client = _load_client(session)

        if not cluster_name or api_client is None:
            return None

        core_v1 = k8s_client.CoreV1Api(api_client)
        custom_api = k8s_client.CustomObjectsApi(api_client)
        try:
            core_v1.list_namespace(limit=1, _request_timeout=DEFAULT_K8S_TIMEOUT)
        except Exception:
            logger.debug(
                f"Skipping health check for unreachable cluster {cluster_name} (id={cluster_id})"
            )
            return None

        health: dict[str, Any] = {
            "cluster_id": cluster_id,
            "cluster_name": cluster_name,
            "timestamp": datetime.now(UTC).isoformat(),
            "components": {},
        }

        # Check FLO operator
        try:
            pods = (
                core_v1.list_namespaced_pod(
                    namespace="f5-operator",
                    label_selector="app.kubernetes.io/name=f5-lifecycle-operator",
                    _request_timeout=DEFAULT_K8S_TIMEOUT,
                ).items
                or []
            )
            running = sum(1 for p in pods if getattr(p.status, "phase", None) == "Running")
            health["components"]["flo"] = {
                "total": len(pods),
                "running": running,
                "severity": HealthSeverity.HEALTHY if running > 0 else HealthSeverity.UNHEALTHY,
            }
        except Exception:
            health["components"]["flo"] = {"total": 0, "running": 0, "severity": HealthSeverity.UNKNOWN}

        # Check TMM pods
        try:
            pods = (
                core_v1.list_pod_for_all_namespaces(
                    label_selector="app=f5-tmm",
                    _request_timeout=DEFAULT_K8S_TIMEOUT,
                ).items
                or []
            )
            running = sum(1 for p in pods if getattr(p.status, "phase", None) == "Running")
            total = len(pods)
            if total == 0:
                sev = HealthSeverity.UNKNOWN
            elif running == total:
                sev = HealthSeverity.HEALTHY
            elif running > 0:
                sev = HealthSeverity.DEGRADED
            else:
                sev = HealthSeverity.UNHEALTHY
            health["components"]["tmm"] = {
                "total": total,
                "running": running,
                "severity": sev,
            }
        except Exception:
            health["components"]["tmm"] = {"total": 0, "running": 0, "severity": HealthSeverity.UNKNOWN}

        # Check Gateways
        try:
            gw_resp = custom_api.list_cluster_custom_object(
                group="gateway.networking.k8s.io",
                version="v1",
                plural="gateways",
                _request_timeout=DEFAULT_K8S_TIMEOUT,
            )
            gateways = gw_resp.get("items", []) if isinstance(gw_resp, dict) else []
            programmed = sum(
                1
                for g in gateways
                if any(
                    c.get("type") == "Programmed" and c.get("status") == "True"
                    for c in ((g.get("status") or {}).get("conditions") or [])
                )
            )
            total = len(gateways)
            if total == 0:
                sev = HealthSeverity.UNKNOWN
            elif programmed == total:
                sev = HealthSeverity.HEALTHY
            elif programmed > 0:
                sev = HealthSeverity.DEGRADED
            else:
                sev = HealthSeverity.UNHEALTHY
            health["components"]["gateways"] = {
                "total": total,
                "programmed": programmed,
                "severity": sev,
            }
        except Exception:
            health["components"]["gateways"] = {"total": 0, "programmed": 0, "severity": HealthSeverity.UNKNOWN}

        # Overall severity — worst component wins
        severities = [c["severity"] for c in health["components"].values()]
        if HealthSeverity.UNHEALTHY in severities:
            health["overall_severity"] = HealthSeverity.UNHEALTHY
        elif HealthSeverity.DEGRADED in severities:
            health["overall_severity"] = HealthSeverity.DEGRADED
        elif all(s == HealthSeverity.UNKNOWN for s in severities):
            health["overall_severity"] = HealthSeverity.UNKNOWN
        else:
            health["overall_severity"] = HealthSeverity.HEALTHY

        return health

    except Exception as e:
        logger.error(f"Failed to get health for cluster {cluster_id}: {e}")
        return None


@celery_app.task(name="tasks.health_monitor_task.check_cluster_health")
def check_cluster_health():
    """
    Periodic task: check health of all clusters with active projects.
    Fires alerts when health severity changes.
    """
    from types import SimpleNamespace

    redis = _get_redis()

    try:
        from sqlalchemy import or_

        from models import KubernetesCluster, Project

        with get_db_context() as db:
            rows = db.query(KubernetesCluster).outerjoin(
                Project, KubernetesCluster.project_id == Project.id
            ).filter(
                or_(
                    KubernetesCluster.kubeconfig_encrypted.isnot(None),
                    Project.module_count > 0,
                    Project.deployed_count > 0,
                )
            ).all()
            clusters = [
                SimpleNamespace(id=c.id, name=c.name, project_id=c.project_id)
                for c in rows
            ]

        if not clusters:
            return {"checked": 0, "alerts_fired": 0}

        alerts_fired = 0

        for cluster in clusters:
            try:
                current_health = _get_cluster_health(cluster.id)
                if not current_health:
                    continue

                current_severity = current_health.get("overall_severity", "unknown")

                # Get previous health from Redis
                previous_severity = None
                if redis:
                    cache_key = f"{HEALTH_STATE_PREFIX}{cluster.id}"
                    previous_state = redis.get(cache_key)
                    if previous_state:
                        try:
                            prev = json.loads(previous_state)
                            previous_severity = prev.get("overall_severity")
                        except json.JSONDecodeError:
                            pass

                    redis.setex(
                        cache_key,
                        3600,
                        json.dumps(current_health),
                    )

                if previous_severity and current_severity != previous_severity:
                    with get_db_context() as alert_db:
                        _fire_health_alert(
                            alert_db, cluster, current_health, current_severity, previous_severity
                        )
                        alert_db.commit()
                    alerts_fired += 1
                elif previous_severity is None and current_severity == HealthSeverity.UNHEALTHY:
                    with get_db_context() as alert_db:
                        _fire_health_alert(
                            alert_db, cluster, current_health, current_severity, "unknown"
                        )
                        alert_db.commit()
                    alerts_fired += 1

            except Exception as e:
                logger.error(f"Health check failed for cluster {cluster.id} ({cluster.name}): {e}")

        return {"checked": len(clusters), "alerts_fired": alerts_fired}

    except Exception as e:
        logger.error(f"Health monitor task failed: {e}")
        return {"error": str(e)}


def _fire_health_alert(
    db,
    cluster,
    health: dict[str, Any],
    current_severity: str,
    previous_severity: str,
):
    """Fire an alert for a health severity change."""
    from services.alert_service import fire_alert

    # Map HealthSeverity members to alert notification severity strings
    severity_map = {
        HealthSeverity.UNHEALTHY: "critical",
        HealthSeverity.DEGRADED: "warning",
        HealthSeverity.HEALTHY: "info",
        HealthSeverity.UNKNOWN: "warning",
    }

    # Build component details for the alert
    components_detail = []
    for name, comp in health.get("components", {}).items():
        if comp.get("severity") in (HealthSeverity.UNHEALTHY, HealthSeverity.DEGRADED):
            components_detail.append(f"{name}: {comp.get('running', '?')}/{comp.get('total', '?')}")

    message = f"Cluster '{cluster.name}' health changed: {previous_severity} -> {current_severity}"
    if components_detail:
        message += f"\nAffected: {', '.join(components_detail)}"

    fire_alert(
        db=db,
        event_type="health_change",
        severity=severity_map.get(current_severity, "warning"),
        title=f"Health {current_severity.upper()}: {cluster.name}",
        message=message,
        project_id=cluster.project_id,
        cluster_id=cluster.id,
        extra={
            "cluster_name": cluster.name,
            "previous_severity": previous_severity,
            "current_severity": current_severity,
            "components": health.get("components", {}),
        },
    )
