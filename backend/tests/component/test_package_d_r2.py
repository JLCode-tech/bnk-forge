"""Cold-review negative regressions PKG-D-01..13 (real DB and HTTP)."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from core.errors import BadRequestError
from models import BlueprintRelease, BlueprintSource, BnkDeployableRelease, ModuleLibrary, ModuleSource, StackInstance
from models.bnk_release import BnkRelease
from services.bare_metal.deployable_release_refresh import DeployableReleaseRefreshService
from services.bare_metal.version_profiles import BnkDeployableReleaseService
from services.blueprint_builtin_source_service import ensure_default_builtin_blueprint_source, sync_builtin_source
from services.blueprint_catalog_service import BlueprintCatalogService
from services.blueprint_sync_service import BlueprintSyncService
from services.catalog_prune_service import prune_blueprint_source, prune_module_source
from services.module_resolution import resolve_module_row
from services.module_source_service import ModuleSourceService
from services.module_sync_service import ModuleSyncService
from services.release_registry_service import ReleaseRegistryService
from services.release_source_service import ReleaseSourceService
from tests.component.test_blueprint_sync_service import _manifest, _source
from tests.component.test_module_multi_version import _info
from tests.component.test_package_d_lifecycle import _sync
from tests.component.test_package_d_oci_contracts import _yaml
from tests.component.test_release_source_service import _make_source
from utils.catalog_lifecycle import blueprint_identity, operator_removed, set_operator_removed, source_identity


@pytest.mark.parametrize('flo', ['2.30.0-0.11.8', 'v2.30.0-0.11.9'])
def test_d01_canonical_seed_digest_and_mirror_never_name_collide(db, flo):
    BnkDeployableReleaseService(db).seed_profiles()
    source = _make_source(db, name='primary')
    mirror = _make_source(db, name='mirror')
    service = DeployableReleaseRefreshService(db)
    service.refresh_deployable_releases_from_oci(_yaml(), source_id=source.id,
        oci_tag='2.4.3-3.3175.0-0.0.671', oci_digest='sha256:' + 'a' * 64)
    db.flush()
    pinned = db.query(BnkDeployableRelease).filter(BnkDeployableRelease.name == 'bnk-2.4.3').one()
    ReleaseSourceService(db).sync_source(source.id, _yaml(flo=flo))
    ReleaseSourceService(db).sync_source(mirror.id, _yaml(flo=flo))
    db.flush()
    assert pinned.bnk_manifest_version == '2.4.3-3.3175.0-0.0.671'
    assert pinned.full_manifest['oci_manifest_digest'] == 'sha256:' + 'a' * 64
    rows = db.query(BnkDeployableRelease).all()
    assert len({row.name for row in rows}) == len(rows)


def test_d02_http_source_delete_purges_credentials_and_can_reregister(client, admin_headers, sample_user, db):
    from routes.module_sources import ModuleSourceCreate
    payload = {'name': 'removable', 'source_type': 'git', 'url': 'https://example.invalid/catalog.git', 'branch': 'main'}
    with patch.object(ModuleSyncService, 'sync_git_source', return_value={}), patch.object(ModuleSourceService, '_auto_sync_blueprints_for_git_source', return_value=None):
        response = client.post('/api/module-sources', headers=admin_headers, json={**payload, 'auth_token': 'synthetic-test-value'})
    assert response.status_code == 200, response.text
    module = db.query(ModuleSource).filter(ModuleSource.name == payload['name']).one()
    assert module.auth_token_encrypted
    mid, identity = module.id, source_identity(module)
    bp = client.post('/api/blueprint-catalog/sources', headers=admin_headers, json=payload)
    assert bp.status_code == 200, bp.text
    bid = db.query(BlueprintSource).filter(BlueprintSource.name == payload['name']).one().id
    assert client.delete(f'/api/module-sources/{mid}', headers=admin_headers).status_code == 200
    assert client.delete(f'/api/blueprint-catalog/sources/{bid}', headers=admin_headers).status_code == 200
    assert db.get(ModuleSource, mid) is None
    assert db.get(BlueprintSource, bid) is None
    assert not client.get('/api/blueprint-catalog/sources', headers=admin_headers).json()
    assert not client.get('/api/module-sources', headers=admin_headers).json()
    assert operator_removed(db, 'module_source', identity)
    assert operator_removed(db, 'blueprint_source', identity)
    twin = SimpleNamespace(source_type='git', url=payload['url'], git_ref=None, branch='main')
    assert ModuleSourceService(db)._auto_sync_blueprints_for_git_source(twin)['sync_status'] == 'skipped_inactive'
    with patch.object(ModuleSyncService, 'sync_git_source', return_value={}), patch.object(ModuleSourceService, '_auto_sync_blueprints_for_git_source', return_value=None):
        response = client.post('/api/module-sources', headers=admin_headers, json=payload)
    assert response.status_code == 200, response.text
    response = client.post('/api/blueprint-catalog/sources', headers=admin_headers, json=payload)
    assert response.status_code == 200, response.text
    assert not operator_removed(db, 'module_source', identity)
    assert not operator_removed(db, 'blueprint_source', identity)


@pytest.mark.parametrize('include_in_use', [False, True])
def test_d03_prune_preserves_legacy_project_module_provenance(db, tmp_path, make_project_module, make_module_library, include_in_use):
    source = _source(db)
    _sync(db, source, [('old.json', _manifest())], tmp_path)
    old = db.query(BlueprintRelease).one()
    _sync(db, source, [('new.json', _manifest('2.0.0'))], tmp_path)
    old.is_active = True
    make_project_module(library_module=make_module_library(), path_in_project=f'imported-blueprint/{old.id}/mod')
    db.flush()
    result = prune_blueprint_source(db, source.id, delete=True, include_in_use=include_in_use)
    assert db.get(BlueprintRelease, old.id) is not None
    assert [item.action for item in result.items if item.version == '1.0.0'] == ['deactivated' if include_in_use else 'in_use']


def test_d04_canonical_catalog_does_not_disable_exact_builds(db):
    BnkDeployableReleaseService(db).seed_profiles()
    source = _make_source(db)
    tags = ['2.4.0-3.100.0-0.0.1', '2.4.0-3.100.0-0.0.2', '2.4.3-3.100.0-0.0.1']
    with patch('services.release_source_service.registry_session') as registry:
        registry.return_value.__enter__.return_value.list_tags.return_value = tags
        result = ReleaseSourceService(db).list_available_tags(source.id)
    assert all(not tag.in_catalog for tag in result.tags)


def test_d05_ga_selectors_and_currency_exclude_ehf(db):
    from services.bare_metal.release_source_oci import resolve_manifest_tag
    tags = ['2.4.3', '2.4.3-3.100.0-0.0.1', '2.4.3-3.100.0-0.0.2', '2.4.3-ehf-1-3.100.0-0.0.1']
    for selector in ('latest', '2.4', '2.4.3'):
        assert resolve_manifest_tag(tags, selector) == tags[2]
    assert resolve_manifest_tag(tags, '2.4.3-ehf-1') == tags[3]
    source = _make_source(db)
    ReleaseSourceService(db).sync_source(source.id, _yaml('2.4.4-ehf-1-3.100.0-0.0.1', 'v2.30.0-0.11.99'))
    registry = ReleaseRegistryService(db)
    assert 'EHF' in registry.resolve_ga(flo_version='2.30.0-0.11.99').label
    assert registry.get_track_currency('2.4.3')['latest_in_track'] != '2.4.4'


@pytest.mark.parametrize('inactive', ['module', 'source'])
def test_d06_add_resolve_dispatch_inactive_module_blocked(db, make_project, make_module_library, make_project_module, inactive):
    from services.execution.task_dispatch import dispatch_apply
    from services.project_module_service import ProjectModuleService
    source = ModuleSource(name='inactive-module-source', source_type='git', url='https://example.invalid/modules')
    db.add(source)
    db.flush()
    library = make_module_library(module_source_id=source.id, path='inactive')
    module = make_project_module(library_module=library)
    (library if inactive == 'module' else source).is_active = False
    db.flush()
    with pytest.raises(BadRequestError):
        ProjectModuleService(db).add_module(make_project().id, library.id, 'new')
    assert resolve_module_row(db, 'inactive') is None
    with pytest.raises(BadRequestError):
        dispatch_apply(123, module)


def test_d06_http_deploy_all_inactive_pending_blueprint(client, admin_headers, sample_user, db, tmp_path, make_project, make_module_library, make_project_module):
    source = _source(db)
    _sync(db, source, [('one.json', _manifest())], tmp_path)
    release = db.query(BlueprintRelease).one()
    project = make_project(user_id=sample_user.id)
    stack = StackInstance(project_id=project.id, blueprint_release_id=release.id, name='pending', status='pending')
    db.add(stack)
    db.flush()
    make_project_module(project=project, library_module=make_module_library(), stack_instance_id=stack.id)
    release.is_active = False
    db.commit()
    response = client.post(f'/api/projects/{project.id}/deploy-all', headers=admin_headers, json={})
    assert response.status_code == 400, response.text


def test_d07_partial_blueprint_and_conflicting_module_do_not_reactivate(db, tmp_path):
    source = _source(db)
    _sync(db, source, [('old.json', _manifest())], tmp_path)
    result = _sync(db, source, [('new.json', _manifest('2.0.0')), ('broken.json', {})], tmp_path)
    assert result['errors']
    assert db.query(BlueprintRelease).filter(BlueprintRelease.is_active).count() == 1
    ms = ModuleSource(name='packs-conflict', source_type='git', url='https://example.invalid/packs')
    db.add(ms)
    db.flush()
    svc = ModuleSyncService(db)
    svc._import_pack_module(ms, _info('1.0.0'), 'tools/roksbnkctl')
    row = db.query(ModuleLibrary).one()
    row.is_active = False
    db.commit()
    changed = _info('1.0.0')
    changed['description'] = 'modified without version bump'
    assert svc._import_pack_module(ms, changed, 'tools/roksbnkctl') == 'conflict'
    db.refresh(row)
    assert not row.is_active


def test_d08_builtin_orphans_retire_and_system_retirement_reenables(db):
    source = ensure_default_builtin_blueprint_source(db)
    retired = {**_manifest(), 'is_active': False}
    with patch('services.blueprint_builtin_source_service._discover_builtin_manifests', return_value=[('one.json', retired)]):
        sync_builtin_source(db, source)
    row = db.query(BlueprintRelease).one()
    assert not row.is_active
    enabled = {**_manifest(), 'is_active': True}
    with patch('services.blueprint_builtin_source_service._discover_builtin_manifests', return_value=[('one.json', enabled)]):
        sync_builtin_source(db, source)
    assert row.is_active
    set_operator_removed(db, 'blueprint_release', blueprint_identity(row))
    with patch('services.blueprint_builtin_source_service._discover_builtin_manifests', return_value=[('one.json', enabled)]):
        sync_builtin_source(db, source)
    assert not row.is_active
    row.is_active = True
    other = _manifest()
    other['blueprint']['id'] = 'replacement'
    with patch('services.blueprint_builtin_source_service._discover_builtin_manifests', return_value=[('other.json', other)]):
        sync_builtin_source(db, source)
    assert not row.is_active


def test_d09_http_stack_detail_preserves_blueprint_identity(client, admin_headers, sample_user, db, make_project, tmp_path):
    source = _source(db)
    _sync(db, source, [('one.json', _manifest())], tmp_path)
    release = db.query(BlueprintRelease).one()
    project = make_project(user_id=sample_user.id)
    stack = StackInstance(project_id=project.id, blueprint_release_id=release.id, name='contract', status='pending')
    db.add(stack)
    db.commit()
    response = client.get(f'/api/stacks/projects/{project.id}/stacks/{stack.id}', headers=admin_headers)
    assert response.status_code == 200, response.text
    assert response.json()['blueprint_release_id'] == release.id


def test_d10_tombstone_race_isolated(db):
    from models import ApplicationSetting
    from utils.catalog_lifecycle import _key
    identity = ('https://example.invalid/race', 'main')
    key = _key('module_source', identity)
    db.add(ApplicationSetting(key=key, value='true'))
    db.flush()
    # Simulate stale SELECT before the unique insert; real nested transaction
    # catches the duplicate without invalidating the outer session.
    original_query = db.query
    calls = 0
    def query(*args):
        nonlocal calls
        if len(args) == 1 and args[0] is ApplicationSetting:
            calls += 1
            if calls == 1:
                mocked = MagicMock()
                mocked.filter.return_value.first.return_value = None
                return mocked
        return original_query(*args)
    with patch.object(db, 'query', side_effect=query):
        set_operator_removed(db, 'module_source', identity)
    assert db.is_active
    assert operator_removed(db, 'module_source', identity)


def test_d10_aborted_route_preserves_original_error(db):
    from routes.release_sources import SyncSourceRequest, sync_release_source
    original = ValueError('original failure')
    fake = MagicMock(is_active=False)
    with patch.object(ReleaseSourceService, 'sync_source', side_effect=original):
        with pytest.raises(Exception) as raised:
            sync_release_source.__wrapped__(1, SyncSourceRequest(manifest_yaml='bad'), fake)
    assert raised.value is original
    fake.commit.assert_not_called()
    fake.rollback.assert_called_once()


def test_d11_normalized_removed_source_skips_sync(db, tmp_path):
    from services.defaults_service import seed_defaults, set_default
    from services.module_catalog_service import sync_module_catalog
    seed_defaults(db)
    set_default(db, 'module_library.git_url', 'https://example.invalid/catalog')
    set_default(db, 'module_library.git_ref', 'release/2.4')
    source = ModuleSource(name='official-catalog', source_type='git', url='https://example.invalid/catalog.git/', git_ref='refs/heads/release/2.4')
    db.add(source)
    db.flush()
    ModuleSourceService(db).delete_source(source.id)
    with patch('services.module_catalog_service.MODULE_CATALOG_PATH', str(tmp_path)):
        result = sync_module_catalog(db, force=True)
    assert result['skipped_inactive']
    assert db.query(ModuleSource).count() == 0


def test_d11_prune_counts_and_module_reactivation(db, make_module_library, client, admin_headers, sample_user):
    source = ModuleSource(name='counts', source_type='git', url='https://example.invalid/catalog')
    db.add(source)
    db.flush()
    old = make_module_library(module_source_id=source.id, path='pack', version='1.0.0', execution_engine='opentofu')
    make_module_library(module_source_id=source.id, path='pack', version='2.0.0')
    prune_module_source(db, source.id)
    assert source.module_count == 1
    response = client.post(f'/api/module-library/{old.id}/activate', headers=admin_headers, json={'is_active': True})
    assert response.status_code == 200, response.text
    assert old.is_active
    assert not operator_removed(db, 'module', (source.id, 'pack', '1.0.0'))


def test_d12_registry_metadata_tracks_new_build_and_repairs_prefix(db):
    BnkDeployableReleaseService(db).seed_profiles()
    old = db.query(BnkRelease).filter(BnkRelease.ga_label == 'BNK 2.4.1 GA').one()
    old.flo_version_prefix = '2.30.1'
    db.flush()
    BnkDeployableReleaseService(db).seed_profiles()
    assert old.flo_version_prefix != '2.30.1'
    registry = ReleaseRegistryService(db)
    from services.bare_metal.deployable_release_refresh import parse_manifest_yaml
    registry.sync_bnk_releases_from_entries(parse_manifest_yaml(_yaml(flo='v2.30.0-0.11.9')), oci_tag='2.4.3-3.3175.0-0.0.700')
    info = registry.resolve_ga(flo_version='2.30.0-0.11.9')
    assert info.label == 'BNK 2.4.3 GA'
    row = db.query(BnkRelease).filter(BnkRelease.ga_label == info.label).one()
    assert row.flo_version_prefix == '2.30.0-0.11'


def test_d13_seed_first_pull_counts_as_added(db):
    BnkDeployableReleaseService(db).seed_profiles()
    source = _make_source(db)
    tag = '2.4.3-3.3175.0-0.0.671'
    with patch('services.release_source_service.registry_session') as registry:
        registry.return_value.__enter__.return_value.pull_manifest_yaml.return_value = _yaml()
        result = ReleaseSourceService(db).pull_tags(source.id, [tag])
    assert result.added == [tag] and not result.skipped


@pytest.mark.parametrize('inactive', ['deployable', 'source', 'registry'])
def test_d06_prestamped_host_and_default_inactive_release_blocked(db, make_project, make_stack_template, inactive, client, admin_headers, sample_user):
    from models.bare_metal import BareMetalHost
    from services.bare_metal.orchestrator import BareMetalDeploymentService
    from services.stack_service import StackService

    source = _make_source(db)
    ReleaseSourceService(db).sync_source(source.id, _yaml())
    release = db.query(BnkDeployableRelease).one()
    release.is_default = True
    project = make_project(user_id=sample_user.id)
    host = BareMetalHost(project_id=project.id, name='host', host_ip='192.0.2.1', version_profile_id=release.id, topology='regular')
    db.add(host)
    db.flush()
    stack = StackInstance(project_id=project.id, template_id=make_stack_template().id, name='host-stack', status='pending',
                          variables={'module': {'bare_metal_host_id': host.id}})
    db.add(stack)
    db.flush()
    {'deployable': release, 'source': source, 'registry': release.bnk_release}[inactive].is_active = False
    db.flush()
    with pytest.raises(BadRequestError):
        StackService(db).run_deploy(project.id, stack.id)
    with pytest.raises(BadRequestError):
        BareMetalDeploymentService(db)._resolve_deployable_release(None)
    with patch.object(BareMetalDeploymentService, '_validate_topology_prerequisites'):
        response = client.post(f'/api/projects/{project.id}/bare-metal/deployments', headers=admin_headers,
                               json={'host_id': host.id})
    assert response.status_code == 400, response.text
    assert 'inactive' in response.text
    if inactive == 'deployable':
        with pytest.raises(BadRequestError):
            BnkDeployableReleaseService(db).set_default(release.id)
        BnkDeployableReleaseService(db).set_active(release.id, False)
        assert not release.is_default


def test_d07_real_parse_error_keeps_valid_discoveries(db, tmp_path):
    import json

    source = _source(db)
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'valid').mkdir()
    (repo / 'broken').mkdir()
    (repo / 'valid' / 'forge-blueprint.json').write_text(json.dumps(_manifest()))
    (repo / 'broken' / 'forge-blueprint.json').write_text('{invalid')
    with patch.object(BlueprintSyncService, '_clone_repository', return_value=str(repo)):
        result = BlueprintSyncService(db).sync_git_source(source, auto_import=True, sync_related_modules=False)
    assert result['errors'] and result['releases_created'] == 1
    assert not db.query(BlueprintRelease).one().is_active


def test_d07_manifest_catalog_cannot_fall_back_to_tf(db, tmp_path):
    source = ModuleSource(name='lost-manifests', source_type='git', url='https://example.invalid/modules')
    db.add(source)
    db.flush()
    ModuleSyncService(db)._import_pack_module(source, _info('1.0.0'), 'tools/roksbnkctl')
    db.commit()
    repo = tmp_path / 'repo'
    repo.mkdir()
    with patch.object(ModuleSyncService, '_clone_repository', return_value=str(repo)), patch.object(ModuleSyncService, '_find_pack_modules', return_value=[]), patch.object(ModuleSyncService, '_find_terraform_modules') as terraform:
        result = ModuleSyncService(db).sync_git_source(source)
    assert result['errors']
    terraform.assert_not_called()


def test_d10_compatibility_race_uses_savepoint(db):
    import json

    from models import ApplicationSetting
    from services.bnk_compatibility_service import COMPATIBILITY_SETTING_KEY, BnkCompatibilityService

    db.add(ApplicationSetting(key=COMPATIBILITY_SETTING_KEY, value=json.dumps({'tracks': {'2.4': {}}})))
    db.flush()
    original = db.query
    calls = 0
    def query(*args):
        nonlocal calls
        if len(args) == 1 and args[0] is ApplicationSetting:
            calls += 1
            if calls == 1:
                fake = MagicMock()
                fake.filter.return_value.first.return_value = None
                return fake
        return original(*args)
    with patch.object(db, 'query', side_effect=query):
        assert BnkCompatibilityService.ingest_compatibility_dict(db, {'tracks': {'2.4': {'k8s_min': '1.32'}}})
    assert db.is_active


def test_d10_registry_write_locks_and_deterministic_existing_duplicates(db):
    from services.bare_metal.deployable_release_refresh import parse_manifest_yaml
    a = BnkRelease(ga_label='BNK 2.4.3 GA', source_type='oci', is_active=True)
    b = BnkRelease(ga_label='BNK 2.4.3 GA', source_type='oci', is_active=True)
    db.add_all([a, b])
    db.flush()
    with patch('utils.catalog_lifecycle.lock_catalog_identity') as lock:
        ReleaseRegistryService(db).sync_bnk_releases_from_entries(parse_manifest_yaml(_yaml()))
        lock.assert_called_once_with(db, 'bnk-registry:BNK 2.4.3 GA')
    assert a.manifest_version == '2.4.3'
    assert b.manifest_version is None
    assert db.query(BnkRelease).count() == 2  # Existing provenance is not destructively deduplicated.


def test_d11_blueprint_counts_update_on_prune(db, tmp_path):
    source = _source(db)
    _sync(db, source, [('one.json', _manifest()), ('two.json', _manifest('2.0.0'))], tmp_path)
    for row in db.query(BlueprintRelease).all():
        row.is_active = True
    source.release_count = 2
    db.flush()
    prune_blueprint_source(db, source.id)
    assert source.release_count == 1


@pytest.mark.parametrize('bump', [False, True])
def test_d08_builtin_reenable_version_bump_respects_operator_override(db, bump):
    source = ensure_default_builtin_blueprint_source(db)
    retired = {**_manifest(), 'is_active': False}
    with patch('services.blueprint_builtin_source_service._discover_builtin_manifests', return_value=[('one', retired)]):
        sync_builtin_source(db, source)
    prior = db.query(BlueprintRelease).one()
    enabled = {**_manifest('2.0.0' if bump else '1.0.0'), 'is_active': True}
    with patch('services.blueprint_builtin_source_service._discover_builtin_manifests', return_value=[('one', enabled)]):
        sync_builtin_source(db, source)
    active = db.query(BlueprintRelease).filter(BlueprintRelease.is_active).one()
    assert active.blueprint_version == ('2.0.0' if bump else '1.0.0')
    set_operator_removed(db, 'blueprint_release', blueprint_identity(active))
    newer = {**_manifest('3.0.0'), 'is_active': True}
    with patch('services.blueprint_builtin_source_service._discover_builtin_manifests', return_value=[('one', newer)]):
        sync_builtin_source(db, source)
    assert not db.query(BlueprintRelease).filter(BlueprintRelease.blueprint_version == '3.0.0').one().is_active


def test_d11_deleted_module_tombstone_can_be_explicitly_cleared(client, admin_headers, sample_user, db, make_module_library):
    source = ModuleSource(name='restore-module', source_type='git', url='https://example.invalid/restore')
    db.add(source)
    db.flush()
    existing = make_module_library(module_source_id=source.id, path='another', version='1.0.0')
    identity = (source.id, 'tools/roksbnkctl', '1.0.0')
    set_operator_removed(db, 'module', identity)
    db.commit()
    response = client.post(f'/api/module-library/{existing.id}/activate', headers=admin_headers,
                           json={'is_active': True, 'path': identity[1], 'version': identity[2]})
    assert response.status_code == 200, response.text
    assert not operator_removed(db, 'module', identity)
    assert ModuleSyncService(db)._import_pack_module(source, _info('1.0.0'), identity[1]) == 'created'
