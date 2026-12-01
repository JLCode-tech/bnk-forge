"""Unit and component coverage for zero-pinning BNK compatibility, dynamic FAR discovery,
and brownfield existing-EKS hardening.
"""

from __future__ import annotations

import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from services.bare_metal.release_source_oci import (
    OciRegistrySession,
    _detect_credential,
    resolve_manifest_tag,
)
from services.bnk_compatibility_service import BnkCompatibilityService
from services.scanner.prereqs import analyze_cluster_info, analyze_eks_readiness
from services.scanner.recommendations import build_recommendations
from services.stack_deployment_service import StackDeploymentService
from utils.catalog_versioning import normalize_bnk_version


@pytest.mark.unit
class TestBnkCompatibilityAndVersioning:
    def test_extract_minor_track_and_strip_build_suffix(self):
        assert BnkCompatibilityService.extract_minor_track("2.4.3") == "2.4"
        assert BnkCompatibilityService.extract_minor_track("2.4") == "2.4"
        assert BnkCompatibilityService.extract_minor_track("release/2.4.1") == "2.4"
        assert BnkCompatibilityService.extract_minor_track("latest") is None
        assert BnkCompatibilityService.strip_build_suffix("2.4.3-3.3175.0-0.0.671") == "2.4.3"
        assert BnkCompatibilityService.strip_build_suffix("2.4.1") == "2.4.1"

    def test_ingest_from_directory_persists_matrix_in_db(self, db, tmp_path):
        catalog_dir = tmp_path / "catalog"
        catalog_dir.mkdir()
        (catalog_dir / "bnk-compatibility.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "default_track": "2.4",
                    "tracks": {
                        "2.4": {
                            "label": "BNK 2.4",
                            "k8s_min": "1.32",
                            "k8s_max": "1.35",
                            "recommended_k8s": "1.33",
                            "min_worker_vcpu": 4,
                            "min_worker_memory_gb": 8,
                            "min_tmm_enis": 3,
                            "dssm_quorum_nodes": 3,
                        }
                    },
                    "release_notes": {
                        "2.4.3": {
                            "track": "2.4",
                            "summary": "Cumulative security and dataplane fixes.",
                            "upgrade_recommended": False,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        ok = BnkCompatibilityService.ingest_from_directory(
            db, str(tmp_path), source_name="test-shared"
        )
        assert ok is True
        compat = BnkCompatibilityService.get_track_compatibility(db, "2.4.3")
        assert compat["track"] == "2.4"
        assert compat["k8s_min"] == "1.32"
        assert compat["k8s_max"] == "1.35"
        note = BnkCompatibilityService.get_release_note(db, "2.4.3-3.3175.0-0.0.671")
        assert note is not None
        assert "Cumulative" in note["summary"]

    def test_normalize_bnk_version_preserves_track_and_patch(self):
        assert normalize_bnk_version("2.4") == "2.4"
        assert normalize_bnk_version("2.4.1") == "2.4.1"
        assert normalize_bnk_version("2.4.3") == "2.4.3"
        assert normalize_bnk_version("latest") == "latest"
        assert normalize_bnk_version("2.3") == "2.3.0"


@pytest.mark.unit
class TestOciCredentialAndTagResolution:
    def test_detect_credential_raw_sa_json_and_format_a_and_b(self):
        sa = json.dumps({"type": "service_account", "private_key": "-----BEGIN KEY-----"})
        u_raw, p_raw = _detect_credential(sa)
        assert u_raw == "_json_key_base64"
        assert json.loads(base64.b64decode(p_raw).decode("utf-8"))["type"] == "service_account"

        sa_b64 = base64.b64encode(sa.encode("utf-8")).decode("ascii")
        u_b64, p_b64 = _detect_credential(sa_b64)
        assert u_b64 == "_json_key_base64"
        assert p_b64 == sa_b64

        docker_cfg = json.dumps(
            {"auths": {"repo.f5.com": {"auth": base64.b64encode(b"myuser:mypass").decode("ascii")}}}
        )
        assert _detect_credential(docker_cfg) == ("myuser", "mypass")
        docker_b64 = base64.b64encode(docker_cfg.encode("utf-8")).decode("ascii")
        assert _detect_credential(docker_b64) == ("myuser", "mypass")

    def test_resolve_manifest_tag_selectors(self):
        tags = [
            "2.3.1-3.2598.3-0.0.304",
            "2.4.0-3.3075.0-0.0.107",
            "2.4.1-3.3175.0-0.0.527",
            "2.4.2-3.3175.0-0.0.608",
            "2.4.3-3.3175.0-0.0.671",
            "2.4.4-rc1",
        ]
        assert resolve_manifest_tag(tags, "2.4") == "2.4.3-3.3175.0-0.0.671"
        assert resolve_manifest_tag(tags, "2.4.x") == "2.4.3-3.3175.0-0.0.671"
        assert resolve_manifest_tag(tags, "latest") == "2.4.3-3.3175.0-0.0.671"
        assert resolve_manifest_tag(tags, "2.4.1") == "2.4.1-3.3175.0-0.0.527"
        assert resolve_manifest_tag(tags, "2.4.3-3.3175.0-0.0.671") == "2.4.3-3.3175.0-0.0.671"
        assert resolve_manifest_tag(tags, "2.5") is None

    def test_https_oci_v2_list_tags(self):
        sess = OciRegistrySession(host="repo.f5.com", config_dir="/tmp/fake", username="u", password="p")

        class _FakeResp:
            def __init__(self, payload: dict):
                self._payload = payload

            def read(self) -> bytes:
                return json.dumps(self._payload).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=60):
            url = req.full_url
            if "/_token" in url:
                return _FakeResp({"token": "tok-123"})
            return _FakeResp({"tags": ["2.4.1-3.3175.0-0.0.527", "2.4.3-3.3175.0-0.0.671"]})

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            tags = sess.list_tags()
        assert tags == ["2.4.1-3.3175.0-0.0.527", "2.4.3-3.3175.0-0.0.671"]


@pytest.mark.unit
class TestReleaseRegistryAndPreflight:
    def test_longest_prefix_priority_and_track_currency(self, db):
        from models.bnk_release import BnkRelease
        from services.release_registry_service import ReleaseRegistryService

        db.add_all(
            [
                BnkRelease(
                    ga_label="BNK 2.4.0 GA",
                    product_line="BNK",
                    flo_version_prefix="2.30",
                    flo_version_min="2.30.0",
                    flo_version_max="2.30.0-0.11",
                    manifest_version="2.4.0",
                    min_k8s="1.32",
                    max_k8s="1.35",
                    is_active=True,
                ),
                BnkRelease(
                    ga_label="BNK 2.4.1 GA",
                    product_line="BNK",
                    flo_version_prefix="2.30.0-0.11",
                    flo_version_min="2.30.0-0.11",
                    flo_version_max="2.30.0-0.11.8",
                    manifest_version="2.4.1-3.3175.0-0.0.527",
                    min_k8s="1.32",
                    max_k8s="1.35",
                    is_active=True,
                ),
                BnkRelease(
                    ga_label="BNK 2.4.3 GA",
                    product_line="BNK",
                    flo_version_prefix="2.30.0-0.11.8",
                    flo_version_min="2.30.0-0.11.8",
                    flo_version_max="3.0.0",
                    manifest_version="2.4.3-3.3175.0-0.0.671",
                    min_k8s="1.32",
                    max_k8s="1.35",
                    is_active=True,
                ),
            ]
        )
        db.flush()

        svc = ReleaseRegistryService(db)
        assert svc.resolve_ga(flo_version="v2.30.0-0.11.8").label == "BNK 2.4.3 GA"
        assert svc.resolve_ga(flo_version="v2.30.0-0.11.4").label == "BNK 2.4.1 GA"
        assert svc.resolve_ga(manifest_version="2.4.3-3.3175.0-0.0.671").label == "BNK 2.4.3 GA"

        curr = svc.get_track_currency("2.4.1")
        assert curr is not None
        assert curr["latest_in_track"] == "2.4.3"
        assert curr["upgrade_recommended"] is True

    def test_preflight_pull_secret_formats_and_expired_jwt(self):
        sa = json.dumps({"type": "service_account", "private_key": "pem"})
        sa_b64 = base64.b64encode(sa.encode("utf-8")).decode("ascii")
        assert StackDeploymentService._validate_cne_pull_secret(sa) == (True, None)
        assert StackDeploymentService._validate_cne_pull_secret(sa_b64) == (True, None)

        dcfg = json.dumps({"auths": {"repo.f5.com": {"auth": "dTpw"}}})
        assert StackDeploymentService._validate_cne_pull_secret(dcfg) == (True, None)
        assert StackDeploymentService._validate_cne_pull_secret(
            base64.b64encode(dcfg.encode("utf-8")).decode("ascii")
        ) == (True, None)

        exp_payload = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) - 60}).encode()).decode().rstrip("=")
        valid_payload = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 3600}).encode()).decode().rstrip("=")
        ok_exp, msg_exp = StackDeploymentService._validate_jwt_token(f"hdr.{exp_payload}.sig")
        assert ok_exp is False
        assert "expired" in (msg_exp or "").lower()
        assert StackDeploymentService._validate_jwt_token(f"hdr.{valid_payload}.sig") == (True, None)


@pytest.mark.unit
class TestBrownfieldEksScannerAndLifecycle:
    def test_analyze_eks_readiness_and_recommendations(self):
        cluster = SimpleNamespace(cloud_provider="aws", region="ap-southeast-2", meta_data={})
        version_info = {"major": "1", "minor": "33+", "git_version": "v1.33.1-eks"}
        nodes = [
            {
                "name": "ip-10-0-1-10",
                "ready": True,
                "roles": ["worker"],
                "architecture": "amd64",
                "instance_type": "t3.micro",
                "os_image": "Bottlerocket OS 1.20.0",
                "labels": {"eks.amazonaws.com/compute-type": "fargate"},
                "allocatable": {"cpu_cores": 2.0, "memory_gib": 2.0},
            },
            {
                "name": "ip-10-0-1-11",
                "ready": True,
                "roles": ["worker"],
                "architecture": "amd64",
                "instance_type": "t3.medium",
                "os_image": "Amazon Linux 2023",
                "labels": {},
                "allocatable": {"cpu_cores": 4.0, "memory_gib": 4.0},
            },
        ]
        cluster_info = analyze_cluster_info(cluster, version_info, nodes, ["kube-system"])
        storage = {"status": "detected", "count": 1, "default": None, "has_gp3": False, "has_ebs_csi_driver": False}
        eks_readiness = analyze_eks_readiness(
            cluster_info,
            nodes,
            daemonsets=[],
            kube_system_pods=[],
            storage=storage,
            cluster=cluster,
        )
        assert eks_readiness["applicable"] is True
        assert eks_readiness["vpc_cni_detected"] is False
        assert len(eks_readiness["undersized_eni_nodes"]) == 1
        assert len(eks_readiness["edge_eni_nodes"]) == 1
        assert len(eks_readiness["fargate_nodes"]) == 1
        assert len(eks_readiness["bottlerocket_nodes"]) == 1
        assert eks_readiness["dssm_quorum_met"] is False

        recs = build_recommendations(
            {"status": "missing"},
            {"status": "missing"},
            {"status": "missing"},
            {"status": "missing"},
            storage,
            {"status": "missing"},
            {"status": "not_installed"},
            cluster_info=cluster_info,
            eks_readiness=eks_readiness,
            release_currency={
                "installed_version": "2.4.1",
                "latest_in_track": "2.4.3",
                "track": "2.4",
                "upgrade_recommended": True,
                "latest_note": {"summary": "Includes CVE & dataplane fixes."},
            },
        )
        rec_ids = {r["id"] for r in recs}
        assert {
            "eks-fargate-unsupported",
            "eks-bottlerocket-tmm",
            "eks-vpc-cni-missing",
            "eks-instance-eni-capacity",
            "eks-dssm-quorum",
            "eks-gp3-storage",
            "bnk-release-currency",
        }.issubset(rec_ids)

    def test_unregister_eks_cluster_preserves_brownfield_cluster(self, db, make_project, make_project_module):
        from models import KubernetesCluster
        from services.eks_service import unregister_eks_cluster

        proj = make_project(name="brownfield-p", cloud_provider="aws")
        mod = make_project_module(
            project=proj,
            path_in_project="imported-blueprint/1/modules/eks-cluster-register",
        )

        cl = KubernetesCluster(
            project_id=proj.id,
            name="prod-eks",
            context="prod-eks",
            api_server="https://eks.example.com",
            cloud_provider="aws",
            region="ap-southeast-2",
            status="active",
            meta_data={"pre_existing": True, "source_module_id": mod.id, "auto_registered": True},
        )
        db.add(cl)
        db.commit()

        removed = unregister_eks_cluster(db, mod)
        assert removed is False
        persisted = db.query(KubernetesCluster).filter_by(id=cl.id).first()
        assert persisted is not None
        assert persisted.meta_data.get("auto_registered") is False

    def test_destroy_stack_skips_reused_existing_module(self, db, make_project, make_project_module):
        from models import ProjectModule, StackInstance
        from models.enums import ModuleStatus, StackInstanceStatus

        proj = make_project(name="reuse-p", cloud_provider="aws")
        stack = StackInstance(
            project_id=proj.id,
            name="brownfield-stack",
            status=StackInstanceStatus.DEPLOYED,
            current_step=1,
            total_steps=1,
        )
        db.add(stack)
        db.flush()

        mod = make_project_module(
            project=proj,
            stack_instance_id=stack.id,
            path_in_project="imported-blueprint/1/modules/eks-cluster-install-cert-manager",
            status=ModuleStatus.APPLIED,
            variables={"_forge_reused_existing": True},
        )
        db.commit()

        svc = StackDeploymentService(db)
        ok, msg = svc.destroy_stack(stack)
        assert ok is True
        assert "1 module records removed" in msg
        assert db.query(ProjectModule).filter_by(id=mod.id).first() is None

    def test_seed_stack_templates_retires_system_templates_but_preserves_user_templates(self, db):
        from models.stack import StackTemplate
        from services.stack_template_seed import seed_stack_templates

        retired_sys = StackTemplate(
            name="Old AWS K8s Foundation",
            slug="aws-k8s-foundation",
            category="infrastructure",
            cloud_provider="aws",
            created_by="system",
            is_active=True,
        )
        forked_sys = StackTemplate(
            name="User Forked Foundation",
            slug="user-forked-aws-k8s",
            category="infrastructure",
            cloud_provider="aws",
            created_by="alice",
            is_active=True,
        )
        db.add_all([retired_sys, forked_sys])
        db.commit()

        seed_stack_templates(db)
        db.refresh(retired_sys)
        db.refresh(forked_sys)
        assert retired_sys.is_active is False
        assert forked_sys.is_active is True

    def test_imported_blueprint_project_create_response_preserves_stack_instance_id(self):
        from schemas.stacks import ImportedBlueprintProjectCreateResponse

        parsed = ImportedBlueprintProjectCreateResponse.model_validate(
            {
                "success": True,
                "project_id": 7,
                "project_name": "eks-brownfield",
                "blueprint_release_id": 33,
                "stack_instance_id": 42,
                "module_count": 12,
                "created_module_ids": [1, 2],
                "message": "ok",
            }
        )
        assert parsed.stack_instance_id == 42
