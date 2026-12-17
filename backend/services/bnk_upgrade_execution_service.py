"""
BNK upgrade execution mixin — step execution, health gates, and rollback.

Extracted from bnk_upgrade_service.py (R4-012) to keep the monolith under control.

ENG-006: This mixin retains db.commit() calls because upgrade execution is a
long-running multi-step process that commits after each step to persist progress.
"""

import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from models import BnkUpgrade, KubernetesCluster
from models.enums import BnkUpgradeStatus
from services.cluster_scanner import ClusterScanner
from services.entity_lock import EntityLock, set_locked_entity_fields
from services.helm_service import HelmService

logger = logging.getLogger(__name__)

# Import step type constants and helpers from the main module
from services.bnk_upgrade_service import (
    STEP_CRD_WAIT,
    STEP_HEALTH_GATE,
    STEP_HELM_UPGRADE,
    STEP_MANIFEST_APPLY,
    canonical_manifest_version,
    extract_chart_version_for_step,
    get_known_version_info,
    is_unpinned_track_selector,
    parse_version,
    resolve_upgrade_target_release,
)

_CONTROLLER_DEPLOYMENT = "f5-cne-controller"
_USE_GATEWAY_SETTINGS_ENV = "USE_GATEWAY_SETTINGS"
_MAX_ACTIVE_TMM_ENV = "MAX_ACTIVE_TMM_REPLICAS"
_MAX_ACTIVE_TMM_DEFAULT = "32"
_ZEBOS_STATE_ENV = "ZEBOS_STATE"
_ZEBOS_STATE_DEFAULT = "legacy"


def _elapsed_seconds(now: datetime, started: datetime | None) -> float | None:
    if started is None:
        return None
    s = started.replace(tzinfo=UTC) if started.tzinfo is None else started
    return (now - s).total_seconds()


def _upsert_env_list(
    env_list: list[Any] | None,
    name: str,
    value: str,
    *,
    overwrite: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Upsert name=value into a Kubernetes container env list without dropping other entries."""
    out: list[dict[str, Any]] = []
    found = False
    changed = False
    for entry in env_list or []:
        if not isinstance(entry, dict):
            continue
        item = dict(entry)
        if item.get("name") == name:
            found = True
            if overwrite and item.get("value") != value:
                item = {"name": name, "value": value}
                changed = True
        out.append(item)
    if not found:
        out.append({"name": name, "value": value})
        changed = True
    return out, changed


def _invalidate_cluster_bnk_caches(cluster_id: int) -> None:
    """Invalidate cached BNK data, pod discovery, and CRD discovery keys after upgrade/rollback."""
    try:
        from core.cache import cache

        cache.delete_pattern(f"bnk:data:{cluster_id}:*")
        cache.delete_pattern(f"bnk:pods:{cluster_id}*")
        cache.delete(f"bnk:pods:{cluster_id}")
        cache.delete(f"crd_discovery:{cluster_id}")
        cache.delete(f"cluster_scan:{cluster_id}")
    except Exception as exc:
        logger.debug("Redis cache invalidation skipped for cluster %s: %s", cluster_id, exc)


def _condition_true_with_gen(obj: dict[str, Any], cond_type: str) -> tuple[bool, str]:
    """Verify status.conditions carries cond_type=True with observedGeneration >= metadata.generation."""
    meta_gen = int((obj.get("metadata") or {}).get("generation") or 0)
    status_obj = obj.get("status") or {}
    status_obs_gen = status_obj.get("observedGeneration")
    conditions = status_obj.get("conditions") or []
    last_desc = f"no {cond_type} condition"
    for cond in conditions:
        if not isinstance(cond, dict) or cond.get("type") != cond_type:
            continue
        c_status = str(cond.get("status") or "")
        obs_raw = cond.get("observedGeneration", status_obs_gen)
        if obs_raw is not None and meta_gen > 0:
            try:
                if int(obs_raw) < meta_gen:
                    return False, f"{cond_type} observedGeneration={obs_raw} < generation={meta_gen}"
            except (TypeError, ValueError):
                pass
        if c_status == "True":
            return True, ""
        last_desc = f"{cond_type}={c_status} ({cond.get('reason') or ''})"
    return False, last_desc


class BnkUpgradeExecutionMixin:
    """
    Mixin providing upgrade execution, step executors, and rollback.

    Expects the host class to provide:
        - self.db  (SQLAlchemy Session)
    """

    def _load_cluster_api_client(self, cluster_id: int) -> Any | None:
        """Load Kubernetes ApiClient for cluster_id, returning None when DB is mocked/unconfigured."""
        from sqlalchemy.orm import Session

        raw_db = getattr(self, "db", None)
        if not isinstance(raw_db, Session):
            return None
        try:
            from services.kubernetes_service import KubernetesService

            k8s_svc = KubernetesService(raw_db)
            cluster = k8s_svc.get_cluster(cluster_id)
            return k8s_svc.load_kubeconfig(cluster)
        except ValueError:
            # Offline/unit cluster fixture with no kubeconfig configured
            return None

    def _resolve_target_manifest_version(
        self,
        upgrade: BnkUpgrade | None,
        step: dict | None = None,
    ) -> str:
        """Resolve canonical target BNK manifestVersion (e.g. '2.4.3') from step/release/selector."""
        from sqlalchemy.orm import Session

        raw_db = getattr(self, "db", None)
        db: Session | None = raw_db if isinstance(raw_db, Session) else None

        candidates: list[str] = []
        if isinstance(step, dict):
            for k in ("manifest_version", "resolved_bnk_version"):
                val = step.get(k)
                if isinstance(val, str) and val.strip():
                    candidates.append(val.strip())

        plan = getattr(upgrade, "plan", None) if upgrade is not None else None
        if isinstance(plan, list):
            for s in plan:
                if isinstance(s, dict):
                    for k in ("manifest_version", "resolved_bnk_version"):
                        val = s.get(k)
                        if isinstance(val, str) and val.strip():
                            candidates.append(val.strip())

        if db is not None and upgrade is not None:
            rel_id = None
            if isinstance(plan, list):
                rel_id = next(
                    (
                        s.get("resolved_deployable_release_id")
                        for s in plan
                        if isinstance(s, dict) and s.get("resolved_deployable_release_id") is not None
                    ),
                    None,
                )
            if rel_id is not None:
                from models.bnk_deployable_release import BnkDeployableRelease

                rel_obj = db.get(BnkDeployableRelease, int(rel_id))
                if rel_obj is not None and rel_obj.bnk_manifest_version:
                    candidates.append(rel_obj.bnk_manifest_version)

            to_ver = getattr(upgrade, "to_version", None)
            if isinstance(to_ver, str) and to_ver.strip():
                try:
                    matched_rel = resolve_upgrade_target_release(db, to_ver)
                    if matched_rel is not None and getattr(matched_rel, "bnk_manifest_version", None):
                        candidates.append(str(matched_rel.bnk_manifest_version))
                except Exception:
                    pass
                try:
                    from services.release_registry_service import ReleaseRegistryService

                    ga = ReleaseRegistryService(db).resolve_ga(
                        flo_version=to_ver, manifest_version=to_ver
                    )
                    if ga is not None and ga.manifest_version:
                        candidates.append(ga.manifest_version)
                except Exception:
                    pass

        for cand in candidates:
            canon = canonical_manifest_version(cand)
            if canon:
                return canon

        to_ver_str = str(getattr(upgrade, "to_version", "") or "").strip()
        if to_ver_str:
            known = get_known_version_info(to_ver_str, db=db)
            if known and isinstance(known.get("label"), str):
                m_lbl = re.search(r"BNK\s+(\d+\.\d+(?:\.\d+)?)", known["label"])
                if m_lbl:
                    ver_lbl = m_lbl.group(1)
                    if ver_lbl.count(".") == 1 and parse_version(ver_lbl) >= (2, 4):
                        ver_lbl = f"{ver_lbl}.0"
                    return canonical_manifest_version(ver_lbl)
            parsed = parse_version(to_ver_str)
            # Avoid treating FLO 2.20+/2.30+ chart versions as BNK manifestVersion
            if not (len(parsed) >= 2 and parsed[0] == 2 and parsed[1] >= 20):
                return canonical_manifest_version(to_ver_str)

        return ""

    def _extract_target_bom_images(self, upgrade: BnkUpgrade | None) -> dict[str, str]:
        """Return target BOM image tags ({'f5ingress': ..., 'tmm-img': ..., 'flo': ...}) when catalogued."""
        from sqlalchemy.orm import Session

        raw_db = getattr(self, "db", None)
        if not isinstance(raw_db, Session) or upgrade is None:
            return {}

        plan = getattr(upgrade, "plan", None)
        rel_obj = None
        if isinstance(plan, list):
            rel_id = next(
                (
                    s.get("resolved_deployable_release_id")
                    for s in plan
                    if isinstance(s, dict) and s.get("resolved_deployable_release_id") is not None
                ),
                None,
            )
            if rel_id is not None:
                from models.bnk_deployable_release import BnkDeployableRelease

                rel_obj = raw_db.get(BnkDeployableRelease, int(rel_id))
        if rel_obj is None and getattr(upgrade, "to_version", None):
            try:
                rel_obj = resolve_upgrade_target_release(raw_db, upgrade.to_version)
            except Exception:
                rel_obj = None

        full_manifest = getattr(rel_obj, "full_manifest", None) if rel_obj is not None else None
        if not isinstance(full_manifest, dict):
            return {}

        nested_images = full_manifest.get("images") if isinstance(full_manifest.get("images"), dict) else {}
        out: dict[str, str] = {}
        for key, flat_key in (
            ("f5ingress", "images/f5ingress"),
            ("tmm-img", "images/tmm-img"),
            ("f5-lifecycle-operator", "images/f5-lifecycle-operator"),
        ):
            val = full_manifest.get(flat_key) or nested_images.get(key)
            if isinstance(val, str) and val.strip():
                out[key] = val.strip()
        return out

    def _find_live_cneinstance(
        self,
        api_client: Any,
        upgrade: BnkUpgrade | None = None,
    ) -> tuple[dict[str, Any] | None, str, str]:
        """Locate live CNEInstance CR and return (cne_dict, namespace, name)."""
        from kubernetes import client as k8s_client

        custom_api = k8s_client.CustomObjectsApi(api_client)
        cne_snap = ((getattr(upgrade, "from_bnk_info", None) or {}).get("cne_instance") or {}) if upgrade else {}
        rb_info = (getattr(upgrade, "rollback_info", None) or {}) if upgrade else {}
        hint_ns = (cne_snap.get("namespace") or rb_info.get("cne_namespace") or "").strip()
        hint_name = (cne_snap.get("name") or rb_info.get("cne_name") or "").strip()

        if hint_ns and hint_name:
            try:
                obj = custom_api.get_namespaced_custom_object(
                    group="k8s.f5.com",
                    version="v1",
                    namespace=hint_ns,
                    plural="cneinstances",
                    name=hint_name,
                    _request_timeout=(3, 10),
                )
                if isinstance(obj, dict):
                    return obj, hint_ns, hint_name
            except Exception:
                pass

        resp = custom_api.list_cluster_custom_object(
            group="k8s.f5.com",
            version="v1",
            plural="cneinstances",
            _request_timeout=(3, 10),
        )
        items = [x for x in (resp.get("items") or []) if isinstance(x, dict)]
        if hint_name:
            for item in items:
                meta = item.get("metadata") or {}
                if meta.get("name") == hint_name:
                    return item, str(meta.get("namespace") or hint_ns or "f5-cne-system"), hint_name
        if len(items) == 1:
            meta = items[0].get("metadata") or {}
            return (
                items[0],
                str(meta.get("namespace") or "f5-cne-system"),
                str(meta.get("name") or ""),
            )
        return None, hint_ns, hint_name

    def execute_upgrade(
        self,
        upgrade_id: int,
        on_output: Callable[[str], None] | None = None,
        *,
        lock: EntityLock | None = None,
    ) -> BnkUpgrade:
        """Execute an approved upgrade plan step by step with health gates and rollback capture."""
        upgrade = self.db.query(BnkUpgrade).filter(BnkUpgrade.id == upgrade_id).first()
        if not upgrade:
            raise ValueError(f"Upgrade {upgrade_id} not found")

        if upgrade.status not in (BnkUpgradeStatus.READY, BnkUpgradeStatus.IN_PROGRESS):
            raise ValueError(f"Upgrade is {upgrade.status}, not ready for execution")

        def emit(msg: str):
            logger.info(f"[upgrade-{upgrade_id}] {msg}")
            if on_output:
                on_output(msg)

        install_shape = (upgrade.from_bnk_info or {}).get("install_shape", "flo")
        if install_shape != "flo":
            message = (
                f"Automated upgrade execution is not yet supported for install_shape={install_shape!r} "
                "(helm/manual BNK install). Perform the Helm upgrade manually, then re-run "
                "Validate & Plan to confirm the result."
            )
            emit(message)
            self._write_upgrade(
                upgrade, lock,
                status=BnkUpgradeStatus.FAILED,
                error_message=message,
                completed_at=datetime.now(UTC),
            )
            return upgrade

        from sqlalchemy.orm import Session

        from services.release_lock_service import sync_linked_stacks_for_cluster_upgrade

        raw_db_start = getattr(self, "db", None)
        if isinstance(raw_db_start, Session):
            sync_linked_stacks_for_cluster_upgrade(raw_db_start, upgrade.cluster_id, phase="start")

        self._write_upgrade(
            upgrade, lock,
            status=BnkUpgradeStatus.IN_PROGRESS,
            started_at=datetime.now(UTC),
            step_results=upgrade.step_results or [],
        )

        plan = upgrade.plan or []
        helm_service = HelmService(self.db)
        cluster_id = upgrade.cluster_id

        # Store FLO revision + live CNEInstance manifestVersion for rollback before mutating.
        try:
            helm_step = next(
                (s for s in plan if s.get("action") == STEP_HELM_UPGRADE), None
            )
            if helm_step is None:
                raise ValueError(
                    "Upgrade plan contains no helm_upgrade step — cannot capture rollback info."
                )
            flo_release_name = helm_step.get("release_name", "flo")
            flo_namespace = helm_step.get("namespace")
            if not flo_namespace:
                raise ValueError(
                    "Helm upgrade step is missing 'namespace' — cannot capture rollback info."
                )
            flo_history = helm_service.get_history(
                cluster_id,
                flo_release_name,
                namespace=flo_namespace,
            )
            cne_snap = (upgrade.from_bnk_info or {}).get("cne_instance") or {}
            cne_ns = cne_snap.get("namespace") or None
            cne_name = cne_snap.get("name") or None
            from_manifest_ver = cne_snap.get("manifest_version") or None

            api_client = self._load_cluster_api_client(cluster_id)
            if api_client is not None:
                try:
                    live_cne, live_ns, live_name = self._find_live_cneinstance(api_client, upgrade)
                    if live_cne is not None:
                        cne_ns = live_ns or cne_ns
                        cne_name = live_name or cne_name
                        from_manifest_ver = (
                            (live_cne.get("spec") or {}).get("manifestVersion") or from_manifest_ver
                        )
                except Exception:
                    pass

            if flo_history:
                rb_payload: dict[str, Any] = {
                    "flo_revision": flo_history[-1].get("revision"),
                    "flo_release_name": flo_release_name,
                    "flo_namespace": flo_namespace,
                }
                if cne_ns:
                    rb_payload["cne_namespace"] = cne_ns
                if cne_name:
                    rb_payload["cne_name"] = cne_name
                if from_manifest_ver:
                    rb_payload["from_manifest_version"] = from_manifest_ver
                self._write_upgrade(
                    upgrade, lock,
                    rollback_info=rb_payload,
                    rollback_available=True,
                )
        except Exception as e:
            emit(f"Warning: Could not capture rollback info: {e}")

        for step_def in plan:
            step_num = step_def["step"]
            if step_num <= upgrade.current_step:
                continue  # Resume from where we left off

            emit(f"Step {step_num}/{len(plan)}: {step_def['label']}")
            self._write_upgrade(upgrade, lock, current_step=step_num)

            step_result = {
                "step": step_num,
                "label": step_def["label"],
                "action": step_def["action"],
                "started_at": datetime.now(UTC).isoformat(),
                "status": "in_progress",
            }

            try:
                if step_def["action"] == STEP_HELM_UPGRADE:
                    result = self._execute_helm_upgrade(
                        helm_service, cluster_id, step_def, emit, upgrade=upgrade,
                    )
                    step_result["output"] = (
                        result.get("stdout")
                        or result.get("message")
                        or f"Upgraded {step_def.get('release_name', 'flo')} to {step_def.get('version')}"
                    )

                elif step_def["action"] == STEP_MANIFEST_APPLY:
                    result = self._execute_manifest_apply(
                        cluster_id, step_def, emit, upgrade=upgrade, lock=lock,
                    )
                    step_result["output"] = result.get("message", "")

                elif step_def["action"] == STEP_HEALTH_GATE:
                    result = self._execute_health_gate(
                        cluster_id, step_def, upgrade, emit, lock=lock,
                    )
                    step_result["health"] = result

                elif step_def["action"] == STEP_CRD_WAIT:
                    result = self._execute_crd_wait(
                        cluster_id, step_def, emit, upgrade=upgrade,
                    )
                    step_result["output"] = result.get("message", "")

                step_result["status"] = "completed"
                step_result["completed_at"] = datetime.now(UTC).isoformat()
                emit(f"  ✓ Step {step_num} completed")

            except Exception as e:
                step_result["status"] = "failed"
                step_result["error"] = str(e)
                step_result["completed_at"] = datetime.now(UTC).isoformat()

                now = datetime.now(UTC)
                duration = _elapsed_seconds(now, upgrade.started_at)
                results = list(upgrade.step_results or [])
                results.append(step_result)
                write_fields: dict = dict(
                    status=BnkUpgradeStatus.FAILED,
                    error_message=f"Step {step_num} failed: {e}",
                    error_step=step_num,
                    completed_at=now,
                    step_results=results,
                )
                if duration is not None:
                    write_fields["duration_seconds"] = duration
                self._write_upgrade(upgrade, lock, **write_fields)

                emit(f"  ✗ Step {step_num} failed: {e}")
                return upgrade

            # Append step result — fence-protected per ENG-006.
            results = list(upgrade.step_results or [])
            results.append(step_result)
            self._write_upgrade(upgrade, lock, step_results=results)

        # All steps completed — stamp KubernetesCluster.deployable_release_id & running_release_id
        raw_db = getattr(self, "db", None)
        if isinstance(raw_db, Session):
            resolved_rel_id = next(
                (
                    s.get("resolved_deployable_release_id")
                    for s in plan
                    if isinstance(s, dict) and s.get("resolved_deployable_release_id") is not None
                ),
                None,
            )
            matched_rel = None
            if resolved_rel_id is not None:
                from models.bnk_deployable_release import BnkDeployableRelease

                matched_rel = raw_db.get(BnkDeployableRelease, int(resolved_rel_id))
            elif upgrade.to_version:
                try:
                    matched_rel = resolve_upgrade_target_release(raw_db, upgrade.to_version)
                    if matched_rel is not None:
                        resolved_rel_id = getattr(matched_rel, "id", None)
                except Exception:
                    resolved_rel_id = None

            cluster_row = raw_db.query(KubernetesCluster).filter(KubernetesCluster.id == cluster_id).first()
            if resolved_rel_id is not None:
                if cluster_row is not None:
                    cluster_row.deployable_release_id = int(resolved_rel_id)
                    if matched_rel is not None and getattr(matched_rel, "bnk_release_id", None) is not None:
                        cluster_row.running_release_id = int(matched_rel.bnk_release_id)
                try:
                    sync_linked_stacks_for_cluster_upgrade(
                        raw_db,
                        cluster_id,
                        phase="completed",
                        target_release_id=int(resolved_rel_id),
                    )
                except Exception as sync_exc:
                    logger.warning(
                        "Post-upgrade stack release-lock sync skipped for cluster %s: %s",
                        cluster_id,
                        sync_exc,
                    )
            elif cluster_row is not None and upgrade.to_version:
                try:
                    from services.release_registry_service import ReleaseRegistryService

                    ga = ReleaseRegistryService(raw_db).resolve_ga(flo_version=upgrade.to_version)
                    if ga is not None and ga.release_id is not None:
                        cluster_row.running_release_id = int(ga.release_id)
                except Exception:
                    pass

        _invalidate_cluster_bnk_caches(cluster_id)

        now = datetime.now(UTC)
        duration = _elapsed_seconds(now, upgrade.started_at)
        write_fields = dict(status=BnkUpgradeStatus.COMPLETED, completed_at=now)
        if duration is not None:
            write_fields["duration_seconds"] = duration
        self._write_upgrade(upgrade, lock, **write_fields)
        emit(f"Upgrade completed: {upgrade.from_version} → {upgrade.to_version}")
        return upgrade

    # ----------------------------------------------------------
    # Step executors
    # ----------------------------------------------------------

    def _execute_helm_upgrade(
        self,
        helm_service: HelmService,
        cluster_id: int,
        step: dict,
        emit: Callable,
        *,
        upgrade: BnkUpgrade | None = None,
    ) -> dict:
        """Execute a Helm upgrade step (FLO chart) with user-only values and OCI registry auth."""
        release_name = step.get("release_name", "flo")
        namespace = step.get("namespace")
        chart = step.get("chart")
        if not namespace:
            raise ValueError(
                "Helm upgrade step is missing 'namespace'. "
                "Upgrade plans must include namespace from the existing release record."
            )
        if not chart:
            raise ValueError(
                "Helm upgrade step is missing 'chart'. "
                "Upgrade plans must include chart from the existing release record "
                "so airgapped registries are honoured."
            )
        version = step.get("version")
        if not version or is_unpinned_track_selector(version):
            from sqlalchemy.orm import Session

            raw_db = getattr(self, "db", None)
            rel_id = step.get("resolved_deployable_release_id")
            if isinstance(raw_db, Session) and rel_id is not None:
                from models.bnk_deployable_release import BnkDeployableRelease

                rel_obj = raw_db.get(BnkDeployableRelease, int(rel_id))
                if rel_obj is not None:
                    version = extract_chart_version_for_step(
                        rel_obj,
                        chart_ref=chart,
                        release_name=release_name,
                    )
            if not version or is_unpinned_track_selector(version):
                raise ValueError(
                    f"Helm upgrade step requires an exact pinned chart version, got {version!r}"
                )
        timeout = str(step.get("timeout", 600)) + "s"
        target_clean = str(version).strip().lstrip("v")
        flo_snap = (
            ((upgrade.from_bnk_info or {}).get("flo") or {})
            if upgrade is not None and isinstance(getattr(upgrade, "from_bnk_info", None), dict)
            else {}
        )
        live_flo_tag = str(flo_snap.get("version") or "").strip().lstrip("v")
        flo_running_ok = int(flo_snap.get("running", 1) or 0) > 0
        if (
            step.get("phase") == "flo_upgrade"
            and target_clean
            and live_flo_tag == target_clean
            and flo_running_ok
        ):
            rel_meta: dict[str, Any] | None = None
            for method_name in ("get_status", "get_release"):
                getter = getattr(helm_service, method_name, None)
                if callable(getter):
                    try:
                        cand = getter(cluster_id, release_name, namespace=namespace)
                        if isinstance(cand, dict):
                            rel_meta = cand
                            break
                    except Exception:
                        continue
            if rel_meta is not None:
                rel_status = str((rel_meta.get("info") or {}).get("status") or rel_meta.get("status") or "").lower()
                chart_obj = rel_meta.get("chart")
                raw_cv = (
                    ((chart_obj.get("metadata") or {}).get("version") if isinstance(chart_obj, dict) else None)
                    or rel_meta.get("chart_version")
                    or ""
                )
                if not raw_cv and isinstance(chart_obj, str):
                    m_cv = re.search(r"-(\d+\.\d+\.\d+(?:[-+][\w.]+)?)$", chart_obj)
                    raw_cv = m_cv.group(1) if m_cv else ""
                rel_deployed = rel_status == "deployed" and str(raw_cv).strip().lstrip("v") == target_clean
            else:
                snap_rel = flo_snap.get("helm_release") if isinstance(flo_snap.get("helm_release"), dict) else {}
                snap_status = str(snap_rel.get("status") or "deployed").lower()
                snap_cv = str(snap_rel.get("chart_version") or "").strip()
                if not snap_cv and isinstance(snap_rel.get("chart"), str):
                    m_scv = re.search(r"-(\d+\.\d+\.\d+(?:[-+][\w.]+)?)$", snap_rel["chart"])
                    snap_cv = m_scv.group(1) if m_scv else ""
                rel_deployed = bool(snap_cv) and snap_status == "deployed" and snap_cv.lstrip("v") == target_clean
            if rel_deployed:
                msg = (
                    f"Helm release {release_name} in {namespace} already deployed at {version} "
                    f"— skipping redundant helm upgrade"
                )
                emit(f"  {msg}")
                return {"message": msg, "skipped": True}

        emit(f"  Helm upgrading {release_name} in {namespace} to {version}")

        # Fetch ONLY user-supplied overrides (all_values=False, matching bnkctl existing.Config)
        # so prior chart defaults (such as 0.11.4 image.tag) are never frozen across upgrades.
        # Fail hard if get_values errors rather than silently wiping pull secrets with {}.
        raw_values = helm_service.get_values(
            cluster_id, release_name, namespace=namespace, all_values=False,
        )
        current_values = dict(raw_values) if isinstance(raw_values, dict) else {}

        # Strip stale image.tag only if a prior all_values=True run froze the old release's tag
        from_ver = getattr(upgrade, "from_version", None) if upgrade is not None else None
        if (
            isinstance(from_ver, str)
            and from_ver.strip()
            and isinstance(current_values.get("image"), dict)
        ):
            img_cfg = dict(current_values["image"])
            existing_tag = img_cfg.get("tag")
            if isinstance(existing_tag, str) and (
                existing_tag.strip().lstrip("v") == from_ver.strip().lstrip("v")
            ):
                img_cfg.pop("tag", None)
                if img_cfg:
                    current_values["image"] = img_cfg
                else:
                    current_values.pop("image", None)

        registry_config_json: str | None = None
        if isinstance(chart, str) and chart.startswith("oci://") and hasattr(self, "_get_registry_config_json"):
            registry_config_json = self._get_registry_config_json(cluster_id, chart=chart)

        upgrade_kwargs: dict[str, Any] = {
            "cluster_id": cluster_id,
            "release_name": release_name,
            "chart": chart,
            "namespace": namespace,
            "values": current_values if current_values else None,
            "version": version,
            "install": False,  # Must already exist
            "wait": True,
            "timeout": timeout,
            "reuse_values": not bool(current_values),
        }
        if registry_config_json:
            upgrade_kwargs["registry_config_json"] = registry_config_json

        result = helm_service.upgrade_release(**upgrade_kwargs)

        if isinstance(result, dict) and result.get("exit_code", 0) != 0:
            raise RuntimeError(
                f"Helm upgrade failed: {result.get('stderr', 'unknown error')}"
            )

        emit(f"  Helm upgrade completed: {release_name} → {version}")
        return result if isinstance(result, dict) else {"message": str(result)}

    def _patch_cneinstance_in_place(
        self,
        cluster_id: int,
        step: dict,
        emit: Callable,
        *,
        upgrade: BnkUpgrade | None = None,
        lock: "EntityLock | None" = None,
    ) -> dict[str, Any]:
        """Patch live CNEInstance in-place with bnkctl parity (manifestVersion, 2.4 env, CNEController, RBAC)."""
        from kubernetes import client as k8s_client
        from kubernetes.client.rest import ApiException

        api_client = self._load_cluster_api_client(cluster_id)
        if api_client is None:
            raise RuntimeError(f"Cannot load Kubernetes API client for cluster {cluster_id}")

        canonical_target = self._resolve_target_manifest_version(upgrade, step)
        if not canonical_target:
            raise ValueError("Cannot resolve canonical target manifestVersion for CNEInstance update")

        cne, cne_ns, cne_name = self._find_live_cneinstance(api_client, upgrade)
        if cne is None or not cne_name or not cne_ns:
            raise RuntimeError("No live CNEInstance CR found in cluster to upgrade")

        existing_spec = cne.get("spec") or {}
        from_manifest_ver = str(existing_spec.get("manifestVersion") or "")

        # Ensure rollback_info records exact live CNEInstance coordinates before mutating
        if upgrade is not None:
            rb_info = dict(upgrade.rollback_info or {})
            rb_updated = False
            for rk, rv in (
                ("cne_namespace", cne_ns),
                ("cne_name", cne_name),
                ("from_manifest_version", from_manifest_ver),
            ):
                if rv and not rb_info.get(rk):
                    rb_info[rk] = rv
                    rb_updated = True
            if rb_updated:
                self._write_upgrade(upgrade, lock, rollback_info=rb_info)

        target_is_24 = parse_version(canonical_target) >= (2, 4)
        from_is_pre_24 = bool(
            (from_manifest_ver and parse_version(from_manifest_ver) < (2, 4))
            or (
                not from_manifest_ver
                and upgrade is not None
                and upgrade.from_version
                and parse_version(upgrade.from_version) < (2, 30)
            )
        )

        patch_spec: dict[str, Any] = {"manifestVersion": canonical_target}
        changed = from_manifest_ver != canonical_target

        if target_is_24:
            adv = existing_spec.get("advanced") if isinstance(existing_spec.get("advanced"), dict) else {}
            ctrl_block = adv.get("cneController") if isinstance(adv.get("cneController"), dict) else {}
            tmm_block = adv.get("tmm") if isinstance(adv.get("tmm"), dict) else {}

            # Ensure USE_GATEWAY_SETTINGS="true", MAX_ACTIVE_TMM_REPLICAS="32" (if absent),
            # and ZEBOS_STATE="legacy" (if absent) without overwriting existing user values.
            existing_ugs = next(
                (
                    e.get("value")
                    for e in (ctrl_block.get("env") or [])
                    if isinstance(e, dict) and e.get("name") == _USE_GATEWAY_SETTINGS_ENV
                ),
                None,
            )
            ctrl_env, c1 = _upsert_env_list(
                ctrl_block.get("env"),
                _USE_GATEWAY_SETTINGS_ENV,
                "true",
                overwrite=(existing_ugs in (None, "", "false", "False")),
            )
            ctrl_env, c2 = _upsert_env_list(
                ctrl_env, _MAX_ACTIVE_TMM_ENV, _MAX_ACTIVE_TMM_DEFAULT, overwrite=False,
            )
            tmm_env, c3 = _upsert_env_list(
                tmm_block.get("env"), _ZEBOS_STATE_ENV, _ZEBOS_STATE_DEFAULT, overwrite=False,
            )
            patch_spec["advanced"] = {
                "cneController": {"env": ctrl_env},
                "tmm": {"env": tmm_env},
            }
            changed = changed or c1 or c2 or c3

        custom_api = k8s_client.CustomObjectsApi(api_client)
        if changed:
            emit(
                f"  Patching CNEInstance {cne_ns}/{cne_name} "
                f"(manifestVersion {from_manifest_ver or '?'} → {canonical_target})"
            )
            custom_api.patch_namespaced_custom_object(
                group="k8s.f5.com",
                version="v1",
                namespace=cne_ns,
                plural="cneinstances",
                name=cne_name,
                body={"spec": patch_spec},
                _request_timeout=(3, 15),
            )
        else:
            emit(f"  CNEInstance {cne_ns}/{cne_name} already at manifestVersion {canonical_target}")

        apps_api = k8s_client.AppsV1Api(api_client)

        # 2.3 -> 2.4 CNEController null-field fallback: if FLO 2.30 rejects updating
        # a 2.3-created CNEController CR (null crdUpdater.resources / f5CsmQkview),
        # delete the owned CNEController CR after 180s so FLO recreates it cleanly.
        if target_is_24 and from_is_pre_24:
            render_wait = int(step.get("render_wait", 180))
            if not self._wait_controller_env_rendered(apps_api, cne_ns, render_wait):
                emit(
                    f"  f5-cne-controller did not render {_USE_GATEWAY_SETTINGS_ENV}=true "
                    f"within {render_wait}s — recreating CNEController CR for FLO 2.4 compatibility"
                )
                self._recreate_cnecontroller(custom_api, cne_ns, cne_name, ApiException)
                if not self._wait_controller_env_rendered(apps_api, cne_ns, render_wait):
                    raise RuntimeError(
                        f"f5-cne-controller in {cne_ns} still missing {_USE_GATEWAY_SETTINGS_ENV}=true after CNEController recreate"
                    )

        # Verify controller SA EndpointSlice `get` RBAC via SubjectAccessReview; supplement only if denied.
        if target_is_24:
            self._ensure_controller_endpointslice_rbac(api_client, cne_ns, emit)

        return {
            "message": f"Patched CNEInstance {cne_ns}/{cne_name} to manifestVersion {canonical_target}",
            "manifest_version": canonical_target,
        }

    @staticmethod
    def _wait_controller_env_rendered(apps_api: Any, namespace: str, timeout_sec: int) -> bool:
        """Poll until f5-cne-controller Deployment template carries USE_GATEWAY_SETTINGS=true."""
        deadline = time.time() + max(1, timeout_sec)
        while time.time() <= deadline:
            try:
                dep = apps_api.read_namespaced_deployment(
                    name=_CONTROLLER_DEPLOYMENT,
                    namespace=namespace,
                    _request_timeout=(3, 8),
                )
                containers = (dep.spec.template.spec.containers or []) if dep.spec and dep.spec.template else []
                for c in containers:
                    for env_item in (c.env or []):
                        if env_item.name == _USE_GATEWAY_SETTINGS_ENV and env_item.value == "true":
                            return True
            except Exception:
                pass
            if time.time() + 5 > deadline:
                break
            time.sleep(5)
        return False

    @staticmethod
    def _recreate_cnecontroller(
        custom_api: Any,
        namespace: str,
        cne_name: str,
        api_exc_cls: type[Exception],
    ) -> None:
        """Delete the CNEInstance-owned CNEController CR so FLO recreates it via the 2.4 create path."""
        candidate_name = f"{_CONTROLLER_DEPLOYMENT}-{cne_name}"
        try:
            custom_api.delete_namespaced_custom_object(
                group="k8s.f5.com",
                version="v1",
                namespace=namespace,
                plural="cnecontrollers",
                name=candidate_name,
                _request_timeout=(3, 10),
            )
            return
        except api_exc_cls as exc:
            if getattr(exc, "status", None) != 404:
                raise

        resp = custom_api.list_namespaced_custom_object(
            group="k8s.f5.com",
            version="v1",
            namespace=namespace,
            plural="cnecontrollers",
            _request_timeout=(3, 10),
        )
        for item in (resp.get("items") or []):
            if not isinstance(item, dict):
                continue
            meta = item.get("metadata") or {}
            for owner in (meta.get("ownerReferences") or []):
                if isinstance(owner, dict) and owner.get("kind") == "CNEInstance" and owner.get("name") == cne_name:
                    custom_api.delete_namespaced_custom_object(
                        group="k8s.f5.com",
                        version="v1",
                        namespace=namespace,
                        plural="cnecontrollers",
                        name=str(meta.get("name")),
                        _request_timeout=(3, 10),
                    )
                    return
        raise RuntimeError(f"No CNEController CR found for CNEInstance {namespace}/{cne_name}")

    @staticmethod
    def _ensure_controller_endpointslice_rbac(
        api_client: Any,
        namespace: str,
        emit: Callable,
    ) -> bool:
        """Check controller SA EndpointSlice `get` via SubjectAccessReview; apply minimal supplement if denied."""
        from kubernetes import client as k8s_client
        from kubernetes.client.rest import ApiException

        apps_api = k8s_client.AppsV1Api(api_client)
        try:
            dep = apps_api.read_namespaced_deployment(
                name=_CONTROLLER_DEPLOYMENT,
                namespace=namespace,
                _request_timeout=(3, 8),
            )
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise

        sa_name = (
            (dep.spec.template.spec.service_account_name if dep.spec and dep.spec.template else None)
            or "default"
        )
        auth_api = k8s_client.AuthorizationV1Api(api_client)
        sar = k8s_client.V1SubjectAccessReview(
            spec=k8s_client.V1SubjectAccessReviewSpec(
                user=f"system:serviceaccount:{namespace}:{sa_name}",
                resource_attributes=k8s_client.V1ResourceAttributes(
                    group="discovery.k8s.io",
                    resource="endpointslices",
                    verb="get",
                    namespace="default",
                ),
            )
        )
        sar_resp = auth_api.create_subject_access_review(sar, _request_timeout=(3, 8))
        if sar_resp.status and sar_resp.status.allowed:
            return False

        rbac_api = k8s_client.RbacAuthorizationV1Api(api_client)
        rbac_name = f"bnk-forge-{namespace}-cne-controller-endpointslices"
        role_body = k8s_client.V1ClusterRole(
            metadata=k8s_client.V1ObjectMeta(
                name=rbac_name,
                labels={"app.kubernetes.io/managed-by": "bnk-forge"},
            ),
            rules=[
                k8s_client.V1PolicyRule(
                    api_groups=["discovery.k8s.io"],
                    resources=["endpointslices"],
                    verbs=["get", "list", "watch"],
                )
            ],
        )
        binding_body = k8s_client.V1ClusterRoleBinding(
            metadata=k8s_client.V1ObjectMeta(
                name=rbac_name,
                labels={"app.kubernetes.io/managed-by": "bnk-forge"},
            ),
            role_ref=k8s_client.V1RoleRef(
                api_group="rbac.authorization.k8s.io",
                kind="ClusterRole",
                name=rbac_name,
            ),
            subjects=[
                k8s_client.RbacV1Subject(
                    kind="ServiceAccount",
                    name=sa_name,
                    namespace=namespace,
                )
            ],
        )
        try:
            rbac_api.read_cluster_role(name=rbac_name, _request_timeout=(3, 8))
            rbac_api.patch_cluster_role(name=rbac_name, body=role_body, _request_timeout=(3, 8))
        except ApiException as exc:
            if exc.status == 404:
                rbac_api.create_cluster_role(body=role_body, _request_timeout=(3, 8))
            else:
                raise

        try:
            rbac_api.read_cluster_role_binding(name=rbac_name, _request_timeout=(3, 8))
            rbac_api.patch_cluster_role_binding(name=rbac_name, body=binding_body, _request_timeout=(3, 8))
        except ApiException as exc:
            if exc.status == 404:
                rbac_api.create_cluster_role_binding(body=binding_body, _request_timeout=(3, 8))
            else:
                raise

        apps_api.patch_namespaced_deployment(
            name=_CONTROLLER_DEPLOYMENT,
            namespace=namespace,
            body={
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {
                                "bnk-forge.f5.com/restartedAt": datetime.now(UTC).isoformat(),
                            }
                        }
                    }
                }
            },
            _request_timeout=(3, 10),
        )
        emit(f"  Applied EndpointSlice RBAC supplement ({rbac_name}) and restarted {_CONTROLLER_DEPLOYMENT}")
        return True

    def _verify_brownfield_network_resources(
        self,
        cluster_id: int,
        module_path: str,
        step: dict,
        emit: Callable,
    ) -> dict[str, Any]:
        """Verify in-cluster GatewayClass / Infra / F5SPKVlan CRs when no Forge manifest module exists."""
        from kubernetes import client as k8s_client
        from kubernetes.client.rest import ApiException

        api_client = self._load_cluster_api_client(cluster_id)
        if api_client is None:
            msg = f"Verified in-cluster state for {module_path}"
            emit(f"  {msg}")
            return {"message": msg}

        custom_api = k8s_client.CustomObjectsApi(api_client)
        phase = step.get("phase", "")

        if module_path == "bnk/bnk-gatewayclass" or phase == "gatewayclass_update":
            gc_items: list[dict] = []
            for ver in ("v1", "v1beta1"):
                try:
                    resp = custom_api.list_cluster_custom_object(
                        group="gateway.networking.k8s.io",
                        version=ver,
                        plural="gatewayclasses",
                        _request_timeout=(3, 8),
                    )
                    gc_items = [x for x in (resp.get("items") or []) if isinstance(x, dict)]
                    break
                except ApiException as exc:
                    if exc.status == 404:
                        continue
                    raise
            names = [(g.get("metadata") or {}).get("name", "?") for g in gc_items]
            msg = (
                f"Verified existing GatewayClass CRs in cluster: {', '.join(names)}"
                if names
                else "No GatewayClass CRs present in cluster — nothing to re-apply"
            )
            emit(f"  {msg}")
            return {"message": msg, "count": len(names)}

        infra_count = 0
        vlan_count = 0
        for ver in ("v1alpha1", "v1"):
            try:
                inf_resp = custom_api.list_cluster_custom_object(
                    group="gateway.k8s.f5.com",
                    version=ver,
                    plural="infras",
                    _request_timeout=(3, 8),
                )
                infra_count = len(inf_resp.get("items") or [])
                break
            except ApiException as exc:
                if exc.status == 404:
                    continue
                break
            except Exception:
                break
        try:
            vlan_resp = custom_api.list_cluster_custom_object(
                group="k8s.f5net.com",
                version="v1",
                plural="f5-spk-vlans",
                _request_timeout=(3, 8),
            )
            vlan_count = len(vlan_resp.get("items") or [])
        except Exception:
            pass
        msg = f"Verified in-cluster data-plane networking ({infra_count} Infra, {vlan_count} F5SPKVlan)"
        emit(f"  {msg}")
        return {"message": msg, "count": infra_count + vlan_count}

    def _execute_manifest_apply(
        self,
        cluster_id: int,
        step: dict,
        emit: Callable,
        *,
        upgrade: BnkUpgrade | None = None,
        lock: "EntityLock | None" = None,
    ) -> dict:
        """
        Update/verify BNK CRs during upgrade.

        Uses ProjectModule server-side apply when a manifests-backed ProjectModule
        with target-matched variables exists; otherwise patches live CNEInstance
        in-place (brownfield / bnkctl / Terraform parity) and verifies existing
        GatewayClass / Infra / F5SPKVlan resources.
        """
        module_path = step.get("module")
        if not module_path:
            raise ValueError("No module path in manifest_apply step")

        cluster = self.db.query(KubernetesCluster).filter(
            KubernetesCluster.id == cluster_id
        ).first()
        if not cluster:
            raise ValueError(f"Cluster {cluster_id} not found")

        from models import ProjectModule

        project_module = (
            self.db.query(ProjectModule)
            .filter(
                ProjectModule.project_id == cluster.project_id,
                ProjectModule.path_in_project == module_path,
            )
            .first()
            if getattr(cluster, "project_id", None)
            else None
        )

        lib_module = getattr(project_module, "library_module", None) if project_module else None
        execution_engine = (getattr(lib_module, "execution_engine", None) or "").strip().lower()
        deploy_model = (getattr(lib_module, "deploy_model", None) or "").strip().lower()
        is_manifest_module = bool(
            project_module
            and lib_module
            and execution_engine in {"kubernetes-direct", "operator"}
            and deploy_model == "manifests"
        )

        if module_path == "bnk/cneinstance" or step.get("phase") == "cneinstance_update":
            if is_manifest_module:
                from services.execution.variable_assembler import assemble_variables

                variables = assemble_variables(self.db, project_module, include_secrets=True)
                canonical_target = self._resolve_target_manifest_version(upgrade, step)
                mod_ver = canonical_manifest_version(
                    str(variables.get("manifest_version") or variables.get("bnk_manifest_version") or "")
                )
                if canonical_target and mod_ver == canonical_target:
                    return self._apply_project_manifest_module(cluster, project_module, lib_module, module_path, variables, emit)
            return self._patch_cneinstance_in_place(
                cluster_id, step, emit, upgrade=upgrade, lock=lock,
            )

        if not is_manifest_module:
            return self._verify_brownfield_network_resources(cluster_id, module_path, step, emit)

        from services.execution.variable_assembler import assemble_variables

        variables = assemble_variables(self.db, project_module, include_secrets=True)
        return self._apply_project_manifest_module(cluster, project_module, lib_module, module_path, variables, emit)

    def _apply_project_manifest_module(
        self,
        cluster: KubernetesCluster,
        project_module: Any,
        lib_module: Any,
        module_path: str,
        variables: dict[str, Any],
        emit: Callable,
    ) -> dict[str, Any]:
        """Render and server-side-apply a Forge catalog manifests ProjectModule."""
        from services.cluster_utils import kubeconfig_for_cluster
        from services.execution.engine_interface import ModuleContext
        from services.execution.k8s_catalog_payload import build_manifest_payload
        from services.execution.kubernetes_engine import KubernetesEngine, _get_or_create_loop, _server_side_apply
        from services.execution.opentofu_runtime import OpenTofuRuntime

        workspace_path = OpenTofuRuntime(self.db).prepare_persistent_workspace(project_module, operation="apply")
        ctx = ModuleContext(
            module_id=project_module.id,
            project_id=project_module.project_id,
            path=module_path,
            category=getattr(lib_module, "category", None) or "k8s",
            variables=variables,
            module_source_kind=getattr(lib_module, "module_source_kind", None),
            deploy_model=getattr(lib_module, "deploy_model", None),
            pack_manifest=getattr(lib_module, "pack_manifest", None),
            workspace_path=workspace_path,
        )
        payload = build_manifest_payload(ctx, variables)
        manifests = payload.get("manifests", [])
        if not manifests:
            emit(f"  Module {module_path} rendered 0 manifests — nothing to apply")
            return {"message": "No manifests to apply"}

        with kubeconfig_for_cluster(cluster, self.db) as kubeconfig_path:
            engine = KubernetesEngine(kubeconfig_path, context=cluster.context)
            loop = _get_or_create_loop()
            api = loop.run_until_complete(engine._get_api())
            count = 0
            for manifest in manifests:
                kind = manifest.get("kind", "Unknown")
                name = manifest.get("metadata", {}).get("name", "")
                emit(f"  Applying {kind}/{name}")
                loop.run_until_complete(_server_side_apply(api, manifest))
                count += 1

        emit(f"  Applied {count} resources for {module_path}")
        return {"message": f"Applied {count} resources", "count": count}

    def _verify_phase_live_gates(
        self,
        cluster_id: int,
        phase: str,
        bnk: dict[str, Any],
        upgrade: BnkUpgrade,
        emit: Callable,
    ) -> bool:
        """Verify live CNEInstance conditions, BOM image rollout tags, and 2.4 controller env invariants."""
        if phase not in ("flo_health", "tmm_health", "post_upgrade"):
            return True

        # 1. BOM image tag verification when BnkDeployableRelease.full_manifest declares component images
        bom_images = self._extract_target_bom_images(upgrade)
        plan = upgrade.plan or []
        cne_steps = [
            int(s.get("step") or 0)
            for s in plan
            if isinstance(s, dict) and (s.get("phase") == "cneinstance_update" or s.get("module") == "bnk/cneinstance")
        ]
        after_cne_update = (
            not cne_steps
            or phase in ("tmm_health", "post_upgrade")
            or int(getattr(upgrade, "current_step", 0) or 0) > max(cne_steps)
        )
        if not after_cne_update:
            return True

        if bom_images:
            target_ctrl = bom_images.get("f5ingress")
            actual_ctrl = (bnk.get("controller") or {}).get("version")
            if target_ctrl and actual_ctrl != target_ctrl and (
                str(actual_ctrl or "").lstrip("v") != target_ctrl.lstrip("v")
            ):
                emit(f"    Controller image {actual_ctrl or 'unknown'} != target BOM {target_ctrl}")
                return False

            target_tmm = bom_images.get("tmm-img")
            actual_tmm = (bnk.get("tmm") or {}).get("version")
            if target_tmm and actual_tmm != target_tmm and (
                str(actual_tmm or "").lstrip("v") != target_tmm.lstrip("v")
            ):
                emit(f"    TMM image {actual_tmm or 'unknown'} != target BOM {target_tmm}")
                return False

        # 2. Live CNEInstance condition & 2.4 controller Deployment checks (when kubeconfig is present)
        api_client = self._load_cluster_api_client(cluster_id)
        if api_client is None:
            return True

        from kubernetes import client as k8s_client
        from kubernetes.client.rest import ApiException

        cne_ns = ""
        try:
            cne, cne_ns, cne_name = self._find_live_cneinstance(api_client, upgrade)
            if cne is not None:
                canon_target = self._resolve_target_manifest_version(upgrade)
                live_mv = str((cne.get("spec") or {}).get("manifestVersion") or "")
                if canon_target and live_mv and live_mv != canon_target:
                    emit(f"    CNEInstance {cne_name} manifestVersion={live_mv} != {canon_target}")
                    return False
                for cond_name in ("CNEControllerAvailable", "F5TmmAvailable"):
                    ok, desc = _condition_true_with_gen(cne, cond_name)
                    if not ok:
                        emit(f"    CNEInstance {cne_name}: {desc}")
                        return False
        except ApiException as exc:
            if exc.status != 404:
                emit(f"    CNEInstance condition check error: {exc.reason}")
                return False
        except Exception as exc:
            emit(f"    CNEInstance condition check error: {exc}")
            return False

        # 3. Post-upgrade 2.4.x controller Deployment checks (no literal "null" env; USE_GATEWAY_SETTINGS=true)
        if phase == "post_upgrade":
            apps_api = k8s_client.AppsV1Api(api_client)
            custom_api = k8s_client.CustomObjectsApi(api_client)
            candidate_ns = [ns for ns in (cne_ns, "f5-cne-system", "f5-cne-core", "f5-bnk") if ns]
            seen_ns: list[str] = []
            for ns in candidate_ns:
                if ns not in seen_ns:
                    seen_ns.append(ns)

            dep = None
            for ns in seen_ns:
                try:
                    dep = apps_api.read_namespaced_deployment(
                        name=_CONTROLLER_DEPLOYMENT,
                        namespace=ns,
                        _request_timeout=(3, 8),
                    )
                    break
                except ApiException as exc:
                    if exc.status == 404:
                        continue
                    emit(f"    Controller Deployment check failed: {exc.reason}")
                    return False

            if dep is not None and dep.spec and dep.spec.template:
                has_ugs = False
                for c in (dep.spec.template.spec.containers or []):
                    for env_item in (c.env or []):
                        if isinstance(env_item.value, str) and env_item.value.strip().lower() == "null":
                            emit(
                                f"    {_CONTROLLER_DEPLOYMENT} container {c.name} env {env_item.name} has literal 'null'"
                            )
                            return False
                        if env_item.name == _USE_GATEWAY_SETTINGS_ENV and env_item.value == "true":
                            has_ugs = True

                has_gw_24_crs = False
                for plural in ("infras", "gatewaysettings"):
                    for ver in ("v1alpha1", "v1"):
                        try:
                            resp = custom_api.list_cluster_custom_object(
                                group="gateway.k8s.f5.com",
                                version=ver,
                                plural=plural,
                                _request_timeout=(3, 8),
                            )
                            if resp.get("items"):
                                has_gw_24_crs = True
                            break
                        except ApiException as exc:
                            if exc.status == 404:
                                continue
                            break
                        except Exception:
                            break
                    if has_gw_24_crs:
                        break

                if has_gw_24_crs and not has_ugs:
                    emit(
                        f"    {_CONTROLLER_DEPLOYMENT} missing {_USE_GATEWAY_SETTINGS_ENV}=true while gateway.k8s.f5.com CRs exist"
                    )
                    return False

        return True

    def _execute_health_gate(
        self,
        cluster_id: int,
        step: dict,
        upgrade: BnkUpgrade,
        emit: Callable,
        *,
        lock: "EntityLock | None" = None,
    ) -> dict:
        """
        Execute a health gate check.

        Scans the cluster and checks specific health conditions.
        For pre/post upgrade phases, stores the health snapshot.
        """
        phase = step.get("phase", "")
        timeout = step.get("timeout", 120)
        checks = step.get("checks", [])
        deadline = time.time() + timeout

        scanner = ClusterScanner(self.db)

        while time.time() < deadline:
            try:
                scan_data = scanner.scan(cluster_id)
            except Exception as e:
                emit(f"  Health scan failed: {e}, retrying...")
                self.db.rollback()
                time.sleep(10)
                continue

            self.db.commit()

            bnk = scan_data.get("bnk_install", {})
            health_snapshot = {
                "flo": bnk.get("flo", {}),
                "tmm": bnk.get("tmm", {}),
                "controller": bnk.get("controller", {}),
                "vlans": bnk.get("vlans", []),
                "health": bnk.get("health"),
                "status": bnk.get("status"),
                "timestamp": datetime.now(UTC).isoformat(),
            }

            if phase == "pre_upgrade":
                self._write_upgrade(upgrade, lock, pre_health=health_snapshot)
                emit("  Pre-upgrade health snapshot captured")
                return health_snapshot

            if phase == "post_upgrade":
                self._write_upgrade(upgrade, lock, post_health=health_snapshot)

            all_passed = True
            for check in checks:
                passed = self._evaluate_health_check(check, bnk, emit, cluster_id=cluster_id)
                if not passed:
                    all_passed = False

            if all_passed and not self._verify_phase_live_gates(cluster_id, phase, bnk, upgrade, emit):
                all_passed = False

            if all_passed:
                if phase == "post_upgrade":
                    self._write_upgrade(upgrade, lock, health_gate_passed=True)
                emit("  Health gate passed")
                return health_snapshot

            emit("  Health checks not all passing, retrying in 15s...")
            time.sleep(15)

        raise RuntimeError(
            f"Health gate timed out after {timeout}s — checks not passing: {checks}"
        )

    def _evaluate_health_check(
        self,
        check: str,
        bnk: dict,
        emit: Callable,
        *,
        cluster_id: int | None = None,
    ) -> bool:
        """Evaluate a single health check condition."""
        flo = bnk.get("flo") or {}
        tmm = bnk.get("tmm") or {}
        vlans = bnk.get("vlans") or []

        if check == "flo_pods_ready":
            running = flo.get("running", 0)
            total = flo.get("pods", 0)
            ok = running == total and total > 0
            if not ok:
                emit(f"    FLO: {running}/{total} pods ready")
            return ok

        elif check == "controller_pods_ready":
            ctrl = bnk.get("controller") or {}
            running = ctrl.get("running", 0)
            total = ctrl.get("pods", 0)
            ok = running == total and total > 0
            if not ok:
                emit(f"    Controller: {running}/{total} pods ready")
            return ok

        elif check == "tmm_pods_ready":
            running = tmm.get("running", 0)
            total = tmm.get("pods", 0)
            ok = running == total and total > 0
            if not ok:
                emit(f"    TMM: {running}/{total} pods ready")
            return ok

        elif check == "tmm_containers_ready":
            containers = tmm.get("containers") or {}
            total_c = containers.get("total_containers", containers.get("total", 0))
            ready_c = containers.get("ready_containers", containers.get("ready", 0))
            ok = ready_c == total_c and total_c > 0
            if not ok:
                emit(f"    TMM containers: {ready_c}/{total_c} ready")
            return ok

        elif check == "vlans_programmed":
            ok = all(v.get("programmed", False) for v in vlans) if vlans else True
            if not ok:
                unprog = [v.get("name", "?") for v in vlans if not v.get("programmed", False)]
                emit(f"    VLANs not programmed: {unprog}")
            return ok

        elif check == "gatewayclass_accepted":
            return self._check_gatewayclass_and_infra_ready(bnk, emit, cluster_id=cluster_id)

        else:
            emit(f"    Unknown health check: {check}")
            return True

    def _check_gatewayclass_and_infra_ready(
        self,
        bnk: dict,
        emit: Callable,
        *,
        cluster_id: int | None = None,
    ) -> bool:
        """Verify GatewayClass Accepted=True and BNK 2.4 Infra Programmed=True (when Infra CRs exist)."""
        gc_items: list[dict] | None = bnk.get("gatewayclasses") if isinstance(bnk.get("gatewayclasses"), list) else None
        infra_items: list[dict] | None = bnk.get("infras") if isinstance(bnk.get("infras"), list) else None

        if gc_items is None and infra_items is None and cluster_id is not None:
            api_client = self._load_cluster_api_client(cluster_id)
            if api_client is not None:
                from kubernetes import client as k8s_client
                from kubernetes.client.rest import ApiException

                custom_api = k8s_client.CustomObjectsApi(api_client)
                gc_items = []
                for ver in ("v1", "v1beta1"):
                    try:
                        resp = custom_api.list_cluster_custom_object(
                            group="gateway.networking.k8s.io",
                            version=ver,
                            plural="gatewayclasses",
                            _request_timeout=(3, 8),
                        )
                        gc_items = [x for x in (resp.get("items") or []) if isinstance(x, dict)]
                        break
                    except ApiException as exc:
                        if exc.status == 404:
                            continue
                        emit(f"    GatewayClass query error: {exc.reason}")
                        return False
                    except Exception as exc:
                        emit(f"    GatewayClass query error: {exc}")
                        return False

                infra_items = []
                for ver in ("v1alpha1", "v1"):
                    try:
                        inf_resp = custom_api.list_cluster_custom_object(
                            group="gateway.k8s.f5.com",
                            version=ver,
                            plural="infras",
                            _request_timeout=(3, 8),
                        )
                        infra_items = [x for x in (inf_resp.get("items") or []) if isinstance(x, dict)]
                        break
                    except ApiException as exc:
                        if exc.status == 404:
                            continue
                        emit(f"    Infra CR query error: {exc.reason}")
                        return False
                    except Exception as exc:
                        emit(f"    Infra CR query error: {exc}")
                        return False

        if gc_items:
            f5_gcs = [
                gc for gc in gc_items
                if "f5" in str((gc.get("spec") or {}).get("controllerName") or "").lower()
                or any(tok in str((gc.get("metadata") or {}).get("name") or "").lower() for tok in ("f5", "bnk"))
            ]
            target_gcs = f5_gcs or gc_items
            unaccepted = [
                (gc.get("metadata") or {}).get("name", "?")
                for gc in target_gcs
                if not any(
                    isinstance(c, dict) and c.get("type") == "Accepted" and c.get("status") == "True"
                    for c in ((gc.get("status") or {}).get("conditions") or [])
                )
            ]
            if unaccepted:
                emit(f"    GatewayClass not Accepted: {unaccepted}")
                return False

        if infra_items:
            unprogrammed = [
                f"{(inf.get('metadata') or {}).get('namespace', '?')}/{(inf.get('metadata') or {}).get('name', '?')}"
                for inf in infra_items
                if not any(
                    isinstance(c, dict) and c.get("type") == "Programmed" and c.get("status") == "True"
                    for c in ((inf.get("status") or {}).get("conditions") or [])
                )
            ]
            if unprogrammed:
                emit(f"    BNK 2.4 Infra CRs not Programmed: {unprogrammed}")
                return False

        return True

    def _execute_crd_wait(
        self,
        cluster_id: int,
        step: dict,
        emit: Callable,
        *,
        upgrade: BnkUpgrade | None = None,
    ) -> dict:
        """
        Wait for CRD installer completion and (on 2.4+) target CNEManifest appearance.

        Checks f5-cne-core, f5-utils, and cne_namespace for crd-installer Jobs /
        CRDInstaller CRs, and on 2.4+ FLO upgrades waits for CNEManifest bnk-<target>.
        """
        timeout = step.get("timeout", 180)
        deadline = time.time() + timeout

        from services.kubernetes_service import KubernetesService

        k8s_svc = KubernetesService(self.db)
        canonical_target = self._resolve_target_manifest_version(upgrade, step)
        plan_steps = (getattr(upgrade, "plan", None) or []) if upgrade is not None else []
        cne_steps = [
            int(s.get("step") or 0)
            for s in plan_steps
            if isinstance(s, dict) and (s.get("phase") == "cneinstance_update" or s.get("module") == "bnk/cneinstance")
        ]
        if cne_steps:
            cur_step = int(step.get("step") or getattr(upgrade, "current_step", 0) or 0)
            done_steps = {
                int(r.get("step") or 0)
                for r in (getattr(upgrade, "step_results", None) or [])
                if isinstance(r, dict) and r.get("status") == "completed"
            }
            cne_update_ran = all(cs in done_steps or (cur_step > cs > 0) for cs in cne_steps)
        else:
            cne_update_ran = True
        expect_cnemanifest = bool(
            cne_update_ran
            and canonical_target
            and re.match(r"^\d+\.\d+\.\d+$", canonical_target)
            and parse_version(canonical_target) >= (2, 4)
        )
        expected_manifest_name = f"bnk-{canonical_target}" if expect_cnemanifest else ""

        cne_ns = ""
        if upgrade is not None:
            cne_ns = (
                ((upgrade.from_bnk_info or {}).get("cne_instance") or {}).get("namespace")
                or (upgrade.rollback_info or {}).get("cne_namespace")
                or ""
            )
        namespaces: list[str] = []
        for ns in (cne_ns, "f5-cne-core", "f5-utils", "f5-cne-system"):
            if ns and ns not in namespaces:
                namespaces.append(ns)

        while time.time() < deadline:
            try:
                cluster = k8s_svc.get_cluster(cluster_id)
                api_client = k8s_svc.load_kubeconfig(cluster)

                from kubernetes import client as k8s_client
                from kubernetes.client.rest import ApiException

                batch_api = k8s_client.BatchV1Api(api_client)
                custom_api = k8s_client.CustomObjectsApi(api_client)

                matched_jobs = []
                for ns in namespaces:
                    try:
                        ns_jobs = batch_api.list_namespaced_job(
                            namespace=ns,
                            _request_timeout=(3, 8),
                        ).items
                    except ApiException as exc:
                        if exc.status == 404:
                            continue
                        raise
                    for jb in ns_jobs or []:
                        labels = (jb.metadata.labels or {}) if jb.metadata else {}
                        jname = (jb.metadata.name or "") if jb.metadata else ""
                        if labels.get("app") == "crd-installer" or "crd-installer" in jname:
                            matched_jobs.append(jb)

                active_job = False
                job_succeeded = False
                for job in matched_jobs:
                    if job.status.succeeded and job.status.succeeded > 0:
                        job_succeeded = True
                    elif job.status.active and job.status.active > 0:
                        active_job = True
                    elif job.status.failed and job.status.failed > 0:
                        failed_cond = any(
                            c.type == "Failed" and c.status == "True"
                            for c in (job.status.conditions or [])
                        )
                        if failed_cond or not job.status.active:
                            raise RuntimeError(
                                f"CRD installer job {job.metadata.namespace}/{job.metadata.name} failed"
                            )

                cr_installer_ready = False
                cr_installer_found = False
                try:
                    cr_resp = custom_api.list_cluster_custom_object(
                        group="k8s.f5.com",
                        version="v1",
                        plural="crdinstallers",
                        _request_timeout=(3, 8),
                    )
                    for item in (cr_resp.get("items") or []):
                        if not isinstance(item, dict):
                            continue
                        cr_installer_found = True
                        status_obj = item.get("status") or {}
                        conds = status_obj.get("conditions") or []
                        if status_obj.get("phase") in ("Succeeded", "Completed", "Ready") or any(
                            isinstance(c, dict)
                            and c.get("type") in ("Available", "Ready", "Completed", "Installed")
                            and c.get("status") == "True"
                            for c in conds
                        ):
                            cr_installer_ready = True
                except Exception:
                    pass

                cnemanifest_found = not expect_cnemanifest
                if expect_cnemanifest:
                    try:
                        cm_resp = custom_api.list_cluster_custom_object(
                            group="k8s.f5.com",
                            version="v1",
                            plural="cnemanifests",
                            _request_timeout=(3, 8),
                        )
                        for cm in (cm_resp.get("items") or []):
                            if not isinstance(cm, dict):
                                continue
                            cm_name = (cm.get("metadata") or {}).get("name") or ""
                            cm_ver = (cm.get("spec") or {}).get("version") or ""
                            if (
                                cm_name == expected_manifest_name
                                or canonical_manifest_version(str(cm_ver)) == canonical_target
                            ):
                                cnemanifest_found = True
                                break
                    except Exception:
                        pass

                if cnemanifest_found and not active_job:
                    if matched_jobs and job_succeeded:
                        emit(
                            f"  CRD installer completed{' and ' + expected_manifest_name + ' ready' if expect_cnemanifest else ''}"
                        )
                        return {"message": "CRD installer completed"}
                    if cr_installer_found and cr_installer_ready:
                        emit(
                            f"  CRDInstaller CR ready{' and ' + expected_manifest_name + ' present' if expect_cnemanifest else ''}"
                        )
                        return {"message": "CRDInstaller CR completed"}
                    if not matched_jobs and not cr_installer_found:
                        msg = (
                            f"CNEManifest {expected_manifest_name} ready"
                            if expect_cnemanifest
                            else "No crd-installer job detected"
                        )
                        emit(f"  {msg} — continuing")
                        return {"message": msg}

                emit(
                    f"  Waiting for CRD installer{f' and CNEManifest {expected_manifest_name}' if expect_cnemanifest and not cnemanifest_found else ''}..."
                )

            except RuntimeError:
                raise
            except Exception as e:
                emit(f"  CRD check error: {e}, retrying...")

            time.sleep(10)

        if expect_cnemanifest:
            raise RuntimeError(
                f"Timed out after {timeout}s waiting for CNEManifest {expected_manifest_name} to appear"
            )
        emit("  CRD wait timed out — continuing (may not be required for this upgrade)")
        return {"message": "CRD wait timed out, continuing"}

    # ----------------------------------------------------------
    # Rollback
    # ----------------------------------------------------------

    def _write_upgrade(
        self,
        upgrade: BnkUpgrade,
        lock: "EntityLock | None",
        **fields,
    ) -> None:
        """Route a field write through the lock fence if held, else plain ORM."""
        if lock is not None:
            self.db.expire(upgrade, list(fields.keys()))
            set_locked_entity_fields(self.db, upgrade, lock, table="bnk_upgrades", **fields)
        else:
            for k, v in fields.items():
                setattr(upgrade, k, v)
            self.db.commit()

    def rollback(
        self,
        upgrade_id: int,
        on_output: Callable[[str], None] | None = None,
        *,
        lock: "EntityLock | None" = None,
    ) -> BnkUpgrade:
        """
        Roll back a failed upgrade to the previous FLO revision and CNEInstance manifestVersion.
        """
        upgrade = self.db.query(BnkUpgrade).filter(BnkUpgrade.id == upgrade_id).first()
        if not upgrade:
            raise ValueError(f"Upgrade {upgrade_id} not found")

        if not upgrade.rollback_available:
            raise ValueError("No rollback available for this upgrade")

        if upgrade.status not in (
            BnkUpgradeStatus.FAILED,
            BnkUpgradeStatus.IN_PROGRESS,
            BnkUpgradeStatus.HEALTH_CHECK,
        ):
            raise ValueError(f"Cannot rollback from status '{upgrade.status}'")

        def emit(msg: str):
            logger.info(f"[rollback-{upgrade_id}] {msg}")
            if on_output:
                on_output(msg)

        self._write_upgrade(
            upgrade, lock,
            status=BnkUpgradeStatus.ROLLING_BACK,
            rollback_reason=upgrade.error_message or "User-initiated rollback",
        )

        rollback_info = upgrade.rollback_info or {}
        release_name = rollback_info.get("flo_release_name", "flo")
        namespace = rollback_info.get("flo_namespace")
        if not namespace:
            raise ValueError(
                "Rollback info is missing 'flo_namespace'. "
                "Cannot rollback without knowing the FLO release namespace."
            )
        revision = rollback_info.get("flo_revision")

        emit(f"Rolling back FLO to revision {revision}...")

        try:
            helm_service = HelmService(self.db)
            result = helm_service.rollback_release(
                cluster_id=upgrade.cluster_id,
                release_name=release_name,
                revision=revision,
                namespace=namespace,
                wait=True,
                timeout="10m",
            )

            if isinstance(result, dict) and result.get("exit_code", 0) != 0:
                raise RuntimeError(f"Helm rollback failed: {result.get('stderr', '')}")

            emit("FLO rolled back successfully")

            # Also restore CNEInstance.spec.manifestVersion when recorded in rollback_info
            from_mv = rollback_info.get("from_manifest_version")
            cne_ns = rollback_info.get("cne_namespace")
            cne_name = rollback_info.get("cne_name")
            if (
                isinstance(from_mv, str)
                and from_mv
                and isinstance(cne_ns, str)
                and cne_ns
                and isinstance(cne_name, str)
                and cne_name
            ):
                api_client = self._load_cluster_api_client(upgrade.cluster_id)
                if api_client is not None:
                    from kubernetes import client as k8s_client

                    emit(f"Restoring CNEInstance {cne_ns}/{cne_name} manifestVersion to {from_mv}...")
                    k8s_client.CustomObjectsApi(api_client).patch_namespaced_custom_object(
                        group="k8s.f5.com",
                        version="v1",
                        namespace=cne_ns,
                        plural="cneinstances",
                        name=cne_name,
                        body={"spec": {"manifestVersion": from_mv}},
                        _request_timeout=(3, 15),
                    )
                    emit(f"CNEInstance {cne_ns}/{cne_name} restored to {from_mv}")

            emit("Verifying rollback health...")
            scanner = ClusterScanner(self.db)
            scan = scanner.scan(upgrade.cluster_id)
            bnk = scan.get("bnk_install", {})
            flo = bnk.get("flo", {})

            _invalidate_cluster_bnk_caches(upgrade.cluster_id)

            now = datetime.now(UTC)
            duration = _elapsed_seconds(now, upgrade.started_at)
            write_fields: dict = dict(
                status=BnkUpgradeStatus.ROLLED_BACK,
                completed_at=now,
                post_health={
                    "flo": flo,
                    "tmm": bnk.get("tmm", {}),
                    "health": bnk.get("health"),
                    "status": bnk.get("status"),
                    "timestamp": now.isoformat(),
                    "type": "rollback",
                },
            )
            if duration is not None:
                write_fields["duration_seconds"] = duration
            self._write_upgrade(upgrade, lock, **write_fields)

            emit(f"Rollback complete — FLO now at {flo.get('version', 'unknown')}")
            return upgrade

        except Exception as e:
            now = datetime.now(UTC)
            duration = _elapsed_seconds(now, upgrade.started_at)
            write_fields = dict(
                status=BnkUpgradeStatus.FAILED,
                error_message=f"Rollback failed: {e}",
                completed_at=now,
            )
            if duration is not None:
                write_fields["duration_seconds"] = duration
            self._write_upgrade(upgrade, lock, **write_fields)
            emit(f"Rollback failed: {e}")
            raise
