"""End-to-end integration and regression workflows for secret containment,
defense-in-depth read/state/log redaction, project RBAC & WebSocket isolation,
live credential-template rotation, and idempotent plaintext remediation.

All synthetic test credentials/tokens are constructed dynamically at runtime so
static secret scanners never flag test fixtures.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import tempfile
from unittest.mock import MagicMock, patch

import pytest

import routes.tasks as tasks_route_mod
import services.secret_containment as sc_mod
from core.encryption import encrypt_value
from models import (
    CloudCredentialTemplate,
    ConfigSnapshot,
    Deployment,
    DeploymentLog,
    Project,
    ProjectModule,
    ProjectSecret,
    StackInstance,
    StackTemplate,
    Task,
)
from routes.project_variables import export_tfvars
from scripts.remediate_plaintext_secrets import (
    main as remediate_cli_main,
)
from scripts.remediate_plaintext_secrets import (
    remediate_plaintext_secrets,
)
from services.api_token_service import ApiTokenService
from services.auth_service import create_access_token, create_user
from services.blueprint_catalog_service import BlueprintCatalogService
from services.execution.variable_assembler import build_variables
from services.parallel_execution_service import ParallelExecutionService
from services.project_module_service import ProjectModuleService
from services.secret_containment import (
    TEMPLATE_REF_SECRET_TYPE,
    SecretResolutionError,
    build_scoped_secret_identity,
    encode_credential_template_ref,
    upsert_credential_template_ref_secret,
    upsert_encrypted_project_secret,
)
from services.secrets_service import SecretsService
from services.snapshot_service import SnapshotService
from services.stack_service import StackService
from services.websocket_service import publish_task_update, ws_manager
from services.workspace_manager import WorkspaceManager
from tasks import container_tasks


def _synth_secret(tag: str) -> str:
    encoded = base64.urlsafe_b64encode(f"synthetic-runtime-{tag}".encode()).decode().rstrip("=")
    return f"rt_{tag}_{encoded}"


def _synth_jwt(subject: str = "bnk-license") -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"sub": subject, "iss": "test"}).encode()).decode().rstrip("=")
    sig = base64.urlsafe_b64encode(f"sig-{subject}".encode()).decode().rstrip("=")
    return ".".join([hdr, body, sig])


def _synth_pull_secret(registry: str = "registry.example.invalid") -> str:
    user_pair = base64.b64encode(b"robot:runtime-cred").decode()
    cfg = json.dumps({"auths": {registry: {"auth": user_pair}}})
    return base64.b64encode(cfg.encode()).decode()


def _auth_hdr(username: str, role: str, **extra_claims) -> dict[str, str]:
    tok = create_access_token(data={"sub": username, "role": role, **extra_claims})
    return {"Authorization": f"Bearer {tok}"}


def _seed_blueprint_release(db, name: str, manifest: dict) -> dict:
    src = BlueprintCatalogService(db).create_source(
        type(
            "Src",
            (),
            {
                "name": f"{name}-src",
                "url": f"https://example.invalid/{name}.git",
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
                "description": "e2e",
                "auto_sync": False,
                "sync_interval_hours": 24,
            },
        )()
    )
    return BlueprintCatalogService(db).create_release(
        type(
            "Rel",
            (),
            {
                "blueprint_source_id": src["id"],
                "manifest": manifest,
                "source_path": f"blueprints/{name}/forge-blueprint.json",
                "source_ref": "refs/heads/main",
                "release_state": "imported",
                "state_reason": "e2e",
                "is_active": True,
            },
        )()
    )


class TestSecretContainmentAndAuthzE2E:
    """Full-path E2E regression workflows covering secret containment, hydration, redaction, RBAC, and remediation."""

    @pytest.fixture(autouse=True)
    def _seed_auth_users(self, sample_user, sample_operator_user, sample_viewer_user):
        return None

    def test_e2e_project_module_and_stack_secret_lifecycle_workflow(
        self, client, admin_headers, sample_user, db, make_project, make_module_library, make_stack_template, tmp_path
    ):
        tpl_val = _synth_secret("tpl-anti-forgery")
        tpl_cloud = CloudCredentialTemplate(
            name="e2e-anti-forgery-aws",
            provider="aws",
            region="us-west-2",
            aws_auth_method="static",
            aws_secret_access_key_encrypted=encrypt_value(tpl_val),
        )
        db.add(tpl_cloud)
        db.flush()

        project = make_project(
            name="E2E Secret Lifecycle", user_id=sample_user.id, credential_template_id=tpl_cloud.id
        )
        lib_rich = make_module_library(
            name="rich-auth-mod",
            path="apps/rich-auth",
            category="application",
            variables_schema=[
                {"name": "app_domain", "type": "string", "required": True},
                {"name": "admin_portal_pin", "type": "string", "format": "password", "required": False},
                {"name": "bootstrap_key", "type": "string", "writeOnly": True, "required": False},
                {"name": "labels", "type": "object", "required": False},
                {
                    "name": "auth_config",
                    "type": "object",
                    "required": False,
                    "properties": {
                        "BindUser": {"type": "string"},
                        "bind_cred": {"type": "string", "sensitive": True},
                    },
                },
                {
                    "name": "accounts",
                    "type": "array",
                    "required": False,
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "port": {"type": "integer"},
                            "credential_blob": {"type": "string", "sensitive": True},
                        },
                    },
                },
            ],
        )
        lib_conn = make_module_library(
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
                    {"name": "unrelated_arg", "type": "string"},
                    {
                        "name": "tls_bundle",
                        "type": "object",
                        "properties": {
                            "cn": {"type": "string"},
                            "key_passphrase": {"type": "string", "format": "password"},
                        },
                    },
                ],
            },
        )
        db.commit()

        # 1. Add rich-schema module with password metacharacters, mixed-case object keys, map keys & array secrets
        jwt_val, pin_val = _synth_jwt("proj-vars"), f"{_synth_secret('pin')};a&b$(id)"
        boot_val, nested_val = _synth_secret("bootstrap"), f"{_synth_secret('bind')}|&;()"
        c0, c1, p0 = _synth_secret("arr-c0"), _synth_secret("arr-c1"), _synth_secret("arr-p0")

        add_rich = client.post(
            f"/api/project-modules/project/{project.id}/add",
            headers=admin_headers,
            json={
                "module_library_id": lib_rich.id,
                "path_in_project": "apps/rich-auth",
                "variable_overrides": {
                    "app_domain": "demo.internal",
                    "admin_portal_pin": pin_val,
                    "labels": {"app.kubernetes.io/name": "gw", "registry.io:5000/org": "enabled"},
                    "accounts": [
                        {"name": "alpha", "port": 443, "credential_blob": c0, "password": p0},
                        {"name": "beta", "port": 8443, "credential_blob": c1},
                    ],
                },
            },
        )
        assert add_rich.status_code == 200, add_rich.text
        rich_id = add_rich.json()["module_id"]

        put_vars = client.put(
            f"/api/projects/{project.id}/variables",
            headers=admin_headers,
            json={
                "variables": {
                    "app_domain": "demo.internal",
                    "jwt_token": jwt_val,
                    "bootstrap_key": boot_val,
                    "auth_config": {"BindUser": "CN=svc,DC=corp", "bind_cred": nested_val},
                }
            },
        )
        assert put_vars.status_code == 200

        # Raw DB columns hold zero plaintext secrets; HTTP GET redacts; runtime assembly hydrates exact structures
        db.expire_all()
        proj_row = db.query(Project).filter_by(id=project.id).one()
        pm_rich = db.query(ProjectModule).filter_by(id=rich_id).one()
        raw_blob = json.dumps([proj_row.project_variables, pm_rich.variable_overrides])
        for s in (jwt_val, pin_val, boot_val, nested_val, c0, c1, p0):
            assert s not in raw_blob
        assert pm_rich.variable_overrides["accounts"] == [
            {"name": "alpha", "port": 443},
            {"name": "beta", "port": 8443},
        ]

        get_pv = client.get(f"/api/projects/{project.id}/variables", headers=admin_headers).json()
        for s in (jwt_val, pin_val, boot_val, nested_val, c0, c1, p0):
            assert s not in json.dumps(get_pv)
        assert get_pv["variables"]["jwt_token"] == "[REDACTED]"

        assembled_rich = build_variables(db, pm_rich)
        assert assembled_rich["jwt_token"] == jwt_val
        assert assembled_rich["admin_portal_pin"] == pin_val
        assert assembled_rich["bootstrap_key"] == boot_val
        assert assembled_rich["auth_config"] == {"BindUser": "CN=svc,DC=corp", "bind_cred": nested_val}
        assert assembled_rich["accounts"] == [
            {"name": "alpha", "port": 443, "credential_blob": c0, "password": p0},
            {"name": "beta", "port": 8443, "credential_blob": c1},
        ]

        pull_val = _synth_pull_secret()
        put_def = client.put(
            f"/api/projects/{project.id}/variable-defaults",
            headers=admin_headers,
            json={"defaults": {"vpc_cidr": "10.20.0.0/16", "cne_pull_secret": pull_val}},
        )
        assert put_def.status_code == 200 and put_def.json()["has_sensitive"] is True
        db.expire_all()
        assert pull_val not in json.dumps(db.query(Project).filter_by(id=project.id).one().project_variables)
        get_def = client.get(f"/api/projects/{project.id}/variable-defaults", headers=admin_headers).json()
        assert pull_val not in json.dumps(get_def)
        assert get_def["custom_defaults"]["cne_pull_secret"] == "[REDACTED]"

        # 2. Unrelated project secret must NOT exempt non-secret module input from 422 shell validation;
        #    symmetric add/update 422 never echoes injected string or secret values
        SecretsService(db).create_value_secret(project.id, "unrelated_arg", _synth_secret("unrelated-proj-sec"))
        db.commit()
        pw_a = f"P@ss;word$(1)|{_synth_secret('mod-a')}"
        pw_b = f"Diff&Pass`2`({_synth_secret('mod-b')})"
        tls_a = _synth_secret("tls-pass-a")

        bad_add = client.post(
            f"/api/project-modules/project/{project.id}/add",
            headers=admin_headers,
            json={
                "module_library_id": lib_conn.id,
                "path_in_project": "apps/inst-bad",
                "variable_overrides": {
                    "service_name": "alpha",
                    "unrelated_arg": "alpha; echo INJECTED_MARKER",
                    "db_password": pw_a,
                },
            },
        )
        assert bad_add.status_code == 422
        assert "INJECTED_MARKER" not in bad_add.text and pw_a not in bad_add.text

        mod_a_id = client.post(
            f"/api/project-modules/project/{project.id}/add",
            headers=admin_headers,
            json={
                "module_library_id": lib_conn.id,
                "path_in_project": "apps/inst-a",
                "variable_overrides": {
                    "service_name": "alpha",
                    "db_password": pw_a,
                    "tls_bundle": {"cn": "alpha.internal", "key_passphrase": tls_a},
                },
            },
        ).json()["module_id"]
        mod_b_id = client.post(
            f"/api/project-modules/project/{project.id}/add",
            headers=admin_headers,
            json={
                "module_library_id": lib_conn.id,
                "path_in_project": "apps/inst-b",
                "variable_overrides": {"service_name": "beta", "db_password": pw_b},
            },
        ).json()["module_id"]

        bad_upd = client.put(
            f"/api/project-modules/{mod_a_id}",
            headers=admin_headers,
            json={"variable_overrides": {"service_name": "alpha; rm -rf /", "db_password": pw_a}},
        )
        assert bad_upd.status_code == 422 and pw_a not in bad_upd.text

        # D-032 update omitting source="module" upstream_endpoint while keeping "[REDACTED]" succeeds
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

        # 3. Module-scoped isolation, missing-variable satisfaction, secret rotation & vars_hash invalidation
        db.expire_all()
        pm_a = db.query(ProjectModule).filter_by(id=mod_a_id).one()
        pm_b = db.query(ProjectModule).filter_by(id=mod_b_id).one()
        pm_a.variable_overrides = {**(pm_a.variable_overrides or {}), "upstream_endpoint": "db.internal:5432"}
        pm_b.variable_overrides = {**(pm_b.variable_overrides or {}), "upstream_endpoint": "db.internal:5432"}
        db.commit()

        assert ParallelExecutionService(db)._check_missing_variables([pm_a, pm_b]) == {}
        wm = WorkspaceManager(db)
        hash_v1 = wm.compute_vars_hash(pm_a)
        assert build_variables(db, pm_a)["db_password"] == pw_a
        assert build_variables(db, pm_b)["db_password"] == pw_b

        pw_a_rot = _synth_secret("mod-a-rotated")
        sec_a = (
            db.query(ProjectSecret)
            .filter_by(project_id=project.id, target_module_path="apps/inst-a", target_variable_name="db_password")
            .one()
        )
        rot_resp = client.put(
            f"/api/projects/{project.id}/secrets/{sec_a.id}/value",
            headers=admin_headers,
            json={"value": pw_a_rot},
        )
        assert rot_resp.status_code == 200
        db.expire_all()
        pm_a = db.query(ProjectModule).filter_by(id=mod_a_id).one()
        pm_b = db.query(ProjectModule).filter_by(id=mod_b_id).one()
        assert wm.compute_vars_hash(pm_a) != hash_v1
        assert build_variables(db, pm_a)["db_password"] == pw_a_rot
        assert build_variables(db, pm_b)["db_password"] == pw_b
        prepared, _ = SecretsService(db).prepare_secrets_for_execution(
            project.id, str(tmp_path), module_path="apps/db-connector", path_in_project="apps/inst-a"
        )
        assert prepared["db_password"] == pw_a_rot

        # 4. Legacy GET->PUT [REDACTED] round-trip, override precedence over stale base, placeholder 400s,
        #    template_ref anti-forgery, and clear ("") / DELETE reset semantics
        leg_base, leg_ovr, leg_def = (
            _synth_secret("leg-stale-base"),
            _synth_secret("leg-mod-ovr"),
            _synth_secret("leg-proj-def"),
        )
        pm_leg = ProjectModule(
            project_id=project.id,
            module_library_id=lib_conn.id,
            path_in_project="apps/inst-leg",
            variables={"db_password": leg_base, "tls_bundle": {"key_passphrase": leg_base}},
            variable_overrides={"service_name": "leg", "db_password": leg_ovr},
        )
        proj_row = db.query(Project).filter_by(id=project.id).one()
        proj_row.project_variables = {"variable_defaults": {"db_password": leg_def}}
        st = StackInstance(
            project_id=project.id, template_id=make_stack_template().id, name="s1", status="deployed", variables={}
        )
        db.add_all([pm_leg, st])
        db.commit()

        mod_get = client.get(f"/api/project-modules/{pm_leg.id}/variables", headers=admin_headers)
        assert mod_get.status_code == 200 and leg_ovr not in mod_get.text
        assert (
            client.put(
                f"/api/project-modules/{pm_leg.id}",
                headers=admin_headers,
                json={"variable_overrides": mod_get.json()["variables"]},
            ).status_code
            == 200
        )
        assert (
            SecretsService(db)
            .get_secrets_for_execution(project.id, path_in_project="apps/inst-leg")
            .get("db_password")
            == leg_ovr
        )

        # Fresh override wins over stale legacy pm.variables
        fresh_pw, fresh_tls = _synth_secret("fresh-ovr-pw"), _synth_secret("fresh-ovr-tls")
        assert (
            client.put(
                f"/api/project-modules/{pm_leg.id}",
                headers=admin_headers,
                json={
                    "variable_overrides": {
                        "service_name": "leg",
                        "db_password": fresh_pw,
                        "tls_bundle": {"cn": "leg.internal", "key_passphrase": fresh_tls},
                    }
                },
            ).status_code
            == 200
        )
        exec_leg = SecretsService(db).get_secrets_for_execution(project.id, path_in_project="apps/inst-leg")
        assert exec_leg["db_password"] == fresh_pw
        assert exec_leg["tls_bundle"]["key_passphrase"] == fresh_tls

        # Project defaults GET -> PUT [REDACTED] round-trip & stack-variable safe no-op vs unset 400
        def_get = client.get(f"/api/projects/{project.id}/variable-defaults", headers=admin_headers)
        assert (
            client.put(
                f"/api/projects/{project.id}/variable-defaults",
                headers=admin_headers,
                json={"defaults": def_get.json()["custom_defaults"]},
            ).status_code
            == 200
        )
        assert (
            client.put(
                f"/api/projects/{project.id}/secrets/stack-variable",
                headers=admin_headers,
                json={"name": "db_password", "value": "[REDACTED]"},
            ).status_code
            == 200
        )
        assert SecretsService(db).get_secrets_for_execution(project.id).get("db_password") == leg_def
        assert (
            client.post(
                f"/api/projects/{project.id}/secrets/value",
                headers=admin_headers,
                json={"name": "manual_ph", "value": "[REDACTED]"},
            ).status_code
            == 400
        )

        empty_proj = make_project(name="Empty Placeholder Guard")
        pm_empty = ProjectModule(
            project_id=empty_proj.id, module_library_id=lib_conn.id, path_in_project="apps/empty"
        )
        st_empty = StackInstance(
            project_id=empty_proj.id,
            template_id=st.template_id,
            name="empty-st",
            status="deployed",
            variables={},
        )
        db.add_all([pm_empty, st_empty])
        db.commit()
        assert (
            client.put(
                f"/api/project-modules/{pm_empty.id}",
                headers=admin_headers,
                json={"variable_overrides": {"service_name": "ok", "db_password": "[REDACTED]"}},
            ).status_code
            == 400
        )
        assert (
            client.put(
                f"/api/projects/{empty_proj.id}/secrets/stack-variable",
                headers=admin_headers,
                json={"name": "db_password", "value": "[REDACTED]"},
            ).status_code
            == 400
        )

        # Anti-forgery: user secret & module override carrying template_ref envelope store literal text, never tpl_val
        forged_env = encode_credential_template_ref("aws_secret_access_key")
        assert (
            client.post(
                f"/api/projects/{project.id}/secrets/value",
                headers=admin_headers,
                json={"name": "forged_sec", "value": forged_env, "target_variable_name": "forged_sec"},
            ).status_code
            in (200, 201)
        )
        assert SecretsService(db).get_secrets_for_execution(project.id)["forged_sec"] == forged_env
        assert (
            client.put(
                f"/api/project-modules/{pm_b.id}",
                headers=admin_headers,
                json={"variable_overrides": {"service_name": "beta", "db_password": forged_env}},
            ).status_code
            == 200
        )
        db.expire_all()
        pm_b = db.query(ProjectModule).filter_by(id=mod_b_id).one()
        pm_b.variable_overrides = {**(pm_b.variable_overrides or {}), "upstream_endpoint": "db.internal:5432"}
        assert build_variables(db, pm_b)["db_password"] == forged_env != tpl_val

        # Clear ("") & omitted key on module PUT falls back to project default, and DELETE /variable-defaults removes it
        assert (
            client.put(
                f"/api/project-modules/{pm_leg.id}",
                headers=admin_headers,
                json={"variable_overrides": {"service_name": "leg", "db_password": ""}},
            ).status_code
            == 200
        )
        after_mod_clear = SecretsService(db).get_secrets_for_execution(project.id, path_in_project="apps/inst-leg")
        assert after_mod_clear.get("db_password") == leg_def != fresh_pw
        assert "tls_bundle" not in after_mod_clear
        assert client.delete(f"/api/projects/{project.id}/variable-defaults", headers=admin_headers).status_code == 200
        assert "db_password" not in SecretsService(db).get_secrets_for_execution(
            project.id, path_in_project="apps/inst-leg"
        )

    def test_e2e_blueprint_credential_inheritance_rotation_and_fail_closed_workflow(
        self, client, admin_headers, db, make_module_library, tmp_path
    ):
        lib = make_module_library(
            name="aws-eks-bp-mod",
            path="modules/aws-eks-bp",
            version="1.0.0",
            category="infrastructure",
            provider="aws",
            variables_schema=None,
            inputs_metadata={
                "required": [
                    {
                        "name": "aws_access_key_id",
                        "type": "string",
                        "source": "credential_template",
                        "source_field": "aws_access_key_id",
                    },
                    {
                        "name": "location",
                        "type": "string",
                        "source": "credential_template",
                        "source_field": "aws_region",
                    },
                    {
                        "name": "aws_secret_access_key",
                        "type": "string",
                        "sensitive": True,
                        "source": "credential_template",
                        "source_field": "aws_secret_access_key",
                    },
                    {"name": "sp_alias_secret", "type": "string", "sensitive": True, "source": "user"},
                    {"name": "custom_reg_secret", "type": "string", "source": "user"},
                ],
                "optional": [
                    {
                        "name": "unset_optional_cred",
                        "type": "string",
                        "source": "credential_template",
                        "source_field": "aws_session_token",
                    }
                ],
            },
        )
        aws_ak = "AKIAIOSFODNN7EXAMPLE"
        sk_v1, sk_v2, sk_v3 = _synth_secret("aws-sk-v1"), _synth_secret("aws-sk-v2"), _synth_secret("aws-sk-v3")
        bp_tok_v1, bp_tok_v2 = _synth_secret("bp-tok-v1"), _synth_secret("bp-tok-v2")
        explicit_alias_ovr = _synth_secret("explicit-alias-ovr")
        explicit_sibling_ovr = _synth_secret("explicit-sibling-ovr")

        aws_tpl = CloudCredentialTemplate(
            name="AWS Blueprint Prod",
            provider="aws",
            aws_auth_method="static",
            region="us-west-2",
            aws_access_key_id=aws_ak,
            aws_secret_access_key_encrypted=encrypt_value(sk_v1),
        )
        db.add(aws_tpl)
        db.flush()

        manifest = {
            "schema_version": 1,
            "blueprint": {"id": "aws-eks-bp", "name": "AWS EKS BP", "version": "1.0.0", "description": "e2e"},
            "inputs": {
                "required": [
                    {
                        "name": "aws_access_key_id",
                        "type": "string",
                        "description": "ak",
                        "source": "credential_template",
                        "source_field": "aws_access_key_id",
                    },
                    {
                        "name": "aws_secret_access_key",
                        "type": "string",
                        "description": "sk",
                        "sensitive": True,
                        "source": "credential_template",
                        "source_field": "aws_secret_access_key",
                    },
                    {
                        "name": "blueprint_token",
                        "type": "string",
                        "description": "sensitive user input mapped to non-sensitive module var",
                        "sensitive": True,
                        "source": "user",
                    },
                ],
                "optional": [],
            },
            "modules": [
                {
                    "id": "eks",
                    "module": lib.path,
                    "version": "1.0.0",
                    "depends_on": [],
                    "inputs": {
                        "aws_access_key_id": "${aws_access_key_id}",
                        "aws_secret_access_key": "${aws_secret_access_key}",
                        "sp_alias_secret": "${aws_secret_access_key}",
                        "custom_reg_secret": "${blueprint_token}",
                    },
                }
            ],
        }
        release = _seed_blueprint_release(db, "aws-eks-bp", manifest)
        db.commit()

        # 1. Missing credential_template_id -> 404; valid creation strips secrets & unpacks scalar fields
        assert (
            client.post(
                f"/api/stacks/releases/{release['id']}/projects",
                headers=admin_headers,
                json={
                    "name": "missing-tpl-proj",
                    "cloud_provider": "aws",
                    "region": "us-west-2",
                    "credential_template_id": 999999,
                    "variables": {"blueprint_token": bp_tok_v1},
                },
            ).status_code
            == 404
        )

        ok_resp = client.post(
            f"/api/stacks/releases/{release['id']}/projects",
            headers=admin_headers,
            json={
                "name": "valid-aws-bp-proj",
                "cloud_provider": "aws",
                "region": "us-west-2",
                "credential_template_id": aws_tpl.id,
                "variables": {"blueprint_token": bp_tok_v1},
            },
        )
        assert ok_resp.status_code == 200, ok_resp.text
        pid = ok_resp.json()["project_id"]
        sid = ok_resp.json()["stack_instance_id"]

        db.expire_all()
        proj = db.query(Project).filter_by(id=pid).one()
        stack = db.query(StackInstance).filter_by(id=sid).one()
        pm = db.query(ProjectModule).filter_by(project_id=pid).one()
        for s in (sk_v1, bp_tok_v1):
            assert s not in json.dumps([proj.project_variables, stack.variables, pm.variable_overrides, pm.variables])

        v1 = build_variables(db, pm)
        assert v1["aws_access_key_id"] == aws_ak
        assert v1["location"] == "us-west-2" and not isinstance(v1["location"], tuple)
        assert "unset_optional_cred" not in v1
        assert v1["aws_secret_access_key"] == sk_v1
        assert v1["sp_alias_secret"] == sk_v1
        assert v1["custom_reg_secret"] == bp_tok_v1

        # 2. Subsequent HTTP PUT on renamed blueprint-provenance alias stays stripped & redacted
        alias_put = client.put(
            f"/api/project-modules/{pm.id}",
            headers=admin_headers,
            json={
                "variable_overrides": {
                    "aws_access_key_id": aws_ak,
                    "location": "us-west-2",
                    "aws_secret_access_key": "[REDACTED]",
                    "sp_alias_secret": "[REDACTED]",
                    "custom_reg_secret": bp_tok_v2,
                }
            },
        )
        assert alias_put.status_code == 200, alias_put.text
        db.expire_all()
        pm = db.query(ProjectModule).filter_by(id=pm.id).one()
        assert bp_tok_v2 not in json.dumps(pm.variable_overrides)
        mod_vars = client.get(f"/api/project-modules/{pm.id}/variables", headers=admin_headers)
        assert mod_vars.status_code == 200 and bp_tok_v2 not in mod_vars.text

        # 3. Live CloudCredentialTemplate rotation propagates & invalidates vars_hash;
        #    explicit module/stack overrides survive global template_ref across rotations
        wm = WorkspaceManager(db)
        hash_before = wm.compute_vars_hash(pm)
        aws_tpl = db.query(CloudCredentialTemplate).filter_by(id=aws_tpl.id).one()
        aws_tpl.aws_secret_access_key_encrypted = encrypt_value(sk_v2)
        db.commit()
        db.expire_all()
        pm = db.query(ProjectModule).filter_by(id=pm.id).one()
        assert wm.compute_vars_hash(pm) != hash_before
        v2 = build_variables(db, pm)
        assert v2["aws_secret_access_key"] == sk_v2 and v2["sp_alias_secret"] == sk_v2

        # Override sp_alias_secret on pm + add sibling module with dedupe_secrets_against_project=True
        assert (
            client.put(
                f"/api/project-modules/{pm.id}",
                headers=admin_headers,
                json={
                    "variable_overrides": {
                        "aws_access_key_id": aws_ak,
                        "location": "us-west-2",
                        "aws_secret_access_key": "[REDACTED]",
                        "sp_alias_secret": explicit_alias_ovr,
                        "custom_reg_secret": "[REDACTED]",
                    }
                },
            ).status_code
            == 200
        )
        sib_res = ProjectModuleService(db).add_module(
            project_id=pid,
            module_library_id=lib.id,
            path_in_project="stack-1/modules/aws-eks-sibling",
            variable_overrides={
                "aws_access_key_id": aws_ak,
                "location": "us-west-2",
                "aws_secret_access_key": explicit_sibling_ovr,
                "sp_alias_secret": explicit_alias_ovr,
                "custom_reg_secret": bp_tok_v2,
            },
            dedupe_secrets_against_project=True,
        )
        aws_tpl = db.query(CloudCredentialTemplate).filter_by(id=aws_tpl.id).one()
        aws_tpl.aws_secret_access_key_encrypted = encrypt_value(sk_v3)
        db.commit()
        db.expire_all()
        pm = db.query(ProjectModule).filter_by(id=pm.id).one()
        pm_sib = db.query(ProjectModule).filter_by(id=sib_res["module_id"]).one()
        assert build_variables(db, pm)["aws_secret_access_key"] == sk_v3
        assert build_variables(db, pm)["sp_alias_secret"] == explicit_alias_ovr
        assert build_variables(db, pm_sib)["aws_secret_access_key"] == explicit_sibling_ovr

        # Metadata-only PUT retargeting an authorized template_ref row demotes/deactivates it (never injects sk_v3)
        legit_ref = (
            db.query(ProjectSecret)
            .filter_by(project_id=pid, secret_type=TEMPLATE_REF_SECRET_TYPE, name="aws_secret_access_key")
            .one()
        )
        retarget_r = client.put(
            f"/api/projects/{pid}/secrets/{legit_ref.id}/value",
            headers=admin_headers,
            json={"value": "[REDACTED]", "target_variable_name": "retargeted_note", "target_module_path": lib.path},
        )
        assert retarget_r.status_code == 200
        db.expire_all()
        assert (
            SecretsService(db)
            .get_secrets_for_execution(pid, module_path=lib.path, path_in_project=pm.path_in_project)
            .get("retargeted_note")
            != sk_v3
        )

        # 4. Fail-closed on corrupt ciphertext OR tampered template_ref row across presence, build_variables & container
        corrupt_marker = "corrupt-not-valid-fernet-ciphertext"
        sec_sib = (
            db.query(ProjectSecret)
            .filter_by(
                project_id=pid,
                target_module_path="stack-1/modules/aws-eks-sibling",
                target_variable_name="sp_alias_secret",
            )
            .one()
        )
        sec_sib.value_encrypted = corrupt_marker
        db.commit()

        missing_map = ParallelExecutionService(db)._check_missing_variables([pm_sib])
        assert "sp_alias_secret" in json.dumps(missing_map)
        with pytest.raises(SecretResolutionError) as exc_info:
            build_variables(db, pm_sib)
        assert corrupt_marker not in str(exc_info.value)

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
                container_tasks._build_engine_and_ctx(db, pm_sib)

        db.add(
            ProjectSecret(
                project_id=pid,
                name="tampered_ref",
                secret_type=TEMPLATE_REF_SECRET_TYPE,
                value_encrypted=encrypt_value(encode_credential_template_ref("aws_secret_access_key")),
                target_variable_name="tampered_ref",
                is_active=True,
            )
        )
        db.commit()
        with pytest.raises(SecretResolutionError):
            SecretsService(db).get_secrets_for_execution(pid)

    def test_e2e_legacy_reads_exports_state_viewer_and_logs_redaction_workflow(
        self, client, admin_headers, viewer_headers, sample_user, db, make_project, make_module_library, make_task
    ):
        project = make_project(name="Legacy Redaction Public", user_id=sample_user.id, visibility="public")
        lib = make_module_library(
            name="legacy-flo-mod",
            path="bnk/flo",
            category="bnk",
            variables_schema=[
                {"name": "namespace", "type": "string"},
                {"name": "opaque_blob", "type": "string", "sensitive": True},
            ],
            outputs_metadata=[{"name": "opaque_out", "type": "string", "sensitive": True}],
        )
        s_jwt = _synth_jwt("legacy-row")
        s_pull = _synth_pull_secret("legacy.registry.invalid")
        s_blob = _synth_secret("legacy-opaque-blob")
        s_out = _synth_secret("legacy-opaque-out")
        s_tpl = _synth_secret("legacy-tpl-blob")
        s_nested = _synth_secret("log-nested-leaf")
        s_file = f"pem1-{_synth_secret('file-a')}\npem2-{_synth_secret('file-b')}"
        s_file_kv_rhs = _synth_secret("single-line-kv-rhs")
        s_alpha_passphrase = "correcthorsebatterystaplezebra"
        s_quoted_ws = f"{_synth_secret('ws-part1')} {_synth_secret('ws-part2')}"
        s_bp_out, s_st_out = _synth_secret("prefixed-bp-out"), _synth_secret("prefixed-st-out")

        # Short secret ("admin") + long alpha passphrase + JSON-wrapped object secret + multiline & key:value file secrets
        SecretsService(db).create_value_secret(project.id, "short_sec", "admin")
        SecretsService(db).create_value_secret(project.id, "long_alpha_sec", s_alpha_passphrase)
        upsert_encrypted_project_secret(
            db,
            project_id=project.id,
            name="json_obj_sec",
            raw_value={"bind_secret": s_nested},
            target_variable_name="json_obj_sec",
        )
        db.add_all(
            [
                ProjectSecret(
                    project_id=project.id,
                    name="cert_bundle",
                    secret_type="file",
                    file_content_encrypted=encrypt_value(base64.b64encode(s_file.encode()).decode()),
                    filename="bundle.pem",
                    file_size=len(s_file),
                    is_active=True,
                ),
                ProjectSecret(
                    project_id=project.id,
                    name="single_kv_cfg",
                    secret_type="file",
                    file_content_encrypted=encrypt_value(
                        base64.b64encode(f"key: {s_file_kv_rhs}\n".encode()).decode()
                    ),
                    filename="cfg.yaml",
                    is_active=True,
                ),
            ]
        )

        tpl = StackTemplate(
            name="Legacy Stack Tpl",
            slug="legacy-e2e-tpl",
            category="bnk",
            modules=[{"path": "bnk/flo", "name": "flo", "variables": {"opaque_blob": s_tpl}}],
            is_active=True,
        )
        db.add(tpl)
        db.flush()

        project.project_variables = {
            "variable_defaults": {"namespace": "f5-bnk", "jwt_token": s_jwt, "opaque_blob": s_blob}
        }
        stack = StackInstance(
            project_id=project.id,
            template_id=tpl.id,
            name="legacy-inst",
            status="deployed",
            variables={"namespace": "f5-bnk", "jwt_token": s_jwt, "bnk/flo": {"cne_pull_secret": s_pull}},
        )
        db.add(stack)
        db.flush()

        escaped_file = json.dumps(s_file)[1:-1]
        log_line = (
            f'connected to administrator console; opaque_blob = "{s_quoted_ws}"; '
            f"obj={s_nested}; kv={s_file_kv_rhs}; pass={s_alpha_passphrase}; escaped={escaped_file}"
        )
        pm = ProjectModule(
            project_id=project.id,
            module_library_id=lib.id,
            stack_instance_id=stack.id,
            path_in_project="bnk/flo",
            status="applied",
            variables={"cne_pull_secret": s_pull},
            variable_overrides={"namespace": "f5-bnk", "opaque_blob": s_blob},
            outputs={"endpoint": "https://flo.internal", "opaque_out": s_out},
            deployment_error=log_line,
        )
        db.add(pm)
        db.flush()

        dep = Deployment(module_id=pm.id, action="apply", status="failed", stdout=log_line, stderr=f"token={s_blob}")
        dlog = DeploymentLog(module_id=pm.id, level="error", message=log_line)
        snap1 = ConfigSnapshot(
            project_id=project.id,
            trigger="manual",
            config_data={
                "module_config": {
                    "bnk/flo": {"variables": {"opaque_blob": s_blob}, "outputs": {"opaque_out": s_out}},
                    "imported-blueprint/9/bnk/flo": {"variables": {}, "outputs": {"opaque_out": s_bp_out}},
                    "stack-4/bnk/flo": {"variables": {}, "outputs": {"opaque_out": s_st_out}},
                }
            },
        )
        snap2 = ConfigSnapshot(project_id=project.id, trigger="manual", config_data={"module_config": {}})
        db.add_all([dep, dlog, snap1, snap2])
        tasks = [make_task(project=project, module=pm, status="failed", logs=log_line, error=log_line) for _ in range(5)]
        db.commit()

        forbidden = (
            s_jwt,
            s_pull,
            s_blob,
            s_out,
            s_tpl,
            s_nested,
            s_file_kv_rhs,
            s_alpha_passphrase,
            _synth_secret("file-a"),
            _synth_secret("ws-part2"),
            s_bp_out,
            s_st_out,
        )

        # 1. Read, log, snapshot, diff & export endpoints redact every secret while preserving 'administrator console'
        for url in (
            f"/api/projects/{project.id}/variables",
            f"/api/projects/{project.id}/variable-defaults",
            f"/api/project-modules/project/{project.id}",
            f"/api/project-modules/{pm.id}/variables",
            f"/api/project-modules/{pm.id}/status",
            f"/api/project-modules/{pm.id}/logs",
            f"/api/project-modules/{pm.id}/deployments/{dep.id}/output",
            f"/api/stacks/projects/{project.id}/stacks",
            f"/api/stacks/projects/{project.id}/stacks/{stack.id}",
            f"/api/snapshots/{snap1.id}",
            f"/api/tasks/{tasks[0].id}",
        ):
            r = client.get(url, headers=admin_headers)
            assert r.status_code == 200, url
            for secret_val in forbidden:
                assert secret_val not in r.text, f"Leaked in {url}"

        assert "administrator console" in client.get(f"/api/tasks/{tasks[0].id}", headers=admin_headers).text

        diff_r = client.post(
            "/api/snapshots/diff",
            headers=viewer_headers,
            json={"snapshot_a_id": snap1.id, "snapshot_b_id": snap2.id},
        )
        assert diff_r.status_code == 200
        for secret_val in forbidden:
            assert secret_val not in diff_r.text
        db.expire_all()
        assert (
            db.query(ConfigSnapshot).filter_by(id=snap1.id).one().config_data["module_config"]["bnk/flo"]["outputs"][
                "opaque_out"
            ]
            == s_out
        )

        # Per-request task list redaction cache collects project secrets once across 5 failed task rows
        with patch.object(
            sc_mod, "_collect_known_project_secret_values", wraps=sc_mod._collect_known_project_secret_values
        ) as spy_collect:
            tlist = client.get(f"/api/tasks?project_id={project.id}", headers=viewer_headers)
            assert tlist.status_code == 200 and len(tlist.json()["tasks"]) == 5
            for secret_val in forbidden:
                assert secret_val not in tlist.text
            assert spy_collect.call_count == 1
            assert hasattr(tasks_route_mod, "_apply_readable_task_scope")

        saved_tid = client.post(
            f"/api/stacks/projects/{project.id}/save-as-template",
            headers=admin_headers,
            json={"name": "Saved Clean Template", "description": "e2e", "category": "custom"},
        ).json()["id"]
        exp_payload = json.dumps(
            [
                export_tfvars(project.id, db),
                SnapshotService(db)._export_modules_only(project.id),
                StackService(db).export_template(tpl.id),
                StackService(db).get_template(tpl.slug),
                client.get(f"/api/stacks/templates/{saved_tid}/export", headers=admin_headers).json(),
            ],
            default=str,
        )
        for secret_val in forbidden:
            assert secret_val not in exp_payload

        # 2. State viewer: unencrypted v4 (with cty list/map/set sensitive_attributes), decrypted, & DB fallback
        s_tf_out, s_attr, s_pkey = _synth_secret("tf-out"), _synth_secret("tf-attr"), _synth_secret("tf-pkey")
        s_cty_list, s_cty_map, s_cty_set, s_unresolvable = (
            _synth_secret("cty-list"),
            _synth_secret("cty-map"),
            _synth_secret("cty-set"),
            _synth_secret("cty-unresolvable"),
        )
        raw_v4_state = {
            "version": 4,
            "terraform_version": "1.8.0",
            "serial": 4,
            "lineage": "e2e-lineage",
            "outputs": {
                "tf_sensitive_out": {"value": s_tf_out, "type": "string", "sensitive": True},
                "opaque_out": {"value": s_out, "type": "string", "sensitive": False},
                "public_url": {"value": "https://flo.internal", "type": "string", "sensitive": False},
            },
            "resources": [
                {
                    "mode": "managed",
                    "type": "vendor_cfg",
                    "name": "main",
                    "provider": 'provider["registry.opentofu.org/vendor/custom"]',
                    "instances": [
                        {
                            "schema_version": 0,
                            "attributes": {
                                "id": "cfg-1",
                                "opaque_token_field": s_attr,
                                "settings": [{"opaque": s_cty_list, "label": "keep-me"}],
                                "custom_map": {"prod-key": s_cty_map, "public-key": "visible"},
                                "cert_set": [{"pem_body": s_cty_set}],
                                "mismatched_conf": {"inner": s_unresolvable},
                            },
                            "sensitive_attributes": [
                                [{"type": "get_attr", "value": "opaque_token_field"}],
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
                                        "value": {
                                            "value": {"pem_body": s_cty_set},
                                            "type": ["object", {"pem_body": "string"}],
                                        },
                                    },
                                ],
                                [
                                    {"type": "get_attr", "value": "mismatched_conf"},
                                    {"type": "index", "value": {"value": 0, "type": "number"}},
                                    {"type": "get_attr", "value": "inner"},
                                ],
                            ],
                        }
                    ],
                },
                {
                    "mode": "managed",
                    "type": "tls_private_key",
                    "name": "ssh",
                    "provider": 'provider["registry.opentofu.org/hashicorp/tls"]',
                    "instances": [{"schema_version": 0, "attributes": {"id": "k1", "private_key_pem": s_pkey}}],
                },
            ],
        }
        state_secrets = (s_tf_out, s_out, s_attr, s_pkey, s_cty_list, s_cty_map, s_cty_set, s_unresolvable)

        with tempfile.NamedTemporaryFile("w", suffix=".tfstate", delete=False) as tf:
            json.dump(raw_v4_state, tf)
            tmp_state = tf.name
        try:
            with (
                patch("routes.state_viewer.get_module_state_path", return_value=tmp_state),
                patch("routes.state_viewer.is_state_encrypted", return_value=False),
            ):
                for url in (
                    f"/api/state/module/{pm.id}",
                    f"/api/state/module/{pm.id}/resources",
                    f"/api/state/module/{pm.id}/resource/vendor_cfg.main",
                    f"/api/state/module/{pm.id}/outputs",
                ):
                    sr = client.get(url, headers=viewer_headers)
                    assert sr.status_code == 200
                    for sv in state_secrets:
                        assert sv not in sr.text
                res_attrs = (
                    client.get(f"/api/state/module/{pm.id}", headers=viewer_headers)
                    .json()["resources"][0]["instances"][0]["attributes"]
                )
                assert res_attrs["settings"][0]["label"] == "keep-me"
                assert res_attrs["custom_map"]["public-key"] == "visible"

            async def _dec_ok(*_a, **_kw):
                return True, raw_v4_state

            async def _dec_fail(*_a, **_kw):
                return False, {"error": f"decrypt failed password={s_tf_out}"}

            with (
                patch("routes.state_viewer.get_module_state_path", return_value=tmp_state),
                patch("routes.state_viewer.is_state_encrypted", return_value=True),
                patch("routes.state_viewer.decrypt_state_async", side_effect=_dec_ok),
            ):
                enc_r = client.get(f"/api/state/module/{pm.id}", headers=viewer_headers)
                assert enc_r.status_code == 200
                for sv in state_secrets:
                    assert sv not in enc_r.text

            with (
                patch("routes.state_viewer.get_module_state_path", return_value=tmp_state),
                patch("routes.state_viewer.is_state_encrypted", return_value=True),
                patch("routes.state_viewer.decrypt_state_async", side_effect=_dec_fail),
                patch("routes.state_viewer.get_state_metadata", return_value={"serial": 4}),
            ):
                fb_r = client.get(f"/api/state/module/{pm.id}", headers=viewer_headers)
                assert fb_r.status_code == 200 and s_out not in fb_r.text and s_tf_out not in fb_r.text
                assert fb_r.json()["outputs"]["endpoint"] == "https://flo.internal"
        finally:
            if os.path.exists(tmp_state):
                os.unlink(tmp_state)

    def test_e2e_project_read_boundary_tokens_and_websocket_isolation_workflow(
        self, client, db, make_project, make_module_library, make_task, make_k8s_cluster
    ):
        pw = _synth_secret("rbac-user-pw")
        admin_u = create_user(db, "e2e_admin", "e2e_admin@test.local", pw, role="admin")
        alice_op = create_user(db, "e2e_alice", "e2e_alice@test.local", pw, role="operator")
        bob_op = create_user(db, "e2e_bob", "e2e_bob@test.local", pw, role="operator")
        carol_vw = create_user(db, "e2e_carol", "e2e_carol@test.local", pw, role="viewer")
        dave_vw = create_user(db, "e2e_dave", "e2e_dave@test.local", pw, role="viewer")
        deact_vw = create_user(db, "e2e_deact", "e2e_deact@test.local", pw, role="viewer", must_change_password=False)
        deact_vw.is_active = False
        db.commit()

        alice_priv = make_project(name="Alice Private", user_id=alice_op.id, visibility="private")
        alice_pub = make_project(name="Alice Public", user_id=alice_op.id, visibility="public")
        dave_priv = make_project(name="Dave Viewer Private", user_id=dave_vw.id, visibility="private")
        shared_unowned = make_project(name="Legacy Unowned", user_id=None, visibility="private")

        lib = make_module_library(name="rbac-vpc", path="infra/vpc", category="networking")
        tpl = StackTemplate(
            name="RBAC Stack", slug="rbac-stack-slug", category="cloud", modules=[{"path": "infra/vpc"}], is_active=True
        )
        db.add(tpl)
        db.flush()

        mod_priv = ProjectModule(project_id=alice_priv.id, module_library_id=lib.id, path_in_project="infra/vpc")
        stack_priv = StackInstance(
            project_id=alice_priv.id, template_id=tpl.id, name="priv-st", status="pending", variables={}
        )
        snap_priv = ConfigSnapshot(project_id=alice_priv.id, trigger="manual", config_data={"module_config": {}})
        snap_pub = ConfigSnapshot(project_id=alice_pub.id, trigger="manual", config_data={"module_config": {}})
        db.add_all([mod_priv, stack_priv, snap_priv, snap_pub])
        db.flush()
        task_priv = make_task(project=alice_priv, module=mod_priv, logs="ok")
        cluster_priv = make_k8s_cluster(project=alice_priv, name="alice-priv-cluster")
        db.commit()

        h_admin = _auth_hdr(admin_u.username, "admin")
        h_alice = _auth_hdr(alice_op.username, "operator")
        h_bob = _auth_hdr(bob_op.username, "operator")
        h_carol = _auth_hdr(carol_vw.username, "viewer")
        h_dave = _auth_hdr(dave_vw.username, "viewer")

        priv_get_urls = [
            f"/api/projects/{alice_priv.id}",
            f"/api/projects/{alice_priv.id}/variables",
            f"/api/projects/{alice_priv.id}/variable-defaults",
            f"/api/projects/{alice_priv.id}/secrets",
            f"/api/projects/{alice_priv.id}/secrets/required",
            f"/api/projects/{alice_priv.id}/snapshots",
            f"/api/project-modules/project/{alice_priv.id}",
            f"/api/project-modules/project/{alice_priv.id}/dependency-graph",
            f"/api/project-modules/{mod_priv.id}/variables",
            f"/api/project-modules/{mod_priv.id}/status",
            f"/api/stacks/projects/{alice_priv.id}/stacks",
            f"/api/stacks/projects/{alice_priv.id}/stacks/{stack_priv.id}",
            f"/api/stacks/projects/{alice_priv.id}/stacks/{stack_priv.id}/status",
            f"/api/stacks/templates/rbac-stack-slug/check-prerequisites?project_id={alice_priv.id}",
            f"/api/stacks/templates/rbac-stack-slug/required-inputs?project_id={alice_priv.id}",
            f"/api/snapshots/{snap_priv.id}",
            f"/api/tasks/{task_priv.id}",
            f"/api/tasks?project_id={alice_priv.id}",
            f"/api/tasks?module_id={mod_priv.id}",
            f"/api/tasks?project_id={alice_pub.id}&module_id={mod_priv.id}",
        ]
        for url in priv_get_urls:
            assert client.get(url, headers=h_alice).status_code == 200, url
            assert client.get(url, headers=h_admin).status_code == 200, url
            assert client.get(url, headers=h_bob).status_code == 403, url
            assert client.get(url, headers=h_carol).status_code == 403, url

        # Cluster BNK export enforces project read boundary before looking up optional BNK config
        cluster_exp_url = f"/api/clusters/{cluster_priv.id}/bnk/export/json"
        assert client.get(cluster_exp_url, headers=h_bob).status_code == 403
        assert client.get(cluster_exp_url, headers=h_carol).status_code == 403
        assert client.get(cluster_exp_url, headers=h_alice).status_code != 403
        assert client.get(cluster_exp_url, headers=h_admin).status_code != 403

        assert (
            client.post(
                "/api/snapshots/diff",
                headers=h_carol,
                json={"snapshot_a_id": snap_priv.id, "snapshot_b_id": snap_pub.id},
            ).status_code
            == 403
        )
        assert client.get(f"/api/projects/{alice_pub.id}/variables", headers=h_carol).status_code == 200
        assert client.get(f"/api/projects/{shared_unowned.id}/variables", headers=h_carol).status_code == 200
        assert client.get(f"/api/projects/{dave_priv.id}/variables", headers=h_dave).status_code == 200
        assert client.get("/api/projects/987654/variables", headers=h_carol).status_code == 404

        bob_proj_ids = {p["id"] for p in client.get("/api/projects", headers=h_bob).json()["projects"]}
        assert alice_priv.id not in bob_proj_ids and {alice_pub.id, shared_unowned.id}.issubset(bob_proj_ids)
        assert task_priv.id not in [t["id"] for t in client.get("/api/tasks", headers=h_carol).json()["tasks"]]

        # Downscoped bnk_ API tokens & project-scoped admin JWT
        adm_vw_tok = ApiTokenService(db).create(user=admin_u, name="adm-vw", role="viewer").plaintext
        bob_vw_tok = ApiTokenService(db).create(user=bob_op, name="bob-vw", role="viewer").plaintext
        db.commit()
        assert (
            client.put(
                f"/api/projects/{alice_priv.id}/variables",
                headers={"Authorization": f"Bearer {adm_vw_tok}"},
                json={"variables": {"x": "1"}},
            ).status_code
            == 403
        )
        assert (
            client.get(
                f"/api/projects/{alice_priv.id}/variables", headers={"Authorization": f"Bearer {bob_vw_tok}"}
            ).status_code
            == 403
        )

        h_scoped_adm = _auth_hdr(admin_u.username, "admin", scopes=[f"project:{alice_pub.id}"])
        assert client.get(f"/api/projects/{alice_pub.id}/variables", headers=h_scoped_adm).status_code == 200
        for denied in (
            client.get(f"/api/projects/{alice_priv.id}/variables", headers=h_scoped_adm),
            client.get(f"/api/projects/{shared_unowned.id}/variables", headers=h_scoped_adm),
            client.delete(f"/api/snapshots/{snap_priv.id}", headers=h_scoped_adm),
            client.post(f"/api/snapshots/{snap_priv.id}/restore", headers=h_scoped_adm),
            client.get(f"/api/tasks/{task_priv.id}", headers=h_scoped_adm),
            client.get(f"/api/clusters/{cluster_priv.id}/bnk/export/json", headers=h_scoped_adm),
        ):
            assert denied.status_code == 403

        # WebSocket /api/tasks/ws/tasks handshake auth + per-connection project isolation + broadcast redaction
        for bad_url in (
            "/api/tasks/ws/tasks",
            f"/api/tasks/ws/tasks?token={create_access_token(data={'sub': deact_vw.username, 'role': 'viewer'})}",
        ):
            connected = False
            try:
                with client.websocket_connect(bad_url) as ws:
                    ws.send_text("ping")
                    connected = ws.receive_json().get("type") == "pong"
            except Exception:
                connected = False
            assert not connected

        ws_secret = _synth_secret("ws-broadcast-err")
        carol_tok = create_access_token(data={"sub": carol_vw.username, "role": "viewer"})
        fake_redis = MagicMock(publish=lambda _ch, raw: asyncio.run(ws_manager.broadcast(json.loads(raw))))
        with (
            patch("services.websocket_service.get_sync_redis_client", return_value=fake_redis),
            client.websocket_connect("/api/tasks/ws/tasks", subprotocols=[f"bearer.{carol_tok}"]) as ws_carol,
        ):
            assert ws_carol.accepted_subprotocol == f"bearer.{carol_tok}"
            ws_carol.send_text("ping")
            assert ws_carol.receive_json()["type"] == "pong"
            publish_task_update(task_id=901, status="failed", project_id=alice_priv.id)
            publish_task_update(
                task_id=902,
                status="failed",
                error=f"apply failed password={ws_secret}",
                project_id=alice_pub.id,
            )
            msg = ws_carol.receive_json()
            assert msg["task_id"] == 902 and msg["project_id"] == alice_pub.id
            assert ws_secret not in json.dumps(msg)

        # Verify uvicorn.access query-token filter scrubs ?token=... before formatting
        acc_rec = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "WebSocket %s" [accepted]',
            ("127.0.0.1:50000", f"/api/tasks/ws/tasks?token={carol_tok}"),
            None,
        )
        for flt in logging.getLogger("uvicorn.access").filters:
            flt.filter(acc_rec)
        assert carol_tok not in acc_rec.getMessage() and "[REDACTED]" in acc_rec.getMessage()

    def test_e2e_remediation_cli_idempotency_template_warnings_and_conflict_quarantine_workflow(
        self, db, sample_user, make_project, make_module_library, make_stack_template, make_task
    ):
        # 1. Clean migration & global scrub scope (including standalone templates, prefixed snapshots,
        #    short-secret prose safety, quoted whitespace assignments, and explicit override vs global template_ref)
        tpl_cred_val = _synth_secret("rem-tpl-aws")
        tpl_cloud = CloudCredentialTemplate(
            name="rem-aws-tpl",
            provider="aws",
            region="us-east-1",
            aws_auth_method="static",
            aws_secret_access_key_encrypted=encrypt_value(tpl_cred_val),
        )
        db.add(tpl_cloud)
        db.flush()

        proj_clean = make_project(
            name="Remediation Clean Project", user_id=sample_user.id, credential_template_id=tpl_cloud.id
        )
        lib = make_module_library(
            name="rem-mod",
            path="infra/rem",
            variables_schema=[
                {"name": "region", "type": "string"},
                {"name": "opaque_blob", "type": "string", "sensitive": True},
                {
                    "name": "aws_secret_access_key",
                    "type": "string",
                    "sensitive": True,
                    "source": "credential_template",
                },
            ],
            outputs_metadata=[{"name": "opaque_out", "type": "string", "sensitive": True}],
        )
        upsert_credential_template_ref_secret(
            db, project_id=proj_clean.id, name="aws_secret_access_key", source_field="aws_secret_access_key"
        )
        SecretsService(db).create_value_secret(proj_clean.id, "short_sec", "admin")

        s_jwt = _synth_jwt("rem-jwt")
        s_stk_blob = _synth_secret("rem-stk-blob")
        s_mod_ovr = _synth_secret("rem-mod-ovr")
        s_aws_ovr = _synth_secret("rem-explicit-aws-ovr")
        s_ref_tpl = _synth_secret("rem-ref-tpl")
        s_orphan_tpl = _synth_secret("rem-orphan-tpl")
        s_snap_out = _synth_secret("rem-snap-out")
        s_quoted_log = f"{_synth_secret('rem-q1')} {_synth_secret('rem-q2')}"

        tpl_ref = make_stack_template(
            name="Rem Ref Tpl",
            slug="rem-ref-tpl",
            modules=[{"path": lib.path, "variables": {"opaque_blob": s_ref_tpl, "region": "us-east-1"}}],
        )
        tpl_standalone = make_stack_template(
            name="Rem Standalone Tpl",
            slug="rem-standalone-tpl",
            modules=[{"path": lib.path, "variables": {"opaque_blob": s_orphan_tpl}}],
        )
        proj_clean.project_variables = {"variable_defaults": {"region": "us-east-1", "jwt_token": s_jwt}}
        st = StackInstance(
            project_id=proj_clean.id,
            template_id=tpl_ref.id,
            name="rem-st",
            status="deployed",
            variables={"region": "us-east-1", "jwt_token": s_jwt, "opaque_blob": s_stk_blob},
        )
        db.add(st)
        db.flush()

        pm_clean = ProjectModule(
            project_id=proj_clean.id,
            module_library_id=lib.id,
            stack_instance_id=st.id,
            path_in_project="infra/rem",
            variables={"jwt_token": s_jwt},
            variable_overrides={
                "region": "us-east-1",
                "opaque_blob": s_mod_ovr,
                "aws_secret_access_key": s_aws_ovr,
            },
        )
        snap = ConfigSnapshot(
            project_id=proj_clean.id,
            trigger="manual",
            config_data={
                "module_config": {
                    "imported-blueprint/9/infra/rem": {
                        "variables": {"opaque_blob": s_mod_ovr},
                        "outputs": {"opaque_out": s_snap_out},
                    }
                }
            },
        )
        db.add_all([pm_clean, snap])
        db.flush()
        dep = Deployment(
            module_id=pm_clean.id,
            action="apply",
            status="failed",
            stdout=f'administrator console ready; opaque_blob = "{s_quoted_log}"',
        )
        task = make_task(
            project=proj_clean,
            module=pm_clean,
            logs=f'administrator console ready; opaque_blob = "{s_quoted_log}"',
        )
        db.add(dep)
        db.commit()

        clean_secrets = (
            s_jwt,
            s_stk_blob,
            s_mod_ovr,
            s_aws_ovr,
            s_ref_tpl,
            s_orphan_tpl,
            s_snap_out,
            _synth_secret("rem-q2"),
        )

        # Global dry-run reports template_defaults_stripped_warnings & zero secret literals
        dry = remediate_plaintext_secrets(db, dry_run=True)
        assert {"stack_templates", "config_snapshots", "deployments", "tasks"}.issubset(
            {f["table"] for f in dry["findings"]}
        )
        warn_ids = {w["template_id"] for w in dry["template_defaults_stripped_warnings"]}
        assert {tpl_ref.id, tpl_standalone.id}.issubset(warn_ids)
        for s in clean_secrets:
            assert s not in json.dumps(dry)

        # Global apply migrates secrets, scrubs templates/snapshots/logs, keeps prose & explicit aws override
        applied = remediate_plaintext_secrets(db, dry_run=False)
        for s in clean_secrets:
            assert s not in json.dumps(applied)

        db.expire_all()
        pm_after = db.query(ProjectModule).filter_by(id=pm_clean.id).one()
        reloaded_task_logs = db.query(Task).filter_by(id=task.id).one().logs or ""
        assert "administrator console ready" in reloaded_task_logs
        for blob in (
            json.dumps(db.query(Project).filter_by(id=proj_clean.id).one().project_variables),
            json.dumps(db.query(StackInstance).filter_by(id=st.id).one().variables),
            json.dumps([pm_after.variables, pm_after.variable_overrides]),
            json.dumps(db.query(StackTemplate).filter_by(id=tpl_ref.id).one().modules),
            json.dumps(db.query(StackTemplate).filter_by(id=tpl_standalone.id).one().modules),
            json.dumps(db.query(ConfigSnapshot).filter_by(id=snap.id).one().config_data),
            db.query(Deployment).filter_by(id=dep.id).one().stdout or "",
            reloaded_task_logs,
        ):
            for s in clean_secrets:
                assert s not in blob

        hydrated = build_variables(db, pm_after)
        assert hydrated["jwt_token"] == s_jwt
        assert hydrated["opaque_blob"] == s_mod_ovr
        assert hydrated["aws_secret_access_key"] == s_aws_ovr

        # Post-apply idempotency
        post_dry = remediate_plaintext_secrets(db, dry_run=True)
        assert post_dry["findings"] == [] and post_dry["quarantined_conflicts"] == 0

        # 2. Conflict & quarantine workflow: active rotated secrets win; inactive, undecryptable & file conflicts
        #    are quarantined without destroying recoverable JSON values, and --fail-on-quarantine exits 2
        proj_q = make_project(name="Remediation Quarantine Project")
        lib_q = make_module_library(
            name="rem-q-mod",
            path="infra/rem-q",
            variables_schema=[
                {"name": "db_password", "type": "string", "sensitive": True},
                {"name": "inactive_tok", "type": "string", "sensitive": True},
                {"name": "corrupt_tok", "type": "string", "sensitive": True},
                {"name": "kubeconfig", "type": "string", "sensitive": True},
            ],
        )
        cur_mod_pw, stale_mod_pw = _synth_secret("q-cur-pw"), _synth_secret("q-stale-pw")
        eff_inact, stale_inact = _synth_secret("q-eff-inact"), _synth_secret("q-stale-inact")
        eff_corrupt = _synth_secret("q-eff-corrupt")
        eff_file_json = _synth_secret("q-eff-file-json")

        pm_q = ProjectModule(
            project_id=proj_q.id,
            module_library_id=lib_q.id,
            path_in_project="infra/rem-q",
            variable_overrides={
                "db_password": stale_mod_pw,
                "inactive_tok": eff_inact,
                "corrupt_tok": eff_corrupt,
                "kubeconfig": eff_file_json,
            },
        )
        db.add(pm_q)
        db.flush()

        SecretsService(db).create_value_secret(
            proj_q.id,
            "module:infra/rem-q:db_password",
            cur_mod_pw,
            target_module_path="infra/rem-q",
            target_variable_name="db_password",
        )
        n_in, tm_in, tv_in = build_scoped_secret_identity(("inactive_tok",), module_scope="infra/rem-q")
        n_co, tm_co, tv_co = build_scoped_secret_identity(("corrupt_tok",), module_scope="infra/rem-q")
        n_fi, tm_fi, tv_fi = build_scoped_secret_identity(("kubeconfig",), module_scope="infra/rem-q")
        db.add_all(
            [
                ProjectSecret(
                    project_id=proj_q.id,
                    name=n_in,
                    secret_type="value",
                    value_encrypted=encrypt_value(stale_inact),
                    target_module_path=tm_in,
                    target_variable_name=tv_in,
                    is_active=False,
                ),
                ProjectSecret(
                    project_id=proj_q.id,
                    name=n_co,
                    secret_type="value",
                    value_encrypted="corrupt-ciphertext",
                    target_module_path=tm_co,
                    target_variable_name=tv_co,
                    is_active=True,
                ),
                ProjectSecret(
                    project_id=proj_q.id,
                    name=n_fi,
                    secret_type="file",
                    file_content_encrypted=encrypt_value(base64.b64encode(b"kube-bytes").decode()),
                    filename="kubeconfig.yaml",
                    file_size=10,
                    target_module_path=tm_fi,
                    target_variable_name=tv_fi,
                    is_active=True,
                ),
            ]
        )
        db.commit()

        q_applied = remediate_plaintext_secrets(db, dry_run=False, project_id=proj_q.id)
        assert q_applied["quarantined_conflicts"] == 3
        db.expire_all()
        pm_q = db.query(ProjectModule).filter_by(id=pm_q.id).one()
        # Active rotated value_mismatch was scrubbed from JSON while keeping cur_mod_pw in ProjectSecret;
        # quarantined fields kept their recoverable JSON values intact!
        assert "db_password" not in pm_q.variable_overrides
        assert pm_q.variable_overrides["inactive_tok"] == eff_inact
        assert pm_q.variable_overrides["corrupt_tok"] == eff_corrupt
        assert pm_q.variable_overrides["kubeconfig"] == eff_file_json
        sec_pw = (
            db.query(ProjectSecret)
            .filter_by(project_id=proj_q.id, target_module_path="infra/rem-q", target_variable_name="db_password")
            .one()
        )
        assert SecretsService(db).get_decrypted_value(sec_pw) == cur_mod_pw
        with pytest.raises(SecretResolutionError):
            SecretsService(db).get_secrets_for_execution(proj_q.id, path_in_project="infra/rem-q")

        with (
            patch("database.SessionLocal", return_value=db),
            patch.object(db, "rollback", lambda: None),
            patch.object(db, "close", lambda: None),
        ):
            assert remediate_cli_main(["--dry-run", "--fail-on-quarantine", "--project-id", str(proj_clean.id)]) == 0
            assert remediate_cli_main(["--dry-run", "--fail-on-quarantine", "--project-id", str(proj_q.id)]) == 2
