"""
BNK Upgrade Workflow Service — Sprint 8.2

Orchestrates BNK platform upgrades with:
  1. Pre-upgrade validation (health, prerequisites, version compatibility)
  2. Upgrade plan generation (ordered steps with dependency awareness)
  3. Rolling execution (FLO → wait → CNEInstance → components) with health gates
  4. Post-upgrade health verification
  5. Rollback on failure

The upgrade sequence follows BNK's dependency chain:
  FLO (Helm upgrade) → CNEInstance (manifest re-apply) → VLANs/GatewayClass (manifest re-apply)

Plan + validation logic is in bnk_upgrade_plan_service.py (BnkUpgradePlanMixin).
Execution + rollback logic is in bnk_upgrade_execution_service.py (BnkUpgradeExecutionMixin).

ENG-006: This service retains its own db.commit() calls because upgrade
execution is a long-running multi-step process that commits after each step
to persist progress. Intermediate commits are required so that if the process
crashes, the upgrade state accurately reflects how far it got.

FLO is the only Helm chart — upgrading FLO's version deploys new CRDs,
new TMM images, and new controller versions. CNEInstance and downstream
manifests are re-applied to pick up any schema changes in the new CRDs.
"""

import base64
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime

import requests
from sqlalchemy.orm import Session

from core.encryption import decrypt_value
from core.errors import AppError
from models import BnkUpgrade, KubernetesCluster, ProjectSecret
from models.enums import BnkUpgradeStatus
from services.cluster_scanner import ClusterScanner

logger = logging.getLogger(__name__)


# ==============================================================
# Version helpers
# ==============================================================


def parse_version(v: str) -> tuple[int, ...]:
    """
    Parse a FLO version string to a comparable numeric tuple.

    Handles formats like:
      v1.198.4-0.1.36  → (1, 198, 4, 0, 1, 36)
      1.198.4           → (1, 198, 4)
      v2.0.0            → (2, 0, 0)
    """
    v = v.lstrip("v")
    parts = re.split(r"[-.]", v)
    result = []
    for p in parts:
        try:
            result.append(int(p))
        except ValueError:
            break
    return tuple(result) if result else (0,)


def version_gt(a: str, b: str) -> bool:
    """Return True if version a > version b."""
    return parse_version(a) > parse_version(b)


def version_eq(a: str, b: str) -> bool:
    """Return True if version a == version b."""
    return parse_version(a) == parse_version(b)


# ==============================================================
# Version metadata — maps FLO chart version ranges to BNK GA releases.
#
# BNK ≥ 2.2 adopted a new FLO chart versioning scheme: `2.x.x` (e.g.
# 2.9.27 for BNK 2.2, 2.21.13 for BNK 2.3).  BNK ≤ 2.1 used the legacy
# `v1.19x.x` scheme (e.g. v1.198.4-0.1.36 for BNK 2.1).
#
# This is NOT a version picker list.  Versions come from the OCI
# registry at runtime.  This map provides human-friendly labels
# and K8s compatibility info so the UI can show
# "BNK 2.3 GA" instead of "2.21.13-0.0.28".
#
# Sources:
#   BNK 2.3 — IBM-F5 ibmcloud_schematics_bigip_next_for_kubernetes_2_3_flo
#              manifest 2.3.0 + live-observed FLO 2.21.13 on a known-2.3 cluster
#   BNK 2.2 — docs/DPU_DEPLOY_ANALYSIS.md (cites clouddocs BNK 2.2) + live FLO 2.9.27
#   BNK 2.1 — docs/DPU_DEPLOY_ANALYSIS.md + existing tests (FLO v1.198.x)
#   BNK 2.0 — clouddocs 2.0 release notes (FLO v1.197.x / v1.7.8 era)
#
# Add new entries here when F5 publishes a new BNK GA release.
# Keep them sorted newest-first — first match wins.
# ==============================================================


@dataclass
class _VersionRange:
    """Maps a FLO chart version range to a BNK GA label."""

    min_version: tuple[int, ...]  # inclusive lower bound (parsed)
    max_version: tuple[int, ...]  # exclusive upper bound (parsed)
    label: str
    min_k8s: str
    max_k8s: str


# Ranges are checked in order — first match wins.
# Keep them sorted newest-first so the most recent match is found first.
_VERSION_RANGES: list[_VersionRange] = [
    # BNK 2.4.3 — FLO chart v2.30.0-0.11.8+
    _VersionRange(
        min_version=parse_version("2.30.0-0.11.8"),
        max_version=parse_version("3.0.0"),
        label="BNK 2.4.3 GA",
        min_k8s="1.32",
        max_k8s="1.35",
    ),
    # BNK 2.4.1 — FLO chart v2.30.0-0.11.x (and legacy 2.30.1+ refs)
    _VersionRange(
        min_version=parse_version("2.30.0-0.11"),
        max_version=parse_version("2.30.0-0.11.8"),
        label="BNK 2.4.1 GA",
        min_k8s="1.32",
        max_k8s="1.35",
    ),
    # BNK 2.4 — FLO chart 2.30.0.x (prefix 2.30.0)
    # Source: CloudDocs BNK 2.4.0 GA release notes (FLO v2.30.0-0.5.2)
    _VersionRange(
        min_version=parse_version("2.30.0"),
        max_version=parse_version("2.30.0-0.11"),
        label="BNK 2.4 GA",
        min_k8s="1.32",
        max_k8s="1.35",
    ),
    # BNK 2.3 — FLO chart 2.21.x (new 2.x.x scheme)
    # Source: IBM-F5 manifest 2.3.0 + live FLO 2.21.13 on a known-2.3 cluster
    _VersionRange(
        min_version=parse_version("2.20.0"),
        max_version=parse_version("2.30.0"),
        label="BNK 2.3 GA",
        min_k8s="1.30",
        # Upstream-validated through 1.31; widened to 1.33 to cover real-world
        # EKS/GKE/kind clusters (#390 — k8s is backward-compatible for BNK's
        # purposes). Anything newer than max_k8s is a warning, not a hard fail
        # (see bnk_upgrade_plan_service._run_pre_checks k8s_compat check).
        max_k8s="1.33",
    ),
    # BNK 2.2 — FLO chart 2.9.x (new 2.x.x scheme)
    # Source: docs/DPU_DEPLOY_ANALYSIS.md + live FLO 2.9.27
    _VersionRange(
        min_version=parse_version("2.0.0"),
        max_version=parse_version("2.20.0"),
        label="BNK 2.2 GA",
        min_k8s="1.30",
        max_k8s="1.33",  # widened per #390, see BNK 2.3 GA comment above
    ),
    # BNK 2.1.x — FLO chart v1.198.x (legacy v1.19x.x scheme)
    # Source: docs/DPU_DEPLOY_ANALYSIS.md + existing tests
    _VersionRange(
        min_version=parse_version("v1.198.0"),
        max_version=parse_version("v1.199.0"),
        label="BNK 2.1 GA",
        min_k8s="1.26",
        max_k8s="1.29",
    ),
    # BNK 2.1.0 / 2.1.1 legacy FLO v1.199.x was mis-assigned in earlier code;
    # clouddocs lists 2.1.0 and 2.1.1 as separate GAs, both under v1.198.x.
    # BNK 2.0 (SPK era) — FLO chart v1.197.x and below
    # Source: clouddocs 2.0 release notes
    _VersionRange(
        min_version=parse_version("v1.0.0"),
        max_version=parse_version("v1.198.0"),
        label="BNK 2.0",
        min_k8s="1.25",
        max_k8s="1.28",
    ),
]


BNK_241_KNOWN_ISSUES: dict[str, dict[str, str]] = {
    "2455985-2": {
        "id": "2455985-2",
        "name": "crd_migration_2455985_2",
        "label": "Metrics CRD API Group Migration (ID 2455985-2)",
        "summary": "metrics.f5.net → metrics.f5.com CRD migration",
        "workaround": (
            "Backup and delete legacy metrics.f5.net Scrape/ScrapeClass/ScrapeTemplate "
            "CRs and CRDs before upgrading to BNK 2.4.1, then recreate under metrics.f5.com/v1alpha1."
        ),
    },
    "2471977-2": {
        "id": "2471977-2",
        "name": "gslb_crd_conflict_2471977_2",
        "label": "GSLB Instance CRD v1alpha1 → v1 Conflict (ID 2471977-2)",
        "summary": "f5-big-gslb-instances v1alpha1 → v1 CRD conflict",
        "workaround": (
            "Delete legacy v1alpha1 f5-big-gslb-instances CRDs/CRs prior to FLO v2.30.0-0.11.x (BNK 2.4.1+) upgrade "
            "and re-apply under k8s.f5net.com/v1."
        ),
    },
    "2569605-1": {
        "id": "2569605-1",
        "name": "license_jwks_2569605_1",
        "label": "Connected License JWKS ConfigMap Requirement (ID 2569605-1)",
        "summary": "Connected License.spec.jwksConfigMapRef requirement",
        "workaround": (
            "Ensure connected-mode License CRs specify spec.jwksConfigMapRef pointing to "
            "the F5 JWKS public key ConfigMap before upgrading to BNK 2.4.1."
        ),
    },
}


_UNPINNED_TRACK_RE = re.compile(r"^v?\d+\.\d+(?:\.x)?$", re.IGNORECASE)
_CANONICAL_BNK_24_RE = re.compile(r"^(?:bnk-|v)?(2\.(?:[4-9]|1\d)\.\d+|[3-9]\.\d+\.\d+)(?:[-+].*)?$")
_DEFAULT_FAR_HOST = "repo.f5.com"


def canonical_manifest_version(version: str | None) -> str:
    """Strip build suffixes on BNK 2.4+ manifest versions (e.g. '2.4.3-3.3175.0-0.0.671' -> '2.4.3').

    Legacy 2.3.x full build tags and FLO 2.20+/2.30+ chart versions pass through unchanged.
    """
    if not version or not isinstance(version, str):
        return ""
    cleaned = version.strip()
    m = _CANONICAL_BNK_24_RE.match(cleaned)
    return m.group(1) if m else cleaned


def is_unpinned_track_selector(version: str | None) -> bool:
    """Return True when *version* is a dynamic track selector ('2.4', '2.4.x', 'latest') rather than a concrete chart version."""
    if not version or not isinstance(version, str):
        return False
    cleaned = version.strip()
    if not cleaned:
        return False
    return cleaned.lower() == "latest" or bool(_UNPINNED_TRACK_RE.match(cleaned))


def _normalize_chart_key(chart_ref: str | None) -> str | None:
    if not chart_ref or not isinstance(chart_ref, str):
        return None
    base = chart_ref.strip().rstrip("/").rsplit("/", 1)[-1]
    if ":" in base:
        base = base.split(":", 1)[0]
    m = re.match(r"^([A-Za-z0-9_.-]+?)-\d+\.\d+\.\d+(?:-[\w.]+)?$", base)
    if m:
        base = m.group(1)
    if base == "flo":
        return "f5-lifecycle-operator"
    return base or None


def extract_bom_chart_versions(rel: object) -> dict[str, str]:
    """Extract normalized {chart_name: chart_version} BOM map from a BnkDeployableRelease."""
    if rel is None:
        return {}
    raw = getattr(rel, "components_json", None)
    if not isinstance(raw, dict):
        raw = getattr(rel, "full_manifest", None)
    charts: dict[str, str] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k == "oci_manifest_digest":
                continue
            if k == "charts" and isinstance(v, dict):
                for ck, cv in v.items():
                    norm = _normalize_chart_key(str(ck))
                    if norm and isinstance(cv, str) and cv.strip():
                        charts[norm] = cv.strip()
            elif k == "helm_charts" and isinstance(v, list):
                for entry in v:
                    if isinstance(entry, dict):
                        norm = _normalize_chart_key(str(entry.get("name") or ""))
                        ver = str(entry.get("version") or "").strip()
                        if norm and ver:
                            charts[norm] = ver
            elif isinstance(v, str) and v.strip():
                k_str = str(k).strip()
                if k_str.startswith("charts/"):
                    norm = _normalize_chart_key(k_str[len("charts/") :])
                    if norm:
                        charts[norm] = v.strip()
                elif not k_str.startswith("images/"):
                    norm = _normalize_chart_key(k_str)
                    if norm:
                        charts[norm] = v.strip()
    flo_ver = getattr(rel, "flo_version", None)
    if (
        "f5-lifecycle-operator" not in charts
        and isinstance(flo_ver, str)
        and flo_ver.strip()
        and not is_unpinned_track_selector(flo_ver)
    ):
        charts["f5-lifecycle-operator"] = flo_ver.strip()
    return charts


def extract_chart_version_for_step(
    rel: object,
    *,
    chart_ref: str | None = None,
    release_name: str | None = None,
    install_shape: str = "flo",
) -> str | None:
    """Resolve exact chart version from BnkDeployableRelease.components_json BOM."""
    charts = extract_bom_chart_versions(rel)
    if not charts:
        return None
    for candidate in (_normalize_chart_key(chart_ref), _normalize_chart_key(release_name)):
        if candidate and candidate in charts:
            return charts[candidate]
    if install_shape == "flo" and "f5-lifecycle-operator" in charts:
        return charts["f5-lifecycle-operator"]
    return None


def resolve_upgrade_target_release(db: Session | None, target_version: str | None) -> object | None:
    """Resolve a target_version selector ('2.4', 'latest', '2.4.3', or chart version) once against BnkDeployableRelease."""
    if not target_version or not isinstance(target_version, str) or not target_version.strip():
        return None
    sel = target_version.strip()
    if isinstance(db, Session):
        from services.release_lock_service import resolve_deployable_release

        rel = resolve_deployable_release(db, selector=sel, strict=False)
        if rel is None:
            from models.bnk_deployable_release import BnkDeployableRelease
            from utils.catalog_lifecycle import inactive_deployable_reason

            # Also match against non-FLO chart versions inside components_json on fully active rows
            active_rows = [
                r
                for r in (
                    db.query(BnkDeployableRelease)
                    .filter(BnkDeployableRelease.is_active.is_(True))
                    .order_by(BnkDeployableRelease.id.desc())
                    .all()
                )
                if inactive_deployable_reason(r) is None
            ]
            sel_clean = sel.lstrip("v")
            for cand in active_rows:
                c_map = extract_bom_chart_versions(cand)
                if any(v.lstrip("v") == sel_clean for v in c_map.values()):
                    rel = cand
                    break
        if rel is None and is_unpinned_track_selector(sel):
            raise ValueError(
                f"Cannot resolve unpinned BNK release selector '{sel}' — no matching active BnkDeployableRelease found"
            )
        return rel

    if is_unpinned_track_selector(sel):
        raise ValueError(f"Cannot resolve unpinned BNK release selector '{sel}' without catalog database")
    return None


def is_bnk_241_target(target_version: str | None, db: Session | None = None) -> bool:
    """Return True when target_version maps to BNK 2.4.1+ GA (dynamic BOM/release-aware)."""
    if not target_version:
        return False
    cleaned = target_version.lstrip("v").strip()
    if cleaned.lower() == "latest" or cleaned in {"2.4", "2.4.x"}:
        return True
    if isinstance(db, Session):
        try:
            rel = resolve_upgrade_target_release(db, target_version)
            if rel is not None and getattr(rel, "bnk_manifest_version", None):
                if parse_version(str(rel.bnk_manifest_version)) >= (2, 4, 1):
                    return True
        except Exception:
            pass
    m_bnk = re.match(r"^(?:bnk-)?(\d+\.\d+\.\d+)", cleaned)
    if m_bnk and parse_version(m_bnk.group(1)) >= (2, 4, 1) and parse_version(m_bnk.group(1))[0] == 2 and parse_version(m_bnk.group(1))[1] >= 4:
        return True
    info = get_known_version_info(target_version, db=db)
    if info and isinstance(info.get("label"), str):
        lbl_match = re.search(r"BNK\s+(\d+\.\d+(?:\.\d+)?)", info["label"])
        if lbl_match and parse_version(lbl_match.group(1)) >= (2, 4, 1):
            return True
    return False


def evaluate_bnk_241_pre_upgrade_checks(
    bnk_install: dict,
    target_version: str | None,
    db: Session | None = None,
) -> list[dict]:
    """
    Evaluate BNK 2.4.1+ Release Note Known Issue pre-upgrade checks:
      - 2455985-2: metrics.f5.net -> metrics.f5.com CRD migration
      - 2471977-2: f5-big-gslb-instances v1alpha1 -> v1 CRD conflict
      - 2569605-1: connected License.spec.jwksConfigMapRef requirement
    """
    if not is_bnk_241_target(target_version, db=db):
        return []

    checks: list[dict] = []
    crds = bnk_install.get("crds") or []
    crd_names = {(c.get("name", "") if isinstance(c, dict) else str(c)).lower() for c in crds}

    # 1. Known Issue 2455985-2: metrics.f5.net -> metrics.f5.com CRD migration
    has_legacy_metrics = bool(
        bnk_install.get("legacy_metrics_f5_net") or any(name.endswith(".metrics.f5.net") for name in crd_names)
    )
    issue_metrics = BNK_241_KNOWN_ISSUES["2455985-2"]
    checks.append(
        {
            "name": issue_metrics["name"],
            "issue_id": "2455985-2",
            "label": issue_metrics["label"],
            "status": "warn" if has_legacy_metrics else "pass",
            "detail": (
                f"Legacy metrics.f5.net CRDs detected — {issue_metrics['workaround']}"
                if has_legacy_metrics
                else "No legacy metrics.f5.net CRDs detected"
            ),
            "critical": False,
        }
    )

    # 2. Known Issue 2471977-2: f5-big-gslb-instances v1alpha1 -> v1 CRD conflict
    has_gslb_v1alpha1 = bool(
        bnk_install.get("gslb_v1alpha1_present") or "f5-big-gslb-instances.k8s.f5net.com" in crd_names
    )
    issue_gslb = BNK_241_KNOWN_ISSUES["2471977-2"]
    checks.append(
        {
            "name": issue_gslb["name"],
            "issue_id": "2471977-2",
            "label": issue_gslb["label"],
            "status": "warn" if has_gslb_v1alpha1 else "pass",
            "detail": (
                f"f5-big-gslb-instances CRD detected — {issue_gslb['workaround']}"
                if has_gslb_v1alpha1
                else "No legacy v1alpha1 f5-big-gslb-instances CRDs detected"
            ),
            "critical": False,
        }
    )

    # 3. Known Issue 2569605-1: connected License.spec.jwksConfigMapRef requirement
    raw_licenses: list[dict] = []
    if isinstance(bnk_install.get("license"), dict) and bnk_install["license"]:
        raw_licenses.append(bnk_install["license"])
    if isinstance(bnk_install.get("licenses"), list):
        raw_licenses.extend(x for x in bnk_install["licenses"] if isinstance(x, dict) and x)

    missing_connected_jwks = False
    jwks_configured = False
    for lic in raw_licenses:
        lic_spec = lic.get("spec") if isinstance(lic.get("spec"), dict) else {}
        mode_val = str(lic.get("mode") or lic_spec.get("mode") or "").strip().lower()
        is_disconnected = mode_val in {"disconnected", "jwt", "offline"} or bool(
            lic_spec.get("jwtSecretRef") or lic_spec.get("licenseSecretRef")
        )
        is_connected = mode_val == "connected" or (
            bool(lic_spec)
            and not is_disconnected
            and (
                mode_val == ""
                or bool(
                    lic_spec.get("connected")
                    or lic_spec.get("registrationKey")
                    or lic_spec.get("digitalAssetId")
                    or lic_spec.get("apiKeySecretRef")
                    or lic_spec.get("jwksConfigMapRef")
                )
            )
        )
        if is_connected:
            if lic_spec.get("jwksConfigMapRef"):
                jwks_configured = True
            else:
                missing_connected_jwks = True

    issue_license = BNK_241_KNOWN_ISSUES["2569605-1"]
    checks.append(
        {
            "name": issue_license["name"],
            "issue_id": "2569605-1",
            "label": issue_license["label"],
            "status": "warn" if missing_connected_jwks else "pass",
            "detail": (
                f"Connected-mode License CR missing jwksConfigMapRef — {issue_license['workaround']}"
                if missing_connected_jwks
                else "License.spec.jwksConfigMapRef is configured for BNK 2.4.1+ connected mode"
                if jwks_configured
                else "No connected-mode License CR missing jwksConfigMapRef detected"
            ),
            "critical": False,
        }
    )

    return checks


def detect_current_bnk_version(bnk_install: dict) -> str | None:
    """
    Detect the currently-installed BNK version, install-shape-aware (#389).

    Resolution order (first hit wins):
      1. FLO pod image version (the FLO/deploy-flow install).
      2. Helm release chart version string, e.g. ``"f5ingress-2.21.13"`` ->
         ``"2.21.13"`` (``"{chart_name}-{chart_version}"`` per
         scanner/fetch.py:_fetch_helm_releases).
      3. Discovered controller (f5ingress) pod image tag — the robust signal
         on a helm/manual install, where the Helm release secret often carries
         only a revision (``version: "4"``) and no chart version.
      4. Discovered TMM pod image tag (secondary fallback).

    Both (3) and (4) come from the scanner's controller/tmm image extraction
    (scanner/bnk_install.py:_extract_image_version).
    """
    flo_info = bnk_install.get("flo", {})
    flo_version = flo_info.get("version")
    if flo_version:
        return flo_version

    helm_release = flo_info.get("helm_release") or {}
    chart_ver = helm_release.get("chart_version")
    if isinstance(chart_ver, str) and chart_ver.strip():
        return chart_ver.strip()
    chart = helm_release.get("chart") or ""
    match = re.search(r"-(\d+\.\d+\.\d+(?:[-+][\w.]+)?)$", chart)
    if match:
        return match.group(1)

    # controller/tmm .version fields carry raw image tags (e.g. v14.59.1-0.0.70),
    # not chart versions — they cannot be reliably compared to BNK release versions.
    # Return None here; callers should treat None as "version unknown".
    return None


def get_known_version_info(version: str, db: Session | None = None) -> dict | None:
    """
    Lookup BNK GA metadata for a BNK release selector or FLO/component chart version.

    Queries BnkDeployableRelease / BnkRelease dynamically when a SQLAlchemy Session
    is provided, falling back to _VERSION_RANGES when the DB is absent or unseeded.
    """
    if not version:
        return None

    if isinstance(db, Session):
        try:
            from models.bnk_release import BnkRelease
            from services.bnk_compatibility_service import BnkCompatibilityService
            from services.release_registry_service import ReleaseRegistryService

            reg = ReleaseRegistryService(db)
            ga_info = reg.resolve_ga(flo_version=version, manifest_version=version)
            if ga_info is not None:
                return {
                    "label": ga_info.label,
                    "min_k8s": ga_info.min_k8s or "1.30",
                    "max_k8s": ga_info.max_k8s or "1.35",
                }

            rel = resolve_upgrade_target_release(db, version)
            if rel is not None:
                dep_base = BnkCompatibilityService.strip_build_suffix(getattr(rel, "bnk_manifest_version", "") or "")
                compat = BnkCompatibilityService.get_track_compatibility(db, dep_base) if dep_base else {}
                linked_rel = (
                    db.get(BnkRelease, rel.bnk_release_id)
                    if getattr(rel, "bnk_release_id", None) is not None
                    else None
                )
                label = (
                    linked_rel.ga_label
                    if linked_rel is not None and linked_rel.ga_label
                    else f"BNK {dep_base or rel.bnk_manifest_version} GA"
                )
                return {
                    "label": label,
                    "min_k8s": compat.get("k8s_min") or (linked_rel.min_k8s if linked_rel else None) or "1.32",
                    "max_k8s": compat.get("k8s_max") or (linked_rel.max_k8s if linked_rel else None) or "1.35",
                }
        except Exception as exc:
            logger.debug("Dynamic release metadata lookup skipped for %r: %s", version, exc)

    parsed = parse_version(version)
    if len(parsed) >= 2 and parsed[0] == 2 and 3 <= parsed[1] <= 8:
        if parsed[1] == 3:
            return {"label": "BNK 2.3 GA", "min_k8s": "1.30", "max_k8s": "1.33"}
        patch_num = parsed[2] if len(parsed) >= 3 else 0
        label = (
            f"BNK 2.{parsed[1]} GA"
            if patch_num == 0
            else f"BNK 2.{parsed[1]}.{patch_num} GA"
        )
        return {"label": label, "min_k8s": "1.32", "max_k8s": "1.35"}

    for vr in _VERSION_RANGES:
        if vr.min_version <= parsed < vr.max_version:
            return {
                "label": vr.label,
                "min_k8s": vr.min_k8s,
                "max_k8s": vr.max_k8s,
            }
    return None


def resolve_manifest_version_for_selector(
    selector: str | None,
    db: Session | None = None,
    resolved_release: object | None = None,
) -> str:
    """Resolve canonical BNK manifestVersion (e.g. '2.4.3') from a release row, FLO chart tag, or selector."""
    if resolved_release is not None and getattr(resolved_release, "bnk_manifest_version", None):
        return canonical_manifest_version(str(resolved_release.bnk_manifest_version))
    if not selector or not isinstance(selector, str) or not selector.strip():
        return ""
    sel = selector.strip()
    if isinstance(db, Session):
        try:
            from services.release_registry_service import ReleaseRegistryService

            ga = ReleaseRegistryService(db).resolve_ga(flo_version=sel, manifest_version=sel)
            if ga is not None and ga.manifest_version:
                return canonical_manifest_version(ga.manifest_version)
        except Exception:
            pass
        try:
            rel = resolve_upgrade_target_release(db, sel)
            if rel is not None and getattr(rel, "bnk_manifest_version", None):
                return canonical_manifest_version(str(rel.bnk_manifest_version))
        except Exception:
            pass

    known = get_known_version_info(sel, db=db)
    if known and isinstance(known.get("label"), str):
        m_lbl = re.search(r"BNK\s+(\d+\.\d+(?:\.\d+)?)", known["label"])
        if m_lbl:
            ver_s = m_lbl.group(1)
            if ver_s.count(".") == 1 and parse_version(ver_s) >= (2, 4):
                ver_s = f"{ver_s}.0"
            return canonical_manifest_version(ver_s)

    parsed = parse_version(sel)
    if len(parsed) >= 2 and parsed[0] == 2 and parsed[1] <= 8:
        return canonical_manifest_version(sel)
    return ""


def is_split_flo_state(
    flo_version: str | None,
    cne_manifest_version: str | None,
    db: Session | None = None,
) -> tuple[bool, str, str]:
    """Return (is_split, canonical_cne_mv, canonical_flo_mv) when CNEInstance lags behind FLO."""
    canon_cne = canonical_manifest_version(cne_manifest_version)
    canon_flo = resolve_manifest_version_for_selector(flo_version, db=db)
    if canon_cne and canon_flo and version_gt(canon_flo, canon_cne):
        return True, canon_cne, canon_flo
    return False, canon_cne, canon_flo


# ==============================================================
# Upgrade step types
# ==============================================================

STEP_HELM_UPGRADE = "helm_upgrade"
STEP_MANIFEST_APPLY = "manifest_apply"
STEP_HEALTH_GATE = "health_gate"
STEP_CRD_WAIT = "crd_wait"


# ==============================================================
# BnkUpgradeService
# ==============================================================

# Import mixins — done here (after module-level constants) to avoid circular imports
from services.bnk_upgrade_execution_service import BnkUpgradeExecutionMixin
from services.bnk_upgrade_plan_service import BnkUpgradePlanMixin


class BnkUpgradeService(BnkUpgradePlanMixin, BnkUpgradeExecutionMixin):
    """
    Orchestrates BNK platform upgrades.

    Plan + validation provided by BnkUpgradePlanMixin.
    Execution + rollback provided by BnkUpgradeExecutionMixin.

    Usage:
        service = BnkUpgradeService(db)
        upgrade = service.create_upgrade(cluster_id, target_version, user="admin")
        plan = service.generate_plan(upgrade.id)
        # (async) service.execute_upgrade(upgrade.id, on_output=callback)
    """

    def __init__(self, db: Session):
        self.db = db

    # ----------------------------------------------------------
    # Create + Pre-validate
    # ----------------------------------------------------------

    def create_upgrade(
        self,
        cluster_id: int,
        target_version: str,
        user: str = "user",
    ) -> BnkUpgrade:
        """
        Create a new upgrade record and run pre-upgrade validation.

        Returns the BnkUpgrade with pre_checks populated.
        Status will be 'ready' if all critical checks pass, 'failed' otherwise.
        """
        cluster = self.db.query(KubernetesCluster).filter(KubernetesCluster.id == cluster_id).first()
        if not cluster:
            raise ValueError(f"Cluster {cluster_id} not found")

        # Check for an existing non-terminal upgrade.
        # - Planned-but-not-started (PLANNING / READY): supersede by cancelling the old one,
        #   then proceed to create the new plan. Re-clicking "Validate & Plan" just works.
        # - Actively executing (IN_PROGRESS / HEALTH_CHECK / ROLLING_BACK): cannot clobber —
        #   raise 409 with upgrade_id + status so the FE can offer a Cancel action.
        _SUPERSEDABLE = {BnkUpgradeStatus.PLANNING, BnkUpgradeStatus.READY}
        _EXECUTING = {BnkUpgradeStatus.IN_PROGRESS, BnkUpgradeStatus.HEALTH_CHECK, BnkUpgradeStatus.ROLLING_BACK}
        existing = (
            self.db.query(BnkUpgrade)
            .filter(
                BnkUpgrade.cluster_id == cluster_id,
                BnkUpgrade.status.in_([*_SUPERSEDABLE, *_EXECUTING]),
            )
            .first()
        )
        if existing:
            if existing.status in _EXECUTING:
                raise AppError(
                    code="UPGRADE_IN_PROGRESS",
                    message="An upgrade is currently running. Cancel it before starting a new plan.",
                    status_code=409,
                    details={"upgrade_id": existing.id, "status": str(existing.status)},
                )
            # Supersedable — mark the old plan cancelled and continue.
            existing.status = BnkUpgradeStatus.CANCELLED
            existing.completed_at = datetime.now(UTC)
            self.db.flush()

        # Reuse recent cluster.bnk_info / scan (<60s) when cne_instance is populated to prevent 30s+ 504s
        scan_data = self._get_recent_cluster_scan(cluster, max_age_seconds=60)
        if scan_data is None:
            scanner = ClusterScanner(self.db)
            try:
                scan_data = scanner.scan(cluster_id)
            except Exception as e:
                raise RuntimeError(f"Failed to scan cluster: {e}")
            self._persist_recent_cluster_scan(cluster, scan_data)

        bnk_install = scan_data.get("bnk_install", {})
        current_version = detect_current_bnk_version(bnk_install)
        cluster_info = scan_data.get("cluster_info", {})

        # Resolve selector once against BnkDeployableRelease when catalog rows exist.
        # Do NOT stamp cluster.deployable_release_id here — only upon verified upgrade completion.
        resolved_release = resolve_upgrade_target_release(self.db, target_version)

        # Create upgrade record
        upgrade = BnkUpgrade(
            cluster_id=cluster_id,
            project_id=cluster.project_id,
            from_version=current_version,
            to_version=target_version,
            from_bnk_info=bnk_install,
            status=BnkUpgradeStatus.PLANNING,
            triggered_by=user,
        )
        self.db.add(upgrade)
        self.db.flush()  # Get ID

        self._active_resolved_release = resolved_release
        try:
            # Run pre-upgrade checks
            checks = self._run_pre_checks(
                bnk_install=bnk_install,
                cluster_info=cluster_info,
                current_version=current_version,
                target_version=target_version,
            )
            upgrade.pre_checks = checks

            # Determine if all critical checks passed
            critical_failures = [c for c in checks if c["status"] == "fail" and c.get("critical", True)]
            upgrade.pre_check_passed = len(critical_failures) == 0

            if upgrade.pre_check_passed:
                # Generate upgrade plan
                plan = self._build_plan(bnk_install, target_version)
                upgrade.plan = plan
                upgrade.total_steps = len(plan)
                upgrade.status = BnkUpgradeStatus.READY
            else:
                upgrade.status = BnkUpgradeStatus.FAILED
                upgrade.error_message = "; ".join(c["detail"] for c in critical_failures)
        finally:
            self._active_resolved_release = None

        self.db.commit()
        self.db.refresh(upgrade)
        return upgrade

    # Pre-checks, plan building, execution, and rollback provided by mixins:
    #   BnkUpgradePlanMixin: _run_pre_checks(), _build_plan()
    #   BnkUpgradeExecutionMixin: execute_upgrade(), _execute_*, rollback()

    # ----------------------------------------------------------
    # Queries
    # ----------------------------------------------------------

    def get_upgrade(self, upgrade_id: int) -> BnkUpgrade | None:
        """Get a single upgrade record."""
        return self.db.query(BnkUpgrade).filter(BnkUpgrade.id == upgrade_id).first()

    def list_upgrades(
        self,
        cluster_id: int,
        limit: int = 20,
    ) -> list[BnkUpgrade]:
        """List upgrade history for a cluster."""
        return (
            self.db.query(BnkUpgrade)
            .filter(BnkUpgrade.cluster_id == cluster_id)
            .order_by(BnkUpgrade.created_at.desc())
            .limit(limit)
            .all()
        )

    def cancel_upgrade(self, upgrade_id: int) -> BnkUpgrade:
        """Cancel a pending/ready upgrade."""
        upgrade = self.db.query(BnkUpgrade).filter(BnkUpgrade.id == upgrade_id).first()
        if not upgrade:
            raise ValueError(f"Upgrade {upgrade_id} not found")

        if upgrade.status not in (BnkUpgradeStatus.PLANNING, BnkUpgradeStatus.READY):
            raise ValueError(f"Cannot cancel upgrade in status '{upgrade.status}'")

        upgrade.status = BnkUpgradeStatus.CANCELLED
        upgrade.completed_at = datetime.now(UTC)
        self.db.commit()
        return upgrade

    @staticmethod
    def _parse_iso_utc(raw_ts: object) -> datetime | None:
        if isinstance(raw_ts, datetime):
            return raw_ts.replace(tzinfo=UTC) if raw_ts.tzinfo is None else raw_ts
        if isinstance(raw_ts, str) and raw_ts.strip():
            try:
                parsed = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
            except ValueError:
                return None
        return None

    def _get_recent_cluster_scan(
        self,
        cluster: KubernetesCluster | None,
        max_age_seconds: int = 60,
    ) -> dict | None:
        """Return recent (<60s) scan payload with populated cne_instance to avoid 30s+ synchronous rescans."""
        if cluster is None:
            return None
        now = datetime.now(UTC)
        last_synced = self._parse_iso_utc(getattr(cluster, "last_synced_at", None))
        candidates: list[tuple[dict | None, dict | None, datetime | None]] = []

        direct_bnk = getattr(cluster, "bnk_info", None)
        if isinstance(direct_bnk, dict):
            bi = direct_bnk.get("bnk_install") if isinstance(direct_bnk.get("bnk_install"), dict) else direct_bnk
            ci = direct_bnk.get("cluster_info") if isinstance(direct_bnk.get("cluster_info"), dict) else None
            ts = (
                self._parse_iso_utc(direct_bnk.get("refreshed_at") or direct_bnk.get("scanned_at"))
                or self._parse_iso_utc((direct_bnk.get("scan_metadata") or {}).get("scanned_at") if isinstance(direct_bnk.get("scan_metadata"), dict) else None)
                or last_synced
            )
            candidates.append((bi, ci, ts))

        meta = getattr(cluster, "meta_data", None)
        if isinstance(meta, dict):
            ls = meta.get("last_scan")
            if isinstance(ls, dict) and isinstance(ls.get("bnk_install"), dict):
                ts = (
                    self._parse_iso_utc((ls.get("scan_metadata") or {}).get("scanned_at") if isinstance(ls.get("scan_metadata"), dict) else None)
                    or self._parse_iso_utc(ls.get("scanned_at"))
                    or last_synced
                )
                candidates.append((ls["bnk_install"], ls.get("cluster_info") if isinstance(ls.get("cluster_info"), dict) else None, ts))
            m_bnk = meta.get("bnk_info")
            if isinstance(m_bnk, dict):
                bi = m_bnk.get("bnk_install") if isinstance(m_bnk.get("bnk_install"), dict) else m_bnk
                ci = m_bnk.get("cluster_info") if isinstance(m_bnk.get("cluster_info"), dict) else None
                ts = self._parse_iso_utc(m_bnk.get("refreshed_at") or meta.get("bnk_info_refreshed_at")) or last_synced
                candidates.append((bi, ci, ts))

        for bnk_inst, clust_info, ts_dt in candidates:
            if not isinstance(bnk_inst, dict) or ts_dt is None:
                continue
            cne_inst = bnk_inst.get("cne_instance")
            if not isinstance(cne_inst, dict) or not (cne_inst.get("name") or cne_inst.get("manifest_version")):
                continue
            if (now - ts_dt).total_seconds() <= max_age_seconds:
                ver_fallback = getattr(cluster, "version", None)
                resolved_ci = clust_info or ({"version": ver_fallback} if isinstance(ver_fallback, str) else {})
                return {"bnk_install": bnk_inst, "cluster_info": resolved_ci}
        return None

    def _persist_recent_cluster_scan(self, cluster: KubernetesCluster | None, scan_data: dict) -> None:
        """Persist fresh scan snapshot onto cluster.meta_data when backed by a real ORM row."""
        raw_db = getattr(self, "db", None)
        if cluster is None or not isinstance(raw_db, Session) or not isinstance(scan_data, dict):
            return
        raw_meta = getattr(cluster, "meta_data", None)
        if raw_meta is not None and not isinstance(raw_meta, dict):
            return
        try:
            from sqlalchemy.orm.attributes import flag_modified

            meta = dict(raw_meta or {})
            meta["last_scan"] = scan_data
            if isinstance(scan_data.get("bnk_install"), dict):
                meta["bnk_info"] = scan_data["bnk_install"]
                meta["bnk_info_refreshed_at"] = datetime.now(UTC).isoformat()
            cluster.meta_data = meta
            flag_modified(cluster, "meta_data")
            raw_db.flush()
        except Exception as exc:
            logger.debug("Skipping scan metadata cache write for cluster %s: %s", getattr(cluster, "id", None), exc)

    def get_available_versions(self, cluster_id: int | None = None) -> tuple[list[dict], str | None]:
        """
        Return available BNK versions, preferring DB-cached BnkDeployableRelease metadata
        before falling back to synchronous remote OCI registry queries or static GA ranges.
        """
        if cluster_id is None:
            return [], "No cluster specified — cannot query OCI registry"

        db_obj = getattr(self, "db", None)
        if isinstance(db_obj, Session):
            db_versions = self._get_fallback_versions(db=db_obj)
            if db_versions and any(v.get("source") == "catalog" for v in db_versions):
                return db_versions, None

        try:
            versions = self._fetch_oci_versions(cluster_id)
            if versions:
                return versions, None
        except Exception as e:
            logger.warning(f"Failed to fetch versions from OCI registry: {e}")

        # Registry unavailable and no catalog rows — fall back to known versions
        fallback = self._get_fallback_versions()
        if fallback:
            logger.info(f"Using {len(fallback)} known BNK versions as fallback (OCI registry unavailable)")
            return (
                fallback,
                "OCI registry unavailable — showing known BNK versions. Configure cne_pull_secret for exact chart versions.",
            )
        return [], "No versions available — OCI registry unreachable and no known versions defined"

    @staticmethod
    def _get_fallback_versions(db: Session | None = None) -> list[dict]:
        """
        Return available BNK release versions from BnkDeployableRelease / BnkRelease when
        seeded in DB, falling back to _VERSION_RANGES only when DB is absent or has 0 rows.
        """
        if isinstance(db, Session):
            try:
                from models.bnk_deployable_release import BnkDeployableRelease
                from models.bnk_release import BnkRelease
                from services.bnk_compatibility_service import BnkCompatibilityService
                from utils.catalog_lifecycle import inactive_deployable_reason

                dep_rows = [
                    r
                    for r in (
                        db.query(BnkDeployableRelease)
                        .filter(BnkDeployableRelease.is_active.is_(True))
                        .all()
                    )
                    if inactive_deployable_reason(r) is None
                ]
                if dep_rows:
                    rel_by_id = {
                        r.id: r
                        for r in db.query(BnkRelease).filter(BnkRelease.is_active.is_(True)).all()
                    }
                    sorted_deps = sorted(
                        dep_rows,
                        key=lambda r: parse_version(r.bnk_manifest_version or r.flo_version or ""),
                        reverse=True,
                    )
                    catalog_entries: list[dict] = []
                    for dep in sorted_deps:
                        charts = extract_bom_chart_versions(dep)
                        flo_ver = charts.get("f5-lifecycle-operator") or dep.flo_version
                        if not flo_ver:
                            continue
                        dep_base = BnkCompatibilityService.strip_build_suffix(dep.bnk_manifest_version or "")
                        compat = BnkCompatibilityService.get_track_compatibility(db, dep_base) if dep_base else {}
                        linked = rel_by_id.get(dep.bnk_release_id) if dep.bnk_release_id else None
                        label = (
                            linked.ga_label
                            if linked and linked.ga_label
                            else f"BNK {dep_base or dep.bnk_manifest_version} GA"
                        )
                        rel_date = getattr(linked, "release_date", None) if linked else None
                        catalog_entries.append(
                            {
                                "version": flo_ver,
                                "bnk_manifest_version": dep.bnk_manifest_version,
                                "deployable_release_id": dep.id,
                                "components_json": charts,
                                "label": label,
                                "release_date": (
                                    rel_date.isoformat() if hasattr(rel_date, "isoformat") else rel_date
                                ),
                                "notes": getattr(dep, "description", None) or (linked.notes if linked else None),
                                "min_k8s": compat.get("k8s_min") or (linked.min_k8s if linked else None),
                                "max_k8s": compat.get("k8s_max") or (linked.max_k8s if linked else None),
                                "source": "catalog",
                            }
                        )
                    if catalog_entries:
                        return catalog_entries
            except Exception as exc:
                logger.debug("Catalog fallback versions query skipped: %s", exc)

        fallback = []
        for vr in _VERSION_RANGES:
            # Reconstruct the version tag from the parsed min_version tuple
            # Format: v<major>.<minor>.<patch> (e.g., v1.199.0)
            parts = vr.min_version
            if len(parts) >= 3:
                tag = f"v{parts[0]}.{parts[1]}.{parts[2]}"
            elif len(parts) >= 2:
                tag = f"v{parts[0]}.{parts[1]}.0"
            else:
                continue

            fallback.append(
                {
                    "version": tag,
                    "label": vr.label,
                    "release_date": None,
                    "notes": f"Known GA release ({tag}). Exact patch versions available with OCI registry access.",
                    "min_k8s": vr.min_k8s,
                    "max_k8s": vr.max_k8s,
                    "source": "known",
                }
            )

        # Already sorted newest-first in _VERSION_RANGES
        return fallback

    @staticmethod
    def _extract_dockerconfig_credentials(
        raw_payload: str | bytes | None,
        preferred_hosts: list[str] | None = None,
    ) -> tuple[str, str, str] | None:
        """Decode raw or base64 dockerconfigjson and return (username, password, normalized_json)."""
        if not raw_payload:
            return None
        try:
            text = raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else str(raw_payload)
            text = text.strip()
            if not text.startswith("{"):
                text = base64.b64decode(text).decode("utf-8").strip()
            if not text.startswith("{"):
                text = base64.b64decode(text).decode("utf-8").strip()
            config = json.loads(text)
            auths = config.get("auths") if isinstance(config, dict) else None
            if not isinstance(auths, dict) or not auths:
                return None

            hosts = [h for h in (preferred_hosts or []) if h] + [_DEFAULT_FAR_HOST]

            def _creds_from_entry(entry: object) -> tuple[str, str] | None:
                if not isinstance(entry, dict):
                    return None
                encoded_pair = entry.get("auth")
                if isinstance(encoded_pair, str) and encoded_pair.strip():
                    decoded_pair = base64.b64decode(encoded_pair.strip()).decode("utf-8")
                    if ":" in decoded_pair:
                        u, p = decoded_pair.split(":", 1)
                        if u and p:
                            return (u, p)
                u = entry.get("username")
                p = entry.get("password")
                if isinstance(u, str) and u and isinstance(p, str) and p:
                    return (u, p)
                return None

            matched: tuple[str, str] | None = None
            matched_host: str | None = None
            for target_host in hosts:
                clean_target = re.sub(r"^(?:oci|https?)://", "", target_host).strip().rstrip("/")
                for host_key, entry_val in auths.items():
                    clean_key = re.sub(r"^(?:oci|https?)://", "", str(host_key)).strip().rstrip("/")
                    if clean_target and (clean_target in clean_key or clean_key in clean_target):
                        creds = _creds_from_entry(entry_val)
                        if creds:
                            matched = creds
                            matched_host = clean_target
                            break
                if matched:
                    break

            if matched is None and len(auths) == 1:
                only_host, only_data = next(iter(auths.items()))
                creds = _creds_from_entry(only_data)
                if creds:
                    matched = creds
                    matched_host = re.sub(r"^(?:oci|https?)://", "", str(only_host)).strip().rstrip("/")

            if matched is None:
                return None

            user_val, pass_val = matched
            b64_pair = base64.b64encode(f"{user_val}:{pass_val}".encode()).decode("ascii")
            registry_map: dict[str, dict[str, str]] = {}
            for k, v in auths.items():
                if isinstance(v, dict):
                    registry_map[str(k)] = dict(v)
            alias_set = {
                matched_host or _DEFAULT_FAR_HOST,
                _DEFAULT_FAR_HOST,
                *(
                    re.sub(r"^(?:oci|https?)://", "", h).strip().rstrip("/")
                    for h in (preferred_hosts or [])
                    if h
                ),
            }
            for host_alias in alias_set:
                if host_alias:
                    registry_map[host_alias] = dict(
                        username=user_val,
                        password=pass_val,
                        auth=b64_pair,
                    )
            return (user_val, pass_val, json.dumps(dict(auths=registry_map)))
        except Exception:
            return None

    def _get_registry_auth_bundle(
        self,
        cluster_id: int,
        registry_host: str | None = None,
    ) -> tuple[str, str, str] | None:
        """Resolve (username, password, dockerconfigjson) from ProjectSecret or in-cluster pull Secret."""
        raw_db = getattr(self, "db", None)
        if raw_db is None:
            return None

        cluster = raw_db.query(KubernetesCluster).filter(KubernetesCluster.id == cluster_id).first()
        if not cluster:
            return None

        preferred_hosts = [registry_host] if registry_host else []

        # 1. Check ProjectSecret(cne_pull_secret) first when cluster belongs to a project
        project_id = getattr(cluster, "project_id", None)
        if project_id:
            secret = (
                raw_db.query(ProjectSecret)
                .filter(
                    ProjectSecret.project_id == project_id,
                    ProjectSecret.name == "cne_pull_secret",
                    ProjectSecret.is_active,
                )
                .first()
            )
            if not secret:
                secret = (
                    raw_db.query(ProjectSecret)
                    .filter(
                        ProjectSecret.project_id == project_id,
                        ProjectSecret.target_variable_name == "cne_pull_secret",
                        ProjectSecret.is_active,
                    )
                    .first()
                )
            if secret:
                try:
                    encrypted = getattr(secret, "value_encrypted", None) or getattr(
                        secret, "file_content_encrypted", None
                    )
                    if encrypted:
                        raw_value = decrypt_value(encrypted)
                        bundle = self._extract_dockerconfig_credentials(raw_value, preferred_hosts)
                        if bundle:
                            return bundle
                except Exception as exc:
                    logger.warning("Failed to extract ProjectSecret registry credentials: %s", exc)

        # 2. Fallback: read in-cluster kubernetes.io/dockerconfigjson Secret
        try:
            from kubernetes import client as k8s_client

            from services.kubernetes_service import KubernetesService

            k8s_svc = KubernetesService(raw_db)
            api_client = k8s_svc.load_kubeconfig(cluster)
            custom_api = k8s_client.CustomObjectsApi(api_client)
            core_api = k8s_client.CoreV1Api(api_client)

            secret_names: list[str] = []
            namespaces: list[str] = []
            try:
                cne_resp = custom_api.list_cluster_custom_object(
                    group="k8s.f5.com",
                    version="v1",
                    plural="cneinstances",
                    _request_timeout=(3, 8),
                )
                for item in (cne_resp.get("items") or []):
                    if not isinstance(item, dict):
                        continue
                    cne_ns = ((item.get("metadata") or {}).get("namespace") or "").strip()
                    if cne_ns and cne_ns not in namespaces:
                        namespaces.append(cne_ns)
                    reg_spec = (item.get("spec") or {}).get("registry") or {}
                    if isinstance(reg_spec, dict):
                        reg_uri = (reg_spec.get("uri") or "").strip()
                        if reg_uri and reg_uri not in preferred_hosts:
                            preferred_hosts.append(reg_uri)
                        for ips in (reg_spec.get("imagePullSecrets") or []):
                            s_name = ips.get("name") if isinstance(ips, dict) else str(ips)
                            if isinstance(s_name, str) and s_name.strip() and s_name.strip() not in secret_names:
                                secret_names.append(s_name.strip())
            except Exception:
                pass

            for default_secret in ("far-secret", "cne-pull-secret"):
                if default_secret not in secret_names:
                    secret_names.append(default_secret)
            for default_ns in ("f5-cne-core", "f5-cne-system", "f5-utils"):
                if default_ns not in namespaces:
                    namespaces.append(default_ns)

            for ns in namespaces:
                for sec_name in secret_names:
                    try:
                        sec = core_api.read_namespaced_secret(
                            name=sec_name,
                            namespace=ns,
                            _request_timeout=(3, 8),
                        )
                    except Exception:
                        continue
                    sec_data = sec.data or {}
                    docker_cfg = sec_data.get(".dockerconfigjson") or sec_data.get("config.json")
                    bundle = self._extract_dockerconfig_credentials(docker_cfg, preferred_hosts)
                    if bundle:
                        return bundle
        except Exception as exc:
            logger.debug("In-cluster pull secret fallback skipped for cluster %s: %s", cluster_id, exc)

        return None

    def _get_registry_credentials(self, cluster_id: int) -> tuple[str, str] | None:
        """Return (username, password) for OCI registry access or None if unavailable."""
        bundle = self._get_registry_auth_bundle(cluster_id)
        if not bundle:
            return None
        return (bundle[0], bundle[1])

    def _get_registry_config_json(self, cluster_id: int, chart: str | None = None) -> str | None:
        """Return normalized dockerconfigjson string for HELM_REGISTRY_CONFIG when pulling OCI charts."""
        host: str | None = None
        if isinstance(chart, str) and chart.startswith("oci://"):
            host = chart[len("oci://") :].split("/", 1)[0].strip() or None
        bundle = self._get_registry_auth_bundle(cluster_id, registry_host=host)
        return bundle[2] if bundle else None

    def _fetch_oci_versions(self, cluster_id: int) -> list[dict]:
        """
        Fetch available FLO chart versions from the F5 OCI registry.

        Uses the OCI Distribution API:
          GET https://repo.f5.com/v2/charts/f5-lifecycle-operator/tags/list

        Returns a list of version dicts sorted newest first.
        """
        creds = self._get_registry_credentials(cluster_id)
        if not creds:
            logger.info("No registry credentials available — cannot query OCI registry")
            return []

        username, password = creds
        registry_url = "https://repo.f5.com/v2/charts/f5-lifecycle-operator/tags/list"

        try:
            resp = requests.get(
                registry_url,
                auth=(username, password),
                timeout=15,
                headers={"Accept": "application/json"},
            )

            if resp.status_code == 401:
                logger.warning("OCI registry returned 401 — cne_pull_secret may be expired")
                return []

            if resp.status_code != 200:
                logger.warning(f"OCI registry returned {resp.status_code}: {resp.text[:200]}")
                return []

            data = resp.json()
            tags = data.get("tags", [])

            if not tags:
                logger.info("OCI registry returned empty tags list")
                return []

            # Filter and sort: only version-like tags (start with v or digit)
            version_tags = [t for t in tags if re.match(r"^v?\d+\.", t)]
            version_tags.sort(key=lambda t: parse_version(t), reverse=True)

            # Build version list — prefer registry GA labels, fall back to in-code ranges
            from services.release_registry_service import ReleaseRegistryService

            registry_svc: ReleaseRegistryService | None = None
            try:
                registry_svc = ReleaseRegistryService(self.db)
            except Exception:
                pass  # DB unavailable; fall back to in-code ranges entirely

            versions = []
            for tag in version_tags:
                ga_label: str | None = None
                min_k8s: str | None = None
                max_k8s: str | None = None

                if registry_svc:
                    try:
                        ga_info = registry_svc.resolve_ga(flo_version=tag)
                        if ga_info:
                            ga_label = ga_info.label
                            min_k8s = ga_info.min_k8s
                            max_k8s = ga_info.max_k8s
                    except Exception:
                        pass

                if ga_label is None:
                    known = get_known_version_info(tag, db=self.db if isinstance(getattr(self, "db", None), Session) else None)
                    if known:
                        ga_label = known["label"]
                        min_k8s = known.get("min_k8s")
                        max_k8s = known.get("max_k8s")

                versions.append(
                    {
                        "version": tag,
                        "label": ga_label or tag,
                        "release_date": None,
                        "notes": None,
                        "min_k8s": min_k8s,
                        "max_k8s": max_k8s,
                        "source": "registry",
                    }
                )

            logger.info(f"Fetched {len(versions)} FLO versions from OCI registry")
            return versions

        except requests.exceptions.Timeout:
            logger.warning("OCI registry request timed out")
            return []
        except requests.exceptions.ConnectionError as e:
            logger.warning(f"Cannot reach OCI registry: {e}")
            return []
        except Exception as e:
            logger.warning(f"OCI registry query failed: {e}")
            return []

    def get_cluster_bnk_version(self, cluster_id: int) -> dict:
        """Get current BNK version info from cluster."""
        from services.release_registry_service import ReleaseRegistryService

        db_session = self.db if isinstance(getattr(self, "db", None), Session) else None
        cluster = (
            db_session.query(KubernetesCluster).filter(KubernetesCluster.id == cluster_id).first()
            if db_session is not None
            else None
        )
        scanner = ClusterScanner(self.db)
        scan = scanner.scan(cluster_id)
        if cluster is not None and db_session is not None:
            self._persist_recent_cluster_scan(cluster, scan)
            db_session.commit()

        bnk = scan.get("bnk_install", {})
        flo = bnk.get("flo", {})
        flo_version = detect_current_bnk_version(bnk)
        cne_inst = bnk.get("cne_instance") or {}
        cne_mv = cne_inst.get("manifest_version")
        split_state, canon_cne_mv, _ = is_split_flo_state(flo_version, cne_mv, db=db_session)

        # Prefer registry-driven GA label; when CNEInstance lags FLO, reflect CNEInstance baseline
        ga_label: str | None = None
        min_k8s: str | None = None
        max_k8s: str | None = None
        lookup_flo = None if split_state else flo_version
        lookup_mv = canon_cne_mv if split_state else None
        if lookup_flo or lookup_mv:
            try:
                registry_svc = ReleaseRegistryService(self.db)
                ga_info = registry_svc.resolve_ga(flo_version=lookup_flo, manifest_version=lookup_mv)
                if ga_info:
                    ga_label = ga_info.label
                    min_k8s = ga_info.min_k8s
                    max_k8s = ga_info.max_k8s
            except Exception as e:
                logger.debug(f"Registry GA lookup failed, falling back to in-code ranges: {e}")

            if ga_label is None:
                known = get_known_version_info(lookup_mv or lookup_flo or "", db=db_session)
                if known:
                    ga_label = known["label"]
                    min_k8s = known.get("min_k8s")
                    max_k8s = known.get("max_k8s")

        crds_info = bnk.get("crds") or {}
        gateway_api = (scan.get("prerequisites") or {}).get("gateway_api")

        return {
            "status": bnk.get("status", "not_installed"),
            "health": bnk.get("health"),
            "flo_version": flo_version,
            "manifest_version": cne_mv,
            "ga_label": ga_label,
            "min_k8s": min_k8s,
            "max_k8s": max_k8s,
            "helm_release": flo.get("helm_release"),
            "tmm_pods": bnk.get("tmm", {}),
            "vlans": bnk.get("vlans", []),
            "cne_instance": cne_inst or None,
            "api_generation": crds_info.get("api_generation"),
            "gateways": gateway_api,
        }
