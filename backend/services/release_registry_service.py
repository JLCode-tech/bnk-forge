"""
Release Registry Service — BNK GA resolution (issue #217).

Provides registry-driven GA label resolution for FLO chart versions,
replacing the hardcoded _VERSION_RANGES in bnk_upgrade_service.py.

The registry (bnk_releases table) is the single source of truth for:
  - GA label (e.g. "BNK 2.3 GA")
  - FLO version prefix / range bounds
  - Kubernetes compatibility
  - Provenance / source citations

Resolution priority:
  1. flo_version_prefix match (installed_flo.startswith(prefix + "."))
  2. flo_version_min/max range match (parsed tuple comparison)
  3. manifest_version match (exact string — less commonly available)

The service also provides sync_from_oci() which annotates OCI-observed tags
against registry rows without overwriting curated clouddocs rows.
"""

import logging
import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from models.bnk_deployable_release import BnkDeployableRelease
from models.bnk_release import BnkRelease
from models.enums import ReleaseSourceType
from services.bnk_compatibility_service import BnkCompatibilityService
from services.bnk_upgrade_service import parse_version

logger = logging.getLogger(__name__)


@dataclass
class GaInfo:
    """Resolved GA metadata for a FLO chart version."""

    label: str
    manifest_version: str | None
    min_k8s: str | None
    max_k8s: str | None
    source_type: str
    source_url: str | None
    release_id: int


class ReleaseRegistryService:
    """
    Registry-driven BNK GA resolution service.

    Usage:
        service = ReleaseRegistryService(db)
        info = service.resolve_ga(flo_version="2.21.13-0.0.28")
        # → GaInfo(label="BNK 2.3 GA", ...)
    """

    def __init__(self, db: Session) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def resolve_ga(
        self,
        flo_version: str | None = None,
        manifest_version: str | None = None,
    ) -> GaInfo | None:
        """
        Resolve BNK GA metadata from a manifest version or FLO chart version.

        Resolution priority:
          1. exact `manifest_version` match on active `BnkRelease` (and base version)
          2. exact `flo_version` match on active `BnkDeployableRelease` linked to active `BnkRelease`
          3. `flo_version_prefix` match sorted by longest prefix descending
          4. `flo_version_min`/`flo_version_max` range match
        """
        active_releases = (
            self.db.query(BnkRelease)
            .filter(BnkRelease.is_active == True)  # noqa: E712
            .order_by(BnkRelease.id.asc())
            .all()
        )

        # Pass 1: exact manifest_version (and base X.Y.Z without build suffix)
        if manifest_version:
            mv_clean = manifest_version.strip()
            from utils.release_identity import release_line

            for rel in active_releases:
                if rel.manifest_version and release_line(rel.manifest_version) == release_line(mv_clean):
                    return self._to_ga_info(rel)

        if flo_version:
            fv = flo_version.lstrip("v").strip()

            # Pass 2: exact flo_version on BnkDeployableRelease
            dep_rows = (
                self.db.query(BnkDeployableRelease)
                .filter(BnkDeployableRelease.is_active == True)  # noqa: E712
                .all()
            )
            rel_by_id = {rel.id: rel for rel in active_releases}
            from utils.release_identity import release_line

            matching_lines = {release_line(dep.bnk_manifest_version) for dep in dep_rows
                              if (dep.flo_version or '').lstrip('v').strip() == fv}
            if len(matching_lines) > 1:
                ga_lines = {line for line in matching_lines if '-ehf-' not in line.lower()}
                dep_rows = [dep for dep in dep_rows if release_line(dep.bnk_manifest_version) in ga_lines] if len(ga_lines) == 1 else []
            for dep in dep_rows:
                if (dep.flo_version or "").lstrip("v").strip() == fv:
                    if dep.bnk_release_id and dep.bnk_release_id in rel_by_id:
                        rel = rel_by_id[dep.bnk_release_id]
                        dep_base = BnkCompatibilityService.strip_build_suffix(dep.bnk_manifest_version)
                        compat = BnkCompatibilityService.get_track_compatibility(self.db, dep_base)
                        return GaInfo(
                            label=rel.ga_label,
                            manifest_version=dep.bnk_manifest_version or rel.manifest_version,
                            min_k8s=compat.get("k8s_min") or rel.min_k8s,
                            max_k8s=compat.get("k8s_max") or rel.max_k8s,
                            source_type=rel.source_type,
                            source_url=rel.source_url,
                            release_id=rel.id,
                        )

            # Pass 3: prefix match sorted by longest prefix descending
            prefix_candidates = sorted(
                (rel for rel in active_releases if rel.flo_version_prefix),
                key=lambda r: ('-ehf-' not in (r.manifest_version or '').lower(), len((r.flo_version_prefix or "").lstrip("v"))),
                reverse=True,
            )
            for rel in prefix_candidates:
                if self._prefix_matches(fv, rel.flo_version_prefix):
                    return self._to_ga_info(rel)

            # Pass 4: range match (flo_version_min / flo_version_max)
            parsed = parse_version(fv)
            for rel in active_releases:
                if rel.flo_version_min and rel.flo_version_max:
                    lo = parse_version(rel.flo_version_min)
                    hi = parse_version(rel.flo_version_max)
                    if lo <= parsed < hi:
                        return self._to_ga_info(rel)

        return None

    def get_track_currency(self, installed_version: str | None) -> dict[str, Any] | None:
        """Compare an installed BNK version against newest known patch in its track."""
        base_ver = BnkCompatibilityService.strip_build_suffix(installed_version)
        if not base_ver:
            return None
        track = BnkCompatibilityService.extract_minor_track(base_ver)
        if not track:
            return None

        matrix = BnkCompatibilityService.load_matrix(self.db)
        candidates: set[str] = {base_ver}
        for ver_key in (matrix.get("release_notes") or {}):
            stripped = BnkCompatibilityService.strip_build_suffix(ver_key)
            if stripped and '-ehf-' not in ver_key.lower() and BnkCompatibilityService.extract_minor_track(stripped) == track:
                candidates.add(stripped)
        for dep in (
            self.db.query(BnkDeployableRelease)
            .filter(BnkDeployableRelease.is_active == True)  # noqa: E712
            .all()
        ):
            stripped = BnkCompatibilityService.strip_build_suffix(dep.bnk_manifest_version)
            if stripped and '-ehf-' not in dep.bnk_manifest_version.lower() and BnkCompatibilityService.extract_minor_track(stripped) == track:
                candidates.add(stripped)
        for rel in (
            self.db.query(BnkRelease)
            .filter(BnkRelease.is_active == True)  # noqa: E712
            .all()
        ):
            stripped = BnkCompatibilityService.strip_build_suffix(rel.manifest_version)
            if stripped and '-ehf-' not in (rel.manifest_version or '').lower() and BnkCompatibilityService.extract_minor_track(stripped) == track:
                candidates.add(stripped)

        latest_in_track = max(candidates, key=parse_version)
        upgrade_available = parse_version(latest_in_track) > parse_version(base_ver)
        return {
            "installed_version": base_ver,
            "track": track,
            "latest_in_track": latest_in_track,
            "upgrade_recommended": upgrade_available,
            "installed_note": BnkCompatibilityService.get_release_note(self.db, base_ver),
            "latest_note": BnkCompatibilityService.get_release_note(self.db, latest_in_track),
        }

    def sync_bnk_releases_from_entries(
        self, entries: list[dict], *, oci_tag: str | None = None
    ) -> dict[str, int]:
        """Ensure active BnkRelease rows exist for parsed OCI manifest entries."""
        created = 0
        updated = 0
        for entry in entries:
            mv = str(entry.get("manifest_version") or "").strip()
            comp = entry.get("component_versions") or {}
            flo = str(comp.get("charts/f5-lifecycle-operator") or "").lstrip("v").strip()
            if not mv or not flo:
                continue
            base_ver = BnkCompatibilityService.strip_build_suffix(mv) or mv
            from utils.release_identity import effective_manifest_version, release_line

            effective_mv = effective_manifest_version(mv, oci_tag if len(entries) == 1 else None)
            line = release_line(effective_mv)
            compat = BnkCompatibilityService.get_track_compatibility(self.db, base_ver)
            ga_label = f"BNK {line} {'EHF' if '-ehf-' in line else 'GA'}"
            flo_prefix = "-".join(flo.split(".")[:3]) if "-" in flo else ".".join(flo.split(".")[:2])
            if "-" in flo:
                # e.g. 2.30.0-0.11.8 -> exact patch prefix 2.30.0-0.11.8 (or preserve existing)
                flo_prefix = flo

            from utils.catalog_lifecycle import lock_catalog_identity

            lock_catalog_identity(self.db, f"bnk-registry:{ga_label}")
            existing = (
                self.db.query(BnkRelease)
                .filter(BnkRelease.ga_label == ga_label)
                .order_by(BnkRelease.id.asc())
                .first()
            )
            if existing is None:
                self.db.add(
                    BnkRelease(
                        ga_label=ga_label,
                        product_line="BNK",
                        flo_version_prefix=flo_prefix,
                        flo_version_min=flo,
                        flo_version_max=None,
                        manifest_version=effective_mv,
                        min_k8s=compat.get("k8s_min"),
                        max_k8s=compat.get("k8s_max"),
                        source_type=ReleaseSourceType.OCI,
                        notes=f"Synced from FAR OCI manifest {effective_mv} (FLO {flo})",
                        is_active=True,
                    )
                )
                created += 1
            else:
                changed = False
                from services.bare_metal.release_source_oci import _tag_sort_key

                # Install-base rows represent a release line; exact recipes remain
                # one-per-build in BnkDeployableRelease. Keep the newest known
                # representative deterministically, regardless of sync order.
                if existing.manifest_version != effective_mv and (
                    not existing.manifest_version
                    or _tag_sort_key(effective_mv) > _tag_sort_key(existing.manifest_version)
                ):
                    existing.manifest_version = effective_mv
                    if not existing.notes or existing.notes.startswith("Synced from FAR OCI manifest"):
                        existing.notes = f"Synced from FAR OCI manifest {effective_mv} (FLO {flo})"
                    changed = True
                old_prefix = existing.flo_version_prefix
                if old_prefix and old_prefix != flo_prefix:
                    import re

                    prior_parts = re.split(r'[-.]', old_prefix.lstrip('v'))
                    new_parts = re.split(r'[-.]', flo_prefix)
                    common = 0
                    for left, right in zip(prior_parts, new_parts, strict=False):
                        if left != right:
                            break
                        common += 1
                    if common >= 2:
                        # Slice at complete segments, preserving '.' vs '-' delimiters.
                        shared = re.match(r'(?:[^.-]+[.-]){' + str(common - 1) + r'}[^.-]+', old_prefix.lstrip('v')).group()
                        if old_prefix != shared:
                            existing.flo_version_prefix = shared
                            changed = True
                elif not old_prefix:
                    existing.flo_version_prefix = flo_prefix
                    changed = True
                if not existing.flo_version_min or parse_version(flo) < parse_version(existing.flo_version_min):
                    existing.flo_version_min = flo
                    changed = True
                if compat.get("k8s_min") and existing.min_k8s != compat.get("k8s_min"):
                    existing.min_k8s = compat.get("k8s_min")
                    changed = True
                if compat.get("k8s_max") and existing.max_k8s != compat.get("k8s_max"):
                    existing.max_k8s = compat.get("k8s_max")
                    changed = True
                # Operator deactivation survives registry refresh.
                if changed:
                    updated += 1
        if created + updated > 0:
            self.db.flush()
        return {"created": created, "updated": updated}

    def get_or_create_observed(self, flo_version: str) -> int:
        """
        Return the id of an observed BnkRelease row for this exact FLO chart version.

        Dedup-guarded: if an observed row with flo_version_min == flo_version already
        exists it is returned as-is; otherwise a new row is inserted.  The new row is
        inactive (is_active=False) with no prefix or manifest so it never matches
        resolve_ga() (which filters is_active=True).

        Call this only after resolve_ga() returned None — i.e. the version is not
        covered by any known active release line.  Source type = OBSERVED (not OCI).
        """
        from utils.catalog_lifecycle import lock_catalog_identity

        lock_catalog_identity(self.db, f"observed:{flo_version}")
        existing = (
            self.db.query(BnkRelease)
            .filter(
                BnkRelease.source_type == ReleaseSourceType.OBSERVED,
                BnkRelease.flo_version_min == flo_version,
            )
            .order_by(BnkRelease.id.asc())
            .first()
        )
        if existing:
            return existing.id

        row = BnkRelease(
            ga_label=f"Observed FLO {flo_version}",
            product_line="BNK",
            flo_version_prefix=None,
            flo_version_min=flo_version,
            flo_version_max=None,
            manifest_version=None,
            source_type=ReleaseSourceType.OBSERVED,
            notes=f"Auto-observed on cluster scan: FLO chart version {flo_version}",
            is_active=False,
        )
        self.db.add(row)
        self.db.flush()
        return row.id

    def list_releases(self, active_only: bool = True) -> list[BnkRelease]:
        """Return all (or active-only) release rows, newest-first by ga_label."""
        q = self.db.query(BnkRelease)
        if active_only:
            q = q.filter(BnkRelease.is_active == True)  # noqa: E712
        return q.order_by(BnkRelease.ga_label.desc()).all()

    def sync_from_oci(self, oci_tags: list[str]) -> dict:
        """
        Annotate OCI-observed FLO tags against the registry.

        For each tag that matches an active registry row, ensures there is at
        most one OCI-source row recording when it was observed.  Curated
        clouddocs rows are never overwritten.

        Returns a summary dict: {"matched": int, "unmatched": int, "upserted": int}.
        """
        matched = 0
        unmatched = 0
        upserted = 0

        for tag in oci_tags:
            info = self.resolve_ga(flo_version=tag)
            if info is None:
                unmatched += 1
                logger.debug(f"OCI tag {tag!r} does not match any registry row")
                continue

            matched += 1
            # Check if an OCI row already records this exact tag
            existing = (
                self.db.query(BnkRelease)
                .filter(
                    BnkRelease.source_type == ReleaseSourceType.OCI,
                    BnkRelease.flo_version_min == tag,
                )
                .first()
            )
            if existing:
                continue  # already recorded

            # Record this observed tag as an OCI-source row (non-curated)
            oci_row = BnkRelease(
                ga_label=info.label,
                product_line="BNK",
                flo_version_prefix=None,
                flo_version_min=tag,
                flo_version_max=None,
                source_type=ReleaseSourceType.OCI,
                notes=f"OCI-observed tag from repo.f5.com/charts/f5-lifecycle-operator: {tag}",
                is_active=False,  # observed rows are inactive by default
            )
            self.db.add(oci_row)
            upserted += 1

        self.db.flush()
        return {"matched": matched, "unmatched": unmatched, "upserted": upserted}

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _prefix_matches(flo_version: str, prefix: str) -> bool:
        """
        Return True if flo_version matches prefix on a version/build boundary.

        Handles both "v"-stripped and raw versions.
        E.g.: "2.21.13-0.0.28" matches prefix "2.21"
              "2.30.0-0.11.8"  matches prefix "2.30.0-0.11" and "2.30"
        """
        fv = flo_version.lstrip("v")
        pfx = prefix.lstrip("v")
        return fv == pfx or bool(re.match(r"^" + re.escape(pfx) + r"[.\-]", fv))

    @staticmethod
    def _to_ga_info(rel: BnkRelease) -> GaInfo:
        return GaInfo(
            label=rel.ga_label,
            manifest_version=rel.manifest_version,
            min_k8s=rel.min_k8s,
            max_k8s=rel.max_k8s,
            source_type=rel.source_type,
            source_url=rel.source_url,
            release_id=rel.id,
        )
