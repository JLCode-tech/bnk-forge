"""Integration tests for blueprint catalog routes."""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

from routes.blueprint_catalog import BlueprintSourceResponse


def _source_response(**overrides):
    base = {
        "id": 1,
        "name": "external-blueprints",
        "source_type": "git",
        "url": "https://github.com/example/blueprints.git",
        "branch": "main",
        "git_ref": None,
        "sync_status": "pending",
        "sync_error": None,
        "last_synced_at": None,
        "release_count": 0,
        "is_active": True,
        # Computed by BlueprintCatalogService via is_default_blueprint_source()
        # rather than stored on the model; required by BlueprintSourceResponse.
        "is_default": False,
        "description": "Blueprint source",
        "created_at": datetime.now(UTC).isoformat(),
        "updated_at": datetime.now(UTC).isoformat(),
    }
    base.update(overrides)
    # See #130: this helper feeds a fully-mocked service, so a field missing
    # here only surfaces as a response-validation 500. Validate up front.
    BlueprintSourceResponse.model_validate(base)
    return base


def _release_response(**overrides):
    base = {
        "id": 1,
        "blueprint_source_id": 1,
        "source_name": "external-blueprints",
        "blueprint_id": "bnk.existing-cluster",
        "blueprint_version": "1.0.0",
        "blueprint_name": "BNK Existing Cluster",
        "blueprint_description": "Imported release",
        "category": "infrastructure",
        "cloud_provider": "ibm",
        "tags": ["ibm", "roks", "infrastructure"],
        "schema_version": 1,
        "source_path": "blueprints/existing-cluster/forge-blueprint.json",
        "source_ref": "refs/tags/v1.0.0",
        "content_sha256": "a" * 64,
        "validation_state": "valid",
        "validation_errors": None,
        "release_state": "imported",
        "state_reason": "initial import",
        "is_active": True,
        "imported_at": datetime.now(UTC).isoformat(),
        "created_at": datetime.now(UTC).isoformat(),
        "updated_at": datetime.now(UTC).isoformat(),
        "mutable_lifecycle_fields": ["imported_at", "is_active", "release_state", "state_reason"],
    }
    base.update(overrides)
    return base


@patch("routes.blueprint_catalog.BlueprintCatalogService")
def test_list_blueprint_sources(mock_service_cls, client, viewer_headers, all_test_users):
    mock_service = MagicMock()
    mock_service.list_sources.return_value = [_source_response()]
    mock_service_cls.return_value = mock_service

    response = client.get("/api/blueprint-catalog/sources", headers=viewer_headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert len(data) == 1
    assert data[0]["name"] == "external-blueprints"


@patch("routes.blueprint_catalog.BlueprintCatalogService")
def test_create_blueprint_source(mock_service_cls, client, operator_headers, all_test_users):
    mock_service = MagicMock()
    mock_service.create_source.return_value = _source_response(id=5, name="new-source")
    mock_service_cls.return_value = mock_service

    response = client.post(
        "/api/blueprint-catalog/sources",
        json={
            "name": "new-source",
            "source_type": "git",
            "url": "https://git.example.com/new-source.git",
        },
        headers=operator_headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["id"] == 5
    mock_service.create_source.assert_called_once()


@patch("routes.blueprint_catalog.BlueprintCatalogService")
def test_delete_blueprint_source(mock_service_cls, client, operator_headers, all_test_users):
    mock_service = MagicMock()
    mock_service.delete_source.return_value = {"success": True, "message": "deleted"}
    mock_service_cls.return_value = mock_service

    response = client.delete("/api/blueprint-catalog/sources/4", headers=operator_headers)
    assert response.status_code == 200, response.text
    assert response.json()["success"] is True
    mock_service.delete_source.assert_called_once_with(4)


@patch("routes.blueprint_catalog.BlueprintSyncService")
@patch("routes.blueprint_catalog.BlueprintCatalogService")
def test_sync_blueprint_source(mock_catalog_cls, mock_sync_cls, client, operator_headers, all_test_users):
    mock_catalog = MagicMock()
    source = MagicMock()
    source.id = 7
    source.name = "source-seven"
    source.sync_status = "success"
    source.is_active = True
    mock_catalog._get_source.return_value = source
    mock_catalog_cls.return_value = mock_catalog

    mock_sync = MagicMock()
    mock_sync.sync_git_source.return_value = {
        "blueprints_found": 1,
        "releases_created": 1,
        "releases_existing": 0,
        "releases_invalid": 0,
        "errors": [],
    }
    mock_sync_cls.return_value = mock_sync

    response = client.post("/api/blueprint-catalog/sources/7/sync", headers=operator_headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["success"] is True
    assert data["source_id"] == 7
    assert data["results"]["releases_created"] == 1


@patch("routes.blueprint_catalog.BlueprintCatalogService")
def test_create_blueprint_release(mock_service_cls, client, operator_headers, all_test_users):
    mock_service = MagicMock()
    mock_service.create_release.return_value = _release_response(id=11)
    mock_service_cls.return_value = mock_service

    response = client.post(
        "/api/blueprint-catalog/releases",
        json={
            "blueprint_source_id": 1,
            "manifest": {
                "schema_version": 1,
                "blueprint": {
                    "id": "bnk.existing-cluster",
                    "version": "1.0.0",
                    "name": "BNK Existing Cluster",
                },
                "modules": [
                    {
                        "id": "foundation",
                        "module": "bnk.foundation.cluster",
                        "version": "1.2.3",
                        "depends_on": [],
                        "inputs": {},
                    }
                ],
            },
        },
        headers=operator_headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["id"] == 11
    mock_service.create_release.assert_called_once()


@patch("routes.blueprint_catalog.BlueprintCatalogService")
def test_update_release_state(mock_service_cls, client, operator_headers, all_test_users):
    mock_service = MagicMock()
    mock_service.update_release_state.return_value = _release_response(id=9, release_state="approved")
    mock_service_cls.return_value = mock_service

    response = client.patch(
        "/api/blueprint-catalog/releases/9/state",
        json={"release_state": "approved", "state_reason": "review passed"},
        headers=operator_headers,
    )
    assert response.status_code == 200
    assert response.json()["release_state"] == "approved"
    mock_service.update_release_state.assert_called_once()
    assert mock_service.update_release_state.call_args[0][0] == 9


@patch("routes.blueprint_catalog.BlueprintCatalogService")
def test_import_blueprint_release(mock_service_cls, client, operator_headers, all_test_users):
    mock_service = MagicMock()
    mock_service.update_release_state.return_value = _release_response(id=12, release_state="imported", is_active=True)
    mock_service_cls.return_value = mock_service

    response = client.post(
        "/api/blueprint-catalog/releases/12/import",
        json={"state_reason": "catalog import"},
        headers=operator_headers,
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["release_state"] == "imported"
    assert data["is_active"] is True


@patch("routes.blueprint_catalog.BlueprintCatalogService")
def test_delete_blueprint_release(mock_service_cls, client, operator_headers, all_test_users):
    mock_service = MagicMock()
    mock_service.delete_release.return_value = {"success": True, "message": "deleted"}
    mock_service_cls.return_value = mock_service

    response = client.delete("/api/blueprint-catalog/releases/12", headers=operator_headers)
    assert response.status_code == 200, response.text
    assert response.json()["success"] is True
    mock_service.delete_release.assert_called_once_with(12)


def test_viewer_cannot_create_source(client, viewer_headers, all_test_users):
    response = client.post(
        "/api/blueprint-catalog/sources",
        json={"name": "blocked", "source_type": "git", "url": "https://git.example.com/blocked.git"},
        headers=viewer_headers,
    )
    assert response.status_code == 403


def test_unauthenticated_cannot_list_sources(client):
    response = client.get("/api/blueprint-catalog/sources")
    assert response.status_code == 401


def test_curation_policy_and_bnk_label_and_ocp_placeholder(client, db, admin_headers, viewer_headers, all_test_users):
    from models import BlueprintRelease, BlueprintSource
    from services.bare_metal.version_profiles import BnkDeployableReleaseService
    from services.defaults_service import seed_defaults

    seed_defaults(db)
    BnkDeployableReleaseService(db).seed_profiles()
    src = BlueprintSource(name="curated-src", source_type="git", url="https://github.com/JLCode-tech/bnk-forge-catalog-shared", is_active=True)
    db.add(src)
    db.flush()
    for idx, bp_id in enumerate(["aws-eks-bnk-traffic", "ocp-connection", "bnk-bare-metal-full-poc"]):
        db.add(
            BlueprintRelease(
                blueprint_source_id=src.id,
                blueprint_id=bp_id,
                blueprint_version="1.0.0",
                blueprint_name=bp_id,
                schema_version=1,
                content_sha256=f"{idx:064x}",
                manifest={"schema_version": 1, "blueprint": {"id": bp_id, "version": "1.0.0", "name": bp_id}},
                validation_state="valid",
                release_state="imported",
                is_active=True,
            )
        )
    db.commit()

    cur = client.get("/api/blueprint-catalog/curation", headers=viewer_headers)
    assert cur.status_code == 200
    assert cur.json()["curated_mode"] is True
    assert "ocp-connection" in cur.json()["effective_blueprint_ids"]

    rels = client.get("/api/blueprint-catalog/releases", headers=viewer_headers).json()
    ids = {r["blueprint_id"]: r for r in rels}
    assert set(ids) == {"aws-eks-bnk-traffic", "ocp-connection"}
    assert ids["aws-eks-bnk-traffic"]["resolved_bnk_version"] == "2.4.3"
    assert ids["aws-eks-bnk-traffic"]["bnk_display_label"] == "BNK 2.4.3 GA"

    all_rels = client.get("/api/blueprint-catalog/releases?include_uncurated=true", headers=viewer_headers).json()
    assert "bnk-bare-metal-full-poc" in {r["blueprint_id"] for r in all_rels}

    # Once openshift-bnk-existing-cluster is active, ocp-connection placeholder hides automatically
    db.add(
        BlueprintRelease(
            blueprint_source_id=src.id,
            blueprint_id="openshift-bnk-existing-cluster",
            blueprint_version="1.0.0",
            blueprint_name="OpenShift BNK",
            schema_version=1,
            content_sha256="f" * 64,
            manifest={"schema_version": 1, "blueprint": {"id": "openshift-bnk-existing-cluster", "version": "1.0.0", "name": "OpenShift BNK"}},
            validation_state="valid",
            release_state="imported",
            is_active=True,
        )
    )
    db.commit()
    after_ids = {r["blueprint_id"] for r in client.get("/api/blueprint-catalog/releases", headers=viewer_headers).json()}
    assert "openshift-bnk-existing-cluster" in after_ids
    assert "ocp-connection" not in after_ids

    assert client.put("/api/blueprint-catalog/curation", json={"curated_mode": False}, headers=viewer_headers).status_code == 403
    assert client.put("/api/blueprint-catalog/curation", json={"git_host_prefix": "https://"}, headers=admin_headers).status_code == 400
    upd = client.put("/api/blueprint-catalog/curation", json={"curated_mode": False}, headers=admin_headers)
    assert upd.status_code == 200
    assert upd.json()["curated_mode"] is False


def test_catalog_git_auth_test_host_scoped_and_sanitized(client, db, admin_headers, operator_headers, all_test_users):
    from models import BlueprintSource
    from services.defaults_service import seed_defaults

    seed_defaults(db)
    db.add_all([
        BlueprintSource(name="official", source_type="git", url="https://github.com/JLCode-tech/bnk-forge-catalog-aws-eks.git", is_active=True),
        BlueprintSource(name="third-party", source_type="git", url="https://github.com/other-org/repo.git", is_active=True),
    ])
    db.commit()

    assert client.post("/api/blueprint-catalog/auth/test", json={}, headers=operator_headers).status_code == 403

    captured_envs: dict[str, dict] = {}

    def _fake_run(cmd, env=None, **_kwargs):
        url = cmd[3]
        captured_envs[url] = dict(env or {})
        rc = 0 if "JLCode-tech" in url else 128
        stderr = "" if rc == 0 else "fatal: Authentication failed for https://secret-pat@github.com/other-org/repo.git"
        return MagicMock(returncode=rc, stdout="abc\trefs/heads/release/2.4\n", stderr=stderr)

    with patch("routes.blueprint_catalog.subprocess.run", side_effect=_fake_run):
        res = client.post("/api/blueprint-catalog/auth/test", json={"git_token": "secret-pat"}, headers=admin_headers)
    assert res.status_code == 200
    payload = res.json()
    assert "secret-pat" not in res.text
    assert captured_envs["https://github.com/JLCode-tech/bnk-forge-catalog-aws-eks.git"].get("GIT_AUTH_USERNAME") == "x-access-token"
    assert "GIT_ASKPASS" not in captured_envs["https://github.com/other-org/repo.git"]
    assert payload["results"][0]["ok"] is True
    assert payload["results"][1]["ok"] is False


def test_curation_prefix_guards_retarget_auto_import_and_adaptive_default(
    client, db, admin_headers, operator_headers, make_project, make_k8s_cluster, all_test_users, tmp_path
):
    import json
    from contextlib import nullcontext

    import services.blueprint_default_source_service as bds
    from models import BlueprintRelease, BlueprintSource, ModuleSource
    from services.defaults_service import get_default, seed_defaults, set_default
    from services.git_auth_service import GitAuthService
    from startup_steps import seed_defaults_step
    from utils.catalog_lifecycle import operator_removed, set_operator_removed

    seed_defaults(db), bds.ensure_default_catalog_blueprint_sources(db), bds.ensure_default_catalog_module_sources(db)
    db.add(BlueprintSource(name="sib", source_type="git", url="https://github.com/org-2/repo.git", is_active=True))
    db.commit()
    for bad in ("https://github.com/", "https://u:p@git.example.com/org/", "https://github.com/org/../x", "https://github.com/org/%2e%2e"):
        assert client.put("/api/blueprint-catalog/curation", json={"git_host_prefix": bad}, headers=admin_headers).status_code == 400
    assert client.put("/api/blueprint-catalog/curation", json={"git_token": "dummy-val", "git_host_prefix": "https://github.com/org"}, headers=admin_headers).status_code == 200
    for ep, fn in (("/api/blueprint-catalog/auth/test", client.post), ("/api/blueprint-catalog/curation", client.put)):
        r = fn(ep, json={"git_host_prefix": "https://ghe.internal/org/"}, headers=admin_headers)
        assert r.status_code == 400 and r.json()["error"]["code"] == "HOST_SWITCH_REQUIRES_TOKEN"
    assert bds.ensure_default_catalog_blueprint_sources(db) and db.query(BlueprintSource).filter_by(source_type="git").count() == 3
    assert bds.ensure_default_catalog_module_sources(db) and db.query(ModuleSource).filter_by(source_type="git").count() == 3
    assert get_default(db, "module_library.git_url") == "https://github.com/org/bnk-forge-modules.git"
    envs = {}
    with patch("routes.blueprint_catalog.subprocess.run", side_effect=lambda c, env=None, **_: (envs.setdefault(c[3], dict(env or {})), MagicMock(returncode=0, stdout="", stderr=""))[1]):
        assert client.post("/api/blueprint-catalog/auth/test", json={}, headers=admin_headers).status_code == 200
    assert "GIT_ASKPASS" in envs["https://github.com/org/bnk-forge-catalog-shared"] and "GIT_ASKPASS" not in envs["https://github.com/org-2/repo.git"]
    (tmp_path / "forge-blueprint.json").write_text(json.dumps({"schema_version": 1, "blueprint": {"id": "aws-eks-existing-cluster", "version": "2.4.0", "name": "EKS"}, "modules": [{"id": "m1", "module": "k8s/cert-manager", "version": "1.0.0", "depends_on": [], "inputs": {}}]}))
    canon = db.query(BlueprintSource).filter_by(name="bnk-forge-modules-shared").one()
    with patch("services.blueprint_sync_service.BlueprintSyncService._clone_repository", return_value=str(tmp_path)), patch("services.blueprint_sync_service.shutil.rmtree"), patch("services.blueprint_sync_service.ModuleSyncService.sync_git_source", return_value={}):
        assert client.post(f"/api/blueprint-catalog/sources/{canon.id}/sync", headers=operator_headers).status_code == 200
    rel = db.query(BlueprintRelease).filter_by(blueprint_source_id=canon.id, blueprint_id="aws-eks-existing-cluster").one()
    assert rel.release_state == "imported" and rel.is_active is True
    cl = make_k8s_cluster(project=make_project(), name="c1", cloud_provider="aws", region="us-east-1")
    db.commit()
    with patch("services.cluster_scanner.ClusterScanner.scan", return_value={"cluster_id": cl.id, "cluster_name": "c1", "cluster_info": {"nodes_ready": 2, "distribution": "EKS"}, "prerequisites": {}, "bnk_install": {"status": "not_installed"}}):
        plan = client.post(f"/api/k8s/clusters/{cl.id}/adaptive-modules", json={}, headers=admin_headers).json()
    assert plan["template_slug"] == "f5-bnk-2.4" and plan["template_name"] == "F5 BNK 2.4.3 GA"
    assert [m["path"] for m in plan["modules"]] == ["k8s/bnk-prerequisites", "k8s/network-setup", "k8s/cert-manager", "bnk/flo", "bnk/cneinstance", "bnk/bnk-vlans", "bnk/bnk-gatewayclass"]
    assert all(client.put("/api/system/defaults/catalog.git_host_prefix", params={"value": bad}, headers=admin_headers).status_code == 400 for bad in ("https://github.com/org/repo?x=1", "https://github.com/org/repo#f", "https://github.com/org\\repo", "https://evil\\github.com/org"))
    assert client.put("/api/system/defaults/catalog.git_host_prefix", params={"value": "https://ghe.internal/org/"}, headers=admin_headers).json()["error"]["code"] == "HOST_SWITCH_REQUIRES_TOKEN"
    assert client.put("/api/system/defaults", json={"updates": {"catalog.git_host_prefix": "https://ghe.internal/org/"}}, headers=admin_headers).status_code == 400
    assert client.put("/api/settings/catalog.git_host_prefix", params={"value": "http://bad/org"}, headers=admin_headers).json()["error"]["code"] == "INVALID_GIT_HOST_PREFIX"
    assert client.put("/api/settings/catalog.git_host_prefix", params={"value": "https://ghe.internal/org/"}, headers=admin_headers).json()["error"]["code"] == "HOST_SWITCH_REQUIRES_TOKEN"
    assert client.put("/api/settings", json={"settings": {"catalog.git_host_prefix": "http://bad/org"}}, headers=admin_headers).json()["error"]["code"] == "INVALID_GIT_HOST_PREFIX"
    assert client.put("/api/settings", json={"settings": {"catalog.git_host_prefix": "https://ghe.internal/org/"}}, headers=admin_headers).json()["error"]["code"] == "HOST_SWITCH_REQUIRES_TOKEN"
    assert client.put("/api/settings", json={"settings": {"module_library.git_token": "rot-val"}}, headers=admin_headers).status_code == 200 and next(s["value"] for s in client.get("/api/settings", headers=admin_headers).json()["settings"]["module_library"] if s["key"] == "module_library.git_token") is None
    all(set_default(db, k, v) for k, v in (("catalog.github_app_id", "11"), ("catalog.github_app_installation_id", "22"), ("catalog.github_app_private_key", "app-cred-ref"))) and db.commit()
    assert client.put("/api/settings/catalog.git_host_prefix", params={"value": "https://ghe.internal/org/"}, headers=admin_headers).json()["error"]["code"] == "HOST_SWITCH_REQUIRES_TOKEN"
    assert client.put("/api/settings", json={"settings": {"catalog.git_host_prefix": "https://ghe.internal/org/", "module_library.git_token": "x"}}, headers=admin_headers).json()["error"]["code"] == "HOST_SWITCH_REQUIRES_TOKEN"
    for payload in ({"git_host_prefix": "https://ghe.internal/org/", "clear_git_token": True}, {"git_host_prefix": "https://ghe.internal/org/", "git_token": "x"}):
        r = client.put("/api/blueprint-catalog/curation", json=payload, headers=admin_headers)
        assert r.status_code == 400 and r.json()["error"]["code"] == "HOST_SWITCH_REQUIRES_TOKEN"
    with patch("services.git_auth_service.GitHubAppAuthService.acquire_installation_token") as mock_gh:
        assert GitAuthService.resolve_for_catalog_git_auth(db, "https://ghe.internal/org/r.git", override_prefix="https://ghe.internal/org/").credential_type != "github_app" and not mock_gh.called
    set_operator_removed(db, "blueprint_source", ("https://github.com/org/bnk-forge-catalog-aws-eks", "release/2.4"))
    canon.url = "https://gitlab.example.com/x/y.git"
    db.commit()
    tp_def = client.post("/api/blueprint-catalog/sources", json={"name": "tp-def", "source_type": "git", "url": "https://gitlab.example.com/tp/blueprints.git", "make_default": True}, headers=operator_headers).json()
    with patch("routes.blueprint_catalog.BlueprintSyncService.sync_git_source", return_value={}) as mock_sync:
        assert client.post(f"/api/blueprint-catalog/sources/{canon.id}/sync", headers=operator_headers).status_code == 200 and mock_sync.call_args.kwargs == {}
        assert client.post(f"/api/blueprint-catalog/sources/{tp_def['id']}/sync", headers=operator_headers).status_code == 200 and mock_sync.call_args.kwargs == {}
    assert client.put("/api/blueprint-catalog/curation", json={"git_host_prefix": "https://ghe.internal/org1/", "clear_github_app": True, "clear_git_token": True}, headers=admin_headers).status_code == 200
    assert client.put("/api/blueprint-catalog/curation", json={"git_host_prefix": "https://ghe.internal/org2/"}, headers=admin_headers).status_code == 200 and (db.refresh(canon) or True)
    assert canon.url == "https://gitlab.example.com/x/y.git" and operator_removed(db, "blueprint_source", ("https://ghe.internal/org2/bnk-forge-catalog-aws-eks", "release/2.4"))
    assert client.put("/api/blueprint-catalog/curation", json={"git_host_prefix": "https://ghe.internal/acme/repo.git"}, headers=admin_headers).status_code == 200
    assert GitAuthService.is_allowed_catalog_git_url(db, "https://ghe.internal/acme/repo") and GitAuthService.is_allowed_catalog_git_url(db, "https://ghe.internal/acme/repo.git")
    assert all(not GitAuthService.is_allowed_catalog_git_url(db, u) for u in ("https://ghe.internal/acme/repo-2", "https://ghe.internal/acme/repo?q=1", "https://ghe.internal/acme/repo#f", "https://ghe.internal/acme\\repo"))
    assert client.put("/api/settings/catalog.git_host_prefix", params={"value": "https://github.com/JLCode-tech/"}, headers=admin_headers).status_code == 200
    assert GitAuthService.is_allowed_catalog_git_url(db, "git::https://github.com/JLCode-tech/repo//modules/vpc?ref=release/2.4") and not GitAuthService.is_allowed_catalog_git_url(db, "https://github.com/JLCode-tech/repo?y=//evil.com/")
    for bad_stored in ("http://broken-prefix/org", "https://github.com/JLCode-tech/, http://evil/x", "placeholder"):
        set_default(db, "catalog.git_host_prefix", bad_stored), db.commit()
        assert not GitAuthService.is_allowed_catalog_git_url(db, "https://github.com/JLCode-tech/bnk-forge-modules.git")
        assert client.get("/api/blueprint-catalog/curation", headers=admin_headers).json()["git_host_prefix"] == bad_stored
    with patch("database.get_db_context", lambda: nullcontext(db)), patch("services.blueprint_sync_service.BlueprintSyncService.sync_git_source", return_value={}) as m_boot, patch("services.blueprint_builtin_source_service.sync_builtin_source"):
        seed_defaults_step()
    assert m_boot.call_args_list and all(c.kwargs.get("auto_import") is False for c in m_boot.call_args_list)
    canon.url = "https://github.com/OrgB/bnk-forge-catalog-shared"
    db.commit()
    assert client.put("/api/blueprint-catalog/curation", json={"git_host_prefix": "https://github.com/OrgB/"}, headers=admin_headers).status_code == 200
    db.query(BlueprintSource).filter_by(name="bnk-forge-modules-aws-eks").delete()
    set_operator_removed(db, "blueprint_source", ("https://github.com/OrgB/bnk-forge-catalog-aws-eks", "release/2.4"))
    db.commit()
    assert client.put("/api/blueprint-catalog/curation", json={"git_host_prefix": "https://github.com/OrgB/custom-repo"}, headers=admin_headers).status_code == 200
    assert client.put("/api/blueprint-catalog/curation", json={"git_host_prefix": "https://github.com/OrgHop/"}, headers=admin_headers).status_code == 200 and (db.refresh(canon) or True)
    assert len(bds.ensure_default_catalog_blueprint_sources(db)) == 1 and len(bds.ensure_default_catalog_module_sources(db)) == 3
    assert canon.url == "https://github.com/OrgHop/bnk-forge-catalog-shared" and get_default(db, "module_library.git_url") == "https://github.com/OrgHop/bnk-forge-modules.git"
    assert operator_removed(db, "blueprint_source", ("https://github.com/OrgHop/bnk-forge-catalog-aws-eks", "release/2.4")) and db.query(BlueprintSource).filter_by(name="bnk-forge-modules-aws-eks").count() == 0
    assert client.put("/api/blueprint-catalog/curation", json={"git_host_prefix": "https://github.com/OrgB/"}, headers=admin_headers).status_code == 200
    for narrow in ("https://github.com/OrgB/custom-repo", "placeholder"):
        (client.put("/api/blueprint-catalog/curation", json={"git_host_prefix": narrow}, headers=admin_headers) if narrow != "placeholder" else (set_default(db, "catalog.git_host_prefix", narrow), db.commit()))
        assert bds.ensure_default_catalog_blueprint_sources(db) == [] and bds.ensure_default_catalog_module_sources(db) == []
        assert all("jlcode-tech" not in (r.url or "").lower() and not r.name.endswith("-2") for cls in (BlueprintSource, ModuleSource) for r in db.query(cls).all())
    assert client.put("/api/blueprint-catalog/curation", json={"git_host_prefix": "https://github.com/OrgC/"}, headers=admin_headers).status_code == 200 and (db.refresh(canon) or True)
    assert canon.url == "https://github.com/OrgC/bnk-forge-catalog-shared" and get_default(db, "module_library.git_url") == "https://github.com/OrgC/bnk-forge-modules.git"
    assert operator_removed(db, "blueprint_source", ("https://github.com/OrgC/bnk-forge-catalog-aws-eks", "release/2.4"))
    assert client.put("/api/blueprint-catalog/curation", json={"git_host_prefix": "https://github.com/OrgD/bnk-forge-catalog-shared"}, headers=admin_headers).status_code == 200 and (db.refresh(canon) or True)
    assert canon.url == "https://github.com/OrgD/bnk-forge-catalog-shared" and len(bds.ensure_default_catalog_blueprint_sources(db)) == 1
    for raw_p, exp_p in (("https://user:fake_tok@git.example.com/org/", "https://***@git.example.com/org/"), ("user:fake_tok@git.example.com/org?tok=1#f", "***@git.example.com/org?***#***")):
        set_default(db, "catalog.git_host_prefix", raw_p), db.commit()
        assert client.get("/api/blueprint-catalog/curation", headers=admin_headers).json()["git_host_prefix"] == exp_p
