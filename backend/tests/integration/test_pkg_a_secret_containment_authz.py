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
