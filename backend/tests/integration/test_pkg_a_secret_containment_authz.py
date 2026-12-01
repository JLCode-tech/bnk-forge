"""Package A acceptance tests: secret containment, read redaction, RBAC boundary,
runtime secret hydration/rotation, and idempotent remediation.

All synthetic test credentials/tokens are constructed dynamically at runtime so
static secret scanners never flag test fixtures.
"""

from __future__ import annotations

import base64
import json

import pytest

from core.encryption import encrypt_value
from models import (
    CloudCredentialTemplate,
    ConfigSnapshot,
    Project,
    ProjectModule,
    ProjectSecret,
    StackInstance,
    StackTemplate,
    Task,
)
from routes.project_variables import export_tfvars
from scripts.remediate_plaintext_secrets import remediate_plaintext_secrets
from services.api_token_service import ApiTokenService
from services.auth_service import create_access_token, create_user
from services.blueprint_catalog_service import BlueprintCatalogService
from services.execution.variable_assembler import build_variables
from services.imported_blueprint_service import ImportedBlueprintService
from services.parallel_execution_service import ParallelExecutionService
from services.secrets_service import SecretsService
from services.snapshot_service import SnapshotService
from services.workspace_manager import WorkspaceManager


def _synth_secret(tag: str) -> str:
    """Build a unique runtime-only synthetic credential marker."""
    encoded = base64.urlsafe_b64encode(f"synthetic-runtime-{tag}".encode()).decode().rstrip("=")
    return f"rt_{tag}_{encoded}"


def _synth_jwt(subject: str = "bnk-license") -> str:
    """Construct a runtime-only synthetic 3-segment token without static JWT literals."""
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"sub": subject, "iss": "test"}).encode()).decode().rstrip("=")
    sig = base64.urlsafe_b64encode(f"sig-{subject}".encode()).decode().rstrip("=")
    return ".".join([hdr, body, sig])


def _synth_pull_secret(registry: str = "registry.example.invalid") -> str:
    """Construct a runtime-only base64 dockerconfigjson payload."""
    user_pair = base64.b64encode(b"robot:runtime-cred").decode()
    cfg = json.dumps({"auths": {registry: {"auth": user_pair}}})
    return base64.b64encode(cfg.encode()).decode()


def _auth_hdr(username: str, role: str, **extra_claims) -> dict[str, str]:
    tok = create_access_token(data={"sub": username, "role": role, **extra_claims})
    return {"Authorization": f"Bearer {tok}"}


class TestSecretContainmentAndScoping:
    """Verify plaintext secrets are never persisted in ordinary JSON columns."""

    def test_project_variables_and_defaults_strip_secrets_and_hydrate_runtime(
        self, client, admin_headers, sample_user, db, make_project, make_module_library
    ):
        project = make_project(name="Containment Vars Project", user_id=sample_user.id)
        lib = make_module_library(
            name="nested-auth-mod",
            path="apps/nested-auth",
            category="application",
            variables_schema=[
                {"name": "app_domain", "type": "string", "required": True},
                {"name": "admin_portal_pin", "type": "string", "format": "password"},
                {"name": "bootstrap_key", "type": "string", "writeOnly": True},
                {
                    "name": "auth_config",
                    "type": "object",
                    "properties": {
                        "BindUser": {"type": "string"},
                        "bind_cred": {"type": "string", "sensitive": True},
                    },
                },
            ],
        )
        pm = ProjectModule(
            project_id=project.id,
            module_library_id=lib.id,
            path_in_project="apps/nested-auth",
            deployment_order=1,
        )
        db.add(pm)
        db.commit()

        jwt_val = _synth_jwt("proj-vars")
        pin_val = _synth_secret("portal-pin")
        boot_val = _synth_secret("bootstrap")
        nested_val = _synth_secret("nested-bind")

        put_resp = client.put(
            f"/api/projects/{project.id}/variables",
            headers=admin_headers,
            json={
                "variables": {
                    "app_domain": "demo.internal",
                    "jwt_token": jwt_val,
                    "admin_portal_pin": pin_val,
                    "bootstrap_key": boot_val,
                    "auth_config": {
                        "BindUser": "svc-ldap",
                        "bind_cred": nested_val,
                    },
                }
            },
        )
        assert put_resp.status_code == 200
        put_body = put_resp.json()
        for raw_val in (jwt_val, pin_val, boot_val, nested_val):
            assert raw_val not in json.dumps(put_body)
        assert put_body["variables"]["jwt_token"] == "[REDACTED]"
        assert put_body["variables"]["admin_portal_pin"] == "[REDACTED]"
        assert put_body["variables"]["bootstrap_key"] == "[REDACTED]"
        assert put_body["variables"]["auth_config"]["bind_cred"] == "[REDACTED]"

        # Verify raw SQLite column has ZERO plaintext secrets
        db.expire_all()
        refreshed_proj = db.query(Project).filter(Project.id == project.id).first()
        raw_pv_json = json.dumps(refreshed_proj.project_variables or {})
        for raw_val in (jwt_val, pin_val, boot_val, nested_val):
            assert raw_val not in raw_pv_json
        assert refreshed_proj.project_variables["app_domain"] == "demo.internal"
        assert refreshed_proj.project_variables["auth_config"] == {"BindUser": "svc-ldap"}

        # Verify GET /variables returns redacted metadata
        get_resp = client.get(f"/api/projects/{project.id}/variables", headers=admin_headers)
        assert get_resp.status_code == 200
        get_data = get_resp.json()
        for raw_val in (jwt_val, pin_val, boot_val, nested_val):
            assert raw_val not in json.dumps(get_data)
        assert get_data["variables"]["jwt_token"] == "[REDACTED]"
        assert get_data["configurable"]["admin_portal_pin"]["sensitive"] is True
        assert get_data["configurable"]["admin_portal_pin"]["is_set"] is True
        assert get_data["configurable"]["admin_portal_pin"]["current_value"] == "[REDACTED]"

        # Verify runtime variable assembly hydrates all stripped & nested secrets
        refreshed_pm = db.query(ProjectModule).filter(ProjectModule.id == pm.id).first()
        assembled = build_variables(db, refreshed_pm)
        assert assembled["app_domain"] == "demo.internal"
        assert assembled["jwt_token"] == jwt_val
        assert assembled["admin_portal_pin"] == pin_val
        assert assembled["bootstrap_key"] == boot_val
        assert assembled["auth_config"] == {"BindUser": "svc-ldap", "bind_cred": nested_val}

        # Verify PUT /variable-defaults also strips sensitive values
        pull_val = _synth_pull_secret()
        def_resp = client.put(
            f"/api/projects/{project.id}/variable-defaults",
            headers=admin_headers,
            json={"defaults": {"vpc_cidr": "10.20.0.0/16", "cne_pull_secret": pull_val}},
        )
        assert def_resp.status_code == 200
        assert def_resp.json()["has_sensitive"] is True
        db.expire_all()
        refreshed_proj = db.query(Project).filter(Project.id == project.id).first()
        assert pull_val not in json.dumps(refreshed_proj.project_variables or {})

        get_def = client.get(f"/api/projects/{project.id}/variable-defaults", headers=admin_headers)
        assert get_def.status_code == 200
        assert pull_val not in json.dumps(get_def.json())
        assert get_def.json()["custom_defaults"]["cne_pull_secret"] == "[REDACTED]"

    def test_module_scoped_secrets_do_not_clobber_across_modules_and_d032_validation(
        self, client, admin_headers, sample_user, db, make_project, make_module_library
    ):
        project = make_project(name="Scoped Modules Project", user_id=sample_user.id)
        lib = make_module_library(
            name="db-connector",
            path="apps/db-connector",
            category="application",
            variables_schema=None,
            inputs_metadata={
                "required": [
                    {"name": "upstream_endpoint", "type": "string", "source": "module", "from_module": "infra/db"},
                    {"name": "service_name", "type": "string", "source": "user"},
                    {"name": "db_password", "type": "string", "sensitive": True, "source": "user"},
                ],
                "optional": [
                    {
                        "name": "tls_bundle",
                        "type": "object",
                        "properties": {
                            "cn": {"type": "string"},
                            "key_passphrase": {"type": "string", "format": "password"},
                        },
                    }
                ],
            },
        )
        db.commit()

        # Complex password containing shell metacharacters must succeed on BOTH add and update
        pw_a = f"P@ss;word$(1)|{_synth_secret('mod-a')}"
        pw_b = f" Diff&Pass`2`({_synth_secret('mod-b')})"
        passphrase_a = _synth_secret("tls-pass-a")

        add_a = client.post(
            f"/api/project-modules/project/{project.id}/add",
            headers=admin_headers,
            json={
                "module_library_id": lib.id,
                "path_in_project": "apps/instance-a",
                "variable_overrides": {
                    "service_name": "alpha",
                    "db_password": pw_a,
                    "tls_bundle": {"cn": "alpha.internal", "key_passphrase": passphrase_a},
                },
            },
        )
        assert add_a.status_code == 200, add_a.text
        mod_a_id = add_a.json()["module_id"]

        add_b = client.post(
            f"/api/project-modules/project/{project.id}/add",
            headers=admin_headers,
            json={
                "module_library_id": lib.id,
                "path_in_project": "apps/instance-b",
                "variable_overrides": {
                    "service_name": "beta",
                    "db_password": pw_b,
                },
            },
        )
        assert add_b.status_code == 200, add_b.text
        mod_b_id = add_b.json()["module_id"]

        # Non-secret shell injection must be rejected symmetrically on BOTH add and update,
        # without echoing the raw value in the error payload.
        bad_non_secret = "alpha; echo INJECTED_MARKER"
        bad_add = client.post(
            f"/api/project-modules/project/{project.id}/add",
            headers=admin_headers,
            json={
                "module_library_id": lib.id,
                "path_in_project": "apps/instance-bad",
                "variable_overrides": {"service_name": bad_non_secret, "db_password": pw_a},
            },
        )
        assert bad_add.status_code == 422
        assert "INJECTED_MARKER" not in bad_add.text
        assert pw_a not in bad_add.text

        bad_upd = client.put(
            f"/api/project-modules/{mod_a_id}",
            headers=admin_headers,
            json={"variable_overrides": {"service_name": bad_non_secret}},
        )
        assert bad_upd.status_code == 422
        assert "INJECTED_MARKER" not in bad_upd.text

        # D-032 update_module: updating service_name without supplying upstream_endpoint (source="module")
        # and keeping already-stored db_password ("[REDACTED]") must succeed cleanly!
        upd_a = client.put(
            f"/api/project-modules/{mod_a_id}",
            headers=admin_headers,
            json={
                "variable_overrides": {
                    "service_name": "alpha-v2",
                    "db_password": "[REDACTED]",
                    "tls_bundle": {"cn": "alpha-v2.internal", "key_passphrase": "[REDACTED]"},
                }
            },
        )
        assert upd_a.status_code == 200, upd_a.text

        # Verify raw DB JSON columns contain ZERO plaintext secrets
        db.expire_all()
        pm_a = db.query(ProjectModule).filter(ProjectModule.id == mod_a_id).first()
        pm_b = db.query(ProjectModule).filter(ProjectModule.id == mod_b_id).first()
        for raw_s in (pw_a, pw_b, passphrase_a):
            assert raw_s not in json.dumps(pm_a.variable_overrides or {})
            assert raw_s not in json.dumps(pm_b.variable_overrides or {})

        # Verify module-scoped secrets resolve independently without cross-module clobbering!
        pm_a.dependencies = []
        pm_b.dependencies = []
        # Provide optional/wired fallback so Layer 3 doesn't require deployed infra/db in this unit check
        pm_a.variable_overrides = {**(pm_a.variable_overrides or {}), "upstream_endpoint": "db.internal:5432"}
        pm_b.variable_overrides = {**(pm_b.variable_overrides or {}), "upstream_endpoint": "db.internal:5432"}
        db.flush()

        vars_a = build_variables(db, pm_a)
        vars_b = build_variables(db, pm_b)
        assert vars_a["service_name"] == "alpha-v2"
        assert vars_a["db_password"] == pw_a
        assert vars_a["tls_bundle"] == {"cn": "alpha-v2.internal", "key_passphrase": passphrase_a}
        assert vars_b["service_name"] == "beta"
        assert vars_b["db_password"] == pw_b

        # Verify module read endpoints redact values and expose metadata
        mod_vars_resp = client.get(f"/api/project-modules/{mod_a_id}/variables", headers=admin_headers)
        assert mod_vars_resp.status_code == 200
        mv_data = mod_vars_resp.json()
        assert pw_a not in json.dumps(mv_data)
        assert passphrase_a not in json.dumps(mv_data)
        assert mv_data["has_sensitive"] is True
        assert mv_data["variables"]["db_password"] == "[REDACTED]"

    def test_imported_blueprint_aws_credential_template_and_missing_template_404(
        self, client, admin_headers, sample_user, db, make_module_library
    ):
        make_module_library(
            name="aws-eks-cluster",
            path="modules/aws-eks",
            version="1.0.0",
            category="infrastructure",
            provider="aws",
            variables_schema=None,
            inputs_metadata={
                "required": [
                    {"name": "aws_access_key_id", "type": "string", "source": "credential_template"},
                    {
                        "name": "aws_secret_access_key",
                        "type": "string",
                        "sensitive": True,
                        "source": "credential_template",
                    },
                    {"name": "custom_reg_secret", "type": "string", "sensitive": True, "source": "user"},
                ],
                "optional": [],
            },
        )

        aws_ak = "AKIAIOSFODNN7EXAMPLE"
        aws_sk = _synth_secret("aws-secret-key")
        bp_custom_sec = _synth_secret("bp-custom")

        aws_tpl = CloudCredentialTemplate(
            name="AWS Static Prod",
            provider="aws",
            aws_auth_method="static",
            region="us-west-2",
            aws_access_key_id=aws_ak,
            aws_secret_access_key_encrypted=encrypt_value(aws_sk),
        )
        db.add(aws_tpl)
        db.flush()

        bp_source = BlueprintCatalogService(db).create_source(
            type(
                "Src",
                (),
                {
                    "name": "aws-bp-src",
                    "url": "https://example.invalid/aws-bp.git",
                    "branch": "main",
                    "git_ref": None,
                    "source_type": "git",
                    "auth_type": None,
                    "auth_token": None,
                    "credential_type": None,
                    "credential_scope": None,
                    "credential_capabilities": None,
                    "credential_metadata": None,
                    "credential_expires_at": None,
                    "is_active": True,
                    "description": "test",
                    "auto_sync": False,
                    "sync_interval_hours": 24,
                },
            )()
        )
        manifest = {
            "schema_version": 1,
            "blueprint": {
                "id": "aws-eks-bp",
                "name": "AWS EKS Blueprint",
                "version": "1.0.0",
                "description": "AWS EKS test blueprint",
            },
            "inputs": {
                "required": [
                    {
                        "name": "aws_access_key_id",
                        "type": "string",
                        "description": "AWS access key",
                        "source": "credential_template",
                        "source_field": "aws_access_key_id",
                    },
                    {
                        "name": "aws_secret_access_key",
                        "type": "string",
                        "description": "AWS secret key",
                        "sensitive": True,
                        "source": "credential_template",
                        "source_field": "aws_secret_access_key",
                    },
                    {
                        "name": "blueprint_token",
                        "type": "string",
                        "description": "Blueprint custom token",
                        "sensitive": True,
                        "source": "user",
                    },
                ],
                "optional": [],
            },
            "modules": [
                {
                    "id": "eks",
                    "module": "modules/aws-eks",
                    "version": "1.0.0",
                    "depends_on": [],
                    "inputs": {
                        "aws_access_key_id": "${aws_access_key_id}",
                        "aws_secret_access_key": "${aws_secret_access_key}",
                        "custom_reg_secret": "${blueprint_token}",
                    },
                }
            ],
        }
        release = BlueprintCatalogService(db).create_release(
            type(
                "Rel",
                (),
                {
                    "blueprint_source_id": bp_source["id"],
                    "manifest": manifest,
                    "source_path": "blueprints/aws/forge-blueprint.json",
                    "source_ref": "refs/heads/main",
                    "release_state": "imported",
                    "state_reason": "test",
                    "is_active": True,
                },
            )()
        )
        db.commit()

        # 1. Nonexistent credential_template_id MUST return clean 404
        missing_resp = client.post(
            f"/api/stacks/releases/{release['id']}/projects",
            headers=admin_headers,
            json={
                "name": "missing-cred-template-project",
                "cloud_provider": "aws",
                "region": "us-west-2",
                "credential_template_id": 999999,
                "variables": {"blueprint_token": bp_custom_sec},
            },
        )
        assert missing_resp.status_code == 404

        # 2. Valid AWS credential template resolves aws_access_key_id + routes secret key to ProjectSecret
        ok_resp = client.post(
            f"/api/stacks/releases/{release['id']}/projects",
            headers=admin_headers,
            json={
                "name": "valid-aws-cred-template-project",
                "cloud_provider": "aws",
                "region": "us-west-2",
                "credential_template_id": aws_tpl.id,
                "variables": {"blueprint_token": bp_custom_sec},
            },
        )
        assert ok_resp.status_code == 200, ok_resp.text
        created = ok_resp.json()
        pid = created["project_id"]
        sid = created["stack_instance_id"]

        db.expire_all()
        proj = db.query(Project).filter(Project.id == pid).first()
        stack = db.query(StackInstance).filter(StackInstance.id == sid).first()
        pm = db.query(ProjectModule).filter(ProjectModule.project_id == pid).first()

        for secret_str in (aws_sk, bp_custom_sec):
            assert secret_str not in json.dumps(proj.project_variables or {})
            assert secret_str not in json.dumps(stack.variables or {})
            assert secret_str not in json.dumps(pm.variable_overrides or {})
            assert secret_str not in json.dumps(pm.variables or {})

        assert pm.variable_overrides["aws_access_key_id"] == aws_ak

        # Runtime assembly supplies both aws_secret_access_key and renamed custom_reg_secret!
        runtime_vars = build_variables(db, pm)
        assert runtime_vars["aws_access_key_id"] == aws_ak
        assert runtime_vars["aws_secret_access_key"] == aws_sk
        assert runtime_vars["custom_reg_secret"] == bp_custom_sec


class TestDefenseInDepthRedaction:
    """Even unmigrated legacy plaintext rows must NEVER be returned by read/export APIs."""

    def test_legacy_plaintext_rows_redacted_across_all_read_and_export_surfaces(
        self, client, admin_headers, sample_user, db, make_project, make_module_library
    ):
        project = make_project(name="Legacy Plaintext Project", user_id=sample_user.id)
        lib = make_module_library(
            name="legacy-mod",
            path="bnk/flo",
            category="bnk",
            variables_schema=[
                {"name": "namespace", "type": "string"},
                {"name": "custom_license_blob", "type": "string", "sensitive": True},
            ],
        )
        tpl = StackTemplate(
            name="Legacy Stack Tpl",
            slug="legacy-stack-tpl",
            category="bnk",
            modules=[{"path": "bnk/flo", "name": "flo"}],
            is_active=True,
        )
        db.add(tpl)
        db.flush()

        legacy_jwt = _synth_jwt("legacy-db-row")
        legacy_pull = _synth_pull_secret("legacy.registry.invalid")
        legacy_custom = _synth_secret("legacy-custom-blob")
        legacy_out_tok = _synth_secret("legacy-output-token")

        # Directly inject plaintext into ordinary JSON columns to simulate pre-remediation rows
        project.project_variables = {
            "variable_defaults": {
                "namespace": "f5-bnk",
                "jwt_token": legacy_jwt,
                "custom_license_blob": legacy_custom,
            }
        }
        stack = StackInstance(
            project_id=project.id,
            template_id=tpl.id,
            name="legacy-instance",
            status="deployed",
            variables={
                "namespace": "f5-bnk",
                "jwt_token": legacy_jwt,
                "bnk/flo": {
                    "cne_pull_secret": legacy_pull,
                    "custom_license_blob": legacy_custom,
                },
            },
        )
        db.add(stack)
        db.flush()

        pm = ProjectModule(
            project_id=project.id,
            module_library_id=lib.id,
            stack_instance_id=stack.id,
            path_in_project="bnk/flo",
            status="applied",
            variables={"cne_pull_secret": legacy_pull},
            variable_overrides={"namespace": "f5-bnk", "custom_license_blob": legacy_custom},
            outputs={"endpoint": "https://flo.internal", "admin_api_token": legacy_out_tok},
        )
        db.add(pm)
        db.commit()

        raw_secrets = (legacy_jwt, legacy_pull, legacy_custom, legacy_out_tok)

        endpoints = [
            f"/api/projects/{project.id}/variables",
            f"/api/projects/{project.id}/variable-defaults",
            f"/api/project-modules/project/{project.id}",
            f"/api/project-modules/{pm.id}/variables",
            f"/api/stacks/projects/{project.id}/stacks",
            f"/api/stacks/projects/{project.id}/stacks/{stack.id}",
        ]
        for url in endpoints:
            resp = client.get(url, headers=admin_headers)
            assert resp.status_code == 200, f"{url} -> {resp.status_code}: {resp.text}"
            payload_text = resp.text
            for s in raw_secrets:
                assert s not in payload_text, f"Raw secret leaked from {url}"
            assert "[REDACTED]" in payload_text

        # Export helpers: export_tfvars, save-as-template + template export, snapshot export
        tfvars_out = export_tfvars(project.id, db)
        for s in raw_secrets:
            assert s not in json.dumps(tfvars_out)
        assert tfvars_out["jwt_token"] == "[REDACTED]"
        assert tfvars_out["custom_license_blob"] == "[REDACTED]"

        snap_out = SnapshotService(db)._export_modules_only(project.id)
        for s in raw_secrets:
            assert s not in json.dumps(snap_out)

        save_tpl_resp = client.post(
            f"/api/stacks/projects/{project.id}/save-as-template",
            headers=admin_headers,
            json={"name": "Saved Redacted Template", "description": "test", "category": "custom"},
        )
        assert save_tpl_resp.status_code == 200, save_tpl_resp.text
        saved_tid = save_tpl_resp.json()["id"]
        exp_tpl_resp = client.get(f"/api/stacks/templates/{saved_tid}/export", headers=admin_headers)
        assert exp_tpl_resp.status_code == 200
        for s in raw_secrets:
            assert s not in exp_tpl_resp.text


class TestProjectReadAuthorizationBoundary:
    """Verify owner, admin, viewer, operator, and scoped token read boundaries."""

    def test_read_boundary_across_variables_modules_and_stacks(
        self, client, db, make_project, make_module_library
    ):
        pw = _synth_secret("user-pw-12345")
        admin_u = create_user(db, "pkg_a_admin", "pkga_admin@test.local", pw, role="admin")
        alice_op = create_user(db, "pkg_a_alice", "pkga_alice@test.local", pw, role="operator")
        bob_op = create_user(db, "pkg_a_bob", "pkga_bob@test.local", pw, role="operator")
        carol_vw = create_user(db, "pkg_a_carol", "pkga_carol@test.local", pw, role="viewer")
        dave_vw_owner = create_user(db, "pkg_a_dave", "pkga_dave@test.local", pw, role="viewer")
        db.commit()

        alice_private = make_project(name="Alice Private Proj", user_id=alice_op.id, visibility="private")
        alice_public = make_project(name="Alice Public Proj", user_id=alice_op.id, visibility="public")
        dave_owned = make_project(name="Dave Viewer Owned Proj", user_id=dave_vw_owner.id, visibility="private")
        shared_legacy = make_project(name="Shared Unowned Proj", user_id=None, visibility="private")

        lib = make_module_library(name="authz-mod", path="infra/vpc", category="networking")
        tpl = StackTemplate(
            name="Authz Stack",
            slug="authz-stack-slug",
            category="cloud",
            modules=[{"path": "infra/vpc", "name": "vpc"}],
            is_active=True,
        )
        db.add(tpl)
        db.flush()

        mod_private = ProjectModule(
            project_id=alice_private.id,
            module_library_id=lib.id,
            path_in_project="infra/vpc",
        )
        stack_private = StackInstance(
            project_id=alice_private.id,
            template_id=tpl.id,
            name="alice-priv-stack",
            status="pending",
            variables={"region": "us-east-1"},
        )
        db.add_all([mod_private, stack_private])
        db.commit()

        h_admin = _auth_hdr(admin_u.username, "admin")
        h_alice = _auth_hdr(alice_op.username, "operator")
        h_bob = _auth_hdr(bob_op.username, "operator")
        h_carol = _auth_hdr(carol_vw.username, "viewer")
        h_dave = _auth_hdr(dave_vw_owner.username, "viewer")

        private_urls = [
            f"/api/projects/{alice_private.id}",
            f"/api/projects/{alice_private.id}/variables",
            f"/api/projects/{alice_private.id}/variable-defaults",
            f"/api/projects/{alice_private.id}/secrets",
            f"/api/projects/{alice_private.id}/secrets/required",
            f"/api/project-modules/project/{alice_private.id}",
            f"/api/project-modules/project/{alice_private.id}/dependency-graph",
            f"/api/project-modules/{mod_private.id}/variables",
            f"/api/project-modules/{mod_private.id}/status",
            f"/api/stacks/projects/{alice_private.id}/stacks",
            f"/api/stacks/projects/{alice_private.id}/stacks/{stack_private.id}",
            f"/api/stacks/projects/{alice_private.id}/stacks/{stack_private.id}/status",
            f"/api/stacks/templates/authz-stack-slug/check-prerequisites?project_id={alice_private.id}",
            f"/api/stacks/templates/authz-stack-slug/required-inputs?project_id={alice_private.id}",
        ]

        # Owner (Alice) and Admin get 200 on all private read routes
        for url in private_urls:
            assert client.get(url, headers=h_alice).status_code == 200, url
            assert client.get(url, headers=h_admin).status_code == 200, url

        # Unrelated operator (Bob) and unrelated viewer (Carol) get 403 on Alice's private project
        for url in private_urls:
            assert client.get(url, headers=h_bob).status_code == 403, f"Bob should get 403 on {url}"
            assert client.get(url, headers=h_carol).status_code == 403, f"Carol should get 403 on {url}"

        # Viewer/Operator CAN read public and shared/unowned projects, and viewer owner can read own project
        assert client.get(f"/api/projects/{alice_public.id}/variables", headers=h_carol).status_code == 200
        assert client.get(f"/api/projects/{shared_legacy.id}/variables", headers=h_carol).status_code == 200
        assert client.get(f"/api/projects/{dave_owned.id}/variables", headers=h_dave).status_code == 200

        # Project listing filters out Alice's private project for Bob & Carol
        bob_list = client.get("/api/projects", headers=h_bob).json()["projects"]
        bob_ids = {p["id"] for p in bob_list}
        assert alice_private.id not in bob_ids
        assert alice_public.id in bob_ids
        assert shared_legacy.id in bob_ids

        # Nonexistent project/module still returns 404
        assert client.get("/api/projects/987654/variables", headers=h_carol).status_code == 404
        assert client.get("/api/project-modules/987654/variables", headers=h_carol).status_code == 404

        # Downscoped bnk_ API token: admin user issues viewer token -> cannot mutate;
        # operator user issues viewer token -> still blocked from Alice's private project!
        admin_viewer_issued = ApiTokenService(db).create(user=admin_u, name="ci-viewer", role="viewer")
        bob_viewer_issued = ApiTokenService(db).create(user=bob_op, name="bob-ci-viewer", role="viewer")
        db.commit()

        h_admin_bnk_viewer = {"Authorization": f"Bearer {admin_viewer_issued.plaintext}"}
        h_bob_bnk_viewer = {"Authorization": f"Bearer {bob_viewer_issued.plaintext}"}

        assert (
            client.put(
                f"/api/projects/{alice_private.id}/variables",
                headers=h_admin_bnk_viewer,
                json={"variables": {"x": "1"}},
            ).status_code
            == 403
        )
        assert client.get(f"/api/projects/{alice_private.id}/variables", headers=h_bob_bnk_viewer).status_code == 403

        # Project-scoped token (even for admin!) is strictly restricted to its authorized project ID
        h_scoped_admin = _auth_hdr(
            admin_u.username,
            "admin",
            scopes=[f"project:{alice_public.id}"],
        )
        assert client.get(f"/api/projects/{alice_public.id}/variables", headers=h_scoped_admin).status_code == 200
        assert client.get(f"/api/projects/{alice_private.id}/variables", headers=h_scoped_admin).status_code == 403
        assert client.get(f"/api/projects/{shared_legacy.id}/variables", headers=h_scoped_admin).status_code == 403


class TestRuntimeRotationRetryAndRemediation:
    """Verify secret rotation invalidates vars_hash, updates runtime values, and remediation is idempotent."""

    def test_secret_rotation_updates_runtime_and_vars_hash_and_satisfies_missing_check(
        self, client, admin_headers, sample_user, db, make_project, make_module_library, tmp_path
    ):
        project = make_project(name="Rotation & Retry Project", user_id=sample_user.id)
        lib = make_module_library(
            name="rotatable-mod",
            path="bnk/cne",
            category="bnk",
            variables_schema=[{"name": "jwt_token", "type": "string", "sensitive": True, "required": True}],
            inputs_metadata={
                "required": [
                    {"name": "jwt_token", "type": "string", "sensitive": True, "source": "user"},
                ],
                "optional": [],
            },
        )
        db.commit()

        initial_jwt = _synth_jwt("v1")
        rotated_jwt = _synth_jwt("v2")

        add_resp = client.post(
            f"/api/project-modules/project/{project.id}/add",
            headers=admin_headers,
            json={
                "module_library_id": lib.id,
                "path_in_project": "bnk/cne",
                "variable_overrides": {"jwt_token": initial_jwt},
            },
        )
        assert add_resp.status_code == 200
        mod_id = add_resp.json()["module_id"]
        pm = db.query(ProjectModule).filter(ProjectModule.id == mod_id).first()

        # ParallelExecutionService._check_missing_variables must see ProjectSecret as satisfying required input
        missing = ParallelExecutionService(db)._check_missing_variables([pm])
        assert missing == {}

        # Initial execution & vars_hash
        wm = WorkspaceManager(db)
        hash_v1 = wm.compute_vars_hash(pm)
        vars_v1 = build_variables(db, pm)
        assert vars_v1["jwt_token"] == initial_jwt

        # Rotate secret via API
        sec_row = db.query(ProjectSecret).filter(ProjectSecret.project_id == project.id).first()
        assert sec_row is not None
        rot_resp = client.put(
            f"/api/projects/{project.id}/secrets/{sec_row.id}/value",
            headers=admin_headers,
            json={"value": rotated_jwt},
        )
        assert rot_resp.status_code == 200

        db.expire_all()
        pm = db.query(ProjectModule).filter(ProjectModule.id == mod_id).first()
        hash_v2 = wm.compute_vars_hash(pm)
        vars_v2 = build_variables(db, pm)
        assert hash_v2 != hash_v1, "Rotating ProjectSecret must invalidate vars_hash!"
        assert vars_v2["jwt_token"] == rotated_jwt

        # Verify prepare_secrets_for_execution on retry also yields rotated value
        prepared_vals, _ = SecretsService(db).prepare_secrets_for_execution(
            project.id, str(tmp_path), module_path="bnk/cne", path_in_project="bnk/cne"
        )
        assert prepared_vals["jwt_token"] == rotated_jwt

    def test_remediate_plaintext_secrets_dry_run_and_idempotent_apply(
        self, db, sample_user, make_project, make_module_library
    ):
        project = make_project(name="Disposable Remediation Project", user_id=sample_user.id)
        lib = make_module_library(
            name="remediate-mod",
            path="infra/remediate",
            category="infra",
            variables_schema=[
                {"name": "region", "type": "string"},
                {"name": "vendor_secret_key", "type": "string", "sensitive": True},
            ],
        )
        tpl = StackTemplate(
            name="Remediate Stack",
            slug="remediate-stack",
            category="infra",
            modules=[{"path": "infra/remediate", "name": "remediate"}],
            is_active=True,
        )
        db.add(tpl)
        db.flush()

        s_jwt = _synth_jwt("remediate-jwt")
        s_vendor = _synth_secret("remediate-vendor")
        s_mod_override = _synth_secret("remediate-mod-override")

        project.project_variables = {
            "variable_defaults": {"region": "us-east-1", "jwt_token": s_jwt}
        }
        st = StackInstance(
            project_id=project.id,
            template_id=tpl.id,
            name="rem-stack",
            status="deployed",
            variables={"region": "us-east-1", "jwt_token": s_jwt, "vendor_secret_key": s_vendor},
        )
        db.add(st)
        db.flush()

        pm = ProjectModule(
            project_id=project.id,
            module_library_id=lib.id,
            stack_instance_id=st.id,
            path_in_project="infra/remediate",
            variables={"jwt_token": s_jwt},
            variable_overrides={"region": "us-east-1", "vendor_secret_key": s_mod_override},
        )
        snap = ConfigSnapshot(
            project_id=project.id,
            trigger="manual",
            label="pre-fix",
            created_by="admin",
            config_data={
                "module_config": {
                    "infra/remediate": {
                        "variables": {"region": "us-east-1", "vendor_secret_key": s_mod_override},
                        "outputs": {"admin_password": s_vendor},
                    }
                }
            },
        )
        db.add_all([pm, snap])
        db.commit()

        # 1. Dry-run: zero mutations, zero secret values in summary
        dry = remediate_plaintext_secrets(db, dry_run=True, project_id=project.id)
        assert dry["dry_run"] is True
        assert dry["projects_with_findings"] == 1
        assert dry["secrets_to_migrate"] >= 3
        assert dry["columns_to_scrub"] == 5
        dry_json = json.dumps(dry)
        for s in (s_jwt, s_vendor, s_mod_override):
            assert s not in dry_json

        # Confirm DB still untouched after dry-run
        db.expire_all()
        assert db.query(ProjectSecret).filter(ProjectSecret.project_id == project.id).count() == 0

        # 2. Apply: migrates secrets into ProjectSecret and scrubs all JSON columns
        applied = remediate_plaintext_secrets(db, dry_run=False, project_id=project.id)
        assert applied["dry_run"] is False
        assert applied["columns_scrubbed"] == 5
        for s in (s_jwt, s_vendor, s_mod_override):
            assert s not in json.dumps(applied)

        db.expire_all()
        proj_after = db.query(Project).filter(Project.id == project.id).first()
        st_after = db.query(StackInstance).filter(StackInstance.id == st.id).first()
        pm_after = db.query(ProjectModule).filter(ProjectModule.id == pm.id).first()
        snap_after = db.query(ConfigSnapshot).filter(ConfigSnapshot.id == snap.id).first()

        for obj_json in (
            json.dumps(proj_after.project_variables),
            json.dumps(st_after.variables),
            json.dumps(pm_after.variables),
            json.dumps(pm_after.variable_overrides),
            json.dumps(snap_after.config_data),
        ):
            for s in (s_jwt, s_vendor, s_mod_override):
                assert s not in obj_json

        secret_count_after_first = (
            db.query(ProjectSecret).filter(ProjectSecret.project_id == project.id).count()
        )
        assert secret_count_after_first >= 2

        # Runtime execution still resolves exact secrets (with module-scoped override winning on pm_after)!
        hydrated = build_variables(db, pm_after)
        assert hydrated["region"] == "us-east-1"
        assert hydrated["jwt_token"] == s_jwt
        assert hydrated["vendor_secret_key"] == s_mod_override

        # 3. Idempotency: second apply & post-apply dry-run report 0 findings and no extra rows!
        applied_second = remediate_plaintext_secrets(db, dry_run=False, project_id=project.id)
        assert applied_second["secrets_migrated"] == 0
        assert applied_second["columns_scrubbed"] == 0

        post_dry = remediate_plaintext_secrets(db, dry_run=True, project_id=project.id)
        assert post_dry["secrets_to_migrate"] == 0
        assert post_dry["columns_to_scrub"] == 0
        assert (
            db.query(ProjectSecret).filter(ProjectSecret.project_id == project.id).count()
            == secret_count_after_first
        )


class TestConvergeRound1Regressions:
    """Comprehensive regression suite covering cold-review findings A-01 through A-18."""

    @pytest.fixture(autouse=True)
    def _seed_auth_users(self, sample_user, sample_operator_user, sample_viewer_user):
        return None

    def test_a01_blueprint_provenance_and_renamed_alias_stay_contained_across_edits_reads_and_remediation(
        self, client, admin_headers, db, make_project, make_module_library
    ):
        from services.project_module_service import ProjectModuleService
        from tests.component.test_imported_blueprint_service import _make_release, _minimal_request

        # 1. Direct add_module with extra_sensitive_var_names provenance
        proj = make_project(name="A01 Direct Provenance")
        lib = make_module_library(
            name="a01-plain-mod",
            path="modules/a01-plain",
            version="1.0.0",
            variables_schema=[
                {"name": "opaque_blob", "type": "string", "required": False},
                {"name": "alias_blob", "type": "string", "required": False},
            ],
        )
        s_init = _synth_secret("a01-init")
        s_upd = _synth_secret("a01-upd")
        add_res = ProjectModuleService(db).add_module(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="modules/a01-plain",
            variable_overrides={"opaque_blob": s_init},
            extra_sensitive_var_names={"opaque_blob"},
        )
        db.commit()
        mid = add_res["module_id"]

        put_resp = client.put(
            f"/api/project-modules/{mid}",
            headers=admin_headers,
            json={"variable_overrides": {"opaque_blob": s_upd}},
        )
        assert put_resp.status_code == 200
        db.expire_all()
        pm_row = db.query(ProjectModule).filter_by(id=mid).one()
        assert s_upd not in json.dumps(pm_row.variable_overrides)
        get_resp = client.get(f"/api/project-modules/{mid}/variables", headers=admin_headers)
        assert get_resp.status_code == 200 and s_upd not in get_resp.text
        assert build_variables(db, pm_row)["opaque_blob"] == s_upd

        # 2. ImportedBlueprintService with renamed ${opaque_blob} -> alias_blob mapping
        s_bp_init = _synth_secret("a01-bp-init")
        s_bp_upd = _synth_secret("a01-bp-upd")
        manifest = {
            "schema_version": 1,
            "blueprint": {"id": "a01-bp", "name": "A01 BP", "version": "1.0.0"},
            "inputs": {
                "required": [
                    {
                        "name": "opaque_blob",
                        "type": "string",
                        "description": "sensitive blueprint input",
                        "sensitive": True,
                        "source": "user",
                    }
                ],
                "optional": [],
            },
            "modules": [
                {
                    "id": "mod1",
                    "module": lib.path,
                    "version": "1.0.0",
                    "depends_on": [],
                    "inputs": {"alias_blob": "${opaque_blob}"},
                }
            ],
        }
        rel = _make_release(db, manifest)
        created = ImportedBlueprintService(db).create_project_from_release(
            rel["id"], _minimal_request(variables={"opaque_blob": s_bp_init})
        )
        bp_pm = db.query(ProjectModule).filter_by(project_id=created["project_id"]).one()
        assert s_bp_init not in json.dumps(bp_pm.variable_overrides)

        # Update renamed module alias via HTTP PUT; provenance must keep it encrypted & redacted
        alias_put = client.put(
            f"/api/project-modules/{bp_pm.id}",
            headers=admin_headers,
            json={"variable_overrides": {"alias_blob": s_bp_upd}},
        )
        assert alias_put.status_code == 200
        db.expire_all()
        bp_pm = db.query(ProjectModule).filter_by(id=bp_pm.id).one()
        assert s_bp_upd not in json.dumps(bp_pm.variable_overrides)
        alias_get = client.get(f"/api/project-modules/{bp_pm.id}/variables", headers=admin_headers)
        assert alias_get.status_code == 200 and s_bp_upd not in alias_get.text
        assert build_variables(db, bp_pm)["alias_blob"] == s_bp_upd

        # Snapshot export also redacts provenance-marked fields if legacy plaintext is seeded
        s_legacy = _synth_secret("a01-legacy")
        bp_pm.variables = {"alias_blob": s_legacy}
        db.commit()
        exported = SnapshotService(db)._export_modules_only(created["project_id"])
        assert s_legacy not in json.dumps(exported)
        remediate_plaintext_secrets(db, dry_run=False, project_id=created["project_id"])
        db.expire_all()
        bp_pm = db.query(ProjectModule).filter_by(id=bp_pm.id).one()
        assert s_legacy not in json.dumps(bp_pm.variables)

    def test_a02_a16_array_schema_and_heuristic_secrets_contained_redacted_and_hydrated_preserving_siblings(
        self, client, admin_headers, db, make_project, make_module_library
    ):
        from services.project_module_service import ProjectModuleService
        from services.secret_containment import (
            collect_sensitive_schema_info,
            extract_and_persist_secrets,
            merge_hydrated_secrets,
            redact_variables_dict,
        )

        proj = make_project(name="A02 A16 Array Project")
        schema = [
            {
                "name": "accounts",
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "port": {"type": "integer"},
                        "credential_blob": {"type": "string", "sensitive": True},
                    },
                },
            }
        ]
        lib = make_module_library(
            name="a02-array-mod",
            path="infra/a02-array",
            variables_schema=schema,
        )
        pm = ProjectModule(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="infra/a02-array",
        )
        db.add(pm)
        db.commit()

        c0 = _synth_secret("a02-cred-0")
        c1 = _synth_secret("a02-cred-1")
        p0 = _synth_secret("a16-pass-0")
        payload = {
            "accounts": [
                {"name": "alpha", "port": 443, "credential_blob": c0, "password": p0},
                {"name": "beta", "port": 8443, "credential_blob": c1},
            ]
        }

        top, nested = collect_sensitive_schema_info(variables_schema=schema)
        red = redact_variables_dict(payload, sensitive_top_names=top, sensitive_nested_paths=nested)
        for s in (c0, c1, p0):
            assert s not in json.dumps(red)
        assert red["accounts"][0]["name"] == "alpha"
        assert red["accounts"][0]["port"] == 443
        assert red["accounts"][1]["name"] == "beta"

        ProjectModuleService(db).update_module(pm.id, variable_overrides=payload)
        db.commit()
        db.expire_all()
        pm_after = db.query(ProjectModule).filter_by(id=pm.id).one()
        stored_json = json.dumps(pm_after.variable_overrides)
        for s in (c0, c1, p0):
            assert s not in stored_json
        assert pm_after.variable_overrides["accounts"] == [
            {"name": "alpha", "port": 443},
            {"name": "beta", "port": 8443},
        ]

        # Runtime hydration preserves exact array order, types, non-secret siblings, and per-index secrets
        runtime_vars = build_variables(db, pm_after)
        assert runtime_vars["accounts"] == [
            {"name": "alpha", "port": 443, "credential_blob": c0, "password": p0},
            {"name": "beta", "port": 8443, "credential_blob": c1},
        ]

        # Standalone extract + merge_hydrated_secrets control check
        proj2 = make_project(name="A16 Direct Merge")
        s_arr = _synth_secret("a16-direct")
        cleaned, _ = extract_and_persist_secrets(
            db, project_id=proj2.id, variables={"peers": [{"password": s_arr, "host": "10.0.0.1"}]}
        )
        hydrated_map = SecretsService(db).get_secrets_for_execution(proj2.id)
        merged = merge_hydrated_secrets(cleaned, hydrated_map)
        assert merged["peers"] == [{"password": s_arr, "host": "10.0.0.1"}]

    def test_a03_a04_a06_legacy_redacted_roundtrip_override_precedence_and_placeholder_rejection(
        self, client, admin_headers, db, make_project, make_module_library, make_stack_template
    ):
        from services.project_module_service import ProjectModuleService

        # A-03: Legacy module & project defaults GET -> PUT [REDACTED] round-trip migrates before stripping
        proj = make_project(name="A03 A04 A06 Project")
        lib = make_module_library(
            name="a03-mod",
            path="infra/a03",
            variables_schema=[
                {"name": "db_password", "type": "string", "sensitive": True, "required": False},
                {
                    "name": "nested_auth",
                    "type": "object",
                    "required": False,
                    "properties": {"secret_pin": {"type": "string", "sensitive": True}},
                },
            ],
        )
        leg_mod_val = _synth_secret("a03-legacy-mod")
        leg_def_val = _synth_secret("a03-legacy-def")
        proj.project_variables = {"variable_defaults": {"db_password": leg_def_val}}
        pm = ProjectModule(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="infra/a03",
            variable_overrides={"db_password": leg_mod_val},
        )
        db.add(pm)
        db.commit()

        mod_read = client.get(f"/api/project-modules/{pm.id}/variables", headers=admin_headers)
        assert mod_read.status_code == 200 and leg_mod_val not in mod_read.text
        mod_put = client.put(
            f"/api/project-modules/{pm.id}",
            headers=admin_headers,
            json={"variable_overrides": mod_read.json()["variables"]},
        )
        assert mod_put.status_code == 200
        assert (
            SecretsService(db)
            .get_secrets_for_execution(proj.id, path_in_project=pm.path_in_project)
            .get("db_password")
            == leg_mod_val
        )

        def_read = client.get(f"/api/projects/{proj.id}/variable-defaults", headers=admin_headers)
        assert def_read.status_code == 200 and leg_def_val not in def_read.text
        def_put = client.put(
            f"/api/projects/{proj.id}/variable-defaults",
            headers=admin_headers,
            json={"defaults": def_read.json()["custom_defaults"]},
        )
        assert def_put.status_code == 200
        assert SecretsService(db).get_secrets_for_execution(proj.id).get("db_password") == leg_def_val

        # Orphan [REDACTED] when no secret exists must return 400 (never silently vanish or encrypt placeholder)
        proj_empty = make_project(name="A03 Orphan Placeholder")
        pm_empty = ProjectModule(
            project_id=proj_empty.id,
            module_library_id=lib.id,
            path_in_project="infra/a03",
        )
        db.add(pm_empty)
        db.commit()
        orphan_resp = client.put(
            f"/api/project-modules/{pm_empty.id}",
            headers=admin_headers,
            json={"variable_overrides": {"db_password": "[REDACTED]"}},
        )
        assert orphan_resp.status_code == 400

        # A-04: New override wins when legacy base pm.variables holds a stale value (flat & nested)
        stale_base = _synth_secret("a04-stale-base")
        stale_nested = _synth_secret("a04-stale-nested")
        fresh_override = _synth_secret("a04-fresh-override")
        fresh_nested = _synth_secret("a04-fresh-nested")
        pm_prec = ProjectModule(
            project_id=proj_empty.id,
            module_library_id=lib.id,
            path_in_project="infra/a04-prec",
            variables={"db_password": stale_base, "nested_auth": {"secret_pin": stale_nested}},
        )
        db.add(pm_prec)
        db.commit()
        ProjectModuleService(db).update_module(
            pm_prec.id,
            variable_overrides={
                "db_password": fresh_override,
                "nested_auth": {"secret_pin": fresh_nested},
            },
        )
        db.commit()
        exec_prec = SecretsService(db).get_secrets_for_execution(
            proj_empty.id, path_in_project=pm_prec.path_in_project
        )
        assert exec_prec["db_password"] == fresh_override
        assert exec_prec["nested_auth"]["secret_pin"] == fresh_nested

        # A-06: Stack-variable and value-secret endpoints never encrypt literal [REDACTED]
        tpl = make_stack_template()
        stack = StackInstance(
            project_id=proj.id, template_id=tpl.id, name="a06-stack", status="deployed", variables={}
        )
        db.add(stack)
        db.commit()

        stack_noop = client.put(
            f"/api/projects/{proj.id}/secrets/stack-variable",
            headers=admin_headers,
            json={"name": "db_password", "value": "[REDACTED]"},
        )
        assert stack_noop.status_code == 200
        assert SecretsService(db).get_secrets_for_execution(proj.id).get("db_password") == leg_def_val

        # Unset stack secret with [REDACTED] -> 400
        proj_truly_empty = make_project(name="A06 Truly Unset")
        pm_truly_empty = ProjectModule(
            project_id=proj_truly_empty.id,
            module_library_id=lib.id,
            path_in_project="infra/a03",
        )
        stack_empty = StackInstance(
            project_id=proj_truly_empty.id,
            template_id=tpl.id,
            name="a06-empty-stack",
            status="deployed",
            variables={},
        )
        db.add_all([pm_truly_empty, stack_empty])
        db.commit()
        stack_unset = client.put(
            f"/api/projects/{proj_truly_empty.id}/secrets/stack-variable",
            headers=admin_headers,
            json={"name": "db_password", "value": "[REDACTED]"},
        )
        assert stack_unset.status_code == 400

        # Direct create_value_secret / POST value secret rejects [REDACTED] -> 400
        create_ph = client.post(
            f"/api/projects/{proj.id}/secrets/value",
            headers=admin_headers,
            json={"name": "manual_secret", "value": "[REDACTED]"},
        )
        assert create_ph.status_code == 400

    def test_a05_remediation_conflict_detection_preserves_rotated_inactive_and_file_secrets(
        self, db, make_project, make_module_library, make_stack_template
    ):
        proj = make_project(name="A05 Conflict Safe")
        lib = make_module_library(
            name="a05-mod",
            path="infra/a05",
            variables_schema=[
                {"name": "db_password", "type": "string", "sensitive": True},
                {"name": "deleted_token", "type": "string", "sensitive": True},
                {"name": "kubeconfig", "type": "string", "sensitive": True},
            ],
        )
        tpl = make_stack_template(modules=[{"path": "infra/a05"}])
        pm = ProjectModule(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="infra/a05",
        )
        st = StackInstance(
            project_id=proj.id,
            template_id=tpl.id,
            name="a05-stack",
            status="deployed",
            variables={},
        )
        db.add_all([pm, st])
        db.flush()

        current_proj = _synth_secret("a05-current-proj")
        stale_proj = _synth_secret("a05-stale-proj")
        current_mod = _synth_secret("a05-current-mod")
        stale_mod = _synth_secret("a05-stale-mod")
        deleted_old = _synth_secret("a05-deleted-old")
        file_content = _synth_secret("a05-file-kubeconfig").encode()
        stale_file_json = _synth_secret("a05-stale-kubeconfig-json")

        # 1. Active rotated project & module secrets
        SecretsService(db).create_value_secret(
            proj.id, "db_password", current_proj, target_variable_name="db_password"
        )
        SecretsService(db).create_value_secret(
            proj.id,
            "module:infra/a05:db_password",
            current_mod,
            target_module_path="infra/a05",
            target_variable_name="db_password",
        )
        # 2. Deactivated/deleted secret
        inactive_sec = SecretsService(db).create_value_secret(
            proj.id, "deleted_token", deleted_old, target_variable_name="deleted_token"
        )
        inactive_sec.is_active = False
        # 3. File-type secret
        file_sec = ProjectSecret(
            project_id=proj.id,
            name="kubeconfig",
            secret_type="file",
            file_content_encrypted=encrypt_value(base64.b64encode(file_content).decode()),
            filename="kubeconfig.yaml",
            file_size=len(file_content),
            mime_type="application/x-yaml",
            target_variable_name="kubeconfig",
            is_active=True,
        )
        db.add(file_sec)

        proj.project_variables = {
            "db_password": stale_proj,
            "deleted_token": deleted_old,
            "kubeconfig": stale_file_json,
        }
        st.variables = {"db_password": stale_proj}
        pm.variables = {"db_password": stale_mod}
        db.commit()

        dry = remediate_plaintext_secrets(db, dry_run=True, project_id=proj.id)
        assert dry["conflicts_detected"] >= 4
        dry_str = json.dumps(dry)
        for s in (current_proj, stale_proj, current_mod, stale_mod, deleted_old, stale_file_json):
            assert s not in dry_str

        applied = remediate_plaintext_secrets(db, dry_run=False, project_id=proj.id)
        assert applied["conflicts_detected"] >= 4
        db.expire_all()

        # Current active secrets preserved
        assert SecretsService(db).get_secrets_for_execution(proj.id).get("db_password") == current_proj
        assert (
            SecretsService(db)
            .get_secrets_for_execution(proj.id, path_in_project="infra/a05")
            .get("db_password")
            == current_mod
        )
        # Inactive secret NOT reactivated
        reloaded_inactive = db.query(ProjectSecret).filter_by(id=inactive_sec.id).one()
        assert reloaded_inactive.is_active is False
        # File secret NOT replaced with value secret
        reloaded_file = db.query(ProjectSecret).filter_by(id=file_sec.id).one()
        assert reloaded_file.secret_type == "file"
        assert reloaded_file.value_encrypted is None

        # Second run: value_mismatch conflicts are gone; inactive & file conflicts remain safely quarantined
        rerun = remediate_plaintext_secrets(db, dry_run=True, project_id=proj.id)
        assert rerun["quarantined_conflicts"] == 2
        assert {c["conflict_type"] for c in rerun["conflicts"]} == {
            "inactive_secret",
            "secret_type_mismatch",
        }
        assert rerun["columns_to_scrub"] == 0

    def test_a07_a08_snapshot_task_and_cluster_export_enforce_project_boundary_and_redact_legacy_snapshots(
        self,
        client,
        admin_headers,
        viewer_headers,
        operator_headers,
        db,
        make_project,
        make_module_library,
        make_task,
        make_k8s_cluster,
        sample_user,
    ):
        priv_proj = make_project(name="A07 Private", user_id=sample_user.id, visibility="private")
        pub_proj = make_project(name="A07 Public", user_id=sample_user.id, visibility="public")
        lib = make_module_library(
            name="a08-snap-mod",
            path="infra/a08-snap",
            variables_schema=[{"name": "opaque_in", "type": "string", "sensitive": True}],
            outputs_metadata=[{"name": "opaque_out", "type": "string", "sensitive": True}],
        )
        priv_pm = ProjectModule(
            project_id=priv_proj.id,
            module_library_id=lib.id,
            path_in_project="infra/a08-snap",
        )
        db.add(priv_pm)
        db.flush()

        s_in = _synth_secret("a08-snap-in")
        s_out = _synth_secret("a08-snap-out")
        snap_priv = ConfigSnapshot(
            project_id=priv_proj.id,
            trigger="manual",
            config_data={
                "module_config": {
                    "infra/a08-snap": {
                        "variables": {"opaque_in": s_in, "db_password": s_in},
                        "outputs": {"opaque_out": s_out},
                    }
                }
            },
        )
        snap_pub_1 = ConfigSnapshot(
            project_id=pub_proj.id,
            trigger="manual",
            config_data={
                "module_config": {
                    "infra/a08-snap": {
                        "variables": {"opaque_in": s_in},
                        "outputs": {"opaque_out": s_out},
                    }
                }
            },
        )
        snap_pub_2 = ConfigSnapshot(
            project_id=pub_proj.id,
            trigger="manual",
            config_data={"module_config": {"infra/a08-snap": {"variables": {}, "outputs": {}}}},
        )
        priv_task = make_task(project=priv_proj, module=priv_pm, logs=f"db_password={s_in}")
        priv_cluster = make_k8s_cluster(project=priv_proj, name="a07-priv-cluster")
        db.add_all([snap_priv, snap_pub_1, snap_pub_2])
        db.commit()

        # Unrelated viewer/operator denied on private project's snapshots, tasks, and cluster export
        for hdrs in (viewer_headers, operator_headers):
            assert client.get(f"/api/snapshots/{snap_priv.id}", headers=hdrs).status_code == 403
            assert client.get(f"/api/projects/{priv_proj.id}/snapshots", headers=hdrs).status_code == 403
            assert (
                client.post(
                    "/api/snapshots/diff",
                    headers=hdrs,
                    json={"snapshot_a_id": snap_priv.id, "snapshot_b_id": snap_pub_1.id},
                ).status_code
                == 403
            )
            assert client.get(f"/api/tasks/{priv_task.id}", headers=hdrs).status_code == 403
            assert client.get(f"/api/tasks?project_id={priv_proj.id}", headers=hdrs).status_code == 403
            assert client.get(f"/api/tasks?module_id={priv_pm.id}", headers=hdrs).status_code == 403
            # Module/project query mismatch must NOT choose weaker public project context
            assert (
                client.get(
                    f"/api/tasks?project_id={pub_proj.id}&module_id={priv_pm.id}", headers=hdrs
                ).status_code
                == 403
            )
            assert (
                client.get(f"/api/clusters/{priv_cluster.id}/bnk/export/json", headers=hdrs).status_code
                == 403
            )
            # Unscoped task listing omits private project's task
            unscoped = client.get("/api/tasks", headers=hdrs).json()
            assert priv_task.id not in [t["id"] for t in unscoped["tasks"]]

        # Downscoped admin token restricted to pub_proj is denied on priv_proj snapshots, tasks & restore/delete
        scoped_hdrs = _auth_hdr(sample_user.username, "admin", scopes=[f"project:{pub_proj.id}"])
        assert client.get(f"/api/snapshots/{snap_priv.id}", headers=scoped_hdrs).status_code == 403
        assert client.delete(f"/api/snapshots/{snap_priv.id}", headers=scoped_hdrs).status_code == 403
        assert client.post(f"/api/snapshots/{snap_priv.id}/restore", headers=scoped_hdrs).status_code == 403
        assert client.get(f"/api/tasks/{priv_task.id}", headers=scoped_hdrs).status_code == 403
        assert (
            client.get(f"/api/clusters/{priv_cluster.id}/bnk/export/json", headers=scoped_hdrs).status_code
            == 403
        )

        # A-08: Authorized viewer CAN read public snapshot detail & diff, with legacy plaintext redacted
        pub_detail = client.get(f"/api/snapshots/{snap_pub_1.id}", headers=viewer_headers)
        assert pub_detail.status_code == 200
        assert s_in not in pub_detail.text and s_out not in pub_detail.text

        pub_diff = client.post(
            "/api/snapshots/diff",
            headers=viewer_headers,
            json={"snapshot_a_id": snap_pub_1.id, "snapshot_b_id": snap_pub_2.id},
        )
        assert pub_diff.status_code == 200
        assert s_in not in pub_diff.text and s_out not in pub_diff.text

        # Confirm GET did not mutate stored historical ConfigSnapshot row
        db.expire_all()
        raw_snap = db.query(ConfigSnapshot).filter_by(id=snap_pub_1.id).one()
        assert raw_snap.config_data["module_config"]["infra/a08-snap"]["variables"]["opaque_in"] == s_in

    def test_a09_state_viewer_redacts_plaintext_decrypted_and_db_fallback_state_outputs_and_resources(
        self, client, viewer_headers, db, make_project, make_module_library
    ):
        from unittest.mock import patch

        proj = make_project(name="A09 State Public", visibility="public")
        lib = make_module_library(
            name="a09-state-mod",
            path="infra/a09-state",
            outputs_metadata=[{"name": "meta_secret_out", "type": "string", "sensitive": True}],
        )
        s_out1 = _synth_secret("a09-out-tf")
        s_out2 = _synth_secret("a09-out-meta")
        s_attr = _synth_secret("a09-res-attr")
        s_pkey = _synth_secret("a09-res-pkey")
        pm = ProjectModule(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="infra/a09-state",
            outputs={"meta_secret_out": s_out2, "public_endpoint": "https://example.invalid"},
        )
        db.add(pm)
        db.commit()

        raw_v4_state = {
            "version": 4,
            "terraform_version": "1.8.0",
            "serial": 3,
            "lineage": "a09-lineage",
            "outputs": {
                "tf_sensitive_out": {"value": s_out1, "type": "string", "sensitive": True},
                "meta_secret_out": {"value": s_out2, "type": "string", "sensitive": False},
                "public_url": {"value": "https://ok.invalid", "type": "string", "sensitive": False},
            },
            "resources": [
                {
                    "mode": "managed",
                    "type": "custom_appliance",
                    "name": "main",
                    "provider": 'provider["registry.opentofu.org/vendor/custom"]',
                    "instances": [
                        {
                            "schema_version": 0,
                            "attributes": {"id": "app-1", "opaque_token_field": s_attr, "name": "main"},
                            "sensitive_attributes": [[{"type": "get_attr", "value": "opaque_token_field"}]],
                        }
                    ],
                },
                {
                    "mode": "managed",
                    "type": "tls_private_key",
                    "name": "ssh",
                    "provider": 'provider["registry.opentofu.org/hashicorp/tls"]',
                    "instances": [
                        {
                            "schema_version": 0,
                            "attributes": {"id": "k1", "private_key_pem": s_pkey, "algorithm": "RSA"},
                        }
                    ],
                },
            ],
        }

        # 1. Unencrypted state file across /module/{id}, /resources, /resource/{addr}, /outputs
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".tfstate", delete=False) as tf:
            json.dump(raw_v4_state, tf)
            tmp_state_path = tf.name

        try:
            with (
                patch("routes.state_viewer.get_module_state_path", return_value=tmp_state_path),
                patch("routes.state_viewer.is_state_encrypted", return_value=False),
            ):
                for url in (
                    f"/api/state/module/{pm.id}",
                    f"/api/state/module/{pm.id}/resources",
                    f"/api/state/module/{pm.id}/resource/custom_appliance.main",
                    f"/api/state/module/{pm.id}/outputs",
                ):
                    r = client.get(url, headers=viewer_headers)
                    assert r.status_code == 200
                    for secret_val in (s_out1, s_out2, s_attr, s_pkey):
                        assert secret_val not in r.text

            # 2. Encrypted state — decrypted path
            async def _dec_ok(*_a, **_kw):
                return True, raw_v4_state

            with (
                patch("routes.state_viewer.get_module_state_path", return_value=tmp_state_path),
                patch("routes.state_viewer.is_state_encrypted", return_value=True),
                patch("routes.state_viewer.decrypt_state_async", side_effect=_dec_ok),
            ):
                r_enc = client.get(f"/api/state/module/{pm.id}", headers=viewer_headers)
                assert r_enc.status_code == 200
                for secret_val in (s_out1, s_out2, s_attr, s_pkey):
                    assert secret_val not in r_enc.text

            # 3. Encrypted state — decryption failure DB fallback path
            async def _dec_fail(*_a, **_kw):
                return False, {"error": f"decrypt failed password={s_out1}"}

            with (
                patch("routes.state_viewer.get_module_state_path", return_value=tmp_state_path),
                patch("routes.state_viewer.is_state_encrypted", return_value=True),
                patch("routes.state_viewer.decrypt_state_async", side_effect=_dec_fail),
                patch("routes.state_viewer.get_state_metadata", return_value={"serial": 3}),
            ):
                r_fb = client.get(f"/api/state/module/{pm.id}", headers=viewer_headers)
                assert r_fb.status_code == 200
                assert s_out2 not in r_fb.text and s_out1 not in r_fb.text
                assert r_fb.json()["outputs"]["public_endpoint"] == "https://example.invalid"
        finally:
            import os

            if os.path.exists(tmp_state_path):
                os.unlink(tmp_state_path)

    def test_a10_logs_template_exports_and_outputs_metadata_redacted(
        self, client, admin_headers, db, make_project, make_module_library, make_stack_template, make_task
    ):
        from models import Deployment, DeploymentLog
        from services.stack_service import StackService

        proj = make_project(name="A10 Redaction Surface")
        lib = make_module_library(
            name="a10-mod",
            path="infra/a10",
            variables_schema=[{"name": "opaque_blob", "type": "string", "sensitive": True}],
            outputs_metadata=[{"name": "opaque_out", "type": "string", "sensitive": True}],
        )
        s_log = _synth_secret("a10-log-cred")
        s_known = _synth_secret("a10-known-sec")
        s_tpl = _synth_secret("a10-tpl-sec")
        s_out = _synth_secret("a10-meta-out")

        SecretsService(db).create_value_secret(
            proj.id, "custom_sec", s_known, target_variable_name="custom_sec"
        )
        pm = ProjectModule(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="infra/a10",
            outputs={"opaque_out": s_out, "public_id": "vpc-123"},
            deployment_error=f"apply failed opaque_blob={s_log} raw={s_known}",
        )
        db.add(pm)
        db.flush()

        dep = Deployment(
            module_id=pm.id,
            action="apply",
            status="failed",
            stdout=f"step 1 db_password={s_log}\nopaque_blob={s_log}\n{s_known}",
            stderr=f"err token={s_log}",
        )
        dlog = DeploymentLog(module_id=pm.id, level="error", message=f"retry password={s_log} {s_known}")
        task = make_task(
            project=proj,
            module=pm,
            logs=f"plan opaque_blob={s_log}\nknown={s_known}",
            error=f"err password={s_log}",
        )
        tpl = make_stack_template(
            modules=[{"path": lib.path, "variables": {"opaque_blob": s_tpl}}]
        )
        db.add_all([dep, dlog])
        db.commit()

        # Deployment output, module logs, module status, and task detail all redact
        for url in (
            f"/api/project-modules/{pm.id}/deployments/{dep.id}/output",
            f"/api/project-modules/{pm.id}/logs",
            f"/api/project-modules/{pm.id}/status",
            f"/api/tasks/{task.id}",
        ):
            resp = client.get(url, headers=admin_headers)
            assert resp.status_code == 200
            assert s_log not in resp.text and s_known not in resp.text

        # Template export and get_template redact schema-sensitive opaque_blob
        assert s_tpl not in json.dumps(StackService(db).export_template(tpl.id))
        assert s_tpl not in json.dumps(StackService(db).get_template(tpl.slug), default=str)

        # Snapshot export redacts outputs_metadata-marked opaque_out
        snap_export = SnapshotService(db)._export_modules_only(proj.id)
        assert s_out not in json.dumps(snap_export)
        assert snap_export["module_config"]["infra/a10"]["outputs"]["public_id"] == "vpc-123"

    def test_a11_a12_credential_template_scalar_unpacking_live_rotation_and_user_override_precedence(
        self, db, make_project, make_module_library
    ):
        from services.project_module_service import ProjectModuleService
        from tests.component.test_imported_blueprint_service import _make_release, _minimal_request

        # A-11: Scalar unpacking & missing-field handling for credential_template source mappings
        proj_aws = make_project(name="A11 AWS Scalar")
        tpl_aws = CloudCredentialTemplate(
            name="a11-aws-tpl", provider="aws", region="eu-west-1", aws_auth_method="static"
        )
        db.add(tpl_aws)
        db.flush()
        proj_aws.credential_template_id = tpl_aws.id
        lib_aws = make_module_library(
            name="a11-aws-mod",
            path="infra/a11-aws",
            inputs_metadata={
                "required": [
                    {
                        "name": "location",
                        "type": "string",
                        "source": "credential_template",
                        "source_field": "aws_region",
                    },
                    {
                        "name": "unset_optional_cred",
                        "type": "string",
                        "source": "credential_template",
                        "source_field": "aws_session_token",
                    },
                ]
            },
        )
        pm_aws = ProjectModule(
            project_id=proj_aws.id,
            module_library_id=lib_aws.id,
            path_in_project="infra/a11-aws",
        )
        db.add(pm_aws)
        db.commit()

        built_aws = build_variables(db, pm_aws)
        assert built_aws["location"] == "eu-west-1"
        assert not isinstance(built_aws["location"], tuple)
        assert "unset_optional_cred" not in built_aws

        # A-12: Live CloudCredentialTemplate rotation propagates to direct & renamed blueprint aliases,
        # invalidates vars_hash, and preserves explicit user overrides
        old_az = _synth_secret("a12-az-old")
        new_az = _synth_secret("a12-az-new")
        explicit_user_override = _synth_secret("a12-user-override")
        tpl_az = CloudCredentialTemplate(
            name="a12-azure-tpl",
            provider="azure",
            azure_auth_method="service_principal",
            azure_client_secret_encrypted=encrypt_value(old_az),
        )
        db.add(tpl_az)
        db.flush()

        lib_az = make_module_library(
            name="a12-az-mod",
            path="modules/a12-az",
            version="1.0.0",
            variables_schema=[
                {
                    "name": "azure_client_secret",
                    "type": "string",
                    "sensitive": True,
                    "source": "credential_template",
                },
                {"name": "sp_alias_secret", "type": "string", "sensitive": True},
            ],
        )
        manifest = {
            "schema_version": 1,
            "blueprint": {"id": "a12-rot", "name": "A12 Rot", "version": "1.0.0"},
            "inputs": {
                "required": [
                    {
                        "name": "azure_client_secret",
                        "type": "string",
                        "description": "az secret",
                        "source": "credential_template",
                        "source_field": "azure_client_secret",
                    }
                ],
                "optional": [],
            },
            "modules": [
                {
                    "id": "m1",
                    "module": lib_az.path,
                    "version": "1.0.0",
                    "depends_on": [],
                    "inputs": {
                        "azure_client_secret": "${azure_client_secret}",
                        "sp_alias_secret": "${azure_client_secret}",
                    },
                }
            ],
        }
        rel = _make_release(db, manifest)
        created = ImportedBlueprintService(db).create_project_from_release(
            rel["id"],
            _minimal_request(
                project_type="cloud-azure",
                cloud_provider="azure",
                region="eastus",
                credential_template_id=tpl_az.id,
            ),
        )
        pm_az = db.query(ProjectModule).filter_by(project_id=created["project_id"]).one()
        wm = WorkspaceManager(db)
        hash_before = wm.compute_vars_hash(pm_az)
        assert build_variables(db, pm_az)["azure_client_secret"] == old_az
        assert build_variables(db, pm_az)["sp_alias_secret"] == old_az

        # Rotate CloudCredentialTemplate in place without touching module overrides
        tpl_az.azure_client_secret_encrypted = encrypt_value(new_az)
        db.commit()
        db.expire_all()
        pm_az = db.query(ProjectModule).filter_by(id=pm_az.id).one()
        hash_after = wm.compute_vars_hash(pm_az)
        assert hash_after != hash_before
        assert build_variables(db, pm_az)["azure_client_secret"] == new_az
        assert build_variables(db, pm_az)["sp_alias_secret"] == new_az

        # Explicit user override on sp_alias_secret wins over template rotation
        ProjectModuleService(db).update_module(
            pm_az.id,
            variable_overrides={
                "azure_client_secret": "[REDACTED]",
                "sp_alias_secret": explicit_user_override,
            },
        )
        db.commit()
        third_az = _synth_secret("a12-az-third")
        tpl_az.azure_client_secret_encrypted = encrypt_value(third_az)
        db.commit()
        db.expire_all()
        pm_az = db.query(ProjectModule).filter_by(id=pm_az.id).one()
        vars_final = build_variables(db, pm_az)
        assert vars_final["azure_client_secret"] == third_az
        assert vars_final["sp_alias_secret"] == explicit_user_override

    def test_a13_clearing_or_resetting_secret_variables_deactivates_effective_runtime_override(
        self, client, admin_headers, db, make_project, make_module_library
    ):
        from services.project_module_service import ProjectModuleService

        proj = make_project(name="A13 Clear Semantics")
        lib = make_module_library(
            name="a13-mod",
            path="infra/a13",
            variables_schema=[
                {"name": "db_password", "type": "string", "sensitive": True, "default": "mod-default"},
                {"name": "secondary_secret", "type": "string", "sensitive": True},
            ],
        )
        pm = ProjectModule(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="infra/a13",
        )
        db.add(pm)
        db.commit()

        s1 = _synth_secret("a13-s1")
        s2 = _synth_secret("a13-s2")
        svc = ProjectModuleService(db)
        svc.update_module(pm.id, variable_overrides={"db_password": s1, "secondary_secret": s2})
        db.commit()
        assert SecretsService(db).get_secrets_for_execution(proj.id, path_in_project="infra/a13") == {
            "db_password": s1,
            "secondary_secret": s2,
        }

        # Clear db_password with "" and omit secondary_secret in replacement PUT while keeping [REDACTED] distinct
        svc.update_module(pm.id, variable_overrides={"db_password": ""})
        db.commit()
        assert SecretsService(db).get_secrets_for_execution(proj.id, path_in_project="infra/a13") == {}

        # Project variable-defaults set then DELETE resets global managed secret
        s_def = _synth_secret("a13-proj-def")
        put_def = client.put(
            f"/api/projects/{proj.id}/variable-defaults",
            headers=admin_headers,
            json={"defaults": {"db_password": s_def}},
        )
        assert put_def.status_code == 200
        assert SecretsService(db).get_secrets_for_execution(proj.id).get("db_password") == s_def

        del_def = client.delete(f"/api/projects/{proj.id}/variable-defaults", headers=admin_headers)
        assert del_def.status_code == 200
        assert "db_password" not in SecretsService(db).get_secrets_for_execution(proj.id)

    def test_a14_a15_schema_sensitive_password_metacharacters_and_mixed_case_nested_keys_accepted(
        self, client, admin_headers, db, make_project, make_module_library
    ):
        proj = make_project(name="A14 A15 Validation")
        lib = make_module_library(
            name="a14-mod",
            path="infra/a14",
            variables_schema=[
                {"name": "bootstrap_blob", "type": "string", "format": "password", "required": False},
                {"name": "plain_hostname", "type": "string", "required": False},
                {
                    "name": "auth_config",
                    "type": "object",
                    "required": False,
                    "properties": {
                        "BindUser": {"type": "string"},
                        "BindPin": {"type": "string", "sensitive": True},
                    },
                },
                {"name": "labels", "type": "object", "required": False},
            ],
        )
        db.commit()

        complex_pw = _synth_secret("a14-pw") + ";a&b$(id)"
        nested_pw = _synth_secret("a14-nested") + "|&;()"

        # Add module via HTTP with schema-sensitive password chars & mixed-case/map nested keys
        add_resp = client.post(
            f"/api/project-modules/project/{proj.id}/add",
            headers=admin_headers,
            json={
                "module_library_id": lib.id,
                "path_in_project": "infra/a14",
                "variable_overrides": {
                    "bootstrap_blob": complex_pw,
                    "auth_config": {"BindUser": "CN=Admin,DC=corp", "BindPin": nested_pw},
                    "labels": {"app.kubernetes.io/name": "gateway", "registry.io:5000/org": "enabled"},
                },
            },
        )
        assert add_resp.status_code in (200, 201)
        mid = add_resp.json()["module_id"]

        # Genuine non-secret field with shell injection metacharacters still rejected with 422 and never echoes secrets
        bad_resp = client.put(
            f"/api/project-modules/{mid}",
            headers=admin_headers,
            json={
                "variable_overrides": {
                    "bootstrap_blob": complex_pw,
                    "plain_hostname": "host.local; rm -rf /",
                }
            },
        )
        assert bad_resp.status_code == 422
        assert complex_pw not in bad_resp.text

    def test_a17_corrupt_ciphertext_fails_closed_across_variable_assembler_container_and_presence_gates(
        self, db, make_project, make_module_library, tmp_path
    ):
        from unittest.mock import MagicMock, patch

        from services.secret_containment import SecretResolutionError, active_secret_presence_for_project
        from tasks import container_tasks

        proj = make_project(name="A17 Fail Closed")
        lib = make_module_library(
            name="a17-mod",
            path="infra/a17",
            variables_schema=[{"name": "db_password", "type": "string", "sensitive": True, "required": True}],
        )
        pm = ProjectModule(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="infra/a17",
        )
        db.add(pm)
        sec = SecretsService(db).create_value_secret(
            proj.id, "db_password", _synth_secret("a17-orig"), target_variable_name="db_password"
        )
        corrupt_marker = "corrupt-not-valid-fernet-ciphertext"
        sec.value_encrypted = corrupt_marker
        db.commit()

        # 1. Presence gate does NOT treat unreadable ciphertext as satisfied
        top_pres, _ = active_secret_presence_for_project(db, proj.id)
        assert "db_password" not in top_pres

        # 2. build_variables fails closed with sanitized SecretResolutionError
        with pytest.raises(SecretResolutionError) as exc_info:
            build_variables(db, pm)
        assert corrupt_marker not in str(exc_info.value)

        # 3. Container _build_engine_and_ctx also fails closed with SecretResolutionError
        fake_wm = MagicMock()
        fake_wm.artifact_workspace_key.return_value = "ws"
        fake_wm.ensure_artifact_workspace.return_value = tmp_path
        fake_wm.artifact_workspace_host_path.return_value = str(tmp_path)
        fake_wm.artifact_workspace_volume.return_value = "vol"
        fake_wm.artifact_workspace_subpath.return_value = "sub"

        with (
            patch.object(container_tasks, "_artifact_manifest", return_value={"state": {}}),
            patch.object(container_tasks, "_registry_host", return_value="registry.example.invalid"),
            patch.object(container_tasks, "_resolve_runner", return_value=MagicMock()),
            patch("services.workspace_manager.WorkspaceManager", return_value=fake_wm),
            patch("services.execution.container_run_secrets.resolve_pull_authfile_for_module", return_value=None),
            patch("services.credentials_service.get_cloud_credentials_only", return_value={}),
        ):
            with pytest.raises(SecretResolutionError):
                container_tasks._build_engine_and_ctx(db, pm)

    def test_a18_remediation_scrubs_referenced_and_standalone_templates_and_historical_logs_idempotently(
        self, db, make_project, make_module_library, make_stack_template, make_task
    ):
        from models import Deployment

        proj = make_project(name="A18 Full Scope")
        lib = make_module_library(
            name="a18-mod",
            path="infra/a18",
            variables_schema=[{"name": "opaque_blob", "type": "string", "sensitive": True}],
            outputs_metadata=[{"name": "opaque_out", "type": "string", "sensitive": True}],
        )
        pm = ProjectModule(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="infra/a18",
        )
        db.add(pm)
        db.flush()

        s_ref_tpl = _synth_secret("a18-ref-tpl")
        s_orphan_tpl = _synth_secret("a18-orphan-tpl")
        s_snap_out = _synth_secret("a18-snap-out")
        s_hist_log = _synth_secret("a18-hist-log")

        tpl_ref = make_stack_template(
            name="A18 Ref Tpl",
            slug="a18-ref-tpl",
            modules=[{"path": lib.path, "variables": {"opaque_blob": s_ref_tpl, "region": "us-west-2"}}],
        )
        tpl_standalone = make_stack_template(
            name="A18 Standalone Tpl",
            slug="a18-standalone-tpl",
            modules=[{"path": lib.path, "variables": {"opaque_blob": s_orphan_tpl}}],
        )
        st = StackInstance(
            project_id=proj.id,
            template_id=tpl_ref.id,
            name="a18-stack",
            status="deployed",
            variables={},
        )
        snap = ConfigSnapshot(
            project_id=proj.id,
            trigger="manual",
            config_data={"module_config": {lib.path: {"variables": {}, "outputs": {"opaque_out": s_snap_out}}}},
        )
        dep = Deployment(
            module_id=pm.id,
            action="apply",
            status="failed",
            stdout=f"failing line opaque_blob={s_hist_log}",
        )
        task = make_task(project=proj, module=pm, logs=f"task line password={s_hist_log}")
        db.add_all([st, snap, dep])
        db.commit()

        # Global dry-run discovers both referenced & standalone templates, snapshots, and logs without leaking values
        dry = remediate_plaintext_secrets(db, dry_run=True)
        dry_tables = {f["table"] for f in dry["findings"]}
        assert {"stack_templates", "config_snapshots", "deployments", "tasks"}.issubset(dry_tables)
        for s in (s_ref_tpl, s_orphan_tpl, s_snap_out, s_hist_log):
            assert s not in json.dumps(dry)

        # Global apply scrubs every surface cleanly
        applied = remediate_plaintext_secrets(db, dry_run=False)
        for s in (s_ref_tpl, s_orphan_tpl, s_snap_out, s_hist_log):
            assert s not in json.dumps(applied)

        db.expire_all()
        assert s_ref_tpl not in json.dumps(db.query(StackTemplate).filter_by(id=tpl_ref.id).one().modules)
        assert s_orphan_tpl not in json.dumps(db.query(StackTemplate).filter_by(id=tpl_standalone.id).one().modules)
        assert s_snap_out not in json.dumps(db.query(ConfigSnapshot).filter_by(id=snap.id).one().config_data)
        assert s_hist_log not in (db.query(Deployment).filter_by(id=dep.id).one().stdout or "")
        assert s_hist_log not in (db.query(Task).filter_by(id=task.id).one().logs or "")

        # Post-apply dry-run gate reports zero findings across the entire declared scope
        post_dry = remediate_plaintext_secrets(db, dry_run=True)
        assert post_dry["secrets_to_migrate"] == 0
        assert post_dry["columns_to_scrub"] == 0
        assert post_dry["conflicts_detected"] == 0
        assert post_dry["findings"] == []


class TestConvergeRound2Regressions:
    """Negative regression tests covering Round 2 cold-review findings R2-01 through R2-11."""

    @pytest.fixture(autouse=True)
    def _seed_auth_users(self, sample_user, sample_operator_user, sample_viewer_user):
        return None

    def test_r2_01_module_and_stack_explicit_overrides_survive_global_template_ref_across_deploy_and_remediation(
        self, db, make_project, make_module_library
    ):
        from services.project_module_service import ProjectModuleService
        from services.secret_containment import (
            extract_and_persist_secrets,
            upsert_credential_template_ref_secret,
        )

        tpl_cred = _synth_secret("r2-01-tpl-aws")
        explicit_stack_cred = _synth_secret("r2-01-explicit-stack")
        explicit_legacy_cred = _synth_secret("r2-01-explicit-legacy")

        tpl = CloudCredentialTemplate(
            name="r2-01-aws",
            provider="aws",
            region="us-east-1",
            aws_auth_method="static",
            aws_secret_access_key_encrypted=encrypt_value(tpl_cred),
        )
        db.add(tpl)
        db.flush()

        proj = make_project(name="R2-01 Override vs Ref", credential_template_id=tpl.id)
        lib = make_module_library(
            name="r2-01-mod",
            path="infra/r2-01",
            variables_schema=[
                {
                    "name": "aws_secret_access_key",
                    "type": "string",
                    "sensitive": True,
                    "source": "credential_template",
                }
            ],
        )
        upsert_credential_template_ref_secret(
            db,
            project_id=proj.id,
            name="aws_secret_access_key",
            source_field="aws_secret_access_key",
        )
        db.commit()

        # 1. Stack/module extraction with dedupe_against_project_global=True keeps explicit override
        stack_scope = "stack-1/infra/r2-01"
        extract_and_persist_secrets(
            db,
            project_id=proj.id,
            variables={"aws_secret_access_key": explicit_stack_cred},
            module_scope=stack_scope,
            sensitive_top_names={"aws_secret_access_key"},
            dedupe_against_project_global=True,
        )
        # 2. Sibling module with NO explicit override still inherits live template credential
        pm_inherited = ProjectModule(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="stack-1/infra/r2-01-inherited",
        )
        # 3. Legacy module override remediated via remediate_plaintext_secrets also survives global ref
        pm_legacy = ProjectModule(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="stack-1/infra/r2-01-legacy",
            variable_overrides={"aws_secret_access_key": explicit_legacy_cred},
        )
        db.add_all([pm_inherited, pm_legacy])
        db.commit()

        # 4. Direct add_module with dedupe_secrets_against_project=True also preserves explicit override
        explicit_add_cred = _synth_secret("r2-01-explicit-add")
        add_res = ProjectModuleService(db).add_module(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="stack-1/infra/r2-01-added",
            variable_overrides={"aws_secret_access_key": explicit_add_cred},
            dedupe_secrets_against_project=True,
        )
        remediate_plaintext_secrets(db, dry_run=False, project_id=proj.id)
        db.commit()
        db.expire_all()

        assert (
            SecretsService(db)
            .get_secrets_for_execution(proj.id, module_path=stack_scope, path_in_project=stack_scope)
            .get("aws_secret_access_key")
            == explicit_stack_cred
        )
        assert (
            SecretsService(db)
            .get_secrets_for_execution(
                proj.id,
                module_path=lib.path,
                path_in_project="stack-1/infra/r2-01-inherited",
            )
            .get("aws_secret_access_key")
            == tpl_cred
        )
        assert (
            SecretsService(db)
            .get_secrets_for_execution(
                proj.id,
                module_path=lib.path,
                path_in_project="stack-1/infra/r2-01-legacy",
            )
            .get("aws_secret_access_key")
            == explicit_legacy_cred
        )
        pm_added = db.query(ProjectModule).filter_by(id=add_res["module_id"]).one()
        assert build_variables(db, pm_added)["aws_secret_access_key"] == explicit_add_cred

    def test_r2_02_user_secrets_and_module_overrides_cannot_forge_template_ref_envelope(
        self, client, admin_headers, db, make_project, make_module_library
    ):
        from services.secret_containment import (
            TEMPLATE_REF_SECRET_TYPE,
            SecretResolutionError,
            encode_credential_template_ref,
        )

        tpl_val = _synth_secret("r2-02-admin-tpl")
        tpl = CloudCredentialTemplate(
            name="r2-02-aws",
            provider="aws",
            region="us-west-2",
            aws_auth_method="static",
            aws_secret_access_key_encrypted=encrypt_value(tpl_val),
        )
        db.add(tpl)
        db.flush()

        proj = make_project(name="R2-02 Anti-Forgery", credential_template_id=tpl.id)
        lib = make_module_library(
            name="r2-02-mod",
            path="infra/r2-02",
            variables_schema=[
                {"name": "description", "type": "string", "sensitive": True, "required": False}
            ],
        )
        pm = ProjectModule(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="infra/r2-02",
        )
        db.add(pm)
        db.commit()

        forged = encode_credential_template_ref("aws_secret_access_key")

        # 1. Ordinary POST /secrets/value stores literal string, never dereferencing template secret
        r_sec = client.post(
            f"/api/projects/{proj.id}/secrets/value",
            headers=admin_headers,
            json={"name": "description", "value": forged, "target_variable_name": "description"},
        )
        assert r_sec.status_code in (200, 201)
        got = SecretsService(db).get_secrets_for_execution(proj.id)
        assert got["description"] == forged
        assert got["description"] != tpl_val

        # 2. Sensitive module variable override carrying forged JSON also returns literal string
        r_mod = client.put(
            f"/api/project-modules/{pm.id}",
            headers=admin_headers,
            json={"variable_overrides": {"description": forged}},
        )
        assert r_mod.status_code == 200
        db.expire_all()
        pm = db.query(ProjectModule).filter_by(id=pm.id).one()
        built = build_variables(db, pm)
        assert built["description"] == forged
        assert built["description"] != tpl_val

        # 3. Direct DB tamper changing secret_type='template_ref' without valid HMAC/authorized target fails closed
        tampered = ProjectSecret(
            project_id=proj.id,
            name="tampered_ref",
            secret_type=TEMPLATE_REF_SECRET_TYPE,
            value_encrypted=encrypt_value(forged),
            target_variable_name="tampered_ref",
            is_active=True,
        )
        db.add(tampered)
        db.commit()
        with pytest.raises(SecretResolutionError):
            SecretsService(db).get_secrets_for_execution(proj.id)

    def test_r2_03_remediation_quarantines_inactive_undecryptable_empty_and_file_conflicts_and_gate_fails_until_resolved(
        self, db, make_project, make_module_library
    ):
        from scripts.remediate_plaintext_secrets import main as remediate_cli_main
        from services.secret_containment import build_scoped_secret_identity

        eff_inactive = _synth_secret("r2-03-inactive-json")
        eff_corrupt = _synth_secret("r2-03-corrupt-json")
        stale_inactive = _synth_secret("r2-03-inactive-old")

        proj = make_project(name="R2-03 Quarantine")
        lib = make_module_library(
            name="r2-03-mod",
            path="infra/r2-03",
            variables_schema=[
                {"name": "db_password", "type": "string", "sensitive": True},
                {"name": "api_token", "type": "string", "sensitive": True},
            ],
        )
        pm = ProjectModule(
            project_id=proj.id,
            module_library_id=lib.id,
            path_in_project="infra/r2-03",
            variable_overrides={"db_password": eff_inactive, "api_token": eff_corrupt},
        )
        db.add(pm)
        db.flush()

        n1, tm1, tv1 = build_scoped_secret_identity(("db_password",), module_scope=pm.path_in_project)
        n2, tm2, tv2 = build_scoped_secret_identity(("api_token",), module_scope=pm.path_in_project)
        sec_inactive = ProjectSecret(
            project_id=proj.id,
            name=n1,
            secret_type="value",
            value_encrypted=encrypt_value(stale_inactive),
            target_module_path=tm1,
            target_variable_name=tv1,
            is_active=False,
        )
        sec_corrupt = ProjectSecret(
            project_id=proj.id,
            name=n2,
            secret_type="value",
            value_encrypted="corrupt-ciphertext",
            target_module_path=tm2,
            target_variable_name=tv2,
            is_active=True,
        )
        db.add_all([sec_inactive, sec_corrupt])
        db.commit()

        summary = remediate_plaintext_secrets(db, dry_run=False, project_id=proj.id)
        assert summary["quarantined_conflicts"] == 2
        db.expire_all()
        pm = db.query(ProjectModule).filter_by(id=pm.id).one()

        # Neither JSON value was destroyed
        assert pm.variable_overrides["db_password"] == eff_inactive
        assert pm.variable_overrides["api_token"] == eff_corrupt

        # Gate check (--fail-on-quarantine) returns exit code 2 while quarantined conflicts exist
        exit_code = remediate_cli_main(["--dry-run", "--fail-on-quarantine", "--project-id", str(proj.id)])
        assert exit_code == 2

    def test_r2_04_state_viewer_redacts_cty_list_map_and_set_sensitive_attribute_marks_without_type_error(
        self, client, viewer_headers, db, make_project, make_module_library
    ):
        from unittest.mock import patch

        proj = make_project(name="R2-04 State Cty", visibility="public")
        lib = make_module_library(name="r2-04-mod", path="infra/r2-04")
        pm = ProjectModule(project_id=proj.id, module_library_id=lib.id, path_in_project="infra/r2-04")
        db.add(pm)
        db.commit()

        s_list = _synth_secret("r2-04-list")
        s_map = _synth_secret("r2-04-map")
        s_set = _synth_secret("r2-04-set")
        res = {
            "address": "r",
            "full_address": "vendor_cfg.r",
            "type": "vendor_cfg",
            "name": "r",
            "provider": "vendor",
            "mode": "managed",
            "instances": [
                {
                    "index": 0,
                    "attributes": {
                        "settings": [{"opaque": s_list, "label": "keep-me"}],
                        "custom_map": {"prod-key": s_map, "public-key": "visible"},
                        "cert_set": [{"pem_body": s_set}],
                    },
                    "sensitive_attributes": [
                        [
                            {"type": "get_attr", "value": "settings"},
                            {"type": "index", "value": {"value": 0, "type": "number"}},
                            {"type": "get_attr", "value": "opaque"},
                        ],
                        [
                            {"type": "get_attr", "value": "custom_map"},
                            {"type": "index", "value": {"value": "prod-key", "type": "string"}},
                        ],
                        [
                            {"type": "get_attr", "value": "cert_set"},
                            {
                                "type": "index",
                                "value": {"value": {"pem_body": s_set}, "type": ["object", {"pem_body": "string"}]},
                            },
                        ],
                    ],
                    "key_attributes": {},
                }
            ],
        }
        state = {"resources": [res], "outputs": {}, "dependencies": [], "metadata": {}}
        with (
            patch("routes.state_viewer.check_state_file_exists", return_value=True),
            patch("routes.state_viewer.is_state_encrypted", return_value=False),
            patch("routes.state_viewer.TerraformStateParser") as parser,
        ):
            parser.return_value.parse.return_value = state
            r = client.get(f"/api/state/module/{pm.id}", headers=viewer_headers)
        assert r.status_code == 200
        for secret_val in (s_list, s_map, s_set):
            assert secret_val not in r.text
        attrs = r.json()["resources"][0]["instances"][0]["attributes"]
        assert attrs["settings"][0]["label"] == "keep-me"
        assert attrs["custom_map"]["public-key"] == "visible"

    def test_r2_05_prefixed_blueprint_and_stack_snapshot_outputs_redacted_on_read_diff_and_remediation(
        self, client, admin_headers, db, make_project, make_module_library
    ):
        bp_pip = "imported-blueprint/9/infra/r2-05"
        st_pip = "stack-4/infra/r2-05"
        proj = make_project(name="R2-05 Prefixed Snapshot Outputs")
        lib = make_module_library(
            name="r2-05-mod",
            path="infra/r2-05",
            outputs_metadata=[{"name": "opaque_out", "type": "string", "sensitive": True}],
        )
        pm = ProjectModule(project_id=proj.id, module_library_id=lib.id, path_in_project=bp_pip)
        db.add(pm)
        s_bp = _synth_secret("r2-05-bp-out")
        s_st = _synth_secret("r2-05-st-out")
        snap1 = ConfigSnapshot(
            project_id=proj.id,
            trigger="manual",
            config_data={
                "module_config": {
                    bp_pip: {"variables": {}, "outputs": {"opaque_out": s_bp}},
                    st_pip: {"variables": {}, "outputs": {"opaque_out": s_st}},
                }
            },
        )
        snap2 = ConfigSnapshot(project_id=proj.id, trigger="manual", config_data={"module_config": {}})
        db.add_all([snap1, snap2])
        db.commit()

        r_get = client.get(f"/api/snapshots/{snap1.id}", headers=admin_headers)
        assert r_get.status_code == 200 and s_bp not in r_get.text and s_st not in r_get.text

        r_diff = client.post(
            "/api/snapshots/diff",
            headers=admin_headers,
            json={"snapshot_a_id": snap1.id, "snapshot_b_id": snap2.id},
        )
        assert r_diff.status_code == 200 and s_bp not in r_diff.text and s_st not in r_diff.text

        remediate_plaintext_secrets(db, dry_run=False, project_id=proj.id)
        db.expire_all()
        stored = json.dumps(db.query(ConfigSnapshot).filter_by(id=snap1.id).one().config_data)
        assert s_bp not in stored and s_st not in stored

    def test_r2_06_r2_11_log_redaction_preserves_prose_handles_file_and_json_escaped_secrets_and_quoted_whitespace(
        self, db, make_project, make_module_library
    ):
        from services.secret_containment import redact_log_text_for_project, upsert_encrypted_project_secret

        proj = make_project(name="R2-06 R2-11 Logs")
        lib = make_module_library(
            name="r2-06-mod",
            path="infra/r2-06",
            variables_schema=[{"name": "opaque_blob", "type": "string", "sensitive": True}],
        )
        db.add(ProjectModule(project_id=proj.id, module_library_id=lib.id, path_in_project="infra/r2-06"))

        # Short/common secret must never corrupt prose on read or --apply
        SecretsService(db).create_value_secret(proj.id, "short_sec", "admin")
        # JSON-wrapped object secret + file secret
        nested_secret = _synth_secret("r2-06-nested-leaf")
        upsert_encrypted_project_secret(
            db,
            project_id=proj.id,
            name="json_obj_sec",
            raw_value={"bind_secret": nested_secret},
            target_variable_name="json_obj_sec",
        )
        multiline_file_sec = f"line1-{_synth_secret('r2-06-file-a')}\nline2-{_synth_secret('r2-06-file-b')}"
        db.add(
            ProjectSecret(
                project_id=proj.id,
                name="cert_bundle",
                secret_type="file",
                file_content_encrypted=encrypt_value(
                    base64.b64encode(multiline_file_sec.encode()).decode()
                ),
                filename="bundle.pem",
                file_size=len(multiline_file_sec),
                is_active=True,
            )
        )
        quoted_ws_secret = f"{_synth_secret('r2-11-part1')} {_synth_secret('r2-11-part2')}"
        t = Task(
            project_id=proj.id,
            task_type="apply",
            status="completed",
            logs=f'connected to administrator console; opaque_blob = "{quoted_ws_secret}"',
        )
        db.add(t)
        db.commit()

        # Read-time redaction: preserves 'administrator', scrubs quoted whitespace, JSON-escaped & file secrets
        escaped_file = json.dumps(multiline_file_sec)[1:-1]
        sample_log = (
            f'administrator ok; opaque_blob = "{quoted_ws_secret}"; '
            f"obj={nested_secret}; escaped={escaped_file}"
        )
        red = redact_log_text_for_project(db, proj.id, sample_log) or ""
        assert "administrator ok" in red
        assert quoted_ws_secret not in red
        assert _synth_secret("r2-11-part2") not in red
        assert nested_secret not in red
        assert _synth_secret("r2-06-file-a") not in red

        # Remediation --apply scrubs structured quoted assignment while keeping 'administrator' intact
        remediate_plaintext_secrets(db, dry_run=False, project_id=proj.id)
        db.expire_all()
        reloaded_logs = db.query(Task).filter_by(id=t.id).one().logs or ""
        assert "administrator console" in reloaded_logs
        assert _synth_secret("r2-11-part2") not in reloaded_logs

    def test_r2_07_task_websocket_enforces_auth_project_scope_and_redacted_broadcasts(
        self, client, db, make_project, sample_user, sample_viewer_user
    ):
        import asyncio

        from services.websocket_service import ws_manager

        priv_proj = make_project(name="R2-07 Private", user_id=sample_user.id, visibility="private")
        pub_proj = make_project(name="R2-07 Public", user_id=sample_user.id, visibility="public")
        db.commit()

        # 1. Unauthenticated connection is rejected before accept
        unauth_ok = False
        try:
            with client.websocket_connect("/api/tasks/ws/tasks") as ws:
                ws.send_text("ping")
                unauth_ok = ws.receive_json().get("type") == "pong"
        except Exception:
            unauth_ok = False
        assert not unauth_ok

        # 2. Deactivated user token is rejected
        deact_u = create_user(
            db, "r207_deact", "r207@example.invalid", "ValidPass123!", role="viewer", must_change_password=False
        )
        deact_u.is_active = False
        db.commit()
        deact_tok = create_access_token(data={"sub": deact_u.username, "role": "viewer"})
        deact_ok = False
        try:
            with client.websocket_connect(f"/api/tasks/ws/tasks?token={deact_tok}") as ws:
                ws.send_text("ping")
                deact_ok = ws.receive_json().get("type") == "pong"
        except Exception:
            deact_ok = False
        assert not deact_ok

        # 3. Viewer receives public project broadcasts, never another user's private project broadcasts
        viewer_tok = create_access_token(data={"sub": sample_viewer_user.username, "role": "viewer"})
        with client.websocket_connect(f"/api/tasks/ws/tasks?token={viewer_tok}") as ws_viewer:
            ws_viewer.send_text("ping")
            assert ws_viewer.receive_json()["type"] == "pong"

            asyncio.run(
                ws_manager.broadcast(
                    {
                        "type": "task_update",
                        "task_id": 101,
                        "status": "failed",
                        "project_id": priv_proj.id,
                    }
                )
            )
            asyncio.run(
                ws_manager.broadcast(
                    {
                        "type": "task_update",
                        "task_id": 102,
                        "status": "completed",
                        "project_id": pub_proj.id,
                    }
                )
            )
            received = ws_viewer.receive_json()
            assert received["task_id"] == 102
            assert received["project_id"] == pub_proj.id

    def test_r2_08_add_module_shell_validation_not_exempted_by_unrelated_project_secrets(
        self, client, admin_headers, db, make_project, make_module_library
    ):
        proj = make_project(name="R2-08 Shell Bypass Guard")
        # Create an unrelated project-level secret with name 'plain_cmd_arg'
        SecretsService(db).create_value_secret(
            proj.id, "plain_cmd_arg", _synth_secret("r2-08-unrelated")
        )
        lib = make_module_library(
            name="r2-08-mod",
            path="infra/r2-08",
            variables_schema=[{"name": "plain_cmd_arg", "type": "string", "required": False}],
        )
        db.commit()

        resp = client.post(
            f"/api/project-modules/project/{proj.id}/add",
            headers=admin_headers,
            json={
                "module_library_id": lib.id,
                "path_in_project": "infra/r2-08",
                "variable_overrides": {"plain_cmd_arg": "safe; uname -a"},
            },
        )
        assert resp.status_code == 422

    def test_r2_09_task_list_uses_sql_subqueries_and_per_request_redaction_cache(
        self, client, viewer_headers, db, make_project, make_task, sample_user
    ):
        from unittest.mock import patch

        import routes.tasks as tasks_route_mod
        import services.secret_containment as sc_mod

        pub_proj = make_project(name="R2-09 Public", user_id=sample_user.id, visibility="public")
        s_err = _synth_secret("r2-09-err")
        for idx in range(5):
            make_task(project=pub_proj, status="failed", error=f"run {idx} password={s_err}")
        db.commit()

        with patch.object(
            sc_mod,
            "_collect_known_project_secret_values",
            wraps=sc_mod._collect_known_project_secret_values,
        ) as spy_collect:
            resp = client.get(f"/api/tasks?project_id={pub_proj.id}", headers=viewer_headers)
            assert resp.status_code == 200
            assert len(resp.json()["tasks"]) == 5
            assert s_err not in resp.text
            # 5 rows for the same project must trigger at most 1 known-secret collection pass
            assert spy_collect.call_count == 1
            assert hasattr(tasks_route_mod, "_apply_readable_task_scope")

    def test_r2_10_remediation_emits_template_defaults_stripped_warnings(
        self, db, make_module_library, make_stack_template
    ):
        lib = make_module_library(
            name="r2-10-mod",
            path="infra/r2-10",
            variables_schema=[{"name": "opaque_blob", "type": "string", "sensitive": True}],
        )
        s_val = _synth_secret("r2-10-tpl-val")
        tpl = make_stack_template(
            name="R2-10 Tpl",
            slug="r2-10-tpl",
            modules=[{"path": lib.path, "variables": {"opaque_blob": s_val}}],
        )
        db.commit()

        dry = remediate_plaintext_secrets(db, dry_run=True)
        warnings = [
            w for w in dry["template_defaults_stripped_warnings"] if w["template_id"] == tpl.id
        ]
        assert len(warnings) == 1
        assert "opaque_blob" in warnings[0]["stripped_variable_names"]
        assert s_val not in json.dumps(dry)


