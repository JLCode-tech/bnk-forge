"""Package E end-to-end workflows: credential normalization/preflight, source-aware
catalog resolution, and execution-time tree/artifact digest integrity.

Every synthetic credential (JWTs, service-account keys, dockerconfigjson) is built
at runtime so static secret scanners never match a fixture.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import tempfile
import time
from unittest.mock import patch

import pytest

from core.encryption import decrypt_value, encrypt_value
from core.errors import ConflictError
from models import ModuleLibrary, ModuleSource, ProjectModule, ProjectSecret, StackInstance, Task
from scripts.remediate_plaintext_secrets import remediate_plaintext_secrets
from services.credential_normalization import normalize_cne_pull_secret
from services.execution import supply_chain as sc
from services.execution.opentofu_runtime import OpenTofuRuntime
from services.execution.variable_assembler import build_variables
from services.imported_blueprint_service import ImportedBlueprintService
from services.module_source_service import ModuleSourceService
from services.module_sync_service import ModuleSyncService
from services.module_tree_digest import ModuleTreeDigestError, compute_tree_sha256, verify_module_tree
from services.secret_containment import decode_secret_value
from services.secrets_service import SecretsService
from services.stack_deployment_service import StackDeploymentService
from tests.factories import ModuleLibraryFactory, synthetic_jwt, synthetic_pull_secret
from tests.integration.test_pkg_a_secret_containment_authz import _seed_blueprint_release


def _b64(raw: str | bytes) -> str:
    return base64.b64encode(raw if isinstance(raw, bytes) else raw.encode()).decode()


def _sa_json(**overrides) -> str:
    pem = "-----BEGIN " + "PRIVATE KEY-----\n" + _b64(os.urandom(48)) + "\n-----END " + "PRIVATE KEY-----\n"
    sa = {"type": "service_account", "project_id": "pkg-e", "client_email": "far@pkg-e.iam.example", "private_key": pem}
    return json.dumps({**sa, **overrides})


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _stored(db, pid: int, name: str) -> str:
    row = db.query(ProjectSecret).filter_by(project_id=pid, name=name, is_active=True).one()
    if row.secret_type == "file":
        return SecretsService(db).get_decrypted_file_content(row).decode()
    return decode_secret_value(decrypt_value(row.value_encrypted))


def _assert_canonical_far(value: str, sa: str | None = None) -> dict:
    doc = json.loads(base64.b64decode(value))  # decodes exactly once -> JSON (no double-encoding)
    assert doc["auths"] and normalize_cne_pull_secret(value) == value  # idempotent
    assert all(entry["auth"] for entry in doc["auths"].values())  # helm login reads auths[host]["auth"]
    if sa is not None:
        entry = doc["auths"]["repo.f5.com"]
        assert json.loads(base64.b64decode(entry["password"])) == json.loads(sa)
    return doc


def _sync(client, headers, source: ModuleSource, repo_dir: str):
    """HTTP sync of a git ModuleSource against a local repo snapshot (no network)."""

    def clone(_src):
        dest = tempfile.mkdtemp(prefix="pkge-clone-")
        shutil.copytree(repo_dir, dest, dirs_exist_ok=True)
        return dest

    def parse(module_path, _repo):
        return {"name": module_path.replace("/", "-"), "path": module_path, "version": "1.0.0", "category": "k8s",
                "engine_type": "opentofu", "module_source_kind": "git_catalog", "pack_manifest": {"schema_version": 1}}

    with patch.object(ModuleSyncService, "_clone_repository", side_effect=clone), \
         patch.object(ModuleSyncService, "_parse_pack_module", side_effect=parse), \
         patch.object(ModuleSourceService, "_auto_sync_blueprints_for_git_source", return_value=None):
        resp = client.post(f"/api/module-sources/{source.id}/sync", headers=headers)
    assert resp.status_code == 200, resp.text


def _repo(root, name: str, modules: dict[str, str]) -> str:
    for path, body in modules.items():
        os.makedirs(os.path.join(root, name, path), exist_ok=True)
        with open(os.path.join(root, name, path, "bnkforge.pack.json"), "w") as fh:
            fh.write("{}")
        with open(os.path.join(root, name, path, "main.tf"), "w") as fh:
            fh.write(body)
    return os.path.join(root, name)


def _source(db, name: str, url: str) -> ModuleSource:
    src = ModuleSource(name=name, source_type="git", url=url, branch="main", git_ref="main", is_active=True)
    db.add(src)
    db.flush()
    return src


class TestPackageECatalogCredentialIntegrityE2E:
    @pytest.fixture(autouse=True)
    def _users(self, sample_user):
        return None

    def test_credential_format_matrix_preflight_and_mapping_containment(
        self, client, admin_headers, db, make_project
    ):
        pid = make_project().id
        api = f"/api/projects/{pid}/secrets"
        sa = _sa_json()
        dcfg = json.dumps({"auths": {"registry.pkg-e.invalid": {"username": "robot", "password": _b64(os.urandom(9))}}})

        # 1. FAR pull secret: all four operator formats normalize to one canonical, idempotent form.
        created = client.post(f"{api}/value", headers=admin_headers, json={"name": "cne_pull_secret", "value": sa})
        assert created.status_code == 200, created.text
        sid = created.json()["secret"]["id"]
        _assert_canonical_far(_stored(db, pid, "cne_pull_secret"), sa)
        url_b64 = base64.urlsafe_b64encode(dcfg.encode()).decode().rstrip("=")
        for raw, expect_sa in ((_b64(sa), sa), (dcfg, None), (_b64(dcfg), None), (synthetic_pull_secret(), None),
                               (url_b64, None)):
            assert client.put(f"{api}/{sid}/value", headers=admin_headers, json={"value": raw}).status_code == 200
            _assert_canonical_far(_stored(db, pid, "cne_pull_secret"), expect_sa)
        before = _stored(db, pid, "cne_pull_secret")
        assert client.put(f"{api}/{sid}/value", headers=admin_headers, json={"value": "[REDACTED]"}).status_code == 200
        assert _stored(db, pid, "cne_pull_secret") == before  # Package A redaction no-op preserved
        bad_far = ["bad", "todo", "{not json", _b64('{"auths": {}}'), _sa_json(client_email=""),
                   json.dumps({"auths": {"repo.f5.com": {"auth": _b64("no-colon")}}}),
                   json.dumps({"auths": {" ": {"username": "u", "password": "p"}}}),
                   json.dumps({"auths": {"repo.f5.com": {"auth": _b64("robot:a"), "username": "robot", "password": "b"}}})]
        for bad in bad_far:
            resp = client.put(f"{api}/{sid}/value", headers=admin_headers, json={"value": bad})
            assert resp.status_code == 400 and resp.json()["error"]["code"] == "INVALID_CNE_PULL_SECRET", resp.text
            assert bad not in resp.text or len(bad) < 10
        assert _stored(db, pid, "cne_pull_secret") == before

        # 2. License JWT: structural JWS + exp enforcement; errors never echo token bytes.
        token = synthetic_jwt(exp=int(time.time()) + 3600)
        ok = client.post(f"{api}/value", headers=admin_headers, json={"name": "jwt_token", "value": f"  Bearer {token}\n"})
        assert ok.status_code == 200 and _stored(db, pid, "jwt_token") == token
        jid = ok.json()["secret"]["id"]
        for bad, reason in ((synthetic_jwt(exp=int(time.time()) - 60), "expired"), (synthetic_jwt(exp="soon"), "numeric"),
                            ("bad", "placeholder"), (token.rsplit(".", 1)[0] + ".", "non-empty"),
                            ("e30." + token.split(".", 1)[1], "alg"),
                            (_b64url(b'{"alg":"NONE"}') + "." + token.split(".", 1)[1], "none"),
                            (token.split(".")[0] + "." + _b64url(b'{"exp":NaN}') + ".c2ln", "JSON")):
            resp = client.put(f"{api}/{jid}/value", headers=admin_headers, json={"value": bad})
            assert resp.status_code == 400 and reason in resp.json()["error"]["message"], resp.text
            assert all(seg not in resp.text for seg in bad.split(".") if len(seg) > 8)
        assert _stored(db, pid, "jwt_token") == token
        slot = client.post(f"{api}/value", headers=admin_headers, json={"name": "slot", "value": "not-a-jwt"})
        retarget = client.put(f"{api}/{slot.json()['secret']['id']}/value", headers=admin_headers,
                              json={"target_variable_name": "jwt_token"})  # metadata-only retarget re-validates
        pvars = client.put(f"/api/projects/{pid}/variables", headers=admin_headers, json={"variables": {"jwt_token": "bad"}})
        assert retarget.status_code == pvars.status_code == 400, (retarget.text, pvars.text)

        # 3. /file and /import feed uploads (JSON wrappers, YAML snippets, archives) through the same normalizer.
        pid2 = make_project().id
        up = client.post(f"/api/projects/{pid2}/secrets/file", headers=admin_headers, data={"name": "jwt_token"},
                         files={"file": ("license.json", json.dumps({"jwt": token}).encode(), "application/json")})
        assert up.status_code == 200, up.text
        assert _stored(db, pid2, "jwt_token") == token
        bad_up = client.post(f"/api/projects/{pid2}/secrets/file", headers=admin_headers, data={"name": "cne_pull_secret"},
                             files={"file": ("far.json", b'{"auths": {}}', "application/json")})
        assert bad_up.status_code == 400
        yaml_snippet = f"apiVersion: v1\nkind: Secret\ndata:\n  .dockerconfigjson: {_b64(sa)}\n".encode()
        imp = client.post(f"/api/projects/{pid2}/secrets/import", headers=admin_headers,
                          data={"secret_name": "cne_pull_secret"}, files={"file": ("far.yaml", yaml_snippet, "text/yaml")})
        assert imp.status_code == 200, imp.text
        _assert_canonical_far(_stored(db, pid2, "cne_pull_secret"), sa)

        # 4. Blueprint creation preflight (no length bypass) + canonical encrypted storage.
        lib = ModuleLibraryFactory(db, path="bnk/flo-e2e", version="1.0.0", variables_schema=[
            {"name": "jwt_token", "type": "string", "sensitive": True},
            {"name": "cne_pull_secret", "type": "string", "sensitive": True},
            {"name": "description", "type": "string", "required": False}])
        manifest = {
            "schema_version": 1,
            "blueprint": {"id": "flo-e2e", "name": "FLO E2E", "version": "1.0.0", "description": "e2e"},
            "inputs": {"required": [{"name": n, "type": "string", "sensitive": True, "source": "user", "description": n}
                                    for n in ("jwt_token", "cne_pull_secret")], "optional": []},
            "modules": [{"id": "flo", "module": lib.path, "version": "1.0.0", "depends_on": [],
                         "inputs": {"jwt_token": "${jwt_token}", "cne_pull_secret": "${cne_pull_secret}"}}],
        }
        release = _seed_blueprint_release(db, "flo-e2e", manifest)
        db.commit()
        url = f"/api/stacks/releases/{release['id']}/projects"
        body = {"name": "flo-ok", "cloud_provider": "aws", "variables": {"jwt_token": token, "cne_pull_secret": sa}}
        made = client.post(url, headers=admin_headers, json=body)
        assert made.status_code == 200, made.text
        bp_pid, stack_id = made.json()["project_id"], made.json()["stack_instance_id"]
        _assert_canonical_far(_stored(db, bp_pid, "cne_pull_secret"), sa)

        # 5. Blueprint-release stack (template_id=None) deploy runs structural preflight before any dispatch.
        stack = db.get(StackInstance, stack_id)
        assert stack.template_id is None
        jwt_row = db.query(ProjectSecret).filter_by(project_id=bp_pid, name="jwt_token", is_active=True).one()
        jwt_row.value_encrypted = encrypt_value(synthetic_jwt(exp=int(time.time()) - 5))
        db.commit()
        module_ids = [m.id for m in db.query(ProjectModule).filter_by(project_id=bp_pid)]
        run_deploy = f"/api/stacks/projects/{bp_pid}/stacks/{stack_id}/run-deploy"
        for dep_url in (run_deploy, f"/api/project-modules/{module_ids[0]}/deploy"):  # stack + single module
            dep = client.post(dep_url, headers=admin_headers)
            assert dep.status_code == 400 and dep.json()["error"]["code"] == "INVALID_SECRETS", dep.text
        jwt_row.is_active = False  # a deleted required blueprint input also fails closed
        db.commit()
        assert "missing" in client.post(run_deploy, headers=admin_headers).json()["error"]["message"]
        assert db.query(Task).filter(Task.module_id.in_(module_ids)).count() == 0
        jwt_row.is_active = True
        jwt_row.value_encrypted = encrypt_value(token)
        db.commit()
        with patch("requests.post", side_effect=AssertionError("no CWC/FAR")), \
             patch("requests.get", side_effect=AssertionError("no CWC/FAR")):
            assert StackDeploymentService(db).special_secret_preflight(db.get(StackInstance, stack_id)) == []
        assert db.get(StackInstance, stack_id).status != "licensed"

        # 6. R4-01: a mapping may not steer a secret into an undeclared/non-sensitive variable.
        pm = db.query(ProjectModule).filter_by(project_id=bp_pid).one()
        mapped = client.post(f"/api/project-modules/{pm.id}/variable-mappings", headers=admin_headers,
                             json={"source_variable_name": "jwt_token", "target_variable_name": "description"})
        assert mapped.status_code in (200, 201), mapped.text
        assembled = build_variables(db, db.get(ProjectModule, pm.id))
        assert assembled.get("description") != token and assembled["jwt_token"] == token
        _assert_canonical_far(assembled["cne_pull_secret"], sa)

        # R2-03: at-rest remediation of a historical expired plaintext JWT never crashes.
        legacy = make_project()
        legacy.project_variables = {"jwt_token": synthetic_jwt(exp=int(time.time()) - 60)}
        assert remediate_plaintext_secrets(db, dry_run=False, project_id=legacy.id)["secrets_migrated_count"] == 1

        # 7. Short/placeholder blueprint inputs fail closed (last: the service rolls back the shared session).
        body.update(name="flo-bad", variables={"jwt_token": "bad", "cne_pull_secret": sa})
        rej = client.post(url, headers=admin_headers, json=body)
        assert rej.status_code == 400 and rej.json()["error"]["code"] == "INVALID_JWT_TOKEN", rej.text

    def test_multi_source_sync_resolution_and_scoped_supply_chain(self, client, admin_headers, db, tmp_path):
        root = str(tmp_path)
        linked = _source(db, "flo-src modules", "https://EXAMPLE.invalid/Flo-Src/")  # case/URL-normalized link
        shared = _source(db, "shared modules", "https://example.invalid/bnk-forge-catalog-shared.git")
        foreign = _source(db, "foreign shared", "git@evil.invalid:x/bnk-forge-catalog-shared.git")
        _sync(client, admin_headers, foreign, _repo(root, "foreign", {"shared/lib": "hijack"}))
        fork = _source(db, "fork modules", "https://example.invalid/fork")
        _sync(client, admin_headers, linked, _repo(root, "linked", {"bnk/flo": "a", "common/util": "same"}))
        _sync(client, admin_headers, shared, _repo(root, "shared", {"shared/lib": "s"}))
        fork_repo = _repo(root, "fork", {"bnk/flo": "TAMPERED", "common/util": "same", "shared/lib": "evil"})
        _sync(client, admin_headers, fork, fork_repo)
        rows = {(r.module_source_id, r.path): r for r in db.query(ModuleLibrary).filter_by(version="1.0.0")}
        assert rows[(fork.id, "bnk/flo")].tree_sha256 == compute_tree_sha256(os.path.join(fork_repo, "bnk/flo"))
        assert rows[(linked.id, "bnk/flo")].content_sha256 == rows[(fork.id, "bnk/flo")].content_sha256
        assert rows[(linked.id, "bnk/flo")].tree_sha256 != rows[(fork.id, "bnk/flo")].tree_sha256

        manifest = {"schema_version": 1, "blueprint": {"id": "flo-src", "name": "F", "version": "1.0.0", "description": "e"},
                    "inputs": {"required": [], "optional": []},
                    "modules": [{"id": "flo", "module": "bnk/flo", "version": "1.0.0", "depends_on": [], "inputs": {}}]}
        rel = _seed_blueprint_release(db, "flo-src", manifest)
        svc = ImportedBlueprintService(db)
        release = svc.get_release(rel["id"])
        assert svc._resolve_library_module("bnk/flo", "1.0.0", release).module_source_id == linked.id  # linked wins
        assert svc._resolve_library_module("shared/lib", "1.0.0", release).module_source_id == shared.id  # same-owner shared
        with pytest.raises(ConflictError):
            svc._resolve_library_module("shared/lib", "1.0.0")  # two shared sources at one tier, divergent
        assert svc._resolve_library_module("common/util", "1.0.0").module_source_id in (linked.id, fork.id)  # same digest
        with pytest.raises(ConflictError) as divergent:
            svc._resolve_library_module("bnk/flo", "1.0.0")
        assert "fork modules" in divergent.value.message and "flo-src modules" in divergent.value.message
        orphan = _seed_blueprint_release(db, "orphan", {**manifest, "blueprint": {**manifest["blueprint"], "id": "orphan"}})
        db.commit()
        resp = client.post(f"/api/stacks/releases/{orphan['id']}/projects", headers=admin_headers,
                           json={"name": "orphan-proj", "cloud_provider": "aws", "variables": {}})
        assert resp.status_code == 409 and "divergent" in resp.text

        # Scoped supply-chain manifests: active-only, version-pinned, root-source-first, divergence fails closed.
        def art(src, name, host, digest="sha256:" + "a" * 64, **kw):
            manifest_ = {"kind": "container_image", "container_image": {"registry_host": host, "repository": name,
                                                                         "digest": digest}}
            return ModuleLibraryFactory(db, name=name, version=kw.pop("version", "2.0.0"), module_source_id=src.id
                                        if src else None, module_source_kind="artifact", pack_manifest=manifest_, **kw)

        art(linked, "side", "ghcr.io", content_sha256="1" * 64)
        art(fork, "side", "evil.example", content_sha256="2" * 64)
        art(linked, "ghost", "ghcr.io", is_active=False)
        refs = {"root": "root@1.0.0", "nodes": ["root@1.0.0", "side@2.0.0"], "edges": []}
        with patch("services.execution.supply_chain.get_default", return_value="ghcr.io"):
            root_row = art(linked, "root", "ghcr.io", version="1.0.0", artifact_references=refs)
            assert sc.collect_container_image_hosts(db, root_row) == ["ghcr.io"]
            for bad_root in (art(None, "root2", "ghcr.io", version="1.0.0", artifact_references=refs),
                             art(linked, "root3", "ghcr.io", version="1.0.0",
                                 artifact_references={**refs, "nodes": ["root3@1.0.0", "ghost@2.0.0"]}),
                             art(linked, "root4", "ghcr.io", digest="latest", version="1.0.0"),
                             art(linked, "root5", "ghcr.io", version="1.0.0", artifact_references={**refs, "nodes": ["side"]}),
                             ModuleLibraryFactory(db, name="root6", version="1.0.0", module_source_kind="artifact",
                                                  pack_manifest={"kind": "container_image"})):
                with pytest.raises(sc.SupplyChainPolicyError):
                    sc.resolve_graph_pull_authfile(db, bad_root)

    def test_execution_time_tree_digest_verification(self, client, admin_headers, db, tmp_path):
        src = _source(db, "exec modules", "https://example.invalid/exec")
        body = 'module "c" {\n  source = "../common"\n}\n'
        repo = _repo(str(tmp_path), "exec", {"bnk/flo": body, "bnk/common": "# shared helper"})
        _sync(client, admin_headers, src, repo)
        row = db.query(ModuleLibrary).filter_by(module_source_id=src.id, path="bnk/flo").one()
        assert row.tree_sha256 and row.content_sha256 and row.git_source.endswith("//bnk/flo")
        assert list(row.sibling_tree_digests) == ["bnk/common"]

        def fake_clone(argv, **_kw):
            shutil.copytree(repo, argv[-1], dirs_exist_ok=True)

        with patch.object(OpenTofuRuntime, "_validate_system_defaults"):
            runtime = OpenTofuRuntime(db)
        for materialize in (
            lambda wd: runtime._copy_source_from_shared_repo(row.git_source, repo, wd, lib_module=row),
            lambda wd: runtime._clone_module_source(row.git_source, wd, src, lib_module=row),
        ):
            with patch("services.execution.opentofu_runtime.subprocess.run", side_effect=fake_clone):
                good = tempfile.mkdtemp(dir=tmp_path)
                materialize(good)
                assert os.path.exists(os.path.join(good, "main.tf"))
                with open(os.path.join(repo, "bnk/flo/main.tf"), "a") as fh:
                    fh.write("\n# injected\n")
                bad = tempfile.mkdtemp(dir=tmp_path)
                with pytest.raises(ModuleTreeDigestError):
                    materialize(bad)
                assert os.listdir(bad) == []  # nothing tampered reaches the workspace
                with open(os.path.join(repo, "bnk/flo/main.tf"), "w") as fh:
                    fh.write(body)
        assert os.path.exists(os.path.join(good, ".forge_siblings", "common", "main.tf"))  # verified sibling
        with open(os.path.join(repo, "bnk/common/main.tf"), "a") as fh:
            fh.write("# TAMPERED_SIBLING\n")
        with patch("services.execution.opentofu_runtime.subprocess.run", side_effect=fake_clone), \
             pytest.raises(ModuleTreeDigestError):
            runtime._clone_module_source(row.git_source, tempfile.mkdtemp(dir=tmp_path), src, lib_module=row)
        os.symlink(str(tmp_path), os.path.join(repo, "bnk/flo/leak"))  # symlink escaping the module tree
        with pytest.raises(ModuleTreeDigestError):
            runtime._copy_source_from_shared_repo(row.git_source, repo, tempfile.mkdtemp(dir=tmp_path), lib_module=row)
        os.remove(os.path.join(repo, "bnk/flo/leak"))
        os.symlink(os.path.join(repo, "bnk/flo"), os.path.join(repo, "bnk/alias"))  # R2-02: symlinked subpath
        with pytest.raises(ModuleTreeDigestError):
            verify_module_tree(row, os.path.join(repo, "bnk/alias"), repo_root=repo)

        # PKG-E-01: v2_164-migrated hashed rows (no tree digest) are never wedged; the latest backfills once.
        grandfathered = ModuleLibraryFactory(db, content_sha256="c" * 64, module_source_id=src.id,
                                             module_source_kind="git_catalog", is_latest=True)
        verify_module_tree(grandfathered, os.path.join(repo, "bnk/flo"), repo_root=repo)
        assert grandfathered.tree_sha256 == row.tree_sha256 and list(grandfathered.sibling_tree_digests) == ["bnk/common"]
        db.flush()
        grandfathered.sibling_tree_digests = {"bnk/common": "f" * 64}  # R2-05: frozen once recorded
        with pytest.raises(ValueError, match="immutable"):
            db.flush()
