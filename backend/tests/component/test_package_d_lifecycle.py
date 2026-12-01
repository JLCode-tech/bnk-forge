"""Package D lifecycle regression tests: real SQLAlchemy DB and HTTP routes."""

from unittest.mock import patch

import pytest

from core.errors import ConflictError
from models import BlueprintRelease, BlueprintSource, ModuleLibrary, ModuleSource, ProjectModule, StackInstance
from models.enums import StackInstanceStatus
from services.blueprint_builtin_source_service import ensure_default_builtin_blueprint_source
from services.blueprint_catalog_service import BlueprintCatalogService
from services.blueprint_default_source_service import (
    DEFAULT_CATALOG_BLUEPRINT_SOURCES,
    ensure_default_catalog_blueprint_sources,
    ensure_default_catalog_module_sources,
)
from services.blueprint_sync_service import BlueprintSyncService
from services.module_source_service import ModuleSourceService
from services.module_sync_service import ModuleSyncService
from services.stack_deployment_service import StackDeploymentService
from services.stack_template_seed import load_templates, seed_stack_templates
from tests.component.test_blueprint_sync_service import _manifest, _source


def _sync(db, source, manifests, tmp_path):
    repo = tmp_path / "catalog"
    repo.mkdir(exist_ok=True)
    with patch.object(BlueprintSyncService, "_clone_repository", return_value=str(repo)), patch.object(
        BlueprintSyncService, "_discover_blueprint_manifests", return_value=manifests
    ):
        return BlueprintSyncService(db).sync_git_source(source, auto_import=True, sync_related_modules=False)


def test_unimport_survives_repeated_startup_sync(db, tmp_path):
    source = _source(db)
    _sync(db, source, [("one.json", _manifest())], tmp_path)
    release = db.query(BlueprintRelease).one()
    BlueprintCatalogService(db).unimport_release(release.id)
    db.commit()
    db.expire_all()
    for _ in range(2):
        _sync(db, source, [("one.json", _manifest())], tmp_path)
    db.refresh(release)
    assert release.release_state == "discovered"
    assert not release.is_active


@pytest.mark.parametrize("discovery", ["empty", "invalid", "parse_error", "clone_error"])
def test_failed_discovery_preserves_active_catalog(db, tmp_path, discovery):
    source = _source(db)
    _sync(db, source, [("one.json", _manifest())], tmp_path)
    release = db.query(BlueprintRelease).one()
    if discovery in {"parse_error", "clone_error"}:
        method = "_discover_blueprint_manifests" if discovery == "parse_error" else "_clone_repository"
        repo = tmp_path / "failed-repo"
        repo.mkdir()
        with patch.object(BlueprintSyncService, "_clone_repository", return_value=str(repo)), patch.object(
            BlueprintSyncService, method, side_effect=ValueError("upstream discovery failed")
        ):
            with pytest.raises(ValueError):
                BlueprintSyncService(db).sync_git_source(source, sync_related_modules=False)
    else:
        manifests = [] if discovery == "empty" else [("bad.json", {"blueprint": {"id": "bad", "version": "1"}})]
        result = _sync(db, source, manifests, tmp_path)
        assert result["errors"]
    db.refresh(release)
    assert release.is_active


def test_deleted_default_source_stays_off_after_restart(db):
    sources = ensure_default_catalog_blueprint_sources(db)
    target = sources[0]
    BlueprintCatalogService(db).delete_source(target.id)
    db.commit()
    db.expire_all()
    active = ensure_default_catalog_blueprint_sources(db)
    assert target.id not in {s.id for s in active}
    assert db.query(BlueprintSource).filter(BlueprintSource.url == DEFAULT_CATALOG_BLUEPRINT_SOURCES[0]["url"]).count() == 1
    module_source = ensure_default_catalog_module_sources(db)[0]
    ModuleSourceService(db).delete_source(module_source.id)
    db.commit()
    assert module_source.id not in {s.id for s in ensure_default_catalog_module_sources(db)}
    builtin = ensure_default_builtin_blueprint_source(db)
    builtin.is_active = False
    db.commit()
    assert not ensure_default_builtin_blueprint_source(db).is_active


def test_partial_module_parse_does_not_retire_missing_modules(db, tmp_path):
    source = ModuleSource(name="packs", source_type="git", url="https://example.invalid/packs", is_active=True)
    db.add(source)
    db.flush()
    old = ModuleLibrary(name="previous", path="previous", source_path="previous", category="bnk",
                        module_source_id=source.id, engine_type="script", git_source="git::https://example.invalid/packs", is_active=True)
    db.add(old)
    db.commit()
    repo = tmp_path / "repo"
    repo.mkdir()
    with patch.object(ModuleSyncService, "_clone_repository", return_value=str(repo)), patch.object(
        ModuleSyncService, "_find_pack_modules", return_value=["broken"]
    ), patch.object(ModuleSyncService, "_parse_pack_module", side_effect=ValueError("invalid manifest")):
        result = ModuleSyncService(db).sync_git_source(source)
    assert result["errors"]
    db.refresh(old)
    assert old.is_active
    assert result["stale_modules_inactivated"] == 0
    assert ModuleSyncService(db)._inactivate_stale_manifest_modules(source.id, set()) == (0, [])


def test_retirement_fresh_upgraded_and_user_templates(db, make_stack_template):
    templates = load_templates()
    retired = [spec for spec in templates if not spec.get("is_active", True)]
    assert len(retired) == 6
    seed_stack_templates(db)
    for spec in retired:
        from models import StackTemplate
        row = db.query(StackTemplate).filter(StackTemplate.slug == spec["slug"]).one()
        assert not row.is_active
        row.is_active = True  # upgraded DB from the pre-retirement seed
    db.commit()
    seed_stack_templates(db)
    for spec in retired:
        assert not db.query(StackTemplate).filter(StackTemplate.slug == spec["slug"]).one().is_active
    user_row = db.query(StackTemplate).filter(StackTemplate.slug == retired[0]["slug"]).one()
    user_row.created_by = "user"
    user_row.is_active = True
    user_row.name = "User's customized template"
    db.commit()
    seed_stack_templates(db)
    assert user_row.is_active and user_row.name == "User's customized template"


@pytest.mark.parametrize("inactive", ["release", "source"])
def test_http_inactive_release_creation_blocked(client, admin_headers, sample_user, db, tmp_path, inactive):
    source = _source(db)
    _sync(db, source, [("one.json", _manifest())], tmp_path)
    release = db.query(BlueprintRelease).one()
    (release if inactive == "release" else source).is_active = False
    db.commit()
    response = client.post(f"/api/stacks/releases/{release.id}/projects", json={"name": "blocked"}, headers=admin_headers)
    assert response.status_code == 400, response.text
    assert f"BLUEPRINT_{inactive.upper()}_INACTIVE" in response.text
    # Inactive history is still readable.
    response = client.get(f"/api/blueprint-catalog/releases/{release.id}", headers=admin_headers)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("inactive", ["template", "release", "source"])
def test_inactive_deployed_stack_cannot_redeploy(db, make_project, make_stack_template, make_stack_instance, tmp_path, inactive):
    project = make_project()
    template = make_stack_template()
    source = _source(db)
    _sync(db, source, [("one.json", _manifest())], tmp_path)
    release = db.query(BlueprintRelease).one()
    stack = StackInstance(project_id=project.id, template_id=template.id if inactive == "template" else None,
                          blueprint_release_id=None if inactive == "template" else release.id,
                          name="inactive-provenance", status=StackInstanceStatus.DEPLOYED)
    db.add(stack)
    db.flush()
    {"template": template, "release": release, "source": source}[inactive].is_active = False
    db.flush()
    success, message = StackDeploymentService(db).deploy_stack(stack)
    assert not success and "inactive" in message.lower()
    assert stack.status == StackInstanceStatus.DEPLOYED


def test_in_use_blueprint_source_release_unimport_and_delete_blocked(db, make_project, make_stack_instance, tmp_path):
    source = _source(db)
    _sync(db, source, [("one.json", _manifest())], tmp_path)
    release = db.query(BlueprintRelease).one()
    stack = StackInstance(project_id=make_project().id, template_id=None, blueprint_release_id=release.id,
                          name="provenance", status="pending")
    db.add(stack)
    db.flush()
    service = BlueprintCatalogService(db)
    for operation in (lambda: service.unimport_release(release.id), lambda: service.delete_release(release.id),
                      lambda: service.delete_source(source.id)):
        with pytest.raises(ConflictError):
            operation()
    assert db.get(StackInstance, stack.id).blueprint_release_id == release.id


def test_http_stack_instance_id_serialized(client, admin_headers, sample_user, db, tmp_path, make_module_library):
    source = _source(db)
    module = make_module_library(path="modules/cluster", version="2.3.0-ehf-2-3.2598.3-0.0.17", variables_schema={})
    _sync(db, source, [("one.json", _manifest())], tmp_path)
    release = db.query(BlueprintRelease).one()
    response = client.post(f"/api/stacks/releases/{release.id}/projects", json={"name": "contract"}, headers=admin_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body["stack_instance_id"], int)
    assert db.get(StackInstance, body["stack_instance_id"]).blueprint_release_id == release.id
    assert db.query(ProjectModule).filter(ProjectModule.module_library_id == module.id).count() == 1


def test_http_inactive_template_creation_and_run_deploy_blocked(client, admin_headers, sample_user, db, make_project, make_stack_template):
    project = make_project(user_id=sample_user.id)
    template = make_stack_template(is_active=False)
    stack = StackInstance(project_id=project.id, template_id=template.id, name="retired", status="deployed")
    db.add(stack)
    db.commit()
    response = client.post(f"/api/stacks/projects/{project.id}/stacks", headers=admin_headers,
                           json={"template_id": template.id, "name": "blocked"})
    assert response.status_code == 404, response.text
    from core.errors import BadRequestError
    from services.stack_service import StackService

    with pytest.raises(BadRequestError, match="inactive"):
        StackService(db).run_deploy(project.id, stack.id)


def test_module_unimport_tombstone_survives_sync_and_provenance_protection(client, admin_headers, sample_user, db, make_module_library, make_project_module, make_project):
    from utils.catalog_lifecycle import module_identity, operator_removed

    source = ModuleSource(name="module-removal", source_type="git", url="https://example.invalid/packs", is_active=True)
    db.add(source)
    db.flush()
    module = make_module_library(module_source_id=source.id, path="packs/removed", source_path="packs/removed",
                                 version="1.0.0", is_official=False)
    pinned = make_project_module(project=make_project(), library_module=module)
    response = client.delete(f"/api/module-library/user-modules/{module.id}", headers=admin_headers)
    assert response.status_code == 200 and not response.json()["success"], response.text
    from core.errors import BadRequestError
    with pytest.raises(BadRequestError, match="in use"):
        ModuleSourceService(db).delete_source(source.id)
    db.delete(pinned)
    db.commit()
    identity = module_identity(module)
    response = client.delete(f"/api/module-library/user-modules/{module.id}", headers=admin_headers)
    assert response.status_code == 200 and response.json()["success"], response.text
    assert operator_removed(db, "module", identity)
    result = ModuleSyncService(db)._import_pack_module(source, {"version": "1.0.0"}, "packs/removed")
    assert result == "skipped"


def test_partial_discovery_does_not_supersede_previously_active_release(db, tmp_path):
    source = _source(db)
    _sync(db, source, [("old.json", _manifest())], tmp_path)
    old = db.query(BlueprintRelease).one()
    result = _sync(db, source, [("new.json", _manifest("2.0.0")), ("bad.json", {})], tmp_path)
    assert result["errors"]
    db.refresh(old)
    assert old.is_active
