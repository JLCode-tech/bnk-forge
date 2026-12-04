"""BNK deployable release CRUD and seed data (ADR-478)."""

import logging

from sqlalchemy.orm import Session

from models.bnk_deployable_release import BnkDeployableRelease
from schemas.bare_metal import DeployableReleaseListResponse, DeployableReleaseResponse

logger = logging.getLogger(__name__)


# --- Seed data ---
# Exact values from original BnkVersionProfile seed; 2.2 is default.

BNK_21_PROFILE = {
    "name": "bnk-2.1",
    "display_name": "BNK 2.1 (GA)",
    "description": "BNK 2.1 General Availability release",
    "is_default": False,
    "is_active": True,
    "source_type": "manual",
    "bnk_manifest_version": "2.1.0",
    "bnk_cr_kind": "CNEInstance",
    "flo_version": "0.9.23",
    "k8s_version": "1.29.8",
    "doca_version": "2.7.0",
    "containerd_version": "1.7.12",
    "runc_version": "1.1.12",
    "calico_version": "3.28.0",
    "cert_manager_version": "v1.14.5",
    "gateway_api_version": "1.1.0",
    "multus_version": "4.0.2",
    "sriov_version": "1.3.0",
    "storage_class_type": "local-path",
    "storage_provisioner": "rancher.io/local-path",
    "feature_flags": {"ipv6": False, "tmm_node_labels": True},
}

BNK_22_PROFILE = {
    "name": "bnk-2.2",
    "display_name": "BNK 2.2 (GA)",
    "description": "BNK 2.2 General Availability release",
    "is_default": False,
    "is_active": True,
    "source_type": "manual",
    "bnk_manifest_version": "2.2.1-3.2226.0-0.0.511",
    "bnk_cr_kind": "CNEInstance",
    "flo_version": "v2.9.27-0.3.4",
    "k8s_version": "1.30.4",
    "doca_version": "2.9.1",
    "containerd_version": "1.7.20",
    "runc_version": "1.1.13",
    "calico_version": "3.28.1",
    "cert_manager_version": "v1.15.3",
    "gateway_api_version": "1.1.0",
    "multus_version": "4.1.0",
    "sriov_version": "1.4.0",
    "storage_class_type": "local-path",
    "storage_provisioner": "rancher.io/local-path",
    "feature_flags": {"ipv6": False, "tmm_node_labels": True},
}

# BNK 2.3.1 — verified 2026-07-20 against repo.f5.com + dpubnkctl
# Full matrix in .agent-local/BNK-231-VERIFIED-MATRIX.md
# calico/multus/sriov/gateway_api carry forward from 2.2 (P2 live-pin pending)
BNK_231_RELEASE = {
    "name": "bnk-2.3.1",
    "display_name": "BNK 2.3.1 (GA)",
    "description": "BNK 2.3.1 General Availability release",
    "is_default": False,
    "is_active": True,
    "source_type": "manual",
    "bnk_manifest_version": "2.3.1-3.2598.3-0.0.304",
    "bnk_cr_kind": "CNEInstance",
    "flo_version": "v2.21.13-0.0.53",
    "k8s_version": "1.30.14",
    "doca_version": "3.2.0",
    "containerd_version": "1.7.23",
    "runc_version": "1.2.1",
    "calico_version": "3.28.1",
    "cert_manager_version": "v1.16.2",
    "gateway_api_version": "1.1.0",
    "multus_version": "4.1.0",
    "sriov_version": "1.4.0",
    "storage_class_type": "local-path",
    "storage_provisioner": "rancher.io/local-path",
    "feature_flags": {"ipv6": False, "tmm_node_labels": True},
}

# BNK 2.4.0 GA — verified against CloudDocs 2.4.0 release notes
BNK_24_RELEASE = {
    "name": "bnk-2.4",
    "display_name": "BNK 2.4 (GA)",
    "description": "BNK 2.4 General Availability release with GAIE and F5 Endpoint Picker",
    "is_default": False,
    "is_active": True,
    "source_type": "manual",
    "bnk_manifest_version": "2.4.0",  # CNEInstance spec.manifestVersion; FLO resolves bigip-k8s-manifest-2.4.0.yaml
    "bnk_cr_kind": "CNEInstance",
    "flo_version": "v2.30.0-0.5.2",
    "k8s_version": "1.32.0",
    "doca_version": "3.2.0",
    "containerd_version": "1.7.23",
    "runc_version": "1.2.1",
    "calico_version": "3.28.1",
    "cert_manager_version": "v1.16.2",
    "gateway_api_version": "1.2.0",
    "multus_version": "4.1.0",
    "sriov_version": "1.4.0",
    "storage_class_type": "local-path",
    "storage_provisioner": "rancher.io/local-path",
    "feature_flags": {
        "ipv6": True,
        "tmm_node_labels": True,
        "infra_crd": True,
        "gateway_settings": True,
        "egress_gateway": True,
        "epp_ai": True,
        "agentic_mcp": True,
        "gaie_inference": True,
        "observer_telemetry": True,
    },
}

# BNK 2.4.1 GA — verified against live FAR OCI manifest
BNK_241_RELEASE = {
    "name": "bnk-2.4.1",
    "display_name": "BNK 2.4.1 (GA)",
    "description": "BNK 2.4.1 General Availability release with LLM Gateway, CNE HA, BGP BMP, and Analytics 2.4",
    "is_default": False,
    "is_active": True,
    "source_type": "manual",
    "bnk_manifest_version": "2.4.1-3.3175.0-0.0.527",
    "bnk_cr_kind": "CNEInstance",
    "flo_version": "v2.30.0-0.11.4",
    "k8s_version": "1.33.0",
    "doca_version": "3.2.0",
    "containerd_version": "1.7.23",
    "runc_version": "1.2.1",
    "calico_version": "3.28.1",
    "cert_manager_version": "v1.16.2",
    "gateway_api_version": "1.2.0",
    "multus_version": "4.1.0",
    "sriov_version": "1.4.0",
    "storage_class_type": "local-path",
    "storage_provisioner": "rancher.io/local-path",
    "feature_flags": {
        "ipv6": True,
        "tmm_node_labels": True,
        "infra_crd": True,
        "gateway_settings": True,
        "egress_gateway": True,
        "epp_ai": True,
        "agentic_mcp": True,
        "gaie_inference": True,
        "observer_telemetry": True,
        "llm_gateway": True,
        "cne_ha": True,
        "bgp_bmp": True,
        "pseudocni_dpu": True,
        "analytics_24": True,
    },
}

# BNK 2.4.3 GA — latest 2.4 maintenance release verified against live FAR OCI manifest
BNK_243_RELEASE = {
    "name": "bnk-2.4.3",
    "display_name": "BNK 2.4.3 (GA)",
    "description": "BNK 2.4.3 General Availability release integrating cumulative dataplane/TMM, FLO, CWC, f5ingress, and cert-manager fixes",
    "is_default": True,
    "is_active": True,
    "source_type": "manual",
    "bnk_manifest_version": "2.4.3-3.3175.0-0.0.671",
    "bnk_cr_kind": "CNEInstance",
    "flo_version": "v2.30.0-0.11.8",
    "k8s_version": "1.33.0",
    "doca_version": "3.2.0",
    "containerd_version": "1.7.23",
    "runc_version": "1.2.1",
    "calico_version": "3.28.1",
    "cert_manager_version": "v1.16.2",
    "gateway_api_version": "1.2.0",
    "multus_version": "4.1.0",
    "sriov_version": "1.4.0",
    "storage_class_type": "local-path",
    "storage_provisioner": "rancher.io/local-path",
    "feature_flags": {
        "ipv6": True,
        "tmm_node_labels": True,
        "infra_crd": True,
        "gateway_settings": True,
        "egress_gateway": True,
        "epp_ai": True,
        "agentic_mcp": True,
        "gaie_inference": True,
        "observer_telemetry": True,
        "llm_gateway": True,
        "cne_ha": True,
        "bgp_bmp": True,
        "pseudocni_dpu": True,
        "analytics_24": True,
    },
}

SEED_RELEASES = [
    BNK_21_PROFILE,
    BNK_22_PROFILE,
    BNK_231_RELEASE,
    BNK_24_RELEASE,
    BNK_241_RELEASE,
    BNK_243_RELEASE,
]


class BnkDeployableReleaseService:
    """CRUD operations for BNK deployable releases."""

    def __init__(self, db: Session):
        self.db = db

    def list_profiles(self) -> DeployableReleaseListResponse:
        releases = self.db.query(BnkDeployableRelease).order_by(BnkDeployableRelease.name).all()
        return DeployableReleaseListResponse(releases=[self._to_response(r) for r in releases])

    def get_profile(self, profile_id: int) -> DeployableReleaseResponse:
        release = self.db.query(BnkDeployableRelease).filter(BnkDeployableRelease.id == profile_id).first()
        if not release:
            from core.errors import NotFoundError

            raise NotFoundError("deployable_release", profile_id)
        return self._to_response(release)

    def get_default_profile(self) -> BnkDeployableRelease | None:
        return self.db.query(BnkDeployableRelease).filter(BnkDeployableRelease.is_default.is_(True)).first()

    def create_profile(self, data: dict) -> DeployableReleaseResponse:
        release = BnkDeployableRelease(**data)
        self.db.add(release)
        self.db.flush()
        return self._to_response(release)

    def seed_profiles(self) -> int:
        """Seed default deployable releases if they don't exist. Returns count seeded."""
        # Resolve bnk_release_id for 2.3.1 and 2.4.x if the bnk_releases table is populated
        bnk_release_id_231 = self._resolve_bnk_release_id("2.21")
        bnk_release_id_241 = self._resolve_bnk_release_id("2.30")

        seeded = 0
        repaired = 0
        has_existing_default = (
            self.db.query(BnkDeployableRelease.id).filter(BnkDeployableRelease.is_default.is_(True)).first() is not None
        )
        for release_data in SEED_RELEASES:
            existing = (
                self.db.query(BnkDeployableRelease).filter(BnkDeployableRelease.name == release_data["name"]).first()
            )
            if not existing:
                row_data = dict(release_data)
                if has_existing_default and row_data.get("is_default"):
                    row_data["is_default"] = False
                if release_data["name"] == "bnk-2.3.1" and bnk_release_id_231 is not None:
                    row_data["bnk_release_id"] = bnk_release_id_231
                elif release_data["name"] in ("bnk-2.4", "bnk-2.4.1", "bnk-2.4.3") and bnk_release_id_241 is not None:
                    row_data["bnk_release_id"] = bnk_release_id_241
                self.db.add(BnkDeployableRelease(**row_data))
                seeded += 1
                logger.info("Seeded BNK deployable release: %s", release_data["name"])
            elif existing.name == "bnk-2.4.1" and (
                existing.bnk_manifest_version == "2.4.1-3.2850.1-0.0.9"
                or existing.flo_version == "v2.30.1-0.0.8"
            ):
                existing.bnk_manifest_version = BNK_241_RELEASE["bnk_manifest_version"]
                existing.flo_version = BNK_241_RELEASE["flo_version"]
                repaired += 1

        # Idempotently repair historical pre-GA 2.4.1 BnkRelease rows from v2_163 migration
        from models.bnk_release import BnkRelease

        if self.db.get_bind().dialect.has_table(self.db.connection(), BnkRelease.__tablename__):
            stale_rel_rows = (
                self.db.query(BnkRelease)
                .filter(
                    (BnkRelease.manifest_version == "2.4.1-3.2850.1-0.0.9")
                    | (BnkRelease.flo_version_min == "2.30.1")
                    | (BnkRelease.flo_version_prefix == "2.30.1")
                    | BnkRelease.notes.contains("2.4.1-3.2850.1-0.0.9")
                    | BnkRelease.notes.contains("v2.30.1-0.0.8")
                )
                .all()
            )
            for rel_row in stale_rel_rows:
                if rel_row.manifest_version == "2.4.1-3.2850.1-0.0.9":
                    rel_row.manifest_version = BNK_241_RELEASE["bnk_manifest_version"]
                    repaired += 1
                if rel_row.flo_version_prefix == "2.30.1":
                    rel_row.flo_version_prefix = BNK_241_RELEASE['flo_version'].lstrip('v')
                    repaired += 1
                if rel_row.flo_version_min == "2.30.1":
                    rel_row.flo_version_min = "2.30.0-0.11"
                    repaired += 1
                if rel_row.notes and (
                    "2.4.1-3.2850.1-0.0.9" in rel_row.notes
                    or "v2.30.1-0.0.8" in rel_row.notes
                ):
                    rel_row.notes = (
                        "CloudDocs BNK 2.4.1 GA release notes + verified FAR OCI manifest "
                        "2.4.1-3.3175.0-0.0.527 and FLO v2.30.0-0.11.4."
                    )
                    repaired += 1

        if seeded > 0 or repaired > 0:
            self.db.flush()

        # Idempotent default promotion: promote highest active GA 2.4.x when no default
        # is set or when default is still on a superseded 2.4 seed.
        from utils.catalog_versioning import version_sort_key

        active_24_rows = [
            r
            for r in self.db.query(BnkDeployableRelease).filter(BnkDeployableRelease.is_active.is_(True)).all()
            if (r.bnk_manifest_version or "").lstrip("vV").startswith("2.4.")
            and "ehf" not in (r.bnk_manifest_version or "").lower()
        ]
        if active_24_rows:
            active_24_rows.sort(
                key=lambda r: version_sort_key((r.bnk_manifest_version or "").split("-", 1)[0]),
                reverse=True,
            )
            highest_24 = active_24_rows[0]
            current_defaults = (
                self.db.query(BnkDeployableRelease).filter(BnkDeployableRelease.is_default.is_(True)).all()
            )
            if not current_defaults or all(d.name in {"bnk-2.4", "bnk-2.4.1"} for d in current_defaults):
                for d in current_defaults:
                    if d.id != highest_24.id:
                        d.is_default = False
                if current_defaults:
                    self.db.flush()
                if not highest_24.is_default:
                    highest_24.is_default = True
                self.db.flush()
        # Register each verified seed's release line and link by manifest identity,
        # not a shared FLO minor prefix (2.4.1 and 2.4.3 both use FLO 2.30).
        from models.bnk_release import BnkRelease
        from services.release_registry_service import ReleaseRegistryService

        if self.db.get_bind().dialect.has_table(self.db.connection(), BnkRelease.__tablename__):
            registry = ReleaseRegistryService(self.db)
            registry.sync_bnk_releases_from_entries([
                {"manifest_version": spec["bnk_manifest_version"],
                 "component_versions": {"charts/f5-lifecycle-operator": spec["flo_version"]}}
                for spec in SEED_RELEASES
            ])
            for spec in SEED_RELEASES:
                row = self.db.query(BnkDeployableRelease).filter(BnkDeployableRelease.name == spec["name"]).first()
                info = registry.resolve_ga(manifest_version=row.bnk_manifest_version)
                if info is not None:
                    row.bnk_release_id = info.release_id
            self.db.flush()
        return seeded

    def _resolve_bnk_release_id(self, flo_version_prefix: str) -> int | None:
        """Look up BnkRelease.id by flo_version_prefix; returns None if not found."""
        try:
            from models.bnk_release import BnkRelease

            row = self.db.query(BnkRelease).filter(BnkRelease.flo_version_prefix == flo_version_prefix).first()
            return row.id if row else None
        except Exception:
            return None

    def set_active(self, release_id: int, is_active: bool) -> DeployableReleaseResponse:
        from utils.catalog_lifecycle import lock_catalog_identity

        lock_catalog_identity(self.db, "bnk-default-release")
        release = self.db.query(BnkDeployableRelease).filter(BnkDeployableRelease.id == release_id).first()
        if not release:
            from core.errors import NotFoundError

            raise NotFoundError("deployable_release", release_id)
        release.is_active = is_active
        if not is_active:
            release.is_default = False
        self.db.flush()
        return self._to_response(release)

    def set_default(self, release_id: int) -> DeployableReleaseResponse:
        """Set this release as default, clearing is_default on all others (single-default invariant)."""
        from utils.catalog_lifecycle import lock_catalog_identity

        lock_catalog_identity(self.db, "bnk-default-release")
        release = self.db.query(BnkDeployableRelease).filter(BnkDeployableRelease.id == release_id).first()
        if not release:
            from core.errors import NotFoundError

            raise NotFoundError("deployable_release", release_id)
        from core.errors import BadRequestError

        if (not release.is_active or (release.source is not None and not release.source.is_active)
                or (release.bnk_release is not None and not release.bnk_release.is_active)):
            raise BadRequestError("Cannot select an inactive default release", code="RELEASE_INACTIVE")
        # Clear existing default(s) then set the target.
        self.db.query(BnkDeployableRelease).filter(BnkDeployableRelease.is_default.is_(True)).update(
            {"is_default": False}, synchronize_session="fetch"
        )
        release.is_default = True
        self.db.flush()
        return self._to_response(release)

    def _to_response(self, release: BnkDeployableRelease) -> DeployableReleaseResponse:
        return DeployableReleaseResponse(
            id=release.id,
            name=release.name,
            display_name=release.display_name,
            description=release.description,
            is_default=release.is_default,
            is_active=release.is_active,
            source_type=release.source_type,
            bnk_release_id=release.bnk_release_id,
            bnk_manifest_version=release.bnk_manifest_version,
            bnk_cr_kind=release.bnk_cr_kind,
            flo_version=release.flo_version,
            k8s_version=release.k8s_version,
            doca_version=release.doca_version,
            containerd_version=release.containerd_version,
            runc_version=release.runc_version,
            calico_version=release.calico_version,
            cert_manager_version=release.cert_manager_version,
            gateway_api_version=release.gateway_api_version,
            multus_version=release.multus_version,
            sriov_version=release.sriov_version,
            storage_class_type=release.storage_class_type,
            storage_provisioner=release.storage_provisioner,
            feature_flags=release.feature_flags,
            source_id=release.source_id,
            last_synced=release.last_synced,
            created_at=release.created_at,
        )
