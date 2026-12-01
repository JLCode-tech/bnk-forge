"""Package C end-to-end integration workflows:
  1. Honest non-collapsed verification lifecycle (infrastructure_created, bnk_ready,
     licensed, traffic_verified, verification_stage, sanitized verification_summary)
     across StackInstance and RunProgress, non-proof step isolation, and destroy reset.
  2. Gate failure isolation, stale reconciliation_revision / license_spec_sha256
     rejection, and stack/module/project config-change invalidation.
  3. D-017 CWC /status, /activate, and /receipt propagation, cluster scan readiness
     fallback, and jwt_token rotation/deletion invalidation across ProjectSecret paths.
  4. Resolve-once BNK release lock on replay after newer FAR sync, schema-scoped
     variable_assembler lock hydration, post-apply prereq backfill + fail-closed
     contradiction handling, and owner-gated refresh-release-lock + Package D guards.
  5. CLI and Container task-engine post-apply cluster auto-registration,
     KubernetesCluster.deployable_release_id stamping, and lock-conflict parity.
  6. Dynamic BOM upgrade services (2.4.3+ and future synced releases) resolving
     track selectors ('2.4', 'latest') to exact components_json chart versions and
     stamping KubernetesCluster.deployable_release_id only after verified completion.

All synthetic tokens/credentials/kubeconfigs are constructed dynamically at runtime
so static secret scanners report zero findings.
"""

from __future__ import annotations

import base64
import contextlib
import json
import tempfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from models import (
    BnkDeployableRelease,
    BnkRelease,
    KubernetesCluster,
    ModuleLibrary,
    Project,
    ProjectModule,
    StackInstance,
    Task,
)
from models.enums import BnkUpgradeStatus, ModuleStatus, StackInstanceStatus
from services.auth_service import create_access_token, create_user
from services.bnk_upgrade_service import BnkUpgradeService, get_known_version_info
from services.execution.variable_assembler import build_variables
from services.imported_blueprint_service import ImportedBlueprintService
from services.parallel_execution_service import ParallelExecutionService
from services.release_lock_service import stamp_linked_cluster_release_on_verified_bnk
from services.stack_deployment_service import StackDeploymentService
from tasks import cli_tasks, container_tasks
from tests.factories import synthetic_jwt
from tests.integration.test_pkg_a_secret_containment_authz import _seed_blueprint_release


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def _portable_kubeconfig(name: str = "pkg-c-eks") -> str:
    return yaml.safe_dump(
        {
            "apiVersion": "v1",
            "kind": "Config",
            "current-context": name,
            "clusters": [
                {
                    "name": name,
                    "cluster": {
                        "server": f"https://{name}.eks.example.invalid:6443",
                        "certificate-authority-data": _b64("FAKE-CA-" + name),
                    },
                }
            ],
            "contexts": [{"name": name, "context": {"cluster": name, "user": name}}],
            "users": [{"name": name, "user": {"token": _b64("ephemeral-tok-" + name)}}],
        }
    )


def _seed_lib_module(
    db,
    *,
    path: str,
    version: str = "1.5.0",
    variables_schema: list[dict] | None = None,
    outputs_metadata: list[dict] | None = None,
    engine_type: str = "opentofu",
    module_source_kind: str = "git_catalog",
    pack_manifest: dict | None = None,
) -> ModuleLibrary:
    mod = ModuleLibrary(
        name=path.replace("/", "-"),
        path=path,
        git_source="https://example.invalid/catalog.git",
        version=version,
        is_latest=True,
        category="k8s",
        engine_type=engine_type,
        execution_engine=engine_type,
        module_source_kind=module_source_kind,
        variables_schema=variables_schema or [],
        outputs_metadata=outputs_metadata or [],
        pack_manifest=pack_manifest,
    )
    db.add(mod)
    db.flush()
    return mod


def _bp_manifest(
    bp_id: str,
    modules: list[dict],
    *,
    required_inputs: list[dict] | None = None,
    optional_inputs: list[dict] | None = None,
) -> dict:
    return {
        "schema_version": 1,
        "blueprint": {"id": bp_id, "name": bp_id, "version": "1.0.0", "description": "pkg-c e2e"},
        "inputs": {"required": required_inputs or [], "optional": optional_inputs or []},
        "modules": [
            {
                "id": m["id"],
                "module": m["module"],
                "version": m.get("version", "1.5.0"),
                "depends_on": m.get("depends_on", []),
                "inputs": m.get("inputs", {}),
            }
            for m in modules
        ],
    }


def _seed_deployable_release(
    db,
    *,
    manifest_version: str,
    flo_version: str,
    digest: str,
    extra_charts: dict[str, str] | None = None,
    ga_label: str | None = None,
    min_k8s: str = "1.32",
    max_k8s: str = "1.35",
    is_active: bool = True,
) -> BnkDeployableRelease:
    bnk_rel_id = None
    if ga_label:
        ga_row = BnkRelease(
            ga_label=ga_label,
            manifest_version=manifest_version.split("-")[0],
            flo_version_prefix=flo_version.lstrip("v").rsplit(".", 1)[0],
            min_k8s=min_k8s,
            max_k8s=max_k8s,
            source_type="oci_registry",
            is_active=True,
        )
        db.add(ga_row)
        db.flush()
        bnk_rel_id = ga_row.id

    row = BnkDeployableRelease(
        name=f"bnk-{manifest_version}",
        display_name=ga_label or f"BNK {manifest_version}",
        bnk_manifest_version=manifest_version,
        bnk_cr_kind="CNEInstance",
        flo_version=flo_version,
        k8s_version=min_k8s,
        doca_version="",
        containerd_version="",
        runc_version="",
        calico_version="",
        cert_manager_version="",
        gateway_api_version="",
        multus_version="",
        sriov_version="",
        storage_class_type="",
        storage_provisioner="",
        bnk_release_id=bnk_rel_id,
        full_manifest={
            "charts/f5-lifecycle-operator": flo_version,
            **(extra_charts or {}),
            "oci_manifest_digest": digest,
        },
        is_active=is_active,
    )
    db.add(row)
    db.flush()
    return row


def _mods_by_key(db, stack_id: int) -> dict[str, ProjectModule]:
    rows = db.query(ProjectModule).filter(ProjectModule.stack_instance_id == stack_id).all()
    out: dict[str, ProjectModule] = {}
    for r in rows:
        out[r.path_in_project] = r
        out[r.path_in_project.rsplit("/", 1)[-1]] = r
        if r.library_module:
            out[r.library_module.path] = r
    return out


class TestPackageCReadinessLicensingReplayE2E:
    @pytest.fixture(autouse=True)
    def _setup_users(self, sample_user):
        return None

    def test_non_collapsed_lifecycle_receipts_non_proof_steps_and_secret_redaction(
        self, client, admin_headers, db
    ):
        _seed_lib_module(db, path="aws/eks-cluster")
        _seed_lib_module(db, path="bnk/eks-cluster-install-bnk-prereqs", version="1.4.0", outputs_metadata=[{"name": "prerequisites_ready"}])
        _seed_lib_module(db, path="bnk/eks-cluster-cneinstall", version="1.5.0", outputs_metadata=[{"name": "reconciliation_revision"}, {"name": "cneinstance_uid"}])
        _seed_lib_module(db, path="bnk/eks-cluster-tmm-heal", outputs_metadata=[{"name": "heal_applied"}, {"name": "heal_status"}])
        _seed_lib_module(db, path="bnk/eks-cluster-license-apply", outputs_metadata=[{"name": "license_applied"}, {"name": "license_spec_sha256"}])
        _seed_lib_module(db, path="bnk/eks-cluster-cneinstance-ready-gate", outputs_metadata=[{"name": "bnk_ready"}, {"name": "readiness_receipt"}])
        _seed_lib_module(db, path="bnk/eks-cluster-license-activation-gate", outputs_metadata=[{"name": "license_verified"}, {"name": "license_receipt"}])
        _seed_lib_module(db, path="bnk/eks-cluster-traffic-verify", outputs_metadata=[{"name": "traffic_verified"}, {"name": "traffic_receipt"}])

        rel = _seed_blueprint_release(
            db,
            "pkgc-full",
            _bp_manifest(
                "pkgc-full",
                [
                    {"id": "eks", "module": "aws/eks-cluster"},
                    {"id": "prereqs", "module": "bnk/eks-cluster-install-bnk-prereqs", "version": "1.4.0", "depends_on": ["eks"]},
                    {"id": "cne", "module": "bnk/eks-cluster-cneinstall", "version": "1.5.0", "depends_on": ["prereqs"]},
                    {"id": "heal", "module": "bnk/eks-cluster-tmm-heal", "depends_on": ["cne"]},
                    {"id": "lic_apply", "module": "bnk/eks-cluster-license-apply", "depends_on": ["cne"]},
                    {"id": "ready_gate", "module": "bnk/eks-cluster-cneinstance-ready-gate", "depends_on": ["heal"]},
                    {"id": "lic_gate", "module": "bnk/eks-cluster-license-activation-gate", "depends_on": ["ready_gate", "lic_apply"]},
                    {"id": "traffic", "module": "bnk/eks-cluster-traffic-verify", "depends_on": ["lic_gate"]},
                ],
                optional_inputs=[{"name": "bnk_manifest_version", "type": "string", "default": "2.4", "source": "user", "description": "bnk"}],
            ),
        )
        db.commit()

        create_resp = client.post(
            f"/api/stacks/releases/{rel['id']}/projects",
            headers=admin_headers,
            json={"name": "pkgc-lifecycle-proj", "cloud_provider": "aws", "variables": {}},
        )
        assert create_resp.status_code in (200, 201), create_resp.text
        pid = create_resp.json()["project_id"]
        sid = create_resp.json()["stack_instance_id"]

        init_detail = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert (
            init_detail["infrastructure_created"],
            init_detail["bnk_ready"],
            init_detail["licensed"],
            init_detail["traffic_verified"],
            init_detail["verification_stage"],
        ) == (False, False, False, False, "unverified")

        mods = _mods_by_key(db, sid)
        run_handle = "run-pkgc-full-01"
        for m in db.query(ProjectModule).filter(ProjectModule.stack_instance_id == sid).all():
            db.add(Task(task_type="apply", status="completed", project_id=pid, module_id=m.id, run_handle=run_handle))

        # Apply infra + non-proof steps (prereqs, cneinstall, degraded tmm-heal, license-apply).
        t0 = datetime.now(UTC)
        for key, outs in (
            ("aws/eks-cluster", {"cluster_name": "pkgc-eks"}),
            ("bnk/eks-cluster-install-bnk-prereqs", {"prerequisites_ready": True, "resolved_tag": "2.4.3-3.2900.1-0.0.4"}),
            ("bnk/eks-cluster-cneinstall", {"reconciliation_revision": "rev-101", "cneinstance_uid": "uid-cne-1", "cneinstance_generation": 4}),
            ("bnk/eks-cluster-tmm-heal", {"heal_applied": True, "heal_status": "degraded"}),
            ("bnk/eks-cluster-license-apply", {"license_applied": True, "license_spec_sha256": "sha256-lic-v1"}),
        ):
            mods[key].status = ModuleStatus.APPLIED
            mods[key].outputs = outs
            mods[key].last_deployed_at = t0
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))

        after_infra = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert after_infra["infrastructure_created"] is True
        assert after_infra["bnk_ready"] is False
        assert after_infra["licensed"] is False
        assert after_infra["traffic_verified"] is False
        assert after_infra["verification_stage"] == "infrastructure_created"
        assert after_infra["verification_summary"]["stages"]["bnk_ready"]["status"] == "degraded"
        assert after_infra["verification_summary"]["stages"]["bnk_ready"]["heal_status"] == "degraded"

        # Apply ready-gate with JSON-string readiness_receipt (+ embedded token & JSON kubeconfig inputs to check scrubbing).
        leaked_jwt = synthetic_jwt()
        leaked_kc = _portable_kubeconfig("leak-check")
        leaked_kc_json = json.dumps(
            {
                "apiVersion": "v1",
                "clusters": [{"name": "c", "cluster": {"server": "https://k8s.invalid"}}],
                "users": [{"name": "u", "user": {"client-key-data": _b64("KEY"), "token": leaked_jwt}}],
            }
        )
        from services.stack_verification_service import sanitize_verification_summary

        scrubbed_probe = sanitize_verification_summary(
            {"auth_note": f"Bearer {leaked_jwt}", "kc_blob": leaked_kc_json}
        )
        assert scrubbed_probe == {"auth_note": "Bearer [REDACTED]", "kc_blob": "[REDACTED]"}

        rg = mods["bnk/eks-cluster-cneinstance-ready-gate"]
        rg.status = ModuleStatus.APPLIED
        rg.last_deployed_at = t0 + timedelta(seconds=1)
        rg.outputs = {
            "bnk_ready": True,
            "reconciliation_revision": "rev-101",
            "readiness_receipt": json.dumps(
                {
                    "stage": "bnk_ready",
                    "verified": True,
                    "resource_uid": "uid-cne-1",
                    "generation": 4,
                    "observed_generation": 4,
                    "reconciliation_revision": "rev-101",
                    "namespace": f"f5-bnk Bearer {leaked_jwt}",
                    "name": leaked_kc_json,
                    "jwt_token": leaked_jwt,
                    "kubeconfig_raw": leaked_kc,
                }
            ),
        }
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))

        after_ready = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert (after_ready["bnk_ready"], after_ready["licensed"], after_ready["verification_stage"]) == (
            True,
            False,
            "bnk_ready",
        )
        serialized_summary = json.dumps(after_ready["verification_summary"])
        assert leaked_jwt not in serialized_summary
        assert "certificate-authority-data" not in serialized_summary
        assert "client-key-data" not in serialized_summary
        assert "jwt_token" not in serialized_summary
        assert after_ready["verification_summary"]["stages"]["bnk_ready"]["name"] == "[REDACTED]"

        # Apply license-activation-gate -> licensed=True, verification_stage="licensed".
        lg = mods["bnk/eks-cluster-license-activation-gate"]
        lg.status = ModuleStatus.APPLIED
        lg.last_deployed_at = t0 + timedelta(seconds=2)
        lg.outputs = {
            "license_verified": True,
            "license_spec_sha256": "sha256-lic-v1",
            "license_receipt": {
                "stage": "licensed",
                "verified": True,
                "resource_uid": "uid-lic-1",
                "generation": 2,
                "observed_generation": 2,
                "reconciliation_revision": "rev-101",
                "license_spec_sha256": "sha256-lic-v1",
            },
        }
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))

        after_lic = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert (after_lic["licensed"], after_lic["traffic_verified"], after_lic["verification_stage"]) == (
            True,
            False,
            "licensed",
        )

        # Apply traffic-verify -> traffic_verified=True on both StackInstance and RunProgress.
        tg = mods["bnk/eks-cluster-traffic-verify"]
        tg.status = ModuleStatus.APPLIED
        tg.last_deployed_at = t0 + timedelta(seconds=3)
        tg.outputs = {
            "traffic_verified": True,
            "allocated_vip": "198.51.100.25",
            "traffic_receipt": {
                "stage": "traffic_verified",
                "verified": True,
                "allocated_vip": "198.51.100.25",
                "http_status": 200,
                "gateway_generation": 1,
                "httproute_generation": 1,
                "reconciliation_revision": "rev-101",
                "created": ["gateway", "httproute"],
                "reused": [],
            },
        }
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))

        full_ok = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert full_ok["status"] == "deployed"
        assert (
            full_ok["infrastructure_created"],
            full_ok["bnk_ready"],
            full_ok["licensed"],
            full_ok["traffic_verified"],
            full_ok["verification_stage"],
        ) == (True, True, True, True, "traffic_verified")

        run_prog = client.get(f"/api/projects/{pid}/orchestration/{run_handle}", headers=admin_headers).json()
        assert run_prog["status"] == "completed"
        assert (
            run_prog["infrastructure_created"],
            run_prog["bnk_ready"],
            run_prog["licensed"],
            run_prog["traffic_verified"],
            run_prog["verification_stage"],
        ) == (True, True, True, True, "traffic_verified")

        # FG-05 & FG-06: private project read isolation, pure read-only GET, and multi-stack RunProgress conjunction.
        owner_u = create_user(db, username="pkgc_owner_r2", email="pkgc_owner_r2@example.invalid", password="Password123!", role="operator")
        other_u = create_user(db, username="pkgc_other_r2", email="pkgc_other_r2@example.invalid", password="Password123!", role="operator")
        proj_obj = db.get(Project, pid)
        proj_obj.user_id = owner_u.id
        proj_obj.visibility = "private"
        second_stack = StackInstance(name="pkgc-second-bnk", project_id=pid, status=StackInstanceStatus.DEPLOYING)
        db.add(second_stack)
        db.flush()
        s2_cne = ProjectModule(
            project_id=pid,
            module_library_id=mods["bnk/eks-cluster-cneinstall"].module_library_id,
            path_in_project="modules/s2-cne",
            status=ModuleStatus.APPLIED,
            outputs={"reconciliation_revision": "rev-s2"},
            stack_instance_id=second_stack.id,
            enabled=True,
        )
        s2_rg = ProjectModule(
            project_id=pid,
            module_library_id=rg.module_library_id,
            path_in_project="modules/s2-ready-gate",
            status=ModuleStatus.INITIALIZED,
            stack_instance_id=second_stack.id,
            enabled=True,
        )
        db.add_all([s2_cne, s2_rg])
        db.flush()
        for sm in (s2_cne, s2_rg):
            db.add(Task(task_type="apply", status="completed", project_id=pid, module_id=sm.id, run_handle=run_handle))
        db.commit()

        other_hdrs = {"Authorization": f"Bearer {create_access_token(data={'sub': other_u.username, 'role': other_u.role})}"}
        owner_hdrs = {"Authorization": f"Bearer {create_access_token(data={'sub': owner_u.username, 'role': owner_u.role})}"}
        assert client.get(f"/api/projects/{pid}/orchestration/{run_handle}", headers=other_hdrs).status_code == 403
        assert client.get(f"/api/projects/{pid}/execution-plan", headers=other_hdrs).status_code == 403

        # Read-only GET computes multi-stack conjunction without mutating second_stack's persisted row.
        assert second_stack.infrastructure_created is False and second_stack.verification_stage == "unverified"
        conj = client.get(f"/api/projects/{pid}/orchestration/{run_handle}", headers=owner_hdrs).json()
        assert (
            conj["infrastructure_created"],
            conj["bnk_ready"],
            conj["licensed"],
            conj["traffic_verified"],
            conj["verification_stage"],
        ) == (True, False, False, False, "infrastructure_created")
        assert set(conj["verification_summary"]["stacks"].keys()) == {str(sid), str(second_stack.id)}
        db.refresh(second_stack)
        assert second_stack.infrastructure_created is False and second_stack.verification_stage == "unverified"

        # Stack WITHOUT a BNK/traffic module reports bnk_ready/licensed/traffic_verified as False & "not_applicable".
        _seed_lib_module(db, path="aws/eks-only")
        no_traffic_rel = _seed_blueprint_release(
            db,
            "pkgc-infra-only",
            _bp_manifest("pkgc-infra-only", [{"id": "eks_only", "module": "aws/eks-only"}]),
        )
        db.commit()
        nt_resp = client.post(
            f"/api/stacks/releases/{no_traffic_rel['id']}/projects",
            headers=admin_headers,
            json={"name": "pkgc-infra-only-proj", "cloud_provider": "aws", "variables": {}},
        ).json()
        nt_mod = db.query(ProjectModule).filter(ProjectModule.stack_instance_id == nt_resp["stack_instance_id"]).one()
        nt_mod.status = ModuleStatus.APPLIED
        nt_mod.outputs = {"vpc_id": "vpc-123"}
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, nt_resp["stack_instance_id"]))
        nt_detail = client.get(
            f"/api/stacks/projects/{nt_resp['project_id']}/stacks/{nt_resp['stack_instance_id']}",
            headers=admin_headers,
        ).json()
        assert nt_detail["status"] == "deployed"
        assert (
            nt_detail["infrastructure_created"],
            nt_detail["bnk_ready"],
            nt_detail["licensed"],
            nt_detail["traffic_verified"],
            nt_detail["verification_stage"],
        ) == (True, False, False, False, "infrastructure_created")
        assert nt_detail["verification_summary"]["stages"]["bnk_ready"]["status"] == "not_applicable"
        assert nt_detail["verification_summary"]["stages"]["licensed"]["status"] == "not_applicable"
        assert nt_detail["verification_summary"]["stages"]["traffic_verified"]["status"] == "not_applicable"

        # Destroying stack resets all 4 verification flags to False and verification_stage="unverified".
        stack_row = db.get(StackInstance, sid)
        with patch.object(StackDeploymentService, "_dispatch_first_destroy_wave_stack", return_value=1):
            ok, _ = StackDeploymentService(db).destroy_stack(stack_row)
        assert ok is True
        for m in db.query(ProjectModule).filter(ProjectModule.stack_instance_id == sid).all():
            m.status = ModuleStatus.DESTROYED
        db.commit()
        StackDeploymentService(db).update_stack_progress(stack_row)
        db.refresh(stack_row)
        assert stack_row.status == StackInstanceStatus.DESTROYED
        assert (
            stack_row.infrastructure_created,
            stack_row.bnk_ready,
            stack_row.licensed,
            stack_row.traffic_verified,
            stack_row.verification_stage,
        ) == (False, False, False, False, "unverified")

    def test_gate_failures_stale_revisions_and_config_invalidation(
        self, client, admin_headers, db
    ):
        _seed_lib_module(
            db,
            path="bnk/g-cneinstall",
            variables_schema=[{"name": "mtu", "type": "number", "default": 1500}],
            outputs_metadata=[{"name": "reconciliation_revision"}],
        )
        _seed_lib_module(db, path="bnk/g-cneinstance-ready-gate", outputs_metadata=[{"name": "readiness_receipt"}])
        _seed_lib_module(db, path="bnk/g-license-activation-gate", outputs_metadata=[{"name": "license_receipt"}])
        _seed_lib_module(db, path="bnk/g-traffic-verify", outputs_metadata=[{"name": "traffic_receipt"}])
        rel = _seed_blueprint_release(
            db,
            "pkgc-gates",
            _bp_manifest(
                "pkgc-gates",
                [
                    {"id": "cne", "module": "bnk/g-cneinstall"},
                    {"id": "ready_gate", "module": "bnk/g-cneinstance-ready-gate", "depends_on": ["cne"]},
                    {"id": "lic_gate", "module": "bnk/g-license-activation-gate", "depends_on": ["ready_gate"]},
                    {"id": "traffic", "module": "bnk/g-traffic-verify", "depends_on": ["lic_gate"]},
                ],
            ),
        )
        db.commit()

        created = client.post(
            f"/api/stacks/releases/{rel['id']}/projects",
            headers=admin_headers,
            json={"name": "pkgc-gate-failures", "cloud_provider": "aws", "variables": {}},
        ).json()
        pid, sid = created["project_id"], created["stack_instance_id"]
        mods = _mods_by_key(db, sid)
        t0 = datetime.now(UTC) - timedelta(seconds=10)
        mods["bnk/g-cneinstall"].status = ModuleStatus.APPLIED
        mods["bnk/g-cneinstall"].last_deployed_at = t0
        mods["bnk/g-cneinstall"].outputs = {"reconciliation_revision": "rev-A"}
        mods["bnk/g-cneinstance-ready-gate"].status = ModuleStatus.APPLIED
        mods["bnk/g-cneinstance-ready-gate"].last_deployed_at = t0 + timedelta(seconds=1)
        mods["bnk/g-cneinstance-ready-gate"].outputs = {
            "bnk_ready": True,
            "readiness_receipt": {"stage": "bnk_ready", "verified": True, "reconciliation_revision": "rev-A"},
        }
        mods["bnk/g-license-activation-gate"].status = ModuleStatus.APPLIED
        mods["bnk/g-license-activation-gate"].last_deployed_at = t0 + timedelta(seconds=2)
        mods["bnk/g-license-activation-gate"].outputs = {
            "license_verified": True,
            "license_spec_sha256": "sha-1",
            "license_receipt": {
                "stage": "licensed",
                "verified": True,
                "reconciliation_revision": "rev-A",
                "license_spec_sha256": "sha-1",
            },
        }
        # Traffic gate fails -> stack.status MUST be "failed", while earlier verified flags remain True.
        mods["bnk/g-traffic-verify"].status = ModuleStatus.APPLY_FAILED
        mods["bnk/g-traffic-verify"].deployment_error = "HTTP probe returned 503"
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))

        d1 = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert d1["status"] == "failed"
        assert (d1["infrastructure_created"], d1["bnk_ready"], d1["licensed"], d1["traffic_verified"]) == (
            True,
            True,
            True,
            False,
        )
        assert d1["verification_stage"] == "licensed"
        assert d1["verification_summary"]["stages"]["traffic_verified"]["status"] == "failed"

        # Stale reconciliation_revision on ready_gate & license_gate must fail verification even when APPLIED.
        mods["bnk/g-cneinstall"].outputs = {"reconciliation_revision": "rev-B"}
        mods["bnk/g-traffic-verify"].status = ModuleStatus.APPLIED
        mods["bnk/g-traffic-verify"].last_deployed_at = t0 + timedelta(seconds=3)
        mods["bnk/g-traffic-verify"].outputs = {
            "traffic_verified": True,
            "traffic_receipt": {
                "stage": "traffic_verified",
                "verified": True,
                "allocated_vip": "192.0.2.10",
                "http_status": 200,
                "reconciliation_revision": "rev-B",
            },
        }
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))

        d_stale = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert d_stale["bnk_ready"] is False
        assert d_stale["licensed"] is False
        assert d_stale["traffic_verified"] is False
        assert d_stale["verification_stage"] == "infrastructure_created"
        assert d_stale["verification_summary"]["stages"]["traffic_verified"]["status"] == "verified"

        # Align receipts to rev-B -> all 4 verified, then mutate module variables -> invalidates downstream gates.
        mods["bnk/g-cneinstance-ready-gate"].outputs = {
            "bnk_ready": True,
            "readiness_receipt": {"stage": "bnk_ready", "verified": True, "reconciliation_revision": "rev-B"},
        }
        mods["bnk/g-license-activation-gate"].outputs = {
            "license_verified": True,
            "license_spec_sha256": "sha-1",
            "license_receipt": {
                "stage": "licensed",
                "verified": True,
                "reconciliation_revision": "rev-B",
                "license_spec_sha256": "sha-1",
            },
        }
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))
        assert (
            client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()["verification_stage"]
            == "traffic_verified"
        )

        upd_resp = client.put(
            f"/api/project-modules/{mods['bnk/g-cneinstall'].id}/variables",
            headers=admin_headers,
            json={"variables": {"mtu": 9000}},
        )
        assert upd_resp.status_code == 200, upd_resp.text
        after_cfg = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert after_cfg["bnk_ready"] is False
        assert after_cfg["licensed"] is False
        assert after_cfg["traffic_verified"] is False
        assert after_cfg["verification_stage"] == "infrastructure_created"

    def test_d017_cwc_licensing_cluster_scan_sync_and_jwt_rotation(
        self, client, admin_headers, db, make_k8s_cluster
    ):
        _seed_lib_module(
            db,
            path="bnk/cne-direct",
            variables_schema=[{"name": "jwt_token", "type": "string", "sensitive": True}],
        )
        rel = _seed_blueprint_release(
            db,
            "pkgc-cwc-scan",
            _bp_manifest(
                "pkgc-cwc-scan",
                [{"id": "cne", "module": "bnk/cne-direct", "inputs": {"jwt_token": "${jwt_token}"}}],
                required_inputs=[
                    {"name": "jwt_token", "type": "string", "sensitive": True, "source": "user", "description": "jwt"}
                ],
            ),
        )
        db.commit()

        jwt_1 = synthetic_jwt()
        created = client.post(
            f"/api/stacks/releases/{rel['id']}/projects",
            headers=admin_headers,
            json={"name": "pkgc-cwc-proj", "cloud_provider": "aws", "variables": {"jwt_token": jwt_1}},
        ).json()
        pid, sid = created["project_id"], created["stack_instance_id"]
        cne_mod = db.query(ProjectModule).filter(ProjectModule.stack_instance_id == sid).one()
        cne_mod.status = ModuleStatus.APPLIED
        cne_mod.outputs = {"deployed": True, "cluster_name": "pkgc-cwc-cluster"}
        cluster = make_k8s_cluster(name="pkgc-cwc-cluster", project=db.get(Project, pid), cloud_provider="aws")

        # FG-02 sibling stacks in same project: (a) VPC-only infra stack, (b) BNK stack with pending ready_gate.
        vpc_lib = _seed_lib_module(db, path="aws/vpc-sibling")
        rg_lib = _seed_lib_module(db, path="bnk/sibling-cneinstance-ready-gate", outputs_metadata=[{"name": "readiness_receipt"}])
        vpc_stack = StackInstance(name="sibling-vpc", project_id=pid, status=StackInstanceStatus.DEPLOYED)
        gated_stack = StackInstance(
            name="sibling-gated",
            project_id=pid,
            status=StackInstanceStatus.DEPLOYING,
            variables={"cluster_name": "pkgc-cwc-cluster"},
        )
        db.add_all([vpc_stack, gated_stack])
        db.flush()
        db.add_all(
            [
                ProjectModule(
                    project_id=pid,
                    module_library_id=vpc_lib.id,
                    path_in_project="modules/sib-vpc",
                    status=ModuleStatus.APPLIED,
                    stack_instance_id=vpc_stack.id,
                    enabled=True,
                ),
                ProjectModule(
                    project_id=pid,
                    module_library_id=cne_mod.module_library_id,
                    path_in_project="modules/sib-cne",
                    status=ModuleStatus.APPLIED,
                    stack_instance_id=gated_stack.id,
                    enabled=True,
                ),
                ProjectModule(
                    project_id=pid,
                    module_library_id=rg_lib.id,
                    path_in_project="modules/sib-rg",
                    status=ModuleStatus.INITIALIZED,
                    stack_instance_id=gated_stack.id,
                    enabled=True,
                ),
            ]
        )
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))
        StackDeploymentService(db).update_stack_progress(vpc_stack)

        # 1. Cluster scan with healthy controller + TMM pods promotes bnk_ready=True (never licensed).
        healthy_raw_fetch = {
            "reached": True,
            "auth_diagnostics": {"failed_calls": 0, "forbidden_resources": [], "unauthorized": False},
            "version_info": {"git_version": "v1.32.2-eks"},
            "nodes": [
                {"name": f"ip-{i}", "ready": True, "labels": {"role": "bnk"}, "os_image": "Ubuntu", "instance_type": "m5.2xlarge"}
                for i in range(3)
            ],
            "namespaces": ["default", "kube-system", "f5-bnk"],
            "crds": [{"name": "cneinstances.k8s.f5net.com", "group": "k8s.f5net.com"}],
            "crd_names": {"cneinstances.k8s.f5net.com"},
            "crd_groups": {"k8s.f5net.com"},
            "storage_classes": [{"name": "gp3", "provisioner": "ebs.csi.aws.com", "is_default": True}],
            "csi_drivers": frozenset({"ebs.csi.aws.com"}),
            "nads": [],
            "daemonsets": [{"name": "aws-node", "namespace": "kube-system", "desired": 3, "ready": 3}],
            "kube_system_pods": [{"name": "aws-node-abc", "status": "Running"}],
            "cert_manager_pods": [],
            "multus_pods": [],
            "f5_tenant_pods": [
                {
                    "name": "f5-tmm-abc",
                    "namespace": "f5-bnk",
                    "phase": "Running",
                    "labels": {"app": "f5-tmm"},
                    "containers": [{"name": "f5-tmm", "ready": True, "image": "repo.f5.com/images/f5-tmm:v1.0"}],
                },
                {
                    "name": "f5ingress-abc",
                    "namespace": "f5-bnk",
                    "phase": "Running",
                    "labels": {"app": "f5ingress"},
                    "containers": [{"name": "f5ingress", "ready": True, "image": "repo.f5.com/images/f5ingress:v1.0"}],
                },
            ],
            "f5_utils_pods": [],
            "helm_releases": [],
            "cneinstances": [],
            "vlans": [],
            "gateways": [],
            "gatewayclasses": [],
            "dpf_operator_configs": [],
            "dpudevices": [],
            "dpusets": [],
            "dpuclusters": [],
            "dpuservices": [],
            "bfbs": [],
            "kamaji_pods": [],
            "kamaji_tcps": [],
            "cis_controllers": [],
            "cis_virtualservers": [],
            "cis_transportservers": [],
            "cis_ingresslinks": [],
            "cis_as3_configmaps": [],
            "cis_f5_ingresses": [],
            "openshift_routes": [],
        }
        with (
            patch("services.kubernetes_service.KubernetesService.load_kubeconfig", return_value=MagicMock()),
            patch("services.scanner.fetch_scan_data", return_value=healthy_raw_fetch),
            patch("services.proxy_discovery_service.ProxyDiscoveryService.discover_inventory", return_value=[]),
        ):
            scan_resp = client.post(f"/api/k8s/clusters/{cluster.id}/scan?force=true", headers=admin_headers)
        assert scan_resp.status_code == 200, scan_resp.text

        s_after_scan = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert (s_after_scan["bnk_ready"], s_after_scan["licensed"], s_after_scan["verification_stage"]) == (
            True,
            False,
            "bnk_ready",
        )

        # 2. D-017 negative checks: CWC /reactivate HTTP 200 without /status proof & empty /receipt MUST NOT set licensed=True.
        unproven_status = {"InitialRegistrationStatus": {"LicenseStatus": {"State": "Device Registration In Progress"}}}
        with (
            patch("services.kubernetes_service.KubernetesService.load_kubeconfig", return_value=MagicMock()),
            patch("services.qkview_service.ensure_valid_jwks", return_value={"status": "valid"}),
            patch("services.qkview_service._cwc_request", side_effect=[unproven_status, {"ok": True}, unproven_status]),
        ):
            bad_act = client.post(
                f"/api/licensing/{cluster.id}/activate", headers=admin_headers, json={"jwt": jwt_1}
            )
        assert bad_act.status_code == 502
        assert client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()["licensed"] is False

        with (
            patch("services.kubernetes_service.KubernetesService.load_kubeconfig", return_value=MagicMock()),
            patch("services.qkview_service._cwc_request", return_value={"raw": ""}),
        ):
            bad_rcpt = client.post(
                f"/api/licensing/{cluster.id}/receipt", headers=admin_headers, json={"manifest": "signed-manifest"}
            )
        assert bad_rcpt.status_code == 502
        assert client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()["licensed"] is False

        # 3. D-017 positive check: verified post-/status Active + DigitalAssetID promotes licensed=True.
        active_status = {
            "InitialRegistrationStatus": {
                "LicenseStatus": {"State": "Active"},
                "LicenseDetails": {"DigitalAssetID": "asset-bnk-777", "SubscriptionEndDate": "2028-12-31T00:00:00Z"},
            }
        }
        with (
            patch("services.kubernetes_service.KubernetesService.load_kubeconfig", return_value=MagicMock()),
            patch("services.qkview_service.ensure_valid_jwks", return_value={"status": "valid"}),
            patch("services.qkview_service._cwc_request", side_effect=[unproven_status, {"ok": True}, active_status]),
        ):
            ok_act = client.post(
                f"/api/licensing/{cluster.id}/activate", headers=admin_headers, json={"jwt": jwt_1}
            )
        assert ok_act.status_code == 200, ok_act.text
        s_licensed = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert (s_licensed["licensed"], s_licensed["verification_stage"]) == (True, "licensed")

        # 4. Rotating jwt_token via ProjectSecret update MUST invalidate licensed=False ("pending").
        secrets_list = client.get(f"/api/projects/{pid}/secrets", headers=admin_headers).json()["secrets"]
        jwt_sec_id = next(s["id"] for s in secrets_list if "jwt_token" in (s["name"], s.get("target_variable_name")))
        jwt_2 = synthetic_jwt(exp=int((datetime.now(UTC) + timedelta(days=45)).timestamp()))

        rot_resp = client.put(
            f"/api/projects/{pid}/secrets/{jwt_sec_id}/value",
            headers=admin_headers,
            json={"value": jwt_2},
        )
        assert rot_resp.status_code == 200, rot_resp.text
        after_rot = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert after_rot["licensed"] is False
        assert after_rot["verification_stage"] == "bnk_ready"
        assert after_rot["verification_summary"]["stages"]["licensed"]["status"] == "pending"

        # 5. FG-01/FG-02/FG-09: receipt POST ack NEVER promotes licensed; operator mutation without /status proof
        # stays unverified; verified /status promotes only linked BNK-ready stack; expired cached CWC ages out.
        with (
            patch("services.kubernetes_service.KubernetesService.load_kubeconfig", return_value=MagicMock()),
            patch("services.qkview_service._cwc_request", return_value={"message": "manifest accepted"}),
        ):
            ok_rcpt = client.post(
                f"/api/licensing/{cluster.id}/receipt", headers=admin_headers, json={"manifest": "signed-manifest-v2"}
            )
        assert ok_rcpt.status_code == 200, ok_rcpt.text
        db.refresh(cluster)
        assert cluster.meta_data["cwc_license_verification"]["verified"] is False
        assert cluster.meta_data["cwc_license_verification"]["receipt_accepted"] is True
        assert client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()["licensed"] is False

        with patch(
            "routes.licensing._try_operator_dispatch",
            side_effect=[
                {"success": True, "license_state": "Active", "digital_asset_id": "raw-echo"},
                None,
            ],
        ):
            op_unproven = client.post(
                f"/api/licensing/{cluster.id}/activate", headers=admin_headers, json={"jwt": jwt_2}
            )
        assert op_unproven.status_code == 200
        assert client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()["licensed"] is False

        with patch(
            "routes.licensing._try_operator_dispatch",
            side_effect=[
                {"success": True},
                {
                    "success": True,
                    "license_state": "Verification Complete",
                    "digital_asset_id": "asset-bnk-778",
                    "license_expiry_date": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
                    "license_expiry_days": 30,
                },
            ],
        ):
            op_proven = client.post(
                f"/api/licensing/{cluster.id}/activate", headers=admin_headers, json={"jwt": jwt_2}
            )
        assert op_proven.status_code == 200
        assert client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()["licensed"] is True
        db.refresh(vpc_stack)
        db.refresh(gated_stack)
        assert (vpc_stack.bnk_ready, vpc_stack.licensed) == (False, False)
        assert (gated_stack.bnk_ready, gated_stack.licensed) == (False, False)

        # OBS-1: subsequent POST /receipt records cwc_receipt_status without clobbering active /status proof.
        with (
            patch("services.kubernetes_service.KubernetesService.load_kubeconfig", return_value=MagicMock()),
            patch("services.qkview_service._cwc_request", return_value={"message": "telemetry receipt ack"}),
        ):
            rcpt_after_status = client.post(
                f"/api/licensing/{cluster.id}/receipt", headers=admin_headers, json={"manifest": "signed-manifest-v3"}
            )
        assert rcpt_after_status.status_code == 200
        db.refresh(cluster)
        assert cluster.meta_data["cwc_receipt_status"]["receipt_accepted"] is True
        assert cluster.meta_data["cwc_license_verification"]["verified"] is True
        assert client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()["licensed"] is True

        # FG-09: dual-field cached CWC record (both license_expiry_date and license_expiry_days present) expires at reconcile time.
        stale_meta = dict(cluster.meta_data or {})
        stale_cwc = dict(stale_meta["cwc_license_verification"])
        stale_cwc["verified_at"] = (datetime.now(UTC) - timedelta(days=45)).isoformat()
        stale_cwc["license_expiry_date"] = (datetime.now(UTC) - timedelta(days=15)).isoformat()
        stale_cwc["license_expiry_days"] = 30
        stale_meta["cwc_license_verification"] = stale_cwc
        cluster.meta_data = stale_meta
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))
        assert client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()["licensed"] is False
        cluster.meta_data = {**stale_meta, "cwc_license_verification": {**stale_cwc, "license_expiry_days": 2147483647}}
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))
        assert client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()["licensed"] is False

        with patch(
            "routes.licensing._try_operator_dispatch",
            return_value={"success": True, "license_state": "Active", "digital_asset_id": "asset-bnk-779", "license_expiry_days": 2147483647},
        ):
            assert client.get(f"/api/licensing/{cluster.id}/status?force=true", headers=admin_headers).status_code == 200
        assert client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()["licensed"] is True

        del_resp = client.delete(f"/api/projects/{pid}/secrets/{jwt_sec_id}", headers=admin_headers)
        assert del_resp.status_code == 200, del_resp.text
        after_del = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert (after_del["licensed"], after_del["verification_stage"]) == (False, "bnk_ready")

    def test_resolve_once_release_lock_replay_hydration_conflict_and_refresh_rbac(
        self, client, admin_headers, db
    ):
        rel_243 = _seed_deployable_release(
            db,
            manifest_version="2.4.3-3.2900.1-0.0.4",
            flo_version="v2.30.0-0.11.8",
            digest="sha256:1111aaaa",
            ga_label="BNK 2.4.3 GA",
        )
        _seed_deployable_release(
            db,
            manifest_version="2.4.3-ehf-1-3.2900.9-0.0.1",
            flo_version="v2.30.0-0.11.9",
            digest="sha256:ehf0001",
        )

        _seed_lib_module(db, path="aws/l-vpc", variables_schema=[{"name": "vpc_cidr", "type": "string", "default": "10.0.0.0/16"}])
        _seed_lib_module(
            db,
            path="bnk/bnk-prerequisites",
            version="1.4.0",
            variables_schema=[
                {"name": "bnk_manifest_version", "type": "string", "default": "2.4"},
                {"name": "locked_resolved_tag", "type": "string"},
                {"name": "locked_manifest_digest", "type": "string"},
                {"name": "locked_archive_sha256", "type": "string"},
                {"name": "release_refresh_revision", "type": "string"},
            ],
            outputs_metadata=[
                {"name": "resolved_tag"},
                {"name": "manifest_digest"},
                {"name": "archive_sha256"},
                {"name": "bom_sha256"},
                {"name": "release_lock_revision"},
            ],
        )
        _seed_lib_module(
            db,
            path="bnk/l-cneinstall",
            version="1.5.0",
            variables_schema=[
                {"name": "release_lock_revision", "type": "string"},
                {"name": "resolved_bnk_tag", "type": "string"},
                {"name": "manifest_digest", "type": "string"},
            ],
        )
        _seed_lib_module(
            db,
            path="bnk/eks-cluster-install-bnk-prereqs-legacy",
            version="1.2.0",
            variables_schema=[{"name": "bnk_manifest_version", "type": "string", "default": "2.4"}],
            outputs_metadata=[{"name": "manifest_version"}],
        )
        _seed_lib_module(db, path="bnk/l-cneinstance-ready-gate", outputs_metadata=[{"name": "readiness_receipt"}])

        rel = _seed_blueprint_release(
            db,
            "pkgc-lock",
            _bp_manifest(
                "pkgc-lock",
                [
                    {"id": "vpc", "module": "aws/l-vpc"},
                    {"id": "prereqs_120", "module": "bnk/eks-cluster-install-bnk-prereqs-legacy", "version": "1.2.0", "depends_on": ["vpc"], "inputs": {"bnk_manifest_version": "${bnk_manifest_version}"}},
                    {"id": "prereqs", "module": "bnk/bnk-prerequisites", "version": "1.4.0", "depends_on": ["prereqs_120"], "inputs": {"bnk_manifest_version": "${bnk_manifest_version}"}},
                    {"id": "cne", "module": "bnk/l-cneinstall", "version": "1.5.0", "depends_on": ["prereqs"]},
                    {"id": "ready", "module": "bnk/l-cneinstance-ready-gate", "depends_on": ["cne"]},
                ],
                optional_inputs=[
                    {"name": "bnk_manifest_version", "type": "string", "default": "2.4", "source": "user", "description": "bnk"}
                ],
            ),
        )
        db.commit()

        created = client.post(
            f"/api/stacks/releases/{rel['id']}/projects",
            headers=admin_headers,
            json={"name": "pkgc-lock-proj", "cloud_provider": "aws", "variables": {"bnk_manifest_version": "2.4"}},
        ).json()
        pid, sid = created["project_id"], created["stack_instance_id"]

        locked_1 = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert locked_1["deployable_release_id"] == rel_243.id
        assert locked_1["release_selector"] == "2.4"
        assert locked_1["locked_resolved_tag"] == "2.4.3-3.2900.1-0.0.4"
        assert locked_1["locked_manifest_digest"] == "sha256:1111aaaa"
        assert locked_1["locked_bom_sha256"]
        rev_1 = locked_1["release_lock_revision"]
        assert rev_1 and rev_1.startswith("rlock-1-")

        # Sync a newer 2.4.99 release into DB; replay / redeploy MUST reuse frozen 2.4.3 lock!
        rel_2499 = _seed_deployable_release(
            db,
            manifest_version="2.4.99-3.9999.1-0.0.9",
            flo_version="v2.30.99-0.1.0",
            digest="sha256:9999bbbb",
            ga_label="BNK 2.4.99 GA",
        )
        db.commit()

        ParallelExecutionService(db).deploy_project_parallel(pid, create_tasks=False)
        after_replay = client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()
        assert after_replay["deployable_release_id"] == rel_243.id
        assert after_replay["locked_resolved_tag"] == "2.4.3-3.2900.1-0.0.4"
        assert after_replay["release_lock_revision"] == rev_1

        # Post-apply prereq output backfill enriches archive_sha256 while preserving frozen tag.
        mods = _mods_by_key(db, sid)
        t0 = datetime.now(UTC)
        mods["aws/l-vpc"].status = ModuleStatus.APPLIED
        mods["aws/l-vpc"].last_deployed_at = t0
        mods["bnk/eks-cluster-install-bnk-prereqs-legacy"].status = ModuleStatus.APPLIED
        mods["bnk/eks-cluster-install-bnk-prereqs-legacy"].last_deployed_at = t0
        mods["bnk/eks-cluster-install-bnk-prereqs-legacy"].outputs = {"manifest_version": "2.4.3"}
        mods["bnk/bnk-prerequisites"].status = ModuleStatus.APPLIED
        mods["bnk/bnk-prerequisites"].last_deployed_at = t0
        mods["bnk/bnk-prerequisites"].outputs = {
            "resolved_tag": "2.4.3-3.2900.1-0.0.4",
            "manifest_digest": "sha256:1111aaaa",
            "archive_sha256": "sha256:archive777",
        }
        mods["bnk/l-cneinstall"].status = ModuleStatus.APPLIED
        mods["bnk/l-cneinstall"].last_deployed_at = t0
        mods["bnk/l-cneinstall"].outputs = {"reconciliation_revision": "rev-lock-1"}
        mods["bnk/l-cneinstance-ready-gate"].status = ModuleStatus.APPLIED
        mods["bnk/l-cneinstance-ready-gate"].last_deployed_at = t0 + timedelta(seconds=1)
        mods["bnk/l-cneinstance-ready-gate"].outputs = {
            "bnk_ready": True,
            "readiness_receipt": {"stage": "bnk_ready", "verified": True, "reconciliation_revision": "rev-lock-1"},
        }
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))

        # Schema-scoped variable_assembler hydration check (including FG-03 selector-only 1.2.0 module):
        vpc_vars = build_variables(db, mods["aws/l-vpc"])
        prereq_120_vars = build_variables(db, mods["bnk/eks-cluster-install-bnk-prereqs-legacy"])
        prereq_vars = build_variables(db, mods["bnk/bnk-prerequisites"])
        cne_vars = build_variables(db, mods["bnk/l-cneinstall"])
        assert not (set(vpc_vars.keys()) & {"locked_resolved_tag", "release_lock_revision", "resolved_bnk_tag"})
        assert prereq_120_vars["bnk_manifest_version"] == "2.4.3-3.2900.1-0.0.4"
        assert "locked_resolved_tag" not in prereq_120_vars
        assert prereq_vars["bnk_manifest_version"] == "2.4"
        assert prereq_vars["locked_resolved_tag"] == "2.4.3-3.2900.1-0.0.4"
        assert prereq_vars["locked_manifest_digest"] == "sha256:1111aaaa"
        assert prereq_vars["locked_archive_sha256"] == "sha256:archive777"
        assert "resolved_bnk_tag" not in prereq_vars
        assert cne_vars["resolved_bnk_tag"] == "2.4.3-3.2900.1-0.0.4"
        assert cne_vars["manifest_digest"] == "sha256:1111aaaa"
        assert cne_vars["release_lock_revision"] == rev_1
        assert "locked_resolved_tag" not in cne_vars

        # Contradicting prereq resolved_tag or concrete manifest_version fails closed!
        mods["bnk/eks-cluster-install-bnk-prereqs-legacy"].outputs = {"manifest_version": "2.4.99-3.9999.1-0.0.9"}
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))
        db.refresh(mods["bnk/eks-cluster-install-bnk-prereqs-legacy"])
        assert mods["bnk/eks-cluster-install-bnk-prereqs-legacy"].status == ModuleStatus.APPLY_FAILED
        mods["bnk/eks-cluster-install-bnk-prereqs-legacy"].status = ModuleStatus.APPLIED
        mods["bnk/eks-cluster-install-bnk-prereqs-legacy"].deployment_error = None
        mods["bnk/eks-cluster-install-bnk-prereqs-legacy"].outputs = {"manifest_version": "2.4.3-3.2900.1-0.0.4"}
        mods["bnk/bnk-prerequisites"].outputs = {"resolved_tag": "2.4.99-3.9999.1-0.0.9"}
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))
        db.refresh(mods["bnk/bnk-prerequisites"])
        assert mods["bnk/bnk-prerequisites"].status == ModuleStatus.APPLY_FAILED
        assert "contradicting frozen" in (mods["bnk/bnk-prerequisites"].deployment_error or "")

        # Restore prereqs to valid 2.4.3 state -> bnk_ready=True before testing RBAC & refresh-release-lock.
        mods["bnk/bnk-prerequisites"].status = ModuleStatus.APPLIED
        mods["bnk/bnk-prerequisites"].deployment_error = None
        mods["bnk/bnk-prerequisites"].outputs = {"resolved_tag": "2.4.3-3.2900.1-0.0.4", "archive_sha256": "sha256:archive777"}
        db.commit()
        StackDeploymentService(db).update_stack_progress(db.get(StackInstance, sid))
        assert client.get(f"/api/stacks/projects/{pid}/stacks/{sid}", headers=admin_headers).json()["bnk_ready"] is True

        # Non-owner viewer is rejected with 403; inactive target release is rejected with 400.
        outsider = create_user(db, username="pkgc_viewer", email="pkgc_viewer@example.invalid", password="Password123!", role="viewer")
        db.commit()
        outsider_headers = {"Authorization": f"Bearer {create_access_token(data={'sub': outsider.username, 'role': outsider.role})}"}
        assert (
            client.post(
                f"/api/stacks/projects/{pid}/stacks/{sid}/refresh-release-lock",
                headers=outsider_headers,
                json={},
            ).status_code
            == 403
        )

        inactive_rel = _seed_deployable_release(
            db,
            manifest_version="2.4.50-inactive",
            flo_version="v2.30.50",
            digest="sha256:dead",
            is_active=False,
        )
        db.commit()
        assert (
            client.post(
                f"/api/stacks/projects/{pid}/stacks/{sid}/refresh-release-lock",
                headers=admin_headers,
                json={"deployable_release_id": inactive_rel.id},
            ).status_code
            == 400
        )

        # Explicit owner refresh-release-lock upgrades lock to 2.4.99, bumps revision, and resets bnk_ready=False.
        ref_resp = client.post(
            f"/api/stacks/projects/{pid}/stacks/{sid}/refresh-release-lock",
            headers=admin_headers,
            json={},
        )
        assert ref_resp.status_code == 200, ref_resp.text
        ref_body = ref_resp.json()
        assert ref_body["deployable_release_id"] == rel_2499.id
        assert ref_body["locked_resolved_tag"] == "2.4.99-3.9999.1-0.0.9"
        assert ref_body["locked_manifest_digest"] == "sha256:9999bbbb"
        assert ref_body["release_lock_revision"] != rev_1
        assert ref_body["release_lock_revision"].startswith("rlock-2-")
        assert ref_body["infrastructure_created"] is True
        assert ref_body["bnk_ready"] is False
        assert ref_body["licensed"] is False
        assert ref_body["traffic_verified"] is False
        assert ref_body["verification_stage"] == "infrastructure_created"

    def test_cli_and_container_task_post_apply_cluster_stamping_and_lock_parity(
        self, client, admin_headers, db
    ):
        rel = _seed_deployable_release(
            db,
            manifest_version="2.4.3-3.2900.1-0.0.4",
            flo_version="v2.30.0-0.11.8",
            digest="sha256:cli243",
            ga_label="BNK 2.4.3 CLI GA",
        )
        _seed_lib_module(db, path="aws/cli-eks", engine_type="cli")
        _seed_lib_module(
            db,
            path="bnk/cnt-prereqs",
            engine_type="container",
            module_source_kind="artifact",
            pack_manifest={
                "schema_version": 1,
                "image": "registry.example.invalid/bnk-prereqs@sha256:" + ("a" * 64),
                "cluster": {"name_output": "cluster_name", "kubeconfig_output": "kubeconfig"},
            },
        )
        _seed_lib_module(
            db,
            path="bnk/cnt-cneinstall",
            engine_type="container",
            module_source_kind="artifact",
            outputs_metadata=[{"name": "cneinstance_uid"}, {"name": "reconciliation_revision"}],
            pack_manifest={
                "schema_version": 1,
                "image": "registry.example.invalid/bnk-cneinstall@sha256:" + ("b" * 64),
            },
        )
        bp = _seed_blueprint_release(
            db,
            "pkgc-engines",
            _bp_manifest(
                "pkgc-engines",
                [
                    {"id": "cli_eks", "module": "aws/cli-eks"},
                    {"id": "cnt_prereqs", "module": "bnk/cnt-prereqs", "depends_on": ["cli_eks"]},
                    {"id": "cnt_cne", "module": "bnk/cnt-cneinstall", "depends_on": ["cnt_prereqs"]},
                ],
                optional_inputs=[
                    {"name": "bnk_manifest_version", "type": "string", "default": "2.4", "source": "user", "description": "bnk"}
                ],
            ),
        )
        db.commit()

        res = client.post(
            f"/api/stacks/releases/{bp['id']}/projects",
            headers=admin_headers,
            json={"name": "pkgc-task-parity", "cloud_provider": "aws", "variables": {"bnk_manifest_version": "2.4"}},
        ).json()
        pid, sid = res["project_id"], res["stack_instance_id"]
        mods = _mods_by_key(db, sid)

        # 1. CLI task apply registers EKS cluster, stamps deployable_release_id, and updates stack verification.
        mods["aws/cli-eks"].status = "applying"
        cli_task = Task(task_type="apply", status="queued", project_id=pid, module_id=mods["aws/cli-eks"].id)
        db.add(cli_task)
        db.commit()

        eks_outs = {
            "cluster_name": "cli-eks-01",
            "cluster_endpoint": "https://cli-eks-01.eks.amazonaws.com",
            "cluster_certificate_authority_data": _b64("CLI-CA"),
            "region": "us-west-2",
        }
        fake_cli_engine = MagicMock()
        fake_cli_engine.apply.return_value = SimpleNamespace(
            success=True, error_message=None, error_suggestion=None, duration_seconds=0.1
        )
        fake_cli_engine.get_outputs.return_value = eks_outs

        with (
            patch.object(cli_tasks, "get_db_context", side_effect=lambda: contextlib.nullcontext(db)),
            patch.object(cli_tasks, "_build_cli_context", return_value=SimpleNamespace(path="aws/cli-eks", workspace_path=None)),
            patch.object(cli_tasks, "_engine", return_value=fake_cli_engine),
            patch("tasks.cluster_scan_task.enqueue_cluster_scan"),
            patch("tasks._tofu_helpers._trigger_next_stack_module"),
        ):
            cli_out = cli_tasks.run_cli_apply.run(cli_task.id, mods["aws/cli-eks"].id)
        assert cli_out["success"] is True

        eks_cluster = db.query(KubernetesCluster).filter_by(project_id=pid, name="cli-eks-01").one()
        assert eks_cluster.meta_data.get("source_stack_instance_id") == sid
        # FG-08: infrastructure-only EKS apply MUST NOT stamp deployable_release_id before BNK installs.
        assert eks_cluster.deployable_release_id is None

        # 2. Container task apply fails closed when prereq module emits a contradicting resolved_tag,
        # then succeeds + updates cli-eks-01 kubeconfig + stamps deployable_release_id when tag matches!
        cnt_mod = mods["bnk/cnt-prereqs"]
        with tempfile.TemporaryDirectory(prefix="pkgc-cnt-") as ws_dir:
            cnt_mod.status = "applying"
            bad_cnt_task = Task(task_type="apply", status="queued", project_id=pid, module_id=cnt_mod.id)
            db.add(bad_cnt_task)
            db.commit()

            bad_engine = MagicMock()
            bad_engine.apply.return_value = SimpleNamespace(
                success=True,
                outputs={"resolved_tag": "2.4.1-tampered"},
                error_message=None,
                error_suggestion=None,
                duration_seconds=0.1,
            )
            fake_ctx = SimpleNamespace(path="bnk/cnt-prereqs", workspace_path=ws_dir)
            with (
                patch.object(container_tasks, "get_db_context", side_effect=lambda: contextlib.nullcontext(db)),
                patch.object(container_tasks, "_build_engine_and_ctx", return_value=(bad_engine, fake_ctx)),
                patch("tasks.cluster_scan_task.enqueue_cluster_scan"),
            ):
                bad_res = container_tasks.run_container_apply.run(bad_cnt_task.id, cnt_mod.id)
            assert bad_res["success"] is False
            db.refresh(cnt_mod)
            db.refresh(eks_cluster)
            assert cnt_mod.status == "apply_failed"
            assert eks_cluster.deployable_release_id is None
            assert db.get(StackInstance, sid).status == StackInstanceStatus.FAILED

            ok_cnt_task = Task(task_type="apply", status="queued", project_id=pid, module_id=cnt_mod.id)
            db.add(ok_cnt_task)
            db.commit()

            ok_engine = MagicMock()
            ok_engine.apply.return_value = SimpleNamespace(
                success=True,
                outputs={
                    "resolved_tag": "2.4.3-3.2900.1-0.0.4",
                    "archive_sha256": "sha256:cntarch",
                    "cluster_name": "cli-eks-01",
                    "kubeconfig": _portable_kubeconfig("cli-eks-01"),
                },
                error_message=None,
                error_suggestion=None,
                duration_seconds=0.1,
            )
            with (
                patch.object(container_tasks, "get_db_context", side_effect=lambda: contextlib.nullcontext(db)),
                patch.object(container_tasks, "_build_engine_and_ctx", return_value=(ok_engine, fake_ctx)),
                patch("tasks.cluster_scan_task.enqueue_cluster_scan"),
                patch("tasks._tofu_helpers._trigger_next_stack_module"),
            ):
                ok_res = container_tasks.run_container_apply.run(ok_cnt_task.id, cnt_mod.id)
            assert ok_res["success"] is True

            # OBS-2: bnk_prereqs apply alone enriches lock archive_sha256 without stamping cluster.deployable_release_id.
            db.refresh(eks_cluster)
            assert eks_cluster.deployable_release_id is None

            cne_mod = mods["bnk/cnt-cneinstall"]
            for pre_status in (ModuleStatus.INITIALIZED, ModuleStatus.PLANNED):
                cne_mod.status = pre_status
                assert stamp_linked_cluster_release_on_verified_bnk(db, db.get(StackInstance, sid), module=cne_mod) is False
            cne_mod.status = "applying"
            cne_task = Task(task_type="apply", status="queued", project_id=pid, module_id=cne_mod.id)
            db.add(cne_task)
            db.commit()

            cne_engine = MagicMock()
            cne_engine.apply.return_value = SimpleNamespace(
                success=True,
                outputs={"cneinstance_uid": "uid-cnt-1", "reconciliation_revision": "rev-cnt-1"},
                error_message=None,
                error_suggestion=None,
                duration_seconds=0.1,
            )
            cne_ctx = SimpleNamespace(path="bnk/cnt-cneinstall", workspace_path=ws_dir)
            with (
                patch.object(container_tasks, "get_db_context", side_effect=lambda: contextlib.nullcontext(db)),
                patch.object(container_tasks, "_build_engine_and_ctx", return_value=(cne_engine, cne_ctx)),
                patch("tasks.cluster_scan_task.enqueue_cluster_scan"),
            ):
                cne_res = container_tasks.run_container_apply.run(cne_task.id, cne_mod.id)
            assert cne_res["success"] is True

        db.refresh(eks_cluster)
        assert eks_cluster.deployable_release_id == rel.id
        stack_final = db.get(StackInstance, sid)
        assert stack_final.locked_archive_sha256 == "sha256:cntarch"
        assert stack_final.infrastructure_created is True
        assert stack_final.verification_stage == "infrastructure_created"

    def test_dynamic_bom_upgrade_selector_resolution_and_post_completion_stamping(
        self, db, make_project, make_k8s_cluster
    ):
        proj = make_project(name="pkgc-upgrade-proj")
        rel_241 = _seed_deployable_release(
            db,
            manifest_version="2.4.1-3.2850.1-0.0.9",
            flo_version="v2.30.0-0.11.4",
            digest="sha256:u241",
            ga_label="BNK 2.4.1 Dyn GA",
        )
        rel_243 = _seed_deployable_release(
            db,
            manifest_version="2.4.3-3.2900.1-0.0.4",
            flo_version="v2.30.0-0.11.8",
            digest="sha256:u243",
            extra_charts={"charts/f5-dssm": "v1.12.4"},
            ga_label="BNK 2.4.3 Dyn GA",
        )
        rel_250 = _seed_deployable_release(
            db,
            manifest_version="2.5.0-4.100.0-0.0.2",
            flo_version="v2.45.0-0.1.0",
            digest="sha256:u250",
            extra_charts={"charts/f5-dssm": "v1.20.0"},
            ga_label="BNK 2.5.0 Future GA",
            min_k8s="1.33",
            max_k8s="1.36",
        )
        cluster = make_k8s_cluster(name="pkgc-upg-cluster", project=proj)
        cluster.deployable_release_id = rel_241.id

        # FG-07: bind a deployed BNK stack locked to 2.4.1 onto cluster to verify upgrade start/finish sync & mismatch guard.
        upg_cne_lib = _seed_lib_module(
            db,
            path="bnk/upg-cneinstall",
            variables_schema=[{"name": "bnk_manifest_version", "type": "string", "default": "2.4"}],
            outputs_metadata=[{"name": "reconciliation_revision"}],
        )
        upg_rg_lib = _seed_lib_module(db, path="bnk/upg-cneinstance-ready-gate", outputs_metadata=[{"name": "readiness_receipt"}])
        upg_bp = _seed_blueprint_release(
            db,
            "pkgc-upg-bp",
            _bp_manifest("pkgc-upg-bp", [{"id": "cne", "module": "bnk/upg-cneinstall"}, {"id": "rg", "module": "bnk/upg-cneinstance-ready-gate", "depends_on": ["cne"]}]),
        )
        linked_stack = StackInstance(
            name="pkgc-upg-stack",
            project_id=proj.id,
            blueprint_release_id=upg_bp["id"],
            status=StackInstanceStatus.DEPLOYED,
            variables={"bnk_manifest_version": "2.4", "cluster_name": "pkgc-upg-cluster"},
        )
        db.add(linked_stack)
        db.flush()
        cluster.meta_data = {"source_stack_instance_id": linked_stack.id, "associated_stack_instance_ids": [linked_stack.id]}
        t_upg = datetime.now(UTC) - timedelta(seconds=5)
        db.add_all(
            [
                ProjectModule(
                    project_id=proj.id,
                    module_library_id=upg_cne_lib.id,
                    path_in_project="modules/upg-cne",
                    status=ModuleStatus.APPLIED,
                    outputs={"reconciliation_revision": "rev-u1"},
                    last_deployed_at=t_upg,
                    stack_instance_id=linked_stack.id,
                    enabled=True,
                ),
                ProjectModule(
                    project_id=proj.id,
                    module_library_id=upg_rg_lib.id,
                    path_in_project="modules/upg-rg",
                    status=ModuleStatus.APPLIED,
                    outputs={"bnk_ready": True, "readiness_receipt": {"stage": "bnk_ready", "verified": True, "reconciliation_revision": "rev-u1"}},
                    last_deployed_at=t_upg + timedelta(seconds=1),
                    stack_instance_id=linked_stack.id,
                    enabled=True,
                ),
            ]
        )
        db.flush()
        from services.release_lock_service import ensure_stack_release_lock
        from services.stack_verification_service import reconcile_stack_verification

        ensure_stack_release_lock(db, linked_stack, deployable_release_id=rel_241.id)
        reconcile_stack_verification(db, linked_stack)
        assert linked_stack.bnk_ready is True and linked_stack.deployable_release_id == rel_241.id
        db.commit()

        dyn_info = get_known_version_info("v2.45.0-0.1.0", db=db)
        assert dyn_info is not None and dyn_info["label"] == "BNK 2.5.0 Future GA"

        svc = BnkUpgradeService(db)
        avail, err = svc.get_available_versions(cluster.id)
        assert err is None
        assert [v["bnk_manifest_version"] for v in avail[:3]] == [
            "2.5.0-4.100.0-0.0.2",
            "2.4.3-3.2900.1-0.0.4",
            "2.4.1-3.2850.1-0.0.9",
        ]

        scan_snapshot = {
            "bnk_install": {
                "status": "installed",
                "health": "healthy",
                "install_shape": "flo",
                "flo": {
                    "version": "v2.30.0-0.11.4",
                    "pods": 1,
                    "running": 1,
                    "helm_release": {
                        "name": "flo",
                        "namespace": "f5-bnk",
                        "chart": "oci://repo.f5.com/charts/f5-lifecycle-operator",
                    },
                },
                "helm_releases": [
                    {"name": "f5-dssm", "namespace": "f5-bnk", "chart": "oci://repo.f5.com/charts/f5-dssm"},
                ],
                "controller": {"pods": 1, "running": 1},
                "tmm": {"pods": 1, "running": 1, "containers": {"total": 4, "ready": 4}},
                "cne_instance": {},
                "vlans": [],
            },
            "cluster_info": {"version": "v1.33.1"},
        }

        # 1. Plan creation with track selector "2.4" resolves to 2.4.3 BOM versions and does NOT mutate cluster release ID.
        with patch("services.bnk_upgrade_service.ClusterScanner.scan", return_value=scan_snapshot):
            upg_24 = svc.create_upgrade(cluster.id, target_version="2.4", user="testadmin")
        assert upg_24.status == BnkUpgradeStatus.READY
        helm_steps_24 = [s for s in upg_24.plan if s["action"] == "helm_upgrade"]
        assert [s["version"] for s in helm_steps_24] == ["v2.30.0-0.11.8", "v1.12.4"]
        assert all(s["resolved_deployable_release_id"] == rel_243.id for s in helm_steps_24)
        db.refresh(cluster)
        assert cluster.deployable_release_id == rel_241.id

        # 2. Failed upgrade execution MUST preserve previous cluster.deployable_release_id.
        with (
            patch("services.bnk_upgrade_execution_service.HelmService.get_history", return_value=[{"revision": 1}]),
            patch("services.bnk_upgrade_execution_service.HelmService.get_values", return_value={}),
            patch(
                "services.bnk_upgrade_execution_service.HelmService.upgrade_release",
                return_value={"exit_code": 1, "stderr": "simulated chart failure"},
            ),
            patch("services.bnk_upgrade_execution_service.ClusterScanner.scan", return_value=scan_snapshot),
        ):
            failed_upg = svc.execute_upgrade(upg_24.id)
        assert failed_upg.status == BnkUpgradeStatus.FAILED
        db.refresh(cluster)
        db.refresh(linked_stack)
        assert cluster.deployable_release_id == rel_241.id
        assert linked_stack.bnk_ready is False
        assert linked_stack.deployable_release_id == rel_241.id

        # FG-07 mismatch guard: out-of-sync cluster.deployable_release_id blocks unrefreshed stack deploy.
        cluster.deployable_release_id = rel_243.id
        db.flush()
        ok_mis, msg_mis = StackDeploymentService(db).deploy_stack(linked_stack)
        assert ok_mis is False and "mismatches linked cluster" in msg_mis
        cluster.deployable_release_id = rel_241.id
        db.commit()

        # 3. OBS-3: new plan rejects inactive BnkRelease; mid-upgrade catalog toggle still completes & syncs linked stack lock.
        rel_250.bnk_release.is_active = False
        db.commit()
        with patch("services.bnk_upgrade_service.ClusterScanner.scan", return_value=scan_snapshot):
            inactive_plan = svc.create_upgrade(cluster.id, target_version="2.5.0-4.100.0-0.0.2", user="testadmin")
        assert inactive_plan.status == BnkUpgradeStatus.FAILED and "inactive" in (inactive_plan.error_message or "").lower()
        rel_250.bnk_release.is_active = True
        db.commit()

        with patch("services.bnk_upgrade_service.ClusterScanner.scan", return_value=scan_snapshot):
            upg_latest = svc.create_upgrade(cluster.id, target_version="latest", user="testadmin")
        assert upg_latest.status == BnkUpgradeStatus.READY

        rel_250.bnk_release.is_active = False
        db.commit()

        upgraded_calls: list[tuple[str, str]] = []

        def _fake_helm_upgrade(**kwargs):
            upgraded_calls.append((kwargs["release_name"], kwargs["version"]))
            return {"exit_code": 0, "stdout": "upgraded"}

        with (
            patch("services.bnk_upgrade_execution_service.HelmService.get_history", return_value=[{"revision": 2}]),
            patch("services.bnk_upgrade_execution_service.HelmService.get_values", return_value={}),
            patch("services.bnk_upgrade_execution_service.HelmService.upgrade_release", side_effect=_fake_helm_upgrade),
            patch("services.bnk_upgrade_execution_service.BnkUpgradeExecutionMixin._execute_crd_wait", return_value={"message": "ok"}),
            patch("services.bnk_upgrade_execution_service.BnkUpgradeExecutionMixin._execute_manifest_apply", return_value={"message": "ok"}),
            patch("services.bnk_upgrade_execution_service.ClusterScanner.scan", return_value=scan_snapshot),
        ):
            completed_upg = svc.execute_upgrade(upg_latest.id)

        assert completed_upg.status == BnkUpgradeStatus.COMPLETED
        assert upgraded_calls == [("flo", "v2.45.0-0.1.0"), ("f5-dssm", "v1.20.0")]
        db.refresh(cluster)
        db.refresh(linked_stack)
        assert cluster.deployable_release_id == rel_250.id
        assert linked_stack.deployable_release_id == rel_250.id
        assert linked_stack.locked_resolved_tag == "2.5.0-4.100.0-0.0.2"
        assert linked_stack.release_lock_revision.startswith("rlock-2-")
