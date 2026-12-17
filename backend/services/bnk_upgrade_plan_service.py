"""
BNK upgrade plan mixin — pre-checks and plan generation.

Extracted from bnk_upgrade_service.py (R4-012) to keep the monolith under control.
"""

import logging
import re

logger = logging.getLogger(__name__)

from typing import Any

from sqlalchemy.orm import Session

# Import version helpers and constants from the main module
from services.bnk_upgrade_service import (
    STEP_CRD_WAIT,
    STEP_HEALTH_GATE,
    STEP_HELM_UPGRADE,
    STEP_MANIFEST_APPLY,
    _normalize_chart_key,
    canonical_manifest_version,
    evaluate_bnk_241_pre_upgrade_checks,
    extract_bom_chart_versions,
    extract_chart_version_for_step,
    get_known_version_info,
    is_unpinned_track_selector,
    parse_version,
    resolve_manifest_version_for_selector,
    resolve_upgrade_target_release,
    version_eq,
    version_gt,
)


def _find_inactive_upgrade_target_reason(
    db: Session | None,
    target_version: str | None,
    resolved_release: Any = None,
) -> str | None:
    """Return an inactive catalog reason when target_version resolves only to inactive BnkDeployableRelease/ReleaseSource/BnkRelease rows."""
    from utils.catalog_lifecycle import inactive_deployable_reason

    if resolved_release is not None:
        return inactive_deployable_reason(resolved_release)

    if not isinstance(db, Session) or not target_version or not target_version.strip():
        return None

    from models.bnk_deployable_release import BnkDeployableRelease
    from models.bnk_release import BnkRelease
    from utils.release_identity import release_line

    sel = target_version.strip()
    sel_clean = sel.lstrip("v")
    all_deps = db.query(BnkDeployableRelease).order_by(BnkDeployableRelease.id.desc()).all()
    matched_deps: list[BnkDeployableRelease] = []
    for row in all_deps:
        mv_clean = (row.bnk_manifest_version or "").strip().lstrip("v")
        flo_clean = (row.flo_version or "").strip().lstrip("v")
        c_map = extract_bom_chart_versions(row)
        if (
            (row.name or "").lower() == sel.lower()
            or (mv_clean and mv_clean.lower() == sel_clean.lower())
            or (mv_clean and release_line(mv_clean) == sel_clean)
            or (flo_clean and flo_clean == sel_clean)
            or any(v.lstrip("v") == sel_clean for v in c_map.values())
        ):
            matched_deps.append(row)

    if matched_deps:
        reasons = [inactive_deployable_reason(r) for r in matched_deps]
        if all(r is not None for r in reasons):
            return reasons[0]
        return None

    bnk_rows = db.query(BnkRelease).all()
    matched_bnk = [
        r
        for r in bnk_rows
        if (r.manifest_version or "").strip().lstrip("v") == sel_clean
        or (
            isinstance(r.flo_version_prefix, str)
            and r.flo_version_prefix.strip()
            and sel_clean.startswith(r.flo_version_prefix.strip().lstrip("v"))
        )
    ]
    if matched_bnk and all(not r.is_active for r in matched_bnk):
        return "BNK release is inactive"

    return None


class BnkUpgradePlanMixin:
    """
    Mixin providing upgrade pre-checks and plan generation.

    Expects the host class to provide:
        - self.db  (SQLAlchemy Session)
    """

    def _run_pre_checks(
        self,
        bnk_install: dict,
        cluster_info: dict,
        current_version: str | None,
        target_version: str,
        resolved_release: Any = None,
    ) -> list[dict]:
        """Run pre-upgrade validation checks."""
        checks = []
        raw_db = getattr(self, "db", None)
        db: Session | None = raw_db if isinstance(raw_db, Session) else None

        install_shape = bnk_install.get("install_shape", "flo")
        flo_info_init = bnk_install.get("flo") or {}
        helm_rel_init = flo_info_init.get("helm_release") or {}

        rel = resolved_release if resolved_release is not None else getattr(self, "_active_resolved_release", None)
        if rel is None and (db is not None or is_unpinned_track_selector(target_version)):
            rel = resolve_upgrade_target_release(db, target_version)

        inactive_reason = _find_inactive_upgrade_target_reason(db, target_version, rel)
        if inactive_reason:
            checks.append(
                {
                    "name": "release_catalog_active",
                    "label": "Release Catalog Active",
                    "status": "fail",
                    "detail": inactive_reason,
                    "critical": True,
                }
            )

        effective_target_version = target_version
        if rel is not None:
            bom_ver = extract_chart_version_for_step(
                rel,
                chart_ref=helm_rel_init.get("chart"),
                release_name=helm_rel_init.get("name"),
                install_shape=install_shape,
            )
            if bom_ver:
                effective_target_version = bom_ver
            elif is_unpinned_track_selector(target_version):
                raise ValueError(
                    f"Resolved BnkDeployableRelease '{getattr(rel, 'name', rel)}' has no BOM chart version for '{target_version}'"
                )

        # 1. BNK must be installed
        bnk_status = bnk_install.get("status", "not_installed")
        checks.append(
            {
                "name": "bnk_installed",
                "label": "BNK Installation",
                "status": "pass" if bnk_status == "installed" else "fail",
                "detail": (
                    f"BNK is {bnk_status}"
                    if bnk_status != "installed"
                    else f"BNK is installed (version {current_version or 'unknown'})"
                ),
                "critical": True,
            }
        )

        # 2. Current version must be detected — install-shape-aware (#389).
        # Version comes from FLO's pod image when present, or the Helm release
        # chart version on a helm/manual install (see
        # bnk_upgrade_service.detect_current_bnk_version). Only "detected by
        # neither method" is treated as a blocking failure.
        checks.append(
            {
                "name": "version_detected",
                "label": "Current Version Detection",
                "status": "pass" if current_version else "fail",
                "detail": (
                    f"Current version: {current_version}"
                    if current_version
                    else "Cannot detect current BNK version — checked FLO pods and Helm release chart"
                ),
                "critical": True,
            }
        )

        # 3. Target version must be different from current (or completing a split FLO/CNEInstance upgrade)
        if current_version and effective_target_version:
            is_upgrade = version_gt(effective_target_version, current_version)
            is_same = version_eq(effective_target_version, current_version)
            live_cne_mv = canonical_manifest_version(
                str((bnk_install.get("cne_instance") or {}).get("manifest_version") or "")
            )
            target_mv = (
                resolve_manifest_version_for_selector(target_version, db=db, resolved_release=rel)
                or resolve_manifest_version_for_selector(effective_target_version, db=db, resolved_release=rel)
            )
            if is_same and live_cne_mv and target_mv and version_gt(target_mv, live_cne_mv):
                checks.append(
                    {
                        "name": "version_change",
                        "label": "Version Change",
                        "status": "pass",
                        "detail": (
                            f"Complete split upgrade: FLO already at {current_version}, "
                            f"CNEInstance {live_cne_mv} → {target_mv}"
                        ),
                        "critical": True,
                    }
                )
            elif is_same:
                checks.append(
                    {
                        "name": "version_change",
                        "label": "Version Change",
                        "status": "fail",
                        "detail": f"Target version ({effective_target_version}) is the same as current ({current_version})",
                        "critical": True,
                    }
                )
            elif not is_upgrade:
                checks.append(
                    {
                        "name": "version_change",
                        "label": "Version Change (Downgrade)",
                        "status": "warn",
                        "detail": f"Target version ({effective_target_version}) is older than current ({current_version}). This is a downgrade.",
                        "critical": False,
                    }
                )
            else:
                checks.append(
                    {
                        "name": "version_change",
                        "label": "Version Change",
                        "status": "pass",
                        "detail": f"Upgrade: {current_version} → {effective_target_version}",
                        "critical": True,
                    }
                )

        # 4. BNK health should be healthy
        # Scan values can be explicit None (K8s API returns null, not missing
        # keys) so `.get(k, {})` isn't enough — use `or {}` / `or []`.
        bnk_install.get("health")
        flo_info = bnk_install.get("flo") or {}
        tmm_info = bnk_install.get("tmm") or {}

        flo_running = flo_info.get("running", 0)
        flo_pods = flo_info.get("pods", 0)
        tmm_running = tmm_info.get("running", 0)
        tmm_pods = tmm_info.get("pods", 0)

        if install_shape == "helm":
            # FLO isn't part of a direct-helm/manual install — its absence
            # isn't a health signal here (mirrors bnk/health.py's rollup gate).
            checks.append(
                {
                    "name": "flo_health",
                    "label": "FLO Health",
                    "status": "pass",
                    "detail": "FLO not used on a helm/manual install (install shape: helm) — check skipped",
                    "critical": False,
                }
            )
        else:
            checks.append(
                {
                    "name": "flo_health",
                    "label": "FLO Health",
                    "status": "pass" if flo_running == flo_pods and flo_pods > 0 else "warn",
                    "detail": f"FLO pods: {flo_running}/{flo_pods} running",
                    "critical": False,
                }
            )
        checks.append(
            {
                "name": "tmm_health",
                "label": "TMM Health",
                "status": "pass" if tmm_running == tmm_pods and tmm_pods > 0 else "warn",
                "detail": f"TMM pods: {tmm_running}/{tmm_pods} running",
                "critical": False,
            }
        )

        # 5. VLANs / 2.4+ Infra readiness
        vlans = bnk_install.get("vlans") or []
        crds_info = bnk_install.get("crds") if isinstance(bnk_install.get("crds"), dict) else {}
        has_gateway_24 = bool(crds_info.get("has_gateway_24"))
        cne_inst = bnk_install.get("cne_instance") or {}
        if has_gateway_24 and len(vlans) == 0:
            cne_name = cne_inst.get("name")
            cne_ok = bool(cne_name) or bnk_status == "installed"
            checks.append(
                {
                    "name": "vlans_programmed",
                    "label": "Infra / CNEInstance Readiness",
                    "status": "pass" if cne_ok else "warn",
                    "detail": (
                        f"Infra / CNEInstance '{cne_name}' ready (BNK 2.4+ Gateway API networking)"
                        if cne_name
                        else "Infra / CNEInstance ready (BNK 2.4+ Gateway API networking)"
                        if cne_ok
                        else "No ready Infra / CNEInstance detected on BNK 2.4+ cluster"
                    ),
                    "critical": False,
                }
            )
        else:
            all_programmed = all(v.get("programmed", False) for v in vlans) if vlans else True
            checks.append(
                {
                    "name": "vlans_programmed",
                    "label": "VLAN Status",
                    "status": "pass" if all_programmed else "warn",
                    "detail": (
                        f"All {len(vlans)} VLANs programmed"
                        if all_programmed
                        else "Some VLANs not programmed — upgrade may cause transient connectivity loss"
                    ),
                    "critical": False,
                }
            )

        # 6. Kubernetes version compatibility
        k8s_version_str = cluster_info.get("version", "")
        lookup_ver = getattr(rel, "bnk_manifest_version", None) or effective_target_version
        target_info = get_known_version_info(lookup_ver, db=db)
        if target_info and k8s_version_str:
            # Extract major.minor from k8s version
            k8s_match = re.match(r"v?(\d+\.\d+)", k8s_version_str)
            if k8s_match:
                k8s_ver = k8s_match.group(1)
                min_k8s = target_info.get("min_k8s", "1.29")
                max_k8s = target_info.get("max_k8s", "1.33")

                # Numeric (major, minor) comparison, not lexical string compare (#390) —
                # "1.30" <= "1.9" is True lexically, and "1.36" mis-sorts against "1.31".
                k8s_tuple = parse_version(k8s_ver)
                min_tuple = parse_version(min_k8s)
                max_tuple = parse_version(max_k8s)

                if k8s_tuple < min_tuple:
                    status = "fail"
                    critical = True
                    detail = (
                        f"K8s {k8s_ver} is older than the minimum supported version ({min_k8s}) for target BNK version"
                    )
                elif k8s_tuple > max_tuple:
                    # Newer-than-tested is a warning, not a hard fail — k8s is
                    # backward-compatible for BNK's purposes.
                    status = "warn"
                    critical = False
                    detail = f"K8s {k8s_ver} is newer than the validated range ({min_k8s}-{max_k8s}) — likely compatible but not explicitly tested"
                else:
                    status = "pass"
                    critical = True
                    detail = f"K8s {k8s_ver} is compatible with target BNK version (requires {min_k8s}-{max_k8s})"

                checks.append(
                    {
                        "name": "k8s_compat",
                        "label": "Kubernetes Compatibility",
                        "status": status,
                        "detail": detail,
                        "critical": critical,
                    }
                )

        # 7. Helm release exists (for rollback) — install-shape-aware wording (#389).
        # On a helm/manual install this is the discovered release backing the
        # running controller/ingress, not necessarily FLO.
        helm_release = flo_info.get("helm_release") or {}
        if helm_release:
            detail = f"Helm release '{helm_release.get('name', 'flo')}' found (revision available for rollback)"
        elif install_shape == "flo":
            detail = "No Helm release found — FLO may have been installed outside BNK-Forge"
        else:
            detail = "No Helm release discovered for this install — rollback via Helm may not be available"
        checks.append(
            {
                "name": "helm_release",
                "label": "Helm Release",
                "status": "pass" if helm_release else "warn",
                "detail": detail,
                "critical": False,
            }
        )

        # 8. BNK 2.4.1+ Release Note Known Issue pre-upgrade checks (2455985-2, 2471977-2, 2569605-1)
        checks.extend(
            evaluate_bnk_241_pre_upgrade_checks(
                bnk_install,
                getattr(rel, "bnk_manifest_version", None) or target_version,
                db=db,
            )
        )

        return checks

    def generate_plan(self, upgrade_id: int) -> list[dict]:
        """Return (or rebuild if missing) the upgrade plan for an existing BnkUpgrade."""
        from models import BnkUpgrade

        upgrade = self.db.query(BnkUpgrade).filter(BnkUpgrade.id == upgrade_id).first()
        if not upgrade:
            raise ValueError(f"Upgrade {upgrade_id} not found")
        if upgrade.plan:
            return list(upgrade.plan)
        plan = self._build_plan(upgrade.from_bnk_info or {}, upgrade.to_version)
        upgrade.plan = plan
        upgrade.total_steps = len(plan)
        self.db.commit()
        return plan

    def _build_plan(
        self,
        bnk_install: dict,
        target_version: str,
        resolved_release: Any = None,
    ) -> list[dict]:
        """
        Generate an ordered upgrade plan.

        Upgrade order:
          1. Capture pre-upgrade health snapshot
          2. Upgrade FLO (Helm upgrade — deploys new CRDs, controller, TMM images)
          3. Wait for CRD migrations (FLO's crd-installer runs)
          4. Health gate: verify FLO pods ready
          5. Re-apply CNEInstance (pick up new CRD schema, trigger TMM rolling restart)
          6. Health gate: verify TMM ready (all containers)
          7. Re-apply VLANs (pick up any VLAN CRD schema changes)
          8. Re-apply GatewayClass (pick up any Gateway API changes)
          9. Post-upgrade health verification
        """
        plan = []
        step = 0

        # Install shape drives the fallback strategy below (#389) — a FLO
        # install has a well-known canonical OCI chart to fall back to; a
        # helm/manual install does not (there's no way to guess what chart
        # backs an arbitrary discovered release). Default "flo" keeps
        # fixtures/callers that don't set it explicitly on the original,
        # byte-for-byte FLO behavior.
        install_shape = bnk_install.get("install_shape", "flo")

        # Step 1: Pre-health snapshot
        step += 1
        plan.append(
            {
                "step": step,
                "action": STEP_HEALTH_GATE,
                "label": "Capture pre-upgrade health snapshot",
                "module": None,
                "phase": "pre_upgrade",
                "timeout": 30,
            }
        )

        # Step 2: Helm upgrade — FLO on a FLO install, or the discovered
        # controller/ingress Helm release on a helm/manual install. Both
        # shapes read the same bnk_install["flo"]["helm_release"] slot;
        # on a helm/manual install this is the release the scanner actually
        # discovered (e.g. an ingress controller chart), not FLO.
        flo_info = bnk_install.get("flo") or {}
        helm_release = flo_info.get("helm_release") or {}
        raw_chart = helm_release.get("chart")
        raw_chart_name = helm_release.get("chart_name")
        flo_namespace = helm_release.get("namespace")
        release_name = helm_release.get("name")
        cne_info = bnk_install.get("cne_instance") or {}

        # Degrade gracefully when the Helm secret couldn't be decoded at all.
        # On a FLO install, always resolve flo_chart as a clean OCI URL
        # (oci://<registry_uri>/charts/<chart_name>) — never pass a decoded
        # "<chart_name>-<version>" label directly to `helm upgrade`.
        chart_ref_fallback = False
        namespace_fallback = False
        if install_shape == "flo":
            chart_decoded = bool(raw_chart or raw_chart_name)
            if isinstance(raw_chart, str) and raw_chart.startswith("oci://"):
                flo_chart = raw_chart
            elif isinstance(raw_chart, str) and (
                raw_chart.startswith(("http://", "https://")) or "/" in raw_chart
            ):
                flo_chart = raw_chart
            else:
                raw_reg = (cne_info.get("registry_uri") or "repo.f5.com").strip()
                registry_uri = re.sub(r"^(?:oci|https?)://", "", raw_reg).rstrip("/") or "repo.f5.com"
                chart_name = (
                    (raw_chart_name if isinstance(raw_chart_name, str) and raw_chart_name.strip() else None)
                    or _normalize_chart_key(raw_chart)
                    or (_normalize_chart_key(release_name) if release_name else None)
                    or "f5-lifecycle-operator"
                )
                flo_chart = f"oci://{registry_uri}/charts/{chart_name}"
            if not chart_decoded:
                chart_ref_fallback = True
                logger.warning(
                    "FLO helm_release could not be decoded — falling back to %s.",
                    flo_chart,
                )
        else:
            flo_chart = raw_chart
            if not flo_chart:
                chart_ref_fallback = True
                logger.warning(
                    "Helm release chart missing for install_shape=%s — no fallback chart available.",
                    install_shape,
                )
        if not flo_namespace:
            namespace_fallback = True
            if install_shape == "flo":
                flo_namespace = "f5-cne-core"
                logger.warning(
                    "FLO helm_release.namespace missing — falling back to %s.",
                    flo_namespace,
                )
            else:
                logger.warning(
                    "Helm release namespace missing for install_shape=%s — no fallback namespace available.",
                    install_shape,
                )

        if chart_ref_fallback or namespace_fallback:
            missing_fields = []
            if chart_ref_fallback:
                missing_fields.append(
                    f"chart (using fallback: {flo_chart})" if flo_chart else "chart (no fallback available)"
                )
            if namespace_fallback:
                missing_fields.append(
                    f"namespace (using fallback: {flo_namespace})"
                    if flo_namespace
                    else "namespace (no fallback available)"
                )
            step += 1
            plan.append(
                {
                    "step": step,
                    "action": "warn",
                    "label": "Helm release reference could not be fully read",
                    "module": None,
                    "phase": "pre_upgrade",
                    "detail": (
                        "The installed Helm release secret could not be fully decoded "
                        f"(missing: {', '.join(missing_fields)}). "
                        + (
                            "The plan uses a best-effort fallback. If this cluster uses an "
                            "airgapped registry, override the chart reference before executing."
                            if install_shape == "flo"
                            else "This install shape has no well-known chart to fall back to — "
                            "confirm the chart/namespace before executing this step."
                        )
                    ),
                    "severity": "warn",
                    "timeout": 0,
                }
            )

        raw_db = getattr(self, "db", None)
        db: Session | None = raw_db if isinstance(raw_db, Session) else None
        rel = resolved_release if resolved_release is not None else getattr(self, "_active_resolved_release", None)
        if rel is None and (db is not None or is_unpinned_track_selector(target_version)):
            rel = resolve_upgrade_target_release(db, target_version)

        inactive_reason = _find_inactive_upgrade_target_reason(db, target_version, rel)
        if inactive_reason:
            raise ValueError(inactive_reason)

        resolved_chart_version = target_version
        bom_charts: dict[str, str] = {}
        if rel is not None:
            bom_charts = extract_bom_chart_versions(rel)
            exact_ver = extract_chart_version_for_step(
                rel,
                chart_ref=flo_chart,
                release_name=release_name,
                install_shape=install_shape,
            )
            if not exact_ver:
                raise ValueError(
                    f"BnkDeployableRelease '{getattr(rel, 'name', rel)}' has no BOM version for chart '{flo_chart or release_name or 'f5-lifecycle-operator'}'"
                )
            resolved_chart_version = exact_ver

        if is_unpinned_track_selector(resolved_chart_version):
            raise ValueError(
                f"Refusing to build Helm upgrade step with unpinned version selector '{resolved_chart_version}'"
            )

        step += 1
        helm_step_dict: dict[str, Any] = {
            "step": step,
            "action": STEP_HELM_UPGRADE,
            "label": f"Upgrade {'FLO' if install_shape == 'flo' else (release_name or 'BNK release')} to {resolved_chart_version}",
            "module": "bnk/flo",
            "release_name": release_name or "flo",
            "namespace": flo_namespace,
            "chart": flo_chart,
            "version": resolved_chart_version,
            "phase": "flo_upgrade",
            "timeout": 600,
        }
        if rel is not None:
            helm_step_dict["resolved_deployable_release_id"] = getattr(rel, "id", None)
            helm_step_dict["resolved_bnk_version"] = getattr(rel, "bnk_manifest_version", None)
            helm_step_dict["chart_versions"] = bom_charts
        plan.append(helm_step_dict)

        # Optional additional per-chart Helm releases declared in bnk_install["helm_releases"]
        extra_releases = bnk_install.get("helm_releases")
        if rel is not None and isinstance(extra_releases, list) and bom_charts:
            primary_name = release_name or "flo"
            for extra_rel in extra_releases:
                if not isinstance(extra_rel, dict):
                    continue
                ex_name = extra_rel.get("name")
                ex_ns = extra_rel.get("namespace") or flo_namespace
                ex_chart = extra_rel.get("chart")
                if not ex_name or ex_name == primary_name or not ex_chart:
                    continue
                ex_ver = extract_chart_version_for_step(
                    rel,
                    chart_ref=ex_chart,
                    release_name=ex_name,
                    install_shape="helm",
                )
                if not ex_ver:
                    continue
                step += 1
                plan.append(
                    {
                        "step": step,
                        "action": STEP_HELM_UPGRADE,
                        "label": f"Upgrade {ex_name} to {ex_ver}",
                        "module": f"bnk/{ex_name}",
                        "release_name": ex_name,
                        "namespace": ex_ns,
                        "chart": ex_chart,
                        "version": ex_ver,
                        "resolved_deployable_release_id": getattr(rel, "id", None),
                        "resolved_bnk_version": getattr(rel, "bnk_manifest_version", None),
                        "phase": "chart_upgrade",
                        "timeout": 300,
                    }
                )

        # Step 3: Health gate — FLO pods ready (controller rolls only after CNEInstance update)
        step += 1
        plan.append(
            {
                "step": step,
                "action": STEP_HEALTH_GATE,
                "label": "Verify FLO pods healthy",
                "module": None,
                "phase": "flo_health",
                "checks": ["flo_pods_ready"],
                "timeout": 120,
            }
        )

        # Step 4: Re-apply CNEInstance BEFORE crd_wait so FLO reconciles manifestVersion and creates CNEManifest
        # cne_instance is explicit None on a helm/manual scan (no CNEInstance
        # CR), so `.get(k, {})` isn't enough — the key exists with value None.
        cne = bnk_install.get("cne_instance") or {}
        if cne.get("name"):
            step += 1
            cne_step: dict[str, Any] = {
                "step": step,
                "action": STEP_MANIFEST_APPLY,
                "label": "Re-apply CNEInstance (triggers TMM rolling restart)",
                "module": "bnk/cneinstance",
                "phase": "cneinstance_update",
                "timeout": 300,
            }
            canon_mv = (
                resolve_manifest_version_for_selector(target_version, db=db, resolved_release=rel)
                or resolve_manifest_version_for_selector(resolved_chart_version, db=db, resolved_release=rel)
            )
            if canon_mv and parse_version(canon_mv) >= (2, 4):
                cne_step["manifest_version"] = canon_mv
            elif rel is not None and getattr(rel, "bnk_manifest_version", None):
                cne_step["manifest_version"] = canonical_manifest_version(
                    str(rel.bnk_manifest_version)
                )
            plan.append(cne_step)

        # Step 5: Wait for CRD migration & FLO-generated CNEManifest
        step += 1
        plan.append(
            {
                "step": step,
                "action": STEP_CRD_WAIT,
                "label": "Wait for CRD installer to complete",
                "module": None,
                "phase": "crd_migration",
                "timeout": 180,
            }
        )

        # Step 6: Health gate — Controller + TMM ready (realistic 10m image pull + rolling restart timeout)
        step += 1
        plan.append(
            {
                "step": step,
                "action": STEP_HEALTH_GATE,
                "label": "Verify TMM pods healthy (all containers ready)",
                "module": None,
                "phase": "tmm_health",
                "checks": ["controller_pods_ready", "tmm_pods_ready", "tmm_containers_ready"],
                "timeout": 600,
            }
        )

        # Step 7: Re-apply VLANs (pick up CRD schema changes)
        vlans = bnk_install.get("vlans") or []
        if vlans:
            step += 1
            plan.append(
                {
                    "step": step,
                    "action": STEP_MANIFEST_APPLY,
                    "label": "Re-apply VLANs (pick up CRD schema changes)",
                    "module": "bnk/bnk-vlans",
                    "phase": "vlans_update",
                    "timeout": 120,
                }
            )

        # Step 8: Re-apply GatewayClass
        step += 1
        plan.append(
            {
                "step": step,
                "action": STEP_MANIFEST_APPLY,
                "label": "Re-apply GatewayClass",
                "module": "bnk/bnk-gatewayclass",
                "phase": "gatewayclass_update",
                "timeout": 60,
            }
        )

        # Step 9: Post-upgrade health verification
        step += 1
        plan.append(
            {
                "step": step,
                "action": STEP_HEALTH_GATE,
                "label": "Post-upgrade health verification",
                "module": None,
                "phase": "post_upgrade",
                "checks": [
                    "flo_pods_ready",
                    "controller_pods_ready",
                    "tmm_pods_ready",
                    "tmm_containers_ready",
                    "vlans_programmed",
                    "gatewayclass_accepted",
                ],
                "timeout": 180,
            }
        )

        return plan
