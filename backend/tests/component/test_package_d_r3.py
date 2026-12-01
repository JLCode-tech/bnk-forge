"""Round3 cold-review negative regressions: lifecycle guards precede side effects."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core.errors import BadRequestError
from models import BlueprintRelease, ModuleLibrary, ModuleSource, StackInstance, Task
from models.bnk_release import BnkRelease
from services.bare_metal.deployable_release_refresh import DeployableReleaseRefreshService, parse_manifest_yaml
from services.bare_metal.version_profiles import BnkDeployableReleaseService
from services.blueprint_builtin_source_service import ensure_default_builtin_blueprint_source, sync_builtin_source
from services.blueprint_sync_service import BlueprintSyncService
from services.module_version_query import available_module_versions
from services.project_module_service import ProjectModuleService
from services.release_registry_service import ReleaseRegistryService
from services.release_source_service import ReleaseSourceService
from tests.component.test_blueprint_sync_service import _manifest, _source
from tests.component.test_package_d_lifecycle import _sync
from tests.component.test_package_d_oci_contracts import _yaml
from tests.component.test_release_source_service import _make_source
from utils.catalog_lifecycle import blueprint_identity, operator_removed, set_operator_removed


@pytest.mark.parametrize('endpoint', ['init', 'plan', 'apply', 'deploy', 'retry', 'actions/check', 'rerun'])
def test_r301_http_rejection_preserves_outputs_status_and_zero_tasks(client, admin_headers, sample_user, db, make_project, make_module_library, make_project_module, endpoint):
    project = make_project(user_id=sample_user.id)
    library = make_module_library(is_active=False, engine_type='ssh', execution_engine='ssh')
    module = make_project_module(project=project, library_module=library, status='apply_failed' if endpoint == 'retry' else 'applied',
                                 outputs={'preserved': 'output'}, plan_output='preserved-plan')
    original_status = module.status
    db.commit()
    with patch.object(ProjectModuleService, '_create_snapshot') as snapshot:
        response = client.post(f'/api/project-modules/{module.id}/{endpoint}', headers=admin_headers, json={})
    assert response.status_code == 400, response.text
    assert 'MODULE_CATALOG_INACTIVE' in response.text
    snapshot.assert_not_called()
    db.refresh(module)
    assert module.status == original_status
    assert module.outputs == {'preserved': 'output'} and module.plan_output == 'preserved-plan'
    assert db.query(Task).count() == 0
    with patch('services.execution.task_dispatch.dispatch_destroy', return_value=SimpleNamespace(id='test-destroy')):
        response = client.post(f'/api/project-modules/{module.id}/destroy', headers=admin_headers, json={})
    assert response.status_code == 200, response.text


def test_r301_cancel_undispatched_orphan_tasks(db, make_project_module):
    module = make_project_module(status='applying')
    task = Task(module_id=module.id, project_id=module.project_id, task_type='apply', status='queued', celery_task_id=None)
    db.add(task)
    db.commit()
    result = ProjectModuleService(db).cancel_operation(module.id)
    db.commit()
    assert result['tasks_cancelled'] == 1
    assert task.status == 'cancelled'
    assert module.status == 'planned'


def test_r301_stack_validates_all_pending_modules_before_any_queue(db, make_project, make_stack_template, make_module_library, make_project_module):
    from services.stack_service import StackService
    project = make_project()
    stack = StackInstance(project_id=project.id, template_id=make_stack_template().id, name='guarded', status='pending')
    db.add(stack)
    db.flush()
    good = make_project_module(project=project, library_module=make_module_library(), stack_instance_id=stack.id, status='not_initialized')
    bad = make_project_module(project=project, library_module=make_module_library(is_active=False), stack_instance_id=stack.id,
                              status='not_initialized', deployment_order=2)
    db.commit()
    with patch('services.stack_deployment_service.StackDeploymentService.check_prerequisites', return_value={'all_satisfied': True}), patch('services.workspace_manager.WorkspaceManager.vars_changed', return_value=False):
        with pytest.raises(BadRequestError, match='inactive'):
            StackService(db).run_deploy(project.id, stack.id)
    assert db.query(Task).count() == 0
    assert stack.status == 'pending' and good.status == bad.status == 'not_initialized'


def test_r301_chained_inactive_module_marks_failed_without_queue(db, make_project, make_stack_template, make_module_library, make_project_module):
    from tasks._tofu_helpers import _trigger_next_stack_module
    project = make_project()
    stack = StackInstance(project_id=project.id, template_id=make_stack_template().id, name='chain', status='deploying')
    db.add(stack)
    db.flush()
    first = make_project_module(project=project, library_module=make_module_library(), stack_instance_id=stack.id, status='applied')
    following = make_project_module(project=project, library_module=make_module_library(is_active=False), stack_instance_id=stack.id,
                                   status='not_initialized', dependencies=[first.id])
    db.commit()
    _trigger_next_stack_module(stack, first, db)
    assert db.query(Task).count() == 0
    assert following.status == 'not_initialized'
    assert stack.status == 'failed'


def test_r302_historical_destroyed_and_applied_catalog_rows_do_not_block_new_plan(db, make_project, make_stack_template, make_module_library, make_project_module):
    from services.parallel_execution_service import ParallelExecutionService
    project = make_project()
    stack = StackInstance(project_id=project.id, template_id=make_stack_template(is_active=False).id, name='history', status='destroyed')
    db.add(stack)
    db.flush()
    make_project_module(project=project, library_module=make_module_library(is_active=False), status='applied', stack_instance_id=stack.id)
    make_project_module(project=project, library_module=make_module_library(), status='not_initialized')
    db.commit()
    result = ParallelExecutionService(db).deploy_project_parallel(project.id, create_tasks=False)
    assert result['total_modules'] >= 1


def test_r302_blueprint_versions_and_repin_ignore_inactive_source(db, make_module_library, make_project_module):
    from services.imported_blueprint_service import ImportedBlueprintService
    active = ModuleSource(name='active', source_type='git', url='https://example.invalid/active')
    inactive = ModuleSource(name='inactive', source_type='git', url='https://example.invalid/inactive', is_active=False)
    db.add_all([active, inactive])
    db.flush()
    wanted = make_module_library(path='module', version='1.0.0', module_source_id=active.id)
    current = make_module_library(path='module', version='1.0.0', module_source_id=inactive.id)
    make_module_library(path='module', version='2.0.0', module_source_id=inactive.id)
    module = make_project_module(library_module=current)
    assert ImportedBlueprintService(db)._resolve_library_module('module', '1.0.0').id == wanted.id
    assert available_module_versions(db, 'module') == ['1.0.0']
    with pytest.raises(BadRequestError):
        ProjectModuleService(db).change_module_version(module.id, '2.0.0')


def test_r303_ehf_shared_flo_prefers_ga_and_old_build_stays_classified(db):
    source = _make_source(db)
    service = ReleaseSourceService(db)
    service.sync_source(source.id, _yaml('2.4.3-3.100.0-0.0.1'))
    service.sync_source(source.id, _yaml('2.4.3-ehf-1-3.100.0-0.0.1'))
    registry = ReleaseRegistryService(db)
    assert registry.resolve_ga(flo_version='2.30.0-0.11.8').label == 'BNK 2.4.3 GA'
    registry.sync_bnk_releases_from_entries(parse_manifest_yaml(_yaml(flo='v2.30.0-0.11.9')), oci_tag='2.4.3-3.100.0-0.0.2')
    ga = db.query(BnkRelease).filter(BnkRelease.ga_label == 'BNK 2.4.3 GA').one()
    assert ga.flo_version_prefix == '2.30.0-0.11'
    assert ga.flo_version_min == '2.30.0-0.11.8'
    from models import BnkDeployableRelease
    for row in db.query(BnkDeployableRelease).all():
        row.is_active = False
    db.flush()
    assert registry.resolve_ga(flo_version='2.30.0-0.11.8').label == 'BNK 2.4.3 GA'
    from services.bnk_compatibility_service import BnkCompatibilityService
    assert BnkCompatibilityService.extract_minor_track('BNK 2.3 GA') == '2.3'


def test_r304_partial_then_clean_sync_recovers_new_release(db, tmp_path):
    source = _source(db)
    _sync(db, source, [('old', _manifest())], tmp_path)
    _sync(db, source, [('new', _manifest('2.0.0')), ('bad', {})], tmp_path)
    new = db.query(BlueprintRelease).filter(BlueprintRelease.blueprint_version == '2.0.0').one()
    assert new.release_state == 'discovered' and new.imported_at is None and not new.is_active
    _sync(db, source, [('old', _manifest()), ('new', _manifest('2.0.0'))], tmp_path)
    db.refresh(new)
    assert new.is_active and new.release_state == 'imported'
    assert db.query(BlueprintRelease).filter(BlueprintRelease.is_active).count() == 1


def test_r305_multibranch_sources_never_hijacked(db):
    from services.blueprint_default_source_service import ensure_default_blueprint_source
    from services.defaults_service import seed_defaults, set_default
    from services.module_catalog_service import _ensure_official_module_source
    older = ModuleSource(name='older', source_type='git', url='https://example.invalid/catalog.git', git_ref='release/2.3', is_active=False)
    current = ModuleSource(name='official-catalog', source_type='git', url='https://example.invalid/catalog', git_ref='release/2.4')
    db.add_all([older, current])
    db.flush()
    row = _ensure_official_module_source(db, clean_url=current.url, repo_name='catalog', repo_ref='release/2.4')
    assert row.id == current.id and older.git_ref == 'release/2.3'
    seed_defaults(db)
    set_default(db, 'module_library.git_url', current.url)
    set_default(db, 'module_library.git_ref', 'release/2.4')
    from services.module_source_service import ModuleSourceService
    ModuleSourceService(db)._reconcile_official_source_ref(older)
    assert older.git_ref == 'release/2.3'
    set_default(db, 'blueprint_library.git_url', current.url)
    set_default(db, 'blueprint_library.git_ref', 'release/2.3')
    first = ensure_default_blueprint_source(db)
    set_default(db, 'blueprint_library.git_ref', 'release/2.4')
    second = ensure_default_blueprint_source(db)
    assert first.id != second.id and first.git_ref == 'release/2.3'


@pytest.mark.parametrize('path', ['', 'pack'])
def test_r306_source_activation_root_existing_and_missing_version(client, admin_headers, sample_user, db, make_module_library, path):
    source = ModuleSource(name='activate', source_type='git', url='https://example.invalid/activate')
    db.add(source)
    db.flush()
    row = make_module_library(module_source_id=source.id, path=path, version='1.0.0', is_active=False, execution_engine='opentofu')
    row.path = path  # Factory substitutes a default for an empty root path.
    set_operator_removed(db, 'module', (source.id, path, '1.0.0'))
    db.commit()
    response = client.post(f'/api/module-sources/{source.id}/modules/activate', headers=admin_headers,
                           json={'is_active': True, 'path': path})
    assert response.status_code == 422
    response = client.post(f'/api/module-sources/{source.id}/modules/activate', headers=admin_headers,
                           json={'is_active': True, 'path': path, 'version': '1.0.0'})
    assert response.status_code == 200, response.text
    assert row.is_active and source.module_count == 1
    assert not operator_removed(db, 'module', (source.id, path, '1.0.0'))
    db.delete(row)
    set_operator_removed(db, 'module', (source.id, path, '1.0.0'))
    db.commit()
    response = client.post(f'/api/module-sources/{source.id}/modules/activate', headers=admin_headers,
                           json={'is_active': True, 'path': path, 'version': '1.0.0'})
    assert response.status_code == 200 and not operator_removed(db, 'module', (source.id, path, '1.0.0'))


def test_r306_quarantine_and_unscoped_root_latest_protection(client, admin_headers, sample_user, db, make_module_library):
    broken = make_module_library(execution_engine=None, validation_error='broken', is_active=False)
    sibling = make_module_library(path='', is_latest=True, execution_engine='opentofu')
    root = make_module_library(path='', is_latest=True, execution_engine='opentofu', is_active=False)
    db.commit()
    assert client.post(f'/api/module-library/{broken.id}/activate', headers=admin_headers, json={'is_active': True}).status_code == 400
    assert client.post(f'/api/module-library/{root.id}/activate', headers=admin_headers, json={'is_active': True}).status_code == 200
    assert sibling.is_latest


def test_r306_non_string_manifest_values_do_not_crash(db):
    BnkDeployableReleaseService(db).seed_profiles()
    from models import BnkDeployableRelease
    row = db.query(BnkDeployableRelease).filter(BnkDeployableRelease.name == 'bnk-2.4.3').one()
    row.full_manifest = {'charts/f5-lifecycle-operator': row.flo_version, 'metadata': {'number': 1}, 'flag': True}
    db.flush()
    result = DeployableReleaseRefreshService(db).refresh_deployable_releases_from_oci(_yaml())
    assert result['inserted'] == 1


def test_r307_unpulled_seed_tags_selectable_and_pulls_deduplicated(db):
    BnkDeployableReleaseService(db).seed_profiles()
    source = _make_source(db)
    tag = '2.4.3-3.3175.0-0.0.671'
    with patch('services.release_source_service.registry_session') as registry:
        session = registry.return_value.__enter__.return_value
        session.list_tags.return_value = [tag]
        assert not ReleaseSourceService(db).list_available_tags(source.id).tags[0].in_catalog
        session.pull_manifest_yaml.return_value = _yaml()
        result = ReleaseSourceService(db).pull_tags(source.id, [tag, tag])
        assert result.added == [tag]
        session.pull_manifest_yaml.assert_called_once_with(tag)


def test_r307_single_version_optout_does_not_retire_active_sibling(db):
    source = ensure_default_builtin_blueprint_source(db)
    for version in ('1.0.0', '2.0.0'):
        with patch('services.blueprint_builtin_source_service._discover_builtin_manifests', return_value=[(version, _manifest(version))]):
            sync_builtin_source(db, source)
    older = db.query(BlueprintRelease).filter(BlueprintRelease.blueprint_version == '1.0.0').one()
    newer = db.query(BlueprintRelease).filter(BlueprintRelease.blueprint_version == '2.0.0').one()
    set_operator_removed(db, 'blueprint_release', blueprint_identity(older))
    with patch('services.blueprint_builtin_source_service._discover_builtin_manifests', return_value=[('old', _manifest()), ('new', _manifest('2.0.0'))]):
        sync_builtin_source(db, source)
    assert newer.is_active and newer.state_reason != 'Retired in-tree duplicate superseded by external catalog'


@pytest.mark.parametrize('teardown', ['destroy-all', 'stack'])
def test_r301_rejected_apply_never_blocks_bulk_teardown(client, admin_headers, sample_user, db, make_project, make_stack_template, make_module_library, make_project_module, teardown):
    project = make_project(user_id=sample_user.id)
    stack = StackInstance(project_id=project.id, template_id=make_stack_template().id, name='teardown', status='deployed')
    db.add(stack)
    db.flush()
    module = make_project_module(project=project, library_module=make_module_library(is_active=False, execution_engine='opentofu'),
                                 stack_instance_id=stack.id, status='applied')
    db.commit()
    rejected = client.post(f'/api/project-modules/{module.id}/apply', headers=admin_headers, json={})
    assert rejected.status_code == 400 and db.query(Task).count() == 0
    if teardown == 'destroy-all':
        signature = MagicMock()
        signature.apply_async.return_value = SimpleNamespace(id='destroy-test')
        with patch('services.execution.task_dispatch.dispatch_destroy_signature', return_value=signature):
            response = client.post(f'/api/projects/{project.id}/destroy-all', headers=admin_headers, json={})
        assert response.status_code == 200, response.text
    else:
        from services.stack_deployment_service import StackDeploymentService
        with patch.object(StackDeploymentService, '_dispatch_first_destroy_wave_stack', return_value='destroy-test'):
            success, message = StackDeploymentService(db).destroy_stack(stack)
        assert success, message


def test_r302_resume_rejects_inactive_release_before_mutation(db, make_project):
    from models import BnkDeployableRelease
    from models.bare_metal import BareMetalDeployment, BareMetalHost
    from services.bare_metal.orchestrator import BareMetalDeploymentService
    BnkDeployableReleaseService(db).seed_profiles()
    release = db.query(BnkDeployableRelease).first()
    release.is_active = False
    project = make_project()
    host = BareMetalHost(project_id=project.id, name='resume', host_ip='192.0.2.2')
    db.add(host)
    db.flush()
    deployment = BareMetalDeployment(host_id=host.id, project_id=project.id, topology='regular', status='failed',
                                     deployable_release_id=release.id, error_message='preserved')
    db.add(deployment)
    db.commit()
    with pytest.raises(BadRequestError):
        BareMetalDeploymentService(db).resume_deployment(deployment.id)
    assert deployment.status == 'failed' and deployment.error_message == 'preserved'
